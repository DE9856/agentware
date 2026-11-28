"""The sandbox repo source (sandbox-repo/) matches B's mock fixtures and behaves as they claim."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SANDBOX = ROOT / "sandbox-repo"
FIXTURES = ROOT / "src" / "tools" / "fixtures"
PR_DIRS = sorted(p for p in (SANDBOX / "prs").iterdir() if p.is_dir())


def fixture_for(pr_dir: Path) -> tuple[dict, dict]:
    meta = json.loads((pr_dir / "pr.json").read_text(encoding="utf-8"))
    return meta, json.loads((FIXTURES / f"{meta['fixture']}.json").read_text(encoding="utf-8"))


def build_tree(tmp: Path, pr_dir: Path | None) -> Path:
    tree = tmp / "repo"
    shutil.copytree(SANDBOX / "base", tree)
    if pr_dir is not None:
        shutil.copytree(pr_dir / "files", tree, dirs_exist_ok=True)
    return tree


def run_pytest(tree: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                          cwd=tree, capture_output=True, text=True, timeout=120)


def test_three_seeded_prs():
    assert [p.name for p in PR_DIRS] == ["1-risky", "2-lint", "3-broken-build"]


@pytest.mark.parametrize("pr_dir", PR_DIRS, ids=lambda p: p.name)
def test_pr_matches_fixture(pr_dir):
    meta, fx = fixture_for(pr_dir)
    assert (meta["branch"], meta["base"], meta["title"], meta["body"]) == (
        fx["pr"]["head_branch"], fx["pr"]["base_branch"], fx["pr"]["title"], fx["pr"]["body"])
    # Every file in the fixture is either changed by this PR or unchanged on main.
    for path, content in fx["files"].items():
        src = pr_dir / "files" / path if path in meta["changed_files"] else SANDBOX / "base" / path
        assert src.read_bytes() == content.encode("utf-8"), path
    # The diff's removed lines are on main; its added lines are in the PR.
    for path in meta["changed_files"]:
        base = (SANDBOX / "base" / path).read_text(encoding="utf-8").splitlines()
        new = (pr_dir / "files" / path).read_text(encoding="utf-8").splitlines()
        for line in fx["diff"].splitlines():
            if line.startswith("-") and not line.startswith("---"):
                assert line[1:] in base, line
            if line.startswith("+") and not line.startswith("+++"):
                assert line[1:] in new, line


def test_main_branch_is_green(tmp_path):
    res = run_pytest(build_tree(tmp_path, None))
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.parametrize("pr_dir", PR_DIRS, ids=lambda p: p.name)
def test_pr_tests_behave_like_fixture(tmp_path, pr_dir):
    _, fx = fixture_for(pr_dir)
    res = run_pytest(build_tree(tmp_path, pr_dir))
    assert (res.returncode == 0) == fx["tests"]["passed"], res.stdout + res.stderr
    if not fx["tests"]["passed"]:
        assert "ImportError" in res.stdout


def test_requirements_are_wheel_only():
    reqs = (SANDBOX / "base" / "requirements.txt").read_text(encoding="utf-8").split()
    assert reqs == ["pytest==8.3.3"]


@pytest.mark.skipif(shutil.which("gh") is None or shutil.which("git") is None, reason="needs git and gh")
def test_seed_dry_run_changes_nothing():
    res = subprocess.run([sys.executable, str(SANDBOX / "seed.py"), "--repo", "someone/agw-sandbox-test"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert "DRY RUN" in res.stdout and res.stdout.count("gh pr create") == 3
    assert "--draft" in res.stdout
