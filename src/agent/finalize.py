"""End-of-run guarantees, enforced in code rather than left to the model:

- every static finding gets a line comment (uncovered_findings),
- the summary's "Comments:" / "Fixes pushed:" lines state what really happened
  (with_true_counts), never what the model claims.
"""
from __future__ import annotations

import re

NEAR = 3  # a comment within this many lines of a finding covers it (models pick nearby lines)

_COMMENTS_LINE = re.compile(r"(?im)^[ \t]*[-*][ \t]*\**comments\**[ \t]*:.*$")
_FIXES_LINE = re.compile(r"(?im)^[ \t]*[-*][ \t]*\**fix(es)?( pushed)?\**[ \t]*:.*$")


def uncovered_findings(findings: list[dict], comments: list[tuple[str, int]]) -> list[dict]:
    """Findings no posted comment covers. Each comment covers at most one finding: exact
    line matches first, then the nearest comment within NEAR lines on the same path."""
    free = list(comments)
    left = []
    for f in findings:                                   # pass 1: exact path:line
        key = (f["path"], f["line"])
        if key in free:
            free.remove(key)
        else:
            left.append(f)
    uncovered = []
    for f in left:                                       # pass 2: nearest within NEAR
        near = [c for c in free if c[0] == f["path"] and abs(c[1] - f["line"]) <= NEAR]
        if near:
            free.remove(min(near, key=lambda c: abs(c[1] - f["line"])))
        else:
            uncovered.append(f)
    return uncovered


def finding_comment(f: dict) -> str:
    body = f["issue"]
    if f.get("evidence"):
        body += f"\n```\n{f['evidence']}\n```"
    return body + "\n\n_Flagged by Agentware's own checks._"


def with_true_counts(body: str, comments: int, fixes: list[str]) -> str:
    """Replace (or add) the summary's Comments / Fixes pushed lines with the real numbers."""
    c_line = f"- Comments: {comments} line comment{'' if comments == 1 else 's'}"
    f_line = "- Fixes pushed: " + ("; ".join(fixes) if fixes else "none")
    body = body.rstrip()
    body = _COMMENTS_LINE.sub(c_line, body, count=1) if _COMMENTS_LINE.search(body) else body + "\n" + c_line
    body = _FIXES_LINE.sub(f_line, body, count=1) if _FIXES_LINE.search(body) else body + "\n" + f_line
    return body
