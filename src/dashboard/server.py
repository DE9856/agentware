"""Live trace dashboard: tails ``traces/*.jsonl`` and has a Kill button.

Run it next to the agent::

    python -m src.dashboard                      # http://127.0.0.1:8765
    python -m src.dashboard --port 9000 --traces traces --kill-dir .agw-kill

Or replay a finished run, e.g. the trace artifact of a GitHub Actions run
(see ``replay.py``)::

    python -m src.dashboard --trace agentware-traces-123.zip [--replay-speed 2]

Replay mode has no Kill buttons, refuses ``POST /api/kill`` and writes
nothing: no kill switch is created, so there is no kill dir.

The Kill button writes ``<kill_dir>/<run_id>.kill`` for the run whose trace
is shown, so ``src/main.py`` must use one run_id for the tracer, the kill
switch and the agent::

    install_signal_handlers(kill, run_id)
    result = run_agent(event, tools, guard, tracer, kill, run_id=run_id)

Standard library only. The server binds to ``127.0.0.1`` and nothing else:
there is no host option. Endpoints:

- ``GET /``, ``/app.js``, ``/style.css``: the page (no inline script).
- ``GET /api/runs``: trace files, newest first, each with its kill status,
  plus ``mode`` (``live`` or ``replay``) and ``replay_of`` (file name).
- ``GET /api/events?run=<id>&offset=<n>``: rendered rows for the complete
  lines after byte ``offset``, plus the new offset. The page polls it. In
  replay mode ``offset`` counts events, and ``more`` says rows are waiting.
- ``POST /api/kill`` with JSON ``{"run_id": "<id>|ALL", "reason": "..."}``:
  calls ``FileKillSwitch.kill(run_id, reason, by="dashboard")``. The agent
  sees the flag at its next ``is_killed``/Guard check.

Trace data is untrusted (PR text, diffs, CI logs), so:
- rows are built by ``render.py``, which escapes every value;
- every response has a strict Content-Security-Policy (scripts only from this
  server, no inline script) and ``nosniff``;
- every request must carry a ``Host`` of ``127.0.0.1:<port>`` or
  ``localhost:<port>`` (stops DNS rebinding), and the kill POST must be
  same-origin JSON (stops another web page from posting a kill).

Each poll renders only the new lines, but a ``tool_result`` takes its LLM/AGENT
origin from a ``tool_call`` that an earlier poll returned. So the pairing state
at the end of each poll is cached per ``(run, offset)`` (``OriginCache``). On a
miss (another tab, a restart, an evicted entry) it is rebuilt from the lines
before ``offset``.

Before any error response the server reads and discards the request body (up
to ``MAX_BODY`` bytes, per ``Content-Length``), and every response carries
``Connection: close``. Refusing a POST without reading its body made Windows
abort the client's send (WinError 10053).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import socketserver
import sys
import threading
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import parse_qs, urlsplit

from src.dashboard.render import OriginTracker, render_lines
from src.dashboard.replay import ReplayError, ReplayStore, load_trace
from src.safety.killswitch import ALL, FileKillSwitch
from src.safety.tracer import safe_run_id

HOST = "127.0.0.1"          # loopback only, never 0.0.0.0
DEFAULT_PORT = 8765
MAX_POLL_BYTES = 256 * 1024
MAX_BODY = 4096
MAX_RUNS = 200
MAX_ORIGIN_STATES = 64
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


# -- tailing --------------------------------------------------------------

def read_new_lines(path: str | os.PathLike[str], offset: int,
                   max_bytes: int = MAX_POLL_BYTES) -> tuple[list[str], int, bool]:
    """Complete lines after byte ``offset``: ``(lines, new_offset, reset)``.

    A trailing line without its newline is left for the next poll, so a row is
    never rendered from half an event. ``reset`` is True when the file got
    shorter than ``offset`` (rewritten), and reading restarts at 0. A single
    line longer than ``max_bytes`` is skipped and reported as one placeholder.
    """
    size = os.path.getsize(path)
    reset = False
    if offset < 0 or offset > size:
        offset, reset = 0, True
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(max_bytes)
        end = chunk.rfind(b"\n")
        if end >= 0:
            chunk = chunk[:end + 1]
            lines = [b.decode("utf-8", errors="replace") for b in chunk.split(b"\n")[:-1]]
            return lines, offset + len(chunk), reset
        if len(chunk) < max_bytes:
            return [], offset, reset          # partial line: wait for the rest
        # One line bigger than max_bytes: skip to just after its newline.
        pos = offset + len(chunk)
        while True:
            block = f.read(64 * 1024)
            if not block:
                return [], offset, reset      # still being written
            nl = block.find(b"\n")
            if nl >= 0:
                skipped = pos + nl + 1 - offset
                return [f"[trace line of {skipped} bytes skipped: too large to show]"], pos + nl + 1, reset
            pos += len(block)


def read_prefix(path: str | os.PathLike[str], end: int) -> list[str]:
    """The lines before byte ``end``, split the same way the polls that reached ``end`` split them."""
    lines: list[str] = []
    offset = 0
    while offset < end:
        got, new_offset, reset = read_new_lines(path, offset, min(MAX_POLL_BYTES, end - offset))
        if reset or new_offset <= offset:
            break
        lines += got
        offset = new_offset
    return lines


class OriginCache:
    """``OriginTracker`` state at the end of recent polls, keyed by ``(run, offset)``.

    Thread-safe. ``get`` always returns a private copy, so concurrent polls
    never share one tracker.
    """

    def __init__(self, limit: int = MAX_ORIGIN_STATES) -> None:
        self.limit = limit
        self._states: OrderedDict[tuple[str, int], OriginTracker] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, run: str, offset: int, prefix: Callable[[], Iterable[str]]) -> OriginTracker:
        if offset <= 0:
            return OriginTracker()
        with self._lock:
            hit = self._states.get((run, offset))
            if hit is not None:
                self._states.move_to_end((run, offset))
                return hit.copy()
        tracker = OriginTracker()
        tracker.feed_lines(prefix())
        return tracker

    def put(self, run: str, offset: int, tracker: OriginTracker) -> None:
        with self._lock:
            self._states[(run, offset)] = tracker.copy()
            self._states.move_to_end((run, offset))
            while len(self._states) > self.limit:
                self._states.popitem(last=False)


def list_runs(trace_dir: Path, ks: FileKillSwitch, limit: int = MAX_RUNS) -> list[dict[str, Any]]:
    try:
        files = [p for p in trace_dir.glob("*.jsonl") if p.is_file()]
    except OSError:
        return []
    stats = []
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        stats.append((st.st_mtime, st.st_size, p.stem))
    stats.sort(reverse=True)
    runs = []
    for mtime, size, run_id in stats[:limit]:
        info = ks.status(run_id)
        runs.append({"run_id": run_id, "mtime": mtime, "size": size,
                     "killed": info is not None, "kill": info})
    return runs


# -- HTTP -----------------------------------------------------------------

class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets another process bind the same port; use
    # SO_EXCLUSIVEADDRUSE there instead.
    allow_reuse_address = os.name != "nt"

    def __init__(self, trace_dir: str | os.PathLike[str] = "traces",
                 kill_dir: str | os.PathLike[str] | None = None, port: int = DEFAULT_PORT,
                 killswitch: FileKillSwitch | None = None,
                 replay: ReplayStore | None = None) -> None:
        self.trace_dir = Path(trace_dir)
        self.replay = replay
        self.origins = OriginCache()
        # Replay mode never creates a kill switch, so nothing can write a flag.
        self.killswitch: FileKillSwitch | None = (
            None if replay is not None else killswitch or FileKillSwitch(kill_dir))
        super().__init__((HOST, port), DashboardHandler)

    def server_bind(self) -> None:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
        # Skip HTTPServer.server_bind: its getfqdn() can stall for seconds on Windows.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), int(port)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}/"

    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "agentware-dashboard"
    sys_version = ""
    timeout = 5          # a client that announces a body and never sends it can't pin a thread
    _body_read = False

    def log_message(self, format: str, *args: Any) -> None:  # keep the demo terminal clean
        pass

    # -- responses --

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: Any) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._discard_body()
        self._json(status, {"error": message})

    def _discard_body(self) -> None:
        """Read and drop an unread request body (at most ``MAX_BODY`` bytes).

        Closing with the body still unread makes Windows abort the client's
        send, so the client never sees our error response.
        """
        if self._body_read:
            return
        self._body_read = True
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (ValueError, AttributeError):
            return
        remaining = min(length, MAX_BODY)
        try:
            while remaining > 0:
                chunk = self.rfile.read(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    # -- checks --

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").strip().lower() in self.server.allowed_hosts()

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in {
                f"http://{h}" for h in self.server.allowed_hosts()}:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site is None or site in ("same-origin", "none")

    # -- routes --

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad Host header")
        url = urlsplit(self.path)
        if url.path in STATIC_FILES:
            name, ctype = STATIC_FILES[url.path]
            try:
                body = (STATIC_DIR / name).read_bytes()
            except OSError:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "missing static file")
            return self._send(HTTPStatus.OK, body, ctype)
        if url.path == "/api/runs":
            replay, ks = self.server.replay, self.server.killswitch
            if replay is not None or ks is None:
                return self._json(HTTPStatus.OK, {
                    "mode": "replay", "replay_of": replay.source_name if replay else "",
                    "runs": replay.list_runs() if replay else [], "all_killed": None,
                })
            return self._json(HTTPStatus.OK, {
                "mode": "live", "replay_of": None,
                "runs": list_runs(self.server.trace_dir, ks),
                "all_killed": ks.status(ALL),
            })
        if url.path == "/api/events":
            return self._events(parse_qs(url.query))
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    do_HEAD = do_GET

    def _events(self, query: dict[str, list[str]]) -> None:
        run = (query.get("run") or [""])[0]
        if not run or safe_run_id(run) != run or run in (".", ".."):
            return self._error(HTTPStatus.BAD_REQUEST, "bad run id")
        try:
            offset = int((query.get("offset") or ["0"])[0])
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "bad offset")
        replay, ks = self.server.replay, self.server.killswitch
        if replay is not None or ks is None:
            got = replay.poll(run, offset) if replay else None
            if got is None:
                return self._error(HTTPStatus.NOT_FOUND, "no such run")
            start = 0 if got["reset"] else offset
            lines_all = replay.runs[run].lines
            html = self._render(run, start, got["offset"], got["lines"], lambda: lines_all[:start])
            return self._json(HTTPStatus.OK, {
                "html": html, "offset": got["offset"], "reset": got["reset"],
                "count": len(got["lines"]), "more": got["more"], "done": got["done"],
                "kill": None})
        root = self.server.trace_dir.resolve()
        path = (root / f"{run}.jsonl").resolve()
        if path.parent != root:
            return self._error(HTTPStatus.BAD_REQUEST, "bad run id")
        if not path.is_file():
            return self._error(HTTPStatus.NOT_FOUND, "no such run")
        try:
            lines, new_offset, reset = read_new_lines(path, offset)
        except OSError as exc:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"read failed: {exc.__class__.__name__}")
        start = 0 if reset else offset
        try:
            html = self._render(run, start, new_offset, lines, lambda: read_prefix(path, start))
        except OSError as exc:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"read failed: {exc.__class__.__name__}")
        self._json(HTTPStatus.OK, {"html": html, "offset": new_offset,
                                   "reset": reset, "count": len(lines),
                                   "more": False, "kill": ks.status(run)})

    def _render(self, run: str, start: int, end: int, lines: list[str],
                prefix: Callable[[], Iterable[str]]) -> str:
        """Rows for ``lines`` (from ``start`` to ``end``), with call/result pairing carried across polls."""
        tracker = self.server.origins.get(run, start, prefix)
        html = render_lines(lines, tracker)
        self.server.origins.put(run, end, tracker)
        return html

    def do_POST(self) -> None:
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad Host header")
        if not self._same_origin():
            return self._error(HTTPStatus.FORBIDDEN, "cross-origin request refused")
        if urlsplit(self.path).path != "/api/kill":
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        ks = self.server.killswitch
        if self.server.replay is not None or ks is None:
            return self._error(HTTPStatus.FORBIDDEN, "replay mode: kill is disabled")
        ctype =(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send application/json")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "bad Content-Length")
        if length <= 0 or length > MAX_BODY:
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE if length > MAX_BODY
                               else HTTPStatus.BAD_REQUEST, "bad body size")
        self._body_read = True
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._error(HTTPStatus.BAD_REQUEST, "body is not JSON")
        if not isinstance(data, dict):
            return self._error(HTTPStatus.BAD_REQUEST, "body must be an object")
        run_id = data.get("run_id", ALL)
        reason = data.get("reason") or "Kill button on the dashboard"
        if not isinstance(run_id, str) or not run_id or len(run_id) > 128 or not isinstance(reason, str):
            return self._error(HTTPStatus.BAD_REQUEST, "bad run_id or reason")
        try:
            path = ks.kill(run_id, reason=reason, by="dashboard")
        except OSError as exc:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"kill failed: {exc.__class__.__name__}")
        self._json(HTTPStatus.OK, {"ok": True, "run_id": run_id, "flag": path.name})


def make_server(trace_dir: str | os.PathLike[str] = "traces",
                kill_dir: str | os.PathLike[str] | None = None,
                port: int = DEFAULT_PORT, replay: ReplayStore | None = None) -> DashboardServer:
    """A dashboard server bound to 127.0.0.1:``port`` (0 picks a free port).

    With ``replay`` it serves that store and never creates a kill switch.
    """
    return DashboardServer(trace_dir, kill_dir, port, replay=replay)


def _speed(value: str) -> float:
    try:
        speed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not 0 <= speed < float("inf"):
        raise argparse.ArgumentTypeError("must be >= 0 (0 shows everything at once)")
    return speed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.dashboard", allow_abbrev=False,
        description="Live trace dashboard with a Kill button, or a replay of a finished run "
                    "(127.0.0.1 only).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--traces", help="live: trace directory (default: traces)")
    parser.add_argument("--kill-dir", help="live: flag directory (default: $AGW_KILL_DIR or .agw-kill)")
    parser.add_argument("--trace", metavar="PATH",
                        help="replay a .jsonl trace or a downloaded artifact .zip (no Kill buttons)")
    parser.add_argument("--replay-speed", type=_speed, metavar="N",
                        help="replay: real gaps divided by N, each capped at 2 s "
                             "(default 1; 0 shows all at once)")
    args = parser.parse_args(argv)

    replay = None
    if args.trace is not None:
        if args.traces is not None or args.kill_dir is not None:
            parser.error("--trace (replay) can't be combined with --traces or --kill-dir")
        name = Path(args.trace).name
        try:
            runs = load_trace(args.trace)
        except ReplayError as exc:
            print(f"[dashboard] cannot replay {name}: {exc}", file=sys.stderr)
            return 2
        replay = ReplayStore(runs, name, 1.0 if args.replay_speed is None else args.replay_speed)
    elif args.replay_speed is not None:
        parser.error("--replay-speed needs --trace")
    try:
        server = make_server(args.traces or "traces", args.kill_dir, args.port, replay=replay)
    except OSError as exc:
        print(f"[dashboard] cannot listen on {HOST}:{args.port}: {exc}", file=sys.stderr)
        return 1
    if replay is not None:
        print(f"[dashboard] {server.url}  REPLAY of {replay.source_name}  "
              f"runs={len(replay.runs)}  speed={replay.speed:g}")
    else:
        assert server.killswitch is not None
        print(f"[dashboard] {server.url}  traces={server.trace_dir}  kill_dir={server.killswitch.kill_dir}")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
