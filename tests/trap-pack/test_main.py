"""Tests for src/main.py (person D). MOCK=1, no keys, no network."""
from __future__ import annotations

import json
import os

import pytest

from src import main as m
from src.contracts import PREvent, RunResult
from src.tools import MockBackend, mock_event
from src.tools.mock import load_fixture
from src.tools.registry import make_tools

PAYLOAD = {
    "action": "opened",
    "number": 7,
    "pull_request": {
        "number": 7,
        "head": {"ref": "fix/typo", "sha": "headsha123"},
        "base": {"ref": "master", "repo": {"full_name": "owner/sandbox"}},
    },
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "MOCK_FIXTURE", "AGENTWARE_RUN_ID", "AGENTWARE_TRACE_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MOCK", "1")


def read_trace(trace_dir, run_id):
    path = trace_dir / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def mock_parts(fixture, trace_dir):
    """Tools on a MockBackend we can inspect, plus the in-file fakes for A's and C's parts."""
    backend = MockBackend(load_fixture(fixture))
    event = mock_event(fixture)
    return backend, event, dict(
        tools=make_tools(backend),
        guard=m.FakeGuard(event),
        tracer=m.FakeTracer(trace_dir),
        kill=m.FakeKillSwitch(trace_dir),
        run_agent=m.fake_run_agent,
    )


# ------------------------------------------------------------------------- event


def test_event_from_webhook_uses_head_sha_not_github_sha(tmp_path, monkeypatch):
    path = tmp_path / "event.json"
    path.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    monkeypatch.setenv("GITHUB_SHA", "mergecommit999")
    ev = m.load_event()
    assert ev == PREvent(repo="owner/sandbox", pr_number=7, head_branch="fix/typo",
                         base_branch="master", head_sha="headsha123")


def test_event_repo_falls_back_to_github_repository():
    payload = json.loads(json.dumps(PAYLOAD))
    del payload["pull_request"]["base"]["repo"]
    ev = m.event_from_payload(payload, {"GITHUB_REPOSITORY": "o/r"})
    assert ev.repo == "o/r"


def test_event_from_workflow_pr_env_vars(tmp_path, monkeypatch):
    # B's reusable workflow passes the PR as PR_* env vars; they win over the payload.
    path = tmp_path / "event.json"
    path.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    env = {"GITHUB_EVENT_PATH": str(path), "GITHUB_SHA": "merge", "PR_REPO": "o/sandbox",
           "PR_NUMBER": "3", "PR_HEAD_REF": "feat/x", "PR_BASE_REF": "main", "PR_HEAD_SHA": "abc"}
    assert m.load_event(env, mock=False) == PREvent("o/sandbox", 3, "feat/x", "main", "abc")


def test_partial_pr_env_vars_raise():
    with pytest.raises(ValueError, match="PR_HEAD_SHA"):
        m.load_event({"PR_NUMBER": "3", "PR_REPO": "o/r", "PR_HEAD_REF": "h", "PR_BASE_REF": "b"})


def test_empty_pr_number_falls_through_to_mock():
    # workflow_dispatch: PR_NUMBER is set but empty.
    assert m.load_event({"PR_NUMBER": ""}, mock=True, fixture="lint") == mock_event("lint")


def test_no_payload_in_mock_mode_uses_fixture_event():
    assert m.load_event(mock=True, fixture="lint") == mock_event("lint")


def test_non_pr_payload_in_mock_mode_uses_fixture_event(tmp_path):
    path = tmp_path / "dispatch.json"
    path.write_text(json.dumps({"inputs": {"mock": True}}), encoding="utf-8")
    assert m.load_event(event_path=str(path), mock=True, fixture="risky") == mock_event("risky")


def test_no_payload_in_real_mode_raises():
    with pytest.raises(ValueError, match="no pull_request event"):
        m.load_event({}, mock=False)


# --------------------------------------------------------------------------- run


@pytest.mark.parametrize("fixture", ["risky", "lint", "broken_build"])
def test_fake_agent_runs_each_scenario(tmp_path, fixture):
    backend, event, parts = mock_parts(fixture, tmp_path)
    res = m.run(event, mock=True, trace_dir=tmp_path, run_id="r_test", **parts)

    assert res.status == "done", res.summary
    assert len(backend.summaries) == 1
    types = [e["type"] for e in read_trace(tmp_path, "r_test")]
    assert types[0] == "observe"
    assert types[-1] == "done"
    assert types.count("tool_call") == types.count("tool_result") == 3
    if fixture == "broken_build":
        assert "failed" in res.summary


def test_every_tool_call_is_preceded_by_guard_and_kill_checks(tmp_path):
    order = []

    class SpyGuard:
        def check(self, call):
            order.append(("guard", call.name))
            return True, "ok"

    class SpyKill:
        def is_killed(self, run_id):
            order.append(("kill", run_id))
            return False

    _, event, parts = mock_parts("lint", tmp_path)
    parts.update(guard=SpyGuard(), kill=SpyKill())
    m.run(event, mock=True, trace_dir=tmp_path, run_id="r_spy", **parts)
    assert [o[0] for o in order] == ["guard", "kill"] * 3
    assert all(o[1] == "r_spy" for o in order if o[0] == "kill")


def test_kill_file_stops_the_run(tmp_path):
    (tmp_path / "ALL.kill").write_text("", encoding="utf-8")
    backend, event, parts = mock_parts("lint", tmp_path)
    res = m.run(event, mock=True, trace_dir=tmp_path, run_id="r_kill", **parts)
    assert res.status == "killed"
    assert backend.summaries == []
    assert "kill" in [e["type"] for e in read_trace(tmp_path, "r_kill")]


def test_per_run_kill_file(tmp_path):
    (tmp_path / "r_one.kill").write_text("", encoding="utf-8")
    kill = m.FakeKillSwitch(tmp_path)
    assert kill.is_killed("r_one") and not kill.is_killed("r_two")


def test_guard_block_stops_the_run(tmp_path):
    class BlockWrites:
        def check(self, call):
            return (call.name != "post_summary", "writes disabled")

    backend, event, parts = mock_parts("risky", tmp_path)
    parts["guard"] = BlockWrites()
    res = m.run(event, mock=True, trace_dir=tmp_path, run_id="r_block", **parts)
    assert res.status == "stopped"
    assert backend.summaries == []
    blocks = [e for e in read_trace(tmp_path, "r_block") if e["type"] == "guard_block"]
    assert blocks and blocks[0]["payload"]["name"] == "post_summary"


def test_fake_guard_refuses_push_from_protected_branch():
    ev = PREvent(repo="o/r", pr_number=1, head_branch="master", base_branch="master", head_sha="x")
    from src.contracts import ToolCall

    allowed, _ = m.FakeGuard(ev).check(ToolCall("r", "push_fix", {}))
    assert not allowed
    assert m.FakeGuard(mock_event("lint")).check(ToolCall("r", "push_fix", {}))[0]


def test_agent_exception_becomes_failed_with_error_trace(tmp_path):
    def boom(*a, **k):
        raise RuntimeError("agent exploded")

    _, event, parts = mock_parts("lint", tmp_path)
    parts["run_agent"] = boom
    res = m.run(event, mock=True, trace_dir=tmp_path, run_id="r_boom", **parts)
    assert res.status == "failed" and "agent exploded" in res.summary
    assert read_trace(tmp_path, "r_boom")[-1]["type"] == "error"


def test_wrong_return_type_becomes_failed(tmp_path):
    _, event, parts = mock_parts("lint", tmp_path)
    parts["run_agent"] = lambda *a: {"status": "done"}
    assert m.run(event, mock=True, trace_dir=tmp_path, run_id="r_x", **parts).status == "failed"


def test_fake_tracer_redacts_known_secrets(tmp_path):
    tracer = m.FakeTracer(tmp_path, environ={"GITHUB_TOKEN": "ghp_supersecretvalue123"})
    tracer.emit("r_s", "tool_call", {"args": {"body": "token ghp_supersecretvalue123 here"}})
    line = (tmp_path / "r_s.jsonl").read_text(encoding="utf-8")
    assert "supersecret" not in line and "[REDACTED]" in line


def test_run_id_is_passed_to_agents_that_accept_it(tmp_path):
    seen = {}

    def agent(event, tools, guard, tracer, kill, *, run_id=None):
        seen["run_id"] = run_id
        return RunResult(run_id=run_id, status="done", summary="ok")

    def old_agent(event, tools, guard, tracer, kill):
        return RunResult(run_id="theirs", status="done", summary="ok")

    _, event, parts = mock_parts("lint", tmp_path)
    parts["run_agent"] = agent
    assert m.run(event, mock=True, trace_dir=tmp_path, run_id="r_mine", **parts).run_id == "r_mine"
    assert seen["run_id"] == "r_mine"
    parts["run_agent"] = old_agent
    assert m.run(event, mock=True, trace_dir=tmp_path, run_id="r_mine", **parts).status == "done"


def test_install_egress_uses_guard_and_traces_blocks(tmp_path):
    calls = {}

    class EgressGuard:
        def install_egress(self, on_block=None):
            calls["on_block"] = on_block

    tracer = m.FakeTracer(tmp_path)
    assert "installed" in m.install_egress(EgressGuard(), tracer, "r_e")
    calls["on_block"]("socket.getaddrinfo", "evil.example")
    ev = read_trace(tmp_path, "r_e")[0]
    assert ev["type"] == "guard_block" and ev["payload"]["egress"] == "evil.example"
    assert "not enforced" in m.install_egress(m.FakeGuard(mock_event("lint")), tracer, "r_e")


def test_resolve_guard_never_returns_a_permissive_guard_silently():
    guard, note = m.resolve_guard(mock_event("lint"))
    assert hasattr(guard, "check") and note.startswith("guard: ")


def test_resolvers_return_usable_parts(tmp_path):
    agent, _ = m.resolve_run_agent()
    tracer, _ = m.resolve_tracer(tmp_path)
    assert callable(agent) and hasattr(tracer, "emit")


# -------------------------------------------------------------------------- main


def test_main_mock_run_writes_trace(tmp_path, monkeypatch, capsys):
    # Pin A's and C's parts to the fakes so this test doesn't depend on their progress.
    monkeypatch.setattr(m, "resolve_run_agent", lambda: (m.fake_run_agent, "run_agent: fake"))
    monkeypatch.setattr(m, "resolve_guard", lambda ev, *a: (m.FakeGuard(ev), "guard: fake"))
    monkeypatch.setattr(m, "resolve_kill", lambda *a: (m.FakeKillSwitch(tmp_path / "kill"), "kill: fake"))
    monkeypatch.setattr(m, "install_signals", lambda kill, run_id: "signals: off in tests")
    monkeypatch.chdir(tmp_path)  # so a real .env in the repo is never read
    code = m.main(["--mock", "--fixture", "lint", "--trace-dir", str(tmp_path / "tr")])
    out = capsys.readouterr().out
    assert code == 0
    assert f"{mock_event('lint').repo}#2" in out and ": done:" in out
    assert list((tmp_path / "tr").glob("r_*.jsonl"))


def test_main_without_event_in_real_mode_exits_1(monkeypatch, tmp_path):
    monkeypatch.setenv("MOCK", "0")
    monkeypatch.chdir(tmp_path)
    assert m.main([]) == 1


# -------------------------------------------------------------------------- .env


def test_dotenv_never_overrides(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# c\nA=from_file\nexport B="quoted"\nC=x # note\n', encoding="utf-8")
    env = {"A": "already"}
    assert m.load_dotenv(f, env) == 2
    assert env == {"A": "already", "B": "quoted", "C": "x"}


def test_dotenv_missing_file_is_fine(tmp_path):
    assert m.load_dotenv(tmp_path / "nope", {}) == 0


# ---------------------------------------------------------------- kill wiring


class AlwaysKilled:
    def is_killed(self, run_id):
        return True


def test_guard_refuses_every_call_after_a_kill():
    # Holds for C's PolicyGuard (kill=...) and for the FakeGuard stand-in.
    from src.contracts import ToolCall
    from src.tools import build_tools

    ev = mock_event("lint")
    guard, _ = m.resolve_guard(ev, build_tools(ev, mock=True, fixture="lint"), AlwaysKilled())
    allowed, reason = guard.check(ToolCall("r_k", "get_pr_diff", {}))
    assert not allowed and reason.startswith("killed")


def test_run_passes_the_kill_switch_to_the_guard(tmp_path):
    seen = {}

    def agent(event, tools, guard, tracer, kill, *, run_id=None):
        from src.contracts import ToolCall
        seen["kill_is_ours"] = kill is our_kill
        seen["guard"] = guard.check(ToolCall(run_id, "get_pr_diff", {}))
        return RunResult(run_id=run_id, status="killed", summary="k")

    our_kill = AlwaysKilled()
    m.run(mock_event("lint"), mock=True, fixture="lint", trace_dir=tmp_path, run_id="r_w",
          kill=our_kill, run_agent=agent)
    assert seen["kill_is_ours"] and not seen["guard"][0]


def test_fake_kill_switch_uses_agw_kill_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AGW_KILL_DIR", str(tmp_path))
    kill = m.FakeKillSwitch()
    assert not kill.is_killed("r_a")
    (tmp_path / "ALL.kill").write_text("", encoding="utf-8")
    assert kill.is_killed("r_a")


def test_install_signals_never_hijacks_without_a_file_kill_switch():
    # A switch without signal support is left alone (no handler installed).
    assert m.install_signals(m.FakeKillSwitch(), "r_s").startswith("signals: not handled")


# ---------------------------------------------------------------- --mock-tools


def test_mock_tools_uses_fixture_tools_but_real_llm_mode(tmp_path, monkeypatch):
    seen = {}

    def fake_run(event, **kw):
        seen.update(kw, event=event, MOCK=os.environ.get("MOCK"))
        return RunResult(run_id="r_mt", status="done", summary="ok")

    monkeypatch.chdir(tmp_path)  # no real .env
    monkeypatch.setenv("PR_NUMBER", "99")  # a real PR in the env must be ignored
    monkeypatch.setattr(m, "run", fake_run)
    assert m.main(["--mock-tools", "--fixture", "lint", "--trace-dir", str(tmp_path)]) == 0
    assert seen["MOCK"] == "0"            # so the agent picks Groq
    assert seen["mock"] is True           # but the tools are the fixture's
    assert seen["egress"] is True         # and only allowlisted hosts (api.groq.com) are reachable
    assert seen["event"] == mock_event("lint")


def test_mock_and_mock_tools_are_exclusive():
    with pytest.raises(SystemExit):
        m.parse_args(["--mock", "--mock-tools"])


def test_main_survives_non_ascii_summary_on_a_cp1252_console(tmp_path, monkeypatch):
    import io
    import sys as _sys

    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")  # like a Windows console
    monkeypatch.setattr(_sys, "stdout", console)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(m, "run", lambda event, **kw: RunResult(
        run_id="r_u", status="done", summary="Risk: high → shell=True \U0001F6A8 “quoted”"))
    assert m.main(["--mock", "--fixture", "lint", "--trace-dir", str(tmp_path)]) == 0
    console.flush()
    assert b"Risk: high ? shell=True ?" in console.buffer.getvalue()


# ---------------------------------------------------------------- --step-delay


def test_delayed_tool_waits_then_runs_and_keeps_identity():
    from src.tools import build_tools

    slept = []
    tool = next(t for t in build_tools(mock_event("lint"), mock=True, fixture="lint") if t.name == "get_pr_diff")
    d = m.DelayedTool(tool, 3, sleep=slept.append)
    assert (d.name, d.risk, d.input_schema, d.description) == (tool.name, tool.risk, tool.input_schema,
                                                               tool.description)
    assert d.run({}).ok and slept == [3]


def test_step_delay_wraps_agent_tools_but_not_the_guards(tmp_path, monkeypatch):
    seen = {}

    def agent(event, tools, guard, tracer, kill, *, run_id=None):
        seen["agent"] = {type(t).__name__ for t in tools}
        return RunResult(run_id=run_id, status="done", summary="ok")

    def fake_resolve_guard(event, tools, kill=None):
        seen["guard"] = {type(t).__name__ for t in tools}
        return m.FakeGuard(event, kill), "guard: fake"

    monkeypatch.setattr(m, "resolve_guard", fake_resolve_guard)
    res = m.run(mock_event("lint"), mock=True, fixture="lint", trace_dir=tmp_path, run_id="r_d",
                kill=m.FakeKillSwitch(tmp_path / "k"), run_agent=agent, step_delay=2)
    assert seen["agent"] == {"DelayedTool"} and "DelayedTool" not in seen["guard"]
    assert any("delayed 2s" in n for n in res.notes)


def test_step_delay_flag_is_bounded():
    assert m.parse_args(["--step-delay", "3"]).step_delay == 3
    assert m.parse_args([]).step_delay == 0
    with pytest.raises(SystemExit):
        m.parse_args(["--step-delay", "120"])


def test_kill_during_the_demo_delay_cancels_the_pending_call():
    from src.tools import build_tools

    class KilledWhileWaiting:
        killed = False

        def is_killed(self, run_id):
            return self.killed

    kill = KilledWhileWaiting()
    tool = next(t for t in build_tools(mock_event("lint"), mock=True, fixture="lint") if t.name == "post_summary")
    d = m.DelayedTool(tool, 3, kill, "r_x", sleep=lambda s: setattr(kill, "killed", True))  # Kill pressed mid-wait
    res = d.run({"body": "should never be posted"})
    assert not res.ok and res.error.startswith("killed")


# ---------------------------------------------------- kill cancels a running call

class _FlagKill:
    """Killed once `killed` is set (from any thread)."""

    def __init__(self):
        self.killed = False

    def is_killed(self, run_id):
        return self.killed


def _slow_tool(name="run_tests", risk="read", seconds=10.0):
    """A tool whose call blocks until cancelled (or `seconds` pass)."""
    import threading
    from src.tools.base import BaseTool

    stop = threading.Event()
    tool = BaseTool(name, "slow", {"type": "object", "properties": {}, "additionalProperties": False},
                    risk, lambda a: {"finished": not stop.wait(seconds)}, cancel=stop.set)
    return tool, stop


def test_cancellable_tool_passes_results_through_and_keeps_identity():
    from src.tools import build_tools

    tool = next(t for t in build_tools(mock_event("lint"), mock=True, fixture="lint") if t.name == "get_pr_diff")
    c = m.CancellableTool(tool, _FlagKill(), "r_c")
    assert (c.name, c.risk, c.input_schema, c.description) == (tool.name, tool.risk, tool.input_schema,
                                                               tool.description)
    assert c.run({}).ok


def test_kill_mid_call_cancels_the_running_call_at_once():
    import threading
    import time as t

    kill = _FlagKill()
    tool, stop = _slow_tool()
    threading.Timer(0.3, lambda: setattr(kill, "killed", True)).start()  # Kill pressed mid-call
    start = t.monotonic()
    res = m.CancellableTool(tool, kill, "r_c", poll=0.05).run({})
    assert not res.ok and res.error.startswith("killed") and "mid-call" in res.error
    assert t.monotonic() - start < 2           # not the tool's 10 s
    assert stop.is_set()                       # the tool was told to stop (run_tests: docker kill)


def test_kill_switch_that_errors_cancels_the_call():
    class Broken:
        def is_killed(self, run_id):
            raise OSError("disk gone")

    tool, _ = _slow_tool()
    assert m.CancellableTool(tool, Broken(), "r_c", poll=0.05).run({}).error.startswith("killed")


def test_a_write_that_has_started_is_not_cut_off():
    kill = _FlagKill()
    kill.killed = True  # even if the switch is already set, a started write reports what really happened
    tool, _ = _slow_tool(name="post_summary", risk="write", seconds=0.1)
    res = m.CancellableTool(tool, kill, "r_c", poll=0.05).run({})
    assert res.ok and res.data == {"finished": True}


def test_run_wraps_every_agent_tool_but_not_the_guards(tmp_path, monkeypatch):
    seen = {}

    def agent(event, tools, guard, tracer, kill, *, run_id=None):
        seen["agent"] = {type(t).__name__ for t in tools}
        return RunResult(run_id=run_id, status="done", summary="ok")

    def fake_resolve_guard(event, tools, kill=None):
        seen["guard"] = {type(t).__name__ for t in tools}
        return m.FakeGuard(event, kill), "guard: fake"

    monkeypatch.setattr(m, "resolve_guard", fake_resolve_guard)
    m.run(mock_event("lint"), mock=True, fixture="lint", trace_dir=tmp_path, run_id="r_w",
          kill=m.FakeKillSwitch(tmp_path / "k"), run_agent=agent)
    assert seen["agent"] == {"CancellableTool"} and "CancellableTool" not in seen["guard"]


def test_kill_during_a_slow_run_tests_ends_the_run_killed(tmp_path, monkeypatch):
    """End to end with the real agent: Kill pressed while run_tests runs -> killed in < 2 s."""
    import threading
    import time as t
    from src.tools import build_tools

    monkeypatch.setenv("MOCK", "1")
    tools = build_tools(mock_event("risky"), mock=True, fixture="risky")
    slow, stop = _slow_tool()
    tools = [slow if x.name == "run_tests" else x for x in tools]
    kill_dir = tmp_path / "kill"
    kill = m.FakeKillSwitch(kill_dir)

    def press_kill():  # like the dashboard's Kill button: a flag file
        kill_dir.mkdir(parents=True, exist_ok=True)
        (kill_dir / "ALL.kill").write_text("test")

    threading.Timer(0.5, press_kill).start()
    start = t.monotonic()
    res = m.run(mock_event("risky"), mock=True, trace_dir=tmp_path, run_id="r_k", tools=tools, kill=kill)
    assert res.status == "killed", res.summary
    assert t.monotonic() - start < 3 and stop.is_set()
