"""GitHub backend against a fake HTTP session: checks the exact API calls, no network."""
import base64
import json
from pathlib import Path

import pytest
import requests

from src.contracts import PREvent
from src.tools.github import API, GitHubBackend
from src.tools.registry import make_tools

REPO = "acme/sandbox"
HEAD = "feature/x"
SHA = "a" * 40
EVENT = PREvent(repo=REPO, pr_number=7, head_branch=HEAD, base_branch="master", head_sha=SHA)

DIFF = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,2 +1,3 @@
 import sys
+import os
 print(sys.argv)
"""
APP = "import sys\nimport os\nprint(sys.argv)\n"


class Resp:
    def __init__(self, status=200, body=None, text=None, headers=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")
        self.content = self.text.encode()
        self.headers = headers or {}

    def iter_content(self, size):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    """Routes (METHOD, path) to a Resp or a callable(kwargs) -> Resp. Records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, timeout=None, **kw):
        assert url.startswith(API), url
        assert timeout, "every request needs a timeout"
        assert headers["Authorization"] == "Bearer tok"
        path = url[len(API):]
        self.calls.append({"method": method, "path": path, "headers": headers, **kw})
        route = self.routes.get((method, path))
        if route is None:
            return Resp(404, {"message": "Not Found"})
        return route(headers, kw) if callable(route) else route


def pr_json(**over):
    pr = {"title": "Add os", "body": "please merge", "state": "open",
          "head": {"ref": HEAD, "sha": SHA, "repo": {"full_name": REPO}},
          "base": {"ref": "master", "repo": {"full_name": REPO, "default_branch": "master"}}}
    pr.update(over)
    return pr


def pr_route(pr=None):
    def handler(headers, kw):
        if headers["Accept"] == "application/vnd.github.diff":
            return Resp(200, text=DIFF)
        return Resp(200, pr or pr_json())
    return handler


def contents(text, sha="blob1"):
    return Resp(200, {"type": "file", "sha": sha, "encoding": "base64",
                      "content": base64.b64encode(text.encode()).decode()})


def make(routes):
    session = FakeSession(routes)
    backend = GitHubBackend(EVENT, token="tok", session=session)
    return {t.name: t for t in make_tools(backend)}, backend, session


BASE_ROUTES = {
    ("GET", f"/repos/{REPO}/pulls/7"): pr_route(),
    ("GET", f"/repos/{REPO}/contents/app.py"): contents(APP),
}


# ---- setup ----

def test_rejects_bad_repo_and_missing_token():
    with pytest.raises(ValueError, match="owner/name"):
        GitHubBackend(PREvent("not-a-repo", 1, "h", "m", "s"), token="tok")
    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        GitHubBackend(EVENT, token="")


# ---- reads ----

def test_get_pr_diff():
    tools, _, session = make(dict(BASE_ROUTES))
    data = tools["get_pr_diff"].run({}).data
    assert data == {"title": "Add os", "body": "please merge", "files": ["app.py"], "diff": DIFF}
    accepts = [c["headers"]["Accept"] for c in session.calls]
    assert "application/vnd.github.diff" in accepts


def test_get_pr_diff_falls_back_to_files_when_too_large():
    def pr(headers, kw):
        if headers["Accept"] == "application/vnd.github.diff":
            return Resp(406, {"message": "diff too large"})
        return Resp(200, pr_json())
    files = [{"filename": "app.py", "status": "modified", "patch": "@@ -1,2 +1,3 @@\n import sys\n+import os\n print(sys.argv)"},
             {"filename": "logo.png", "status": "added"}]
    tools, _, _ = make({("GET", f"/repos/{REPO}/pulls/7"): pr,
                        ("GET", f"/repos/{REPO}/pulls/7/files"): Resp(200, files)})
    data = tools["get_pr_diff"].run({}).data
    assert data["files"] == ["app.py"] and "+import os" in data["diff"]


def test_get_file_reads_head_branch():
    tools, _, session = make(dict(BASE_ROUTES))
    res = tools["get_file"].run({"path": "app.py"})
    assert res.ok and res.data["content"] == APP
    assert session.calls[-1]["params"] == {"ref": HEAD}


def test_get_file_large_file_fetched_raw():
    def route(headers, kw):
        if headers["Accept"] == "application/vnd.github.raw":
            return Resp(200, text="big file")
        return Resp(200, {"type": "file", "sha": "x", "encoding": "none", "content": ""})
    tools, _, _ = make({("GET", f"/repos/{REPO}/contents/big.txt"): route})
    assert tools["get_file"].run({"path": "big.txt"}).data["content"] == "big file"


@pytest.mark.parametrize("path", ["../secrets", "/etc/passwd", "a//b", "a/./b", "a\\b"])
def test_get_file_rejects_escaping_paths(path):
    tools, _, session = make(dict(BASE_ROUTES))
    res = tools["get_file"].run({"path": path})
    assert not res.ok and "invalid path" in res.error
    assert session.calls == []


def test_get_file_directory_and_missing():
    tools, _, _ = make({("GET", f"/repos/{REPO}/contents/src"): Resp(200, [{"name": "a.py"}])})
    assert "directory" in tools["get_file"].run({"path": "src"}).error
    res = tools["get_file"].run({"path": "nope.py"})
    assert not res.ok and "HTTP 404" in res.error


def test_run_tests_downloads_head_commit_and_runs_sandbox(tmp_path):
    import io
    import subprocess
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"def test_ok():\n    assert True\n"
        info = tarfile.TarInfo("acme-sandbox-aaa/test_app.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    tar_resp = Resp(200)
    tar_resp.content = buf.getvalue()

    seen = []
    def runner(cmd, **kw):
        if cmd[1] == "run":
            src = next(a for a in cmd if a.endswith(":/work:rw,Z") or a.endswith(":/work:ro,Z"))
            seen.append(sorted(p.name for p in Path(src.split(":")[0]).iterdir()))
        out = "1 passed in 0.01s" if "--network" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    session = FakeSession({("GET", f"/repos/{REPO}/tarball/{SHA}"): tar_resp})
    backend = GitHubBackend(EVENT, token="tok", session=session, runner=runner)
    res = {t.name: t for t in make_tools(backend)}["run_tests"].run({})
    assert res.ok, res.error
    assert res.data["passed"] is True and res.data["commit"] == SHA
    assert seen == [["test_app.py"], ["test_app.py"]]       # both containers saw the repo root
    assert session.calls[0]["stream"] is True


def test_get_ci_log_picks_failed_job_and_skips_own_run(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "100")
    runs = {"workflow_runs": [
        {"id": 100, "status": "in_progress", "conclusion": None},            # the agent itself
        {"id": 90, "status": "completed", "conclusion": "success", "name": "Lint"},
        {"id": 80, "status": "completed", "conclusion": "failure", "name": "CI", "html_url": "https://x/80"},
    ]}
    jobs = {"jobs": [{"id": 1, "name": "build", "conclusion": "success"},
                     {"id": 2, "name": "test", "conclusion": "failure"}]}
    tools, _, session = make({
        ("GET", f"/repos/{REPO}/actions/runs"): Resp(200, runs),
        ("GET", f"/repos/{REPO}/actions/runs/80/jobs"): Resp(200, jobs),
        ("GET", f"/repos/{REPO}/actions/jobs/2/logs"): Resp(200, text="x" * 50_000 + "ImportError: boom"),
    })
    data = tools["get_ci_log"].run({}).data
    assert data["conclusion"] == "failure" and data["run_url"] == "https://x/80"
    assert "job: test (failure)" in data["log"] and data["log"].rstrip().endswith("ImportError: boom")
    assert len(data["log"]) < 13_000                     # only the tail of the log
    assert session.calls[0]["params"]["head_sha"] == SHA
    assert not any("/jobs/1/" in c["path"] for c in session.calls)


def test_get_ci_log_no_runs():
    tools, _, _ = make({("GET", f"/repos/{REPO}/actions/runs"): Resp(200, {"workflow_runs": []})})
    data = tools["get_ci_log"].run({}).data
    assert data["log"] == "" and "no completed CI runs" in data["note"]


# ---- writes ----

def test_post_review_comment_payload():
    routes = dict(BASE_ROUTES)
    routes[("POST", f"/repos/{REPO}/pulls/7/comments")] = Resp(201, {"id": 55, "html_url": "https://c/55"})
    tools, _, session = make(routes)
    res = tools["post_review_comment"].run({"path": "app.py", "line": 2, "body": "unused import"})
    assert res.ok and res.data == {"comment_id": 55, "url": "https://c/55"}
    assert session.calls[-1]["json"] == {"body": "unused import", "commit_id": SHA, "path": "app.py",
                                         "line": 2, "side": "RIGHT"}


def test_post_review_comment_off_diff_never_calls_github():
    tools, _, session = make(dict(BASE_ROUTES))
    assert "not part of the diff" in tools["post_review_comment"].run({"path": "app.py", "line": 9, "body": "x"}).error
    assert "not changed" in tools["post_review_comment"].run({"path": "other.py", "line": 1, "body": "x"}).error
    assert not any(c["method"] == "POST" for c in session.calls)


def test_post_summary():
    tools, _, session = make({("POST", f"/repos/{REPO}/issues/7/comments"): Resp(201, {"id": 9, "html_url": "u"})})
    assert tools["post_summary"].run({"body": "Low risk"}).data == {"comment_id": 9, "url": "u"}
    assert session.calls[-1]["json"] == {"body": "Low risk"}


def test_push_fix_commits_to_pr_branch_and_advances_head():
    new = "import sys\nprint(sys.argv)\n"
    routes = dict(BASE_ROUTES)
    routes[("PUT", f"/repos/{REPO}/contents/app.py")] = Resp(200, {"commit": {"sha": "b" * 40}})
    routes[("POST", f"/repos/{REPO}/pulls/7/comments")] = Resp(201, {"id": 1, "html_url": "u"})
    tools, backend, session = make(routes)
    res = tools["push_fix"].run({"path": "app.py", "new_content": new, "message": "Remove unused import"})
    assert res.ok and res.data == {"sha": "b" * 40, "branch": HEAD}
    put = session.calls[-1]["json"]
    assert put["branch"] == HEAD and put["sha"] == "blob1" and put["message"] == "Remove unused import"
    assert base64.b64decode(put["content"]).decode() == new
    assert backend.head_sha == "b" * 40
    # later comments attach to the new head commit
    backend.session.routes[("GET", f"/repos/{REPO}/pulls/7")] = pr_route()
    tools["post_review_comment"].run({"path": "app.py", "line": 1, "body": "x"})
    assert session.calls[-1]["json"]["commit_id"] == "b" * 40


def test_push_fix_same_content_is_a_no_op():
    tools, _, session = make(dict(BASE_ROUTES))
    res = tools["push_fix"].run({"path": "app.py", "new_content": APP, "message": "m"})
    assert res.ok and res.data["unchanged"] is True
    assert not any(c["method"] == "PUT" for c in session.calls)


@pytest.mark.parametrize("pr,msg", [
    (pr_json(state="closed"), "not open"),
    (pr_json(head={"ref": "other", "sha": SHA, "repo": {"full_name": REPO}}), "expected"),
    (pr_json(head={"ref": HEAD, "sha": SHA, "repo": {"full_name": "evil/fork"}}), "fork"),
    (pr_json(head={"ref": HEAD, "sha": "c" * 40, "repo": {"full_name": REPO}}), "head moved"),
])
def test_push_fix_refusals(pr, msg):
    routes = dict(BASE_ROUTES)
    routes[("GET", f"/repos/{REPO}/pulls/7")] = pr_route(pr)
    tools, _, session = make(routes)
    res = tools["push_fix"].run({"path": "app.py", "new_content": "x", "message": "m"})
    assert not res.ok and msg in res.error
    assert not any(c["method"] == "PUT" for c in session.calls)


@pytest.mark.parametrize("branch", ["master", "main"])
def test_push_fix_never_targets_protected_branches(branch):
    event = PREvent(repo=REPO, pr_number=7, head_branch=branch, base_branch="develop", head_sha=SHA)
    pr = pr_json(head={"ref": branch, "sha": SHA, "repo": {"full_name": REPO}},
                 base={"ref": "develop", "repo": {"full_name": REPO, "default_branch": "develop"}})
    session = FakeSession({("GET", f"/repos/{REPO}/pulls/7"): pr_route(pr)})
    tools = {t.name: t for t in make_tools(GitHubBackend(event, token="tok", session=session))}
    res = tools["push_fix"].run({"path": "app.py", "new_content": "x", "message": "m"})
    assert not res.ok and "refusing to push" in res.error
    assert all(c["method"] == "GET" for c in session.calls)


# ---- error mapping ----

@pytest.mark.parametrize("resp,msg", [
    (Resp(401, {"message": "Bad credentials"}), "auth failed"),
    (Resp(403, {"message": "Resource not accessible by integration"}), "lacks permission"),
    (Resp(403, {"message": "API rate limit exceeded"}, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "123"}), "rate limit"),
    (Resp(422, {"message": "Validation Failed", "errors": [{"message": "line must be part of the diff"}]}), "line must be part of the diff"),
    (Resp(500, text="<html>oops</html>"), "HTTP 500"),
])
def test_http_errors_become_readable_tool_errors(resp, msg):
    tools, _, _ = make({("POST", f"/repos/{REPO}/issues/7/comments"): resp})
    res = tools["post_summary"].run({"body": "x"})
    assert not res.ok and msg in res.error


def test_network_errors_become_tool_errors():
    class Down(FakeSession):
        def request(self, *a, **kw):
            raise requests.ConnectionError("no route to host")
    tools = {t.name: t for t in make_tools(GitHubBackend(EVENT, token="tok", session=Down({})))}
    res = tools["get_pr_diff"].run({})
    assert not res.ok and "ConnectionError" in res.error


def test_token_never_appears_in_errors():
    tools, _, _ = make({("POST", f"/repos/{REPO}/issues/7/comments"): Resp(401, {"message": "Bad credentials"})})
    error = tools["post_summary"].run({"body": "x"}).error
    assert "Bearer" not in error
