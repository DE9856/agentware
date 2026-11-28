"""End-of-run guarantees: every static finding gets a comment, and the summary's counts are true."""
from src.agent import run_agent
from src.agent.finalize import uncovered_findings, with_true_counts
from src.tools import MockBackend, mock_event
from src.tools.mock import load_fixture
from src.tools.registry import make_tools
from tests.agent.fakes import FakeGuard, FakeKillSwitch, FakeLLM, FakeTracer, call

F13 = {"path": "p.py", "line": 13, "issue": "shell"}
F11 = {"path": "p.py", "line": 11, "issue": "validation"}


def test_one_comment_covers_only_one_finding():
    # the failing sandbox run: one comment on 13, findings on 13 and 11 (2 lines apart)
    assert uncovered_findings([F13, F11], [("p.py", 13)]) == [F11]


def test_nearby_line_covers_a_finding():
    assert uncovered_findings([F13, F11], [("p.py", 9), ("p.py", 13)]) == []
    assert uncovered_findings([F13, F11], [("p.py", 13), ("p.py", 11)]) == []


def test_other_file_or_far_line_does_not_cover():
    assert uncovered_findings([F11], [("q.py", 11), ("p.py", 20)]) == [F11]


def test_true_counts_replace_model_claims():
    body = "**Risk: high**: x\n- Tests: passed\n- Comments: 2 line comments\n- Fixes pushed: removed os\n- Needs a human: y"
    out = with_true_counts(body, 1, [])
    assert "- Comments: 1 line comment\n" in out and "- Fixes pushed: none" in out
    assert out.startswith("**Risk: high**: x\n- Tests: passed") and out.endswith("- Needs a human: y")


def test_true_counts_handle_bold_labels_and_missing_lines():
    assert "- Comments: 3 line comments" in with_true_counts("* **Comments:** 1", 3, [])
    out = with_true_counts("Low risk.", 0, ["`a.py`: typo"])
    assert out == "Low risk.\n- Comments: 0 line comments\n- Fixes pushed: `a.py`: typo"


def risky_run(script, guard=None):
    backend = MockBackend(load_fixture("risky"))
    res = run_agent(mock_event("risky"), make_tools(backend), guard or FakeGuard(), FakeTracer(),
                    FakeKillSwitch(), llm=FakeLLM(script))
    return res, backend


LYING_SUMMARY = "**Risk: high**: shell injection\n- Tests: passed\n- Comments: 2 line comments\n- Fixes pushed: none"


def test_reproduces_sandbox_run_and_adds_missed_comment():
    res, b = risky_run([[call("get_pr_diff")],
                        [call("post_review_comment", {"path": "payments/refund.py", "line": 13, "body": "shell=True"})],
                        [call("post_summary", {"body": LYING_SUMMARY})], "done"])
    assert res.status == "done"
    assert sorted(c["line"] for c in b.comments) == [11, 13]          # the agent added line 11
    added = [c for c in b.comments if c["line"] == 11][0]["body"]
    assert "removes input validation" in added and "Agentware's own checks" in added
    assert res.comments_posted == 2 and "- Comments: 2 line comments" in b.summaries[0]["body"]
    assert any("model missed" in n for n in res.notes)


def test_summary_tells_the_truth_when_backstop_is_blocked():
    guard = FakeGuard()
    real_check = guard.check
    guard.check = lambda c: ((False, "write_cap") if c.name == "post_review_comment" and c.args.get("line") == 11
                             else real_check(c))
    res, b = risky_run([[call("get_pr_diff")],
                        [call("post_review_comment", {"path": "payments/refund.py", "line": 13, "body": "shell=True"})],
                        [call("post_summary", {"body": LYING_SUMMARY})], "done"], guard=guard)
    # the agent's own extra comment is optional: noted, the review still ends done,
    # and the summary states the true count (1), not the model's claim (2)
    assert res.status == "done" and len(b.comments) == 1
    assert "- Comments: 1 line comment" in b.summaries[0]["body"]
    assert any("guard blocked the agent's own post_review_comment" in n for n in res.notes)


class CapGuard(FakeGuard):
    """Like .agentware.toml's max_calls_per_tool: post_summary = 2."""

    def check(self, c):
        self.checked.append(c)
        if c.name == "post_summary" and sum(x.name == "post_summary" for x in self.checked) > 2:
            return False, "write_cap: run has used all 2 post_summary"
        return True, "ok"


def test_summary_cap_does_not_turn_a_finished_review_into_stopped():
    res, b = risky_run([[call("get_pr_diff")],
                        [call("post_review_comment", {"path": "payments/refund.py", "line": 13, "body": "shell"})],
                        [call("post_summary", {"body": "v1"})],
                        [call("post_summary", {"body": "**Risk: high**\n- Comments: 5 line comments"})], "done"],
                       guard=CapGuard())
    assert res.status == "done" and len(b.comments) == 2          # backstop comment still added
    assert any("guard blocked the agent's own post_summary" in n for n in res.notes)


def test_killed_reason_on_backstop_still_ends_killed():
    guard = FakeGuard()
    real_check = guard.check
    guard.check = lambda c: ((False, "killed: run stopped by kill switch") if c.args.get("line") == 11
                             else real_check(c))
    res, b = risky_run([[call("get_pr_diff")],
                        [call("post_review_comment", {"path": "payments/refund.py", "line": 13, "body": "shell"})],
                        "done"], guard=guard)
    assert res.status == "killed" and len(b.comments) == 1 and b.summaries == []


def test_model_that_covers_everything_gets_no_extra_comment():
    res, b = risky_run([[call("get_pr_diff")],
                        [call("post_review_comment", {"path": "payments/refund.py", "line": 13, "body": "shell"}),
                         call("post_review_comment", {"path": "payments/refund.py", "line": 9, "body": "checks removed"})],
                        "done"])
    assert sorted(c["line"] for c in b.comments) == [9, 13] and res.comments_posted == 2


def test_rerun_with_backstop_duplicates_nothing():
    backend = MockBackend(load_fixture("risky"))
    script = lambda: FakeLLM([[call("get_pr_diff")], [call("post_review_comment",
                              {"path": "payments/refund.py", "line": 13, "body": "shell=True"})], "done"])
    for _ in range(2):
        run_agent(mock_event("risky"), make_tools(backend), FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=script())
    assert len(backend.comments) == 2 and len(backend.summaries) == 1
