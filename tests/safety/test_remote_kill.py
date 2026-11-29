"""Remote kill: adding the stop label to the PR kills the run (src/safety/remote_kill.py)."""
import threading
import time

import pytest

from src.safety.killswitch import FileKillSwitch
from src.safety.remote_kill import DEFAULT_LABEL, GitHubLabelProbe


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


class FakeGitHub:
    """GET /pulls/<n> returns the PR's labels; GET /issues/<n>/events who added them."""

    def __init__(self, labels=(), status=200, actor="maintainer-1"):
        self.labels, self.status, self.actor, self.calls = list(labels), status, actor, []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(url)
        if isinstance(self.status, Exception):
            raise self.status
        if url.endswith("/events"):
            return Resp(200, [{"event": "labeled", "label": {"name": l}, "actor": {"login": self.actor}}
                              for l in self.labels])
        return Resp(self.status, {"labels": [{"name": l} for l in self.labels]})


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def probe(gh, clock=None, **kw):
    return GitHubLabelProbe("org/repo", 7, "tok", session=gh, clock=clock or Clock(), **kw)


def test_no_label_means_not_killed():
    assert probe(FakeGitHub(labels=["bug"]))() is None


def test_stop_label_kills_and_names_who_added_it():
    info = probe(FakeGitHub(labels=["bug", DEFAULT_LABEL]))()
    assert info["source"] == "github_label" and info["by"] == "github:@maintainer-1"
    assert DEFAULT_LABEL in info["reason"] and "#7" in info["reason"]


def test_custom_label():
    assert probe(FakeGitHub(labels=["halt"]), label="halt")() is not None
    assert probe(FakeGitHub(labels=[DEFAULT_LABEL]), label="halt")() is None


def test_asks_github_at_most_once_per_interval():
    gh, clock = FakeGitHub(), Clock()
    p = probe(gh, clock, interval=3.0)
    for _ in range(50):          # the kill switch is checked every 0.2 s mid-call
        p()
    assert len(gh.calls) == 1
    clock.t = 3.0
    p()
    assert len(gh.calls) == 2


def test_once_seen_the_kill_latches_without_more_requests():
    gh, clock = FakeGitHub(labels=[DEFAULT_LABEL]), Clock()
    p = probe(gh, clock)
    assert p()
    n = len(gh.calls)
    gh.labels = []                # removing the label doesn't revive a killed run
    clock.t = 100
    assert p() and len(gh.calls) == n


@pytest.mark.parametrize("status", [403, 404, 500, ConnectionError("down")])
def test_github_errors_never_raise_and_mean_not_killed(status):
    p = probe(FakeGitHub(labels=[DEFAULT_LABEL], status=status))
    assert p() is None and p.errors == 1


def test_who_added_falls_back_when_events_are_unreadable():
    class NoEvents(FakeGitHub):
        def get(self, url, **kw):
            if url.endswith("/events"):
                return Resp(403, {})
            return super().get(url, **kw)

    assert probe(NoEvents(labels=[DEFAULT_LABEL]))()["by"] == "github label"


class Tracer:
    def __init__(self):
        self.events = []

    def emit(self, run_id, type, payload):
        self.events.append((run_id, type, payload))


def test_file_kill_switch_uses_the_remote_and_traces_one_kill(tmp_path):
    tracer = Tracer()
    ks = FileKillSwitch(tmp_path / "k", tracer=tracer, remote=probe(FakeGitHub(labels=[DEFAULT_LABEL])))
    assert ks.is_killed("r1") and ks.is_killed("r1")
    kills = [e for e in tracer.events if e[1] == "kill"]
    assert len(kills) == 1 and kills[0][2]["source"] == "github_label"
    assert kills[0][2]["by"] == "github:@maintainer-1"


def test_flag_files_still_win_and_a_broken_remote_is_ignored(tmp_path):
    def broken():
        raise RuntimeError("boom")

    ks = FileKillSwitch(tmp_path / "k", remote=broken)
    assert not ks.is_killed("r1")
    ks.kill("r1", reason="manual", by="cli")
    assert ks.is_killed("r1") and ks.status("r1")["source"] == "file"


def test_label_added_mid_run_cancels_a_running_call(tmp_path):
    """End to end: a slow run_tests is running when a maintainer adds the label."""
    from src import main as m
    from src.tools.base import BaseTool

    gh, clock = FakeGitHub(), Clock()
    ks = FileKillSwitch(tmp_path / "k", remote=probe(gh, clock, interval=0.0))
    stop = threading.Event()
    slow = BaseTool("run_tests", "slow", {"type": "object", "properties": {}, "additionalProperties": False},
                    "read", lambda a: stop.wait(10), cancel=stop.set)

    def add_label():
        gh.labels.append(DEFAULT_LABEL)

    threading.Timer(0.3, add_label).start()
    start = time.monotonic()
    res = m.CancellableTool(slow, ks, "r1", poll=0.05).run({})
    assert res.error.startswith("killed") and time.monotonic() - start < 2 and stop.is_set()


def test_main_turns_the_remote_kill_on_only_for_real_runs(tmp_path, monkeypatch):
    from src import main as m
    from src.contracts import PREvent

    ev = PREvent(repo="org/repo", pr_number=7, head_branch="f", base_branch="main", head_sha="a" * 40)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    kill, note = m.resolve_kill(None, tmp_path / "k", event=ev, real=True)
    assert "agentware:stop" in note and kill.remote is not None
    kill, note = m.resolve_kill(None, tmp_path / "k", event=ev, real=False)
    assert "label" not in note and kill.remote is None
    monkeypatch.delenv("GITHUB_TOKEN")
    kill, _ = m.resolve_kill(None, tmp_path / "k", event=ev, real=True)
    assert kill.remote is None
