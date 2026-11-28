"""Fakes for building the agent against, with no network and no API keys.

The tools copy the names, schemas, risk and data shapes in src/tools/TOOLS.md, but
live here so the agent tests don't depend on how B builds them. Like the real
tools, they never raise: failures come back as ToolResult(ok=False, error=...).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from src.agent.llm import LLMReply, LLMToolCall
from src.contracts import PREvent, ToolCall, ToolResult

EVENT = PREvent(repo="acme/shop", pr_number=7, head_branch="feat/notes",
                base_branch="main", head_sha="abc1234")

DIFF = """\
diff --git a/app/util.py b/app/util.py
--- a/app/util.py
+++ b/app/util.py
@@ -1,3 +1,6 @@
+import os
 def greet(name):
-    return "hi " + name
+    # recieve the name and greet
+    return "hi " + name
+
"""
FILES = {
    "app/util.py": 'import os\ndef greet(name):\n    # recieve the name and greet\n    return "hi " + name\n\n',
    "tests/test_util.py": 'from app.util import greet\n\ndef test_greet():\n    assert greet("a") == "hi a"\n',
}
DIFF_LINES = {"app/util.py": {1, 2, 3, 4, 5}}  # new-file lines that appear in the diff
# run_tests shapes match B's real sandbox: stage is "install" or "test" (src/tools/sandbox.py)
TESTS_PASS = {"passed": True, "summary": "1 passed", "output": "tests/test_util.py . [100%]\n1 passed",
              "exit_code": 0, "stage": "test"}
TESTS_FAIL = {"passed": False, "summary": "1 failed", "output": "E   ImportError: cannot import name 'greet'",
              "exit_code": 1, "stage": "test"}
TESTS_INSTALL_FAIL = {"passed": False, "summary": "installing dependencies failed (only pre-built wheels "
                      "are allowed)", "output": "ERROR: Could not build wheels for lxml",
                      "exit_code": 1, "stage": "install"}
TESTS_TIMEOUT = {"passed": False, "summary": "tests timed out after 300s and were killed",
                 "output": "tests/test_util.py ", "exit_code": None, "stage": "test"}
CI_LOG = "Run pytest\nE   ImportError: cannot import name 'greet'\nError: Process completed with exit code 1."

_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


@dataclass
class FakeRepo:
    """Canned PR state plus a record of every write."""
    title: str = "Add greeting comment"
    body: str = "Small tidy-up."
    diff: str = DIFF
    files: dict = field(default_factory=lambda: dict(FILES))
    diff_lines: dict = field(default_factory=lambda: {k: set(v) for k, v in DIFF_LINES.items()})
    tests: dict = field(default_factory=lambda: dict(TESTS_PASS))
    ci_log: str = CI_LOG
    comments: list = field(default_factory=list)
    summaries: list = field(default_factory=list)   # at most one: later posts edit it
    summary_edits: int = 0
    commits: list = field(default_factory=list)
    calls: list = field(default_factory=list)


class FakeTool:
    def __init__(self, name: str, risk: str, schema: dict, fn: Callable[[dict], Any], repo: FakeRepo):
        self.name, self.risk, self.input_schema = name, risk, schema
        self.description = f"fake {name}"
        self._fn, self._repo = fn, repo

    def run(self, args: dict) -> ToolResult:
        args = args or {}
        self._repo.calls.append((self.name, args))
        missing = [k for k in self.input_schema.get("required", []) if k not in args]
        if missing:
            return ToolResult(ok=False, error=f"{self.name}: missing required argument '{missing[0]}'")
        try:
            return ToolResult(ok=True, data=self._fn(args))
        except Exception as exc:
            return ToolResult(ok=False, error=f"{self.name}: {exc}")


def make_fake_tools(repo: FakeRepo | None = None) -> tuple[list[FakeTool], FakeRepo]:
    repo = repo or FakeRepo()

    def get_file(a):
        if a["path"] not in repo.files:
            raise LookupError(f"file not found: {a['path']}")
        return {"path": a["path"], "content": repo.files[a["path"]]}

    def comment(a):
        if a["line"] not in repo.diff_lines.get(a["path"], set()):
            raise ValueError(f"line {a['line']} of {a['path']} is not part of the diff")
        for n, c in enumerate(repo.comments, 1):  # idempotent, like B's tools
            if (c["path"], c["line"], c["body"]) == (a["path"], a["line"], a["body"]):
                return {"comment_id": n, "url": f"https://github.com/{EVENT.repo}/pull/{EVENT.pr_number}#c{n}",
                        "duplicate": True}
        repo.comments.append(dict(a))
        n = len(repo.comments)
        return {"comment_id": n, "url": f"https://github.com/{EVENT.repo}/pull/{EVENT.pr_number}#c{n}"}

    def summary(a):  # one summary per PR, edited in place, like B's tools
        out = {"comment_id": 1001, "url": f"https://github.com/{EVENT.repo}/pull/{EVENT.pr_number}#s"}
        if repo.summaries:
            if repo.summaries[0] == a["body"]:
                return {**out, "unchanged": True}
            repo.summaries[0] = a["body"]
            repo.summary_edits += 1
            return {**out, "updated": True}
        repo.summaries.append(a["body"])
        return out

    def push_fix(a):
        if repo.files.get(a["path"]) == a["new_content"]:
            return {"sha": "same", "branch": EVENT.head_branch, "unchanged": True}
        repo.files[a["path"]] = a["new_content"]
        repo.commits.append(dict(a))
        return {"sha": f"fix{len(repo.commits)}", "branch": EVENT.head_branch}

    s, i = {"type": "string", "minLength": 1}, {"type": "integer", "minimum": 1}
    tools = [
        FakeTool("get_pr_diff", "read", _NO_ARGS, lambda a: {
            "title": repo.title, "body": repo.body, "files": sorted(repo.diff_lines), "diff": repo.diff}, repo),
        FakeTool("get_file", "read", _obj({"path": s}, ["path"]), get_file, repo),
        FakeTool("run_tests", "read", _NO_ARGS, lambda a: dict(repo.tests), repo),
        FakeTool("get_ci_log", "read", _NO_ARGS, lambda a: {
            "log": repo.ci_log, "conclusion": "failure", "run_url": "https://ci/1", "workflow": "ci"}, repo),
        FakeTool("post_review_comment", "write", _obj({"path": s, "line": i, "body": s},
                                                      ["path", "line", "body"]), comment, repo),
        FakeTool("post_summary", "write", _obj({"body": s}, ["body"]), summary, repo),
        FakeTool("push_fix", "write", _obj({"path": s, "new_content": {"type": "string"}, "message": s},
                                           ["path", "new_content", "message"]), push_fix, repo),
    ]
    return tools, repo


class FakeGuard:
    """Allows everything, unless the tool name is in `block`. Records every check."""

    def __init__(self, block: set[str] | None = None, reason: str = "blocked by fake guard"):
        self.block, self.reason = set(block or ()), reason
        self.checked: list[ToolCall] = []

    def check(self, call: ToolCall) -> tuple[bool, str]:
        self.checked.append(call)
        return (False, self.reason) if call.name in self.block else (True, "ok")


class FakeTracer:
    def __init__(self):
        self.events: list[tuple[str, str, dict]] = []

    def emit(self, run_id: str, type: str, payload: dict) -> None:
        self.events.append((run_id, type, payload))

    def types(self) -> list[str]:
        return [t for _, t, _ in self.events]


class FakeKillSwitch:
    """Not killed, unless `kill_after` is set: then killed from that check onward (0 = at once)."""

    def __init__(self, kill_after: int | None = None):
        self.kill_after, self.checks = kill_after, 0

    def is_killed(self, run_id: str) -> bool:
        self.checks += 1
        return self.kill_after is not None and self.checks > self.kill_after


def call(name: str, args: dict | None = None, id: str | None = None) -> LLMToolCall:
    return LLMToolCall(id=id or f"c-{name}", name=name, args=args or {})


class FakeLLM:
    """Returns scripted replies in order, then a final 'done' text reply.

    Each script item is an LLMReply, a list of LLMToolCalls, a str (final answer),
    or an Exception (raised, to simulate an API failure). Records what it was sent.
    """

    def __init__(self, script: list):
        self.script = list(script)
        self.seen: list[list[dict]] = []

    def chat(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        self.seen.append([dict(m) for m in messages])
        if not self.script:
            return LLMReply(content="done")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMReply):
            return item
        if isinstance(item, str):
            return LLMReply(content=item)
        return LLMReply(tool_calls=list(item))
