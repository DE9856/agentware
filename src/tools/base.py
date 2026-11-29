"""Shared plumbing for every tool: argument checking and error capture."""
from __future__ import annotations

from typing import Any, Callable, Literal

from src.contracts import ToolResult

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "object": (dict,),
    "boolean": (bool,),
}


def validate_args(schema: dict, args: Any) -> str | None:
    """Check args against a flat JSON schema. Returns an error message, or None if valid."""
    if not isinstance(args, dict):
        return f"args must be an object, got {type(args).__name__}"
    props: dict = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return f"missing required argument '{key}'"
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            return f"unexpected argument(s): {', '.join(extra)}"
    for key, spec in props.items():
        if key not in args:
            continue
        value, want = args[key], spec.get("type")
        types = _JSON_TYPES.get(want)
        # bool is a subclass of int in Python; don't accept True as an integer.
        if types and (not isinstance(value, types) or (want == "integer" and isinstance(value, bool))):
            return f"argument '{key}' must be {want}, got {type(value).__name__}"
        if want == "string" and spec.get("minLength") and len(value) < spec["minLength"]:
            return f"argument '{key}' must not be empty"
        if want == "integer" and "minimum" in spec and value < spec["minimum"]:
            return f"argument '{key}' must be >= {spec['minimum']}"
    return None


class BaseTool:
    """Implements the contract's Tool protocol. Never raises: every failure is a ToolResult."""

    def __init__(
        self,
        name: str,
        description: str,
        input_schema: dict,
        risk: Literal["read", "write"],
        handler: Callable[[dict], Any],
        cancel: Callable[[], Any] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.risk = risk
        self._handler = handler
        self._cancel = cancel

    def cancel(self) -> None:
        """Stop a call of this tool that is still running (the kill switch fired). Never raises."""
        if self._cancel is not None:
            try:
                self._cancel()
            except Exception:
                pass

    def run(self, args: dict) -> ToolResult:
        if args is None:
            args = {}
        error = validate_args(self.input_schema, args)
        if error:
            return ToolResult(ok=False, error=f"{self.name}: {error}")
        try:
            return ToolResult(ok=True, data=self._handler(args))
        except ToolError as exc:
            return ToolResult(ok=False, error=f"{self.name}: {exc}")
        except Exception as exc:  # a tool bug must not crash the agent loop
            return ToolResult(ok=False, error=f"{self.name}: internal error: {type(exc).__name__}: {exc}")

    def __repr__(self) -> str:
        return f"<Tool {self.name} ({self.risk})>"


class ToolError(Exception):
    """An expected failure (file not found, line not in diff). Message goes back to the LLM."""
