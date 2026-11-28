"""The LLM interface the agent loop talks to.

The loop only depends on `LLM.chat(messages, tools) -> LLMReply`. Messages use the
OpenAI-style chat format (the format Groq uses), so the Groq client in step 2 can
pass them straight through. `tools` is a list of OpenAI-style function specs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class LLMToolCall:
    id: str
    name: str
    args: dict
    error: str | None = None  # set when the LLM sent unparseable arguments


@dataclass
class LLMReply:
    content: str = ""
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    tokens_used: int = 0


class LLM(Protocol):
    def chat(self, messages: list[dict], tools: list[dict]) -> LLMReply: ...
