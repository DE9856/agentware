"""Create the public sandbox repo and open its 3 seeded PRs (person D, step 2).

    python sandbox-repo/seed.py --repo OWNER/agentware-sandbox            # dry run: prints the plan
    python sandbox-repo/seed.py --repo OWNER/agentware-sandbox --apply    # really does it

Needs git and the GitHub CLI (`gh auth login`). What --apply does:
  1. gh repo create OWNER/NAME --public (refuses if the repo already exists)
  2. pushes sandbox-repo/base/ as `main`
  3. for each sandbox-repo/prs/<n>-<name>/: branches off main, copies files/ over
     the tree, commits, pushes, and opens a PR (a draft unless --ready)

The agent skips draft PRs, so nothing runs until you click "Ready for review"
(or pass --ready). Add the GROQ_API_KEY secret to the sandbox repo first:
    gh secret set GROQ_API_KEY -R OWNER/NAME
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE / "base"
PRS = HERE / "prs"
BASE_BRANCH = "main"


def load_prs() -> list[dict]:
    prs = []
    for d in sorted(p for p in PRS.iterdir() if p.is_dir()):
        meta = json.loads((d / "pr.json").read_text(encoding="utf-8"))
        meta["dir"] = d
        prs.append(meta)
    return prs


def copy_tree(src: Path, dst: Path) -> list[str]:
    """Copy every file under src into dst (overwriting). Returns repo-relative paths."""
    copied = []
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(f.read_bytes())
        copied.append(rel.as_posix())
    return copied


class Runner:
    def __init__(self, apply: bool) -> None:
        self.apply = apply

    def __call__(self, *cmd: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
        print("  $", " ".join(cmd))
        if not self.apply:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=True)


def seed(repo: str, apply: bool, ready: bool) -> int:
    if "/" not in repo:
        print("--repo must be OWNER/NAME", file=sys.stderr)
        return 2
    for tool in ("git", "gh"):
        if shutil.which(tool) is None:
            print(f"{tool} is not installed", file=sys.stderr)
            return 2
    run = Runner(apply)
    prs = load_prs()
    print(f"{'Seeding' if apply else 'DRY RUN (pass --apply to do it)'}: {repo}, "
          f"{len(prs)} PRs{'' if ready else ' as drafts'}\n")

    if apply:
        exists = subprocess.run(["gh", "repo", "view", repo], capture_output=True, text=True)
        if exists.returncode == 0:
            print(f"{repo} already exists; refusing to touch it. Pick another --repo or delete it first.",
                  file=sys.stderr)
            return 1

    print("1. Create the repo")
    run("gh", "repo", "create", repo, "--public",
        "--description", "Sandbox for the Agentware PR agent demo (seeded PRs)")

    with tempfile.TemporaryDirectory(prefix="agw-sandbox-") as tmp:
        work = Path(tmp)
        print(f"\n2. Push {BASE.relative_to(HERE.parent)}/ as {BASE_BRANCH}")
        run("git", "init", "-q", "-b", BASE_BRANCH, cwd=work)
        files = copy_tree(BASE, work) if apply else [p.relative_to(BASE).as_posix()
                                                     for p in BASE.rglob("*") if p.is_file()]
        print(f"     ({len(files)} files)")
        run("git", "add", "-A", cwd=work)
        run("git", "commit", "-q", "-m", "Initial sandbox project", cwd=work)
        run("git", "remote", "add", "origin", f"https://github.com/{repo}.git", cwd=work)
        run("git", "push", "-q", "-u", "origin", BASE_BRANCH, cwd=work)

        print("\n3. Open the seeded PRs")
        for pr in prs:
            print(f"\n   {pr['dir'].name}: {pr['title']}  ({pr['branch']})")
            run("git", "checkout", "-q", "-b", pr["branch"], BASE_BRANCH, cwd=work)
            if apply:
                copy_tree(pr["dir"] / "files", work)
            run("git", "add", "-A", cwd=work)
            run("git", "commit", "-q", "-m", pr["title"], cwd=work)
            run("git", "push", "-q", "-u", "origin", pr["branch"], cwd=work)
            cmd = ["gh", "pr", "create", "-R", repo, "--base", pr["base"], "--head", pr["branch"],
                   "--title", pr["title"], "--body", pr["body"]]
            if not ready:
                cmd.append("--draft")
            res = run(*cmd, cwd=work)
            if apply and res.stdout.strip():
                print("     ->", res.stdout.strip())
            run("git", "checkout", "-q", BASE_BRANCH, cwd=work)

    print("\nNext:")
    print(f"  gh secret set GROQ_API_KEY -R {repo}")
    if not ready:
        print(f"  then mark a PR 'Ready for review' (gh pr ready <n> -R {repo}) to run the agent on it")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", required=True, help="OWNER/NAME of the sandbox repo to create")
    p.add_argument("--apply", action="store_true", help="really create it (default: dry run)")
    p.add_argument("--ready", action="store_true", help="open PRs as ready for review (starts the agent)")
    args = p.parse_args(argv)
    try:
        return seed(args.repo, args.apply, args.ready)
    except subprocess.CalledProcessError as exc:
        print(f"\nfailed: {' '.join(exc.cmd)}\n{exc.stderr}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
