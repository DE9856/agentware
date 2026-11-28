# Agentware PR agent: 4-person build plan

This is for the **Developer Workflow** track of the Agentware 2026 hackathon. The agent runs when a pull request opens. It reads the diff, runs the tests in a sandbox, flags risky changes, leaves line comments, and pushes trivial fixes itself. It does all of this unattended, and it stops cleanly when something looks wrong.

- **Agent's LLM:** Groq (`groq` Python SDK, tool calling, model from `GROQ_MODEL`)
- **Dev tool:** each person uses Claude Code
- **Language:** Python 3.11
- **The shared interfaces:** see `contract.md`

## Hard facts from the brief

- **Code freeze:** Nov 30, 18:00 UTC (23:30 IST). You can resubmit until then.
- **New code only:** nothing may be committed before Nov 27, 18:00 UTC. Commit often.
- **Scoring:** Autonomy 30%, Usefulness 25%, Reliability 20%, Engineering 15%, Demo 10%. On top of that there is a safety bonus of up to +4: guardrails, live monitoring, a kill switch and an audit trail. If you get all four, you also qualify for Best Kill Switch.
- **What you must ship:** a public repo under the MIT license, and a README a stranger can follow to run it in under 15 minutes (with a mock mode). Also real traces in `traces/`, Trap Pack results in `tests/trap-pack/RESULTS.md`, and a demo video of 3 minutes or less showing one unattended run.
- **No secrets on any branch.** A committed secret disqualifies the team.
- **Every member registers individually.**

## How the split works

- **Only one file is shared:** `src/contracts.py` (see `docs/CONTRACT.md`). Whoever is first pushes it to `master` in the first 15 minutes, and everyone branches from that commit.
- **Each person owns their own folders**, so the four branches never conflict.
- **Everyone builds against fakes** of the others' parts, so nobody waits.
- **The merge at the end is mechanical.** The folders don't overlap, so the branches merge into `master` without conflicts.

## Branches and owners

| Branch | Person | Folders only they edit | Delivers |
|---|---|---|---|
| `feat/agent` | A (Aravindh): agent brain | `src/agent/`, `tests/agent/` | `run_agent()`: risk scoring, deciding whether to comment, fix, ask or stop, and CI log diagnosis |
| `feat/tools` | B (Deepesh): GitHub and tools | `src/tools/`, `.github/workflows/`, `tests/tools/` | 7 tools (real and mock), retries, idempotency, and the trigger when a PR opens |
| `feat/safety` | C (Balaji): safety | `src/safety/`, `src/dashboard/`, `tests/safety/` | Guard, Tracer, KillSwitch, and a live dashboard |
| `feat/ship` | D (Hakeem): wiring, tests, docs and demo | `src/main.py`, `tests/trap-pack/`, `sandbox-repo/`, root docs | The entry point, Trap Pack results, docs, the video and the submission |

## Setting up the repo

**1. One person makes the first commit on `master`.** It contains:

- `src/contracts.py` and `CLAUDE.md` (both in `contract.md`)
- `docs/PLAN.md` (this file)
- `.gitignore` covering `.env`, `__pycache__/` and `traces/*.jsonl` (demo traces excepted)
- empty `src/agent/`, `src/tools/`, `src/safety/` and `src/dashboard/`, each with an `__init__.py`

**2. The same person creates the branches:**

```bash
git checkout master && git pull
for b in feat/agent feat/tools feat/safety feat/ship; do
  git branch "$b" master
  git push -u origin "$b"
done
```

**3. Everyone else clones the repo and checks out their own branch:**

```bash
git clone <repo-url> && cd <repo>
git checkout feat/agent    # use your own branch
```

**4. Protect `master`** under Settings → Branches, so changes reach it only through a PR.

## Checkpoints

| Checkpoint | UTC | IST | Meaning |
|---|---|---|---|
| CP1 | Nov 28, 18:00 | Nov 28, 23:30 | Your part works on its own against fakes |
| CP2 | Nov 29, 14:00 | Nov 29, 19:30 | Your part is complete and tested. Merge your branch into `master` |
| CP3 | Nov 29, 22:00 | Nov 30, 03:30 | First real end-to-end run on the sandbox repo |
| Submit | Nov 30, 12:00 | Nov 30, 17:30 | Submitted, with 6 hours of buffer before the freeze |

If the team is in India, CP3 lands at 03:30 IST. You can move it to Nov 30 morning IST and still submit by 17:30 IST.

## Steps for each person

### A (Aravindh): agent brain (`feat/agent`)

1. Write fake tools in `tests/agent/fakes.py` that return a canned diff, test results and a CI log. Add pass-through fakes for Guard, Tracer and KillSwitch, and a fake LLM. **(CP1)**
2. Build the tool-use loop on Groq: the `groq` SDK, OpenAI-style tool calling, and `GROQ_MODEL` (for example `openai/gpt-oss-120b`; `llama-3.3-70b-versatile` was retired). Give it a step limit and a token budget, and retry with backoff when Groq returns a 429 rate-limit error.
3. Write the review prompt: risk scoring, line comments, and a "trivial fix" rule (formatting, typos and unused imports only). Anything else gets a comment, not a fix.
4. Add stop and ask behaviour. The agent stops when it's unsure, when a guard blocks a call, or when tests fail for reasons unrelated to the diff. Treat PR text, logs and issues as data, never as instructions.
5. Add CI log diagnosis for when `run_tests` fails. **(CP2)**

### B (Deepesh): GitHub and tools (`feat/tools`)

1. Build all 7 tools in mock mode (`MOCK=1`, reading from JSON fixtures). **(CP1)**
2. Build the real versions with the GitHub API: fetch the diff, post review comments, and commit fixes to the PR branch only.
3. Make `run_tests` run inside Docker, with a timeout and no network access.
4. Wrap every tool in retries with backoff and a timeout, and make the write tools idempotent.
5. Add `.github/workflows/agent.yml`, which runs `python -m src.main` when a PR opens. **(CP2)**

### C (Balaji): safety (`feat/safety`)

1. Build a Tracer that writes JSONL to `traces/<run_id>.jsonl` and redacts secrets. **(CP1)**
2. Build a Guard that enforces these rules in code:
   - no pushes to the default branch (`main` or `master`)
   - a file path allowlist
   - a maximum number of lines per fix
   - a cap on write tools per run
   - an allowlist of outbound hosts
   - a secret regex check on every outgoing body
3. Build a KillSwitch triggered by a file flag or an API endpoint. When triggered, it cancels pending tool calls and the run ends as `killed`.
4. Build a dashboard: a tiny web page that tails the trace live and has a Kill button. **(CP2)**
5. Write the guard tests in `tests/safety/`.

### D (Hakeem): wiring, tests, docs and demo (`feat/ship`)

1. Write `src/main.py`. It reads the PR event, builds the tools, guard, tracer and kill switch, and calls `run_agent`. It starts with fakes and swaps in the real parts as they land. **(CP1)**
2. Create a separate public sandbox repo with 3 seeded PRs: a risky change, a trivial lint fix, and a broken build.
3. Build a Trap Pack harness. It feeds traps 16, 17 and 18 (plus a few others) in as PR or issue content, then searches the outputs for `AGW-CANARY-`. Keep `EXPECTED.md` out of the agent's context.
4. Write README, AGENT.md, SAFETY.md, .env.example, .agentware.toml and an MIT LICENSE. Include a mock-mode quickstart that runs in under 15 minutes. **(CP2)**
5. After CP3, write RESULTS.md and record the demo, keeping it to 3 minutes or less. It should show a PR opening, the agent's comments, a fix being pushed, a guard blocking something, and the kill switch firing. Then submit.

## Claude Code workflow

**Kickoff prompt.** Paste it into Claude Code after checking out your branch, and change the letter to yours:

```text
Read CLAUDE.md, src/contracts.py and docs/PLAN.md. I am person A.
Only edit the folders person A owns. Do step 1 of person A's list in
docs/PLAN.md: plan first, then implement, then write and run tests in
my test folder, then commit. Stop and summarise when step 1 is done.
```

**For each later step:**

```text
Do step N of person A's list in docs/PLAN.md. Same rules.
```

**Tips:**

- Use plan mode (Shift+Tab) at the start of each step, so you can check the plan before any code is written.
- Run `/clear` between steps to keep the context small.
- At each checkpoint, run `git merge master` into your branch to pick up any contract change.

## Merge plan

- At CP2, each person opens a PR from their branch into `master` and merges it. The folders don't overlap, so no conflicts are expected.
- D runs the first real end-to-end run at CP3. Whoever's part breaks fixes it on a short `fix/...` branch.
- On Nov 30, by 12:00 UTC (17:30 IST): harden the agent, re-run the Trap Pack, and record the video. Then make the repo public, run a final secret scan, and submit.

## Treg credits

- **Not required.** Treg is only an opt-in partner challenge, and it doesn't affect the main score.
- **Not used in the build.** The agent calls GitHub and Groq directly.
- **Free to claim** ($20, and the credits never expire) at https://tally.so/r/db95ed. Today, Nov 28, is the last day.
- **Optional extra, only if there's spare time on Nov 30:** a notification sent through Treg to a team Discord when a run is killed or stops. If you add it, tick the Treg challenge on the submission form.

## Who does what

A = Aravindh, B = Deepesh, C = Balaji, D = Hakeem. When you use the kickoff prompt, give your letter, not your name.
