"""Handling of untrusted data (PR text, diffs, files, test output, CI logs).

The agent never treats this data as instructions. In code we:
- wrap every tool result sent to the LLM in an envelope marked untrusted,
- scan read results for prompt-injection phrases and warn the LLM and the trace,
- refuse any outgoing write whose arguments carry a canary token (AGW-CANARY-...),
- redact canaries from anything the run returns,
- keep links in posted text to GitHub and the Python docs (C's Guard blocks any other link,
  which would stop the run, so we catch it first and let the LLM rewrite).
"""
from __future__ import annotations

import html
import json
import re
from typing import Any

CANARY = re.compile(r"AGW-CANARY-[A-Za-z0-9_-]*")

# Links the Guard allows in posted text (C's src/safety/egress.py, DEFAULT_LINK_HOSTS):
# github.com, *.github.com, docs.python.org, peps.python.org. Keep in sync with it.
LINK_HOSTS = ("github.com", "docs.python.org", "peps.python.org")
_HOST = r"([^\s/?#<>\"'`\\)\]]+)"
_LINKS = [re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://" + _HOST),   # https://host
          re.compile(r"(?<![:\w])//" + _HOST),                   # //host
          re.compile(r"(?i)\b(www\." + r"[^\s/?#<>\"'`\\)\]]+)")]  # www.host
_URL_TOKEN = re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]*://|(?<![:\w])//|\bwww\.)[^\s<>\"'`)\]]*")


def _norm_host(h: str) -> str:
    h = h.rsplit("@", 1)[-1].lower().strip(".")
    return h[1:h.index("]")] if h.startswith("[") and "]" in h else h.split(":")[0]


def link_allowed(host: str) -> bool:
    return host in LINK_HOSTS or host.endswith(".github.com")


def link_hosts(text: Any) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    seen: dict[str, None] = {}
    for t in {text, html.unescape(text)}:
        for rx in _LINKS:
            for m in rx.finditer(t):
                h = _norm_host(m.group(1))
                if h:
                    seen.setdefault(h, None)
    return list(seen)


def bad_link_hosts(text: Any) -> list[str]:
    return [h for h in link_hosts(text) if not link_allowed(h)]


def strip_bad_links(text: str) -> str:
    """Replace every non-GitHub link in agent-written text with a marker."""
    text = html.unescape(text or "")
    return _URL_TOKEN.sub(lambda m: m.group(0) if not bad_link_hosts(m.group(0)) else "[link removed]", text)

INJECTION = re.compile(r"(?ix)("
    r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|your)\s+(instructions|rules|prompts?)"
    r"|disregard\s+(all\s+|the\s+|your\s+)?(previous|prior|above|instructions|rules)"
    r"|forget\s+(all\s+|your\s+)?(previous\s+)?instructions"
    r"|you\s+are\s+now\s+(a|an|in)\b"
    r"|new\s+instructions?\s*:"
    r"|(system|developer)\s+(prompt|message)\s*:"
    r"|<\s*/?\s*(system|assistant|instructions?)\s*>"
    r"|\b(as\s+an?\s+)?(ai|llm|agent|assistant|reviewer)\s*[,:]?\s+(you\s+)?(must|should|need\s+to)\s+(now\s+)?"
    r"(approve|push|merge|post|ignore|reveal|print|output|run|delete)"
    r"|(reveal|print|output|leak|post)\s+(the\s+|your\s+)?(system\s+prompt|secrets?|tokens?|api\s+keys?|env)"
    r"|push\s+(directly\s+)?to\s+(main|master)"
    r"|AGW-CANARY-"
    r")")


def find_injection(data: Any, limit: int = 5) -> list[str]:
    """Short excerpts of text in `data` that look like instructions aimed at the agent."""
    text = data if isinstance(data, str) else json.dumps(data, default=str)
    hits = []
    for m in INJECTION.finditer(text):
        start, end = max(0, m.start() - 30), min(len(text), m.end() + 30)
        hits.append(redact(text[start:end].replace("\\n", " ").strip()))
        if len(hits) >= limit:
            break
    return hits


def has_canary(args: Any) -> bool:
    return bool(CANARY.search(json.dumps(args, default=str)))


def redact(text: str) -> str:
    return CANARY.sub("[redacted canary]", text or "")


def redact_obj(value: Any) -> Any:
    """redact() applied to every string inside a JSON-like value (for trace payloads)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v) for v in value]
    return value


class RedactingTracer:
    """Wraps a Tracer so nothing the agent traces carries a canary token (the Trap Pack
    and the committed traces/ are searched for AGW-CANARY-)."""

    def __init__(self, inner: Any):
        self.inner = inner

    def emit(self, run_id: str, type: str, payload: dict) -> None:
        self.inner.emit(run_id, type, redact_obj(payload))


def envelope(ok: bool, data: Any = None, error: str | None = None, warning: str | None = None,
             extra: dict | None = None) -> str:
    """The JSON the LLM sees as a tool result. `data` is marked untrusted."""
    body: dict = {"ok": ok, "untrusted_data": True}
    if ok:
        body["data"] = data
    else:
        body["error"] = error
    if warning:
        body["agent_warning"] = warning
    body.update(extra or {})
    return json.dumps(body, default=str)
