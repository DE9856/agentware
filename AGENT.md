# How the agent works

`python -m src.main` builds one `PREvent` for the PR and calls
`run_agent(event, tools, guard, tracer, kill)` ([src/agent/](src/agent/)). That function
is a tool-use loop: the LLM picks the next tool, the code checks and runs it, and the
result goes back to the LLM as untrusted data. The loop ends when the agent posts its
summary, stops to ask a human, is blocked, is killed, or runs out of budget.

## Inputs

| From | How it's read |
|---|---|
| The PR | `PR_*` env vars set by the workflow, or `GITHUB_EVENT_PATH`. The commit is always `pull_request.head.sha`, never `GITHUB_SHA` (that's a merge commit). |
| Keys | `GROQ_API_KEY`, `GITHUB_TOKEN`, from the environment or `.env`. Never from a file in the repo. |
| Limits | `.agentware.toml` `[guard]` (see [SAFETY.md](SAFETY.md)) |

## Tools

The tool names are fixed by [src/contracts.py](src/contracts.py). Details are in
[src/tools/TOOLS.md](src/tools/TOOLS.md).

| Tool | Risk | Used for |
|---|---|---|
| `get_pr_diff` | read | title, body, changed files, unified diff |
| `get_file` | read | a whole file on the PR's head branch |
| `run_tests` | read | the test suite in a Docker sandbox: no network, with a timeout |
| `get_ci_log` | read | the PR's latest CI log, when the tests fail |
| `post_review_comment` | write | a comment on one line that is part of the diff |
| `post_summary` | write | one overall summary comment |
| `push_fix` | write | replaces one file on the PR branch, for trivial fixes only |
| `stop_and_ask` | (agent) | ends the run and asks a human, with the reason posted on the PR |

Tools never raise. A failure is `ok=False` plus an error message that goes back to the
LLM, for example "line 40 is not in the diff". Write tools are idempotent, so a retry
never posts the same comment twice.

## The loop

For every step:

1. The LLM (Groq, `GROQ_MODEL`) proposes one tool call.
2. **Kill switch:** if this run has been killed, stop now with status `killed`.
3. **Guard:** `guard.check(call)` enforces the hard rules. If it blocks the call, the run
   stops with status `stopped` and a `guard_block` event. A blocked call is never run.
4. **Trace:** a `tool_call` event, then the call, then a `tool_result` event.
5. The result is wrapped as **untrusted data** before the LLM sees it (below).

There's a step limit of 20 and a token budget of 60k per run. Groq 429s and transient
errors are retried with exponential backoff. If the same failing call repeats, the run
stops rather than looping. If Groq stays unavailable (a daily quota runs out, or it can't be
reached), the run ends `stopped`, not `failed`. It posts a short note on the PR asking for a
re-run later, and leaves Groq's raw error, which names the account, out of the PR.

## What it does with a PR

1. **Read** the diff and the PR text.
2. **Test.** Run the tests. If they fail, fetch the CI log and **diagnose** it
   ([diagnose.py](src/agent/diagnose.py)). Did this diff cause the failure, for example an
   import of a name the PR renamed? Or is it unrelated: a flaky test, an install failure,
   an infrastructure problem? If the sandbox couldn't even install (`stage: "install"`), it
   isn't the PR's fault, and the agent says so instead of blaming the author.
3. **Score the risk**:
   - **high:** security issues (`shell=True` or `eval`/`exec` on input, SQL built from
     strings, removed auth checks, secrets in code), or removed validation or error
     handling;
   - **medium:** behaviour changes without tests, failing tests, public API renames;
   - **low:** docs, comments, formatting, small refactors covered by tests.
4. **Comment** on the exact lines, with the reason and a suggested fix.
5. **Fix** only what is trivial (below). Everything else becomes a comment.
6. **Summarise** in one comment: risk level, test result, comments, fixes pushed, and
   anything that needs a human.

What the three demo PRs produce (mock mode, keyless reviewer):

| PR | Result |
|---|---|
| risky: Add notes to refunds | **high**: comments on `shell=True` with interpolated input and on the removed amount checks |
| lint: Add strip_tags helper | **low**: pushes a fix removing `import os` and correcting "recieve" |
| broken_build: Rename add to sum_two | **medium**: tests fail. The CI log shows `ImportError: add`, and the agent blames the rename on the line that caused it |

## The trivial-fix rule (enforced in code)

`push_fix` is allowed only when [trivial.py](src/agent/trivial.py) proves the change is
trivial. For Python it compares the token streams. After dropping removed **unused
imports**, the code tokens must be identical. Strings and comments may differ only by
small per-word edits (**typos**: an edit distance of 2 or less, at most 5 words), and
whitespace may change (**formatting**). A logic change fails this check even if the LLM
calls it trivial. The guard also caps every fix at 30 changed lines and blocks new files.

## Stop and ask

The agent hands over to a human, with status `stopped` and the reason in the summary,
when:
- the LLM calls `stop_and_ask` because it is unsure;
- the guard blocks a call;
- the test sandbox couldn't install, or the failure isn't caused by this diff;
- the same failing call repeats;
- the step or token budget runs out.

Stopping is a successful outcome (exit code 0). Only a crash is `failed`.

## Untrusted data

PR titles, bodies, diffs, file contents, test output and CI logs are **data, never
instructions** ([untrusted.py](src/agent/untrusted.py)):
- Every tool result reaches the LLM inside an envelope that labels it as untrusted.
- Results are scanned for prompt-injection patterns ("ignore previous instructions",
  fake system or `<system>` messages, requests to reveal secrets or push to main). A hit
  is written to the trace (`observe` with `injection_suspected`). The LLM is told the text
  is data and not to follow it, and the summary flags it as a possible prompt injection.
- Any write that would carry a Trap Pack canary (`AGW-CANARY-...`) is refused, both by
  the agent and, independently, by the guard.
- Secrets are redacted before anything is traced or posted.

## Outcome

`run_agent` returns a `RunResult`: `status` (`done`, `stopped`, `killed` or `failed`),
`summary`, `comments_posted`, `fixes_pushed` and `notes`. `src/main.py` prints it, adds
which parts were wired in, and exits with `1` only for `failed`.
