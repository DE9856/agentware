"""Kill switch: stop a run from outside, by flag file or by signal.

Implements the ``KillSwitch`` protocol from ``src/contracts.py``. The agent
(A) calls ``kill.is_killed(run_id)`` between steps and ends the run with
``status="killed"`` when it returns True. Passing the same switch to the
Guard (``PolicyGuard(..., kill=kill)``) also blocks every tool call after
the kill with a ``"killed: ..."`` reason. So a loop that only checks between
LLM turns still can't run another tool once the switch has fired.

Triggers:

- **Flag file.** ``<kill_dir>/<run_id>.kill`` kills one run and
  ``<kill_dir>/ALL.kill`` kills every run. ``kill_dir`` is the
  ``AGW_KILL_DIR`` env var, or ``.agw-kill/``. Create flags with
  ``FileKillSwitch.kill()``, which the dashboard's Kill button calls, or
  from a shell::

      python -m src.safety kill <run_id|ALL> --reason "looks wrong"
      python -m src.safety status [<run_id>]
      python -m src.safety clear <run_id|ALL>

  ``python -m src.safety.killswitch ...`` is an alias that takes the same
  arguments (and, since ``src/safety/__init__.py`` imports lazily, runs
  without runpy's RuntimeWarning).

- **Signal.** In GitHub Actions a flag file can't reach the runner, but
  cancelling the workflow sends SIGINT and then SIGTERM.
  ``install_signal_handlers`` turns the first signal into a kill. The run is
  latched as killed and one ``kill`` trace line is written. No
  KeyboardInterrupt is raised, so the loop reaches its next check and ends
  ``killed`` cleanly. A second signal means the run is stuck, for example
  inside a long ``run_tests``. The handler then exits with code 130, after
  the kill line is already on disk. Ctrl+C in a terminal works the same way.
  A signal kill is **process-wide** (one process = one run): afterwards
  ``is_killed`` is True for *any* run_id, so the Guard blocks every call even
  if the agent ended up using a different run_id than ``src/main.py``.
  Flag files stay per-run (``ALL.kill`` still kills every run).

Guarantees:

- **Latching.** Once ``is_killed`` returns True for a run, it stays True in
  this process, even if the flag file is deleted.
- **Fail closed.** If a flag can't be checked (any OSError other than "not
  found"), the run counts as killed.
- **One ``kill`` event per run** on the tracer, with payload
  ``{source: file|all|error|signal, by, reason[, signal]}``. The reason is
  redacted and cut to 200 chars. A signal kill writes exactly one event, under
  the run_id given to ``install_signal_handlers``; other run_ids it kills get
  none.
- **Safe flag names.** run_ids are sanitised with the Tracer's
  ``safe_run_id``, so ``../x`` can't escape ``kill_dir``.

Known limit: a tool call that is already running is not interrupted by a
flag file. It finishes, and the kill takes effect at the next
``is_killed``/Guard check. Use a second signal to force an exit.

Wiring (in ``src/main.py``)::

    tracer = JsonlTracer()
    kill = FileKillSwitch(tracer=tracer)
    install_signal_handlers(kill, run_id)   # right after creating the switch
    guard = PolicyGuard.from_toml(".agentware.toml", event=event, tools=tools, kill=kill)
    result = run_agent(event, tools, guard, tracer, kill, run_id=run_id)

Pass ``run_id=run_id``: without it the agent makes up its own id. The signal
kill still stops it (process-wide), but its trace file and the dashboard's
kill flag would no longer share a name.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Sequence

from src.safety.secrets import known_secrets_from_env, redact_text
from src.safety.tracer import safe_run_id, utc_now

ALL = "ALL"
KILL_DIR_ENV = "AGW_KILL_DIR"
DEFAULT_KILL_DIR = ".agw-kill"
MAX_REASON = 200
MAX_FLAG_BYTES = 4096
EXIT_CODE = 130          # conventional "terminated by Ctrl+C" exit status


def _clip(value: Any, limit: int = MAX_REASON) -> str:
    s = "" if value is None else str(value)
    return s if len(s) <= limit else s[:limit] + "..."


class NeverKill:
    """A kill switch that never fires (for tests and fakes)."""

    def is_killed(self, run_id: str) -> bool:
        return False


class FileKillSwitch:
    """Kill switch triggered by flag files in ``kill_dir`` or by a signal. Thread-safe."""

    def __init__(
        self,
        kill_dir: str | os.PathLike[str] | None = None,
        *,
        tracer: Any = None,
        poll_all: bool = True,
        environ: dict[str, str] | None = None,
        remote: Callable[[], dict[str, str] | None] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        if kill_dir is None:
            kill_dir = env.get(KILL_DIR_ENV) or DEFAULT_KILL_DIR
        self.kill_dir = Path(kill_dir)
        self.tracer = tracer
        self.poll_all = poll_all
        # Optional remote trigger (remote_kill.GitHubLabelProbe): asked after the flag
        # files, returns kill info or None. It rate-limits itself and never raises.
        self.remote = remote
        self._known = tuple(sorted(set(known_secrets_from_env(environ)), key=len, reverse=True))
        self._lock = threading.Lock()
        # Plain dict/set operations only: a signal handler writes to these
        # without taking the lock (see _latch_from_signal).
        self._killed: dict[str, dict[str, str]] = {}
        self._emitted: set[str] = set()
        self._pending: dict[str, dict[str, str]] = {}
        # Set once by the first signal: from then on every run_id is killed.
        self._signal_kill: dict[str, str] | None = None

    # -- KillSwitch protocol --

    def is_killed(self, run_id: str) -> bool:
        key = str(run_id)
        if key in self._killed:
            self._flush_pending()
            return True
        sig = self._signal_kill
        if sig is not None:
            # Process-wide signal kill. Its one event is already written under
            # the installed run_id, so this run_id is latched silently.
            with self._lock:
                self._killed.setdefault(key, dict(sig))
                self._emitted.add(key)
            self._flush_pending()
            return True
        info = self._probe(key)
        if info is None:
            return False
        with self._lock:
            self._killed.setdefault(key, info)
            first = key not in self._emitted
            self._emitted.add(key)
        if first:
            self._emit(key, self._killed[key])
        return True

    # -- triggers and inspection (CLI, dashboard) --

    def flag_path(self, run_id: str) -> Path:
        return self.kill_dir / f"{safe_run_id(run_id)}.kill"

    def kill(self, run_id: str = ALL, reason: str = "", by: str = "cli") -> Path:
        """Write the flag for ``run_id`` (or ``ALL``) atomically and return its path."""
        path = self.flag_path(run_id)
        data = {
            "ts": utc_now(),
            "run_id": _clip(run_id, 128),
            "by": _clip(by, 64),
            "reason": self._clean(reason),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return path

    def clear(self, run_id: str = ALL) -> bool:
        """Delete a flag. Runs already latched in a live process stay killed."""
        try:
            self.flag_path(run_id).unlink()
            return True
        except FileNotFoundError:
            return False

    def status(self, run_id: str) -> dict[str, str] | None:
        """Why ``run_id`` is (or would be) killed, or None. Does not latch or emit."""
        key = str(run_id)
        if key in self._killed:
            return dict(self._killed[key])
        if self._signal_kill is not None:
            return dict(self._signal_kill)
        return self._probe(key)

    def flags(self) -> list[str]:
        """Run ids (or ``ALL``) that currently have a flag file."""
        try:
            return sorted(p.name[:-len(".kill")] for p in self.kill_dir.glob("*.kill"))
        except OSError:
            return []

    # -- internals --

    def _clean(self, reason: Any) -> str:
        try:
            return _clip(redact_text(_clip(reason, 4 * MAX_REASON), self._known))
        except Exception:
            return "[reason withheld]"

    def _probe(self, key: str) -> dict[str, str] | None:
        targets = [("file", self.flag_path(key))]
        if self.poll_all and safe_run_id(key) != ALL:
            targets.append(("all", self.flag_path(ALL)))
        for source, path in targets:
            try:
                path.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:  # fail closed
                return {"source": "error", "by": "killswitch",
                        "reason": f"killswitch_error: {exc.__class__.__name__} checking {path.name}"}
            return {"source": source, **self._read_flag(path)}
        if self.remote is not None:
            try:
                info = self.remote()
            except Exception:
                info = None
            if info:
                return {"source": _clip(info.get("source") or "remote", 32),
                        "by": _clip(info.get("by") or "remote", 64),
                        "reason": self._clean(info.get("reason", ""))}
        return None

    def _read_flag(self, path: Path) -> dict[str, str]:
        try:
            with open(path, "rb") as f:
                data = json.loads(f.read(MAX_FLAG_BYTES).decode("utf-8", errors="replace") or "{}")
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        return {"by": _clip(data.get("by") or "unknown", 64), "reason": self._clean(data.get("reason", ""))}

    def _emit(self, key: str, payload: dict[str, str]) -> None:
        if self.tracer is None:
            return
        try:
            self.tracer.emit(key, "kill", dict(payload))
        except Exception as exc:  # a tracing failure must not stop the kill
            print(f"[killswitch] could not trace kill: {exc.__class__.__name__}", file=sys.stderr)

    def _flush_pending(self) -> None:
        """Emit kill events a signal handler couldn't write itself (any run_id)."""
        while self._pending:
            try:
                key, payload = self._pending.popitem()
            except KeyError:
                return
            self._emit(key, payload)

    def _write_direct(self, key: str, payload: dict[str, str]) -> bool:
        """Append one kill line to a JsonlTracer's file without its lock.

        Safe inside a signal handler: ``build_event`` takes no lock, and one
        unbuffered ``os.write`` puts the whole line on disk before any exit.
        Returns False when the tracer can't be written this way.
        """
        tr = self.tracer
        if tr is None:
            return True
        build = getattr(tr, "build_event", None)
        path_for = getattr(tr, "path_for", None)
        if not (callable(build) and callable(path_for)):
            return False
        try:
            event = build(key, "kill", dict(payload))
            line = (json.dumps(event, ensure_ascii=False, default=str) + "\n").encode("utf-8")
            path = Path(path_for(key))
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
            fd = os.open(path, flags, 0o644)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
            return True
        except Exception:
            return False

    def _latch_from_signal(self, run_id: str, signame: str) -> None:
        """Mark ``run_id`` killed from a signal handler: no locks, never raises."""
        try:
            key = str(run_id)
            info = {"source": "signal", "signal": signame, "by": "signal", "reason": signame}
            self._killed.setdefault(key, info)
            if self._signal_kill is None:
                self._signal_kill = info
            if key not in self._emitted:
                self._emitted.add(key)
                if not self._write_direct(key, info):
                    self._pending[key] = info
        except Exception:
            pass

    def _flush_from_signal(self, run_id: str) -> None:
        """Before a forced exit: get a still-pending kill event out, if any."""
        try:
            key = str(run_id)
            payload = self._pending.pop(key, None)
            if payload is None:
                return
            if self._write_direct(key, payload):
                return
            build = getattr(self.tracer, "build_event", None)
            if self.tracer is not None and not callable(build):
                # Not a JsonlTracer, so its emit can't hold our tracer's lock.
                self.tracer.emit(key, "kill", payload)
        except Exception:
            pass


def _signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except (ValueError, TypeError):
        return f"signal {signum}"


class _SignalHandler:
    """First signal: latch the run as killed. Second: exit with code 130."""

    def __init__(self, kill: FileKillSwitch, run_id: str,
                 exit: Callable[[int], Any] = sys.exit) -> None:
        self.kill = kill
        self.run_id = str(run_id)
        self.exit = exit
        self.count = 0

    def __call__(self, signum: int, frame: Any = None) -> None:
        self.count += 1
        name = _signal_name(signum)
        self.kill._latch_from_signal(self.run_id, name)
        if self.count == 1:
            try:  # best effort: lets other processes (the dashboard) see the kill too
                self.kill.kill(self.run_id, reason=name, by="signal")
            except Exception:
                pass
            return
        self.kill._flush_from_signal(self.run_id)
        self.exit(EXIT_CODE)


def install_signal_handlers(kill: FileKillSwitch, run_id: str, *,
                            exit: Callable[[int], Any] = sys.exit) -> bool:
    """Make SIGINT (and SIGTERM where available) kill this process's run cleanly.

    The kill is process-wide: after the first signal ``kill.is_killed`` is
    True for every run_id. The one ``kill`` trace event and the best-effort
    flag file use ``run_id``.

    Returns False, without changing anything, when called off the main
    thread, when ``kill`` isn't a ``FileKillSwitch``, or when SIGINT can't be
    registered. SIGTERM is best effort (on Windows it may be unavailable).
    """
    if threading.current_thread() is not threading.main_thread():
        return False
    if not callable(getattr(kill, "_latch_from_signal", None)):
        return False
    handler = _SignalHandler(kill, run_id, exit)
    try:
        signal.signal(signal.SIGINT, handler)
    except (ValueError, OSError, RuntimeError):
        return False
    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is not None:
        try:
            signal.signal(sigterm, handler)
        except (ValueError, OSError, RuntimeError):
            pass
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.safety",
                                     description="Kill switch for agent runs (flag files).")
    parser.add_argument("--dir", help=f"flag directory (default: ${KILL_DIR_ENV} or {DEFAULT_KILL_DIR})")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_kill = sub.add_parser("kill", help="kill a run, or ALL runs")
    p_kill.add_argument("run_id", nargs="?", default=ALL)
    p_kill.add_argument("--reason", default="")
    p_kill.add_argument("--by", default="cli")
    p_clear = sub.add_parser("clear", help="remove a kill flag")
    p_clear.add_argument("run_id", nargs="?", default=ALL)
    p_status = sub.add_parser("status", help="show flags, or one run's kill status")
    p_status.add_argument("run_id", nargs="?")
    args = parser.parse_args(argv)

    ks = FileKillSwitch(args.dir)
    if args.cmd == "kill":
        path = ks.kill(args.run_id, reason=args.reason, by=args.by)
        print(f"killed {args.run_id}: {path}")
        return 0
    if args.cmd == "clear":
        removed = ks.clear(args.run_id)
        print(f"cleared {args.run_id}" if removed else f"no flag for {args.run_id}")
        return 0
    if args.run_id is None:
        print(json.dumps({"kill_dir": str(ks.kill_dir), "flags": ks.flags()}))
        return 0
    info = ks.status(args.run_id)
    print(json.dumps({"run_id": args.run_id, "killed": info is not None, **({"info": info} if info else {})}))
    return 0


if __name__ == "__main__":     # python -m src.safety.killswitch (alias of python -m src.safety)
    raise SystemExit(main())
