"""Tests for src/main.py (person D). MOCK=1, no keys, no network."""
from __future__ import annotations

import json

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
    (tmp_path / "STOP.kill").write_text("", encoding="utf-8")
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


def test_resolvers_return_usable_parts(tmp_path):
    agent, _ = m.resolve_run_agent()
    tracer, _ = m.resolve_tracer(tmp_path)
    assert callable(agent) and hasattr(tracer, "emit")


# -------------------------------------------------------------------------- main


def test_main_mock_run_writes_trace(tmp_path, monkeypatch, capsys):
    # Pin A's and C's parts to the fakes so this test doesn't depend on their progress.
    monkeypatch.setattr(m, "resolve_run_agent", lambda: (m.fake_run_agent, "run_agent: fake"))
    monkeypatch.setattr(m, "resolve_guard", lambda ev: (m.FakeGuard(ev), "guard: fake"))
    monkeypatch.setattr(m, "resolve_kill", lambda d: (m.FakeKillSwitch(d), "kill: fake"))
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
