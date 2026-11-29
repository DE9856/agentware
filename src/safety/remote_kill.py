"""Remote kill: stop a GitHub Actions run from the PR page, by adding a label.

The dashboard's Kill button only works on the machine running the agent. In Actions,
the run is on GitHub's machine, and cancelling the workflow needs repo access and the
Actions page. This lets anyone who can label the PR (write or triage access; PR text
can't add labels) stop the run in one action, from a browser or phone:

    add the label  agentware:stop  to the PR

``FileKillSwitch(remote=GitHubLabelProbe(...))`` asks the probe on every kill check.
The probe asks GitHub at most once every ``interval`` seconds, so the kill lands within
about ``interval`` seconds, even mid-call (src/main.py's CancellableTool checks every
0.2 s). Once seen, the label latches: the run stays killed. The label also stays on
the PR, so a new push can't restart the agent there until a human removes it.

The probe never raises. If GitHub can't be reached it reports "not killed" (the flag
file, the dashboard and signals still work) and counts the error.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

DEFAULT_LABEL = "agentware:stop"
LABEL_ENV = "AGENTWARE_STOP_LABEL"
API = "https://api.github.com"


class GitHubLabelProbe:
    """``probe()`` returns kill info once ``label`` is on the PR, else None."""

    def __init__(self, repo: str, pr_number: int, token: str, *, label: str = DEFAULT_LABEL,
                 interval: float = 3.0, session: Any = None, clock: Callable[[], float] = time.monotonic,
                 api: str = API, timeout: float = 5.0) -> None:
        if session is None:
            import requests
            session = requests.Session()
        self.repo, self.pr_number, self.label = repo, int(pr_number), label
        self.interval, self.timeout, self.api = interval, timeout, api.rstrip("/")
        self._session, self._clock = session, clock
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agentware-pr-agent"}
        self._lock = threading.Lock()
        self._last: float | None = None
        self._hit: dict[str, str] | None = None
        self.checks = self.errors = 0

    def __call__(self) -> dict[str, str] | None:
        with self._lock:
            if self._hit is not None:
                return dict(self._hit)
            now = self._clock()
            if self._last is not None and now - self._last < self.interval:
                return None
            self._last = now
            self.checks += 1
            labels = self._labels()
            if labels is None or self.label not in labels:
                return None
            self._hit = {"source": "github_label", "by": self._who_added(),
                         "reason": f"label '{self.label}' added to PR #{self.pr_number}"}
            return dict(self._hit)

    def _get(self, path: str, **params: Any) -> Any:
        r = self._session.get(f"{self.api}/repos/{self.repo}{path}", headers=self._headers,
                              params=params or None, timeout=self.timeout)
        if getattr(r, "status_code", 0) != 200:
            raise RuntimeError(f"HTTP {getattr(r, 'status_code', '?')}")
        return r.json()

    def _labels(self) -> set[str] | None:
        try:
            pr = self._get(f"/pulls/{self.pr_number}")
            return {str(l.get("name")) for l in pr.get("labels", []) if isinstance(l, dict)}
        except Exception:
            self.errors += 1
            return None

    def _who_added(self) -> str:
        """Best effort: the login that added the label, from the PR's events."""
        try:
            events = self._get(f"/issues/{self.pr_number}/events", per_page=100)
            for e in reversed(events if isinstance(events, list) else []):
                if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == self.label:
                    login = (e.get("actor") or {}).get("login")
                    if login:
                        return f"github:@{str(login)[:39]}"
        except Exception:
            pass
        return "github label"
