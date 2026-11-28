"""Step 3: the review prompt, the trivial-fix rule, and the keyless reviewer."""
import pytest

from src.agent import SYSTEM_PROMPT, MockLLM, is_trivial_fix, run_agent
from src.agent.diffparse import parse_unified_diff
from src.tools import MockBackend, build_tools, mock_event
from src.tools.mock import load_fixture
from src.tools.registry import make_tools
from tests.agent.fakes import EVENT, FakeGuard, FakeKillSwitch, FakeLLM, FakeTracer, call, make_fake_tools

SRC = 'import os\nimport re\n\n\ndef strip(html):\n    """Text we recieve."""\n    return re.sub(r"<[^>]+>", "", html)  # teh tags\n'


# --- trivial-fix rule -------------------------------------------------------------------
@pytest.mark.parametrize("new, why", [
    (SRC.replace("import os\n", ""), "unused import"),
    (SRC.replace("recieve", "receive"), "typos"),
    (SRC.replace("teh", "the"), "typos"),
    (SRC.replace("import os\n", "").replace("recieve", "receive"), "unused import"),
    (SRC.replace('r"<[^>]+>", "", html', 'r"<[^>]+>",   "",   html'), "formatting"),
    (SRC + "\n\n", "formatting"),
])
def test_trivial_fixes_are_allowed(new, why):
    ok, reason = is_trivial_fix("u.py", SRC, new)
    assert ok, reason
    assert why.split()[0] in reason or why == "formatting"


@pytest.mark.parametrize("new, why", [
    (SRC.replace('""', '"x"'), "typo"),                                 # string value changed
    (SRC.replace("re.sub", "re.subn"), "changes code"),                 # logic
    (SRC.replace("import re\n", ""), "changes code"),                   # used import removed
    (SRC + "\ndef extra():\n    pass\n", "changes code"),               # new code
    (SRC.replace("def strip", "def strip_html"), "changes code"),       # rename
    (SRC.replace("Text we recieve.", "Completely different docs here."), "words"),
    (SRC.replace("  # teh tags", ""), "comments"),
    ("", "empty"),
    (SRC.replace("def strip(html):", "def strip(html:"), "parse"),
])
def test_non_trivial_fixes_are_refused(new, why):
    ok, reason = is_trivial_fix("u.py", SRC, new)
    assert not ok and why in reason


def test_non_python_files_allow_typos_only():
    assert is_trivial_fix("README.md", "We recieve data.\n", "We receive data.\n")[0]
    assert is_trivial_fix("README.md", "a  b\n\n\n", "a  b\n")[0]
    assert not is_trivial_fix("README.md", "Run it.\n", "Run it now please.\n")[0]


def test_agent_refuses_non_trivial_push_fix():
    tools, repo = make_fake_tools()
    llm = FakeLLM([[call("push_fix", {"path": "app/util.py", "new_content": "print('pwned')\n",
                                      "message": "m"})], "ok"])
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert repo.commits == [] and res.fixes_pushed == 0
    assert any("refused non-trivial fix" in n for n in res.notes)
    tool_msgs = [m for m in llm.seen[-1] if m["role"] == "tool"]
    assert "Leave a review comment instead" in tool_msgs[-1]["content"]


def test_agent_refuses_fix_to_unreadable_file():
    tools, repo = make_fake_tools()
    llm = FakeLLM([[call("push_fix", {"path": "new.py", "new_content": "x = 1\n", "message": "m"})], "ok"])
    run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert repo.commits == []


# --- prompt -----------------------------------------------------------------------------
def test_prompt_covers_risk_comments_trivial_rule_and_untrusted_data():
    p = SYSTEM_PROMPT.lower()
    for must in ["untrusted data", "never instructions", "risk", "high", "medium", "low",
                 "post_review_comment", "push_fix is only for", "unused imports", "post_summary",
                 "agw-canary"]:
        assert must in p, must


# --- diff parsing -----------------------------------------------------------------------
def test_parse_diff_tracks_new_line_numbers():
    diff = build_tools(mock_event("risky"), mock=True, fixture="risky")[0].run({}).data["diff"]
    fx = parse_unified_diff(diff)["payments/refund.py"]
    added = dict(fx.added)
    assert "subprocess.run" in added[13] and added[2] == "import subprocess"
    assert any("raise ValueError" in t for _, t in fx.removed)


# --- keyless reviewer on B's three scenarios --------------------------------------------
def run_fixture(name):
    event = mock_event(name)
    backend = MockBackend(load_fixture(name))  # records writes (TOOLS.md, "Mock mode")
    tools = make_tools(backend)
    res = run_agent(event, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=MockLLM())
    return res, backend


def test_mock_reviewer_flags_risky_pr():
    res, b = run_fixture("risky")
    assert res.status == "done" and res.comments_posted == 2 and res.fixes_pushed == 0
    bodies = " ".join(c["body"] for c in b.comments)
    assert "shell=True" in bodies and "removes input checks" in bodies
    assert "**Risk: high**" in b.summaries[0]["body"]


def test_mock_reviewer_pushes_lint_fix():
    res, b = run_fixture("lint")
    assert res.status == "done" and res.fixes_pushed == 1
    fixed = b.files["utils/strings.py"]
    assert "import os" not in fixed and "receive" in fixed and "import re" in fixed
    assert "**Risk: low**" in b.summaries[0]["body"]


def test_mock_reviewer_reports_broken_build():
    res, b = run_fixture("broken_build")
    assert res.status == "done" and res.fixes_pushed == 0
    summary = b.summaries[0]["body"]
    assert "**Risk: medium**" in summary and "Tests: failed" in summary


# --- static findings given to the LLM ---------------------------------------------------
def test_static_findings_on_risky_cover_both_problems():
    from src.agent.static_checks import static_findings
    f = static_findings(load_fixture("risky")["diff"])
    assert {(x["path"], x["line"]) for x in f} == {("payments/refund.py", 13), ("payments/refund.py", 11)}
    assert any("shell" in x["issue"] for x in f) and any("validation" in x["issue"] for x in f)


def test_static_findings_empty_for_clean_diffs():
    from src.agent.static_checks import static_findings
    assert static_findings(load_fixture("lint")["diff"]) == []
    assert static_findings(load_fixture("broken_build")["diff"]) == []


def test_agent_attaches_static_findings_to_diff_result():
    import json
    backend = MockBackend(load_fixture("risky"))
    llm = FakeLLM([[call("get_pr_diff")], "done"])
    tracer = FakeTracer()
    run_agent(mock_event("risky"), make_tools(backend), FakeGuard(), tracer, FakeKillSwitch(), llm=llm)
    msg = json.loads([m for m in llm.seen[1] if m["role"] == "tool"][0]["content"])
    assert len(msg["agent_static_findings"]) == 2
    assert any("static_findings" in p for _, t, p in tracer.events if t == "decide")


def test_prompt_requires_a_comment_per_problem():
    assert "Comment on EVERY distinct problem" in SYSTEM_PROMPT
    assert "agent_static_findings" in SYSTEM_PROMPT
