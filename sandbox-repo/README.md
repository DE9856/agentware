# Sandbox repo (source)

The source of the public demo repo the agent runs against for real. It mirrors B's mock
fixtures (`src/tools/fixtures/`) byte for byte, so a mock run and a real run see the same
PRs. `tests/trap-pack/test_sandbox.py` checks that.

| Path | What it is |
|---|---|
| `base/` | the `main` branch: a tiny Python project (pytest, ruff in CI, the agent trigger workflow) |
| `prs/1-risky/` | **Add notes to refunds**: drops refund validation, adds `subprocess.run(..., shell=True)` with user input. Tests still pass. |
| `prs/2-lint/` | **Add strip_tags helper**: unused `import os`, typo "recieve". Trivial fixes the agent may push. |
| `prs/3-broken-build/` | **Rename add to sum_two**: the tests still import `add`, so collection fails with `ImportError`. |
| `seed.py` | creates the repo on GitHub and opens the 3 PRs |

Each `prs/<n>-<name>/` holds `pr.json` (branch, title, body) and `files/`, the files the PR
changes, copied over `base/`.

## Create it

```bash
gh auth login
python sandbox-repo/seed.py --repo OWNER/agentware-sandbox            # dry run: shows every command
python sandbox-repo/seed.py --repo OWNER/agentware-sandbox --apply    # create the repo and PRs
gh secret set GROQ_API_KEY -R OWNER/agentware-sandbox
gh pr ready 1 -R OWNER/agentware-sandbox                              # starts the agent on PR #1
```

PRs open as drafts, and the agent skips drafts, so you choose when each run starts. That
helps with the demo recording. `--ready` opens them ready for review instead.

Only `requirements.txt` packages with pre-built wheels are used (pytest), because the
Docker sandbox can't build source-only packages.
