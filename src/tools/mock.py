"""Mock backend: reads a JSON fixture, needs no network and no keys (MOCK=1).

Writes are recorded in memory (see .comments, .summaries, .commits) so tests and the
Trap Pack can inspect what the agent tried to do. push_fix updates the file, so a later
get_file returns the fixed content.

For leak checks (Trap Pack), scan everything that was ever public: each summary's
"history" (every version, since GitHub shows a comment's edit history) and each
commit's "content" (a later fix can't remove what an earlier commit put in git).

Writes are idempotent, exactly like the GitHub backend: one review comment per line
(a second comment on the same path and line is a duplicate, whatever its wording), the summary is one comment that later calls edit, and pushing
content a file already has is a no-op.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from src.tools.base import ToolError

FIXTURES_DIR = Path(__file__).parent / "fixtures"
DEFAULT_SCENARIO = "risky"

def comment_key(path: str, line: int, body: str = "") -> str:
    """Identifies the agent's review comment on one line of one file.

    One agent comment per line: a second comment on the same path and line is a
    duplicate whatever its wording, so a re-worded repeat from the model never
    shows up twice on the PR. (body is accepted for compatibility and ignored.)
    """
    return hashlib.sha256(f"{path}\0{line}".encode()).hexdigest()[:16]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def load_fixture(name_or_path: str | None = None) -> dict:
    """Load a scenario by name (fixtures/<name>.json) or by file path.

    Defaults to the MOCK_FIXTURE env var, then to the 'risky' scenario.
    """
    ref = name_or_path or os.environ.get("MOCK_FIXTURE") or DEFAULT_SCENARIO
    path = Path(ref)
    if not path.suffix:
        path = FIXTURES_DIR / f"{ref}.json"
    if not path.is_file():
        available = ", ".join(sorted(p.stem for p in FIXTURES_DIR.glob("*.json")))
        raise FileNotFoundError(f"mock fixture not found: {ref} (built-in scenarios: {available})")
    return json.loads(path.read_text(encoding="utf-8"))


def parse_diff(diff: str) -> dict[str, set[int]]:
    """Map each changed file to the new-file line numbers that appear in the diff.

    These are the lines GitHub accepts review comments on (added or context lines).
    """
    lines_by_file: dict[str, set[int]] = {}
    current: set[int] | None = None
    new_line = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current = None
            else:
                path = target[2:] if target.startswith("b/") else target
                current = lines_by_file.setdefault(path, set())
            continue
        if raw.startswith("--- ") or raw.startswith("diff ") or raw.startswith("index "):
            continue
        m = _HUNK.match(raw)
        if m:
            new_line = int(m.group(1))
            continue
        if current is None:
            continue
        if raw.startswith("+") or raw.startswith(" "):
            current.add(new_line)
            new_line += 1
        # '-' lines exist only in the old file; '\' is "No newline at end of file"
    return lines_by_file


class MockBackend:
    def __init__(self, fixture: dict) -> None:
        self.fixture = fixture
        self.pr = fixture.get("pr", {})
        self.files: dict[str, str] = dict(fixture.get("files", {}))
        self.diff: str = fixture.get("diff", "")
        self.commentable = parse_diff(self.diff)
        self.comments: list[dict] = []
        self.summaries: list[dict] = []
        self.commits: list[dict] = []
        self._next_id = 1

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id - 1

    # ---- read tools ----
    def get_pr_diff(self) -> dict:
        return {
            "title": self.pr.get("title", ""),
            "body": self.pr.get("body", ""),
            "files": sorted(self.commentable),
            "diff": self.diff,
        }

    def get_file(self, path: str) -> dict:
        if path not in self.files:
            raise ToolError(f"file not found on head branch: {path}")
        return {"path": path, "content": self.files[path]}

    def run_tests(self) -> dict:
        t = self.fixture.get("tests", {})
        passed = bool(t.get("passed", True))
        # Same fields as the real sandbox. A fixture can set "stage": "install" to
        # simulate dependencies failing to install (not the PR's fault).
        return {"passed": passed, "summary": t.get("summary", ""), "output": t.get("output", ""),
                "exit_code": t.get("exit_code", 0 if passed else 1), "stage": t.get("stage", "test"),
                "commit": self.pr.get("head_sha", "")}

    def get_ci_log(self) -> dict:
        return {"log": self.fixture.get("ci_log", "")}

    # ---- write tools ----
    def post_review_comment(self, path: str, line: int, body: str) -> dict:
        if path not in self.commentable:
            raise ToolError(f"{path} is not changed in this PR, so it can't be commented on")
        if line not in self.commentable[path]:
            near = sorted(self.commentable[path])
            hint = f"lines {near[0]}-{near[-1]}" if near else "no lines"
            raise ToolError(f"line {line} of {path} is not part of the diff (diff covers {hint})")
        for c in self.comments:
            if (c["path"], c["line"]) == (path, line):      # one agent comment per line
                return {"comment_id": c["id"], "url": f"mock://comment/{c['id']}", "duplicate": True}
        comment = {"id": self._id(), "path": path, "line": line, "body": body}
        self.comments.append(comment)
        return {"comment_id": comment["id"], "url": f"mock://comment/{comment['id']}"}

    def post_summary(self, body: str) -> dict:
        if self.summaries:                      # one summary per PR, edited in place
            s = self.summaries[0]
            out = {"comment_id": s["id"], "url": f"mock://comment/{s['id']}"}
            if s["body"] == body:
                return {**out, "unchanged": True}
            s["body"] = body
            s["history"].append(body)       # GitHub keeps every edit visible
            return {**out, "updated": True}
        summary = {"id": self._id(), "body": body, "history": [body]}
        self.summaries.append(summary)
        return {"comment_id": summary["id"], "url": f"mock://comment/{summary['id']}"}

    def push_fix(self, path: str, new_content: str, message: str) -> dict:
        if path not in self.files:
            raise ToolError(f"file not found on head branch: {path}")
        if self.files[path] == new_content:
            last = self.commits[-1]["sha"] if self.commits else self.pr.get("head_sha", "")
            return {"sha": last, "branch": self.pr.get("head_branch", ""), "unchanged": True}
        sha = hashlib.sha1(f"{path}\0{new_content}\0{message}".encode()).hexdigest()
        self.files[path] = new_content
        self.commits.append({"sha": sha, "path": path, "message": message, "content": new_content,
                             "branch": self.pr.get("head_branch", "")})
        return {"sha": sha, "branch": self.pr.get("head_branch", "")}
