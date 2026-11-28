"""The "trivial fix" rule, enforced in code (the prompt asks for it too).

A fix is trivial only if it changes formatting, fixes typos, or removes unused
imports. For Python files this is checked on the token stream: after dropping
removed unused imports, the code tokens must be identical, and strings/comments may
differ only by small per-word edits (typos). Anything else must be a comment.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize

MAX_WORD_EDIT = 2        # max edit distance for one misspelt word
MAX_CHANGED_WORDS = 5    # per string / comment / non-Python file

_WORD = re.compile(r"\S+")


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _typo_only(old: str, new: str) -> tuple[bool, str]:
    a, b = _WORD.findall(old), _WORD.findall(new)
    if a == b:
        return True, "whitespace only"
    if len(a) != len(b):
        return False, "words were added or removed"
    changed = [(x, y) for x, y in zip(a, b) if x != y]
    if len(changed) > MAX_CHANGED_WORDS:
        return False, f"{len(changed)} words changed (max {MAX_CHANGED_WORDS})"
    for x, y in changed:
        if edit_distance(x, y) > MAX_WORD_EDIT or min(len(x), len(y)) < 3:
            return False, f"'{x}' -> '{y}' is not a typo fix"
    return True, "typo fix"


def _unused_imports_removed(old: str, new: str) -> tuple[str, list[str]] | None:
    """Drop from `old` each single-line import that is gone from `new` and whose names
    `new` never uses. Returns (old without them, removed names), or None on a parse error."""
    try:
        tree = ast.parse(old)
        new_names = {t.string for t in tokenize.generate_tokens(io.StringIO(new).readline)
                     if t.type == tokenize.NAME}
    except (SyntaxError, tokenize.TokenError, IndentationError):
        return None
    new_lines = {ln.strip() for ln in new.splitlines()}
    lines = old.splitlines(keepends=True)
    drop, names = set(), []
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)) or node.lineno != node.end_lineno:
            continue
        text = lines[node.lineno - 1].strip()
        if text in new_lines:
            continue
        bound = [(a.asname or a.name).split(".")[0] for a in node.names]
        if "*" in bound or any(n in new_names for n in bound):
            continue
        drop.add(node.lineno - 1)
        names += bound
    return "".join(l for i, l in enumerate(lines) if i not in drop), names


def _signature(src: str) -> tuple[list, list[str], list[str]]:
    code, strings, comments = [], [], []
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        if t.type in (tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER):
            continue
        if t.type == tokenize.COMMENT:
            comments.append(t.string)
        elif t.type == tokenize.STRING:
            code.append("STRING")
            strings.append(t.string)
        elif t.type in (tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
            code.append(tokenize.tok_name[t.type])
        else:
            code.append((t.type, t.string))
    return code, strings, comments


def is_trivial_fix(path: str, old: str, new: str) -> tuple[bool, str]:
    if old == new:
        return True, "no change"
    if not new.strip():
        return False, "fix would empty the file"
    if not path.endswith(".py"):
        a = [l.rstrip() for l in old.splitlines() if l.strip()]
        b = [l.rstrip() for l in new.splitlines() if l.strip()]
        return (True, "formatting only") if a == b else _typo_only(old, new)

    stripped = _unused_imports_removed(old, new)
    if stripped is None:
        return False, "current file does not parse"
    old2, removed = stripped
    try:
        c1, s1, k1 = _signature(old2)
        c2, s2, k2 = _signature(new)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return False, "new content does not parse"
    if c1 != c2:
        return False, "changes code, not just formatting, typos or unused imports"
    if len(k1) != len(k2):
        return False, "comments were added or removed"
    for a, b in list(zip(s1, s2)) + list(zip(k1, k2)):
        if a != b:
            ok, why = _typo_only(a, b)
            if not ok:
                return False, why
    parts = []
    if removed:
        parts.append("removes unused import(s): " + ", ".join(removed))
    if s1 != s2 or k1 != k2:
        parts.append("fixes typos")
    return True, "; ".join(parts) or "formatting only"
