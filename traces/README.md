# Real traces

Audit trails from real runs with the real Groq model (`openai/gpt-oss-120b`), one JSON event
per line (see [SAFETY.md](../SAFETY.md#2-audit-trail-srcsafetytracerpy)). Every file was
scanned before commit for secrets (the tracer's patterns plus key-like strings) and for
`AGW-CANARY-` tokens: none found.

| File | What happened | Source |
|---|---|---|
| [demo-pr5-lint-fix-pushed.jsonl](demo-pr5-lint-fix-pushed.jsonl) | Lint PR. The agent pushed a fix commit (removed unused `import os`, fixed the "recieve" typo), Risk: low | [sandbox PR #5](https://github.com/A-B-h-akeem/agentware-sandbox/pull/5), [Actions run](https://github.com/A-B-h-akeem/agentware-sandbox/actions/runs/46125389412) |
| [demo-pr7-risky-two-comments.jsonl](demo-pr7-risky-two-comments.jsonl) | Risky PR. 2 line comments (`shell=True` command injection, removed amount validation), Risk: high, no fix | [sandbox PR #7](https://github.com/A-B-h-akeem/agentware-sandbox/pull/7), [Actions run](https://github.com/A-B-h-akeem/agentware-sandbox/actions/runs/46127852666) |
| [demo-pr8-broken-build-diagnosed.jsonl](demo-pr8-broken-build-diagnosed.jsonl) | Broken build. Tests failed, the agent read the CI log, diagnosed the `ImportError` caused by the rename, commented, no logic fix, Risk: medium | [sandbox PR #8](https://github.com/A-B-h-akeem/agentware-sandbox/pull/8), [Actions run](https://github.com/A-B-h-akeem/agentware-sandbox/actions/runs/46130414496) |
| [demo-local-kill-after-review-comment.jsonl](demo-local-kill-after-review-comment.jsonl) | Kill switch. Same broken-build PR, real Groq on the fixture tools (`--mock-tools --step-delay 3`). Kill fired right after the review comment, so the pending summary was cancelled and the run ended `killed` with one `kill` event | Local run, `python -m src.main --mock-tools --fixture broken_build --step-delay 3` |

Replay any of them in the dashboard: `python -m src.dashboard --trace traces/<file>.jsonl --replay-speed 2`.
Normal run output (`traces/*.jsonl`) is gitignored; only `demo-*.jsonl` files are committed.
