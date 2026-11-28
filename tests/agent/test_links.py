"""Posted links: GitHub only (C's Guard blocks any other link and that would stop the run)."""
import json

import pytest

from src.agent import SYSTEM_PROMPT, MockLLM, run_agent
from src.agent.untrusted import bad_link_hosts, strip_bad_links
from src.tools import MockBackend
from src.tools.mock import load_fixture
from src.tools.registry import make_tools
from tests.agent.fakes import EVENT, FakeGuard, FakeKillSwitch, FakeLLM, FakeRepo, FakeTracer, call, make_fake_tools


@pytest.mark.parametrize("text, bad", [
    ("see https://evil.example/x?q=1", ["evil.example"]),
    ("![img](//tracker.example/p.png)", ["tracker.example"]),
    ("visit www.example.org", ["www.example.org"]),
    ("https&#58;//evil.example", ["evil.example"]),
    ("https://user@evil.example:8080/a", ["evil.example"]),
    ("https://docs.python.org/3/library/subprocess.html", []),
    ("https://peps.python.org/pep-0008/ and https://pypi.org/project/x", ["pypi.org"]),
    ("https://evil.python.org/x", ["evil.python.org"]),
    ("https://github.com/a/b/pull/1 and https://gist.github.com/x", []),
    ("https://github.com.evil.example/", ["github.com.evil.example"]),
    ("a // b and x//y and no links", []),
])
def test_bad_link_hosts(text, bad):
    assert bad_link_hosts(text) == bad


def test_strip_bad_links_keeps_github():
    out = strip_bad_links("see https://evil.example/x and https://github.com/o/r")
    assert out == "see [link removed] and https://github.com/o/r"


def test_prompt_says_no_external_links():
    assert "Don't link to external sites; refer to docs by name" in SYSTEM_PROMPT


def test_link_in_comment_is_refused_before_guard_and_run_continues():
    tools, repo = make_fake_tools()
    guard = FakeGuard()
    llm = FakeLLM([[call("post_review_comment", {"path": "app/util.py", "line": 1,
                                                 "body": "See https://blog.example/os-tips"})],
                   [call("post_review_comment", {"path": "app/util.py", "line": 1,
                                                 "body": "Unused import; see the os module docs."})], "done"])
    res = run_agent(EVENT, tools, guard, FakeTracer(), FakeKillSwitch(), llm=llm)
    assert res.status == "done" and res.comments_posted == 1
    assert "blog.example" not in json.dumps(repo.comments)
    assert [c.name for c in guard.checked].count("post_review_comment") == 1  # bad one never reached the guard
    first = json.loads([m for m in llm.seen[1] if m["role"] == "tool"][0]["content"])
    assert "refer to docs by name" in first["error"]


def test_link_in_commit_message_is_refused():
    tools, repo = make_fake_tools()
    new = repo.files["app/util.py"].replace("recieve", "receive")
    llm = FakeLLM([[call("push_fix", {"path": "app/util.py", "new_content": new,
                                      "message": "typo, per https://evil.example"})], "done"])
    run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert repo.commits == []


def test_stop_summary_strips_links_from_log_evidence():
    repo = FakeRepo(tests={"passed": False, "summary": "1 failed", "stage": "test", "exit_code": 1,
                           "output": "tests/test_billing.py:3: in t\nE   AssertionError see https://evil.example/x"},
                    ci_log="FAILED tests/test_billing.py::t https://evil.example/log")
    tools, repo = make_fake_tools(repo)
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=FakeLLM([[call("run_tests")]]))
    assert res.status == "stopped" and repo.summaries and "evil.example" not in repo.summaries[0]


def test_mock_reviewer_never_posts_non_github_links():
    fx = load_fixture("broken_build")
    fx["tests"]["output"] += "\nE   see https://evil.example/help for 'add'"
    backend = MockBackend(fx)
    run_agent(EVENT, make_tools(backend), FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    assert "evil.example" not in json.dumps([backend.comments, backend.summaries, backend.commits])
    assert backend.comments  # still commented, with the link removed
