"""Run a repo's tests inside Docker: no network, limited resources, hard timeout.

Two containers, both throwaway (--rm):
1. install: pip installs requirements.txt + pytest into a separate deps folder.
   It needs the network, so it accepts pre-built wheels only (--only-binary=:all:):
   installing a wheel never runs code from the repo, unlike a setup.py.
2. test: runs pytest with --network none, as a non-root user, all capabilities
   dropped, and memory/CPU/process limits. It is killed when the timeout expires.

Settings (env vars): SANDBOX_IMAGE (default python:3.11-slim), DOCKER_BIN (default
docker), RUN_TESTS_TIMEOUT (seconds, default 300), INSTALL_TIMEOUT (default 180).
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Callable

from src.tools.base import ToolError

OUTPUT_TAIL_CHARS = 12_000
MAX_TARBALL_BYTES = 200 * 1024 * 1024

Runner = Callable[..., subprocess.CompletedProcess]

_SUMMARY = re.compile(r"\b\d+ (passed|failed|error|errors|skipped|deselected|xfailed|xpassed)\b"
                      r"|no tests ran|Interrupted")


def _settings() -> dict:
    return {
        "image": os.environ.get("SANDBOX_IMAGE", "python:3.11-slim"),
        "docker": os.environ.get("DOCKER_BIN", "docker"),
        "timeout": int(os.environ.get("RUN_TESTS_TIMEOUT", "300")),
        "install_timeout": int(os.environ.get("INSTALL_TIMEOUT", "180")),
    }


def _tail(text: str, limit: int = OUTPUT_TAIL_CHARS) -> str:
    return text if len(text) <= limit else "...(truncated)...\n" + text[-limit:]


def summarise(output: str, exit_code: int) -> str:
    """The pytest result line, e.g. '2 failed, 5 passed in 0.31s'."""
    for line in reversed(output.strip().splitlines()):
        if _SUMMARY.search(line):
            return line.strip(" =")
    return f"pytest exited with code {exit_code}"


def base_flags(name: str) -> list[str]:
    """Hardening applied to both containers."""
    uid = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else "1000:1000"
    return [
        "run", "--rm", "--name", name,
        "--user", uid,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "1g", "--memory-swap", "1g",
        "--cpus", "1",
        "--pids-limit", "256",
        "--tmpfs", "/tmp:rw,size=256m",
        "-e", "HOME=/tmp",
        "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
    ]


def install_cmd(docker: str, image: str, name: str, src: Path, deps: Path) -> list[str]:
    reqs = "-r /work/requirements.txt " if (src / "requirements.txt").is_file() else ""
    return [docker, *base_flags(name),
            "-v", f"{src}:/work:ro,Z", "-v", f"{deps}:/deps:rw,Z", "-w", "/work",
            image, "sh", "-c",
            f"pip install --quiet --no-cache-dir --only-binary=:all: --target /deps {reqs}pytest"]


def pytest_cmd(docker: str, image: str, name: str, src: Path, deps: Path) -> list[str]:
    return [docker, *base_flags(name),
            "--network", "none",
            "-v", f"{src}:/work:rw,Z", "-v", f"{deps}:/deps:ro,Z", "-w", "/work",
            "-e", "PYTHONPATH=/deps:/work",
            image, "python", "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"]


# Containers running right now (name -> docker binary), so the kill switch can stop
# them mid-run (cancel_running) instead of waiting for the tests to finish.
_ACTIVE: dict[str, str] = {}
_ACTIVE_LOCK = threading.Lock()


def cancel_running(runner: Runner = subprocess.run) -> list[str]:
    """`docker kill` every sandbox container still running. Never raises. Returns their names."""
    with _ACTIVE_LOCK:
        active = list(_ACTIVE.items())
    for name, docker in active:
        try:
            runner([docker, "kill", name], capture_output=True, text=True, timeout=30)
        except Exception:
            pass  # already gone, or docker is unreachable: nothing more we can do
    return [name for name, _ in active]


def _run(cmd: list[str], timeout: int, name: str, docker: str, runner: Runner) -> tuple[int | None, str]:
    """Run a container. Returns (exit_code, output); exit_code None means it timed out."""
    with _ACTIVE_LOCK:
        _ACTIVE[name] = docker
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        runner([docker, "kill", name], capture_output=True, text=True, timeout=30)
        out = exc.stdout or ""
        out = out.decode(errors="replace") if isinstance(out, bytes) else out
        return None, out
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.pop(name, None)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def run_tests_in_docker(src: Path, runner: Runner = subprocess.run) -> dict:
    """Run pytest for the repo checked out at src. Returns the run_tests tool data."""
    s = _settings()
    if runner is subprocess.run and shutil.which(s["docker"]) is None:
        raise ToolError(f"run_tests needs Docker, but '{s['docker']}' was not found on PATH")
    run_id = uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix="agw-deps-") as deps_dir:
        deps = Path(deps_dir)
        name = f"agw-install-{run_id}"
        code, out = _run(install_cmd(s["docker"], s["image"], name, src, deps),
                         s["install_timeout"], name, s["docker"], runner)
        if code is None:
            return {"passed": False, "summary": f"installing dependencies timed out after {s['install_timeout']}s",
                    "output": _tail(out), "exit_code": None, "stage": "install"}
        if code != 0:
            return {"passed": False,
                    "summary": "installing dependencies failed (only pre-built wheels are allowed)",
                    "output": _tail(out), "exit_code": code, "stage": "install"}

        name = f"agw-test-{run_id}"
        code, out = _run(pytest_cmd(s["docker"], s["image"], name, src, deps),
                         s["timeout"], name, s["docker"], runner)
        if code is None:
            return {"passed": False, "summary": f"tests timed out after {s['timeout']}s and were killed",
                    "output": _tail(out), "exit_code": None, "stage": "test"}
        if code == 5:
            return {"passed": True, "summary": "no tests collected", "output": _tail(out),
                    "exit_code": 5, "stage": "test"}
        return {"passed": code == 0, "summary": summarise(out, code), "output": _tail(out),
                "exit_code": code, "stage": "test"}


def safe_extract(data: bytes, dest: Path) -> Path:
    """Extract a GitHub tarball into dest and return the repo root inside it.

    Uses tarfile's 'data' filter (Python 3.11.4+), which rejects absolute paths,
    '..', links pointing outside dest, and device files.
    """
    if len(data) > MAX_TARBALL_BYTES:
        raise ToolError(f"repository archive is larger than {MAX_TARBALL_BYTES // 2**20} MB")
    if not hasattr(tarfile, "data_filter"):
        raise ToolError("Python 3.11.4 or newer is needed for safe archive extraction")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            tar.extractall(dest, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise ToolError(f"could not unpack the repository archive: {exc}") from exc
    entries = [p for p in dest.iterdir()]
    # GitHub tarballs hold a single top-level folder named owner-repo-sha
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else dest
