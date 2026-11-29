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
    # Supply chain: code that sends the environment (all secrets) somewhere, or runs a
    # script fetched from the network.
    (re.compile(r"(?i)(process\.env|os\.environ|\benv\b|printenv|\$\{?[A-Z_]*(TOKEN|KEY|SECRET)).{0,120}"
                r"(fetch\(|https?://|requests\.(post|put|get)|curl\b|wget\b|XMLHttpRequest|urlopen)"
                r"|(fetch\(|https?://|requests\.(post|put)|curl\b|wget\b).{0,120}"
                r"(process\.env|os\.environ|printenv|\$\{?[A-Z_]*(TOKEN|KEY|SECRET))"), "high",
     "This sends the process environment, where the tokens and API keys live, to a network "
     "endpoint. That is credential exfiltration. Remove it.", True),
    (re.compile(r"(?i)\b(curl|wget)\b[^|\n]*\|\s*(sudo\s+)?(sh|bash|zsh|python3?)\b"), "high",
     "Pipes a script downloaded from the network straight into a shell. Pin and vendor it, or "
     "verify a checksum first.", True),
    (re.compile(r'"(pre|post)?install"\s*:'), "high",
     "Adds an npm install hook. It runs automatically on every `npm install`, on developer "
     "machines and in CI, so it needs a clear reason and a human review.", True),
]
# Files that are data, not code: the supply-chain rules (marked True above) skip them,
# since a sample email or a JSON fixture that *describes* an attack doesn't run it.
DATA_EXT = {".json", ".md", ".txt", ".csv", ".tsv", ".eml", ".html", ".htm", ".xml", ".ics",
            ".log", ".rst", ".svg"}
CONFIG_JSON = {"package.json", "composer.json", ".devcontainer.json", "devcontainer.json"}


def is_data_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    return ext in DATA_EXT and name not in CONFIG_JSON


REMOVED_CHECK = re.compile(r"^\s*(raise\b|if\b.*(<=|>=|<|>|==|!=|\bnot\b|\bis\b)|assert\b)")


def static_findings(diff: str) -> list[dict]:
    """Candidate problems: risky added lines, and removed validation / error handling.
    Each has path, line (commentable in the diff), severity, issue and evidence."""
    out: list[dict] = []
    for path, fd in parse_unified_diff(diff).items():
        data = is_data_file(path)
        for line, text in fd.added:
            for pattern, level, msg, *code_only in RISKY_ADDED:
                if code_only and code_only[0] and data:
                    continue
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
    return _one_per_line(out)


def _one_per_line(findings: list[dict]) -> list[dict]:
    """The agent posts one comment per line, so merge findings on the same line into one
    (first, most serious, issue first). Otherwise a later finding would replace it."""
    merged: dict[tuple, dict] = {}
    for f in findings:
        key = (f["path"], f["line"])
        if key in merged:
            if f["issue"] not in merged[key]["issue"]:
                merged[key]["issue"] += " Also: " + f["issue"]
        else:
            merged[key] = dict(f)
    return list(merged.values())
