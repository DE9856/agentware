"""Safety layer (person C): Tracer now; Guard, KillSwitch next."""
from src.safety.secrets import find_secrets, redact, redact_text
from src.safety.tracer import EVENT_TYPES, JsonlTracer, read_trace

__all__ = ["EVENT_TYPES", "JsonlTracer", "find_secrets", "read_trace", "redact", "redact_text"]
