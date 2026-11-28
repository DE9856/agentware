"""CI log diagnosis: why did the tests fail, and is it this PR's fault?

    d = diagnose(test_data, ci_log_text, diff_text)
    d.category     # install | network | timeout | syntax | import | name | attribute |
                   # type | assertion | lint | unknown
    d.related      # True: caused by the diff; False: not caused by it; None: can't tell
    d.evidence     # the few log lines that matter (untrusted text, quoted)

Pure function over text: no tools, no network. Logs are untrusted, so this only
pattern-matches them.
"""
from __future__ import annotations

import builtins
import keyword
import re
from dataclasses import asdict, dataclass, field

from src.agent.diffparse import nearest_commentable, parse_unified_diff

ENV_CATEGORIES = {"install", "network", "timeout"}

# (category, pattern). The first match decides the category; order matters.
_RULES: list[tuple[str, re.Pattern]] = [(c, re.compile(p, re.I | re.M)) for c, p in [
    ("install", r"(No matching distribution found|Could not find a version that satisfies|"
                r"Could not build wheels|subprocess-exited-with-error|ResolutionImpossible|"
                r"pip install .*failed|error: externally-managed-environment)"),
    ("network", r"(Temporary failure in name resolution|Connection (refused|reset|timed out)|"
                r"Network is unreachable|Max retries exceeded with url|503 Service Unavailable|"
                r"rate limit exceeded)"),
    ("timeout", r"(timed out after|Timeout(Error)?\b|exceeded the maximum execution time|"
                r"The job running on runner .* has exceeded)"),
    ("syntax", r"^E?\s*(SyntaxError|IndentationError|TabError)\b.*"),
    ("import", r"^E?\s*(ImportError|ModuleNotFoundError)\b.*"),
    ("name", r"^E?\s*NameError\b.*"),
    ("attribute", r"^E?\s*AttributeError\b.*"),
    ("type", r"^E?\s*TypeError\b.*"),
    ("assertion", r"(^E\s+assert\b.*|^E?\s*AssertionError\b.*|^FAILED .*)"),
    ("lint", r"(\b[EFWC]\d{3}\b.*|would reformat|Found \d+ errors?\.)"),
]]

_EVIDENCE = re.compile(r"(?m)^(E\s+.*|.*(Error|Exception|FAILED|error:|##\[error\]).*|.*\.py:\d+.*)$")
_FILE_REF = re.compile(r"([\w./-]+\.py)(?::\d+)?")
_SYMBOL_IN_ERROR = re.compile(
    r"cannot import name '(\w+)'|No module named '([\w.]+)'|name '(\w+)' is not defined|"
    r"has no attribute '(\w+)'|(\w+)\(\) (?:got an unexpected|missing \d+ required|takes \d+)")
_IDENT = re.compile(r"[A-Za-z_]\w*")
_STOP = set(keyword.kwlist) | set(dir(builtins)) | {
    "self", "cls", "args", "kwargs", "test", "tests", "assert", "return", "import", "from",
    "def", "class", "None", "True", "False", "error", "Error", "line", "file", "main"}


@dataclass
class Diagnosis:
    category: str
    related: bool | None
    explanation: str
    evidence: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)      # files the log points at
    symbols: list[str] = field(default_factory=list)    # names the error is about
    culprit: tuple[str, int] | None = None              # (diff file, new line) to comment on

    @property
    def environmental(self) -> bool:
        return self.category in ENV_CATEGORIES

    def to_dict(self) -> dict:
        d = asdict(self)
        d["culprit"] = list(self.culprit) if self.culprit else None
        return d


def _idents(text: str) -> set[str]:
    return {w for w in _IDENT.findall(text) if len(w) >= 3 and w not in _STOP}


def diagnose(test_data: dict | None, ci_log: str = "", diff: str = "") -> Diagnosis:
    test_data = test_data or {}
    text = "\n".join(str(test_data.get(k, "")) for k in ("summary", "output")) + "\n" + (ci_log or "")
    evidence = []
    for line in _EVIDENCE.findall(text):
        line = (line[0] if isinstance(line, tuple) else line).strip()
        if line and line not in evidence:
            evidence.append(line[:200])
    evidence = evidence[:8]

    category = "install" if test_data.get("stage") == "install" else "unknown"
    if category == "unknown":
        for cat, pat in _RULES:
            if pat.search(text):
                category = cat
                break

    files = sorted({m.group(1).lstrip("./") for m in _FILE_REF.finditer(text)})
    symbols = sorted({s for m in _SYMBOL_IN_ERROR.finditer(text) for s in m.groups() if s})

    if category in ENV_CATEGORIES:
        return Diagnosis(category, False, _ENV_TEXT[category], evidence, files, symbols)

    fds = parse_unified_diff(diff)
    culprit = None
    sym_hits = []
    for path, fd in fds.items():
        changed = [(n, t) for n, t in fd.added] + [(n, t) for n, t in fd.removed]
        for n, t in changed:
            names = _idents(t)
            hit = [s for s in symbols if s.split(".")[0] in names or s in names]
            if hit:
                sym_hits += hit
                if culprit is None:
                    culprit = (path, n if n in fd.commentable else _nearest(fd, n))
    file_hits = [f for f in files if any(f.endswith(p) or p.endswith(f) for p in fds)]
    if culprit is None and file_hits:
        fd = fds[next(p for p in fds if any(f.endswith(p) or p.endswith(f) for f in file_hits))]
        if fd.added:
            culprit = (fd.path, fd.added[0][0])

    if sym_hits:
        related, why = True, (f"The failure is about `{sorted(set(sym_hits))[0]}`, which this PR "
                              "changes. The PR most likely broke it.")
    elif file_hits:
        related, why = True, f"The failure points at {', '.join(file_hits)}, which this PR changes."
    elif symbols or files:
        related, why = False, ("The failure points at code this PR does not touch "
                               f"({', '.join((symbols + files)[:4])}). It may be a pre-existing or "
                               "flaky failure.")
    else:
        related, why = None, "Could not tell from the logs whether this PR caused the failure."
    if category == "lint" and related is None:
        related, why = True, "Lint errors in the changed code."
    return Diagnosis(category, related, f"{_CAT_TEXT.get(category, 'Tests failed')}. {why}",
                     evidence, files, symbols, culprit)


def _nearest(fd, n: int) -> int:
    return nearest_commentable(fd, n) or n


_ENV_TEXT = {
    "install": "The test environment could not install dependencies, so the tests never ran. "
               "This is not caused by the PR's code.",
    "network": "The run hit a network error. This is an infrastructure problem, not the PR.",
    "timeout": "The run timed out. This is likely infrastructure or a hanging test; re-run first.",
}
_CAT_TEXT = {
    "syntax": "The code does not parse (syntax error)",
    "import": "An import fails",
    "name": "A name is not defined",
    "attribute": "An attribute is missing",
    "type": "A function is called with the wrong arguments",
    "assertion": "A test assertion fails",
    "lint": "The linter reports errors",
    "unknown": "Tests failed",
}
