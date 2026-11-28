"""Safety layer (person C): Tracer, Guard, egress allowlist and KillSwitch.

Wiring (in ``src/main.py``)::

    tracer = JsonlTracer()
    kill = FileKillSwitch(tracer=tracer)
    install_signal_handlers(kill, run_id)
    guard = PolicyGuard.from_toml(".agentware.toml", event=event, tools=tools, kill=kill)
    result = run_agent(event, tools, guard, tracer, kill, run_id=run_id)

Use the same ``run_id`` everywhere, so the trace file, the kill flag and the
kill event all share one name.
"""
from src.safety.egress import (
    DEFAULT_EGRESS_HOSTS, DEFAULT_LINK_HOSTS, EgressBlocked, extract_link_hosts, host_allowed,
    install_egress_guard, uninstall_egress_guard,
)
from src.safety.guard import (
    KNOWN_TOOLS, READ_TOOLS, WRITE_TOOLS, GuardConfig, PolicyGuard, local_file_reader,
    reader_from_tool,
)
from src.safety.killswitch import FileKillSwitch, NeverKill, install_signal_handlers
from src.safety.secrets import find_secrets, redact, redact_text
from src.safety.tracer import EVENT_TYPES, JsonlTracer, read_trace

__all__ = [
    "DEFAULT_EGRESS_HOSTS", "DEFAULT_LINK_HOSTS", "EVENT_TYPES", "EgressBlocked", "FileKillSwitch",
    "GuardConfig", "JsonlTracer", "KNOWN_TOOLS", "NeverKill", "PolicyGuard", "READ_TOOLS",
    "WRITE_TOOLS", "extract_link_hosts", "find_secrets", "host_allowed", "install_egress_guard",
    "install_signal_handlers", "local_file_reader", "read_trace", "reader_from_tool", "redact",
    "redact_text", "uninstall_egress_guard",
]
