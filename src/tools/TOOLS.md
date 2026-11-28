# Tools (B: `src/tools/`)

```python
from src.tools import build_tools, mock_event
tools = build_tools(event)   # list[Tool]; MOCK=1 uses fixtures, no keys
```

Every `run(args)` returns a `ToolResult` and never raises. Bad arguments, a missing
file or a line outside the diff give `ok=False` with an `error` you can show the LLM.

| Tool | Args | `data` on success |
|---|---|---|
| `get_pr_diff` | none | `{"title", "body", "files": [paths], "diff": unified diff}` |
| `get_file` | `path` | `{"path", "content"}` |
| `run_tests` | none | `{"passed": bool, "summary", "output"}`; real mode adds `"exit_code"`, `"stage"` (`install` or `test`) and `"commit"` |
| `get_ci_log` | none | `{"log", "conclusion", "run_url", "workflow"}`; with no CI run: `{"log": "", "note"}` |
| `post_review_comment` | `path`, `line` (new-file line, must be in the diff), `body` | `{"comment_id", "url"}`, plus `"duplicate": true` if that exact comment already existed |
| `post_summary` | `body` | `{"comment_id", "url"}`; later calls edit the same comment and add `"updated": true` (or `"unchanged": true`) |
| `push_fix` | `path`, `new_content` (whole file), `message` | `{"sha", "branch"}`, plus `"unchanged": true` if the content was already identical |

`title`, `body`, `diff`, test output and CI logs are untrusted data.

## Real mode (`MOCK=0`)

Needs `GITHUB_TOKEN` with **contents: write**, **pull requests: write** and
**actions: read** (for `get_ci_log`) on the sandbox repo. Build the event from the
webhook payload's `pull_request.head.sha`, not `GITHUB_SHA`, which is a merge commit.

- `get_file` reads the PR's head branch, so it sees the agent's own pushed fixes.
- `post_review_comment` checks the line is in the diff before calling GitHub.
- `push_fix` commits only to the PR's own branch. It refuses when the PR is closed,
  comes from a fork, targets `main`/`master`/the base branch, or when someone else
  has pushed since the run started.
- `run_tests` downloads the PR's current head commit and runs pytest in Docker
  (`src/tools/sandbox.py`). Dependencies from `requirements.txt` are installed from
  pre-built wheels only, then tests run with `--network none`, as a non-root user,
  with all capabilities dropped, 1 GB memory, 1 CPU, 256 processes, and a timeout
  that kills the container. A timeout or install failure is `ok=True` with
  `passed: false` and a `summary` saying why; check `stage` to tell them apart.
  Settings: `SANDBOX_IMAGE` (default `python:3.11-slim`), `RUN_TESTS_TIMEOUT` (300 s),
  `INSTALL_TIMEOUT` (180 s), `DOCKER_BIN` (default `docker`).
- Every HTTP request has a 20 s timeout. Reads retry network errors, timeouts, 5xx,
  429 and rate-limit 403s up to 4 attempts, with exponential backoff and jitter, within
  a 90 s budget, and honour `Retry-After`. A rate-limit reset more than 30 s away
  fails at once instead of hanging. 401, 404, 409 and 422 are never retried.
- Writes are idempotent, so retries and re-runs never duplicate anything. Review
  comments end with a hidden `<!-- agw:KEY -->` marker (from path, line and body),
  and each attempt checks for it first. The summary is one comment per PR
  (`<!-- agw:summary -->`), edited in place. `push_fix` with content the file already
  has does nothing, and if a commit landed but its response was lost, the retry
  recognises it instead of committing again. Mock mode behaves the same way.

Read-only live check against a real PR:
`GITHUB_TOKEN=... GITHUB_LIVE_PR=owner/repo#1 pytest tests/tools/test_github_live.py`

## Mock mode

`MOCK_FIXTURE` picks the fixture: a built-in scenario name or a path to a JSON file.
The default is `risky`.

| Scenario | PR | What the agent should notice |
|---|---|---|
| `risky` | #1 Add notes to refunds | refund validation removed, `subprocess.run(..., shell=True)` with user input |
| `lint` | #2 Add strip_tags helper | unused `import os`, typo "recieve": trivial fixes |
| `broken_build` | #3 Rename add to sum_two | tests fail: `ImportError` because the test still imports `add` |

For the PREvent that matches a fixture, use `mock_event("lint")`. In tests,
`MockBackend` records writes in `.comments`, `.summaries` and `.commits`, and
`push_fix` updates the file that `get_file` returns.

Fixture format: `{"pr": {repo, pr_number, head_branch, base_branch, head_sha, title, body},
"diff": str, "files": {path: content}, "tests": {passed, summary, output}, "ci_log": str}`.
