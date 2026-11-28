from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

@dataclass
class PREvent:
    repo: str            # "owner/name"
    pr_number: int
    head_branch: str
    base_branch: str
    head_sha: str

@dataclass
class ToolCall:
    run_id: str
    name: str
    args: dict

@dataclass
class ToolResult:
    ok: bool
    data: Any = None
    error: str | None = None

class Tool(Protocol):
    name: str
    description: str
    input_schema: dict              # JSON schema passed to the LLM (Groq tool calling)
    risk: Literal["read", "write"]
    def run(self, args: dict) -> ToolResult: ...

class Guard(Protocol):
    def check(self, call: ToolCall) -> tuple[bool, str]: ...   # (allowed, reason)

class Tracer(Protocol):
    # type: observe | decide | tool_call | tool_result | guard_block | kill | error | done
    def emit(self, run_id: str, type: str, payload: dict) -> None: ...

class KillSwitch(Protocol):
    def is_killed(self, run_id: str) -> bool: ...

@dataclass
class RunResult:
    run_id: str
    status: Literal["done", "stopped", "killed", "failed"]
    summary: str
    comments_posted: int = 0
    fixes_pushed: int = 0
    notes: list[str] = field(default_factory=list)

# Implemented by A in src/agent/__init__.py
# def run_agent(event: PREvent, tools: list[Tool], guard: Guard,
#               tracer: Tracer, kill: KillSwitch) -> RunResult
