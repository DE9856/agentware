"""B's tools. The one entry point for everyone else:

    from src.tools import build_tools
    tools = build_tools(event)        # list[Tool], see src/contracts.py

MOCK=0 talks to GitHub with GITHUB_TOKEN. MOCK=1 (or mock=True) reads a JSON
fixture instead and needs no keys. Pick the
fixture with MOCK_FIXTURE=<scenario name or path>; built-in scenarios are in
src/tools/fixtures/ (risky, lint, broken_build). Data shapes: src/tools/TOOLS.md.
"""
from __future__ import annotations

import os

from src.contracts import PREvent
from src.tools.base import BaseTool
from src.tools.github import GitHubBackend
from src.tools.mock import MockBackend, load_fixture
from src.tools.registry import TOOL_NAMES, make_tools

__all__ = ["build_tools", "mock_event", "MockBackend", "GitHubBackend", "TOOL_NAMES"]


def is_mock() -> bool:
    return os.environ.get("MOCK", "0") == "1"


def mock_event(fixture: str | None = None) -> PREvent:
    """The PREvent described by a mock fixture, for running the agent with MOCK=1."""
    pr = load_fixture(fixture)["pr"]
    return PREvent(repo=pr["repo"], pr_number=pr["pr_number"], head_branch=pr["head_branch"],
                   base_branch=pr["base_branch"], head_sha=pr["head_sha"])


def build_tools(event: PREvent, mock: bool | None = None, fixture: str | None = None) -> list[BaseTool]:
    """Build the 7 tools for one PR. Returns them in the order listed in the contract."""
    if mock is None:
        mock = is_mock()
    if mock:
        return make_tools(MockBackend(load_fixture(fixture)))
    return make_tools(GitHubBackend(event, token=os.environ.get("GITHUB_TOKEN", "")))
