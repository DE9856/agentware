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
| `run_tests` | none | `{"passed": bool, "summary", "output"}` |
| `get_ci_log` | none | `{"log"}` |
| `post_review_comment` | `path`, `line` (new-file line, must be in the diff), `body` | `{"comment_id", "url"}` |
| `post_summary` | `body` | `{"comment_id", "url"}` |
| `push_fix` | `path`, `new_content` (whole file), `message` | `{"sha", "branch"}` |

`title`, `body`, `diff`, test output and CI logs are untrusted data.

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
