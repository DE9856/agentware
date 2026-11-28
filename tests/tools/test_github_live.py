"""Read-only check against a real PR. Skipped unless GITHUB_LIVE_PR=owner/repo#N is set.

    GITHUB_TOKEN=... GITHUB_LIVE_PR=A-B-h-akeem/agentware-sandbox#1 pytest tests/tools/test_github_live.py
"""
import os
import re

import pytest

from src.contracts import PREvent
from src.tools.github import GitHubBackend
from src.tools.registry import make_tools

LIVE = os.environ.get("GITHUB_LIVE_PR", "")
pytestmark = pytest.mark.skipif(not (LIVE and os.environ.get("GITHUB_TOKEN")),
                                reason="set GITHUB_LIVE_PR=owner/repo#N and GITHUB_TOKEN to run")


@pytest.fixture(scope="module")
def tools():
    m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", LIVE)
    assert m, "GITHUB_LIVE_PR must look like owner/repo#123"
    import requests
    repo, number = m.group(1), int(m.group(2))
    token = os.environ["GITHUB_TOKEN"]
    pr = requests.get(f"https://api.github.com/repos/{repo}/pulls/{number}", timeout=20,
                      headers={"Authorization": f"Bearer {token}", "User-Agent": "agentware-pr-agent"}).json()
    event = PREvent(repo=repo, pr_number=number, head_branch=pr["head"]["ref"],
                    base_branch=pr["base"]["ref"], head_sha=pr["head"]["sha"])
    return {t.name: t for t in make_tools(GitHubBackend(event, token=token))}


def test_live_read_tools(tools):
    diff = tools["get_pr_diff"].run({})
    assert diff.ok, diff.error
    assert diff.data["files"], "PR has no changed text files"
    f = tools["get_file"].run({"path": diff.data["files"][0]})
    assert f.ok, f.error
    ci = tools["get_ci_log"].run({})
    assert ci.ok, ci.error
