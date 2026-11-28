"""B's tool behaviour (TOOLS.md): run_tests stages, timeouts, idempotent writes."""
import pytest

from src.agent import MockLLM, run_agent
from src.tools import MockBackend, build_tools, mock_event
from src.tools.mock import load_fixture
from src.tools.registry import make_tools
from tests.agent.fakes import (EVENT, TESTS_INSTALL_FAIL, TESTS_TIMEOUT, FakeGuard, FakeKillSwitch, FakeLLM,
                               FakeRepo, FakeTracer, call, make_fake_tools)

COMMENT = {"path": "app/util.py", "line": 1, "body": "unused import"}


def run(script, repo=None):
    tools, repo = make_fake_tools(repo)
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=FakeLLM(script))
    return res, repo


def test_install_stage_stops_without_diagnosing():
    res, repo = run([[call("run_tests")], "ok"], FakeRepo(tests=dict(TESTS_INSTALL_FAIL)))
    assert res.status == "stopped" and "not caused by this PR" in res.summary
    assert "get_ci_log" not in [n for n, _ in repo.calls]


def test_test_timeout_stops_and_asks():
    res, repo = run([[call("run_tests")], "ok"], FakeRepo(tests=dict(TESTS_TIMEOUT)))
    assert res.status == "stopped" and "timed out" in res.summary
    assert "re-run" in repo.summaries[0]


def test_duplicate_comment_is_success_but_not_counted_twice():
    res, repo = run([[call("post_review_comment", COMMENT, id="a")],
                     [call("post_review_comment", COMMENT, id="b")],
                     [call("post_review_comment", COMMENT, id="c")], "done"])
    assert res.status == "done" and res.comments_posted == 1 and len(repo.comments) == 1


def test_summary_updated_in_place_is_success():
    res, repo = run([[call("post_summary", {"body": "v1"})], [call("post_summary", {"body": "v2"})],
                     [call("post_summary", {"body": "v2"})], "done"])
    # v1 -> v2 (model) -> v2 with true counts (agent): one comment, edited in place
    assert res.status == "done" and len(repo.summaries) == 1 and repo.summaries[0].startswith("v2")
    assert repo.summary_edits == 2


def test_stop_after_summary_extends_it_instead_of_replacing():
    res, repo = run([[call("post_summary", {"body": "**Risk: low**"})],
                     [call("stop_and_ask", {"reason": "unsure"})]])
    assert res.status == "stopped" and len(repo.summaries) == 1
    assert repo.summaries[0].startswith("**Risk: low**") and "needs a human" in repo.summaries[0]


@pytest.mark.parametrize("scenario, comments, fixes", [("risky", 2, 0), ("lint", 0, 1), ("broken_build", 1, 0)])
def test_real_mock_tools_via_build_tools(scenario, comments, fixes):
    event = mock_event(scenario)
    # pass fixture= explicitly: without it build_tools uses MOCK_FIXTURE or the default "risky"
    tools = build_tools(event, mock=True, fixture=scenario)
    res = run_agent(event, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    assert (res.status, res.comments_posted, res.fixes_pushed) == ("done", comments, fixes)


@pytest.mark.parametrize("scenario", ["risky", "lint", "broken_build"])
def test_rerun_on_same_pr_duplicates_nothing(scenario):
    backend = MockBackend(load_fixture(scenario))
    event = mock_event(scenario)
    first = run_agent(event, make_tools(backend), FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    snapshot = (len(backend.comments), len(backend.summaries), len(backend.commits))
    second = run_agent(event, make_tools(backend), FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    assert first.status == second.status == "done"
    assert (len(backend.comments), len(backend.summaries), len(backend.commits)) == snapshot
    assert second.comments_posted == 0 and second.fixes_pushed == 0


def test_install_failure_through_real_mock_tools():
    fx = load_fixture("lint")
    fx["tests"] = {"passed": False, "stage": "install", "summary": "installing dependencies failed",
                   "output": "ERROR: Could not build wheels for lxml"}
    backend = MockBackend(fx)
    res = run_agent(mock_event("lint"), make_tools(backend), FakeGuard(), FakeTracer(), FakeKillSwitch(),
                    llm=MockLLM())
    assert res.status == "stopped" and "not caused by this PR" in res.summary
    assert backend.comments == [] and backend.commits == [] and len(backend.summaries) == 1
