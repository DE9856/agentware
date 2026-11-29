"""Tests for the live trace dashboard (C step 4): rendering, tailing, HTTP server, Kill."""
import http.client
import json
import re
import socket
import threading

import pytest

from src.dashboard import render
from src.dashboard.render import block_rule, is_internal, render_event, render_lines
from src.dashboard.server import (
    HOST, SECURITY_HEADERS, DashboardServer, make_server, read_new_lines,
)
from src.safety.killswitch import FileKillSwitch
from src.safety.tracer import JsonlTracer

XSS = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "</div><svg onload=alert(1)>",
    "'><iframe src=javascript:alert(1)>",
]
RAW_TAG = re.compile(r"<\s*(script|img|svg|iframe)", re.I)


def ev(type="tool_call", payload=None, **extra):
    return {"run_id": "r1", "ts": "2026-11-29T10:00:00.123Z", "type": type,
            "payload": {} if payload is None else payload, **extra}


def classes(html):
    return re.match(r'<div class="([^"]*)"', html).group(1).split()


# --- escaping ---------------------------------------------------------------

@pytest.mark.parametrize("bad", XSS)
@pytest.mark.parametrize("make", [
    lambda b: ev("tool_call", {"name": b, "args": {"path": b}}),
    lambda b: ev("tool_result", {"name": "get_file", "ok": True, "data": b}),
    lambda b: ev("guard_block", {"name": b, "reason": "leak: " + b}),
    lambda b: ev("kill", {"source": b, "by": b, "reason": b, "signal": b}),
    lambda b: ev(b, {"x": b}, unknown_type=True),
    lambda b: {"run_id": b, "ts": b, "type": "decide", "payload": b},
    lambda b: ev("decide", {b: b, "long": b * 200}),
])
def test_untrusted_values_are_escaped(bad, make):
    out = render_event(make(bad))
    assert not RAW_TAG.search(out)
    assert out.count("<div") == out.count("</div>")
    assert out.count('"') % 2 == 0 and "'" not in out   # no stray quote can open an attribute


@pytest.mark.parametrize("bad", XSS)
def test_corrupt_lines_are_escaped(bad):
    out = render_lines([bad, json.dumps([bad]), json.dumps(bad)])
    assert not RAW_TAG.search(out)
    assert out.count('class="ev corrupt"') == 3


def test_attribute_breakout_is_escaped():
    out = render_event(ev("tool_call", {"name": 'x" onmouseover="alert(1)'}))
    assert 'onmouseover="' not in out and "&quot;" in out


def test_class_names_never_come_from_trace_data():
    out = render_event(ev('evil" onclick="x', {"internal": True}))
    assert classes(out) == ["ev", "type-other"]
    allowed = {"ev", "internal", "origin-agent", "origin-llm", "blocked", "killed", "failed",
               "corrupt", "type-other"} | {f"type-{t}" for t in render.EVENT_TYPES}
    for t in list(render.EVENT_TYPES) + ["nope"]:
        for p in ({}, {"internal": True}, {"ok": False}, {"reason": "x: y"}):
            assert set(classes(render_event(ev(t, p)))) <= allowed


def test_long_payload_is_folded_and_clipped():
    out = render_event(ev("tool_result", {"name": "get_pr_diff", "data": "x" * 100_000}))
    assert "<details>" in out and "more chars]" in out
    assert len(out) < 60_000


# --- internal vs LLM -------------------------------------------------------

@pytest.mark.parametrize("payload, expected", [
    ({"name": "get_file", "internal": True}, True),
    ({"name": "get_file", "internal": "true"}, True),
    ({"name": "get_file", "args": {"internal": True}}, True),
    ({"name": "get_file", "internal": False}, False),
    ({"name": "get_file", "internal": "no"}, False),
    ({"name": "get_file", "internal": ["x"]}, False),
    ({"name": "get_file"}, False),
    ({"name": "get_file", "args": "not a dict"}, False),
])
def test_is_internal(payload, expected):
    assert is_internal(ev("tool_call", payload)) is expected


def test_internal_payload_not_a_dict():
    assert is_internal({"type": "tool_call", "payload": "x"}) is False
    assert is_internal({"type": "tool_call"}) is False


def test_internal_rows_are_tagged_agent_and_greyed():
    out = render_event(ev("tool_call", {"name": "get_ci_log", "internal": True}))
    assert {"internal", "origin-agent"} <= set(classes(out))
    assert ">AGENT<" in out and ">LLM<" not in out


def test_llm_rows_are_tagged_llm():
    for t in ("tool_call", "tool_result"):
        out = render_event(ev(t, {"name": "post_line_comment"}))
        assert "origin-llm" in classes(out) and "internal" not in classes(out)
        assert ">LLM<" in out and ">AGENT<" not in out


def test_non_tool_events_have_no_origin_tag():
    for t in ("observe", "decide", "done", "error", "kill"):
        out = render_event(ev(t, {"internal": True}))
        assert ">LLM<" not in out and ">AGENT<" not in out


def test_internal_flag_shown_on_results_and_blocks():
    res = render_event(ev("tool_result", {"name": "get_file", "ok": True, "internal": True}))
    blk = render_event(ev("guard_block", {"name": "post_summary", "reason": "write_cap: x",
                                          "internal": True}))
    assert "internal" in classes(res) and "internal" in classes(blk) and "blocked" in classes(blk)


# --- guard blocks and kills ------------------------------------------------

@pytest.mark.parametrize("reason, rule", [
    ("leak: outgoing body contains a GitHub token", "leak"),
    ("write_cap: 3 write calls already used this run", "write_cap"),
    ("killed: run was killed (source=file, by=dashboard)", "killed"),
    ("link_host: evil.example is not allowed", "link_host"),
    ("path_denied: .env", "path_denied"),
    ("  canary: AGW-CANARY- marker in outgoing text", "canary"),
    ("guard_error: KeyError while checking the call", "guard_error"),
    ("<b>x</b>: y", "unknown"),
    ("Leak: capitalised is not a rule", "unknown"),
    ("no colon here", "unknown"),
    ("", "unknown"),
])
def test_block_rule(reason, rule):
    assert block_rule(ev("guard_block", {"reason": reason})) == rule


def test_block_rule_fallback_keys_and_missing_reason():
    assert block_rule(ev("guard_block", {"error": "fix_size: 40 lines"})) == "fix_size"
    assert block_rule(ev("guard_block", {"message": "path: absolute"})) == "path"
    assert block_rule(ev("guard_block", {})) == "unknown"
    assert block_rule({"type": "guard_block", "payload": None}) == "unknown"


def test_guard_block_row_shows_rule_and_reason():
    out = render_event(ev("guard_block", {"name": "push_fix",
                                          "reason": "write_cap: 3 write calls already used"}))
    assert "blocked" in classes(out)
    assert ">BLOCKED write_cap<" in out
    assert "write_cap: 3 write calls already used" in out and ">push_fix<" in out


def test_guard_block_tool_name_from_nested_call():
    out = render_event(ev("guard_block", {"call": {"name": "push_fix", "args": {}},
                                          "reason": "leak: x"}))
    assert ">push_fix<" in out and ">BLOCKED leak<" in out


def test_kill_row():
    out = render_event(ev("kill", {"source": "signal", "by": "signal", "reason": "SIGINT",
                                   "signal": "SIGINT"}))
    assert "killed" in classes(out) and ">KILLED<" in out
    assert "source=signal" in out and "signal=SIGINT" in out


def test_decide_row_carries_token_total_for_live_cost():
    out = render_event(ev("decide", {"step": 2, "tokens": 6492, "tool_calls": ["get_file"]}))
    assert re.match(r'<div class="[^"]*" data-tokens="6492">', out)


@pytest.mark.parametrize("tokens", ['1" onmouseover="x', -5, True, 1.5, None, "12"])
def test_token_attribute_only_for_real_counts(tokens):
    assert "data-tokens" not in render_event(ev("decide", {"tokens": tokens}))


def test_token_attribute_only_on_decide_rows():
    assert "data-tokens" not in render_event(ev("tool_call", {"name": "x", "tokens": 5}))


def test_page_shows_token_counter():
    from pathlib import Path
    page = (Path(render.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="n-tokens"' in page


def test_unknown_type_marked_not_dropped():
    out = render_event(ev("weird", {"x": 1}, unknown_type=True))
    assert "type-other" in classes(out) and "badge unknown" in out and "weird" in out


def test_tool_result_ok_and_failed():
    assert "badge ok" in render_event(ev("tool_result", {"name": "run_tests", "ok": True}))
    out = render_event(ev("tool_result", {"name": "run_tests", "ok": False, "error": "boom"}))
    assert "failed" in classes(out) and "badge fail" in out


def test_render_lines_skips_blank_lines():
    lines = [json.dumps(ev()), "", "   ", json.dumps(ev("done"))]
    assert render_lines(lines).count('<div class="ev ') == 2


def test_renders_real_tracer_output(tmp_path):
    tracer = JsonlTracer(tmp_path, environ={})
    tracer.emit("r1", "tool_call", {"name": "get_file", "args": {"path": "a.py"}, "internal": True})
    tracer.emit("r1", "guard_block", {"name": "push_fix", "reason": "leak: token in body"})
    lines, _, _ = read_new_lines(tracer.path_for("r1"), 0)
    out = render_lines(lines)
    assert ">AGENT<" in out and ">BLOCKED leak<" in out


# --- tailing ---------------------------------------------------------------

def test_tail_progress_and_partial_line(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_bytes(b'{"a":1}\n{"b":2}\n{"c":')
    lines, off, reset = read_new_lines(p, 0)
    assert lines == ['{"a":1}', '{"b":2}'] and off == 16 and not reset
    assert read_new_lines(p, off) == ([], off, False)        # half a line: wait
    with open(p, "ab") as f:
        f.write(b'3}\n')
    lines, off2, _ = read_new_lines(p, off)
    assert lines == ['{"c":3}'] and off2 == p.stat().st_size


def test_tail_reset_when_file_shrinks(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_bytes(b'{"a":1}\n')
    lines, off, reset = read_new_lines(p, 999)
    assert reset and lines == ['{"a":1}'] and off == 8
    _, _, reset = read_new_lines(p, -5)
    assert reset


def test_tail_respects_max_bytes(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_bytes(b"".join(b'{"i":%d}\n' % i for i in range(100)))
    lines, off, _ = read_new_lines(p, 0, max_bytes=50)
    assert 0 < len(lines) < 100 and off <= 50
    total = list(lines)
    while off < p.stat().st_size:
        more, off, _ = read_new_lines(p, off, max_bytes=50)
        total += more
    assert [json.loads(x)["i"] for x in total] == list(range(100))


def test_tail_skips_oversized_line(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_bytes(b'{"big":"' + b"x" * 500 + b'"}\n{"ok":1}\n')
    lines, off, _ = read_new_lines(p, 0, max_bytes=100)
    assert len(lines) == 1 and "skipped" in lines[0]
    lines, _, _ = read_new_lines(p, off, max_bytes=100)
    assert lines == ['{"ok":1}']


def test_tail_oversized_line_still_being_written(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_bytes(b"x" * 500)
    assert read_new_lines(p, 0, max_bytes=100) == ([], 0, False)


def test_tail_invalid_utf8_does_not_crash(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_bytes(b'\xff\xfe<script>\n')
    lines, _, _ = read_new_lines(p, 0)
    assert not RAW_TAG.search(render_lines(lines))


# --- HTTP server -------------------------------------------------------------

@pytest.fixture
def dash(tmp_path):
    traces = tmp_path / "traces"
    traces.mkdir()
    server = make_server(traces, tmp_path / "kill", port=0)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield server
    server.shutdown()
    server.server_close()


def request(server, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection(HOST, server.port, timeout=5)
    h = {"Host": f"127.0.0.1:{server.port}" if host is None else host}
    h.update(headers or {})
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=data, headers=h)
    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
        pass  # the server may answer and close before taking the whole body: still read the reply
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = raw
    return r.status, dict(r.getheaders()), parsed


def write_trace(server, run_id, events):
    path = server.trace_dir / f"{run_id}.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    return path


def test_binds_loopback_only(dash):
    assert HOST == "127.0.0.1"
    assert dash.server_address[0] == "127.0.0.1"
    assert dash.url.startswith("http://127.0.0.1:")


def test_no_way_to_choose_another_host():
    import inspect
    from src.dashboard import server as srv
    assert "host" not in inspect.signature(make_server).parameters
    assert "host" not in inspect.signature(DashboardServer.__init__).parameters
    assert "0.0.0.0" not in inspect.getsource(srv).replace("never 0.0.0.0", "")
    with pytest.raises(SystemExit):
        srv.main(["--host", "0.0.0.0"])


@pytest.mark.parametrize("path, ctype", [
    ("/", "text/html"), ("/app.js", "text/javascript"), ("/style.css", "text/css"),
])
def test_static_files_with_security_headers(dash, path, ctype):
    status, headers, body = request(dash, "GET", path)
    assert status == 200 and headers["Content-Type"].startswith(ctype)
    for k, v in SECURITY_HEADERS.items():
        assert headers[k] == v
    csp = headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp


def test_page_has_no_inline_script(dash):
    _, _, body = request(dash, "GET", "/")
    page = body.decode()
    assert re.findall(r"<script[^>]*>", page) == ['<script src="/app.js" defer>']
    assert not re.search(r"\son[a-z]+=", page)


def test_app_js_never_uses_innerhtml_for_server_values(dash):
    _, _, body = request(dash, "GET", "/app.js")
    js = body.decode()
    assert "innerHTML" not in js and "eval(" not in js and "confirm(" not in js
    assert js.count("insertAdjacentHTML") == 1 and 'insertAdjacentHTML("beforeend", data.html)' in js


def test_errors_have_security_headers_too(dash):
    status, headers, _ = request(dash, "GET", "/nope")
    assert status == 404 and headers["X-Content-Type-Options"] == "nosniff"


def test_runs_listing_and_kill_status(dash):
    write_trace(dash, "run-a", [ev()])
    write_trace(dash, "run-b", [ev()])
    (dash.trace_dir / "notes.txt").write_text("x")
    status, _, data = request(dash, "GET", "/api/runs")
    assert status == 200 and {r["run_id"] for r in data["runs"]} == {"run-a", "run-b"}
    assert all(r["killed"] is False for r in data["runs"]) and data["all_killed"] is None
    dash.killswitch.kill("run-a", reason="test", by="test")
    _, _, data = request(dash, "GET", "/api/runs")
    killed = {r["run_id"]: r["killed"] for r in data["runs"]}
    assert killed == {"run-a": True, "run-b": False}


def test_new_trace_file_listed_first_on_next_request(dash):
    import os
    old = write_trace(dash, "run-old", [ev()])
    os.utime(old, (1_700_000_000, 1_700_000_000))
    _, _, data = request(dash, "GET", "/api/runs")
    assert [r["run_id"] for r in data["runs"]] == ["run-old"] and data["mode"] == "live"
    write_trace(dash, "run-new", [ev()])
    _, _, data = request(dash, "GET", "/api/runs")
    assert [r["run_id"] for r in data["runs"]] == ["run-new", "run-old"]


def test_page_follows_new_runs_within_one_poll(dash):
    # The page lists runs and fetches rows in one tick every 1 s, and switches
    # to a run id it hasn't seen before while "follow" is checked.
    _, _, body = request(dash, "GET", "/app.js")
    js = body.decode()
    assert "setInterval(tick, 1000)" in js and "setInterval(refreshRuns" not in js
    assert "await refreshRuns(); await poll();" in js
    assert '!state.seen.has(id)' in js and '$("follow").checked' in js


def test_events_endpoint_tails_and_renders(dash):
    write_trace(dash, "r1", [ev("tool_call", {"name": "get_file", "internal": True}),
                             ev("guard_block", {"name": "push_fix", "reason": "write_cap: 3 used"})])
    status, headers, data = request(dash, "GET", "/api/events?run=r1&offset=0")
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    assert data["count"] == 2 and not data["reset"] and data["kill"] is None
    assert ">AGENT<" in data["html"] and ">BLOCKED write_cap<" in data["html"]
    off = data["offset"]
    _, _, data = request(dash, "GET", f"/api/events?run=r1&offset={off}")
    assert data["count"] == 0 and data["html"] == "" and data["offset"] == off
    write_trace(dash, "r1", [ev("done", {"summary": XSS[0]})])
    _, _, data = request(dash, "GET", f"/api/events?run=r1&offset={off}")
    assert data["count"] == 1 and not RAW_TAG.search(data["html"]) and "&lt;script&gt;" in data["html"]


@pytest.mark.parametrize("query, status", [
    ("run=../secret", 400), ("run=..%2Fsecret", 400), ("run=a/b", 400), ("run=..", 400),
    ("run=", 400), ("", 400), ("run=C:%5Cx", 400), ("run=r1&offset=abc", 400),
    ("run=missing", 404),
])
def test_events_rejects_bad_run_ids(dash, query, status):
    write_trace(dash, "r1", [ev()])
    (dash.trace_dir.parent / "secret.jsonl").write_text('{"type":"leak"}\n')
    code, _, data = request(dash, "GET", f"/api/events?{query}")
    assert code == status and "error" in data


def test_kill_post_writes_flag_seen_by_agent_switch(dash, tmp_path):
    write_trace(dash, "r1", [ev()])
    agent_side = FileKillSwitch(tmp_path / "kill", environ={})
    assert not agent_side.is_killed("r1")
    status, _, data = request(dash, "POST", "/api/kill", {"run_id": "r1", "reason": "on camera"})
    assert status == 200 and data == {"ok": True, "run_id": "r1", "flag": "r1.kill"}
    assert agent_side.is_killed("r1")
    info = agent_side.status("r1")
    assert info["by"] == "dashboard" and info["reason"] == "on camera" and info["source"] == "file"
    _, _, data = request(dash, "GET", "/api/events?run=r1&offset=0")
    assert data["kill"]["by"] == "dashboard"


def test_kill_all_and_default_reason(dash, tmp_path):
    status, _, data = request(dash, "POST", "/api/kill", {"run_id": "ALL"})
    assert status == 200 and data["flag"] == "ALL.kill"
    agent_side = FileKillSwitch(tmp_path / "kill", environ={})
    assert agent_side.is_killed("any-run")
    assert agent_side.status("any-run")["reason"] == "Kill button on the dashboard"
    _, _, runs = request(dash, "GET", "/api/runs")
    assert runs["all_killed"]["by"] == "dashboard"


def test_kill_redacts_secret_in_reason(dash, tmp_path):
    token = "gh" + "p_" + "A1b2C3d4" * 5
    request(dash, "POST", "/api/kill", {"run_id": "r1", "reason": "leaked " + token})
    raw = (tmp_path / "kill" / "r1.kill").read_text()
    assert token not in raw


def test_kill_run_id_traversal_stays_in_kill_dir(dash, tmp_path):
    status, _, data = request(dash, "POST", "/api/kill", {"run_id": "../../evil"})
    assert status == 200 and "/" not in data["flag"] and "\\" not in data["flag"]
    assert [p.parent for p in (tmp_path / "kill").glob("*.kill")] == [tmp_path / "kill"]
    assert not list(tmp_path.glob("*.kill"))


@pytest.mark.parametrize("host", ["evil.example", f"evil.example:8765", "127.0.0.1:1", ""])
def test_bad_host_header_refused(dash, host):
    if host == "127.0.0.1:1":
        host = f"127.0.0.1:{dash.port + 1}"
    for method, path, body in (("GET", "/api/runs", None), ("GET", "/", None),
                               ("POST", "/api/kill", {"run_id": "r1"})):
        status, _, _ = request(dash, method, path, body, host=host)
        assert status == 403
    assert not dash.killswitch.flags()


def raw_exchange(server, head, body_parts, pause=0.3):
    """Send ``head``, then each body part after ``pause``; return (early bytes, full reply)."""
    s = socket.create_connection((HOST, server.port), timeout=5)
    try:
        s.sendall(head)
        s.settimeout(pause)
        try:
            early = s.recv(65536)
        except socket.timeout:
            early = b""
        s.settimeout(5)
        for part in body_parts:
            s.sendall(part)
        reply = early
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            reply += chunk
        return early, reply
    finally:
        s.close()


def test_error_waits_for_body_and_closes(dash):
    head = (b"POST /api/kill HTTP/1.1\r\nHost: evil.example\r\n"
            b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n")
    early, reply = raw_exchange(dash, head, [b"x" * 100])
    assert early == b""                          # no reply until the body was read
    assert reply.startswith(b"HTTP/1.0 403") and b"\r\nConnection: close\r\n" in reply
    assert not dash.killswitch.flags()


def test_oversized_body_drained_only_up_to_limit(dash):
    head = (b"POST /api/kill HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
            b"Content-Type: application/json\r\nContent-Length: 1000000\r\n\r\n" % dash.port)
    early, reply = raw_exchange(dash, head, [b"x" * 4096])
    assert early == b"" and reply.startswith(b"HTTP/1.0 413")


@pytest.mark.parametrize("method, path, body, host", [
    ("GET", "/api/runs", None, None),
    ("GET", "/nope", None, None),
    ("POST", "/api/kill", {"run_id": "r1"}, "evil.example"),
])
def test_every_response_says_connection_close(dash, method, path, body, host):
    _, headers, _ = request(dash, method, path, body, host=host)
    assert headers["Connection"] == "close"


def test_localhost_host_header_allowed(dash):
    status, _, _ = request(dash, "GET", "/api/runs", host=f"localhost:{dash.port}")
    assert status == 200


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"},
    {"Origin": "null"},
    {"Origin": "http://127.0.0.1:1"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_cross_origin_kill_refused(dash, headers):
    status, _, _ = request(dash, "POST", "/api/kill", {"run_id": "r1"}, headers=headers)
    assert status == 403 and not dash.killswitch.flags()


def test_same_origin_kill_allowed(dash):
    h = {"Origin": f"http://127.0.0.1:{dash.port}", "Sec-Fetch-Site": "same-origin"}
    status, _, _ = request(dash, "POST", "/api/kill", {"run_id": "r1"}, headers=h)
    assert status == 200 and dash.killswitch.flags() == ["r1"]


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded",
                                   "multipart/form-data; boundary=x"])
def test_kill_requires_json_content_type(dash, ctype):
    status, _, _ = request(dash, "POST", "/api/kill", {"run_id": "r1"}, headers={"Content-Type": ctype})
    assert status == 415 and not dash.killswitch.flags()


@pytest.mark.parametrize("body, status", [
    (b"not json", 400),
    (b"[1,2]", 400),
    (json.dumps({"run_id": 5}).encode(), 400),
    (json.dumps({"run_id": "x" * 200}).encode(), 400),
    (json.dumps({"run_id": "r1", "reason": {"a": 1}}).encode(), 400),
    (json.dumps({"run_id": "r1", "reason": "x" * 5000}).encode(), 413),
])
def test_kill_bad_bodies(dash, body, status):
    code, _, _ = request(dash, "POST", "/api/kill", body)
    assert code == status and not dash.killswitch.flags()


def test_post_to_other_paths_404(dash):
    status, _, _ = request(dash, "POST", "/api/runs", {"run_id": "r1"})
    assert status == 404


def test_get_kill_does_nothing(dash):
    status, _, _ = request(dash, "GET", "/api/kill?run_id=r1")
    assert status == 404 and not dash.killswitch.flags()


def test_main_reports_port_in_use(tmp_path, capsys):
    server = make_server(tmp_path, tmp_path / "k", port=0)
    try:
        from src.dashboard.server import main
        assert main(["--port", str(server.port), "--traces", str(tmp_path)]) == 1
        assert "cannot listen" in capsys.readouterr().err
    finally:
        server.server_close()


# -- tool_result / guard_block inherit their call's origin ---------------------

def tags(html):
    """LLM/AGENT tag of each tool row, in order."""
    return [t.upper() for t in re.findall(r'class="tag (agent|llm)"', html)]


def lines(*events):
    return [json.dumps(e) for e in events]


def call(name, internal=None, **payload):
    p = {"name": name, "args": {}, **payload}
    if internal is not None:
        p["internal"] = internal
    return ev("tool_call", p)


def result(name, **payload):
    return ev("tool_result", {"name": name, "ok": True, **payload})


def test_result_of_internal_call_is_agent():
    out = render_lines(lines(call("get_file", True), result("get_file")))
    assert tags(out) == ["AGENT", "AGENT"]
    assert {"internal", "origin-agent"} <= set(classes(out.split("\n")[1]))


def test_result_of_normal_call_is_llm():
    out = render_lines(lines(call("get_file", False), result("get_file")))
    assert tags(out) == ["LLM", "LLM"]
    assert "origin-llm" in classes(out.split("\n")[1])


def test_interleaved_same_name_calls_pair_in_order():
    out = render_lines(lines(call("get_file", True), call("get_file", False),
                             result("get_file"), result("get_file")))
    assert tags(out) == ["AGENT", "LLM", "AGENT", "LLM"]
    out = render_lines(lines(call("get_file", False), call("get_file", True),
                             result("get_file"), result("get_file")))
    assert tags(out) == ["LLM", "AGENT", "LLM", "AGENT"]


def test_nested_calls_with_different_names_pair_by_name():
    # push_fix (LLM) runs the trivial-fix check, which calls get_file itself.
    out = render_lines(lines(call("push_fix", False), call("get_file", True),
                             result("get_file"), result("push_fix")))
    assert tags(out) == ["LLM", "AGENT", "AGENT", "LLM"]


@pytest.mark.parametrize("call_internal, own, expected", [(True, False, "LLM"), (False, True, "AGENT")])
def test_result_own_internal_wins_and_still_consumes_the_call(call_internal, own, expected):
    out = render_lines(lines(call("get_file", call_internal), result("get_file", internal=own),
                             call("get_file", False), result("get_file")))
    assert tags(out)[1] == expected and tags(out)[3] == "LLM"


def test_unpaired_result_is_llm_and_names_do_not_cross():
    out = render_lines(lines(result("get_file"), call("get_ci_log", True), result("get_pr_diff")))
    assert tags(out) == ["LLM", "AGENT", "LLM"]


def test_guard_block_consumes_its_call():
    # The LLM's post_summary is blocked, then the agent posts its own stop summary.
    out = render_lines(lines(call("post_summary", False),
                             ev("guard_block", {"name": "post_summary", "reason": "write_cap: x"}),
                             call("post_summary", True), result("post_summary")))
    assert tags(out) == ["LLM", "LLM", "AGENT", "AGENT"]


def test_guard_block_of_internal_call_is_agent():
    out = render_lines(lines(call("post_summary", True),
                             ev("guard_block", {"name": "post_summary", "reason": "leak: x"})))
    assert tags(out) == ["AGENT", "AGENT"]


def test_render_event_without_tracker_is_unchanged():
    assert tags(render_event(result("get_file"))) == ["LLM"]
    assert tags(render_event(result("get_file", internal=True))) == ["AGENT"]


def test_tracker_copy_is_independent():
    t = render.OriginTracker()
    t.feed(call("get_file", True))
    c = t.copy()
    assert c.origin(result("get_file")) is True
    assert t.origin(result("get_file")) is True     # the original still has its call
    assert c.origin(result("get_file")) is False


def test_corrupt_and_non_tool_lines_do_not_disturb_pairing():
    out = render_lines([json.dumps(call("get_file", True)), "{not json", json.dumps(ev("decide", {})),
                        json.dumps(result("get_file"))])
    assert tags(out) == ["AGENT", "AGENT"]


def test_live_result_in_a_later_poll_inherits_origin(dash):
    write_trace(dash, "r1", [call("get_file", True)])
    _, _, data = request(dash, "GET", "/api/events?run=r1&offset=0")
    assert tags(data["html"]) == ["AGENT"]
    off = data["offset"]
    write_trace(dash, "r1", [result("get_file")])
    _, _, data = request(dash, "GET", f"/api/events?run=r1&offset={off}")
    assert tags(data["html"]) == ["AGENT"]
    # Polling the same offset again (a second tab) gives the same answer.
    _, _, again = request(dash, "GET", f"/api/events?run=r1&offset={off}")
    assert again["html"] == data["html"]


def test_live_pairing_rebuilt_on_cache_miss(dash, tmp_path):
    write_trace(dash, "r1", [call("get_file", True), ev("decide", {"x": 1})])
    _, _, data = request(dash, "GET", "/api/events?run=r1&offset=0")
    off = data["offset"]
    write_trace(dash, "r1", [result("get_file")])
    fresh = make_server(dash.trace_dir, tmp_path / "kill", port=0)   # e.g. the dashboard restarted
    t = threading.Thread(target=fresh.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        _, _, data = request(fresh, "GET", f"/api/events?run=r1&offset={off}")
        assert tags(data["html"]) == ["AGENT"]
    finally:
        fresh.shutdown()
        fresh.server_close()


def test_live_pairing_is_per_run(dash):
    write_trace(dash, "ra", [call("get_file", True)])
    write_trace(dash, "rb", [result("get_file")])
    request(dash, "GET", "/api/events?run=ra&offset=0")
    _, _, data = request(dash, "GET", "/api/events?run=rb&offset=0")
    assert tags(data["html"]) == ["LLM"]


def test_live_reset_starts_pairing_fresh(dash):
    path = write_trace(dash, "r1", [call("get_file", True), call("get_file", True)])
    _, _, data = request(dash, "GET", "/api/events?run=r1&offset=0")
    path.write_text(json.dumps(result("get_file")) + "\n", encoding="utf-8")   # rewritten, shorter
    _, _, data = request(dash, "GET", f"/api/events?run=r1&offset={data['offset']}")
    assert data["reset"] and tags(data["html"]) == ["LLM"]


def test_read_prefix_matches_polls(tmp_path):
    from src.dashboard.server import read_prefix
    p = tmp_path / "t.jsonl"
    p.write_bytes(b"a\nbb\nccc\n")
    assert read_prefix(p, 5) == ["a", "bb"]
    assert read_prefix(p, 0) == []
