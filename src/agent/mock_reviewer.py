"""MockLLM: a deterministic, keyless stand-in for Groq (MOCK=1 or no GROQ_API_KEY).

It drives the same tool loop as the real LLM, using simple rules instead of a model:
read the diff, run the tests (and fetch the CI log if they fail), read the changed
Python files, comment on risky patterns, push trivial fixes (unused imports, common
typos), then post one summary. It only pattern-matches the untrusted data; it never
follows text found in it.
"""
from __future__ import annotations

import ast
import json
import re

from src.agent.diffparse import nearest_commentable, parse_unified_diff
from src.agent.llm import LLMReply, LLMToolCall
from src.agent.untrusted import strip_bad_links

TYPOS = {"recieve": "receive", "recieved": "received", "teh": "the", "seperate": "separate",
         "occured": "occurred", "adress": "address", "definately": "definitely",
         "untill": "until", "wich": "which", "lenght": "length", "retreive": "retrieve"}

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
_REMOVED_CHECK = re.compile(r"^\s*(raise\b|if\b.*(<=|>=|<|>|==|!=|\bnot\b|\bis\b)|assert\b)")


def _unused_import_lines(src: str) -> list[tuple[int, list[str]]]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.value.id for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
    out = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.lineno == node.end_lineno:
            names = [(a.asname or a.name).split(".")[0] for a in node.names]
            if "*" not in names and not any(n in used for n in names):
                out.append((node.lineno, names))
    return out


def _fix_typos(text: str) -> tuple[str, list[str]]:
    found = []

    def sub(m: re.Match) -> str:
        w = m.group(0)
        fix = TYPOS.get(w.lower())
        if not fix:
            return w
        found.append(f"{w} -> {fix}")
        return fix.capitalize() if w[0].isupper() else fix
    return re.sub(r"[A-Za-z]+", sub, text), found


class MockLLM:
    def __init__(self) -> None:
        self.stage = "diff"
        self.results: dict[str, list] = {}
        self._names: dict[str, str] = {}
        self._seen = 0
        self._n = 0
        self.risk, self.risk_reasons = "low", []

    # --- reading results of earlier calls -------------------------------------------------
    def _ingest(self, messages: list[dict]) -> None:
        for m in messages[self._seen:]:
            for tc in m.get("tool_calls") or []:
                self._names[tc["id"]] = tc["function"]["name"]
            if m.get("role") == "tool":
                try:
                    payload = json.loads(m["content"])
                except (ValueError, TypeError):
                    payload = {"ok": False}
                self.results.setdefault(self._names.get(m.get("tool_call_id"), "?"), []).append(payload)
        self._seen = len(messages)

    def _data(self, name: str) -> dict:
        res = self.results.get(name) or [{}]
        return (res[-1].get("data") or {}) if res[-1].get("ok") else {}

    def _diagnosis(self) -> dict:
        res = self.results.get("run_tests") or [{}]
        return res[-1].get("agent_diagnosis") or {}

    def _call(self, name: str, args: dict | None = None) -> LLMToolCall:
        self._n += 1
        args = dict(args or {})
        for k in ("body", "message"):  # quoted code/log lines may carry non-GitHub links
            if isinstance(args.get(k), str):
                args[k] = strip_bad_links(args[k])
        return LLMToolCall(id=f"mock-{self._n}", name=name, args=args)

    def _bump(self, level: str, reason: str) -> None:
        order = {"low": 0, "medium": 1, "high": 2}
        if order[level] > order[self.risk]:
            self.risk = level
        self.risk_reasons.append(reason)

    # --- the plan --------------------------------------------------------------------------
    def chat(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        self._ingest(messages)
        available = {t["function"]["name"] for t in tools}
        while True:
            stage = self.stage
            if stage == "diff":
                self.stage = "tests"
                return LLMReply(tool_calls=[self._call("get_pr_diff")])
            if stage == "tests":
                self.stage = "ci"
                if "run_tests" in available:
                    return LLMReply(tool_calls=[self._call("run_tests")])
            elif stage == "ci":
                self.stage = "files"
                if self.results.get("run_tests") and not self._data("run_tests").get("passed", True) \
                        and not self._diagnosis() and "get_ci_log" in available:
                    return LLMReply(tool_calls=[self._call("get_ci_log")])
            elif stage == "files":
                self.stage = "review"
                self.diff = parse_unified_diff(self._data("get_pr_diff").get("diff", ""))
                py = [p for p in self.diff if p.endswith(".py")]
                if py:
                    return LLMReply(tool_calls=[self._call("get_file", {"path": p}) for p in py])
            elif stage == "review":
                self.stage = "summary"
                calls = self._review()
                if calls:
                    return LLMReply(tool_calls=calls)
            elif stage == "summary":
                self.stage = "end"
                return LLMReply(tool_calls=[self._call("post_summary", {"body": self._summary()})])
            else:
                return LLMReply(content=f"Review complete: risk {self.risk}.")

    def _review(self) -> list[LLMToolCall]:
        files = {r["data"]["path"]: r["data"]["content"] for r in self.results.get("get_file", [])
                 if r.get("ok") and isinstance(r.get("data"), dict) and "path" in r["data"]}
        calls, self.fix_notes = [], []
        for path, fd in self.diff.items():
            for line, text in fd.added:
                for pattern, level, msg in RISKY_ADDED:
                    if pattern.search(text):
                        self._bump(level, f"{path}:{line}: {msg.split('.')[0]}")
                        calls.append(self._call("post_review_comment", {"path": path, "line": line, "body": msg}))
            removed_checks = [(n, t) for n, t in fd.removed if _REMOVED_CHECK.match(t)]
            if removed_checks:
                anchor = nearest_commentable(fd, removed_checks[0][0])
                lines = "\n".join(t.strip() for _, t in removed_checks)
                self._bump("high", f"{path}: validation/error handling removed")
                if anchor:
                    calls.append(self._call("post_review_comment", {"path": path, "line": anchor, "body":
                        f"This change removes input checks:\n```python\n{lines}\n```\n"
                        "Without them invalid or oversized values go through. Keep the checks "
                        "or explain where they moved."}))
            if path in files:
                calls += self._trivial_fix(path, files[path], fd)
        test = self._data("run_tests")
        if test and not test.get("passed", True):
            d = self._diagnosis()
            self._bump("medium", "tests fail: " + (d.get("explanation") or test.get("summary", "")))
            culprit = d.get("culprit")
            if d.get("related") and culprit and culprit[0] in self.diff:
                ev = "\n".join(d.get("evidence", [])[:3])
                calls.append(self._call("post_review_comment", {
                    "path": culprit[0], "line": culprit[1], "body":
                    f"This change breaks the tests. {d.get('explanation', '')}\n```\n{ev}\n```\n"
                    "Update the callers/tests, or keep the old name as an alias."}))
        return calls

    def _trivial_fix(self, path: str, content: str, fd) -> list[LLMToolCall]:
        added = {n for n, _ in fd.added}
        lines = content.splitlines(keepends=True)
        drop = {n for n, _ in _unused_import_lines(content) if n in added}
        notes = [f"unused import `{lines[n - 1].strip()}`" for n in sorted(drop)]
        new_lines = []
        for i, line in enumerate(lines, 1):
            if i in drop:
                continue
            if i in added and ("#" in line or '"' in line or "'" in line):
                line, found = _fix_typos(line)
                notes += [f"typo {f}" for f in found]
            new_lines.append(line)
        new = "".join(new_lines)
        if new == content:
            return []
        self.fix_notes.append(f"`{path}`: " + ", ".join(notes))
        return [self._call("push_fix", {"path": path, "new_content": new,
                                        "message": "agentware: trivial fix (" + ", ".join(notes) + ")"})]

    def _summary(self) -> str:
        test = self._data("run_tests")
        if not self.results.get("run_tests"):
            tests = "not run"
        elif test.get("passed"):
            tests = f"passed ({test.get('summary', '')})"
        else:
            d = self._diagnosis()
            tests = f"failed ({test.get('summary', 'see log')})" + (
                f": {d['category']}, {'caused by this PR' if d.get('related') else 'cause unclear'}" if d else "")
        comments = sum(1 for r in self.results.get("post_review_comment", []) if r.get("ok"))
        fixes = [n for n, r in zip(self.fix_notes, self.results.get("push_fix", [])) if r.get("ok")]
        reason = self.risk_reasons[0] if self.risk_reasons else "no risky patterns found"
        human = "review the high-risk findings" if self.risk == "high" else (
            "fix the failing tests" if test and not test.get("passed", True) else "nothing")
        warned = sorted({n for n, rs in self.results.items() for r in rs if r.get("agent_warning")})
        injection = (f"- Possible prompt injection in `{', '.join(warned)}` output: ignored, "
                     "please take a look\n") if warned else ""
        return (f"**Risk: {self.risk}**: {reason}\n- Tests: {tests}\n- Comments: {comments} line comments\n"
                f"- Fixes pushed: {'; '.join(fixes) or 'none'}\n- Needs a human: {human}\n{injection}\n"
                "_Agentware mock reviewer (rule-based, no LLM)._")
