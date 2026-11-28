"""Dashboard replay mode: ``python -m src.dashboard --trace PATH``.

No real sleeps: replay timing runs on a fake clock.
"""
import http.client
import io
import json
import os
import struct
import threading
import zipfile

import pytest

from src.dashboard import server as server_mod
from src.dashboard.replay import (
    MAX_GAP, ReplayError, ReplayStore, _read_capped, build_run, load_trace, schedule,
    unsafe_member_name,
)
from src.dashboard.server import HOST, SECURITY_HEADERS, main, make_server

RAW_TAG = "<script>alert(1)</script>"


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def ts(sec):
    """Timestamp ``sec`` seconds after 10:00:00 (milliseconds kept)."""
    whole, ms = int(sec), round((sec - int(sec)) * 1000)
    return f"2026-11-29T10:{whole // 60:02d}:{whole % 60:02d}.{ms:03d}Z"


def ev(sec, type="tool_call", **payload):
    return {"ts": ts(sec), "type": type, "run_id": "r", "payload": payload or {"name": f"t{sec}"}}


def jsonl(events):
    return "".join(json.dumps(e) + "\n" for e in events)


def make_zip(path, members, compression=zipfile.ZIP_DEFLATED):
    with zipfile.ZipFile(path, "w", compression) as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return path


def tree(root):
    out = set()
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            out.add(os.path.relpath(os.path.join(dirpath, n), root))
    return out


# --- loading -------------------------------------------------------------------

def test_jsonl_loads_one_run_in_timestamp_order(tmp_path):
    p = tmp_path / "run-42.jsonl"
    lines = [json.dumps(ev(5, name="late")), json.dumps(ev(1, name="early")),
             "not json at all", "", json.dumps(ev(3, name="mid"))]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    [run] = load_trace(p)
    assert run.run_id == "run-42"
    order = [json.loads(l)["payload"]["name"] if l.startswith("{") else l for l in run.lines]
    # The corrupt line takes the time of the line before it in the file ("early", 1 s).
    assert order == ["early", "not json at all", "mid", "late"]
    assert run.times == sorted(run.times)


def test_missing_or_bad_ts_keeps_file_position():
    data = "\n".join([json.dumps(ev(1, name="a")), json.dumps({"type": "decide", "payload": {}}),
                      json.dumps({"ts": "yesterday", "type": "decide", "payload": {}}),
                      json.dumps(ev(2, name="b"))]).encode()
    run = build_run("r", data)
    assert [json.loads(l).get("payload", {}).get("name") for l in run.lines] == ["a", None, None, "b"]
    assert run.times[0] == run.times[1] == run.times[2] < run.times[3]


def test_nested_ts_in_payload_is_not_used():
    data = (json.dumps({"type": "tool_result", "payload": {"ts": ts(0)}, "ts": ts(9)}) + "\n"
            + json.dumps(ev(5))).encode()
    run = build_run("r", data)
    assert json.loads(run.lines[0])["ts"] == ts(5)


def test_oversized_line_becomes_placeholder():
    data = (json.dumps(ev(1, blob="x" * 300_000)) + "\n" + json.dumps(ev(2))).encode()
    run = build_run("r", data)
    assert run.lines[0].startswith("[trace line of") and "too large" in run.lines[0]
    assert len(run.lines) == 2


def test_zip_with_several_runs(tmp_path):
    z = make_zip(tmp_path / "agentware-traces-123.zip", {
        "run-a.jsonl": jsonl([ev(0), ev(1)]),
        "traces/run-b.jsonl": jsonl([ev(0)]),
        "other/run-b.jsonl": jsonl([ev(2)]),
        "README.txt": "not a trace",
        "dir/": "",
    })
    runs = load_trace(z)
    assert sorted(r.run_id for r in runs) == ["run-a", "run-b", "run-b-2"]
    assert not (tmp_path / "traces").exists() and not (tmp_path / "run-a.jsonl").exists()


def test_zip_detected_without_zip_suffix(tmp_path):
    z = make_zip(tmp_path / "download", {"r1.jsonl": jsonl([ev(0)])})
    assert [r.run_id for r in load_trace(z)] == ["r1"]


def test_zip_member_names_are_sanitised(tmp_path):
    z = make_zip(tmp_path / "t.zip", {f"{RAW_TAG}.jsonl": jsonl([ev(0)])})
    [run] = load_trace(z)
    assert "<" not in run.run_id and "/" not in run.run_id


@pytest.mark.parametrize("name", ["../evil.jsonl", "a/../../evil.jsonl", "/abs.jsonl",
                                  "C:/win.jsonl", "a\\..\\b.jsonl", "\\\\server\\x.jsonl",
                                  "../not-even-a-trace.txt"])
def test_zip_traversal_rejects_whole_archive(tmp_path, name):
    z = make_zip(tmp_path / "evil.zip", {"good.jsonl": jsonl([ev(0)]), name: jsonl([ev(1)])})
    with zipfile.ZipFile(z) as zf:
        assert any(unsafe_member_name(i.filename) for i in zf.infolist())   # still unsafe when stored
    with pytest.raises(ReplayError, match="unsafe member"):
        load_trace(z)


@pytest.mark.parametrize("name,unsafe", [("run.jsonl", False), ("a/b/run.jsonl", False),
                                         ("..x.jsonl", False), ("a..b/c.jsonl", False),
                                         ("..", True), ("a/..", True), ("D:x.jsonl", True)])
def test_unsafe_member_name(name, unsafe):
    assert unsafe_member_name(name) is unsafe


def test_zip_without_traces_rejected(tmp_path):
    with pytest.raises(ReplayError, match="no .jsonl"):
        load_trace(make_zip(tmp_path / "t.zip", {"notes.txt": "hi"}))


def test_bad_zip_and_missing_file(tmp_path):
    bad = tmp_path / "broken.zip"
    bad.write_bytes(b"PK\x03\x04 not really a zip")
    with pytest.raises(ReplayError):
        load_trace(bad)
    with pytest.raises(ReplayError, match="no such file"):
        load_trace(tmp_path / "missing.jsonl")
    with pytest.raises(ReplayError, match="no such file"):
        load_trace(tmp_path)          # a directory


def test_size_cap_single_jsonl(tmp_path):
    p = tmp_path / "big.jsonl"
    p.write_text(jsonl([ev(i) for i in range(50)]), encoding="utf-8")
    with pytest.raises(ReplayError, match="size cap"):
        load_trace(p, max_bytes=1000)
    assert load_trace(p, max_bytes=p.stat().st_size)


def test_size_cap_sum_of_zip_members(tmp_path):
    # Each member is under the cap and compresses tiny; together they are over it.
    text = jsonl([ev(i) for i in range(10)])
    z = make_zip(tmp_path / "t.zip", {f"r{i}.jsonl": text for i in range(5)})
    assert z.stat().st_size < 4 * len(text)
    with pytest.raises(ReplayError, match="size cap"):
        load_trace(z, max_bytes=3 * len(text))


def test_size_cap_on_zip_file_itself(tmp_path):
    z = make_zip(tmp_path / "t.zip", {"r.jsonl": jsonl([ev(i) for i in range(100)])},
                 compression=zipfile.ZIP_STORED)
    with pytest.raises(ReplayError, match="size cap"):
        load_trace(z, max_bytes=z.stat().st_size - 1)


def test_zip_bomb_stops_at_cap(tmp_path):
    z = make_zip(tmp_path / "bomb.zip", {"r.jsonl": "\n" * 5_000_000})
    assert z.stat().st_size < 50_000
    with pytest.raises(ReplayError, match="size cap"):
        load_trace(z, max_bytes=1_000_000)


def test_lying_header_size_still_refused(tmp_path):
    body = jsonl([ev(i) for i in range(40)]).encode()
    z = make_zip(tmp_path / "liar.zip", {"r.jsonl": body}, compression=zipfile.ZIP_STORED)
    raw = bytearray(z.read_bytes())
    loc, cen = raw.find(b"PK\x03\x04"), raw.find(b"PK\x01\x02")
    struct.pack_into("<I", raw, loc + 22, 10)      # local header: uncompressed size
    struct.pack_into("<I", raw, cen + 24, 10)      # central directory: uncompressed size
    z.write_bytes(bytes(raw))
    with pytest.raises(ReplayError):
        load_trace(z, max_bytes=len(body) - 1)


def test_read_capped_counts_real_bytes():
    with pytest.raises(ReplayError, match="size cap"):
        _read_capped(io.BytesIO(b"x" * 200_000), 100_000, "member")
    assert _read_capped(io.BytesIO(b"x" * 1000), 1000, "member") == b"x" * 1000


# --- timing --------------------------------------------------------------------

T0 = 1_800_000_000.0


def test_schedule_divides_gaps_and_caps_each_at_2s():
    times = [T0, T0 + 0.5, T0 + 10, T0 + 10.1, T0 + 10.1]
    assert schedule(times, 1.0) == pytest.approx([0, 0.5, 2.5, 2.6, 2.6])
    assert schedule(times, 2.0) == pytest.approx([0, 0.25, 2.25, 2.3, 2.3])
    assert schedule(times, 0.25) == pytest.approx([0, 2.0, 4.0, 4.4, 4.4])
    assert MAX_GAP == 2.0


def test_schedule_speed_zero_shows_all_at_once():
    assert schedule([T0, T0 + 100, T0 + 900], 0) == [0.0, 0.0, 0.0]
    assert schedule([], 1.0) == []


def test_store_releases_events_on_the_fake_clock():
    run = build_run("r", jsonl([ev(0), ev(0.5), ev(10), ev(10.1)]).encode())
    clock = FakeClock()
    store = ReplayStore([run], "t.zip", speed=1.0, clock=clock)
    got = store.poll("r", 0)
    assert got["offset"] == 1 and len(got["lines"]) == 1 and not got["done"]
    clock.t += 0.4
    assert store.poll("r", 1)["offset"] == 1               # next one is due at 0.5 s
    clock.t += 0.1
    assert store.poll("r", 1)["offset"] == 2
    clock.t += 1.9                                         # 2.4 s: the 9.5 s gap is capped to 2 s
    assert store.poll("r", 2)["offset"] == 2
    clock.t += 0.1
    assert store.poll("r", 2)["offset"] == 3
    clock.t += 5
    got = store.poll("r", 3)
    assert got["offset"] == 4 and got["done"] and not got["more"]


def test_store_offset_zero_restarts_and_bad_offset_resets():
    run = build_run("r", jsonl([ev(0), ev(1)]).encode())
    clock = FakeClock()
    store = ReplayStore([run], "t.jsonl", speed=1.0, clock=clock)
    store.poll("r", 0)
    clock.t += 5
    assert store.poll("r", 1)["offset"] == 2
    assert store.poll("r", 0)["offset"] == 1               # replay from the start
    got = store.poll("r", 99)
    assert got["reset"] and got["offset"] == 1
    assert store.poll("nope", 0) is None


def test_store_speed_zero_and_response_byte_cap():
    run = build_run("r", jsonl([ev(i * 60, blob="y" * 1000) for i in range(30)]).encode())
    store = ReplayStore([run], "t", speed=0, clock=FakeClock())
    got = store.poll("r", 0, max_bytes=5000)
    assert 0 < got["offset"] < 30 and got["more"]
    while got["more"]:
        got = store.poll("r", got["offset"], max_bytes=5000)
    assert got["offset"] == 30 and got["done"]


def test_store_runs_listing_newest_first():
    a = build_run("a", jsonl([ev(0)]).encode())
    b = build_run("b", jsonl([ev(0), ev(30)]).encode())
    store = ReplayStore([a, b], "t.zip", clock=FakeClock())
    rows = store.list_runs()
    assert [r["run_id"] for r in rows] == ["b", "a"]
    assert all(r["killed"] is False and r["kill"] is None for r in rows)
    with pytest.raises(ValueError):
        ReplayStore([a], "t", speed=-1)


# --- HTTP ----------------------------------------------------------------------

def request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(HOST, server.port, timeout=5)
    h = {"Host": f"127.0.0.1:{server.port}"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = raw
    return r.status, dict(r.getheaders()), parsed


@pytest.fixture
def replay_dash(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGW_KILL_DIR", str(tmp_path / "kill-env"))
    z = make_zip(tmp_path / "agentware-traces-77.zip", {
        "run-1.jsonl": jsonl([
            ev(0, name="get_diff"),
            ev(1, type="tool_result", name="get_diff", ok=True, result=RAW_TAG),
            ev(2, type="guard_block", name="push_fix", reason=f"path: {RAW_TAG}"),
            ev(3, type="kill", source="signal", by="github-actions", reason="workflow cancelled"),
        ]),
        "run-2.jsonl": jsonl([ev(0)]),
    })
    clock = FakeClock()
    store = ReplayStore(load_trace(z), z.name, speed=1.0, clock=clock)
    before = tree(tmp_path)
    server = make_server(port=0, replay=store)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    server.clock = clock
    server.tree_before = before
    server.root = tmp_path
    yield server
    server.shutdown()
    server.server_close()


def test_replay_binds_loopback_and_has_no_killswitch(replay_dash):
    assert replay_dash.server_address[0] == "127.0.0.1"
    assert replay_dash.killswitch is None


def test_replay_runs_listing(replay_dash):
    status, headers, data = request(replay_dash, "GET", "/api/runs")
    assert status == 200
    assert data["mode"] == "replay" and data["replay_of"] == "agentware-traces-77.zip"
    assert sorted(r["run_id"] for r in data["runs"]) == ["run-1", "run-2"]
    assert data["all_killed"] is None and all(r["kill"] is None for r in data["runs"])
    for k, v in SECURITY_HEADERS.items():
        assert headers[k] == v


def test_replay_events_follow_the_clock_and_are_escaped(replay_dash):
    status, headers, data = request(replay_dash, "GET", "/api/events?run=run-1&offset=0")
    assert status == 200 and data["offset"] == 1 and data["kill"] is None
    assert headers["Content-Security-Policy"] == SECURITY_HEADERS["Content-Security-Policy"]
    replay_dash.clock.t += 2.0
    _, _, data = request(replay_dash, "GET", "/api/events?run=run-1&offset=1")
    assert data["offset"] == 3
    assert RAW_TAG not in data["html"] and "&lt;script&gt;" in data["html"]
    assert "blocked" in data["html"]
    replay_dash.clock.t += 1.0
    _, _, data = request(replay_dash, "GET", "/api/events?run=run-1&offset=3")
    assert data["offset"] == 4 and data["done"]
    assert 'class="ev type-kill killed"' in data["html"]       # kill rows still render red


@pytest.mark.parametrize("query,status", [("run=nope&offset=0", 404), ("run=../x&offset=0", 400),
                                          ("run=run-1&offset=x", 400), ("offset=0", 400)])
def test_replay_events_bad_requests(replay_dash, query, status):
    assert request(replay_dash, "GET", "/api/events?" + query)[0] == status


def test_replay_refuses_kill(replay_dash):
    status, headers, data = request(replay_dash, "POST", "/api/kill", body={"run_id": "run-1"})
    assert status == 403 and "replay" in data["error"]
    assert headers["Connection"] == "close"
    status, _, _ = request(replay_dash, "POST", "/api/kill", body={"run_id": "ALL"},
                           headers={"Origin": f"http://127.0.0.1:{replay_dash.port}"})
    assert status == 403


def test_replay_writes_nothing(replay_dash):
    request(replay_dash, "GET", "/")
    request(replay_dash, "GET", "/api/runs")
    replay_dash.clock.t += 10
    request(replay_dash, "GET", "/api/events?run=run-1&offset=0")
    request(replay_dash, "POST", "/api/kill", body={"run_id": "ALL", "reason": "x"})
    assert tree(replay_dash.root) == replay_dash.tree_before
    assert not (replay_dash.root / "kill-env").exists()
    assert not (replay_dash.root / ".agw-kill").exists()


def test_replay_page_and_security_headers_unchanged(replay_dash):
    for path in ("/", "/app.js", "/style.css"):
        status, headers, _ = request(replay_dash, "GET", path)
        assert status == 200
        for k, v in SECURITY_HEADERS.items():
            assert headers[k] == v
    status, _, _ = request(replay_dash, "GET", "/api/runs", headers={"Host": "evil.example"})
    assert status == 403


def test_page_hides_kill_controls_until_mode_is_known(replay_dash):
    _, _, html = request(replay_dash, "GET", "/")
    assert b'id="controls" hidden' in html
    _, _, js = request(replay_dash, "GET", "/app.js")
    assert b'"REPLAY of "' in js and b"innerHTML" not in js


# --- CLI -----------------------------------------------------------------------

def test_cli_replay_starts_without_kill_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGW_KILL_DIR", raising=False)
    trace = tmp_path / "run-9.jsonl"
    trace.write_text(jsonl([ev(0)]), encoding="utf-8")
    seen = {}

    def fake_serve(self, poll_interval=0.5):
        seen["replay"], seen["ks"] = self.replay, self.killswitch
        raise KeyboardInterrupt

    monkeypatch.setattr(server_mod.DashboardServer, "serve_forever", fake_serve)
    before = tree(tmp_path)
    assert main(["--port", "0", "--trace", str(trace), "--replay-speed", "0"]) == 0
    assert "REPLAY of run-9.jsonl" in capsys.readouterr().out
    assert seen["ks"] is None and seen["replay"].speed == 0
    assert tree(tmp_path) == before


def test_cli_bad_trace_fails_before_binding(tmp_path, monkeypatch, capsys):
    bad = make_zip(tmp_path / "evil.zip", {"../x.jsonl": jsonl([ev(0)])})

    def boom(*a, **k):
        raise AssertionError("must not bind for a bad trace")

    monkeypatch.setattr(server_mod, "make_server", boom)
    assert main(["--trace", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "cannot replay evil.zip" in err and "unsafe" in err
    assert main(["--trace", str(tmp_path / "missing.zip")]) == 2


@pytest.mark.parametrize("argv", [
    ["--trace", "t.jsonl", "--kill-dir", "k"],
    ["--trace", "t.jsonl", "--traces", "traces"],
    ["--replay-speed", "2"],
    ["--trace", "t.jsonl", "--replay-speed", "-1"],
    ["--trace", "t.jsonl", "--replay-speed", "nan"],
    ["--trace", "t.jsonl", "--replay-speed", "fast"],
    ["--tra", "t.jsonl"],
])
def test_cli_argument_errors(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


def test_replay_result_in_a_later_poll_inherits_origin(tmp_path):
    trace = tmp_path / "run-9.jsonl"
    trace.write_text(jsonl([
        ev(0, name="get_file", args={}, internal=True),
        ev(1, type="tool_result", name="get_file", ok=True),
    ]), encoding="utf-8")
    clock = FakeClock()
    store = ReplayStore(load_trace(trace), trace.name, speed=1.0, clock=clock)
    server = make_server(port=0, replay=store)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        _, _, data = request(server, "GET", "/api/events?run=run-9&offset=0")
        assert data["offset"] == 1 and "origin-agent" in data["html"]
        clock.t += 1.0
        _, _, data = request(server, "GET", "/api/events?run=run-9&offset=1")
        assert data["offset"] == 2 and "origin-agent" in data["html"] and "origin-llm" not in data["html"]
        # Another viewer joining at offset 1 (cache miss) gets the same answer.
        server.origins = server_mod.OriginCache()
        _, _, again = request(server, "GET", "/api/events?run=run-9&offset=1")
        assert again["html"] == data["html"]
    finally:
        server.shutdown()
        server.server_close()
