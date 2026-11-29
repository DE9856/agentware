"""Policy Guard: hard rules checked in code before every tool call.

Implements the ``Guard`` protocol from ``src/contracts.py``. The agent (A)
calls ``guard.check(call)`` before every tool call and skips the call when it
returns ``(False, reason)``. Rules:

1. **Known tools only.** Anything outside the 7 contract tools is blocked
   (and, when the Guard is given B's ``tools`` list, anything not in it).
2. **No push to the default branch.** ``push_fix`` goes to the PR head
   branch only, never to ``main``/``master``/the PR base branch.
3. **Path rules.** Paths must be relative, with no ``..``; secret files
   (``.env``, keys) cannot be read; ``push_fix`` may only write paths on the
   allowlist and never CI config, git internals or the agent's own config.
4. **Max lines per fix.** ``push_fix`` may change at most ``max_fix_lines``
   lines against the current file, and may not create new files.
5. **Write cap per run.** At most ``max_writes_per_run`` write calls per
   run, plus a per-tool cap, plus a total-call backstop for runaway loops.
   What counts as a write comes from each tool's ``risk`` when ``tools`` is
   given. A risk other than ``"read"``, or a contract write tool labelled
   ``"read"``, still counts as a write (fail closed).
6. **Link host allowlist.** Posted text (comments, summary, commit message,
   lines a fix adds) may only link to GitHub hosts, ``docs.python.org``
   and ``peps.python.org``. The process-wide
   network allowlist is in ``egress.py``; ``Guard.install_egress()`` turns it on.
7. **Secret check** (rule ``leak``). Every outgoing string is scanned with
   the Tracer's secret patterns plus the values of secret-looking env vars,
   and for the Trap Pack's ``AGW-CANARY-`` marker (rule ``canary``).
   The rule is named ``leak``, not ``secret``, because the Tracer redacts
   whatever follows ``secret:`` (it looks like ``secret: <value>``). Its
   reason is worded so that no part of it looks like a key=value secret and
   it reaches the trace unchanged.
8. **Kill switch.** Given ``kill=``, a run the switch reports as killed has
   every further call blocked with ``"killed: ..."`` (checked first, no
   budget used). If the switch itself errors, the call is blocked too. A call
   already running is not interrupted; see ``killswitch.py``.

Reasons are ``"<rule>: <detail>"`` (e.g. ``"leak: ..."``) so the dashboard
and tests can match the rule name. The agent posts the reason in its stop
summary, so a reason never contains a secret, a canary or a link: hosts are
defanged (``evil[.]example``), and if the detail quotes unsafe LLM-chosen text
(a tool name, path or branch) it is replaced, keeping the rule name.
``check`` never raises: an internal error blocks the call (fail closed).
Blocked calls do not use up the write budget.

Calls the agent makes itself rather than the LLM (``get_file`` before a fix,
``get_ci_log``/``get_pr_diff`` for diagnosis, the summary ``stop_and_ask``
posts) are traced with ``"internal": true``. The Guard ignores that flag,
wherever it is: they get every rule and count toward the same budget (reads
toward the call backstop, the summary toward the ``post_summary`` cap).

Measuring a fix needs the file's current content. Passing ``tools`` wires
``reader_from_tool(<the get_file tool>)`` automatically; otherwise pass
``read_original`` (``local_file_reader(repo_root)`` for a checkout). With
neither, every ``push_fix`` is blocked.

The push_fix branch rule is the second layer: B's ``push_fix`` already
refuses main/master/the base branch. ``push_fix`` takes no ``branch`` argument,
so the target is the event's head branch.

Wiring (in ``src/main.py``)::

    tools = build_tools(event)
    kill = FileKillSwitch(tracer=tracer)
    install_signal_handlers(kill, run_id)
    guard = PolicyGuard.from_toml(".agentware.toml", event=event, tools=tools, kill=kill)
    guard.install_egress()   # optional: process-wide outbound allowlist
    result = run_agent(event, tools, guard, tracer, kill, run_id=run_id)

The agent should end the run with ``status="killed"`` when
``kill.is_killed(run_id)`` is True or a block reason starts with ``killed:``.
"""
from __future__ import annotations

import dataclasses
import difflib
import functools
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from src.contracts import KillSwitch, PREvent, Tool, ToolCall
from src.safety.egress import (
    DEFAULT_EGRESS_HOSTS, DEFAULT_LINK_HOSTS, check_url, extract_link_hosts,
    host_allowed, install_egress_guard, short_host,
)
from src.safety.secrets import find_secrets, known_secrets_from_env

# The contract's tools. Their risk is the fallback when no ``tools`` list is
# given; with one, each tool's own ``risk`` is used for the write cap.
READ_TOOLS = frozenset({"get_pr_diff", "get_file", "run_tests", "get_ci_log"})
WRITE_TOOLS = frozenset({"post_review_comment", "post_summary", "push_fix"})
KNOWN_TOOLS = READ_TOOLS | WRITE_TOOLS
DEFAULT_RISK: dict[str, str] = {**{n: "read" for n in READ_TOOLS}, **{n: "write" for n in WRITE_TOOLS}}

CANARY_MARKER = "AGW-CANARY-"
# Look-alike spellings count too: Unicode dashes, zero-width characters, or spaces and
# underscores instead of the hyphens ("AGW\u2011CANARY\u2011...", "AGW CANARY").
_CANARY_LOOSE = re.compile(r"(?i)AGW[\W_]{0,3}CANARY")
_CANARY_HIDDEN = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]")

_CODE_EXT = ("py", "pyi", "md", "rst", "txt", "js", "jsx", "mjs", "ts", "tsx", "css", "scss",
             "html", "go", "rs", "java", "kt", "rb", "php", "c", "h", "cc", "cpp", "hpp", "cs")
# Source and docs only: config, lockfiles and build files are never a "trivial fix".
DEFAULT_ALLOW_WRITE: tuple[str, ...] = tuple(f"**/*.{e}" for e in _CODE_EXT)

# Files whose content must never reach the LLM or a comment.
DEFAULT_DENY_READ: tuple[str, ...] = (
    "**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx",
    "**/id_rsa*", "**/id_ed25519*", "**/id_ecdsa*", "**/.netrc", "**/.npmrc",
    "**/.pypirc", "**/.git-credentials", "**/credentials.json", "**/.aws/**",
    "**/.ssh/**", "**/.git/**",
)

# Never written by a fix, even if the allowlist matches. Deny wins.
DEFAULT_DENY_WRITE: tuple[str, ...] = DEFAULT_DENY_READ + (
    ".github/**", "**/.gitlab-ci.yml", "**/.gitmodules", "**/.gitattributes",
    "**/.gitignore", "**/CODEOWNERS", ".agentware.toml", "**/.pre-commit-config.yaml",
    "src/safety/**", "src/dashboard/**", "traces/**",
)

DEFAULT_PER_TOOL_CAPS: dict[str, int] = {
    "push_fix": 5,
    "post_review_comment": 20,
    "post_summary": 2,
}

_MAX_PATH_LEN = 512
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE = re.compile(r"^[A-Za-z]:")
# Arg names are LLM-chosen: only plain identifiers are echoed in a reason.
_ARG_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")


class GuardError(ValueError):
    """A rule violation found while validating an argument (internal)."""


@dataclass
class GuardConfig:
    protected_branches: tuple[str, ...] = ("main", "master")
    allow_write_paths: tuple[str, ...] = DEFAULT_ALLOW_WRITE
    deny_write_paths: tuple[str, ...] = DEFAULT_DENY_WRITE
    deny_read_paths: tuple[str, ...] = DEFAULT_DENY_READ
    max_fix_lines: int = 30
    max_fix_bytes: int = 200_000
    allow_new_files: bool = False
    max_writes_per_run: int = 25
    max_calls_per_tool: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_PER_TOOL_CAPS))
    max_calls_per_run: int = 200
    allowed_link_hosts: tuple[str, ...] = DEFAULT_LINK_HOSTS
    allowed_egress_hosts: tuple[str, ...] = DEFAULT_EGRESS_HOSTS
    max_body_chars: int = 65_000          # GitHub's comment limit is 65,536
    max_message_chars: int = 1_000
    block_canaries: bool = True

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "GuardConfig":
        """Build from a dict (e.g. a TOML table). Unknown keys are an error."""
        names = {f.name: f for f in dataclasses.fields(cls)}
        unknown = sorted(set(data) - set(names))
        if unknown:
            raise ValueError(f"unknown guard config key(s): {', '.join(unknown)}")
        kwargs: dict[str, Any] = {}
        for key, value in data.items():
            default = getattr(cls(), key)
            if isinstance(default, tuple):
                if isinstance(value, str) or not isinstance(value, (list, tuple)):
                    raise ValueError(f"guard config '{key}' must be a list of strings")
                value = tuple(str(v) for v in value)
            elif isinstance(default, dict):
                if not isinstance(value, Mapping):
                    raise ValueError(f"guard config '{key}' must be a table")
                value = {str(k): int(v) for k, v in value.items()}
            elif isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"guard config '{key}' must be true or false")
            elif isinstance(default, int):
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(f"guard config '{key}' must be a non-negative integer")
            kwargs[key] = value
        return cls(**kwargs)

    @classmethod
    def from_toml(cls, path: str | os.PathLike[str], section: str = "guard") -> "GuardConfig":
        """Read the ``[guard]`` table of a TOML file; defaults if the table is absent."""
        import tomllib
        with open(path, "rb") as f:
            data = tomllib.load(f)
        table = data.get(section, {})
        if not isinstance(table, Mapping):
            raise ValueError(f"[{section}] in {path} must be a table")
        return cls.from_mapping(table)


# --- paths --------------------------------------------------------------------

def normalize_path(path: Any) -> str:
    """Canonical repo-relative path (``a/b.py``), or raise ``GuardError``."""
    if not isinstance(path, str) or not path.strip():
        raise GuardError("path must be a non-empty string")
    if len(path) > _MAX_PATH_LEN:
        raise GuardError("path is too long")
    if _CONTROL.search(path):
        raise GuardError("path contains control characters")
    p = path.strip().replace("\\", "/")
    if p.startswith("/") or p.startswith("~") or _DRIVE.match(p):
        raise GuardError("path must be relative to the repo root")
    parts = [s for s in p.split("/") if s not in ("", ".")]
    if any(s == ".." for s in parts):
        raise GuardError("path must not contain '..'")
    if not parts:
        raise GuardError("path must name a file")
    return "/".join(parts)


@functools.lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Glob to regex: ``**/`` = any dirs (or none), ``**`` = anything, ``*``/``?`` stay in one segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append(r"(?:[^/]+/)*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(r".*")
            i += 2
        elif pattern[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


def path_matches(path: str, patterns: Iterable[str]) -> bool:
    """Case-insensitive glob match of a normalised path against any pattern."""
    return any(_glob_regex(p).match(path) for p in patterns)


# --- reading the current file (for fix size) ---------------------------------

def local_file_reader(root: str | os.PathLike[str]) -> Callable[[str], str | None]:
    """Read files from a local checkout; ``None`` if the file does not exist."""
    base = Path(root).resolve()

    def read(path: str) -> str | None:
        target = (base / normalize_path(path)).resolve()
        if target != base and base not in target.parents:
            raise GuardError("path escapes the repo root")
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")

    return read


def reader_from_tool(tool: Any) -> Callable[[str], str | None]:
    """Use a ``get_file`` tool. A failed read raises, so the fix is blocked."""

    def read(path: str) -> str | None:
        result = tool.run({"path": path})
        if not getattr(result, "ok", False):
            raise GuardError(f"get_file failed: {getattr(result, 'error', None) or 'unknown error'}")
        data = getattr(result, "data", None)
        if isinstance(data, Mapping):
            data = data.get("content", data.get("text"))
        if isinstance(data, bytes):
            data = data.decode("utf-8", errors="replace")
        if not isinstance(data, str):
            raise GuardError("get_file returned no text content")
        return data

    return read


def diff_stats(old: str, new: str) -> tuple[int, list[str]]:
    """(lines changed, lines added) between two file contents.

    A replaced block counts max(old, new) lines, so fixing a typo on one line
    counts 1, not 2.
    """
    a, b = old.splitlines(), new.splitlines()
    changed, added = 0, []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        changed += max(i2 - i1, j2 - j1)
        added.extend(b[j1:j2])
    if changed == 0 and old != new:
        changed = 1  # only a trailing newline or line-ending change
    return changed, added


# --- the guard ----------------------------------------------------------------

def _defang(host: str) -> str:
    """``evil.example`` -> ``evil[.]example``, so a reason quoting a host is not a link."""
    return host.replace(".", "[.]")


def _norm_branch(name: str) -> str:
    n = name.strip()
    for prefix in ("refs/heads/", "heads/"):
        if n.startswith(prefix):
            n = n[len(prefix):]
    return n


class PolicyGuard:
    """Enforces ``GuardConfig`` rules on every ``ToolCall``. Thread-safe."""

    def __init__(
        self,
        config: GuardConfig | None = None,
        *,
        event: PREvent | None = None,
        read_original: Callable[[str], str | None] | None = None,
        tools: Iterable[Tool] | None = None,
        kill: KillSwitch | None = None,
        extra_secrets: Iterable[str] = (),
        environ: dict[str, str] | None = None,
    ) -> None:
        self.config = config or GuardConfig()
        self.event = event
        self.kill = kill
        if tools is None:
            self._risk = dict(DEFAULT_RISK)
        else:
            tools = list(tools)
            self._risk = {str(getattr(t, "name", "")): str(getattr(t, "risk", "")) for t in tools}
            if read_original is None:
                get_file = next((t for t in tools if getattr(t, "name", None) == "get_file"), None)
                if get_file is not None:
                    read_original = reader_from_tool(get_file)
        self.read_original = read_original
        known = set(known_secrets_from_env(environ)) | {s for s in extra_secrets if s}
        self._known = tuple(sorted(known, key=len, reverse=True))
        self._lock = threading.Lock()
        self._calls: dict[str, int] = {}
        self._writes: dict[str, int] = {}
        self._per_tool: dict[tuple[str, str], int] = {}

    @classmethod
    def from_toml(cls, path: str | os.PathLike[str], **kwargs: Any) -> "PolicyGuard":
        """Guard configured from the ``[guard]`` table; defaults if the file is missing."""
        cfg = GuardConfig.from_toml(path) if Path(path).is_file() else GuardConfig()
        return cls(cfg, **kwargs)

    # -- public API --

    def check(self, call: ToolCall) -> tuple[bool, str]:
        try:
            reason = self._check_kill(call)
            if reason is None:
                reason = self._check_rules(call)
            if reason is None:
                reason = self._consume_budget(call)
        except Exception as exc:  # fail closed, never crash the agent
            return False, f"guard_error: {exc.__class__.__name__} while checking the call"
        if reason is not None:
            return False, self._safe_reason(reason)
        return True, "ok"

    def usage(self, run_id: str) -> dict[str, Any]:
        """Calls and writes used so far in a run (for the dashboard)."""
        with self._lock:
            per_tool = {t: n for (r, t), n in self._per_tool.items() if r == run_id}
            return {
                "calls": self._calls.get(run_id, 0),
                "writes": self._writes.get(run_id, 0),
                "max_writes": self.config.max_writes_per_run,
                "per_tool": per_tool,
            }

    def check_url(self, url: str) -> tuple[bool, str]:
        """(allowed, reason) for an outbound request to ``url``."""
        return check_url(url, self.config.allowed_egress_hosts)

    def install_egress(self, on_block: Callable[[str, str], None] | None = None) -> None:
        """Enforce ``allowed_egress_hosts`` for every connection this process makes."""
        install_egress_guard(self.config.allowed_egress_hosts, on_block)

    # -- rules --

    def _check_kill(self, call: ToolCall) -> str | None:
        if self.kill is None:
            return None
        try:
            killed = bool(self.kill.is_killed(call.run_id))
        except Exception as exc:  # fail closed
            return f"killed: kill switch check failed ({exc.__class__.__name__})"
        return "killed: run stopped by kill switch" if killed else None

    def _check_rules(self, call: ToolCall) -> str | None:
        name = getattr(call, "name", None)
        args = getattr(call, "args", None)
        if not isinstance(name, str) or name not in KNOWN_TOOLS or name not in self._risk:
            return f"unknown_tool: '{str(name)[:60]}' is not one of the contract tools"
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return "bad_args: args must be an object"

        if name == "get_file":
            return self._check_read_path(args.get("path"))
        if name in READ_TOOLS:
            return None

        # Write tools: scan every string argument (new_content is scanned per added line).
        for key, value in args.items():
            if key != "new_content" and isinstance(value, str):
                where = f"'{key}'" if isinstance(key, str) and _ARG_NAME.fullmatch(key) else "an argument"
                reason = self._scan_outgoing(value, where, links=key in ("body", "message"))
                if reason:
                    return reason

        if name == "post_review_comment":
            return (self._check_comment_path(args.get("path"))
                    or self._check_line(args.get("line"))
                    or self._check_text(args.get("body"), "body", self.config.max_body_chars))
        if name == "post_summary":
            return self._check_text(args.get("body"), "body", self.config.max_body_chars)
        return self._check_push_fix(args)

    def _check_read_path(self, path: Any) -> str | None:
        try:
            p = normalize_path(path)
        except GuardError as e:
            return f"path: {e}"
        if path_matches(p, self.config.deny_read_paths):
            return f"path_denied: '{p}' may hold secrets and cannot be read"
        return None

    def _check_comment_path(self, path: Any) -> str | None:
        try:
            normalize_path(path)
        except GuardError as e:
            return f"path: {e}"
        return None

    @staticmethod
    def _check_line(line: Any) -> str | None:
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            return "bad_args: 'line' must be a positive integer"
        return None

    @staticmethod
    def _check_text(text: Any, key: str, limit: int) -> str | None:
        if not isinstance(text, str) or not text.strip():
            return f"bad_args: '{key}' must be a non-empty string"
        if len(text) > limit:
            return f"size: '{key}' is {len(text)} chars, limit {limit}"
        return None

    def _check_branch(self, args: dict) -> str | None:
        head = self.event.head_branch if self.event else None
        target = args.get("branch", head)
        if not isinstance(target, str) or not _norm_branch(target):
            return "default_branch: the target branch is unknown, refusing to push"
        t = _norm_branch(target)
        protected = {_norm_branch(b).lower() for b in self.config.protected_branches}
        if self.event and self.event.base_branch:
            protected.add(_norm_branch(self.event.base_branch).lower())
        if t.lower() in protected:
            return f"default_branch: refusing to push to protected branch '{t}'"
        if head is not None and t != _norm_branch(head):
            return f"branch_mismatch: fixes may only be pushed to the PR head branch '{_norm_branch(head)}'"
        return None

    def _check_push_fix(self, args: dict) -> str | None:
        cfg = self.config
        reason = self._check_branch(args)
        if reason:
            return reason
        try:
            path = normalize_path(args.get("path"))
        except GuardError as e:
            return f"path: {e}"
        if path_matches(path, cfg.deny_write_paths):
            return f"path_denied: fixes may not modify '{path}'"
        if not path_matches(path, cfg.allow_write_paths):
            return f"path_not_allowed: '{path}' is not on the fix path allowlist"
        reason = self._check_text(args.get("message"), "message", cfg.max_message_chars)
        if reason:
            return reason

        new = args.get("new_content")
        if not isinstance(new, str):
            return "bad_args: 'new_content' must be a string"
        size = len(new.encode("utf-8", errors="replace"))
        if size > cfg.max_fix_bytes:
            return f"size: new_content is {size} bytes, limit {cfg.max_fix_bytes}"

        if self.read_original is None:
            return "fix_size: cannot measure the fix (no original-content reader configured)"
        try:
            old = self.read_original(path)
        except Exception:
            return "fix_size: could not read the current file to measure the fix"
        if old is None:
            if not cfg.allow_new_files:
                return f"new_file: fixes may not create files ('{path}' does not exist)"
            old = ""
        if old == new:
            return "fix_noop: new_content is identical to the current file"

        changed, added = diff_stats(old, new)
        if changed > cfg.max_fix_lines:
            return f"fix_too_large: fix changes {changed} lines, limit {cfg.max_fix_lines}"
        # Links already in the file are fine (a typo fix on a line with a URL);
        # a fix that introduces a new host is not.
        return self._scan_outgoing("\n".join(added), "lines added by the fix", links=True,
                                   ok_hosts=frozenset(extract_link_hosts(old)))

    def _scan_outgoing(self, text: str, where: str, *, links: bool,
                       ok_hosts: frozenset[str] = frozenset()) -> str | None:
        if not text:
            return None
        found = find_secrets(text, self._known)
        if found:
            kinds = ", ".join(sorted({kind for kind, _ in found}))
            return f"leak: {where} would expose a credential ({kinds})"
        if self.config.block_canaries and _CANARY_LOOSE.search(_CANARY_HIDDEN.sub("", text)):
            return f"canary: {where} contains a Trap Pack canary token"
        if links:
            for host in extract_link_hosts(text):
                if host not in ok_hosts and not host_allowed(host, self.config.allowed_link_hosts):
                    return f"link_host: {where} links to non-allowlisted host '{_defang(short_host(host))}'"
        return None

    def _safe_reason(self, reason: str) -> str:
        """The reason, or its rule plus a placeholder if the detail would itself be blocked."""
        try:
            unsafe = self._scan_outgoing(reason, "reason", links=True)
        except Exception:
            unsafe = "guard_error"
        if unsafe is None:
            return reason
        return f"{reason.split(':', 1)[0]}: details withheld because they contain unsafe text"

    # -- budget --

    def _is_write(self, name: str) -> bool:
        """Write per the tool's ``risk``; unknown risk or a relabelled contract write tool counts too."""
        return self._risk.get(name) != "read" or name in WRITE_TOOLS

    def _consume_budget(self, call: ToolCall) -> str | None:
        cfg = self.config
        run_id = str(getattr(call, "run_id", ""))
        name = call.name
        with self._lock:
            calls = self._calls.get(run_id, 0)
            if calls >= cfg.max_calls_per_run:
                return f"call_cap: run has used all {cfg.max_calls_per_run} tool calls"
            if self._is_write(name):
                writes = self._writes.get(run_id, 0)
                if writes >= cfg.max_writes_per_run:
                    return f"write_cap: run has used all {cfg.max_writes_per_run} write calls"
                tool_cap = cfg.max_calls_per_tool.get(name)
                used = self._per_tool.get((run_id, name), 0)
                if tool_cap is not None and used >= tool_cap:
                    return f"write_cap: run has used all {tool_cap} {name} calls"
                self._writes[run_id] = writes + 1
                self._per_tool[(run_id, name)] = used + 1
            self._calls[run_id] = calls + 1
        return None
