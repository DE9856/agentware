"""Real backend: the GitHub REST API via requests.

Writes go to the PR only: review comments, one summary comment, and commits to the
PR's head branch. push_fix refuses to touch the base branch, a default-looking
branch (main/master), or a branch in a fork.

run_tests downloads the PR's head commit and runs pytest in Docker (sandbox.py).

Retries, backoff and idempotency are added in step 4; this module makes one
attempt per call, with a timeout.
"""
from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from src.contracts import PREvent
from src.tools.base import ToolError
from src.tools.mock import parse_diff
from src.tools.sandbox import MAX_TARBALL_BYTES, run_tests_in_docker, safe_extract

API = "https://api.github.com"
TIMEOUT = 20                 # seconds per HTTP request
LOG_TAIL_CHARS = 12_000      # per failed job; the error is almost always at the end
LOG_TOTAL_CHARS = 30_000
PROTECTED_BRANCHES = {"main", "master"}

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def check_path(path: str) -> str:
    """Reject paths that could escape the repo or the URL they're placed in."""
    p = path.strip()
    if not p or p.startswith("/") or "\\" in p or "\0" in p:
        raise ToolError(f"invalid path: {path!r}")
    if any(part in ("", ".", "..") for part in p.split("/")):
        raise ToolError(f"invalid path: {path!r}")
    return p


class GitHubBackend:
    def __init__(self, event: PREvent, token: str, session: Any = None, api: str = API,
                 runner: Any = None) -> None:
        if not _REPO.match(event.repo):
            raise ValueError(f"repo must look like 'owner/name', got {event.repo!r}")
        if not token:
            raise ValueError("GITHUB_TOKEN is not set (or run with MOCK=1)")
        self.event = event
        self.api = api.rstrip("/")
        self.session = session or requests.Session()
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentware-pr-agent",
        }
        self.runner = runner or subprocess.run   # swapped out in tests
        self.head_sha = event.head_sha     # moves forward when push_fix commits
        self._diff: str | None = None
        self._commentable: dict[str, set[int]] | None = None

    # ---------------- HTTP ----------------

    def _request(self, method: str, path: str, *, accept: str | None = None,
                 ok: tuple[int, ...] = (200, 201), **kw: Any) -> requests.Response:
        headers = dict(self._headers)
        if accept:
            headers["Accept"] = accept
        url = path if path.startswith("https://") else f"{self.api}{path}"
        try:
            resp = self.session.request(method, url, headers=headers, timeout=TIMEOUT, **kw)
        except requests.RequestException as exc:
            raise ToolError(f"GitHub request failed: {type(exc).__name__}: {exc}") from exc
        if resp.status_code not in ok:
            raise ToolError(self._describe_error(resp))
        return resp

    @staticmethod
    def _describe_error(resp: requests.Response) -> str:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        msg = body.get("message", "") if isinstance(body, dict) else ""
        details = "; ".join(
            e.get("message") or e.get("code", "") for e in (body.get("errors") or [])
            if isinstance(e, dict)
        ) if isinstance(body, dict) else ""
        code = resp.status_code
        if code in (403, 429) and resp.headers.get("x-ratelimit-remaining") == "0":
            return f"GitHub rate limit hit (HTTP {code}); retry after {resp.headers.get('x-ratelimit-reset', '?')}"
        prefix = {401: "GitHub auth failed (bad or expired GITHUB_TOKEN)",
                  403: "GitHub refused (token lacks permission)",
                  404: "not found on GitHub",
                  409: "conflict on GitHub",
                  422: "GitHub rejected the request"}.get(code, "GitHub error")
        text = f"{prefix} (HTTP {code})"
        if msg:
            text += f": {msg}"
        if details:
            text += f" ({details})"
        return text

    @property
    def _repo(self) -> str:
        return f"/repos/{self.event.repo}"

    def _pr(self) -> dict:
        return self._request("GET", f"{self._repo}/pulls/{self.event.pr_number}").json()

    # ---------------- read tools ----------------

    def _load_diff(self) -> str:
        if self._diff is None:
            url = f"{self._repo}/pulls/{self.event.pr_number}"
            try:
                self._diff = self._request("GET", url, accept="application/vnd.github.diff").text
            except ToolError as exc:
                if "HTTP 406" not in str(exc):   # 406 = diff too large for the diff endpoint
                    raise
                self._diff = self._diff_from_files()
            self._commentable = parse_diff(self._diff)
        return self._diff

    def _diff_from_files(self) -> str:
        parts = []
        for page in range(1, 31):                       # GitHub caps this list at 3000 files
            batch = self._request("GET", f"{self._repo}/pulls/{self.event.pr_number}/files",
                                  params={"per_page": 100, "page": page}).json()
            for f in batch:
                if f.get("patch") is None:              # binary or too large
                    continue
                old = "/dev/null" if f.get("status") == "added" else f"a/{f.get('previous_filename', f['filename'])}"
                new = "/dev/null" if f.get("status") == "removed" else f"b/{f['filename']}"
                parts.append(f"diff --git a/{f['filename']} b/{f['filename']}\n--- {old}\n+++ {new}\n{f['patch']}\n")
            if len(batch) < 100:
                break
        return "".join(parts)

    def get_pr_diff(self) -> dict:
        pr = self._pr()
        diff = self._load_diff()
        return {"title": pr.get("title") or "", "body": pr.get("body") or "",
                "files": sorted(self._commentable or {}), "diff": diff}

    def get_file(self, path: str) -> dict:
        path = check_path(path)
        url = f"{self._repo}/contents/{quote(path)}"
        params = {"ref": self.event.head_branch}
        meta = self._request("GET", url, params=params).json()
        if not isinstance(meta, dict) or meta.get("type") != "file":
            raise ToolError(f"{path} is a directory or not a regular file")
        if meta.get("encoding") == "base64":
            raw = base64.b64decode(meta.get("content") or "")
        else:   # files over 1 MB come back without content; fetch them raw
            raw = self._request("GET", url, params=params, accept="application/vnd.github.raw").content
        try:
            return {"path": path, "content": raw.decode("utf-8")}
        except UnicodeDecodeError:
            raise ToolError(f"{path} is not a UTF-8 text file") from None

    def run_tests(self) -> dict:
        """Download the PR at its current head commit and run pytest in the Docker sandbox."""
        resp = self._request("GET", f"{self._repo}/tarball/{self.head_sha}", stream=True)
        chunks, size = [], 0
        for chunk in resp.iter_content(1 << 20):
            size += len(chunk)
            if size > MAX_TARBALL_BYTES:
                raise ToolError(f"repository archive is larger than {MAX_TARBALL_BYTES // 2**20} MB")
            chunks.append(chunk)
        with tempfile.TemporaryDirectory(prefix="agw-src-") as tmp:
            root = safe_extract(b"".join(chunks), Path(tmp))
            result = run_tests_in_docker(root, runner=self.runner)
        result["commit"] = self.head_sha
        return result

    def get_ci_log(self) -> dict:
        own_run = os.environ.get("GITHUB_RUN_ID")
        runs = self._request("GET", f"{self._repo}/actions/runs",
                             params={"head_sha": self.event.head_sha, "per_page": 20}).json()
        runs = [r for r in runs.get("workflow_runs", [])
                if str(r.get("id")) != own_run and r.get("status") == "completed"]
        if not runs:
            return {"log": "", "conclusion": None, "run_url": None,
                    "note": "no completed CI runs found for this commit"}
        failed = [r for r in runs if r.get("conclusion") not in ("success", "skipped", "neutral")]
        run = failed[0] if failed else runs[0]
        jobs = self._request("GET", f"{self._repo}/actions/runs/{run['id']}/jobs",
                             params={"per_page": 50}).json().get("jobs", [])
        bad = [j for j in jobs if j.get("conclusion") not in ("success", "skipped", "neutral")]
        chunks: list[str] = []
        total = 0
        for job in bad or jobs[:1]:
            # GitHub answers with a redirect to a signed URL; requests drops our
            # Authorization header when it follows a redirect to another host.
            text = self._request("GET", f"{self._repo}/actions/jobs/{job['id']}/logs",
                                 accept="application/vnd.github+json").text
            tail = text[-LOG_TAIL_CHARS:]
            chunk = f"===== job: {job.get('name')} ({job.get('conclusion')}) =====\n{tail}\n"
            if total + len(chunk) > LOG_TOTAL_CHARS:
                break
            chunks.append(chunk)
            total += len(chunk)
        return {"log": "".join(chunks), "conclusion": run.get("conclusion"),
                "run_url": run.get("html_url"), "workflow": run.get("name")}

    # ---------------- write tools ----------------

    def post_review_comment(self, path: str, line: int, body: str) -> dict:
        path = check_path(path)
        self._load_diff()
        lines = (self._commentable or {}).get(path)
        if lines is None:
            raise ToolError(f"{path} is not changed in this PR, so it can't be commented on")
        if line not in lines:
            near = sorted(lines)
            hint = f"lines {near[0]}-{near[-1]}" if near else "no lines"
            raise ToolError(f"line {line} of {path} is not part of the diff (diff covers {hint})")
        c = self._request("POST", f"{self._repo}/pulls/{self.event.pr_number}/comments", json={
            "body": body, "commit_id": self.head_sha, "path": path, "line": line, "side": "RIGHT",
        }).json()
        return {"comment_id": c.get("id"), "url": c.get("html_url")}

    def post_summary(self, body: str) -> dict:
        c = self._request("POST", f"{self._repo}/issues/{self.event.pr_number}/comments",
                          json={"body": body}).json()
        return {"comment_id": c.get("id"), "url": c.get("html_url")}

    def push_fix(self, path: str, new_content: str, message: str) -> dict:
        path = check_path(path)
        pr = self._pr()
        head, base = pr.get("head") or {}, pr.get("base") or {}
        branch = head.get("ref") or ""
        if pr.get("state") != "open":
            raise ToolError("PR is not open; refusing to push")
        if branch != self.event.head_branch:
            raise ToolError(f"PR head branch is {branch!r}, expected {self.event.head_branch!r}; refusing to push")
        if (head.get("repo") or {}).get("full_name") != self.event.repo:
            raise ToolError("PR comes from a fork; the agent only pushes to branches in this repo")
        if branch in PROTECTED_BRANCHES or branch == base.get("ref") or branch == (base.get("repo") or {}).get("default_branch"):
            raise ToolError(f"refusing to push to {branch!r}: only the PR's own feature branch may be changed")
        if head.get("sha") != self.head_sha:
            raise ToolError("the PR's head moved since the agent started (someone pushed); "
                            "refusing to overwrite. Re-run the agent on the new commit.")

        url = f"{self._repo}/contents/{quote(path)}"
        meta = self._request("GET", url, params={"ref": branch}).json()
        if not isinstance(meta, dict) or meta.get("type") != "file":
            raise ToolError(f"{path} is not a file on {branch}")
        current = base64.b64decode(meta.get("content") or "") if meta.get("encoding") == "base64" else None
        if current is not None and current == new_content.encode("utf-8"):
            return {"sha": self.head_sha, "branch": branch, "unchanged": True}

        res = self._request("PUT", url, json={
            "message": message,
            "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
            "sha": meta["sha"],
            "branch": branch,
        }).json()
        sha = (res.get("commit") or {}).get("sha")
        if sha:
            self.head_sha = sha
            self._diff = self._commentable = None      # the diff changed; refetch lazily
        return {"sha": sha, "branch": branch}
