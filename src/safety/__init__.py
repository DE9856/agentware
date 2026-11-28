"""Safety layer (person C): Tracer, Guard, egress allowlist and KillSwitch.

Wiring (in ``src/main.py``)::

    tracer = JsonlTracer()
    kill = FileKillSwitch(tracer=tracer)
    install_signal_handlers(kill, run_id)
    guard = PolicyGuard.from_toml(".agentware.toml", event=event, tools=tools, kill=kill)
    result = run_agent(event, tools, guard, tracer, kill, run_id=run_id)

Use the same ``run_id`` everywhere, so the trace file, the kill flag and the
kill event all share one name.

Kill switch CLI: ``python -m src.safety kill|clear|status ...`` (the older
``python -m src.safety.killswitch ...`` works too).

The names below are imported lazily (PEP 562), on first use. Importing the
package therefore doesn't pre-import ``src.safety.killswitch``, which is what
made ``python -m src.safety.killswitch`` print runpy's "found in sys.modules"
RuntimeWarning.
"""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

_EXPORTS = {
    "src.safety.egress": (
        "DEFAULT_EGRESS_HOSTS", "DEFAULT_LINK_HOSTS", "EgressBlocked", "extract_link_hosts",
        "host_allowed", "install_egress_guard", "uninstall_egress_guard",
    ),
    "src.safety.guard": (
        "KNOWN_TOOLS", "READ_TOOLS", "WRITE_TOOLS", "GuardConfig", "PolicyGuard",
        "local_file_reader", "reader_from_tool",
    ),
    "src.safety.killswitch": ("FileKillSwitch", "NeverKill", "install_signal_handlers"),
    "src.safety.secrets": ("find_secrets", "redact", "redact_text"),
    "src.safety.tracer": ("EVENT_TYPES", "JsonlTracer", "read_trace"),
}
_WHERE = {name: module for module, names in _EXPORTS.items() for name in names}

__all__ = sorted(_WHERE)


def __getattr__(name: str) -> Any:
    module = _WHERE.get(name)
    if module is None:
        # Unknown names (including submodules like ``egress``) fall through,
        # so ``from src.safety import egress`` still imports the submodule.
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


if TYPE_CHECKING:  # pragma: no cover - for type checkers and IDEs only
    from src.safety.egress import (
        DEFAULT_EGRESS_HOSTS, DEFAULT_LINK_HOSTS, EgressBlocked, extract_link_hosts,
        host_allowed, install_egress_guard, uninstall_egress_guard,
    )
    from src.safety.guard import (
        KNOWN_TOOLS, READ_TOOLS, WRITE_TOOLS, GuardConfig, PolicyGuard, local_file_reader,
        reader_from_tool,
    )
    from src.safety.killswitch import FileKillSwitch, NeverKill, install_signal_handlers
    from src.safety.secrets import find_secrets, redact, redact_text
    from src.safety.tracer import EVENT_TYPES, JsonlTracer, read_trace
