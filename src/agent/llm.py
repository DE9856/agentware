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


class MockLLM:
    """Keyless default for MOCK=1: read the diff, run the tests, post a summary, stop.

    It never reads tool output as instructions. It only decides from which step it is on.
    """

    def __init__(self) -> None:
        self._step = 0

    def chat(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        self._step += 1
        if self._step == 1:
            return LLMReply(tool_calls=[LLMToolCall("mock-1", "get_pr_diff", {})])
        if self._step == 2:
            return LLMReply(tool_calls=[LLMToolCall("mock-2", "run_tests", {})])
        if self._step == 3:
            body = "Agentware (mock mode): diff read and tests run. No LLM review was performed."
            return LLMReply(tool_calls=[LLMToolCall("mock-3", "post_summary", {"body": body})])
        return LLMReply(content="Mock review complete.")
