"""Agentware entry point (person D): `python -m src.main`.

Reads the PR event, builds the tools, guard, tracer and kill switch, and calls
run_agent(). Each part comes from its owner's package when it exists:

    run_agent                 src.agent   (A)
    PolicyGuard, FileKillSwitch  src.safety  (C), guard config from .agentware.toml [guard]
    JsonlTracer               src.safety  (C)
    tools                     src.tools   (B)

Until A's and C's parts reach master, the small fakes below stand in for them.
A fake is used only when the real part cannot be imported. If a real part
imports but fails to start, the run fails closed instead of falling back to a
more permissive fake.

    MOCK=1 python -m src.main --fixture lint      # fixtures, no keys
    python -m src.main                            # in GitHub Actions (MOCK=0)
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from src.contracts import Guard, KillSwitch, PREvent, RunResult, Tool, ToolCall, ToolResult, Tracer

RunAgent = Callable[[PREvent, list, Guard, Tracer, KillSwitch], RunResult]

DEFAULT_TRACE_DIR = "traces"
PROTECTED_BRANCHES = {"main", "master"}
SECRET_ENV_VARS = ("GROQ_API_KEY", "GITHUB_TOKEN")
PR_ENV_VARS = ("PR_REPO", "PR_NUMBER", "PR_HEAD_REF", "PR_BASE_REF", "PR_HEAD_SHA")
DEFAULT_CONFIG = ".agentware.toml"
KILL_DIR_ENV = "AGW_KILL_DIR"        # same as C's src/safety/killswitch.py
DEFAULT_KILL_DIR = ".agw-kill"
_MAX_TRACE_STR = 2000


# --------------------------------------------------------------------------- env


def load_dotenv(path: str | os.PathLike[str] = ".env", environ: dict | None = None) -> int:
    """Load KEY=VALUE lines from a .env file into environ. Never overrides a set variable.

    Returns the number of variables set. A missing file is fine (CI has none).
    """
    env = os.environ if environ is None else environ
    p = Path(path)
    if not p.is_file():
        return 0
    count = 0
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in env:
            env[key] = value
            count += 1
    return count


def is_mock(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("MOCK", "0") == "1"


# ------------------------------------------------------------------------- event


def event_from_payload(payload: dict, environ: Mapping[str, str] | None = None) -> PREvent:
    """Build a PREvent from a GitHub `pull_request` webhook payload.

    Uses pull_request.head.sha, never GITHUB_SHA (that is the merge commit).
    """
    env = os.environ if environ is None else environ
    pr = payload["pull_request"]
    repo = (pr.get("base", {}).get("repo") or {}).get("full_name") or env.get("GITHUB_REPOSITORY", "")
    if not repo:
        raise ValueError("cannot tell the repo: no pull_request.base.repo.full_name or GITHUB_REPOSITORY")
    return PREvent(
        repo=repo,
        pr_number=int(payload.get("number") or pr["number"]),
        head_branch=pr["head"]["ref"],
        base_branch=pr["base"]["ref"],
        head_sha=pr["head"]["sha"],
    )


def load_event(
    environ: Mapping[str, str] | None = None,
    *,
    event_path: str | None = None,
    mock: bool | None = None,
    fixture: str | None = None,
) -> PREvent:
    """The PR event for this run.

    1. PR_REPO/PR_NUMBER/PR_HEAD_REF/PR_BASE_REF/PR_HEAD_SHA, set by B's
       reusable workflow (.github/workflows/agent.yml) from the PR payload.
    2. A webhook payload (event_path, else GITHUB_EVENT_PATH) with a pull_request.
    3. Otherwise, in mock mode, the event that matches the mock fixture.
    4. Otherwise an error: real mode needs a real PR.
    """
    env = os.environ if environ is None else environ
    mock = is_mock(env) if mock is None else mock
    if env.get("PR_NUMBER") and not event_path:
        missing = [k for k in PR_ENV_VARS if not env.get(k)]
        if missing:
            raise ValueError(f"PR_NUMBER is set but these are empty: {', '.join(missing)}")
        return PREvent(repo=env["PR_REPO"], pr_number=int(env["PR_NUMBER"]),
                       head_branch=env["PR_HEAD_REF"], base_branch=env["PR_BASE_REF"],
                       head_sha=env["PR_HEAD_SHA"])
    path = event_path or env.get("GITHUB_EVENT_PATH")
    if path and Path(path).is_file():
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "pull_request" in payload:
            return event_from_payload(payload, env)
    if mock:
        from src.tools import mock_event

        return mock_event(fixture)
    raise ValueError(
        "no pull_request event found (set GITHUB_EVENT_PATH to a PR webhook payload, "
        "or run with MOCK=1 / --mock to use a fixture)"
    )


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"r_{stamp}_{secrets.token_hex(3)}"


# ------------------------------------------------------------------------- fakes
# Stand-ins for A's and C's parts, used only until the real ones are importable.


def _redact(value: Any, known: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        for s in known:
            value = value.replace(s, "[REDACTED]")
        return value if len(value) <= _MAX_TRACE_STR else value[:_MAX_TRACE_STR] + "...[truncated]"
    if isinstance(value, dict):
        return {k: _redact(v, known) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v, known) for v in value]
    return value


class FakeTracer:
    """Minimal Tracer: one JSON object per line in <trace_dir>/<run_id>.jsonl.

    Redacts the values of known secret env vars and truncates long strings.
    """

    def __init__(self, trace_dir: str | os.PathLike[str] = DEFAULT_TRACE_DIR,
                 environ: Mapping[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        self.trace_dir = Path(trace_dir)
        self._known = tuple(v for v in (env.get(k, "") for k in SECRET_ENV_VARS) if len(v) >= 8)

    def path_for(self, run_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id) or "run"
        return self.trace_dir / f"{safe}.jsonl"

    def emit(self, run_id: str, type: str, payload: dict) -> None:
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        event = {
            "run_id": run_id,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "type": type,
            "payload": _redact(payload, self._known),
        }
        with self.path_for(run_id).open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, default=str) + "\n")


class FakeGuard:
    """Allows everything except pushing to main/master or the PR's base branch.

    Like C's PolicyGuard, it refuses every call once `kill` has fired.
    """

    def __init__(self, event: PREvent, kill: KillSwitch | None = None) -> None:
        self.event = event
        self.kill = kill

    def check(self, call: ToolCall) -> tuple[bool, str]:
        if self.kill is not None and self.kill.is_killed(call.run_id):
            return False, "killed: kill switch fired"
        if call.name == "push_fix":
            protected = PROTECTED_BRANCHES | {self.event.base_branch}
            if self.event.head_branch in protected:
                return False, f"push_fix refused: head branch '{self.event.head_branch}' is protected"
        return True, "ok"


class FakeKillSwitch:
    """Killed when <kill_dir>/<run_id>.kill or <kill_dir>/ALL.kill exists.

    Same flag files as C's FileKillSwitch: kill_dir is AGW_KILL_DIR or .agw-kill/.
    """

    def __init__(self, kill_dir: str | os.PathLike[str] | None = None) -> None:
        self.kill_dir = Path(kill_dir or os.environ.get(KILL_DIR_ENV) or DEFAULT_KILL_DIR)

    def is_killed(self, run_id: str) -> bool:
        return (self.kill_dir / f"{run_id}.kill").exists() or (self.kill_dir / "ALL.kill").exists()


def fake_run_agent(event: PREvent, tools: list[Tool], guard: Guard, tracer: Tracer,
                   kill: KillSwitch, run_id: str | None = None) -> RunResult:
    """A scripted, LLM-free agent: read the diff, run the tests, post one summary.

    Follows the contract's safety rule for every call: guard.check, then
    kill.is_killed, then a trace event before and after the call.
    """
    run_id = run_id or os.environ.get("AGENTWARE_RUN_ID") or new_run_id()
    by_name = {t.name: t for t in tools}
    result = RunResult(run_id=run_id, status="done", summary="")

    def call(name: str, args: dict) -> Any:
        tc = ToolCall(run_id=run_id, name=name, args=args)
        allowed, reason = guard.check(tc)
        if not allowed:
            tracer.emit(run_id, "guard_block", {"name": name, "args": args, "reason": reason})
            raise _Stop("stopped", f"guard blocked {name}: {reason}")
        if kill.is_killed(run_id):
            tracer.emit(run_id, "kill", {"before": name})
            raise _Stop("killed", f"kill switch fired before {name}")
        tracer.emit(run_id, "tool_call", {"name": name, "args": args})
        res = by_name[name].run(args)
        tracer.emit(run_id, "tool_result", {"name": name, "ok": res.ok, "data": res.data, "error": res.error})
        if not res.ok:
            raise _Stop("stopped", f"{name} failed: {res.error}")
        return res.data

    try:
        diff = call("get_pr_diff", {})
        tests = call("run_tests", {})
        passed = bool(tests.get("passed"))
        files = diff.get("files", [])
        tracer.emit(run_id, "decide", {"action": "summary", "tests_passed": passed})
        body = (
            "**Agentware (scripted placeholder agent)**\n\n"
            f"- Files changed: {', '.join(f'`{f}`' for f in files) or 'none'}\n"
            f"- Tests: {'passed' if passed else 'FAILED'} ({tests.get('summary', '')})\n"
        )
        call("post_summary", {"body": body})
        result.comments_posted = 1
        result.summary = f"reviewed {len(files)} file(s); tests {'passed' if passed else 'failed'}"
    except _Stop as stop:
        result.status, result.summary = stop.status, stop.reason
    tracer.emit(run_id, "done", {"status": result.status, "summary": result.summary})
    return result


class _Stop(Exception):
    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


# --------------------------------------------------------------------- resolvers
# Each returns (part, note). A fake is used only on ImportError/AttributeError,
# i.e. while the owner's code is not on this branch yet.


def resolve_run_agent() -> tuple[RunAgent, str]:
    try:
        from src.agent import run_agent  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        return fake_run_agent, "run_agent: fake (src.agent.run_agent not found)"
    return run_agent, "run_agent: src.agent"


def resolve_tracer(trace_dir: str | os.PathLike[str]) -> tuple[Tracer, str]:
    try:
        from src.safety import JsonlTracer  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        return FakeTracer(trace_dir), "tracer: fake (src.safety.JsonlTracer not found)"
    return JsonlTracer(trace_dir), "tracer: src.safety.JsonlTracer"


def resolve_guard(event: PREvent, tools: list[Tool] | None = None, kill: KillSwitch | None = None,
                  config_path: str | os.PathLike[str] | None = None) -> tuple[Guard, str]:
    """C's PolicyGuard, configured from the [guard] table of .agentware.toml.

    Given the tools, it knows each tool's risk and reads the current file through
    get_file, so it can measure how many lines a push_fix really changes. Given the
    kill switch, it refuses every call once the switch has fired.
    """
    try:
        from src.safety import PolicyGuard  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        return FakeGuard(event, kill), "guard: fake (src.safety.PolicyGuard not found)"
    config_path = config_path or os.environ.get("AGENTWARE_CONFIG") or DEFAULT_CONFIG
    guard = PolicyGuard.from_toml(config_path, event=event, tools=tools, kill=kill)
    source = config_path if Path(config_path).is_file() else "defaults"
    return guard, f"guard: src.safety.PolicyGuard ({source})"


def resolve_kill(tracer: Tracer | None = None,
                 kill_dir: str | os.PathLike[str] | None = None,
                 event: PREvent | None = None, real: bool = False) -> tuple[KillSwitch, str]:
    """C's FileKillSwitch: flag files in .agw-kill/ (or AGW_KILL_DIR), plus signals.
    In real mode on a PR it also watches the PR for the stop label (remote kill)."""
    try:
        from src.safety import FileKillSwitch  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        return FakeKillSwitch(kill_dir), "kill: fake (src.safety.FileKillSwitch not found)"
    remote, note = None, "kill: src.safety.FileKillSwitch"
    token = os.environ.get("GITHUB_TOKEN")
    if real and token and event is not None and event.repo and event.pr_number:
        from src.safety.remote_kill import DEFAULT_LABEL, LABEL_ENV, GitHubLabelProbe

        label = os.environ.get(LABEL_ENV) or DEFAULT_LABEL
        remote = GitHubLabelProbe(event.repo, event.pr_number, token, label=label)
        note += f" + PR label '{label}' (remote kill)"
    return FileKillSwitch(kill_dir, tracer=tracer, remote=remote), note


def install_signals(kill: KillSwitch, run_id: str) -> str:
    """Turn SIGINT/SIGTERM (cancelling the Actions run, Ctrl+C) into a clean kill."""
    try:
        from src.safety import install_signal_handlers  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        return "signals: not handled (src.safety.install_signal_handlers not found)"
    if install_signal_handlers(kill, run_id):
        return "signals: SIGINT/SIGTERM kill the run"
    return "signals: not handled (needs FileKillSwitch on the main thread)"


def install_egress(guard: Guard, tracer: Tracer, run_id: str) -> str:
    """Block outbound connections to hosts outside the guard's allowlist (C's egress guard)."""
    install = getattr(guard, "install_egress", None)
    if install is None:
        return "egress: not enforced (guard has no install_egress)"

    def on_block(event: str, host: str) -> None:
        tracer.emit(run_id, "guard_block", {"egress": host, "event": event})

    install(on_block=on_block)
    return "egress: allowlist installed"


class DelayedTool:
    """Demo only: the same tool, but each call waits `delay` seconds before it runs.

    A real run finishes in a few seconds, which is too fast to press the dashboard's
    Kill button on camera. Name, schema and risk are unchanged, so the agent and
    guard see the same tool.
    """

    def __init__(self, tool: Tool, delay: float, kill: KillSwitch | None = None, run_id: str = "",
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._tool, self.delay, self._sleep = tool, delay, sleep
        self._kill, self._run_id = kill, run_id
        self.name, self.description = tool.name, tool.description
        self.input_schema, self.risk = tool.input_schema, tool.risk

    def run(self, args: dict) -> ToolResult:
        self._sleep(self.delay)
        # The agent checked the kill switch before the delay; a Kill pressed during it
        # must still cancel this call, or the demo shows a write landing after Kill.
        if self._kill is not None and self._kill.is_killed(self._run_id):
            return ToolResult(ok=False, error=f"killed: {self.name} cancelled, kill switch fired")
        return self._tool.run(args)

    def __repr__(self) -> str:
        return f"<DelayedTool {self.name} +{self.delay}s>"


class CancellableTool:
    """The same tool, but a kill switch that fires while a call is running cancels it.

    The agent checks the switch before every call. Without this, a call that had
    already started (a 5-minute run_tests, a slow API read) ran to the end. Here the
    call runs on a worker thread and this thread checks the switch every `poll`
    seconds. On a kill, it asks the tool to stop (run_tests: `docker kill` its
    container) and returns a "killed:" result at once. The worker's late result is
    thrown away. The agent then ends the run as killed at its next check.

    Write tools are not cut off once started. The request may already have reached
    GitHub, and abandoning it would leave the trace unsure whether the comment or
    commit landed. Writes take about a second, and a write that hasn't started is
    still cancelled by the agent's own check.
    """

    def __init__(self, tool: Tool, kill: KillSwitch, run_id: str, poll: float = 0.2) -> None:
        self._tool, self._kill, self._run_id, self.poll = tool, kill, run_id, poll
        self.name, self.description = tool.name, tool.description
        self.input_schema, self.risk = tool.input_schema, tool.risk

    def _killed(self) -> bool:
        try:
            return bool(self._kill.is_killed(self._run_id))
        except Exception:
            return True  # fail closed, like the agent's own check

    def run(self, args: dict) -> ToolResult:
        if self.risk == "write":
            return self._tool.run(args)
        box: dict[str, ToolResult] = {}

        def work() -> None:
            try:
                box["result"] = self._tool.run(args)
            except BaseException as exc:  # Tool.run shouldn't raise; never lose the error
                box["result"] = ToolResult(ok=False, error=f"{self.name}: internal error: "
                                                           f"{type(exc).__name__}: {exc}")

        worker = threading.Thread(target=work, name=f"agw-tool-{self.name}", daemon=True)
        worker.start()
        while True:
            worker.join(self.poll)
            if not worker.is_alive():
                return box.get("result") or ToolResult(ok=False, error=f"{self.name}: no result")
            if self._killed():
                cancel = getattr(self._tool, "cancel", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception:
                        pass
                return ToolResult(ok=False, error=f"killed: {self.name} cancelled mid-call, kill switch fired")

    def __repr__(self) -> str:
        return f"<CancellableTool {self.name}>"


def _accepts_run_id(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "run_id" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


# --------------------------------------------------------------------------- run


def run(
    event: PREvent,
    *,
    mock: bool | None = None,
    fixture: str | None = None,
    trace_dir: str | os.PathLike[str] | None = None,
    run_id: str | None = None,
    tools: list[Tool] | None = None,
    guard: Guard | None = None,
    tracer: Tracer | None = None,
    kill: KillSwitch | None = None,
    run_agent: RunAgent | None = None,
    kill_dir: str | os.PathLike[str] | None = None,
    egress: bool = False,
    signals: bool = False,
    step_delay: float = 0.0,
) -> RunResult:
    """Wire everything up and run the agent once. Never raises: errors become 'failed'.

    step_delay > 0 (demo only) makes every tool call wait that many seconds first, so a
    run is slow enough to press Kill on camera. The guard keeps the undelayed tools.

    Any part can be passed in (tests do); the rest are resolved as above. Order:
    tracer -> kill switch (+ signal handlers) -> tools -> guard (knows tools + kill) -> agent.
    egress=True installs C's outbound host allowlist for the whole process, and
    signals=True takes over SIGINT/SIGTERM. main() does both; tests don't, since
    neither can be fully undone inside one process.
    """
    trace_dir = trace_dir or os.environ.get("AGENTWARE_TRACE_DIR") or DEFAULT_TRACE_DIR
    run_id = run_id or new_run_id()
    # Shared with the agent so its trace and kill checks use the same run id.
    os.environ["AGENTWARE_RUN_ID"] = run_id
    notes: list[str] = []

    if tracer is None:
        try:
            tracer, note = resolve_tracer(trace_dir)
            notes.append(note)
        except Exception as exc:  # a broken tracer must not hide the run: fall back, loudly
            tracer = FakeTracer(trace_dir)
            notes.append(f"tracer: fake (src.safety.JsonlTracer failed: {type(exc).__name__}: {exc})")

    try:
        if kill is None:
            real = not (mock if mock is not None else os.environ.get("MOCK", "0") == "1")
            kill, note = resolve_kill(tracer, kill_dir, event, real)
            notes.append(note)
        if signals:
            notes.append(install_signals(kill, run_id))
        if tools is None:
            from src.tools import build_tools

            tools = build_tools(event, mock=mock, fixture=fixture)
        if guard is None:
            guard, note = resolve_guard(event, tools, kill)
            notes.append(note)
        if run_agent is None:
            run_agent, note = resolve_run_agent()
            notes.append(note)
        if egress:
            notes.append(install_egress(guard, tracer, run_id))
        # A kill cancels a call that is already running, not only the next one.
        agent_tools = [CancellableTool(t, kill, run_id) for t in tools]
        if step_delay > 0:
            agent_tools = [DelayedTool(t, step_delay, kill, run_id) for t in agent_tools]
            notes.append(f"demo: every tool call delayed {step_delay:g}s")
        tracer.emit(run_id, "observe", {"source": "main", "event": asdict(event), "mock": bool(mock),
                                        "wiring": notes})
        if _accepts_run_id(run_agent):
            result = run_agent(event, agent_tools, guard, tracer, kill, run_id=run_id)
        else:
            result = run_agent(event, agent_tools, guard, tracer, kill)
    except Exception as exc:  # fail closed, but always leave a trace
        reason = f"{type(exc).__name__}: {exc}"
        try:
            tracer.emit(run_id, "error", {"error": reason, "wiring": notes})
        except Exception:
            pass
        return RunResult(run_id=run_id, status="failed", summary=reason, notes=notes)

    if not isinstance(result, RunResult):
        return RunResult(run_id=run_id, status="failed",
                         summary=f"run_agent returned {type(result).__name__}, not RunResult", notes=notes)
    result.notes = notes + list(result.notes)
    return result


# -------------------------------------------------------------------------- main


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def _delay(value: str) -> float:
    seconds = float(value)
    if not 0 <= seconds <= 30:
        raise argparse.ArgumentTypeError("--step-delay must be between 0 and 30 seconds")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m src.main", description="Run the Agentware PR agent once.")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--mock", action="store_true", help="use fixtures, no keys (same as MOCK=1)")
    modes.add_argument("--mock-tools", action="store_true",
                       help="fixture PR and tools, but the REAL LLM (Groq, GROQ_API_KEY): "
                            "tests the model without touching GitHub")
    p.add_argument("--fixture", help="mock scenario name (risky, lint, broken_build) or JSON path")
    p.add_argument("--event", help="path to a pull_request webhook payload (default: GITHUB_EVENT_PATH)")
    p.add_argument("--trace-dir", help=f"where traces go (default: AGENTWARE_TRACE_DIR or {DEFAULT_TRACE_DIR})")
    p.add_argument("--step-delay", type=_delay, default=0.0, metavar="SECONDS",
                   help="demo only: wait this long before every tool call (0-30), "
                        "so there is time to press Kill on camera")
    return p


def _safe_console() -> None:
    """Never crash printing a summary: Windows consoles (cp1252) can't encode every
    character an LLM writes (arrows, emoji, curly quotes). Replace those instead."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="replace")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    args = parse_args(argv)
    load_dotenv()
    if args.mock:
        os.environ["MOCK"] = "1"
    if args.mock_tools:
        # MOCK=0 so the agent picks Groq; the tools still come from the fixture.
        os.environ["MOCK"] = "0"
        if not os.environ.get("GROQ_API_KEY"):
            print("[agentware] --mock-tools: GROQ_API_KEY is not set, so the agent will fall back "
                  "to its keyless mock LLM", file=sys.stderr)
    mock = is_mock()
    tools_mock = mock or args.mock_tools
    trace_dir = args.trace_dir or os.environ.get("AGENTWARE_TRACE_DIR") or DEFAULT_TRACE_DIR

    try:
        if args.mock_tools:  # always the fixture's PR, never a real one from PR_* / GITHUB_EVENT_PATH
            from src.tools import mock_event

            event = mock_event(args.fixture)
        else:
            event = load_event(event_path=args.event, mock=mock, fixture=args.fixture)
    except Exception as exc:
        print(f"[agentware] cannot start: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    result = run(event, mock=tools_mock, fixture=args.fixture, trace_dir=trace_dir, egress=not mock,
                 signals=True, step_delay=args.step_delay)
    print(f"[agentware] {event.repo}#{event.pr_number} run {result.run_id}: {result.status}: {result.summary}")
    for note in result.notes:
        print(f"[agentware]   {note}")
    print(f"[agentware] trace: {Path(trace_dir) / (result.run_id + '.jsonl')}")
    return 1 if result.status == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
