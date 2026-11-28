"""Step 5: CI log diagnosis."""
from src.agent import diagnose, run_agent, MockLLM
from src.tools import MockBackend
from src.tools.mock import load_fixture
from src.tools.registry import make_tools
from tests.agent.fakes import EVENT, FakeGuard, FakeKillSwitch, FakeLLM, FakeRepo, FakeTracer, call, make_fake_tools

BROKEN = load_fixture("broken_build")
DIFF = BROKEN["diff"]


def test_import_error_from_rename_is_related_with_culprit():
    d = diagnose(BROKEN["tests"], BROKEN["ci_log"], DIFF)
    assert d.category == "import" and d.related is True
    assert "add" in d.symbols and d.culprit == ("calc.py", 1)
    assert any("cannot import name 'add'" in e for e in d.evidence)


def test_install_stage_is_environmental():
    d = diagnose({"passed": False, "stage": "install", "output": "boom"}, "", DIFF)
    assert d.category == "install" and d.related is False and d.environmental


def test_network_error_is_environmental():
    d = diagnose({"passed": False, "output": "requests.exceptions.ConnectionError: Max retries exceeded with url"},
                 "", DIFF)
    assert d.category == "network" and d.related is False


def test_failure_in_untouched_code_is_unrelated():
    out = ("tests/test_billing.py:14: in test_tax\nE   assert compute_tax(10) == 1\n"
           "E   AssertionError\nFAILED tests/test_billing.py::test_tax")
    d = diagnose({"passed": False, "output": out}, "", DIFF)
    assert d.category == "assertion" and d.related is False


def test_failure_pointing_at_changed_file_is_related():
    out = "calc.py:3: in sum_two\nE   TypeError: unsupported operand type(s)"
    d = diagnose({"passed": False, "output": out}, "", DIFF)
    assert d.category == "type" and d.related is True and d.culprit[0] == "calc.py"


def test_no_evidence_is_unknown():
    d = diagnose({"passed": False, "summary": "1 failed", "output": "something went wrong"}, "", DIFF)
    assert d.related is None


def test_syntax_and_lint_categories():
    assert diagnose({"output": "E   SyntaxError: invalid syntax"}).category == "syntax"
    assert diagnose({"output": ""}, "utils/strings.py:1:8: F401 `os` imported but unused").category == "lint"


def test_agent_attaches_diagnosis_and_fetches_ci_log():
    repo = FakeRepo(tests={"passed": False, "summary": "1 error",
                           "output": "E   ImportError: cannot import name 'greet' from 'app.util'"})
    tools, repo = make_fake_tools(repo)
    llm = FakeLLM([[call("get_pr_diff")], [call("run_tests")], "ok"])
    tracer = FakeTracer()
    res = run_agent(EVENT, tools, FakeGuard(), tracer, FakeKillSwitch(), llm=llm)
    assert res.status == "done"
    assert "get_ci_log" in [n for n, _ in repo.calls]
    import json
    msg = json.loads([m for m in llm.seen[-1] if m["role"] == "tool"][-1]["content"])
    assert msg["agent_diagnosis"]["related"] is True and msg["agent_diagnosis"]["category"] == "import"
    assert any("diagnosis" in p for _, t, p in tracer.events if t == "decide")


def test_agent_stops_when_failure_is_unrelated():
    repo = FakeRepo(tests={"passed": False, "summary": "1 failed",
                           "output": "tests/test_billing.py:14: in test_tax\nE   AssertionError"},
                    ci_log="FAILED tests/test_billing.py::test_tax")
    tools, repo = make_fake_tools(repo)
    llm = FakeLLM([[call("run_tests")], [call("post_review_comment",
                   {"path": "app/util.py", "line": 1, "body": "you broke billing"})]])
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert res.status == "stopped" and "not because of this diff" in res.summary
    assert repo.comments == [] and "base branch" in repo.summaries[0]


def test_mock_reviewer_explains_broken_build_on_the_rename():
    backend = MockBackend(load_fixture("broken_build"))
    res = run_agent(EVENT, make_tools(backend), FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    assert res.status == "done" and res.comments_posted == 1 and res.fixes_pushed == 0
    c = backend.comments[0]
    assert c["path"] == "calc.py" and c["line"] == 1 and "cannot import name 'add'" in c["body"]
    assert "caused by this PR" in backend.summaries[0]["body"]
