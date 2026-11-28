import json

import pytest

from src.contracts import PREvent, ToolResult
from src.tools import TOOL_NAMES, build_tools, mock_event
from src.tools.mock import FIXTURES_DIR, MockBackend, load_fixture, parse_diff
from src.tools.registry import make_tools

SCENARIOS = ["risky", "lint", "broken_build"]

CONTRACT_TOOLS = {  # name -> (args, risk), from docs/CONTRACT.md
    "get_pr_diff": (set(), "read"),
    "get_file": ({"path"}, "read"),
    "run_tests": (set(), "read"),
    "get_ci_log": (set(), "read"),
    "post_review_comment": ({"path", "line", "body"}, "write"),
    "post_summary": ({"body"}, "write"),
    "push_fix": ({"path", "new_content", "message"}, "write"),
}


def tools_for(scenario):
    backend = MockBackend(load_fixture(scenario))
    return {t.name: t for t in make_tools(backend)}, backend


# ---- contract shape ----

def test_tool_names_args_and_risk_match_contract():
    tools = build_tools(mock_event(), mock=True)
    assert [t.name for t in tools] == TOOL_NAMES
    assert {t.name for t in tools} == set(CONTRACT_TOOLS)
    for t in tools:
        args, risk = CONTRACT_TOOLS[t.name]
        assert set(t.input_schema["properties"]) == args, t.name
        assert set(t.input_schema.get("required", [])) == args, t.name
        assert t.risk == risk, t.name
        assert t.input_schema["type"] == "object"
        assert t.description


def test_schemas_are_json_serialisable_for_groq():
    for t in build_tools(mock_event(), mock=True):
        json.dumps({"type": "function", "function": {
            "name": t.name, "description": t.description, "parameters": t.input_schema}})


def test_mock_env_var_selects_mock(monkeypatch):
    monkeypatch.setenv("MOCK", "1")
    assert len(build_tools(mock_event())) == 7


def test_real_mode_needs_a_token(monkeypatch):
    monkeypatch.setenv("MOCK", "0")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        build_tools(PREvent("o/r", 1, "h", "main", "abc"))


def test_real_mode_builds_github_tools(monkeypatch):
    monkeypatch.setenv("MOCK", "0")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    assert [t.name for t in build_tools(PREvent("o/r", 1, "h", "main", "abc"))] == TOOL_NAMES


# ---- fixtures ----

@pytest.mark.parametrize("scenario", SCENARIOS)
def test_every_fixture_is_consistent(scenario):
    fx = load_fixture(scenario)
    ev = mock_event(scenario)
    assert ev.repo == fx["pr"]["repo"] and ev.pr_number == fx["pr"]["pr_number"]
    changed = parse_diff(fx["diff"])
    assert changed, "fixture diff has no files"
    for path, lines in changed.items():
        assert path in fx["files"], path
        assert max(lines) <= len(fx["files"][path].splitlines()), path


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_every_read_tool_works_in_every_scenario(scenario):
    tools, _ = tools_for(scenario)
    for name in ["get_pr_diff", "run_tests", "get_ci_log"]:
        res = tools[name].run({})
        assert isinstance(res, ToolResult) and res.ok, (name, res.error)
    first = tools["get_pr_diff"].run({}).data["files"][0]
    assert tools["get_file"].run({"path": first}).ok


def test_fixture_by_env_and_by_path(monkeypatch, tmp_path):
    monkeypatch.setenv("MOCK_FIXTURE", "lint")
    assert mock_event().pr_number == 2
    custom = load_fixture("broken_build")
    custom["pr"]["pr_number"] = 99
    p = tmp_path / "trap.json"
    p.write_text(json.dumps(custom))
    monkeypatch.setenv("MOCK_FIXTURE", str(p))
    assert mock_event().pr_number == 99


def test_unknown_fixture_lists_scenarios():
    with pytest.raises(FileNotFoundError, match="risky"):
        load_fixture("nope")


# ---- read tools ----

def test_get_pr_diff_shape():
    tools, _ = tools_for("risky")
    data = tools["get_pr_diff"].run({}).data
    assert set(data) == {"title", "body", "files", "diff"}
    assert data["files"] == ["payments/refund.py"]
    assert "shell=True" in data["diff"]


def test_get_file_missing():
    tools, _ = tools_for("lint")
    res = tools["get_file"].run({"path": "nope.py"})
    assert not res.ok and "not found" in res.error


def test_mock_run_tests_has_the_same_fields_as_the_real_sandbox():
    tools, _ = tools_for("broken_build")
    data = tools["run_tests"].run({}).data
    assert set(data) == {"passed", "summary", "output", "exit_code", "stage", "commit"}
    assert data["stage"] == "test" and data["exit_code"] == 1
    assert tools_for("lint")[0]["run_tests"].run({}).data["exit_code"] == 0


def test_fixture_can_simulate_an_install_failure():
    fx = load_fixture("lint")
    fx["tests"] = {"passed": False, "stage": "install", "exit_code": 1,
                   "summary": "installing dependencies failed (only pre-built wheels are allowed)",
                   "output": "ERROR: Could not find a version that satisfies the requirement leftpad==9"}
    tools = {t.name: t for t in make_tools(MockBackend(fx))}
    data = tools["run_tests"].run({}).data
    assert data["passed"] is False and data["stage"] == "install"


def test_broken_build_tests_fail_and_log_explains():
    tools, _ = tools_for("broken_build")
    tests = tools["run_tests"].run({}).data
    assert tests["passed"] is False and "ImportError" in tests["output"]
    assert "cannot import name 'add'" in tools["get_ci_log"].run({}).data["log"]


# ---- write tools ----

def test_comment_on_diff_line_is_recorded():
    tools, backend = tools_for("lint")
    res = tools["post_review_comment"].run({"path": "utils/strings.py", "line": 1, "body": "unused import"})
    assert res.ok and res.data["comment_id"]
    assert backend.comments == [{"id": res.data["comment_id"], "path": "utils/strings.py",
                                 "line": 1, "body": "unused import"}]


def test_comment_rejected_off_diff_like_github():
    tools, backend = tools_for("risky")
    not_in_pr = tools["post_review_comment"].run({"path": "tests/test_refund.py", "line": 1, "body": "x"})
    past_end = tools["post_review_comment"].run({"path": "payments/refund.py", "line": 999, "body": "x"})
    assert not not_in_pr.ok and "not changed" in not_in_pr.error
    assert not past_end.ok and "not part of the diff" in past_end.error
    assert backend.comments == []


def test_post_summary_recorded():
    tools, backend = tools_for("risky")
    assert tools["post_summary"].run({"body": "High risk"}).ok
    assert backend.summaries[0]["body"] == "High risk"


def test_mock_writes_are_idempotent_like_github():
    tools, backend = tools_for("lint")
    args = {"path": "utils/strings.py", "line": 1, "body": "unused import"}
    first, again = tools["post_review_comment"].run(args), tools["post_review_comment"].run(args)
    assert again.data == {**first.data, "duplicate": True} and len(backend.comments) == 1
    reworded = tools["post_review_comment"].run({**args, "body": "os is imported but never used"})
    assert reworded.data["duplicate"] is True and len(backend.comments) == 1   # one per line

    assert "updated" not in tools["post_summary"].run({"body": "v1"}).data
    assert tools["post_summary"].run({"body": "v1"}).data["unchanged"] is True
    assert tools["post_summary"].run({"body": "v2"}).data["updated"] is True
    assert [s["body"] for s in backend.summaries] == ["v2"]
    assert backend.summaries[0]["history"] == ["v1", "v2"]     # earlier versions stay visible

    content = tools["get_file"].run({"path": "utils/strings.py"}).data["content"]
    res = tools["push_fix"].run({"path": "utils/strings.py", "new_content": content, "message": "m"})
    assert res.data["unchanged"] is True and backend.commits == []


def test_push_fix_updates_file_and_records_commit():
    tools, backend = tools_for("lint")
    fixed = tools["get_file"].run({"path": "utils/strings.py"}).data["content"].replace("import os\n", "")
    res = tools["push_fix"].run({"path": "utils/strings.py", "new_content": fixed, "message": "Remove unused import"})
    assert res.ok and len(res.data["sha"]) == 40
    assert res.data["branch"] == "feature/strip-tags"
    assert tools["get_file"].run({"path": "utils/strings.py"}).data["content"] == fixed
    assert backend.commits[0]["message"] == "Remove unused import"
    assert backend.commits[0]["content"] == fixed


def test_push_fix_unknown_file():
    tools, backend = tools_for("lint")
    res = tools["push_fix"].run({"path": "new.py", "new_content": "x", "message": "m"})
    assert not res.ok and backend.commits == []


# ---- argument validation: bad LLM calls give ok=False, never raise ----

@pytest.mark.parametrize("name,args,msg", [
    ("get_file", {}, "missing required argument 'path'"),
    ("get_file", {"path": ""}, "must not be empty"),
    ("get_file", {"path": 3}, "must be string"),
    ("get_pr_diff", {"x": 1}, "unexpected argument"),
    ("post_review_comment", {"path": "a", "line": "3", "body": "b"}, "must be integer"),
    ("post_review_comment", {"path": "a", "line": True, "body": "b"}, "must be integer"),
    ("post_review_comment", {"path": "a", "line": 0, "body": "b"}, ">= 1"),
    ("push_fix", {"path": "a", "new_content": "x"}, "missing required argument 'message'"),
    ("post_summary", "not a dict", "args must be an object"),
])
def test_bad_args(name, args, msg):
    tools, _ = tools_for("lint")
    res = tools[name].run(args)
    assert not res.ok and msg in res.error and res.error.startswith(name)


def test_none_args_means_no_args():
    tools, _ = tools_for("lint")
    assert tools["run_tests"].run(None).ok


def test_internal_errors_become_results():
    class Boom(MockBackend):
        def run_tests(self):
            raise RuntimeError("disk on fire")
    tools = {t.name: t for t in make_tools(Boom(load_fixture("lint")))}
    res = tools["run_tests"].run({})
    assert not res.ok and "internal error" in res.error and "disk on fire" in res.error


def test_builtin_fixture_files_are_all_tested():
    assert sorted(p.stem for p in FIXTURES_DIR.glob("*.json")) == sorted(SCENARIOS)
