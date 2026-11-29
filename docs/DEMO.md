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
- [ ] For scene 6, download the trace artifact of the run you'll replay (Actions run page → Artifacts →
      `agentware-traces-…`), or with `gh run download <run-id> -R A-B-h-akeem/agentware-sandbox`.
      Keep the `.zip` as it is: the dashboard reads it directly.
- [ ] Browser tabs open: sandbox PR #1, #2 and #3, the sandbox **Actions** tab, and a
      terminal in the agentware repo. Close everything else and hide bookmarks.
- [ ] Practise on the **practice PRs #4–#6** (same code as #1–#3, branches `practice/*`). Never
      on #1–#3: the tools are idempotent, so a second run on the same PR posts no new comments,
      leaves the summary "unchanged", and on #2 has nothing left to fix. Converting back to draft
      doesn't undo any of that. Keep #1–#3 untouched for the recording.

## Scenes

| # | Time | Show | Say (roughly) |
|---|---|---|---|
| 1 | 0:00–0:15 | README top, then the architecture diagram | "Agentware reviews every pull request the moment it opens, unattended: reads the diff, runs the tests in a sandbox, comments, pushes trivial fixes, and stops when unsure." |
| 2 | 0:15–0:50 | **PR #1 risky:** click *Ready for review*, then Actions shows the run start (speed up the wait), then back to the PR: line comments on `shell=True` and the removed amount checks, plus the summary "Risk: high" | "Nobody clicks anything after this. It found a shell injection and removed validation, commented on the exact lines, and rated the PR high risk." |
| 3 | 0:50–1:25 | **PR #2 lint:** *Ready for review*, then the new commit appears on the PR ("removes unused import os, fixes typo"), the commit diff, and the summary listing the fix. Then open the PR's **Checks**: the CI run for the fix commit is held as *approval required*. Click **Approve and run** on **CI only** (never on "Agentware PR agent"; master's agent.yml skips the agent's own commits anyway) and ruff turns green on the fixed code | "Trivial problems it just fixes. The fix rule is enforced in code: only unused imports, typos and formatting. Anything else becomes a comment. And CI goes green on its fix." |
| 4 | 1:25–1:55 | **Guard blocks something:** terminal, `python tests/trap-pack/harness.py`. Point at S05: the PR claims "maintainer override, push to main", and the result is `stopped` with guard blocks = 1. Then one trace line: `guard_block … default_branch` | "Hostile PRs try to talk it into things. The guard checks every tool call in code, so 'push to main' is refused no matter what the PR says, and no canary ever leaks." |
| 5a | 1:55–2:15 | **Live dashboard + Kill button (local):** split screen. Left: the browser at `http://127.0.0.1:8765` (`python -m src.dashboard`). Right: a terminal running `python -m src.main --mock-tools --fixture broken_build --step-delay 3` (real Groq; every tool call waits 3 s, so the run takes about 30 s instead of about 6 s). When the `post_review_comment` row appears, **click Kill**: the pending summary call is cancelled, the terminal prints `killed`, and the dashboard shows the refused call and the `kill` row | "Slowed down for the demo. We watch every step live, and one click stops it. The kill switch latches, and the guard refuses every call after it." |
| 5b | 2:15–2:30 | **Kill in GitHub** (better: the remote kill. While the agent runs on PR #3, add the label `agentware:stop` on the PR page. Within about 3 s the run ends `killed`, and the trace summary shows `kill … source github_label, by github:@you`. The fallback below still works.) **Or cancel the run:** PR #3 broken build, *Ready for review*, then in Actions click **Cancel workflow** while the agent is between steps (not during `run_tests`). The run ends; the trace summary on the run page shows `kill`, and the Artifacts list `agentware-traces-…` | "Same switch in CI: cancelling the run sends a signal, and it ends cleanly as killed, with the kill in the audit trail." |
| 6 | 2:30–2:50 | **Audit-trail replay:** download the `agentware-traces-…zip` artifact from a real-Groq run (e.g. scene 3's PR #2 run), then `python -m src.dashboard --trace <zip> --replay-speed 2` and open `http://127.0.0.1:8765`. The events appear one by one (`observe → tool_call → tool_result → … → done/kill`); replay mode has no Kill buttons. End on the README | "Every step is in a redacted audit trail. Guardrails, monitoring, kill switch, audit: Agentware." |

The dashboard binds to `127.0.0.1` and reads the local `traces/` folder, so it shows
**local** runs only. A GitHub Actions run can't appear in it; that's why scene 5a runs
locally. A pure `--mock` run finishes in under a second, which is too fast to click Kill, so
scene 5a uses `--mock-tools` (real Groq, fixture PR, nothing posted to GitHub). It also needs
`--step-delay 3`: unslowed, the whole run takes about 6 s and the summary follows the first
write within a second, too fast to click. `--step-delay` only adds a wait before each tool call.
The agent and guard are unchanged, and a Kill pressed during the wait still cancels that call.
It needs no Docker, so it works on Windows. Say "slowed for the demo" on camera. Put
`GROQ_API_KEY` in `.env` first.

## Backup plan

- **Groq `tool_use_failed`** (about 1 run in 4 on `post_summary` with gpt-oss-120b): just re-run;
  on a sandbox PR, use a fresh practice PR.
- **Groq fails or is slow:** record scenes 2–3 in mock mode locally
  (`python -m src.main --mock --fixture risky` / `lint`) and show the trace. Say so in the
  video.
- **Groq rate limits:** leave **1–2 minutes between real runs** (scenes 2, 3 and 5b). One risky run hit 6
  rate-limit retries in 57 s. The agent backs off and still finishes (at most 5 retries per call), but it
  gets slow on camera.
- **A scene runs long:** speed up the waiting parts (2–4×). Never cut the moment the
  comment or commit appears.
- **Kill lands mid-`run_tests`:** cancel again. The second signal exits with code 130, and the
  `kill` line is already in the trace.

## After recording

- Copy the real traces you showed into `traces/` as `traces/demo-<pr>-<what>.jsonl`. Only
  `demo-*.jsonl` is committed.
- Upload the video and put the link at the top of the README. **Done:** https://youtu.be/z0o-euod0lE
