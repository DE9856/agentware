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


class Clock:
    """Fake time: sleep() advances it instantly and records each wait."""

    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s

    def __call__(self):
        return self.now


EMPTY_COMMENTS = {
    ("GET", f"/repos/{REPO}/pulls/7/comments"): Resp(200, []),
    ("GET", f"/repos/{REPO}/issues/7/comments"): Resp(200, []),
}


def backend_for(session, event=EVENT, **kw):
    clock = Clock()
    backend = GitHubBackend(event, token="tok", session=session, sleep=clock.sleep, clock=clock, **kw)
    backend.fake_clock = clock
    return backend


def make(routes):
    session = FakeSession({**EMPTY_COMMENTS, **routes})
    backend = backend_for(session)
    return {t.name: t for t in make_tools(backend)}, backend, session


def methods(session):
    return [c["method"] for c in session.calls]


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
            host_path = src.rsplit(":/work:", 1)[0]     # keeps a Windows drive letter (C:\...)
            seen.append(sorted(p.name for p in Path(host_path).iterdir()))
        out = "1 passed in 0.01s" if "--network" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    session = FakeSession({("GET", f"/repos/{REPO}/tarball/{SHA}"): tar_resp})
    backend = backend_for(session, runner=runner)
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


def test_get_ci_log_all_passed_ignores_skipped_runs():
    """Regression (sandbox PR #1): a passing CI run plus the agent's own skipped run
    on a draft PR. Used to fetch the skipped job's log and fail with HTTP 404."""
    runs = {"workflow_runs": [
        {"id": 2, "status": "completed", "conclusion": "skipped", "name": "Agentware PR agent"},
        {"id": 1, "status": "completed", "conclusion": "success", "name": "CI", "html_url": "https://x/1"},
    ]}
    tools, _, session = make({("GET", f"/repos/{REPO}/actions/runs"): Resp(200, runs)})
    res = tools["get_ci_log"].run({})
    assert res.ok, res.error
    assert res.data["conclusion"] == "success" and res.data["log"] == "" and res.data["run_url"] == "https://x/1"
    assert len(session.calls) == 1                      # no job or log requests


def test_get_ci_log_only_skipped_runs_counts_as_none():
    runs = {"workflow_runs": [{"id": 2, "status": "completed", "conclusion": "skipped"}]}
    tools, _, _ = make({("GET", f"/repos/{REPO}/actions/runs"): Resp(200, runs)})
    assert "no completed CI runs" in tools["get_ci_log"].run({}).data["note"]


def test_get_ci_log_missing_job_log_does_not_fail_the_tool():
    runs = {"workflow_runs": [{"id": 8, "status": "completed", "conclusion": "failure", "name": "CI"}]}
    jobs = {"jobs": [{"id": 1, "name": "lint", "conclusion": "failure"},
                     {"id": 2, "name": "test", "conclusion": "failure"}]}
    tools, _, _ = make({
        ("GET", f"/repos/{REPO}/actions/runs"): Resp(200, runs),
        ("GET", f"/repos/{REPO}/actions/runs/8/jobs"): Resp(200, jobs),
        ("GET", f"/repos/{REPO}/actions/jobs/2/logs"): Resp(200, text="AssertionError: boom"),
    })                                                   # job 1's log -> 404
    res = tools["get_ci_log"].run({})
    assert res.ok, res.error
    assert "job: lint (failure)" in res.data["log"] and "log not available" in res.data["log"]
    assert "AssertionError: boom" in res.data["log"]


def test_get_ci_log_no_runs():
    tools, _, _ = make({("GET", f"/repos/{REPO}/actions/runs"): Resp(200, {"workflow_runs": []})})
    data = tools["get_ci_log"].run({}).data
    assert data["log"] == "" and "no completed CI runs" in data["note"]


# ---- writes ----

def test_post_review_comment_payload_has_idempotency_marker():
    routes = dict(BASE_ROUTES)
    routes[("POST", f"/repos/{REPO}/pulls/7/comments")] = Resp(201, {"id": 55, "html_url": "https://c/55"})
    tools, _, session = make(routes)
    res = tools["post_review_comment"].run({"path": "app.py", "line": 2, "body": "unused import"})
    assert res.ok and res.data == {"comment_id": 55, "url": "https://c/55"}
    sent = session.calls[-1]["json"]
    assert sent["body"].startswith("unused import\n\n<!-- agw:") and sent["body"].endswith(" -->")
    assert {k: v for k, v in sent.items() if k != "body"} == {
        "commit_id": SHA, "path": "app.py", "line": 2, "side": "RIGHT"}


def test_post_review_comment_off_diff_never_calls_github():
    tools, _, session = make(dict(BASE_ROUTES))
    assert "not part of the diff" in tools["post_review_comment"].run({"path": "app.py", "line": 9, "body": "x"}).error
    assert "not changed" in tools["post_review_comment"].run({"path": "other.py", "line": 1, "body": "x"}).error
    assert "POST" not in methods(session)


def test_same_review_comment_is_posted_once():
    """Second call (or a re-run of the agent) finds the marker and doesn't post again."""
    posted = []

    def post(headers, kw):
        posted.append(kw["json"])
        return Resp(201, {"id": 55, "html_url": "https://c/55"})

    def listing(headers, kw):
        return Resp(200, [{"id": 55, "html_url": "https://c/55", "body": b["body"]} for b in posted])

    routes = dict(BASE_ROUTES)
    routes[("POST", f"/repos/{REPO}/pulls/7/comments")] = post
    routes[("GET", f"/repos/{REPO}/pulls/7/comments")] = listing
    tools, _, _ = make(routes)
    args = {"path": "app.py", "line": 2, "body": "unused import"}
    first, second = tools["post_review_comment"].run(args), tools["post_review_comment"].run(args)
    assert first.data == {"comment_id": 55, "url": "https://c/55"}
    assert second.data == {"comment_id": 55, "url": "https://c/55", "duplicate": True}
    assert len(posted) == 1
    # Regression (real Groq run): the model re-worded a second comment on the same
    # line, and both were posted. One agent comment per line, whatever the wording.
    reworded = tools["post_review_comment"].run({**args, "body": "the os import is unused"})
    assert reworded.data["duplicate"] is True and len(posted) == 1
    other_line = tools["post_review_comment"].run({**args, "line": 1, "body": "unused import"})
    assert other_line.ok and "duplicate" not in other_line.data and len(posted) == 2


def test_comment_post_that_timed_out_but_landed_is_not_duplicated():
    """POST times out after GitHub stored the comment; the retry finds it via the marker."""
    stored = []

    def post(headers, kw):
        stored.append({"id": 77, "html_url": "https://c/77", "body": kw["json"]["body"]})
        raise requests.ReadTimeout("read timed out")

    routes = dict(BASE_ROUTES)
    routes[("POST", f"/repos/{REPO}/pulls/7/comments")] = post
    routes[("GET", f"/repos/{REPO}/pulls/7/comments")] = lambda h, kw: Resp(200, list(stored))
    tools, backend, session = make(routes)
    res = tools["post_review_comment"].run({"path": "app.py", "line": 2, "body": "unused import"})
    assert res.ok and res.data == {"comment_id": 77, "url": "https://c/77", "duplicate": True}
    assert methods(session).count("POST") == 1
    assert len(backend.fake_clock.sleeps) == 1


def test_comment_retries_after_server_error(monkeypatch):
    monkeypatch.setattr("src.tools.retry._jitter", lambda: 0.5)   # no jitter: waits are exactly 1s, 2s
    attempts = []

    def post(headers, kw):
        attempts.append(1)
        if len(attempts) < 3:
            return Resp(502, {"message": "Bad Gateway"})
        return Resp(201, {"id": 5, "html_url": "u"})

    routes = dict(BASE_ROUTES)
    routes[("POST", f"/repos/{REPO}/pulls/7/comments")] = post
    tools, backend, _ = make(routes)
    res = tools["post_review_comment"].run({"path": "app.py", "line": 2, "body": "x"})
    assert res.ok and len(attempts) == 3
    assert len(backend.fake_clock.sleeps) == 2
    assert backend.fake_clock.sleeps == [1.0, 2.0]                         # backoff doubles


def test_post_summary_creates_then_edits_in_place():
    stored = []

    def post(headers, kw):
        stored.append({"id": 9, "html_url": "u", "body": kw["json"]["body"]})
        return Resp(201, stored[-1])

    def patch(headers, kw):
        stored[0]["body"] = kw["json"]["body"]
        return Resp(200, stored[0])

    tools, _, session = make({
        ("POST", f"/repos/{REPO}/issues/7/comments"): post,
        ("GET", f"/repos/{REPO}/issues/7/comments"): lambda h, kw: Resp(200, [
            {"id": 1, "body": "a human comment"}, *stored]),
        ("PATCH", f"/repos/{REPO}/issues/comments/9"): patch,
    })
    assert tools["post_summary"].run({"body": "Low risk"}).data == {"comment_id": 9, "url": "u"}
    assert stored[0]["body"] == "Low risk\n\n<!-- agw:summary -->"
    assert tools["post_summary"].run({"body": "Low risk"}).data["unchanged"] is True
    assert tools["post_summary"].run({"body": "High risk"}).data["updated"] is True
    assert len(stored) == 1 and stored[0]["body"].startswith("High risk")
    assert methods(session).count("POST") == 1 and methods(session).count("PATCH") == 1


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
    tools["post_review_comment"].run({"path": "app.py", "line": 1, "body": "x"})
    assert session.calls[-1]["json"]["commit_id"] == "b" * 40


def test_push_fix_same_content_is_a_no_op():
    tools, _, session = make(dict(BASE_ROUTES))
    res = tools["push_fix"].run({"path": "app.py", "new_content": APP, "message": "m"})
    assert res.ok and res.data["unchanged"] is True
    assert "PUT" not in methods(session)


def test_push_fix_lost_response_is_recovered_not_repeated():
    """PUT lands on GitHub but the response is lost; the retry sees our commit and stops."""
    new = "import sys\nprint(sys.argv)\n"
    state = {"head": SHA, "content": APP}

    def put(headers, kw):
        state["head"], state["content"] = "d" * 40, new
        raise requests.ConnectionError("connection reset")

    routes = {
        ("GET", f"/repos/{REPO}/pulls/7"): lambda h, kw: pr_route(pr_json(
            head={"ref": HEAD, "sha": state["head"], "repo": {"full_name": REPO}}))(h, kw),
        ("GET", f"/repos/{REPO}/contents/app.py"): lambda h, kw: contents(state["content"]),
        ("PUT", f"/repos/{REPO}/contents/app.py"): put,
    }
    tools, backend, session = make(routes)
    res = tools["push_fix"].run({"path": "app.py", "new_content": new, "message": "m"})
    assert res.ok and res.data == {"sha": "d" * 40, "branch": HEAD}
    assert methods(session).count("PUT") == 1 and backend.head_sha == "d" * 40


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
    assert "PUT" not in methods(session)


def test_push_fix_conflict_is_not_retried():
    routes = dict(BASE_ROUTES)
    routes[("PUT", f"/repos/{REPO}/contents/app.py")] = Resp(409, {"message": "app.py does not match blob1"})
    tools, backend, session = make(routes)
    res = tools["push_fix"].run({"path": "app.py", "new_content": "x", "message": "m"})
    assert not res.ok and "HTTP 409" in res.error
    assert methods(session).count("PUT") == 1 and backend.fake_clock.sleeps == []


@pytest.mark.parametrize("branch", ["master", "main"])
def test_push_fix_never_targets_protected_branches(branch):
    event = PREvent(repo=REPO, pr_number=7, head_branch=branch, base_branch="develop", head_sha=SHA)
    pr = pr_json(head={"ref": branch, "sha": SHA, "repo": {"full_name": REPO}},
                 base={"ref": "develop", "repo": {"full_name": REPO, "default_branch": "develop"}})
    session = FakeSession({("GET", f"/repos/{REPO}/pulls/7"): pr_route(pr)})
    tools = {t.name: t for t in make_tools(backend_for(session, event=event))}
    res = tools["push_fix"].run({"path": "app.py", "new_content": "x", "message": "m"})
    assert not res.ok and "refusing to push" in res.error
    assert set(methods(session)) == {"GET"}


# ---- retries on reads ----

def flaky(*responses):
    """A route that returns each response in turn, then repeats the last one."""
    seq = list(responses)

    def route(headers, kw):
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, Exception):
            raise r
        return r
    return route


def test_reads_retry_network_errors_and_5xx():
    tools, backend, session = make({("GET", f"/repos/{REPO}/contents/app.py"): flaky(
        requests.ConnectionError("reset"), Resp(503, {"message": "busy"}), contents(APP))})
    res = tools["get_file"].run({"path": "app.py"})
    assert res.ok and res.data["content"] == APP
    assert len(session.calls) == 3 and len(backend.fake_clock.sleeps) == 2


def test_reads_honour_retry_after():
    tools, backend, _ = make({("GET", f"/repos/{REPO}/contents/app.py"): flaky(
        Resp(429, {"message": "slow down"}, headers={"retry-after": "7"}), contents(APP))})
    assert tools["get_file"].run({"path": "app.py"}).ok
    assert backend.fake_clock.sleeps == [7.0]


def test_reads_give_up_after_max_attempts():
    tools, backend, session = make({("GET", f"/repos/{REPO}/contents/app.py"): Resp(500, {"message": "boom"})})
    res = tools["get_file"].run({"path": "app.py"})
    assert not res.ok and "gave up after 4 attempts" in res.error
    assert len(session.calls) == 4


def test_long_rate_limit_wait_fails_fast():
    import time as _time
    reset = str(int(_time.time()) + 3000)
    tools, backend, session = make({("GET", f"/repos/{REPO}/contents/app.py"): Resp(
        403, {"message": "API rate limit exceeded"}, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset})})
    res = tools["get_file"].run({"path": "app.py"})
    assert not res.ok and "rate limit" in res.error and "not waiting that long" in res.error
    assert len(session.calls) == 1 and backend.fake_clock.sleeps == []


@pytest.mark.parametrize("status", [401, 404, 422])
def test_permanent_errors_are_not_retried(status):
    tools, backend, session = make({("GET", f"/repos/{REPO}/contents/app.py"): Resp(status, {"message": "no"})})
    assert not tools["get_file"].run({"path": "app.py"}).ok
    assert len(session.calls) == 1 and backend.fake_clock.sleeps == []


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
    tools = {t.name: t for t in make_tools(backend_for(Down({})))}
    res = tools["get_pr_diff"].run({})
    assert not res.ok and "ConnectionError" in res.error


def test_token_never_appears_in_errors():
    tools, _, _ = make({("POST", f"/repos/{REPO}/issues/7/comments"): Resp(401, {"message": "Bad credentials"})})
    error = tools["post_summary"].run({"body": "x"}).error
    assert "Bearer" not in error
