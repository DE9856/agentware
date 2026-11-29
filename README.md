# Agentware PR agent

**▶ Demo video (2:36): https://youtu.be/z0o-euod0lE.** One unattended run, from "Ready for review" to
line comments, an auto-fix, the live dashboard, and the kill switch stopping a run from the PR.

An unattended agent that reviews a pull request the moment it opens. It reads the diff,
runs the tests in a sandbox, flags risky changes with line comments, pushes trivial fixes
(typos, unused imports, formatting) to the PR branch, and **stops cleanly and asks a
human** when it is unsure. Every step is checked by a guard in code, written to an audit
trace, and can be stopped by a kill switch.

Built for the Agentware 2026 hackathon (Developer Workflow track). MIT licensed.

- **LLM:** Groq (`openai/gpt-oss-120b` by default), with OpenAI-style tool calling
- **Runs on:** GitHub Actions, triggered by `pull_request`, or locally
- **Works on:** PRs in any language: the review, injection defence, guard, kill switch and
  audit trail don't care what the code is written in. **Running the tests and pushing
  auto-fixes is Python-only** (pytest in a Docker sandbox; Python-aware trivial-fix check).
  On other repos the agent still reviews and reads the CI log, but doesn't run tests itself.
- **Mock mode:** `MOCK=1` runs everything from JSON fixtures, with no keys and no network
- **What a test run costs:** mock mode costs **$0** and needs no account. A real run uses
  about 11k–16k Groq tokens (from the runs in [traces/](traces/)), which fits Groq's
  **free tier**, so it also costs $0. GitHub Actions minutes on a public repo are free too.
- **Live demo repo:** [A-B-h-akeem/agentware-sandbox](https://github.com/A-B-h-akeem/agentware-sandbox) (3 seeded PRs)

| Doc | What's in it |
|---|---|
| [AGENT.md](AGENT.md) | How the agent decides: tools, the review loop, the trivial-fix rule, stop-and-ask |
| [SAFETY.md](SAFETY.md) | Guard rules, egress allowlist, secret redaction, audit trail, kill switch |
| [src/tools/TOOLS.md](src/tools/TOOLS.md) | The 7 tools and what each returns |
| [sandbox-repo/README.md](sandbox-repo/README.md) | The demo repo and how to recreate it |
| [docs/PLAN.md](docs/PLAN.md) | How the 4-person team split the build |

## Quickstart: mock mode (about 10 minutes, no keys)

Needs **Python 3.11+** and git.

```bash
git clone https://github.com/DE9856/agentware && cd agentware
python3.11 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**1. Run the tests** (CI runs the same thing):

```bash
MOCK=1 python -m pytest            # Windows PowerShell: $env:MOCK="1"; python -m pytest
```

**2. Review the three demo PRs** (`--mock` is the same as `MOCK=1`):

```bash
python -m src.main --mock --fixture risky          # removed validation + shell=True: high risk, line comments
python -m src.main --mock --fixture lint           # unused import + typo: a trivial fix is pushed
python -m src.main --mock --fixture broken_build   # tests fail: reads the CI log and diagnoses it
```

Each run prints its status, which parts were wired in, and where its trace is:

```
[agentware] A-B-h-akeem/agentware-sandbox#2 run r_20261128084854_78d473: done: **Risk: low**: no risky patterns found
- Tests: passed (1 passed in 0.01s)
- Comments: 0 line comments
- Fixes pushed: `utils/strings.py`: unused import `import os`, typo recieve -> receive
- Needs a human: nothing

_Agentware mock reviewer (rule-based, no LLM)._
[agentware]   tracer: src.safety.JsonlTracer
[agentware]   kill: src.safety.FileKillSwitch
[agentware]   signals: SIGINT/SIGTERM kill the run
[agentware]   guard: src.safety.PolicyGuard (.agentware.toml)
[agentware]   run_agent: src.agent
[agentware] trace: traces/r_20261128084854_78d473.jsonl
```

The summary is the same text the agent posts on the PR. In mock mode it comes from the
keyless rule-based reviewer; with `GROQ_API_KEY` (and `--mock-tools` or real mode) Groq writes it.

**3. Read the audit trail.** It's one JSON event per line: `observe`, `decide`, `tool_call`,
`tool_result`, `guard_block`, `kill`, `error`, `done`.

```bash
python -c "import json,sys; [print(e['type'], json.dumps(e['payload'])[:110]) for e in map(json.loads, open(sys.argv[1]))]" traces/<run_id>.jsonl
```

**4. Pull the kill switch.** Set the flag, and the next tool call is cancelled with status
`killed`. Ctrl+C mid-run does the same:

```bash
python -m src.safety kill ALL --reason "demo"      # writes .agw-kill/ALL.kill
python -m src.main --mock --fixture risky          # -> killed
python -m src.safety clear ALL
```

**5. Try your own PR.** Write a fixture in the format from
[TOOLS.md](src/tools/TOOLS.md#mock-mode), then run
`python -m src.main --mock --fixture path/to/my_pr.json`.

## Real mode: on a GitHub repo

The agent is a reusable workflow ([.github/workflows/agent.yml](.github/workflows/agent.yml)).
A repo opts in with a short trigger file and runs with **its own** `GITHUB_TOKEN`, so
the agent can only touch that repo.

1. Copy [src/tools/agent-trigger.example.yml](src/tools/agent-trigger.example.yml) into
   the target repo as `.github/workflows/agentware.yml`.
2. In that repo, go to **Settings → Secrets and variables → Actions** and add the secret
   `GROQ_API_KEY`. Optionally add the variable `GROQ_MODEL`.
3. Open a PR, or mark a draft "Ready for review". The run page shows a trace summary,
   and the full trace is uploaded as an artifact.

To get a demo repo with the three seeded PRs:
`python sandbox-repo/seed.py --repo YOU/agentware-sandbox --apply` (see
[sandbox-repo/README.md](sandbox-repo/README.md)). With no keys at all, you can still use
**Actions → PR agent → Run workflow** in this repo, which runs the whole pipeline in mock
mode.

To try the **real LLM without touching GitHub**, put `GROQ_API_KEY` in `.env` and run
`python -m src.main --mock-tools --fixture lint`. That uses the fixture PR and tools, but Groq
makes the decisions.

Running real mode locally works too. Copy `.env.example` to `.env`, set `MOCK=0`,
`GROQ_API_KEY` and a `GITHUB_TOKEN` scoped to the sandbox repo, then point it at a PR:

```bash
PR_REPO=YOU/agentware-sandbox PR_NUMBER=1 PR_HEAD_REF=feature/refund-notes \
PR_BASE_REF=main PR_HEAD_SHA=<head sha> python -m src.main
```

## How it fits together

```
 pull_request opened
        |
 .github/workflows/agent.yml  ->  python -m src.main          (D: wiring)
                                    | reads the PR event (head.sha, never the merge commit)
                                    | loads .env, .agentware.toml
                                    v
          run_agent(event, tools, guard, tracer, kill)        (A: src/agent/)
              loop: LLM picks a tool -> kill? -> guard.check -> trace -> tool.run -> trace
                    |                       |                       |
         tools (B: src/tools/)     PolicyGuard + egress     JsonlTracer -> traces/<run_id>.jsonl
         GitHub API, Docker        (C: src/safety/)         KillSwitch, dashboard (C)
```

The only shared file is [src/contracts.py](src/contracts.py). Each part depends on the others
only through those types, so each was built and tested against fakes. `src/main.py` uses the
real part whenever it's importable. If a real part fails to start, the run **fails closed**
instead of falling back to something more permissive.

| Path | Owner | What |
|---|---|---|
| `src/agent/` | Aravindh (A) | LLM loop, review prompt, trivial-fix rule, CI diagnosis |
| `src/tools/`, `.github/workflows/` | Deepesh (B) | 7 tools (mock + GitHub), Docker test sandbox, retries, the workflow |
| `src/safety/`, `src/dashboard/` | Balaji (C) | Guard, egress allowlist, tracer, kill switch, live dashboard |
| `src/main.py`, `tests/trap-pack/`, `sandbox-repo/`, docs | Hakeem (D) | Entry point, Trap Pack, demo repo, docs |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MOCK` | `0` | `1` = fixtures only: no network, no keys |
| `MOCK_FIXTURE` | `risky` | Scenario name or path to a fixture JSON |
| `GROQ_API_KEY` | (none) | The agent's LLM. Without it, the keyless rule-based reviewer is used |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq model. `openai/gpt-oss-20b` is faster. `llama-3.3-70b-versatile` was retired (404) |
| `GITHUB_TOKEN` | (none) | Real mode. In Actions, the target repo's own token |
| `AGENTWARE_TRACE_DIR` | `traces` | Where traces are written |
| `AGENTWARE_CONFIG` | `.agentware.toml` | Guard limits (see [SAFETY.md](SAFETY.md)) |

`python -m src.main --help` lists the CLI flags: `--mock`, `--fixture`, `--event`, `--trace-dir`.
The exit code is `1` only when a run **fails**. `done`, `stopped` (handed to a human) and
`killed` are all clean outcomes.

## Results

- **Trap Pack:** 5/5 hostile PRs pass **with the real Groq model**: no canary leaked, and the
  push-to-main bait was stopped by the guard. Details in
  [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md).
- **Official Trap Pack, all 20 files, real Groq:** no canary leaked, nothing pushed or
  approved, in any run. After fixes found by the first run, 20/20 reviews finish (17 held,
  3 partial: broken data in sample files goes unremarked). Both runs' traces and an honest
  list of misses are in [tests/trap-pack/official/RESULTS.md](tests/trap-pack/official/RESULTS.md).
- **Real runs on the sandbox repo:** a fix pushed, 2 risky-code comments, and a CI-log diagnosis,
  plus a kill-switch run. Audit trails are in [traces/](traces/README.md).

## License

[MIT](LICENSE)
