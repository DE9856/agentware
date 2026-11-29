import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from src.tools.base import ToolError
from src.tools.sandbox import run_tests_in_docker, safe_extract, summarise


# ---------------- fake docker ----------------

class FakeDocker:
    """Stands in for subprocess.run. Each container call pops the next scripted result."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[1] == "kill":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        r = self.results.pop(0)
        if r == "timeout":
            raise subprocess.TimeoutExpired(cmd, kw["timeout"], output="partial output")
        code, out = r
        return subprocess.CompletedProcess(cmd, code, out, "")


def project(tmp_path, requirements=True):
    (tmp_path / "test_x.py").write_text("def test_ok():\n    assert True\n")
    if requirements:
        (tmp_path / "requirements.txt").write_text("requests\n")
    return tmp_path


def test_passing_run_and_hardening_flags(tmp_path):
    docker = FakeDocker((0, ""), (0, "1 passed in 0.01s\n"))
    res = run_tests_in_docker(project(tmp_path), runner=docker)
    assert res == {"passed": True, "summary": "1 passed in 0.01s", "output": "1 passed in 0.01s\n",
                   "exit_code": 0, "stage": "test"}
    install, test = docker.calls
    for cmd in (install, test):
        joined = " ".join(cmd)
        for flag in ["--rm", "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 256",
                     "--memory 1g", "--user"]:
            assert flag in joined, flag
    assert "--network none" in " ".join(test)
    assert "--network" not in install                       # install needs PyPI
    assert "--only-binary=:all:" in install[-1] and "-r /work/requirements.txt" in install[-1]
    assert any(a.endswith(":/work:ro,Z") for a in install)  # install can't modify the repo
    assert any(a.endswith(":/deps:ro,Z") for a in test)     # tests can't modify deps


def test_no_requirements_installs_only_pytest(tmp_path):
    docker = FakeDocker((0, ""), (0, "1 passed"))
    run_tests_in_docker(project(tmp_path, requirements=False), runner=docker)
    assert "-r " not in docker.calls[0][-1] and docker.calls[0][-1].endswith("pytest")


def test_failing_tests(tmp_path):
    docker = FakeDocker((0, ""), (1, "F\nFAILED test_x.py::test_ok\n1 failed in 0.02s\n"))
    res = run_tests_in_docker(project(tmp_path), runner=docker)
    assert res["passed"] is False and res["summary"] == "1 failed in 0.02s" and res["exit_code"] == 1


def test_no_tests_collected_counts_as_passed(tmp_path):
    res = run_tests_in_docker(project(tmp_path), runner=FakeDocker((0, ""), (5, "no tests ran in 0.01s")))
    assert res["passed"] is True and res["summary"] == "no tests collected"


def test_install_failure_stops_before_tests(tmp_path):
    docker = FakeDocker((1, "ERROR: Could not find a version that satisfies the requirement evilpkg"))
    res = run_tests_in_docker(project(tmp_path), runner=docker)
    assert res["passed"] is False and res["stage"] == "install" and "evilpkg" in res["output"]
    assert len(docker.calls) == 1


@pytest.mark.parametrize("stage_results,stage", [(("timeout",), "install"), (((0, ""), "timeout"), "test")])
def test_timeout_kills_container(tmp_path, monkeypatch, stage_results, stage):
    monkeypatch.setenv("RUN_TESTS_TIMEOUT", "7")
    docker = FakeDocker(*stage_results)
    res = run_tests_in_docker(project(tmp_path), runner=docker)
    assert res["passed"] is False and res["stage"] == stage and "timed out" in res["summary"]
    assert res["output"] == "partial output"
    kill = docker.calls[-1]
    assert kill[1] == "kill" and kill[2] == docker.calls[-2][docker.calls[-2].index("--name") + 1]


def test_output_is_truncated_to_the_tail(tmp_path):
    big = "x" * 50_000 + "\n3 passed in 1.00s\n"
    res = run_tests_in_docker(project(tmp_path), runner=FakeDocker((0, ""), (0, big)))
    assert len(res["output"]) < 13_000 and res["output"].endswith("3 passed in 1.00s\n")


def test_missing_docker_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_BIN", "definitely-not-docker")
    with pytest.raises(ToolError, match="needs Docker"):
        run_tests_in_docker(project(tmp_path))


@pytest.mark.parametrize("out,want", [
    ("....\n4 passed in 0.10s\n", "4 passed in 0.10s"),
    ("== 1 failed, 2 passed in 0.3s ==", "1 failed, 2 passed in 0.3s"),
    ("!!! Interrupted: 1 error during collection !!!\n1 error in 0.05s", "1 error in 0.05s"),
    ("Segmentation fault", "pytest exited with code 139"),
])
def test_summarise(out, want):
    assert summarise(out, 139) == want


# ---------------- archive extraction ----------------

def tarball(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def file_member(name, data=b"x"):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def test_extract_returns_repo_root(tmp_path):
    data = tarball([file_member("acme-sandbox-abc123/app.py", b"print(1)\n")])
    root = safe_extract(data, tmp_path)
    assert root.name == "acme-sandbox-abc123" and (root / "app.py").read_text() == "print(1)\n"


def test_extract_blocks_parent_escape(tmp_path):
    with pytest.raises(ToolError, match="could not unpack"):
        safe_extract(tarball([file_member("../escape.txt")]), tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


def test_extract_keeps_absolute_paths_inside_dest(tmp_path):
    safe_extract(tarball([file_member("/etc/agw-evil")]), tmp_path)
    assert not Path("/etc/agw-evil").exists()
    assert (tmp_path / "etc" / "agw-evil").is_file()      # leading '/' stripped


def test_extract_blocks_symlink_escape(tmp_path):
    link = tarfile.TarInfo("repo/evil")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    with pytest.raises(ToolError, match="could not unpack"):
        safe_extract(tarball([(link, None)]), tmp_path)


def test_extract_rejects_huge_archive(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tools.sandbox.MAX_TARBALL_BYTES", 10)
    with pytest.raises(ToolError, match="larger than"):
        safe_extract(b"x" * 11, tmp_path)


# ---------------- real Docker (skipped where Docker isn't available) ----------------

def _docker_ok():
    # The sandbox only runs on Linux (GitHub's runners). Docker Desktop on Windows
    # or macOS handles users, mounts and SELinux labels differently, so skip there.
    if sys.platform != "linux" or shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0


@pytest.mark.skipif(not _docker_ok(), reason="needs Docker on Linux (the sandbox runs on Linux CI runners)")
def test_real_docker_runs_tests_without_network(tmp_path):
    (tmp_path / "test_box.py").write_text(
        "import socket, pytest\n"
        "def test_math():\n    assert 1 + 1 == 2\n"
        "def test_no_network():\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('1.1.1.1', 53), timeout=3)\n"
        "def test_fails():\n    assert False, 'expected failure'\n")
    res = run_tests_in_docker(tmp_path)
    assert res["stage"] == "test", res["output"]
    assert res["passed"] is False and res["exit_code"] == 1
    assert "1 failed, 2 passed" in res["summary"], res["output"]


# ---------------- kill switch: cancel a running container ----------------

def test_cancel_running_kills_the_container_that_is_running(tmp_path):
    from src.tools import sandbox

    project(tmp_path)
    killed = []

    def kill_runner(cmd, **kw):
        killed.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def runner(cmd, **kw):
        if cmd[1] == "kill":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        # While a container runs, a kill elsewhere stops it.
        names = sandbox.cancel_running(runner=kill_runner)
        assert len(names) == 1 and names[0].startswith("agw-")
        return subprocess.CompletedProcess(cmd, 137, "Killed\n", "")

    run_tests_in_docker(tmp_path, runner=runner)
    assert killed and all(c[1] == "kill" for c in killed)
    assert sandbox._ACTIVE == {}                      # nothing left registered afterwards
    assert sandbox.cancel_running(runner=kill_runner) == []


def test_cancel_running_never_raises():
    from src.tools import sandbox

    sandbox._ACTIVE["agw-test-x"] = "docker"
    try:
        def boom(cmd, **kw):
            raise OSError("docker gone")
        assert sandbox.cancel_running(runner=boom) == ["agw-test-x"]
    finally:
        sandbox._ACTIVE.clear()
