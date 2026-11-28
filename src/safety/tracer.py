"""JSONL trace writer: the audit trail and the feed for the live dashboard.

Implements the ``Tracer`` protocol from ``src/contracts.py``. Each call to
``emit`` appends one line to ``traces/<run_id>.jsonl``:

    {"run_id": "r_123", "ts": "2026-11-29T10:00:00.000Z", "type": "tool_call",
     "payload": {"name": "get_pr_diff", "args": {}}}

Guarantees:
- Secrets are redacted (see ``secrets.py``) before anything touches disk.
- Each line is written and flushed whole under a lock, so a tailing reader
  (the dashboard) never sees half an event from this process.
- ``run_id`` is sanitised before it becomes a file name (no path traversal).
- ``emit`` never raises: a tracing failure must not crash the agent. Failures
  are reported on stderr instead.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from src.safety.secrets import known_secrets_from_env, redact

# Event types named in the contract. Others are still written (never drop
# audit data), but marked so they stand out on the dashboard.
EVENT_TYPES = frozenset({
    "observe", "decide", "tool_call", "tool_result",
    "guard_block", "kill", "error", "done",
})

DEFAULT_MAX_STR = 20_000  # long diffs/logs are cut so the trace stays readable
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.\-]")


def utc_now() -> str:
    """ISO 8601 UTC with milliseconds, e.g. 2026-11-29T10:00:00.123Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def safe_run_id(run_id: Any) -> str:
    """Map any run_id to a safe file stem: [A-Za-z0-9_.-], max 128 chars."""
    s = re.sub(r"\.{2,}", "_", _SAFE_ID.sub("_", str(run_id)))[:128].strip(".")
    return s or "unknown"


def _truncate(obj: Any, limit: int) -> Any:
    if isinstance(obj, str):
        if len(obj) > limit:
            return obj[:limit] + f"...[TRUNCATED {len(obj) - limit} chars]"
        return obj
    if isinstance(obj, dict):
        return {k: _truncate(v, limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_truncate(v, limit) for v in obj]
    return obj


class JsonlTracer:
    """Writes redacted trace events to ``<trace_dir>/<run_id>.jsonl``."""

    def __init__(
        self,
        trace_dir: str | os.PathLike[str] = "traces",
        *,
        extra_secrets: Iterable[str] = (),
        max_str: int = DEFAULT_MAX_STR,
        clock: Callable[[], str] = utc_now,
        environ: dict[str, str] | None = None,
    ) -> None:
        self.trace_dir = Path(trace_dir)
        self.max_str = max_str
        self._clock = clock
        known = set(known_secrets_from_env(environ)) | {s for s in extra_secrets if s}
        self._known = tuple(sorted(known, key=len, reverse=True))
        self._lock = threading.Lock()

    def path_for(self, run_id: str) -> Path:
        return self.trace_dir / f"{safe_run_id(run_id)}.jsonl"

    def build_event(self, run_id: str, type: str, payload: dict) -> dict:
        """The exact dict that ``emit`` would write (redacted and truncated)."""
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            payload = {"value": payload}
        event: dict[str, Any] = {
            "run_id": redact(str(run_id), self._known),
            "ts": self._clock(),
            "type": redact(str(type), self._known),
            "payload": _truncate(redact(payload, self._known), self.max_str),
        }
        if event["type"] not in EVENT_TYPES:
            event["unknown_type"] = True
        return event

    def emit(self, run_id: str, type: str, payload: dict) -> None:
        try:
            event = self.build_event(run_id, type, payload)
            line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
            path = self.path_for(run_id)
            with self._lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(line)
                    f.flush()
        except Exception as exc:  # never let tracing take the agent down
            msg = (f"[tracer] failed to write event {str(type)!r} for run {str(run_id)!r}: "
                   f"{exc.__class__.__name__}: {exc}")
            try:
                msg = redact(msg, self._known)
            except Exception:
                msg = "[tracer] failed to write event (details withheld)"
            print(msg, file=sys.stderr)


def read_trace(path: str | os.PathLike[str]) -> list[dict]:
    """Load a trace file, skipping blank or corrupt lines."""
    events: list[dict] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events
