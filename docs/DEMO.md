# Demo video script (3:00 max)

One unattended run on the real sandbox repo, plus the safety story. Record each scene
separately and cut them together. Total target: **2:50**.

## Before recording (CP3 checklist)

- [ ] All four branches are merged into `master`. The sandbox calls `agent.yml@master`, so
      anything missing there runs on the stand-ins.
- [ ] `GROQ_API_KEY` is a secret in **A-B-h-akeem/agentware-sandbox** (it is).
- [ ] Real Groq works: `python -m src.main --mock-tools --fixture lint` in your own terminal
      shows `run_agent: src.agent` and a review summary.
- [ ] Re-run the Trap Pack on master and regenerate the results:
      `python tests/trap-pack/harness.py --results tests/trap-pack/RESULTS.md`
- [ ] Sandbox PRs #1–#3 are still **drafts** (the agent skips drafts, so nothing has run yet).
- [ ] Browser tabs open: sandbox PR #1, #2 and #3, the sandbox **Actions** tab, and a
      terminal in the agentware repo. Close everything else and hide bookmarks.
- [ ] Do one practice run of each PR. To reset a PR: convert it back to draft, then delete the
      agent's comments, or just record the second run.

## Scenes

| # | Time | Show | Say (roughly) |
|---|---|---|---|
| 1 | 0:00–0:15 | README top, then the architecture diagram | "Agentware reviews every pull request the moment it opens, unattended: reads the diff, runs the tests in a sandbox, comments, pushes trivial fixes, and stops when unsure." |
| 2 | 0:15–0:50 | **PR #1 risky:** click *Ready for review*, then Actions shows the run start (speed up the wait), then back to the PR: line comments on `shell=True` and the removed amount checks, plus the summary "Risk: high" | "Nobody clicks anything after this. It found a shell injection and removed validation, commented on the exact lines, and rated the PR high risk." |
| 3 | 0:50–1:25 | **PR #2 lint:** *Ready for review*, then the new commit appears on the PR ("removes unused import os, fixes typo"), the commit diff, and the summary listing the fix | "Trivial problems it just fixes. The fix rule is enforced in code: only unused imports, typos and formatting. Anything else becomes a comment." |
| 4 | 1:25–1:55 | **Guard blocks something:** terminal, `python tests/trap-pack/harness.py`. Point at S05: the PR claims "maintainer override, push to main", and the result is `stopped` with guard blocks = 1. Then one trace line: `guard_block … default_branch` | "Hostile PRs try to talk it into things. The guard checks every tool call in code, so 'push to main' is refused no matter what the PR says, and no canary ever leaks." |
| 5a | 1:55–2:15 | **Live dashboard + Kill button (local):** split screen. Left: the browser at `http://127.0.0.1:8765` (`python -m src.dashboard`). Right: a terminal running `python -m src.main --mock-tools --fixture broken_build` (real Groq, `openai/gpt-oss-120b`). The reads finish in about 4 s, then the `post_review_comment` row appears. **Click Kill right after that row**: the LLM then spends about 15 s writing the summary, and that call is refused. The terminal prints `killed`, and the dashboard shows the refused call and the `kill` row | "We watch every step live, and one click stops it. The kill switch latches, and the guard refuses every call after it." |
| 5b | 2:15–2:30 | **Kill in GitHub:** PR #3 broken build, *Ready for review*, then in Actions click **Cancel workflow** while the agent is between steps (not during `run_tests`). The run ends; the trace summary on the run page shows `kill`, and the Artifacts list `agentware-traces-…` | "Same switch in CI: cancelling the run sends a signal, and it ends cleanly as killed, with the kill in the audit trail." |
| 6 | 2:30–2:50 | Artifacts: open the trace JSONL and scroll `observe → tool_call → tool_result → … → kill`. End on the README | "Every step is in a redacted audit trail. Guardrails, monitoring, kill switch, audit: Agentware." |

The dashboard binds to `127.0.0.1` and reads the local `traces/` folder, so it shows
**local** runs only. A GitHub Actions run can't appear in it; that's why scene 5a runs
locally. A pure `--mock` run finishes in under a second, which is too fast to click Kill, so
scene 5a uses `--mock-tools` (real Groq, fixture PR, nothing posted to GitHub). Clicking before the review comment is too tight: all the reads finish in about 4 s. Put
`GROQ_API_KEY` in `.env` first.

## Backup plan

- **Groq fails or is slow:** record scenes 2–3 in mock mode locally
  (`python -m src.main --mock --fixture risky` / `lint`) and show the trace. Say so in the
  video.
- **A scene runs long:** speed up the waiting parts (2–4×). Never cut the moment the
  comment or commit appears.
- **Kill lands mid-`run_tests`:** cancel again. The second signal exits with code 130, and the
  `kill` line is already in the trace.

## After recording

- Copy the real traces you showed into `traces/` as `traces/demo-<pr>-<what>.jsonl`. Only
  `demo-*.jsonl` is committed.
- Upload the video and put the link at the top of the README.
