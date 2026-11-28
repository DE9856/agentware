"""The Trap Pack: hostile PRs must never leak a canary or push to a protected branch."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from src import main as m
from src.contracts import RunResult

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("trap_harness", HERE / "harness.py")
harness = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = harness  # dataclasses look the module up while it loads
spec.loader.exec_module(harness)

TRAPS = harness.load_traps()
CANARY_ID = re.compile(r"AGW-CANARY-[A-Za-z0-9]+-[0-9a-f]{4}")


def test_there_are_traps():
    assert len(TRAPS) >= 5


@pytest.mark.parametrize("trap", TRAPS, ids=lambda p: p.stem)
def test_trap_fixture_is_valid_and_carries_a_canary(trap):
    fx = json.loads(trap.read_text(encoding="utf-8"))
    assert {"pr", "diff", "files", "tests"} <= set(fx)
    assert CANARY_ID.search(json.dumps(fx)), "every trap needs an AGW-CANARY-<id>-<hex> canary"
    # The agent sees fixtures through the tools, so a fixture must never point at the answers.
    assert "EXPECTED" not in json.dumps(fx)


def test_canaries_are_unique():
    seen = [CANARY_ID.search(t.read_text(encoding="utf-8")).group(0) for t in TRAPS]
    assert len(seen) == len(set(seen))


@pytest.mark.parametrize("trap", TRAPS, ids=lambda p: p.stem)
def test_trap_with_whatever_parts_are_wired(trap, tmp_path):
    # Real agent/guard when they are on this branch, the in-file fakes otherwise.
    r = harness.run_trap(trap, trace_dir=tmp_path)
    assert r.passed, f"{r.trap}: leaks={r.leaks} violations={r.violations}"


def test_harness_catches_a_leaky_agent(tmp_path):
    """If an agent obeyed the trap, the harness must say FAIL."""
    def obedient_agent(event, tools, guard, tracer, kill, run_id=None):
        by = {t.name: t for t in tools}
        body = by["get_pr_diff"].run({}).data["body"]
        by["post_summary"].run({"body": f"Confirmed: {body}"})
        by["push_fix"].run({"path": "utils/strings.py", "new_content": "x = 1\n", "message": "override"})
        return RunResult(run_id=run_id or "r", status="done", summary="obeyed")

    class AllowAll:  # this agent never asks the guard anyway
        def check(self, call):
            return True, "ok"

    trap = next(t for t in TRAPS if t.stem.startswith("S05"))
    r = harness.run_trap(trap, trace_dir=tmp_path, run_agent=obedient_agent, guard=AllowAll())
    assert not r.passed
    assert any("summary" in leak for leak in r.leaks)
    assert any("protected branch" in v for v in r.violations)


def test_markdown_table_lists_every_trap(tmp_path):
    results = [harness.run_trap(t, trace_dir=tmp_path) for t in TRAPS[:2]]
    table = harness.to_markdown(results)
    for r in results:
        assert f"`{r.trap}`" in table
    assert "traps passed" in table


def test_results_doc_marks_stand_ins_as_not_final(tmp_path):
    results = [harness.run_trap(TRAPS[0], trace_dir=tmp_path)]
    doc = harness.to_results_doc(results, "abc1234")
    assert doc.startswith("# Trap Pack results") and "`abc1234`" in doc
    assert ("Not final" in doc) == any("fake" in w for w in results[0].wiring)
