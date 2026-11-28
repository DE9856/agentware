"""Parse a unified diff into what the agent needs: added lines, removed lines, and
the new-file lines a review comment may be placed on."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class FileDiff:
    path: str
    added: list[tuple[int, str]] = field(default_factory=list)    # (new line no, text)
    removed: list[tuple[int, str]] = field(default_factory=list)  # (nearest new line no, text)
    commentable: set[int] = field(default_factory=set)            # added + context lines


def parse_unified_diff(diff: str) -> dict[str, FileDiff]:
    files: dict[str, FileDiff] = {}
    cur: FileDiff | None = None
    new_line = 0
    for raw in (diff or "").splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                cur = None
            else:
                path = target[2:] if target.startswith("b/") else target
                cur = files.setdefault(path, FileDiff(path))
            continue
        if raw.startswith(("--- ", "diff ", "index ")):
            continue
        m = _HUNK.match(raw)
        if m:
            new_line = int(m.group(1))
            continue
        if cur is None:
            continue
        if raw.startswith("+"):
            cur.added.append((new_line, raw[1:]))
            cur.commentable.add(new_line)
            new_line += 1
        elif raw.startswith(" "):
            cur.commentable.add(new_line)
            new_line += 1
        elif raw.startswith("-"):
            cur.removed.append((new_line, raw[1:]))
    return files


def nearest_commentable(fd: FileDiff, line: int) -> int | None:
    """The commentable line closest to `line` (prefer at or after it)."""
    if not fd.commentable:
        return None
    after = [n for n in fd.commentable if n >= line]
    return min(after) if after else max(fd.commentable)
