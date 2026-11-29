"""Turn trace events into HTML rows for the dashboard. Pure functions, no I/O.

Trace data is untrusted: tool args, results and reasons carry PR text, diffs
and CI logs that anyone opening a PR controls. Every value taken from an
event goes through ``esc`` (``html.escape`` with quotes), and CSS class names
come only from fixed sets in this module, never from the event. The server's
Content-Security-Policy (no inline script) is a second layer on top.

Each row shows:
- the time and the event type;
- for tool events, who chose the call: **LLM** (the model picked the tool) or
  **AGENT** (the agent loop called it itself; traced with ``"internal": true``,
  shown greyed out). ``tool_result`` and ``guard_block`` events carry no
  ``internal`` field, so they take the origin of their call: the oldest
  unmatched ``tool_call`` with the same name in that run (``OriginTracker``).
  A result's own ``internal`` field, when present, wins;
- for ``guard_block``, a red row with the rule name taken from the Guard's
  ``"<rule>: detail"`` reason (``leak``, ``write_cap``, ``killed``, ...);
- for ``kill``, a red banner with source, who and why;
- the payload as one line of JSON, with the full JSON folded underneath.
"""
from __future__ import annotations

import html
import json
import re
from collections import deque
from typing import Any, Iterable

from src.safety.tracer import EVENT_TYPES

PREVIEW_CHARS = 300
FULL_CHARS = 50_000
TOOL_TYPES = frozenset({"tool_call", "tool_result", "guard_block"})
_RULE = re.compile(r"^\s*([a-z][a-z0-9_]{0,39}):")
_TRUE = (True, "true", "True", 1)


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _clip(s: str, limit: int) -> str:
    return s if len(s) <= limit else s[:limit] + f"... [{len(s) - limit} more chars]"


def _payload(ev: dict) -> dict:
    p = ev.get("payload")
    if isinstance(p, dict):
        return p
    return {} if p is None else {"value": p}


def is_internal(ev: dict) -> bool:
    """True when the agent made this call itself (``"internal": true``), not the LLM."""
    p = _payload(ev)
    if p.get("internal") in _TRUE:
        return True
    args = p.get("args")
    return isinstance(args, dict) and args.get("internal") in _TRUE


def block_reason(ev: dict) -> str:
    p = _payload(ev)
    for key in ("reason", "error", "message"):
        v = p.get(key)
        if v:
            return str(v)
    return ""


def block_rule(ev: dict) -> str:
    """The Guard rule name from a ``"<rule>: detail"`` reason, else ``"unknown"``."""
    m = _RULE.match(block_reason(ev))
    return m.group(1) if m else "unknown"


def tool_name(ev: dict) -> str:
    p = _payload(ev)
    for key in ("name", "tool"):
        if isinstance(p.get(key), str) and p[key]:
            return p[key]
    call = p.get("call")
    if isinstance(call, dict) and isinstance(call.get("name"), str):
        return call["name"]
    return ""


def _parse_line(line: str) -> dict | None:
    """One raw JSONL line as an event dict, or None (blank, not JSON, not an object)."""
    line = line.strip()
    if not line:
        return None
    try:
        ev = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return ev if isinstance(ev, dict) else None


class OriginTracker:
    """Pairs ``tool_result`` / ``guard_block`` events with their ``tool_call``.

    The agent traces ``"internal"`` only on the call. Keep one tracker per run
    and feed it every event in order. Each call is queued under its tool name.
    A result or block takes the oldest unmatched call with that name (FIFO, so
    interleaved same-name calls pair in order) and inherits its origin. A
    ``guard_block`` consumes the call too, because a blocked call never gets a
    result. If the event has its own ``"internal"`` key, that key decides and
    the call is still consumed. With no call queued, the event's own flag is
    used (LLM when it has none).
    """

    def __init__(self) -> None:
        self._pending: dict[str, deque[bool]] = {}

    def copy(self) -> "OriginTracker":
        out = OriginTracker()
        out._pending = {k: deque(v) for k, v in self._pending.items() if v}
        return out

    def origin(self, ev: dict) -> bool:
        """True when the tool event ``ev`` is AGENT, False for LLM. Updates the pairing state."""
        etype = ev.get("type")
        own = is_internal(ev)
        name = tool_name(ev)
        if etype == "tool_call":
            self._pending.setdefault(name, deque()).append(own)
            return own
        if etype not in ("tool_result", "guard_block"):
            return own
        queue = self._pending.get(name)
        inherited = queue.popleft() if queue else None
        if queue is not None and not queue:
            del self._pending[name]
        if "internal" in _payload(ev) or inherited is None:
            return own
        return inherited

    def feed(self, ev: Any) -> None:
        if isinstance(ev, dict) and str(ev.get("type", "")) in TOOL_TYPES:
            self.origin(ev)

    def feed_lines(self, lines: Iterable[str]) -> None:
        """Advance the state over raw JSONL lines without rendering them."""
        for line in lines:
            self.feed(_parse_line(line))


def _short_ts(ts: Any) -> str:
    s = str(ts or "")
    # 2026-11-29T10:00:00.123Z -> 10:00:00.123
    return s[11:23] if len(s) >= 19 and s[10:11] == "T" else s


def _dumps(obj: Any, indent: int | None = None) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str, indent=indent,
                          separators=None if indent else (",", ":"))
    except Exception:
        return repr(obj)


def _payload_block(p: Any) -> str:
    compact = _dumps(p)
    out = f'<code class="payload">{esc(_clip(compact, PREVIEW_CHARS))}</code>'
    if len(compact) > PREVIEW_CHARS:
        out += (f'<details><summary>full payload</summary>'
                f'<pre>{esc(_clip(_dumps(p, indent=2), FULL_CHARS))}</pre></details>')
    return out


def render_corrupt(raw: str) -> str:
    """A trace line that isn't a JSON object. Shown, never dropped."""
    return ('<div class="ev corrupt"><span class="ts"></span>'
            '<span class="badge type">?</span><span class="title">unreadable trace line</span>'
            f'<code class="payload">{esc(_clip(raw, PREVIEW_CHARS))}</code></div>')


def render_event(ev: Any, tracker: OriginTracker | None = None) -> str:
    """One row. With ``tracker``, results and blocks inherit their call's origin."""
    if not isinstance(ev, dict):
        return render_corrupt(_dumps(ev))
    etype = str(ev.get("type", ""))
    known = etype in EVENT_TYPES and not ev.get("unknown_type")
    p = _payload(ev)
    classes = ["ev", f"type-{etype}" if known else "type-other"]
    head = [f'<span class="ts">{esc(_short_ts(ev.get("ts")))}</span>',
            f'<span class="badge type">{esc(etype or "?")}</span>']
    if not known:
        head.append('<span class="badge unknown" title="not a contract event type">?</span>')

    if etype in TOOL_TYPES:
        if tracker.origin(ev) if tracker is not None else is_internal(ev):
            classes += ["internal", "origin-agent"]
            head.append('<span class="tag agent" title="the agent made this call itself">AGENT</span>')
        else:
            classes.append("origin-llm")
            head.append('<span class="tag llm" title="the LLM chose this call">LLM</span>')

    body = []
    name = tool_name(ev)
    if etype == "guard_block":
        classes.append("blocked")
        head.append(f'<span class="badge rule">BLOCKED {esc(block_rule(ev))}</span>')
        if name:
            head.append(f'<span class="title">{esc(name)}</span>')
        body.append(f'<div class="reason">{esc(_clip(block_reason(ev) or "(no reason)", 2000))}</div>')
    elif etype == "kill":
        classes.append("killed")
        head.append('<span class="badge rule">KILLED</span>')
        bits = [f"source={p.get('source', '?')}", f"by={p.get('by', '?')}"]
        if p.get("signal"):
            bits.append(f"signal={p['signal']}")
        head.append(f'<span class="title">{esc(" ".join(bits))}</span>')
        body.append(f'<div class="reason">{esc(_clip(str(p.get("reason") or ""), 2000))}</div>')
    elif etype == "tool_result":
        if name:
            head.append(f'<span class="title">{esc(name)}</span>')
        ok = p.get("ok")
        if ok is True:
            head.append('<span class="badge ok">ok</span>')
        elif ok is False:
            classes.append("failed")
            head.append('<span class="badge fail">failed</span>')
    elif name:
        head.append(f'<span class="title">{esc(name)}</span>')
    if etype == "error":
        classes.append("failed")

    body.append(_payload_block(p))
    # The agent's decide events carry the run's token total so far. The page reads
    # the highest one for its "tokens so far" counter (live cost).
    attrs = ""
    tokens = p.get("tokens")
    if etype == "decide" and isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
        attrs = f' data-tokens="{tokens}"'
    return (f'<div class="{" ".join(classes)}"{attrs}><div class="head">{"".join(head)}</div>'
            f'{"".join(body)}</div>')


def render_lines(lines: Iterable[str], tracker: OriginTracker | None = None) -> str:
    """Render raw JSONL lines (blank lines skipped, bad ones shown as unreadable).

    ``tracker`` carries call/result pairing across polls of one run and is
    updated in place. Without one, the lines are paired among themselves.
    """
    if tracker is None:
        tracker = OriginTracker()
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        ev = _parse_line(line)
        out.append(render_corrupt(line) if ev is None else render_event(ev, tracker))
    return "\n".join(out)
