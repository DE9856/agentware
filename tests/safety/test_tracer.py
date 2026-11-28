"""Tests for the JSONL Tracer."""
import json
import threading

from src.contracts import Tracer, ToolCall, ToolResult
from src.safety.tracer import JsonlTracer, read_trace, safe_run_id, utc_now

GH = "gh" + "p_" + "A1b2C3d4" * 5
FIXED_TS = "2026-11-29T10:00:00.000Z"


def make(tmp_path, **kw):
    kw.setdefault("environ", {})
    return JsonlTracer(tmp_path / "traces", clock=lambda: FIXED_TS, **kw)


def lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def test_satisfies_contract_protocol(tmp_path):
    t: Tracer = make(tmp_path)  # static shape check; runtime check below
    assert callable(t.emit)


def test_writes_contract_format(tmp_path):
    t = make(tmp_path)
    t.emit("r_123", "tool_call", {"name": "get_pr_diff", "args": {}})
    path = tmp_path / "traces" / "r_123.jsonl"
    assert path.exists()  # trace dir is created on demand
    assert json.loads(lines(path)[0]) == {
        "run_id": "r_123", "ts": FIXED_TS, "type": "tool_call",
        "payload": {"name": "get_pr_diff", "args": {}},
    }


def test_appends_one_line_per_event_in_order(tmp_path):
    t = make(tmp_path)
    for i, typ in enumerate(["observe", "decide", "tool_call", "tool_result", "done"]):
        t.emit("r_1", typ, {"i": i})
    events = read_trace(t.path_for("r_1"))
    assert [e["type"] for e in events] == ["observe", "decide", "tool_call", "tool_result", "done"]
    assert [e["payload"]["i"] for e in events] == [0, 1, 2, 3, 4]


def test_runs_go_to_separate_files(tmp_path):
    t = make(tmp_path)
    t.emit("r_a", "observe", {})
    t.emit("r_b", "observe", {})
    assert len(lines(t.path_for("r_a"))) == 1
    assert len(lines(t.path_for("r_b"))) == 1


def test_secrets_never_reach_disk(tmp_path):
    known = "plain-looking-value-123"
    t = make(tmp_path, environ={"GITHUB_TOKEN": known})
    call = ToolCall(run_id="r_s", name="post_review_comment",
                    args={"path": "a.py", "line": 1, "body": f"use {GH} or {known}"})
    t.emit("r_s", "tool_call", {"call": call, "token": "whatever",
                                "result": ToolResult(ok=True, data={"echo": GH})})
    raw = t.path_for("r_s").read_text(encoding="utf-8")
    assert GH not in raw and known not in raw and "whatever" not in raw
    ev = json.loads(raw)
    assert ev["payload"]["call"]["args"]["body"] == \
        "use [REDACTED:github_token] or [REDACTED:known_secret]"
    assert ev["payload"]["token"] == "[REDACTED:key]"
    assert ev["payload"]["result"]["data"]["echo"] == "[REDACTED:github_token]"


def test_extra_secrets(tmp_path):
    t = make(tmp_path, extra_secrets=["run-specific-secret-xyz"])
    t.emit("r_x", "observe", {"diff": "+ value = run-specific-secret-xyz"})
    assert "run-specific-secret-xyz" not in t.path_for("r_x").read_text(encoding="utf-8")


def test_reads_real_env_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "env-secret-value-789")
    t = JsonlTracer(tmp_path)
    t.emit("r_env", "error", {"msg": "bad key env-secret-value-789"})
    assert "env-secret-value-789" not in t.path_for("r_env").read_text(encoding="utf-8")


def test_long_strings_truncated(tmp_path):
    t = make(tmp_path, max_str=100)
    t.emit("r_big", "observe", {"diff": "x" * 1000, "nested": ["y" * 150]})
    ev = read_trace(t.path_for("r_big"))[0]
    assert ev["payload"]["diff"] == "x" * 100 + "...[TRUNCATED 900 chars]"
    assert ev["payload"]["nested"][0].startswith("y" * 100 + "...[TRUNCATED")


def test_run_id_cannot_escape_trace_dir(tmp_path):
    t = make(tmp_path)
    for bad in ["../../evil", "..", "a/b\\c", "", "con:x", "\x00null"]:
        path = t.path_for(bad)
        assert path.parent == tmp_path / "traces"
        assert ".." not in path.name.replace(".jsonl", "")
        t.emit(bad, "observe", {})
        assert path.exists()
    assert not (tmp_path / "evil.jsonl").exists()
    assert safe_run_id("") == "unknown"
    assert safe_run_id("..") not in ("", ".", "..")
    assert safe_run_id("r_20261129-abc.1") == "r_20261129-abc.1"  # normal ids unchanged


def test_unknown_type_is_written_but_flagged(tmp_path):
    t = make(tmp_path)
    t.emit("r_u", "weird", {})
    t.emit("r_u", "guard_block", {"reason": "push to master"})
    a, b = read_trace(t.path_for("r_u"))
    assert a["unknown_type"] is True
    assert "unknown_type" not in b


def test_bad_payloads_do_not_raise(tmp_path):
    t = make(tmp_path)
    t.emit("r_p", "observe", None)
    t.emit("r_p", "observe", "just a string")
    t.emit("r_p", "observe", {"obj": object(), "set": {1}})
    a, b, c = read_trace(t.path_for("r_p"))
    assert a["payload"] == {} and b["payload"] == {"value": "just a string"}
    assert c["payload"]["set"] == [1] and "object" in c["payload"]["obj"]


def test_write_failure_never_raises_and_is_redacted(tmp_path, capsys):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file, not a directory")
    t = JsonlTracer(blocker, environ={}, clock=lambda: FIXED_TS)
    t.emit(f"r_{GH}", "error", {"x": 1})  # mkdir fails: must not raise
    err = capsys.readouterr().err
    assert "[tracer] failed" in err
    assert GH not in err


def test_concurrent_emits_produce_whole_lines(tmp_path):
    t = make(tmp_path)

    def worker(n):
        for i in range(50):
            t.emit("r_c", "tool_result", {"worker": n, "i": i, "pad": "z" * 500})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    raw = lines(t.path_for("r_c"))
    assert len(raw) == 400
    for line in raw:
        json.loads(line)  # every line is a complete JSON object


def test_read_trace_skips_corrupt_lines(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"type": "observe"}\n\nnot json\n{"type": "done"}\n', encoding="utf-8")
    assert [e["type"] for e in read_trace(p)] == ["observe", "done"]


def test_utc_now_format():
    ts = utc_now()
    assert len(ts) == len("2026-11-29T10:00:00.000Z") and ts.endswith("Z") and ts[10] == "T"


def test_internal_flag_written_unchanged(tmp_path):
    # A traces calls the agent makes itself with "internal": true.
    t = make(tmp_path)
    call_payload = {"name": "get_file", "args": {"path": "app.py"}, "internal": True}
    result_payload = {"name": "get_file", "ok": True, "data": "x = 1", "internal": True}
    t.emit("r_int", "tool_call", call_payload)
    t.emit("r_int", "tool_result", result_payload)
    t.emit("r_int", "tool_call", {"name": "get_pr_diff", "args": {}})
    path = tmp_path / "traces" / "r_int.jsonl"
    raw = lines(path)
    assert '"internal": true' in raw[0] and '"internal": true' in raw[1]
    events = read_trace(path)
    assert events[0]["payload"] == call_payload and events[0]["payload"]["internal"] is True
    assert events[1]["payload"] == result_payload and events[1]["payload"]["internal"] is True
    assert "internal" not in events[2]["payload"]
    assert all("unknown_type" not in e for e in events)
