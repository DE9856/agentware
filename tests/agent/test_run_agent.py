import json

from src.agent import MockLLM, run_agent
from src.tools import build_tools, mock_event
from tests.agent.fakes import (EVENT, TESTS_FAIL, FakeGuard, FakeKillSwitch, FakeLLM, FakeRepo,
                               FakeTracer, call, make_fake_tools)

FIXED = 'def greet(name):\n    # receive the name and greet\n    return "hi " + name\n\n'


def run(script, repo=None, guard=None, kill=None, **kw):
    tools, repo = make_fake_tools(repo)
    tracer, llm = FakeTracer(), FakeLLM(script)
    res = run_agent(EVENT, tools, guard or FakeGuard(), tracer, kill or FakeKillSwitch(), llm=llm, **kw)
    return res, repo, tracer, llm


def last_tool_message(llm):
    return json.loads([m for m in llm.seen[-1] if m["role"] == "tool"][-1]["content"])


def test_fakes_cover_all_seven_contract_tools():
    tools, _ = make_fake_tools()
    assert [t.name for t in tools] == ["get_pr_diff", "get_file", "run_tests", "get_ci_log",
                                       "post_review_comment", "post_summary", "push_fix"]
    assert {t.name for t in tools if t.risk == "write"} == {"post_review_comment", "post_summary", "push_fix"}


def test_end_to_end_review_on_fakes():
    res, repo, tracer, _ = run([
        [call("get_pr_diff")],
        [call("run_tests"), call("get_file", {"path": "app/util.py"})],
        [call("post_review_comment", {"path": "app/util.py", "line": 3, "body": "Typo: recieve"})],
        [call("push_fix", {"path": "app/util.py", "new_content": FIXED, "message": "fix typo"})],
        [call("post_summary", {"body": "Low risk."})],
        "Reviewed.",
    ])
    # the posted summary (not "Reviewed."), with the real counts written in by the agent
    assert res.status == "done" and res.summary == repo.summaries[0]
    assert res.summary == "Low risk.\n- Comments: 1 line comment\n- Fixes pushed: `app/util.py`: fix typo"
    assert res.run_id.startswith("run-")
    assert (res.comments_posted, res.fixes_pushed) == (1, 1)
    assert repo.files["app/util.py"] == FIXED and len(repo.summaries) == 1
    types = tracer.types()
    assert types[0] == "observe" and types[-1] == "done"
    # 6 LLM calls + internal get_file (trivial-fix check) + internal post_summary (true counts)
    assert types.count("tool_call") == types.count("tool_result") == 8


def test_tool_error_is_passed_back_to_llm():
    res, repo, _, llm = run([
        [call("post_review_comment", {"path": "app/util.py", "line": 99, "body": "x"})],
        "ok",
    ])
    assert res.status == "done" and res.comments_posted == 0 and repo.comments == []
    msg = last_tool_message(llm)
    assert msg["ok"] is False and "not part of the diff" in msg["error"]


def test_failing_tests_are_returned_as_data():
    _, _, _, llm = run([[call("run_tests")], "ok"], repo=FakeRepo(tests=dict(TESTS_FAIL)))
    assert last_tool_message(llm)["data"]["passed"] is False


def test_unknown_tool_gives_error_not_crash():
    res, _, _, llm = run([[call("rm_rf")], "ok"])
    assert res.status == "done" and "unknown tool" in last_tool_message(llm)["error"]


def test_guard_block_stops_run_before_tool_runs():
    res, repo, tracer, _ = run(
        [[call("push_fix", {"path": "app/util.py", "new_content": "x", "message": "m"})]],
        guard=FakeGuard(block={"push_fix"}))
    assert res.status == "stopped" and repo.commits == [] and "guard_block" in tracer.types()
    assert "push_fix" not in [n for n, _ in repo.calls]


def test_kill_switch_before_first_step():
    res, repo, tracer, llm = run([[call("get_pr_diff")]], kill=FakeKillSwitch(kill_after=0))
    assert res.status == "killed" and repo.calls == [] and llm.seen == []
    assert "kill" not in tracer.types()  # the kill switch writes that event, not the agent
    assert tracer.events[-1][1] == "done" and tracer.events[-1][2]["status"] == "killed"


def test_kill_switch_cancels_pending_calls():
    # check 1: loop start, check 2: before first call, check 3: before second call -> killed
    res, repo, _, _ = run([[call("get_pr_diff"), call("post_summary", {"body": "x"})]],
                          kill=FakeKillSwitch(kill_after=2))
    assert res.status == "killed" and repo.summaries == []


def test_step_limit_stops_run():
    res, _, _, _ = run([[call("get_pr_diff")]] * 10, max_steps=3)
    assert res.status == "stopped" and "step limit" in res.summary


def test_llm_exception_fails_cleanly():
    res, _, tracer, _ = run([RuntimeError("groq down")])
    assert res.status == "failed" and "groq down" in res.summary
    assert tracer.types()[-2:] == ["error", "done"]


def test_untrusted_diff_is_not_in_system_prompt():
    _, _, _, llm = run([[call("get_pr_diff")], "ok"])
    system = llm.seen[0][0]
    assert system["role"] == "system" and "untrusted" in system["content"].lower()


def test_default_mock_llm_runs_without_keys(monkeypatch):
    monkeypatch.setenv("MOCK", "1")
    tools, repo = make_fake_tools()
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch())
    assert res.status == "done" and len(repo.summaries) == 1


def test_runs_on_real_mock_tools_from_b():
    event = mock_event("lint")
    tools = build_tools(event, mock=True, fixture="lint")
    res = run_agent(event, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    assert res.status == "done"


def test_run_summary_is_latest_posted_summary():
    res, repo, _, _ = run([[call("post_summary", {"body": "v1"})], [call("post_summary", {"body": "**Risk: low** v2"})],
                           "Reviewed."])
    assert res.summary == repo.summaries[0] and res.summary.startswith("**Risk: low** v2")


def test_run_summary_falls_back_to_final_answer_without_summary_tool():
    tools, _ = make_fake_tools()
    tools = [t for t in tools if t.name != "post_summary"]
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=FakeLLM(["Reviewed."]))
    assert res.summary == "Reviewed."


def test_run_summary_when_final_answer_is_auto_posted():
    res, repo, _, _ = run(["**Risk: medium**: rename breaks imports"])
    assert res.summary == repo.summaries[0]
    assert res.summary.startswith("**Risk: medium**: rename breaks imports")


def test_tool_results_carry_internal_flag_like_their_calls():
    new = make_fake_tools()[1].files["app/util.py"].replace("recieve", "receive")
    _, _, tracer, _ = run([[call("push_fix", {"path": "app/util.py", "new_content": new, "message": "typo"})], "ok"])
    pairs = [(p["name"], p["internal"]) for _, t, p in tracer.events if t == "tool_result"]
    assert ("get_file", True) in pairs and ("push_fix", False) in pairs
    calls = [(p["name"], p["internal"]) for _, t, p in tracer.events if t == "tool_call"]
    assert sorted(calls) == sorted(pairs)  # every result matches its call's flag (nesting changes order)
