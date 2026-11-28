"""The submission docs exist, their links resolve, and the quickstart matches the code."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from src import main as m

ROOT = Path(__file__).resolve().parents[2]
DOCS = ["README.md", "AGENT.md", "SAFETY.md", "sandbox-repo/README.md"]
# Links to files that land later: teammates' folders (on master after CP2), files that
# need a manual add, and the Trap Pack results (step 5). Empty this set before submitting.
PENDING_PREFIXES = ("src/agent/", "src/safety/", "src/dashboard/", "tests/trap-pack/RESULTS.md",
                    ".agentware.toml", ".env.example")
# GuardConfig fields (src/safety/guard.py, person C). An unknown key makes the run fail closed.
GUARD_KEYS = {
    "protected_branches", "allow_write_paths", "deny_write_paths", "deny_read_paths",
    "max_fix_lines", "max_fix_bytes", "allow_new_files", "max_writes_per_run",
    "max_calls_per_tool", "max_calls_per_run", "allowed_link_hosts", "allowed_egress_hosts",
    "max_body_chars", "max_message_chars", "block_canaries",
}
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


@pytest.mark.parametrize("doc", DOCS + ["LICENSE"])
def test_doc_exists(doc):
    assert (ROOT / doc).is_file()


def test_license_is_mit():
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")


@pytest.mark.parametrize("doc", DOCS)
def test_relative_links_resolve(doc):
    path = ROOT / doc
    for target in LINK.findall(path.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        rel = target.split("#", 1)[0]
        resolved = (path.parent / rel).resolve()
        rel_path = resolved.relative_to(ROOT).as_posix() + ("/" if target.endswith("/") else "")
        if not resolved.exists() and rel_path.startswith(PENDING_PREFIXES):
            continue
        assert resolved.exists(), f"{doc}: broken link {target}"


def test_readme_quickstart_matches_cli():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    commands = re.findall(r"python -m src\.main([^\n#]*)", readme)
    flags = {f for cmd in commands for f in re.findall(r"(--[a-z-]+)", cmd)}
    known = {s for a in m.build_parser()._actions for s in a.option_strings}
    assert flags and flags <= known, flags - known
    for scenario in re.findall(r"--fixture ([a-z_]+)(?=[\s`]|$)", readme):  # names, not paths
        assert (ROOT / "src/tools/fixtures" / f"{scenario}.json").is_file(), scenario


@pytest.mark.skipif(not (ROOT / ".agentware.toml").exists(), reason=".agentware.toml not added yet")
def test_agentware_toml_guard_keys_are_valid():
    data = tomllib.loads((ROOT / ".agentware.toml").read_text(encoding="utf-8"))
    unknown = set(data.get("guard", {})) - GUARD_KEYS
    assert not unknown, f"unknown [guard] keys would make every run fail: {unknown}"
    try:
        from src.safety import GuardConfig  # type: ignore[attr-defined]
    except ImportError:
        return
    GuardConfig.from_toml(ROOT / ".agentware.toml")


@pytest.mark.skipif(not (ROOT / ".env.example").exists(), reason=".env.example not added yet")
def test_env_example_has_no_values_for_secrets():
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if re.search(r"KEY|TOKEN|SECRET", key) and not key.lstrip().startswith("#"):
            assert value.strip() == "", f"{key} must be empty in .env.example"
