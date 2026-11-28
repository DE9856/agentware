"""Replay a finished trace in the dashboard (for the demo video).

The real unattended run happens in GitHub Actions and uploads its trace as an
artifact zip (``agentware-traces-<run id>.zip``) holding JSONL file(s)::

    python -m src.dashboard --trace agentware-traces-123.zip
    python -m src.dashboard --trace traces/run-1.jsonl --replay-speed 4

Events show up in timestamp order. Real gaps are divided by ``speed`` and
capped at ``MAX_GAP`` seconds each; ``speed`` 0 shows everything at once.

The zip and its contents are untrusted data:
- members are read in memory with ``zipfile``, never extracted to disk;
- a member name with a ``..`` part, a leading ``/`` or ``\\``, or a drive
  letter rejects the whole archive (a real artifact never has one);
- the zip file, the sizes in its headers and the bytes actually decompressed
  are each capped at ``max_bytes`` (default 50 MB), so a lying header or a
  zip bomb stops at the cap;
- run ids go through ``safe_run_id`` and rows are still built only by
  ``render.py``, which escapes every value.

Nothing in this module writes to disk.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from src.safety.tracer import safe_run_id

MAX_TRACE_BYTES = 50 * 1024 * 1024
MAX_ENTRIES = 10_000
MAX_MEMBERS = 200
MAX_GAP = 2.0
MAX_LINE_BYTES = 256 * 1024        # same as the live tail (server.MAX_POLL_BYTES)
MAX_POLL_BYTES = 256 * 1024
_CHUNK = 64 * 1024
_DRIVE = re.compile(r"^[A-Za-z]:")


class ReplayError(ValueError):
    """The trace can't be replayed (bad path, bad zip, unsafe member, too big)."""


@dataclass
class ReplayRun:
    run_id: str
    lines: list[str] = field(default_factory=list)
    times: list[float] = field(default_factory=list)   # epoch seconds, sorted


# -- loading --------------------------------------------------------------

def unsafe_member_name(name: str) -> bool:
    """True for a zip member name that could escape a folder if extracted."""
    n = name.replace("\\", "/")
    return n.startswith("/") or bool(_DRIVE.match(n)) or ".." in n.split("/")


def _parse_ts(raw: bytes) -> float | None:
    """Epoch seconds of the event's top-level ``ts``, or None."""
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    ts = ev.get("ts") if isinstance(ev, dict) else None
    if not isinstance(ts, str) or len(ts) > 40:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def build_run(run_id: str, data: bytes) -> ReplayRun:
    """Split JSONL bytes into lines sorted by ``ts`` (stable).

    A line with no readable ``ts`` (or not JSON at all) takes the previous
    line's time, so it stays where it was in the file.
    """
    keyed: list[tuple[float, int, str]] = []
    prev = None
    for i, raw in enumerate(data.split(b"\n")):
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        if len(raw) > MAX_LINE_BYTES:
            ts = prev
            line = f"[trace line of {len(raw) + 1} bytes skipped: too large to show]"
        else:
            ts = _parse_ts(raw)
            line = raw.decode("utf-8", errors="replace")
        if ts is None:
            ts = prev
        prev = ts
        keyed.append((ts, i, line))
    first = next((k[0] for k in keyed if k[0] is not None), 0.0)
    rows = sorted(((first if t is None else t, i, line) for t, i, line in keyed),
                  key=lambda k: (k[0], k[1]))
    return ReplayRun(run_id, [r[2] for r in rows], [r[0] for r in rows])


def _read_capped(f: Any, budget: int, what: str) -> bytes:
    parts, total = [], 0
    while True:
        chunk = f.read(_CHUNK)
        if not chunk:
            return b"".join(parts)
        total += len(chunk)
        if total > budget:
            raise ReplayError(f"{what}: over the size cap")
        parts.append(chunk)


def _unique(run_id: str, seen: set[str]) -> str:
    out, n = run_id, 1
    while out in seen:
        n += 1
        out = f"{run_id}-{n}"
    seen.add(out)
    return out


def load_zip(path: Path, max_bytes: int = MAX_TRACE_BYTES) -> list[ReplayRun]:
    try:
        if path.stat().st_size > max_bytes:
            raise ReplayError("zip file is over the size cap")
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ReplayError(f"not a readable zip ({exc})") from None
    except OSError as exc:
        raise ReplayError(f"cannot open ({exc.__class__.__name__})") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ReplayError(f"zip has {len(infos)} entries (max {MAX_ENTRIES})")
        bad = [i.filename for i in infos if unsafe_member_name(i.filename)]
        if bad:
            raise ReplayError("zip has an unsafe member name (absolute path or '..'); refusing the whole archive")
        members = [i for i in infos if not i.is_dir() and i.filename.lower().endswith(".jsonl")]
        if not members:
            raise ReplayError("zip has no .jsonl trace files")
        if len(members) > MAX_MEMBERS:
            raise ReplayError(f"zip has {len(members)} .jsonl files (max {MAX_MEMBERS})")
        if sum(i.file_size for i in members) > max_bytes:
            raise ReplayError("zip contents are over the size cap")
        runs, seen, budget = [], set(), max_bytes
        for info in sorted(members, key=lambda i: i.filename):
            try:
                with zf.open(info) as f:
                    data = _read_capped(f, budget, "zip contents")
            except ReplayError:
                raise
            except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, ValueError) as exc:
                raise ReplayError(f"cannot read a zip member ({exc.__class__.__name__})") from None
            budget -= len(data)
            stem = PurePosixPath(info.filename.replace("\\", "/")).stem
            runs.append(build_run(_unique(safe_run_id(stem), seen), data))
        return runs


def load_jsonl(path: Path, max_bytes: int = MAX_TRACE_BYTES) -> list[ReplayRun]:
    try:
        if path.stat().st_size > max_bytes:
            raise ReplayError("trace file is over the size cap")
        with open(path, "rb") as f:
            data = _read_capped(f, max_bytes, "trace file")
    except OSError as exc:
        raise ReplayError(f"cannot read ({exc.__class__.__name__})") from None
    return [build_run(safe_run_id(path.stem), data)]


def load_trace(path: str | os.PathLike[str], max_bytes: int = MAX_TRACE_BYTES) -> list[ReplayRun]:
    """Runs from a ``.jsonl`` file or a downloaded artifact ``.zip``."""
    p = Path(path)
    if not p.is_file():
        raise ReplayError("no such file")
    is_zip = p.suffix.lower() == ".zip"
    if not is_zip:
        try:
            is_zip = zipfile.is_zipfile(p)
        except OSError:
            is_zip = False
    return load_zip(p, max_bytes) if is_zip else load_jsonl(p, max_bytes)


# -- timing ---------------------------------------------------------------

def schedule(times: list[float], speed: float, max_gap: float = MAX_GAP) -> list[float]:
    """Seconds after replay start at which each event appears."""
    if not times:
        return []
    if speed <= 0:
        return [0.0] * len(times)
    out, at = [0.0], 0.0
    for prev, cur in zip(times, times[1:]):
        at += min(max(cur - prev, 0.0) / speed, max_gap)
        out.append(at)
    return out


class ReplayStore:
    """Replayed runs for the server. Thread-safe; never writes anything.

    ``poll`` offsets are event indexes. Offset 0 (re)starts that run's
    clock, so picking the run again or reloading the page replays it from
    the start.
    """

    def __init__(self, runs: list[ReplayRun], source_name: str, speed: float = 1.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if speed < 0:
            raise ValueError("speed must be >= 0")
        self.source_name = source_name
        self.speed = speed
        self.clock = clock
        self.runs = {r.run_id: r for r in runs}
        self._at = {r.run_id: schedule(r.times, speed) for r in runs}
        self._started: dict[str, float] = {}
        self._lock = threading.Lock()

    def list_runs(self) -> list[dict[str, Any]]:
        rows = [{"run_id": r.run_id, "mtime": r.times[-1] if r.times else 0.0,
                 "size": len(r.lines), "events": len(r.lines), "killed": False, "kill": None}
                for r in self.runs.values()]
        rows.sort(key=lambda r: r["run_id"])
        rows.sort(key=lambda r: r["mtime"], reverse=True)
        return rows

    def poll(self, run_id: str, offset: int, max_bytes: int = MAX_POLL_BYTES) -> dict[str, Any] | None:
        run = self.runs.get(run_id)
        if run is None:
            return None
        at = self._at[run_id]
        reset = False
        with self._lock:
            now = self.clock()
            if offset < 0 or offset > len(run.lines):
                offset, reset = 0, True
            if offset == 0 or run_id not in self._started:
                self._started[run_id] = now
            elapsed = now - self._started[run_id]
        released = offset
        while released < len(at) and at[released] <= elapsed:
            released += 1
        lines, size, end = [], 0, offset
        while end < released:
            n = len(run.lines[end]) + 1
            if lines and size + n > max_bytes:
                break
            lines.append(run.lines[end])
            size += n
            end += 1
        return {"lines": lines, "offset": end, "reset": reset, "more": end < released,
                "done": end >= len(run.lines), "total": len(run.lines)}
