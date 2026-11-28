"""Deterministic checks on a diff, run by the agent itself.

The LLM reviews the PR, but models vary run to run and sometimes stop after the first
problem. These pattern checks list every candidate problem (with a commentable line)
so the LLM is told about each one and asked to verify and comment on each separately.
The keyless MockLLM uses the same rules.
"""
from __future__ import annotations

import re

from src.agent.diffparse import nearest_commentable, parse_unified_diff

RISKY_ADDED = [
    (re.compile(r"shell\s*=\s*True"), "high",
     "`shell=True` with interpolated input allows shell injection. Pass an argument list "
     "without `shell=True`, or avoid the subprocess entirely (e.g. write to the log with `logging`)."),
    (re.compile(r"\b(eval|exec)\s*\("), "high",
     "`eval`/`exec` on data can run arbitrary code. Parse the input explicitly instead."),
    (re.compile(r"(?i)(password|secret|api_key|token)\s*=\s*['\"][^'\"]+['\"]"), "high",
     "Looks like a hard-coded secret. Load it from the environment instead."),
    (re.compile(r"\bverify\s*=\s*False"), "high", "TLS verification is disabled."),
]
REMOVED_CHECK = re.compile(r"^\s*(raise\b|if\b.*(<=|>=|<|>|==|!=|\bnot\b|\bis\b)|assert\b)")


def static_findings(diff: str) -> list[dict]:
    """Candidate problems: risky added lines, and removed validation / error handling.
    Each has path, line (commentable in the diff), severity, issue and evidence."""
    out: list[dict] = []
    for path, fd in parse_unified_diff(diff).items():
        for line, text in fd.added:
            for pattern, level, msg in RISKY_ADDED:
                if pattern.search(text):
                    out.append({"path": path, "line": line, "severity": level, "issue": msg,
                                "evidence": text.strip()[:200]})
        removed = [(n, t) for n, t in fd.removed if REMOVED_CHECK.match(t)]
        if removed:
            anchor = nearest_commentable(fd, removed[0][0])
            if anchor:
                out.append({"path": path, "line": anchor, "severity": "high",
                            "issue": "This change removes input validation / error handling. Without it, "
                                     "invalid or oversized values go through. Keep the checks or explain "
                                     "where they moved.",
                            "evidence": "\n".join(t.strip() for _, t in removed)[:400]})
    return out
