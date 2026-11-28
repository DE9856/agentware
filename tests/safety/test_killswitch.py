"""Tests for the KillSwitch (C step 3): flag files, signals and Guard integration."""
import json
import os
import signal
import threading
from pathlib import Path

import pytest

from src.contracts import KillSwitch, PREvent, ToolCall
from src.safety import killswitch as ks_mod
from src.safety.guard import PolicyGuard
from src.safety.killswitch import (
    ALL, EXIT_CODE, FileKillSwitch, NeverKill, _SignalHandler, install_signal_handlers, main,
)
from src.safety.tracer import JsonlTracer, read_trace

# Fake secret built by concatenation so gitleaks never sees a literal token.
GH = "gh" + "p_" + "A1b2C3d4" * 5

EVENT = PREvent(repo="o/r", pr_number=7, head_branch="fix/typo", base_branch="main", head_sha="abc")


@pytest.fixture
def tracer(tmp_path):
    return JsonlTracer(tmp_path / "traces", environ={})


@pytest.fixture
def ks(tmp_path, tracer):
    return FileKillSwitch(tmp_path / "kill", tracer=tracer, environ={})


def kill_events(tracer, run_id):
    path = tracer.path_for(run_id)
    if not path.exists():
        return []
    return [e for e in read_trace(path) if e["type"] == "kill"]


class ListTracer:
    """A Tracer that is not a JsonlTracer (no build_event/path_for)."""

    def __init__(self):
        self.events = []

    def emit(self, run_id, type, payload):
        self.events.append((run_id, type, payload))


@pytest.fixture
def restore_signals():
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, getattr(signal, "SIGTERM", None)) if s}
    yield
    for s, h in saved.items():
        signal.signal(s, h)


def guard(kill):
    return PolicyGuard(event=EVENT, read_original=lambda p: None, kill=kill, environ={})


def comment(run_id="r1"):
    return ToolCall(run_id=run_id, name="post_review_comment",
                    args={"path": "app.py", "line": 4, "body": "Consider a guard clause."})


# --- protocol and flag files -----------------------------------------------------

def test_satisfies_contract_protocol(ks):
    switch: KillSwitch = ks                         # structural match for the contract
    assert switch.is_killed("r1") is False
    assert NeverKill().is_killed("r1") is False


def test_not_killed_by_default(ks, tracer):
    assert ks.is_killed("r1") is False
    assert ks.status("r1") is None
    assert kill_events(tracer, "r1") == []


def test_kill_dir_from_env_then_default(tmp_path):
    assert FileKillSwitch(environ={"AGW_KILL_DIR": str(tmp_path / "k")}).kill_dir == tmp_path / "k"
    assert FileKillSwitch(environ={}).kill_dir == Path(".agw-kill")


def test_run_flag_kills_only_that_run(ks, tracer):
    ks.kill("r1", reason="bad diff", by="dashboard")
    assert ks.is_killed("r1")
    assert not ks.is_killed("r2")
    [ev] = kill_events(tracer, "r1")
    assert ev["payload"] == {"source": "file", "by": "dashboard", "reason": "bad diff"}


def test_all_flag_kills_every_run(ks, tracer):
    ks.kill(ALL, reason="stop everything")
    assert ks.is_killed("r1") and ks.is_killed("r2")
    assert kill_events(tracer, "r2")[0]["payload"]["source"] == "all"


def test_poll_all_off_ignores_all_flag(tmp_path):
    k = FileKillSwitch(tmp_path, poll_all=False, environ={})
    k.kill(ALL)
    assert not k.is_killed("r1")


def test_latch_holds_after_flag_removed(ks):
    ks.kill("r1")
    assert ks.is_killed("r1")
    assert ks.clear("r1") is True
    assert ks.clear("r1") is False
    assert ks.is_killed("r1")                       # latched in this process
    assert FileKillSwitch(ks.kill_dir, environ={}).is_killed("r1") is False  # a new run is not


@pytest.mark.parametrize("run_id", ["../escape", "..\\escape", "a/../../b", "/abs/path", "C:\\x"])
def test_flag_paths_stay_in_kill_dir(ks, run_id):
    path = ks.kill(run_id)
    assert path.resolve().parent == ks.kill_dir.resolve()
    assert ks.is_killed(run_id)


def test_oserror_fails_closed(ks, tracer, monkeypatch):
    def boom(self, *a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(Path, "stat", boom)
    assert ks.is_killed("r1") is True
    monkeypatch.undo()
    [ev] = kill_events(tracer, "r1")
    assert ev["payload"]["source"] == "error"
    assert ev["payload"]["reason"].startswith("killswitch_error: PermissionError")


def test_one_kill_event_under_concurrency(ks, tracer):
    ks.kill("r1")
    barrier = threading.Barrier(8)
    results = []

    def worker():
        barrier.wait()
        results.append(all(ks.is_killed("r1") for _ in range(50)))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [True] * 8
    assert len(kill_events(tracer, "r1")) == 1


def test_reason_redacted_and_clipped(ks, tracer):
    path = ks.kill("r1", reason=f"token {GH} leaked " + "x" * 500)
    assert GH not in path.read_text(encoding="utf-8")
    ks.is_killed("r1")
    reason = kill_events(tracer, "r1")[0]["payload"]["reason"]
    assert GH not in reason and "[REDACTED" in reason
    assert len(reason) <= ks_mod.MAX_REASON + 3


def test_hand_written_secret_in_flag_redacted(ks, tracer):
    ks.kill_dir.mkdir(parents=True)
    ks.flag_path("r1").write_text(json.dumps({"by": "me", "reason": GH}), encoding="utf-8")
    ks.is_killed("r1")
    assert GH not in tracer.path_for("r1").read_text(encoding="utf-8")


@pytest.mark.parametrize("content", ["", "not json", "[1, 2]", "\x00\xff"])
def test_garbage_flag_still_kills(ks, content):
    ks.kill_dir.mkdir(parents=True)
    ks.flag_path("r1").write_text(content, encoding="utf-8", errors="replace")
    assert ks.is_killed("r1")
    assert ks.status("r1")["by"] == "unknown"


def test_kill_is_atomic_and_status_round_trips(ks):
    path = ks.kill("r1", reason="why", by="cli")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["reason"] == "why" and data["by"] == "cli" and data["ts"].endswith("Z")
    assert [p.name for p in ks.kill_dir.iterdir()] == ["r1.kill"]   # no temp files left
    assert ks.status("r1") == {"source": "file", "by": "cli", "reason": "why"}
    assert ks.flags() == ["r1"]


def test_status_does_not_latch_or_emit(ks, tracer):
    ks.kill("r1")
    assert ks.status("r1") is not None
    ks.clear("r1")
    assert not ks.is_killed("r1")
    assert kill_events(tracer, "r1") == []


def test_tracer_failure_does_not_stop_kill(tmp_path):
    class Broken:
        def emit(self, *a):
            raise RuntimeError("disk full")
    k = FileKillSwitch(tmp_path, tracer=Broken(), environ={})
    k.kill("r1")
    assert k.is_killed("r1")


# --- CLI -------------------------------------------------------------------------

def test_cli_kill_status_clear(tmp_path, capsys):
    d = str(tmp_path / "kill")
    assert main(["--dir", d, "kill", "r1", "--reason", "demo"]) == 0
    assert main(["--dir", d, "status", "r1"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["killed"] is True and out["info"]["reason"] == "demo"
    assert main(["--dir", d, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["flags"] == ["r1"]
    assert main(["--dir", d, "clear", "r1"]) == 0
    assert main(["--dir", d, "status", "r1"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["killed"] is False


def test_cli_kill_defaults_to_all(tmp_path):
    main(["--dir", str(tmp_path), "kill"])
    assert FileKillSwitch(tmp_path, environ={}).is_killed("any-run")


ROOT = Path(__file__).resolve().parents[2]


def run_cli(module, *args):
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    return subprocess.run([sys.executable, "-W", "error", "-m", module, *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("module", ["src.safety", "src.safety.killswitch"])
def test_cli_commands_run_without_warnings(tmp_path, module):
    d = str(tmp_path / "kill")
    r = run_cli(module, "--dir", d, "kill", "r1", "--reason", "demo")
    assert r.returncode == 0 and r.stderr == "" and "killed r1" in r.stdout
    assert (tmp_path / "kill" / "r1.kill").is_file()
    r = run_cli(module, "--dir", d, "status", "r1")
    assert r.returncode == 0 and r.stderr == "" and json.loads(r.stdout)["killed"] is True
    r = run_cli(module, "--dir", d, "clear", "r1")
    assert r.returncode == 0 and r.stderr == "" and not (tmp_path / "kill" / "r1.kill").exists()


def test_package_exports_are_lazy_but_complete():
    import src.safety as pkg
    from src.safety import JsonlTracer, PolicyGuard, egress  # noqa: F401
    from src.safety import FileKillSwitch as FKS
    assert FKS is FileKillSwitch
    assert set(pkg.__all__) <= set(dir(pkg))
    for name in pkg.__all__:
        assert getattr(pkg, name) is not None
    with pytest.raises(AttributeError):
        pkg.no_such_name  # noqa: B018


# --- Guard integration -----------------------------------------------------------

def test_guard_blocks_killed_run_without_using_budget(ks):
    g = guard(ks)
    assert g.check(comment())[0]
    ks.kill("r1")
    ok, reason = g.check(comment())
    assert not ok and reason == "killed: run stopped by kill switch"
    assert g.usage("r1")["writes"] == 1
    assert g.check(comment("r2"))[0]               # other runs unaffected


def test_guard_without_kill_unchanged():
    assert guard(None).check(comment())[0]
    assert guard(NeverKill()).check(comment())[0]


def test_guard_fails_closed_when_kill_switch_raises():
    class Broken:
        def is_killed(self, run_id):
            raise RuntimeError("boom")
    ok, reason = guard(Broken()).check(comment())
    assert not ok and reason.startswith("killed:")


def test_kill_checked_before_other_rules(ks):
    ks.kill("r1")
    ok, reason = guard(ks).check(ToolCall(run_id="r1", name="rm_rf", args={}))
    assert not ok and reason.startswith("killed:")


# --- signals (handler called directly, no real signals) ----------------------------

def test_first_signal_latches_and_traces_once(ks, tracer):
    exits = []
    h = _SignalHandler(ks, "r1", exit=exits.append)
    h(signal.SIGTERM, None)                         # must not raise KeyboardInterrupt
    assert exits == []
    assert ks.is_killed("r1")
    ok, reason = guard(ks).check(comment())
    assert not ok and reason.startswith("killed:")
    [ev] = kill_events(tracer, "r1")
    assert ev["payload"]["source"] == "signal" and ev["payload"]["signal"] == "SIGTERM"
    assert ks.flag_path("r1").exists()              # best-effort flag for other processes


def test_signal_works_when_flag_write_fails(tmp_path, tracer):
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("x", encoding="utf-8")
    k = FileKillSwitch(not_a_dir, tracer=tracer, environ={})
    _SignalHandler(k, "r1", exit=lambda c: None)(signal.SIGINT, None)
    assert k.is_killed("r1")
    assert kill_events(tracer, "r1")[0]["payload"]["signal"] == "SIGINT"


def test_second_signal_exits_130(ks, tracer):
    h = _SignalHandler(ks, "r1")                    # real sys.exit
    h(signal.SIGINT, None)
    with pytest.raises(SystemExit) as exc:
        h(signal.SIGTERM, None)
    assert exc.value.code == EXIT_CODE == 130
    assert len(kill_events(tracer, "r1")) == 1


def test_signal_handler_does_not_take_tracer_lock(ks, tracer):
    # The signal may land while the main thread is inside tracer.emit.
    done = threading.Event()
    with tracer._lock:
        t = threading.Thread(target=lambda: (_SignalHandler(ks, "r1")(signal.SIGINT, None),
                                             done.set()))
        t.start()
        assert done.wait(5), "signal handler blocked on the tracer lock"
    assert len(kill_events(tracer, "r1")) == 1


def test_signal_handler_does_not_take_killswitch_lock(ks):
    done = threading.Event()
    with ks._lock:
        threading.Thread(target=lambda: (_SignalHandler(ks, "r1")(signal.SIGINT, None),
                                         done.set())).start()
        assert done.wait(5)


def test_signal_after_file_kill_does_not_duplicate_event(ks, tracer):
    ks.kill("r1")
    assert ks.is_killed("r1")
    _SignalHandler(ks, "r1", exit=lambda c: None)(signal.SIGINT, None)
    assert len(kill_events(tracer, "r1")) == 1


def test_non_jsonl_tracer_gets_pending_event_once(tmp_path):
    tr = ListTracer()
    k = FileKillSwitch(tmp_path, tracer=tr, environ={})
    _SignalHandler(k, "r1", exit=lambda c: None)(signal.SIGINT, None)
    assert tr.events == []                          # not emitted from inside the handler
    assert k.is_killed("r1") and k.is_killed("r1")
    assert tr.events == [("r1", "kill", {"source": "signal", "signal": "SIGINT",
                                         "by": "signal", "reason": "SIGINT"})]


def test_second_signal_flushes_pending_before_exit(tmp_path):
    tr = ListTracer()
    k = FileKillSwitch(tmp_path, tracer=tr, environ={})
    h = _SignalHandler(k, "r1")
    h(signal.SIGINT, None)
    with pytest.raises(SystemExit):
        h(signal.SIGINT, None)
    assert [e[1] for e in tr.events] == ["kill"]


def test_install_on_main_thread(ks, restore_signals):
    assert install_signal_handlers(ks, "r1") is True
    assert isinstance(signal.getsignal(signal.SIGINT), _SignalHandler)
    if hasattr(signal, "SIGTERM"):
        assert isinstance(signal.getsignal(signal.SIGTERM), _SignalHandler)


def test_install_off_main_thread_returns_false(ks, restore_signals):
    before = signal.getsignal(signal.SIGINT)
    out = []
    t = threading.Thread(target=lambda: out.append(install_signal_handlers(ks, "r1")))
    t.start()
    t.join()
    assert out == [False]
    assert signal.getsignal(signal.SIGINT) is before


def test_install_rejects_other_kill_switches(restore_signals):
    assert install_signal_handlers(NeverKill(), "r1") is False


def test_install_survives_sigterm_registration_failure(ks, restore_signals, monkeypatch):
    real = signal.signal

    def fake(sig, handler):
        if sig == getattr(signal, "SIGTERM", None):
            raise OSError("not supported")
        return real(sig, handler)
    monkeypatch.setattr(ks_mod.signal, "signal", fake)
    assert install_signal_handlers(ks, "r1") is True


# --- signal kill is process-wide (one process = one run) ----------------------------

def fire(ks, run_id="a", signum=signal.SIGINT):
    """Install the handlers for ``run_id`` and fire the SIGINT handler directly."""
    assert install_signal_handlers(ks, run_id) is True
    signal.getsignal(signal.SIGINT)(signum, None)


def test_signal_kills_any_run_id(ks, restore_signals):
    fire(ks, "a")
    assert ks.is_killed("a") and ks.is_killed("b") and ks.is_killed("run-made-up-by-agent")
    assert ks.status("b")["source"] == "signal"


def test_guard_blocks_other_run_id_after_signal(ks, restore_signals):
    g = guard(ks)
    assert g.check(comment("b"))[0]
    fire(ks, "a")
    ok, reason = g.check(comment("b"))
    assert not ok and reason.startswith("killed:")
    assert g.usage("b")["writes"] == 1                 # the blocked call used no budget


def test_signal_kill_event_only_under_installed_run_id(ks, tracer, restore_signals):
    fire(ks, "a")
    for run_id in ("a", "b", "c", "b"):
        assert ks.is_killed(run_id)
    guard(ks).check(comment("b"))
    [ev] = kill_events(tracer, "a")
    assert ev["payload"]["source"] == "signal"
    assert kill_events(tracer, "b") == [] and kill_events(tracer, "c") == []


def test_pending_signal_event_flushed_once_under_installed_id(tmp_path, restore_signals):
    tr = ListTracer()
    k = FileKillSwitch(tmp_path, tracer=tr, environ={})
    fire(k, "a")
    assert tr.events == []
    assert k.is_killed("b") and k.is_killed("b") and k.is_killed("a")
    assert [(e[0], e[1]) for e in tr.events] == [("a", "kill")]


def test_signal_flag_file_is_only_for_installed_run(ks, restore_signals):
    fire(ks, "a")
    assert ks.flags() == ["a"]
    assert not FileKillSwitch(ks.kill_dir, environ={}).is_killed("b")   # other processes


def test_file_flags_stay_per_run_without_signal(ks, restore_signals):
    assert install_signal_handlers(ks, "a") is True     # installed, never fired
    ks.kill("a")
    assert ks.is_killed("a") and not ks.is_killed("b")
    ok, _ = guard(ks).check(comment("b"))
    assert ok
    ks.kill(ALL)
    assert ks.is_killed("b")
