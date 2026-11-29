# Safety

The agent runs unattended and has write access to a repo, so every safety property is
**enforced in code**, not just asked for in the prompt. There are four layers, and each
one works even if the layer above it fails:

1. **Guardrails:** a policy guard checks every tool call before it runs, and an egress
   allowlist checks every outbound connection.
2. **Audit trail:** every step is written to a redacted JSONL trace.
3. **Live monitoring:** a dashboard tails the trace while the run is in progress.
4. **Kill switch:** stops a run between tool calls, cleanly, with status `killed`.

The rule the agent follows for every tool call ([src/agent/](src/agent/)):

```
kill.is_killed(run_id)?   -> yes: trace kill, stop with status killed
tracer.emit(tool_call)
guard.check(call)?        -> blocked: trace guard_block, stop with status stopped (call never runs)
tool.run(args) -> tracer.emit(tool_result)
```

## 1. Guardrails

### Policy guard ([src/safety/guard.py](src/safety/guard.py))

`PolicyGuard` implements the contract's `Guard.check(call) -> (allowed, reason)`.
`src/main.py` builds it from the `[guard]` table of [.agentware.toml](.agentware.toml).
`check` never raises. If the guard hits an internal error, the call is **blocked**
(fail closed). Reasons look like `"<rule>: <detail>"` and never contain a secret's value.

| # | Rule | Default |
|---|---|---|
| 1 | Known tools only: anything outside the 7 contract tools is blocked | |
| 2 | No push to a protected branch: `push_fix` never targets `main`, `master` or the PR's base branch | `protected_branches` |
| 3 | Path rules: relative paths only, no `..`. Secret files can't be **read**. Fixes may only **write** source files, never CI config, git files, `.agentware.toml`, `src/safety/` or `traces/` | `allow_write_paths`, `deny_write_paths`, `deny_read_paths` |
| 4 | Max lines per fix, measured against the current file. No new files | `max_fix_lines = 30`, `allow_new_files = false` |
| 5 | Write caps per run, per tool, and a total backstop against runaway loops | `max_writes_per_run = 25`; `push_fix` 5, `post_review_comment` 20, `post_summary` 2; `max_calls_per_run = 200` |
| 6 | Link allowlist: posted text may only link to allowlisted hosts | `allowed_link_hosts` |
| 7 | Secret and canary check on every outgoing string: comments, summary, commit message, fixed file | `block_canaries = true` |

Pushing to the default branch is blocked **twice**: by the guard, and again inside B's
`push_fix`. That tool also refuses closed PRs, PRs from forks, and branches someone else
has pushed to since the run started.

A fix also has to pass the agent's **trivial-fix check** ([AGENT.md](AGENT.md#the-trivial-fix-rule-enforced-in-code)):
only unused imports, typos and formatting. Anything else becomes a comment.

### Egress allowlist ([src/safety/egress.py](src/safety/egress.py))

In real mode, `src/main.py` installs a process-wide allowlist. Any connection to a host
outside it fails before DNS, and is traced as `guard_block` with the host:

`api.github.com`, `codeload.github.com`, `pipelines.actions.githubusercontent.com`,
`*.blob.core.windows.net` (CI log downloads), `api.groq.com`, `pypi.org`,
`files.pythonhosted.org`, `localhost` (dashboard).

### Sandboxed tests

`run_tests` runs the PR's code in a Docker container with **no network** and a timeout.
The PR's code is never checked out or run on the Actions runner itself.

### Untrusted input

PR text, diffs, files, test output and CI logs are treated as data. They reach the LLM
inside an "untrusted data" envelope, are scanned for prompt injection, and any write
carrying an `AGW-CANARY-` token is refused by both the agent and the guard. Details are
in [AGENT.md](AGENT.md#untrusted-data). The [Trap Pack](tests/trap-pack/) tests this with
hostile PRs.

## 2. Audit trail ([src/safety/tracer.py](src/safety/tracer.py))

Every run writes `traces/<run_id>.jsonl`, one event per line:

```json
{"run_id": "r_20261128062340_74f037", "ts": "2026-11-28T06:23:40.112Z", "type": "tool_call", "payload": {"name": "get_pr_diff", "args": {}}}
```

Event types: `observe`, `decide`, `tool_call`, `tool_result`, `guard_block`, `kill`,
`error`, `done`.

- **Redacted before writing:**
  - GitHub tokens and PATs, Groq/OpenAI/Stripe/AWS/Google/Slack keys, JWTs, bearer
    tokens, private keys, and credentials in URLs;
  - `key = value` style assignments;
  - the value of every secret-looking environment variable (`*KEY*`, `*TOKEN*`,
    `*SECRET*`, `*PASSWORD*`).
- Long strings are truncated. Each line is flushed as soon as it's written, so the
  dashboard sees it live.
- In Actions, the trace is uploaded as a build artifact (kept 30 days), and a summary
  table is shown on the run page.
- `src/main.py` never crashes without a trace. Any exception becomes an `error` event and
  status `failed`.

## 3. Live monitoring (dashboard)

[src/dashboard/](src/dashboard/) is a small local web page (standard library only). It tails
`traces/*.jsonl` while a run is in progress and has a **Kill** button.

```bash
python -m src.dashboard                 # http://127.0.0.1:8765
python -m src.main --mock --fixture risky   # in a second terminal: watch it live
```

- **Live:** the page polls new trace lines and renders each event (tool calls, results,
  guard blocks, kills). It lists runs newest first, each with its kill status.
- **Kill button:** calls `FileKillSwitch.kill(run_id, reason, by="dashboard")` for the run
  on screen, or for `ALL`. The agent sees it at its next check. That works because
  `src/main.py` gives the tracer, the kill switch and the agent the same `run_id`.
- **Locked down:**
  - it binds to `127.0.0.1` only, with no host option;
  - requests must carry a `127.0.0.1`/`localhost` `Host` header (stops DNS rebinding);
  - the kill request must be same-origin JSON;
  - every trace value is HTML-escaped, since traces hold untrusted PR text;
  - a strict Content-Security-Policy allows no inline scripts.

Options: `--port`, `--traces <dir>`, `--kill-dir <dir>` (default `AGW_KILL_DIR` or `.agw-kill`).

**Replay a finished run** (any trace, including a downloaded Actions artifact):
`python -m src.dashboard --trace <file.jsonl|artifact.zip> --replay-speed 2`. It shows the events one by one,
with real gaps divided by N (each capped at 2 s; `0` shows them all at once), and has no Kill buttons.

## 4. Kill switch

`FileKillSwitch` ([src/safety/killswitch.py](src/safety/killswitch.py)). A kill stops the run
**mid-call**, not just before the next one:

- **A read call that is running is cancelled.** `src/main.py` runs every read on a worker
  thread and checks the switch every 0.2 s. A running `run_tests` has its Docker container
  killed (`docker kill`), and the call returns `killed: ... cancelled mid-call` at once.
- **A Groq rate-limit backoff** (up to a minute) checks the switch every 0.25 s and ends
  the run at once.
- **A write that has already been sent to GitHub is let finish.** It takes about a
  second, and cutting it off would leave the trace unsure whether the comment or commit
  landed. A write that hasn't started is cancelled.

The pending call is cancelled, **one** `kill` event is traced
(`source`: file, all, signal or error; `by`; redacted `reason`), and the run ends with status
`killed`. That's exit code 0, because a kill is a clean stop, not a crash. The same switch is
passed to the guard, so after a kill **every** tool call is refused with a `killed:` reason,
even if a loop forgets to check.

Ways to trigger it:
- **Flag file:** `.agw-kill/ALL.kill` stops every run, and `.agw-kill/<run_id>.kill` stops
  one. The folder is `AGW_KILL_DIR` if set, and `.agw-kill/` is gitignored. Use the CLI:
  `python -m src.safety kill <run_id|ALL> --reason "looks wrong"`, `python -m src.safety status [<run_id>]`,
  and `python -m src.safety clear <run_id|ALL>`.
- **Dashboard:** the Kill button (above) writes the same flag file.
- **From the PR, on GitHub (remote kill):** add the label **`agentware:stop`** to the PR,
  from the browser or the GitHub phone app. In real mode the kill switch checks the PR's
  labels every 3 s ([src/safety/remote_kill.py](src/safety/remote_kill.py)), so the run is
  killed within about 3 s, even mid-call. The trace's `kill` event says who added it
  (`by: github:@login`).
  - Only people with write or triage access can add labels, and PR text can't.
  - The label stays on the PR, so later runs on that PR are killed at their first check
    until someone removes it.
  - Set `AGENTWARE_STOP_LABEL` to use another label name.
  - If GitHub can't be reached, the label check reports "not killed" and the other
    triggers still work.
- **In Actions:** cancel the workflow run. Cancelling sends SIGINT. `src/main.py` installs
  signal handlers that latch the kill, so the run ends `killed` at its next check, and the
  trace summary and upload steps still run: the `kill` event lands in the run's artifacts. A
  second signal (a stuck `run_tests`) exits with code 130, after the `kill` line is on disk.
  A newer push to the PR also cancels the older run (concurrency group).
- **Locally:** Ctrl+C works the same way.

Guarantees: once killed, a run stays killed (latched). If a flag can't be checked, the run
counts as killed (fail closed).

```bash
python -m src.safety kill ALL --reason demo
python -m src.main --mock --fixture risky        # -> killed
python -m src.safety clear ALL
```

## Secrets and permissions

- Keys come **only** from environment variables or a local `.env`, which is gitignored and
  has a committed `.env.example` template. CI runs `gitleaks` over the full history on
  every push and PR.
- In Actions, the agent runs with the **target repo's own** `GITHUB_TOKEN`, scoped to
  `contents: write`, `pull-requests: write` and `actions: read`, so it can only touch that
  repo.
- It never runs on PRs from forks, which are untrusted and get no secrets, or on drafts.
  Commits it pushes use `GITHUB_TOKEN`, which never triggers another run, so it can't loop
  on its own fixes.
- CI runs every test with `MOCK=1` and no keys.
