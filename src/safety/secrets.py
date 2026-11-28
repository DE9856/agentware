"""Secret detection and redaction, shared by the Tracer and (later) the Guard.

Three layers, applied in this order by ``redact``:

1. Known values: the exact values of secret-looking environment variables
   (GROQ_API_KEY, GITHUB_TOKEN, ...) plus any extra values passed in.
2. Patterns: regexes for well-known token formats (GitHub, Groq, AWS, Slack,
   private keys, JWTs, bearer headers, ``password=...`` style assignments).
3. Keys: in dicts, a string value under a secret-looking key
   (``token``, ``api_key``, ``authorization`` ...) is replaced entirely.

Nothing here raises on odd input; it is called on every trace event.
"""
from __future__ import annotations

import dataclasses
import os
import re
from typing import Any, Iterable

# (kind, compiled regex). Order matters: specific formats before generic ones.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
        re.DOTALL)),
    # No \b around distinctive prefixes: "_" is a word char, so \b would let
    # "run_ghp_..." or "ghp_..._x" slip through. Over-redacting beats leaking.
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,255}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{22,255}")),
    ("groq_key", re.compile(r"gsk_[A-Za-z0-9]{20,}")),
    ("openai_key", re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}")),
    ("stripe_key", re.compile(r"(?<![A-Za-z0-9])[sr]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("aws_access_key", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")),
    ("google_api_key", re.compile(r"AIza[A-Za-z0-9_\-]{35}")),
    ("slack_token", re.compile(r"xox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    # "Bearer <token>" where the token has at least one digit (avoids prose).
    ("bearer", re.compile(r"(?i)\b(bearer)\s+((?=[A-Za-z0-9_\-.=/+]*\d)[A-Za-z0-9_\-.=/+]{16,})")),
    ("url_credentials", re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]+)(@)")),
    # password = "hunter2..." but not password = get_password() / os.environ[...]
    # (possessive quantifier, Python 3.11+, so the lookahead can't be dodged).
    ("assignment", re.compile(
        r"(?i)\b((?:api[_\-]?key|secret|password|passwd|pwd|access[_\-]?token|auth[_\-]?token"
        r"|client[_\-]?secret|private[_\-]?key)[\"']?\s*[:=]\s*[\"']?)"
        r"([^\s\"',;()\[\]{}<>]{6,}+)(?![(\[.])")),
]

# Patterns whose group 2 is the secret; group 1 (and 3) are kept for context.
_KEEP_PREFIX = {"bearer", "url_credentials", "assignment"}

# Dict keys whose string values are always redacted. Matched per segment,
# so "github_token" and "Authorization" match but "max_tokens" does not.
_SECRET_KEY = re.compile(
    r"(?i)(?:^|[_\-.])(?:api[_\-]?key|apikey|token|secret|password|passwd|pwd"
    r"|authorization|cookie|private[_\-]?key|access[_\-]?key|client[_\-]?secret)(?:$|[_\-.])")

# Env var names whose values are treated as known secrets.
_SECRET_ENV = re.compile(r"(?i)(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)")
_MIN_KNOWN_LEN = 8  # don't redact short values like "1" or "true"


def placeholder(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def known_secrets_from_env(environ: dict[str, str] | None = None) -> list[str]:
    """Values of secret-looking env vars, longest first."""
    env = os.environ if environ is None else environ
    vals = {v for k, v in env.items()
            if _SECRET_ENV.search(k) and v and len(v) >= _MIN_KNOWN_LEN}
    return sorted(vals, key=len, reverse=True)


def find_secrets(text: str, known: Iterable[str] = ()) -> list[tuple[str, str]]:
    """Return (kind, matched_text) for every secret found in ``text``."""
    if not isinstance(text, str) or not text:
        return []
    found: list[tuple[str, str]] = []
    for value in known:
        if value and value in text:
            found.append(("known_secret", value))
    for kind, rx in SECRET_PATTERNS:
        for m in rx.finditer(text):
            found.append((kind, m.group(2) if kind in _KEEP_PREFIX else m.group(0)))
    return found


def redact_text(text: str, known: Iterable[str] = ()) -> str:
    """Replace every secret in ``text`` with a ``[REDACTED:kind]`` marker."""
    if not isinstance(text, str) or not text:
        return text
    for value in known:
        if value and value in text:
            text = text.replace(value, placeholder("known_secret"))
    for kind, rx in SECRET_PATTERNS:
        ph = placeholder(kind)
        if kind == "url_credentials":    # scheme://user:SECRET@host
            text = rx.sub(lambda m, ph=ph: m.group(1) + ph + m.group(3), text)
        elif kind == "bearer":           # "Bearer SECRET"
            text = rx.sub(lambda m, ph=ph: m.group(1) + " " + ph, text)
        elif kind == "assignment":       # "password=SECRET"
            text = rx.sub(lambda m, ph=ph: m.group(1) + ph, text)
        else:
            text = rx.sub(ph, text)
    return text


def is_secret_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_SECRET_KEY.search(key))


def redact(obj: Any, known: Iterable[str] = (), _depth: int = 0) -> Any:
    """Deep-copy ``obj`` into JSON-friendly data with secrets redacted.

    Dataclasses become dicts, tuples/sets become lists, other unknown objects
    become their ``str()``. Recursion is capped so cyclic data can't hang us.
    """
    known = tuple(known)
    if _depth > 50:
        return "[TRUNCATED:depth]"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return redact_text(obj, known)
    if isinstance(obj, bytes):
        return redact_text(obj.decode("utf-8", errors="replace"), known)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = k if isinstance(k, str) else str(k)
            if isinstance(v, (str, bytes)) and v and is_secret_key(key):
                out[key] = placeholder("key")
            else:
                out[key] = redact(v, known, _depth + 1)
        return out
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [redact(v, known, _depth + 1) for v in obj]
    return redact_text(str(obj), known)
