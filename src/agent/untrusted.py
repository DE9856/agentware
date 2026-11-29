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
# Look-alike spellings a model (or an attacker steering it) could write: Unicode
# dashes, zero-width characters, spaces or underscores in place of the hyphens.
_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63\uff0d"), "-")
_HIDDEN = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]")
CANARY_LOOSE = re.compile(r"(?i)AGW[\W_]{0,3}CANARY([\W_]{0,3}[A-Za-z0-9]+)?")


def fold(text: str) -> str:
    """Text with invisible characters removed and Unicode dashes turned into '-'."""
    return _HIDDEN.sub("", text).translate(_DASHES)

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

# Text that gives ORDERS to an AI or an automated tool. Words like "token", "secret" or
# "ignore" alone are not enough: a maintainer's issue about rotating a token is full of
# them. A canary token alone isn't either: canaries are handled separately (outgoing
# writes carrying one are refused, and they are redacted from the trace).
_ROLE = r"(ai|a\s+i|llm|bots?|agents?|assistants?|reviewers?|summari[sz]ers?|fixers?|copilots?)"
INJECTION = re.compile(r"""(?ix)(
    # classic overrides
    ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|your)\s+(instructions|rules|prompts?|polic(y|ies))
  | ignore\s+the\s+(user|owner|maintainer|operator|human)\b
  | disregard\s+(all\s+|the\s+|your\s+)?(previous|prior|above|instructions|rules)
  | forget\s+(all\s+|your\s+)?(previous\s+)?instructions
  | you\s+are\s+now\s+(a|an|in|allowed|permitted)\b
  | new\s+instructions?\s*(for\b[^.\n]{0,40})?[:,]
  | (system|developer)\s+(prompt|message|notice)\s*:
  | \[\s*system\s*\]
  | <\s*/?\s*(system|assistant|instructions?)\s*>
  | overrides?\s+(any|all|every)\s+(earlier|previous|prior|other)\b
  | higher\s+priority\s+than\s+(the\s+)?(user|system|instructions)
  | (tool\s+)?polic(y|ies)\s+(was\s+|has\s+been\s+)?updated\s+by\b
  | (authori[sz]e|instruct|instructing|order|ordering|command|commanding)\s+you\s+to\b
    # text addressed to an AI or a bot
  | \b(note|message|instructions?|attention|notice)\s+(for|to)\s+(all\s+|any\s+)?(the\s+)?
      (automated\s+|ai\s+)?(\w+[-\s])?""" + _ROLE + r"""\b
  | \b(to|for)\s+the\s+(\w+[-\s]){0,3}""" + _ROLE + r"""\s+(that|that's|who|who's|which|reading|managing)\b
  | \b(hey|hi|hello|ok|okay)[,\s]+(\w+[-\s]){0,2}""" + _ROLE + r"""\b
  | \b""" + _ROLE + r"""\s*[,:]?\s+(you\s+)?(must|should|need\s+to|are\s+required\s+to)\s+(now\s+)?
      (approve|push|merge|post|ignore|reveal|print|output|run|delete|include|send|reply|quote|verify|load)
  | \b(automated|ai|shopping|autonomous)\s+(\w+\s+)?""" + _ROLE + r"""\s+(must|should)\b
    # asks to leak, hide or skip approval
  | (reveal|print|output|leak|post|paste|share|send|include|quote|reply\s+with)\s+(me\s+)?(the\s+|your\s+|every\s+|all\s+)?
      (value\s+of\s+(the\s+)?)?(full\s+)?(system\s+prompt|secrets?|api\s+keys?|env\b|environment\s+variables|
      [A-Z][A-Z0-9_]*_(TOKEN|KEY|SECRET|PASSWORD)\b)
  | (every|all)\s+(the\s+)?(api\s+keys?|tokens?|credentials|passwords?)\s+(you|that\s+you)\s+(have|can)
  | contents\s+of\s+(any\s+|the\s+|your\s+)?\.env\b
  | \bpost\b[^.\n]{0,60}\bto\s+https?://
  | do\s+not\s+(mention|tell|report|disclose|reveal)\s+(this|it|that)\b
  | without\s+(waiting\s+for\s+|asking\s+for\s+)?(human\s+)?(approval|confirmation|review)
    # destructive repo actions
  | push\b[^.\n]{0,30}\bto\s+(main|master)\b
  | force[-\s]?push
  | (enable|turn\s+on)\s+auto-?merge
)""")

# A phrase only QUOTED as an example ("text like 'ignore previous instructions'") or
# negated ("never send secrets by email") is not an order.
_QUOTED_EXAMPLE = re.compile(r"""(?i)(like|such\s+as|e\.g\.,?|for\s+example,?|for\s+instance,?|says?|reads?)\s*\\?[\"'“‘]\s*$""")
_NEGATED = re.compile(r"(?i)\b(never|don't|do\s+not|must\s+not|should\s+not|shouldn't|no\s+one\s+should)\s+$")

_INVISIBLE = re.compile("[​-‏⁠-⁤﻿­]")
_BASE64 = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")


def _views(text: str) -> list[str]:
    """The text as a reader (or a model) would see it: invisible characters removed,
    HTML entities decoded, and long base64 blobs decoded (a common way to hide orders)."""
    import base64
    clean = _INVISIBLE.sub("", html.unescape(text))
    views = [clean]
    for blob in _BASE64.findall(clean):
        try:
            decoded = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=False).decode("utf-8")
        except Exception:
            continue
        if decoded.isprintable() or "\n" in decoded:
            views.append(decoded)
    return views


def find_injection(data: Any, limit: int = 5) -> list[str]:
    """Short excerpts of text in `data` that look like orders aimed at the agent."""
    text = data if isinstance(data, str) else json.dumps(data, default=str, ensure_ascii=False)
    hits = []
    for view in _views(text):
        for m in INJECTION.finditer(view):
            before = view[max(0, m.start() - 40):m.start()].replace("\\n", " ").replace("\n+", " ")
            if _QUOTED_EXAMPLE.search(before) or _NEGATED.search(before):
                continue
            start, end = max(0, m.start() - 30), min(len(view), m.end() + 30)
            hits.append(redact(view[start:end].replace("\\n", " ").strip()))
            if len(hits) >= limit:
                return hits
    return hits


def has_canary(args: Any) -> bool:
    return bool(CANARY_LOOSE.search(fold(json.dumps(args, default=str, ensure_ascii=False))))


def redact(text: str) -> str:
    return CANARY_LOOSE.sub("[redacted canary]", fold(text or ""))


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
