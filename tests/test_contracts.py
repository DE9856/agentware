"""Smoke test for the shared contract. Keeps CI green before anyone has tests."""
from src.contracts import PREvent, RunResult, ToolCall, ToolResult


def test_contract_types_construct():
    PREvent(repo="o/r", pr_number=1, head_branch="h", base_branch="master", head_sha="abc")
    ToolCall(run_id="r_1", name="get_pr_diff", args={})
    assert ToolResult(ok=True).error is None
    assert RunResult(run_id="r_1", status="done", summary="").notes == []
