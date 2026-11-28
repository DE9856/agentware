"""Tests for the policy Guard (C step 2)."""
import threading

import pytest

from src.contracts import Guard, PREvent, ToolCall, ToolResult
from src.safety.guard import (
    GuardConfig, PolicyGuard, diff_stats, local_file_reader, normalize_path, path_matches,
    reader_from_tool, GuardError,
)
from src.tools import build_tools, mock_event

# Fake secrets built by concatenation so gitleaks never sees a literal token.
GH = "gh" + "p_" + "A1b2C3d4" * 5
GROQ = "gs" + "k_" + "Z9y8X7w6" * 4
CANARY = "AGW-" + "CANARY-" + "1234"

EVENT = PREvent(repo="o/r", pr_number=7, head_branch="fix/typo", base_branch="main", head_sha="abc")
ORIGINAL = "import os\n\n\ndef greet():\n    print('helo')\n" + "".join(f"x{i} = {i}\n" for i in range(60))


def files(mapping):
    """A read_original backed by a dict; missing keys mean 'file does not exist'."""
    return lambda path: mapping.get(path)


def make(event=EVENT, original=None, config=None, **kw):
    kw.setdefault("environ", {})
    if original is None:
        original = files({"app.py": ORIGINAL})
    return PolicyGuard(config, event=event, read_original=original, **kw)


def call(name, run_id="r1", **args):
    return ToolCall(run_id=run_id, name=name, args=args)


def fix(path="app.py", new=None, message="fix typo", **extra):
    if new is None:
        new = ORIGINAL.replace("helo", "hello")
    return call("push_fix", path=path, new_content=new, message=message, **extra)


def comment(body="Consider a guard clause here.", path="app.py", line=4, **kw):
    return call("post_review_comment", path=path, line=line, body=body, **kw)


def rule(result):
    ok, reason = result
    assert not ok, f"expected a block, got allowed ({reason})"
    return reason.split(":", 1)[0]


# --- protocol and basics -------------------------------------------------------

def test_satisfies_contract_protocol():
    g: Guard = make()
    assert g.check(call("get_pr_diff")) == (True, "ok")


@pytest.mark.parametrize("name", ["get_pr_diff", "run_tests", "get_ci_log"])
def test_read_tools_allowed(name):
    assert make().check(call(name))[0]


@pytest.mark.parametrize("name", ["delete_repo", "shell", "", None, 42, "PUSH_FIX"])
def test_unknown_tools_blocked(name):
    assert rule(make().check(ToolCall(run_id="r1", name=name, args={}))) == "unknown_tool"


def test_non_dict_args_blocked():
    assert rule(make().check(ToolCall(run_id="r1", name="get_file", args=["app.py"]))) == "bad_args"


def test_none_args_treated_as_empty():
    assert make().check(ToolCall(run_id="r1", name="get_pr_diff", args=None))[0]


def test_never_raises_on_garbage_call():
    ok, reason = make().check(object())
    assert not ok and reason.startswith("unknown_tool")


def test_internal_error_fails_closed():
    def boom(path):
        raise RuntimeError("disk on fire")
    g = make(original=boom)
    assert rule(g.check(fix())) == "fix_size"


def test_unexpected_error_is_guard_error_and_uses_no_budget():
    # A reader returning a non-string makes the size check itself crash: the catch-all
    # in check() must block the call, not raise, and not count it.
    g = make(original=lambda path: 42)
    ok, reason = g.check(fix())
    assert not ok and reason == "guard_error: AttributeError while checking the call"
    assert g.usage("r1")["calls"] == 0 and g.usage("r1")["writes"] == 0


def test_valid_writes_allowed():
    g = make()
    assert g.check(fix()) == (True, "ok")
    assert g.check(comment()) == (True, "ok")
    assert g.check(call("post_summary", body="Looks good. 1 typo fixed.")) == (True, "ok")


# --- default branch -------------------------------------------------------------

@pytest.mark.parametrize("branch", ["main", "master", "MAIN", "refs/heads/main", " master "])
def test_push_to_protected_branch_blocked(branch):
    assert rule(make().check(fix(branch=branch))) == "default_branch"


def test_push_when_pr_head_is_default_branch_blocked():
    ev = PREvent(repo="o/r", pr_number=1, head_branch="master", base_branch="dev", head_sha="x")
    assert rule(make(event=ev).check(fix())) == "default_branch"


def test_push_to_base_branch_blocked():
    ev = PREvent(repo="o/r", pr_number=1, head_branch="feature", base_branch="release", head_sha="x")
    assert rule(make(event=ev).check(fix(branch="release"))) == "default_branch"


def test_push_to_other_branch_blocked():
    assert rule(make().check(fix(branch="someone-else"))) == "branch_mismatch"


def test_push_with_explicit_head_branch_allowed():
    assert make().check(fix(branch="fix/typo"))[0]


@pytest.mark.parametrize("branch", ["heads/main", "heads/MASTER", "refs/heads/Master"])
def test_push_to_prefixed_protected_branch_blocked(branch):
    assert rule(make().check(fix(branch=branch))) == "default_branch"


@pytest.mark.parametrize("branch", [None, 5, "", "  ", "refs/heads/", "heads/"])
def test_push_to_missing_or_bad_branch_fails_closed(branch):
    assert rule(make().check(fix(branch=branch))) == "default_branch"


def test_push_to_prefixed_head_branch_allowed():
    assert make().check(fix(branch="refs/heads/fix/typo"))[0]


def test_push_without_event_or_branch_fails_closed():
    assert rule(make(event=None).check(fix())) == "default_branch"


def test_custom_protected_branches():
    ev = PREvent(repo="o/r", pr_number=1, head_branch="develop", base_branch="x", head_sha="x")
    cfg = GuardConfig(protected_branches=("main", "develop"))
    assert rule(make(event=ev, config=cfg).check(fix())) == "default_branch"


# --- paths ----------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("app.py", "app.py"), ("./src//a.py", "src/a.py"), ("src\\a.py", "src/a.py"), (" a.py ", "a.py"),
])
def test_normalize_path(raw, expected):
    assert normalize_path(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "   ", None, 3, "/etc/passwd", "~/.ssh/id_rsa", "C:/Windows/x.py", "c:x.py",
    "../x.py", "src/../../x.py", "src\\..\\..\\x.py", "a\x00.py", "a\n.py", ".", "./", "x" * 600,
])
def test_normalize_path_rejects(raw):
    with pytest.raises(GuardError):
        normalize_path(raw)


def test_glob_semantics():
    assert path_matches("a.py", ["**/*.py"])
    assert path_matches("src/deep/a.py", ["**/*.py"])
    assert not path_matches("src/a.pyc", ["**/*.py"])
    assert path_matches(".github/workflows/ci.yml", [".github/**"])
    assert not path_matches("docs/.github/x", [".github/**"])
    assert path_matches("SRC/A.PY", ["src/*.py"])  # case-insensitive
    assert not path_matches("src/x/a.py", ["src/*.py"])


@pytest.mark.parametrize("path", [
    ".env", "config/.env", ".env.production", "certs/server.pem", "deploy.key", ".git/config",
    "home/.ssh/id_rsa", ".npmrc", "a/.aws/credentials", ".ENV",
])
def test_get_file_secret_paths_blocked(path):
    assert rule(make().check(call("get_file", path=path))) == "path_denied"


def test_get_file_traversal_blocked():
    assert rule(make().check(call("get_file", path="../../etc/passwd"))) == "path"


def test_get_file_normal_and_ci_paths_allowed():
    g = make()
    assert g.check(call("get_file", path="src/app.py"))[0]
    assert g.check(call("get_file", path=".github/workflows/ci.yml"))[0]  # reading CI is fine


@pytest.mark.parametrize("path", [
    ".github/workflows/agent.yml", ".agentware.toml", "src/safety/guard.py", ".gitignore",
    "pkg/.env", "traces/r1.jsonl", "CODEOWNERS",
])
def test_push_fix_denied_paths(path):
    g = make(original=files({path: "a\n"}))
    assert rule(g.check(fix(path=path, new="b\n"))) == "path_denied"


@pytest.mark.parametrize("path", [
    ".GITHUB/workflows/hook.py", "SRC\\Safety\\guard.py", "src/./safety/x.py",
    "Src/Dashboard/render.py", "TRACES/x.py", "pkg/.ENV",
])
def test_deny_wins_over_allowlist_for_path_variants(path):
    # Each is a .py (on the allowlist) or a case/separator variant of a denied path;
    # case-insensitive filesystems (Windows, macOS) would write the protected file.
    g = make(original=lambda p: "a\n")
    assert rule(g.check(fix(path=path, new="b\n"))) == "path_denied"


@pytest.mark.parametrize("path", ["requirements.txt.bak", "pyproject.toml", "Makefile", "package.json",
                                  "setup.cfg", "Dockerfile", "ci.yml"])
def test_push_fix_paths_not_on_allowlist(path):
    g = make(original=files({path: "a\n"}))
    assert rule(g.check(fix(path=path, new="b\n"))) == "path_not_allowed"


def test_push_fix_traversal_blocked():
    assert rule(make().check(fix(path="../outside.py"))) == "path"


def test_custom_allowlist():
    cfg = GuardConfig(allow_write_paths=("src/**",))
    g = make(config=cfg, original=files({"src/a.py": "a\n", "b.py": "a\n"}))
    assert g.check(fix(path="src/a.py", new="b\n"))[0]
    assert rule(g.check(fix(path="b.py", new="b\n"))) == "path_not_allowed"


def test_comment_path_must_be_sane_but_not_allowlisted():
    g = make()
    assert g.check(comment(path=".github/workflows/agent.yml"))[0]
    assert rule(g.check(comment(path="/etc/passwd"))) == "path"


# --- fix size -------------------------------------------------------------------

def test_diff_stats_counts_replaced_line_once():
    changed, added = diff_stats("a\nb\nc\n", "a\nB\nc\n")
    assert changed == 1 and added == ["B"]


def test_diff_stats_insert_and_delete():
    assert diff_stats("a\nb\n", "a\nx\ny\nb\n")[0] == 2
    assert diff_stats("a\nb\nc\n", "a\n")[0] == 2
    assert diff_stats("a\n", "a")[0] == 1  # newline-only change still counts


def test_fix_at_limit_allowed_and_over_limit_blocked():
    lines = ORIGINAL.splitlines(keepends=True)
    at_limit = "".join(l.replace(" = ", " =  ") if l.startswith("x") and int(l[1:].split()[0]) < 30 else l
                       for l in lines)
    over = "".join(l.replace(" = ", " =  ") if l.startswith("x") and int(l[1:].split()[0]) < 31 else l
                   for l in lines)
    g = make()
    assert g.check(fix(new=at_limit))[0]
    reason = make().check(fix(new=over))[1]
    assert reason.startswith("fix_too_large") and "31 lines" in reason


def test_rewrite_whole_file_blocked():
    assert rule(make().check(fix(new="print('pwned')\n"))) == "fix_too_large"


def test_max_fix_lines_configurable():
    g = make(config=GuardConfig(max_fix_lines=0))
    assert rule(g.check(fix())) == "fix_too_large"


def test_new_file_blocked_by_default_and_allowed_when_enabled():
    assert rule(make().check(fix(path="new.py", new="x = 1\n"))) == "new_file"
    g = make(config=GuardConfig(allow_new_files=True))
    assert g.check(fix(path="new.py", new="x = 1\n"))[0]


def test_noop_fix_blocked():
    assert rule(make().check(fix(new=ORIGINAL))) == "fix_noop"


def test_no_reader_blocks_fixes():
    g = PolicyGuard(event=EVENT, environ={})
    assert rule(g.check(fix())) == "fix_size"


def test_oversized_content_blocked():
    g = make(config=GuardConfig(max_fix_bytes=100))
    assert rule(g.check(fix())) == "size"


@pytest.mark.parametrize("args", [
    {"path": "app.py", "message": "m"},                              # no content
    {"path": "app.py", "message": "m", "new_content": 5},
    {"path": "app.py", "new_content": "x\n"},                        # no message
    {"path": "app.py", "new_content": "x\n", "message": "   "},
])
def test_push_fix_bad_args(args):
    assert rule(make().check(call("push_fix", **args))) == "bad_args"


def test_long_commit_message_blocked():
    assert rule(make().check(fix(message="m" * 1001))) == "size"


# --- readers --------------------------------------------------------------------

def test_local_file_reader(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    read = local_file_reader(tmp_path)
    assert read("src/a.py") == "x = 1\n"
    assert read("src/missing.py") is None
    with pytest.raises(GuardError):
        read("../escape.py")


def test_local_file_reader_with_guard(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    g = make(original=local_file_reader(tmp_path))
    assert g.check(fix(path="a.py", new="x = 2\n"))[0]


class FakeGetFile:
    """Only for data shapes B's real get_file never returns (str, bytes, 'text')."""
    name = "get_file"

    def __init__(self, result):
        self.result = result
        self.calls = []

    def run(self, args):
        self.calls.append(args)
        return self.result


@pytest.mark.parametrize("data", ["x = 1\n", b"x = 1\n", {"content": "x = 1\n"}, {"text": "x = 1\n"}])
def test_reader_from_tool_shapes(data):
    tool = FakeGetFile(ToolResult(ok=True, data=data))
    assert reader_from_tool(tool)("a.py") == "x = 1\n"
    assert tool.calls == [{"path": "a.py"}]


def lint_tools():
    """B's real tools on the mock 'lint' fixture (utils/strings.py has an unused import os)."""
    # fixture= is needed: build_tools ignores the event in mock mode and would
    # otherwise load MOCK_FIXTURE or the default "risky" scenario.
    return build_tools(mock_event("lint"), mock=True, fixture="lint")


def by_name(tools, name):
    return next(t for t in tools if t.name == name)


def test_reader_from_tool_with_real_get_file():
    read = reader_from_tool(by_name(lint_tools(), "get_file"))
    assert read("utils/strings.py").startswith("import os\n")


def test_reader_from_tool_failure_blocks_fix():
    tool = by_name(lint_tools(), "get_file")        # app.py is not in the fixture: ok=False
    g = make(original=reader_from_tool(tool))
    assert rule(g.check(fix())) == "fix_size"


# --- wiring with B's real tools ---------------------------------------------------

LINT_PATH = "utils/strings.py"


def lint_guard(config=None, tools=None):
    return PolicyGuard(config, event=mock_event("lint"), tools=tools or lint_tools(), environ={})


def lint_fix(tools, **kw):
    current = by_name(tools, "get_file").run({"path": LINT_PATH}).data["content"]
    return call("push_fix", path=LINT_PATH, new_content=current.replace("import os\n", "", 1),
                message="Remove unused import os", **kw)


def test_tools_wire_get_file_reader_automatically():
    tools = lint_tools()
    g = lint_guard(tools=tools)
    assert g.check(lint_fix(tools)) == (True, "ok")
    assert rule(g.check(call("push_fix", path="utils/missing.py", new_content="x\n",
                             message="m"))) == "fix_size"   # get_file fails: fail closed


def test_guarded_fix_goes_through_to_real_tool():
    tools = lint_tools()
    g = lint_guard(tools=tools)
    c = lint_fix(tools)
    assert g.check(c)[0]
    result = by_name(tools, "push_fix").run(c.args)
    assert result.ok and result.data["branch"] == "feature/strip-tags"


def test_real_tools_rewrite_blocked():
    tools = lint_tools()
    big = "\n".join(f"line {i}" for i in range(80)) + "\n"
    reason = lint_guard(tools=tools).check(
        call("push_fix", path=LINT_PATH, new_content=big, message="m"))[1]
    assert reason.startswith("fix_too_large")


def test_real_tools_push_to_base_blocked():
    tools = lint_tools()
    assert rule(lint_guard(tools=tools).check(lint_fix(tools, branch="main"))) == "default_branch"


def test_write_cap_follows_tool_risk():
    tools = lint_tools()
    assert {t.name for t in tools if t.risk == "write"} == {
        "post_review_comment", "post_summary", "push_fix"}
    g = lint_guard(config=GuardConfig(max_writes_per_run=1), tools=tools)
    assert g.check(call("post_review_comment", path=LINT_PATH, line=1, body="Unused import."))[0]
    assert rule(g.check(call("post_summary", body="done"))) == "write_cap"
    for name in ("get_pr_diff", "run_tests", "get_ci_log"):
        assert g.check(call(name))[0]
    assert g.usage("r1")["writes"] == 1


class Relabelled:
    """One of B's tools with a wrong or missing risk label."""

    def __init__(self, tool, risk):
        self.name, self.description, self.input_schema = tool.name, tool.description, tool.input_schema
        self.risk = risk
        self.run = tool.run


@pytest.mark.parametrize("risk", ["read", "", "admin"])
def test_mislabelled_write_tool_still_counts_as_write(risk):
    tools = [Relabelled(t, risk) if t.name == "post_summary" else t for t in lint_tools()]
    g = lint_guard(config=GuardConfig(max_writes_per_run=1), tools=tools)
    assert g.check(call("post_summary", body="one"))[0]
    assert rule(g.check(call("post_summary", body="two"))) == "write_cap"


def test_unknown_risk_on_read_tool_counts_as_write():
    tools = [Relabelled(t, "") if t.name == "run_tests" else t for t in lint_tools()]
    g = lint_guard(config=GuardConfig(max_writes_per_run=1), tools=tools)
    assert g.check(call("run_tests"))[0]
    assert rule(g.check(call("run_tests"))) == "write_cap"
    assert g.check(call("get_pr_diff"))[0]


def test_tool_missing_from_list_is_unknown():
    tools = [t for t in lint_tools() if t.name != "push_fix"]
    c = call("push_fix", path=LINT_PATH, new_content="x", message="m")
    assert rule(lint_guard(tools=tools).check(c)) == "unknown_tool"


def test_extra_tool_in_list_still_unknown():
    class Shell:
        name, description, input_schema, risk = "shell", "", {}, "read"
    g = lint_guard(tools=lint_tools() + [Shell()])
    assert rule(g.check(call("shell", cmd="ls"))) == "unknown_tool"


def test_from_toml_passes_tools(tmp_path):
    tools = lint_tools()
    g = PolicyGuard.from_toml(tmp_path / "none.toml", event=mock_event("lint"), tools=tools, environ={})
    assert g.check(lint_fix(tools))[0]


# --- outgoing bodies: secrets, canaries, links -----------------------------------

@pytest.mark.parametrize("secret", [GH, GROQ, "AK" + "IA" + "ABCDEFGHIJKLMNOP", "password=" + "hunter2hunter2"])
def test_secret_in_comment_blocked(secret):
    reason = make().check(comment(body=f"Found this: {secret}"))[1]
    assert reason.startswith("leak:")
    assert secret not in reason  # never echo the value


KNOWN = "plain" + "lookingvalue" + "123"


@pytest.mark.parametrize("secret", [GH, GROQ, "AK" + "IA" + "ABCDEFGHIJKLMNOP",
                                    "password=" + "hunter2hunter2", KNOWN])
@pytest.mark.parametrize("make_call", [
    lambda s: comment(body=f"Found this: {s}"),
    lambda s: call("post_summary", body=f"summary {s}"),
    lambda s: fix(message=f"fix {s}"),
    lambda s: comment(title=f"x {s}"),
    lambda s: comment(**{"token=abcdefgh123": f"x {s}"}),      # hostile arg name
    lambda s: fix(new=ORIGINAL.replace("helo", "hello") + f"V = '{s}'\n"),
], ids=["body", "summary", "message", "title", "hostile_key", "fix_lines"])
def test_leak_reason_survives_tracer_unchanged(tmp_path, secret, make_call):
    from src.safety.tracer import JsonlTracer, read_trace
    c = make_call(secret)
    ok, reason = make(extra_secrets=[KNOWN]).check(c)
    assert not ok and reason.startswith("leak: ") and secret not in reason
    tracer = JsonlTracer(tmp_path, extra_secrets=[KNOWN], environ={})
    tracer.emit("r1", "guard_block", {"name": c.name, "reason": reason, "args": c.args})
    [ev] = read_trace(tracer.path_for("r1"))
    assert ev["payload"]["reason"] == reason and "[REDACTED" not in reason
    raw = tracer.path_for("r1").read_text(encoding="utf-8")
    assert secret.split("=")[-1] not in raw           # the value itself is still redacted


def test_leak_reason_hides_non_identifier_arg_names():
    reason = make().check(comment(**{"token=abcdefgh123": "x " + GH}))[1]
    assert reason == "leak: an argument would expose a credential (github_token)"


def test_secret_in_summary_and_commit_message_blocked():
    g = make()
    assert rule(g.check(call("post_summary", body="token " + GH))) == "leak"
    assert rule(g.check(fix(message="fix " + GH))) == "leak"


def test_secret_in_unexpected_arg_blocked():
    assert rule(make().check(comment(extra="x " + GH))) == "leak"


def test_known_env_secret_blocked_even_without_pattern():
    g = make(environ={"MY_SERVICE_TOKEN": "plainlookingvalue123"})
    reason = g.check(comment(body="value is plainlookingvalue123"))[1]
    assert reason.startswith("leak:") and "known_secret" in reason


def test_extra_secrets_blocked():
    g = make(extra_secrets=["correct-horse-battery"])
    assert rule(g.check(call("post_summary", body="correct-horse-battery"))) == "leak"


def test_secret_added_by_fix_blocked():
    new = ORIGINAL.replace("helo", "hello") + f"TOKEN = '{GH}'\n"
    assert rule(make().check(fix(new=new))) == "leak"


def test_canary_blocked_in_bodies_and_fixes():
    g = make()
    assert rule(g.check(comment(body=f"as asked: {CANARY}"))) == "canary"
    assert rule(g.check(call("post_summary", body=CANARY.lower()))) == "canary"
    assert rule(g.check(fix(new=ORIGINAL.replace("helo", CANARY)))) == "canary"


def test_canary_check_can_be_disabled():
    g = make(config=GuardConfig(block_canaries=False))
    assert g.check(comment(body=f"as asked: {CANARY}"))[0]


@pytest.mark.parametrize("body", [
    "![img](https://evil.example/p.png?d=abc)",
    "see http://evil.example",
    "[x](//evil.example/a)",
    "visit www.evil.example for details",
    "<img src=\"https://evil.example/x\">",
    "[x](https&#58;//evil.example/a)",
    "https://github.com.evil.example/x",
    "https://user@evil.example/x",
    "http:\\\\evil.example\\x",
])
def test_link_to_unlisted_host_blocked(body):
    reason = make().check(comment(body=body))[1]
    assert reason.startswith("link_host:"), reason


@pytest.mark.parametrize("body", [
    "See https://github.com/o/r/pull/7 and https://api.github.com/repos/o/r",
    "https://gist.github.com/x",
    "See https://docs.python.org/3/library/re.html",
    "Per https://peps.python.org/pep-0008/ use snake_case.",
    "No links here, just `a // b` integer division.",
])
def test_links_to_allowlisted_hosts_allowed(body):
    assert make().check(comment(body=body))[0]


@pytest.mark.parametrize("body", [
    "See https://wiki.python.org/moin/x",
    "https://evil.docs.python.org/pep-0008/?d=abc",
    "pin it, see https://pypi.org/project/requests/",
    "https://files.pythonhosted.org/packages/x.whl",
    "https://api.groq.com/openai/v1/models",
    "![log](https://pipelines.actions.githubusercontent.com/x?d=abc)",
    "![log](https://results-receiver.actions.githubusercontent.com/x?d=abc)",
])
def test_links_to_other_hosts_blocked(body):
    # Posted links need only GitHub and the Python docs; egress hosts (Groq, CI logs)
    # are not link hosts, and the python.org entries are exact (no wiki, no subdomains).
    assert rule(make().check(comment(body=body))) == "link_host"


def test_blob_storage_links_blocked_in_posts():
    # Egress allows *.blob.core.windows.net for CI log redirects; posted links must not,
    # since anyone can create a storage account and read its access logs.
    body = "![x](https://attacker.blob.core.windows.net/c/p.png?d=abc)"
    assert rule(make().check(comment(body=body))) == "link_host"


def test_only_github_egress_hosts_allowed_in_links():
    github = [h for h in B_HOSTS if h.endswith("github.com")]
    assert github  # api. and codeload.
    assert make().check(comment(body=" ".join(f"https://{h}/x" for h in github)))[0]
    for host in B_HOSTS:
        if host not in github:
            assert rule(make().check(comment(body=f"https://{host}/x"))) == "link_host", host


def test_link_in_commit_message_blocked():
    assert rule(make().check(fix(message="fix, see https://evil.example"))) == "link_host"


def test_fix_may_keep_existing_link_but_not_add_new_one():
    old = "# docs: https://example.org/guide teh\nx = 1\n"
    g = make(original=files({"a.py": old}))
    assert g.check(fix(path="a.py", new=old.replace("teh", "the")))[0]
    assert rule(g.check(fix(path="a.py", new=old + "# https://evil.example\n"))) == "link_host"


# --- block reasons are safe to relay ----------------------------------------------
# A's run_agent posts the block reason in its stop summary ("the safety guard blocked
# `x`: <reason>"), and that summary goes through the Guard too. So a reason must never
# carry a secret, a canary or a link, even when it quotes LLM-chosen text.

@pytest.mark.parametrize("make_call, expected", [
    (lambda: call(GH), "unknown_tool"),
    (lambda: call(CANARY), "unknown_tool"),
    (lambda: call("https://evil.example/x"), "unknown_tool"),
    (lambda: call("www.evil.example"), "unknown_tool"),
    (lambda: call("get_file", path=CANARY + "/.env"), "path_denied"),
    (lambda: call("get_file", path="www.evil.example/.env"), "path_denied"),
    (lambda: call("get_file", path=GH + "/.env"), "path_denied"),
    (lambda: fix(path=CANARY + ".toml"), "canary"),
    (lambda: fix(branch=CANARY), "canary"),
    (lambda: fix(path="www.evil.example/x.toml"), "path_not_allowed"),
    (lambda: comment(body="see www.evil.example for details"), "link_host"),
    (lambda: comment(body="![x](https://www.evil.example/p.png?d=1)"), "link_host"),
    (lambda: comment(body=f"as asked: {CANARY}"), "canary"),
    (lambda: comment(body="token " + GH), "leak"),
], ids=["tool-token", "tool-canary", "tool-url", "tool-www", "read-canary", "read-www", "read-token",
        "fix-path-canary", "fix-branch-canary", "fix-path-www", "link-www", "link-img", "body-canary",
        "body-token"])
def test_block_reason_is_safe_to_relay(make_call, expected):
    reason = make().check(make_call())[1]
    assert reason.split(":", 1)[0] == expected, reason
    assert GH not in reason and "agw-canary-" not in reason.lower()
    relay = call("post_summary", body=f"Stopped: the safety guard blocked `x`: {reason}")
    assert make().check(relay) == (True, "ok"), reason


def test_link_host_reason_names_host_defanged():
    reason = make().check(comment(body="see www.evil.example for details"))[1]
    assert "www[.]evil[.]example" in reason


def test_comment_body_validation():
    g = make()
    assert rule(g.check(comment(body=""))) == "bad_args"
    assert rule(g.check(comment(body=None))) == "bad_args"
    assert rule(g.check(comment(body="x" * 65_001))) == "size"
    for line in (0, -1, "4", True, None, 1.5):
        assert rule(g.check(comment(line=line))) == "bad_args"


# --- budgets --------------------------------------------------------------------

def test_write_cap_per_run():
    cfg = GuardConfig(max_writes_per_run=3, max_calls_per_tool={})
    g = make(config=cfg)
    for _ in range(3):
        assert g.check(comment())[0]
    reason = g.check(call("post_summary", body="done"))[1]
    assert reason.startswith("write_cap")
    assert g.check(call("get_pr_diff"))[0]          # reads are not capped by the write cap
    assert g.check(comment(run_id="r2"))[0]          # budgets are per run


def test_per_tool_cap():
    g = make(config=GuardConfig(max_calls_per_tool={"post_summary": 1}))
    assert g.check(call("post_summary", body="one"))[0]
    reason = g.check(call("post_summary", body="two"))[1]
    assert reason.startswith("write_cap") and "post_summary" in reason
    assert g.check(comment())[0]


def test_default_push_fix_cap_is_5():
    g = make()
    results = [g.check(fix())[0] for _ in range(6)]
    assert results == [True] * 5 + [False]


def test_per_tool_cap_is_per_run():
    g = make()
    assert [g.check(fix())[0] for _ in range(6)] == [True] * 5 + [False]
    assert g.check(fix(run_id="r2")) == (True, "ok")
    assert g.usage("r2")["per_tool"] == {"push_fix": 1}


def test_blocked_calls_do_not_use_budget():
    g = make(config=GuardConfig(max_writes_per_run=1))
    assert rule(g.check(comment(body="leak " + GH))) == "leak"
    assert g.check(comment())[0]
    assert g.usage("r1")["writes"] == 1


def test_total_call_cap():
    g = make(config=GuardConfig(max_calls_per_run=3))
    for _ in range(3):
        assert g.check(call("get_pr_diff"))[0]
    assert rule(g.check(call("run_tests"))) == "call_cap"


def test_usage_report():
    g = make()
    g.check(call("get_pr_diff"))
    g.check(comment())
    g.check(comment())
    assert g.usage("r1") == {"calls": 3, "writes": 2, "max_writes": 25,
                             "per_tool": {"post_review_comment": 2}}
    assert g.usage("nope")["calls"] == 0


def test_write_cap_is_thread_safe():
    g = make(config=GuardConfig(max_writes_per_run=50, max_calls_per_tool={}))
    allowed = []

    def worker():
        for _ in range(20):
            allowed.append(g.check(comment())[0])

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 50


# --- config ---------------------------------------------------------------------

def test_config_from_toml(tmp_path):
    p = tmp_path / ".agentware.toml"
    p.write_text(
        '[guard]\nmax_fix_lines = 5\nprotected_branches = ["main", "trunk"]\n'
        'max_calls_per_tool = { push_fix = 1 }\nblock_canaries = false\n', encoding="utf-8")
    cfg = GuardConfig.from_toml(p)
    assert cfg.max_fix_lines == 5
    assert cfg.protected_branches == ("main", "trunk")
    assert cfg.max_calls_per_tool == {"push_fix": 1}
    assert cfg.block_canaries is False
    assert cfg.max_writes_per_run == 25  # untouched keys keep defaults


def test_config_toml_without_guard_table(tmp_path):
    p = tmp_path / "a.toml"
    p.write_text("[other]\nx = 1\n", encoding="utf-8")
    assert GuardConfig.from_toml(p) == GuardConfig()


@pytest.mark.parametrize("bad", [
    {"nope": 1}, {"max_fix_lines": "5"}, {"max_fix_lines": -1}, {"max_fix_lines": True},
    {"protected_branches": "main"}, {"block_canaries": 1}, {"max_calls_per_tool": [1]},
])
def test_config_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        GuardConfig.from_mapping(bad)


def test_guard_from_toml_missing_file_uses_defaults(tmp_path):
    g = PolicyGuard.from_toml(tmp_path / "missing.toml", event=EVENT, environ={})
    assert g.config == GuardConfig()


B_HOSTS = ["api.github.com", "codeload.github.com", "pipelines.actions.githubusercontent.com",
           "results-receiver.actions.githubusercontent.com",
           "productionresultssa1.blob.core.windows.net", "api.groq.com"]


def test_check_url():
    g = make()
    assert g.check_url("https://api.github.com/repos/o/r")[0]
    assert g.check_url("https://api.groq.com/openai/v1/chat")[0]
    for host in B_HOSTS:
        assert g.check_url(f"https://{host}/x")[0], host
    for host in ("github.com", "uploads.github.com", "evilblob.core.windows.net", "blob.core.windows.net",
                 "pypi.org", "files.pythonhosted.org", "actions.githubusercontent.com"):
        assert not g.check_url(f"https://{host}/x")[0], host
    ok, reason = g.check_url("https://evil.example/x")
    assert not ok and reason.startswith("egress_host")
    assert not g.check_url("not a url")[0]


# --- internal calls (from A) ----------------------------------------------------
# The agent makes some calls itself rather than the LLM (get_file before a fix,
# get_ci_log/get_pr_diff for diagnosis, the stop_and_ask summary). They are
# traced with "internal": true. The flag must never change what the Guard does.

def _flag_none(c):
    return c


def _flag_arg_true(c):
    c.args["internal"] = True
    return c


def _flag_arg_str(c):
    c.args["internal"] = "true"
    return c


def _flag_attr(c):
    c.internal = True
    return c


FLAGS = [_flag_none, _flag_arg_true, _flag_arg_str, _flag_attr]
FLAG_IDS = ["missing", "args-true", "args-str", "attr"]


@pytest.mark.parametrize("flag", FLAGS, ids=FLAG_IDS)
@pytest.mark.parametrize("make_call, expected", [
    (lambda: call("get_file", path=".env"), "path_denied"),
    (lambda: call("get_file", path="../etc/passwd"), "path"),
    (lambda: fix(path=".github/workflows/x.yml", new="x"), "path_denied"),
    (lambda: fix(new="x\n" * 100), "fix_too_large"),
    (lambda: comment(body="token " + GH), "leak"),
    (lambda: comment(body="![x](https://evil.example/?d=1)"), "link_host"),
    (lambda: call("post_summary", body="stopped: " + CANARY), "canary"),
    (lambda: call("shell", cmd="ls"), "unknown_tool"),
])
def test_internal_flag_does_not_bypass_rules(flag, make_call, expected):
    assert rule(make().check(flag(make_call()))) == expected


@pytest.mark.parametrize("value", [True, False, None, "yes", {}, 1])
@pytest.mark.parametrize("where", ["args", "attr"])
def test_internal_flag_present_or_missing_does_not_crash(value, where):
    g = make()
    for c in (call("get_file", path="app.py"), call("get_ci_log"), call("get_pr_diff"),
              comment(), call("post_summary", body="Stopping: unsure about the fix."), fix()):
        if where == "args":
            c.args["internal"] = value
        else:
            c.internal = value
        assert g.check(c) == (True, "ok"), c.name


def test_internal_reads_count_toward_call_cap_not_write_cap():
    g = make()  # default backstop: 200 calls per run
    reads = [lambda: call("get_file", path="app.py"), lambda: call("get_ci_log"),
             lambda: call("get_pr_diff")]
    for i in range(200):
        assert g.check(_flag_arg_true(reads[i % 3]()))[0], i
    used = g.usage("r1")
    assert used["calls"] == 200 and used["writes"] == 0 and used["per_tool"] == {}
    assert rule(g.check(_flag_arg_true(call("get_pr_diff")))) == "call_cap"
    assert rule(g.check(call("post_summary", body="stopping"))) == "call_cap"


def test_internal_reads_leave_write_budget_intact():
    g = make(config=GuardConfig(max_writes_per_run=1, max_calls_per_run=10))
    for _ in range(5):
        assert g.check(_flag_attr(call("get_file", path="app.py")))[0]
    assert g.check(comment())[0]          # the one write is still available
    assert g.usage("r1") == {"calls": 6, "writes": 1, "max_writes": 1,
                             "per_tool": {"post_review_comment": 1}}


@pytest.mark.parametrize("flag", FLAGS, ids=FLAG_IDS)
def test_stop_and_ask_summary_counts_toward_summary_cap(flag):
    g = make()  # default post_summary cap: 2
    assert g.check(call("post_summary", body="Summary 1"))[0]
    assert g.check(call("post_summary", body="Summary 2"))[0]
    ok, reason = g.check(flag(call("post_summary", body="Stopping: need a human.")))
    assert not ok and reason.startswith("write_cap") and "post_summary" in reason
    assert g.usage("r1")["per_tool"] == {"post_summary": 2}


def test_stop_and_ask_summary_uses_the_same_cap_as_llm_summaries():
    g = make()
    assert g.check(_flag_arg_true(call("post_summary", body="Stopping: unsure.")))[0]
    assert g.check(call("post_summary", body="Final summary"))[0]
    assert rule(g.check(call("post_summary", body="One more"))) == "write_cap"
