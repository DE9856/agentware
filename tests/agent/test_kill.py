"""Kill switch handling (C's contract): killed when kill.is_killed(run_id) is True OR when a
Guard block reason starts with "killed:". After a kill nothing more is posted."""
from src.agent import run_agent
from tests.agent.fakes import EVENT, FakeGuard, FakeKillSwitch, FakeLLM, FakeTracer, call, make_fake_tools


class KillingGuard(FakeGuard):
    """Like C's PolicyGuard after the switch fires: every call from check N on is refused."""

    def __init__(self, kill_from_check: int):
        super().__init__()
        self.kill_from_check = kill_from_check

    def check(self, call):
        self.checked.append(call)
        if len(self.checked) >= self.kill_from_check:
            return False, "killed: run stopped by kill switch"
        return True, "ok"


class BrokenKillSwitch:
    def is_killed(self, run_id):
        raise OSError("flag dir unreadable")


def run(script, guard=None, kill=None):
    tools, repo = make_fake_tools()
    tracer = FakeTracer()
    res = run_agent(EVENT, tools, guard or FakeGuard(), tracer, kill or FakeKillSwitch(), llm=FakeLLM(script))
    return res, repo, tracer


def test_guard_killed_reason_ends_run_as_killed_without_posting():
    res, repo, tracer = run([[call("get_pr_diff")], [call("post_review_comment",
                            {"path": "app/util.py", "line": 1, "body": "x"})], "done"], guard=KillingGuard(2))
    assert res.status == "killed"
    assert repo.comments == [] and repo.summaries == []  # no stop summary after a kill
    assert any(n.startswith("killed: killed: run stopped") for n in res.notes)
    assert tracer.events[-1][2]["status"] == "killed"


def test_guard_killed_during_internal_call_is_killed():
    # the trivial-fix check's internal get_file is the call that gets refused
    new = make_fake_tools()[1].files["app/util.py"].replace("recieve", "receive")
    res, repo, _ = run([[call("push_fix", {"path": "app/util.py", "new_content": new, "message": "m"})]],
                       guard=KillingGuard(2))
    assert res.status == "killed" and repo.commits == []


def test_kill_switch_that_errors_fails_closed():
    res, repo, _ = run([[call("get_pr_diff")]], kill=BrokenKillSwitch())
    assert res.status == "killed" and repo.calls == []
    assert any("kill switch check failed (OSError)" in n for n in res.notes)


def test_kill_while_posting_stop_summary_is_killed_not_a_crash():
    # checks: 1 loop start, 2 before stop summary -> killed while stopping
    res, repo, _ = run([[call("stop_and_ask", {"reason": "unsure"})]], kill=FakeKillSwitch(kill_after=1))
    assert res.status == "killed" and repo.summaries == []


def test_guard_kill_while_posting_stop_summary_is_killed():
    # guard check 1 = run_tests (install failure -> stop), check 2 = stop summary -> "killed:"
    from tests.agent.fakes import TESTS_INSTALL_FAIL, FakeRepo
    tools, repo = make_fake_tools(FakeRepo(tests=dict(TESTS_INSTALL_FAIL)))
    res = run_agent(EVENT, tools, KillingGuard(2), FakeTracer(), FakeKillSwitch(),
                    llm=FakeLLM([[call("run_tests")]]))
    assert res.status == "killed" and repo.summaries == []


def test_kill_at_final_summary_is_killed():
    # final answer with no summary yet -> agent posts one; kill fires right then
    res, repo, _ = run(["all good"], kill=FakeKillSwitch(kill_after=1))
    assert res.status == "killed" and repo.summaries == []


def test_ordinary_guard_block_is_still_stopped():
    res, _, _ = run([[call("push_fix", {"path": "a", "new_content": "b", "message": "m"})]],
                    guard=FakeGuard(block={"push_fix"}, reason="write_cap: too many writes"))
    assert res.status == "stopped"


def test_run_id_is_used_for_kill_checks():
    seen = []

    class Recording(FakeKillSwitch):
        def is_killed(self, run_id):
            seen.append(run_id)
            return False

    tools, _ = make_fake_tools()
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), Recording(), llm=FakeLLM(["ok"]), run_id="run-main-42")
    assert res.run_id == "run-main-42" and set(seen) == {"run-main-42"}
