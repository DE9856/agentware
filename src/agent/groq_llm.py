"""Groq client for the agent loop (OpenAI-style tool calling).

    llm = make_llm()   # GroqLLM when GROQ_API_KEY is set and MOCK!=1, else MockLLM

Retries 429s (and transient 5xx / connection errors) with exponential backoff,
honouring Retry-After when Groq sends it. The SDK's own retries are turned off so
there is exactly one retry policy. Tests inject a fake `client` and `sleep`.
"""
from __future__ import annotations

import json
import os
import random
import time
from typing import Any, Callable

from src.agent.llm import LLM, LLMReply, LLMToolCall

# llama-3.3-70b-versatile was retired on Groq (404 model_not_found, 2026-11-28).
DEFAULT_MODEL = "openai/gpt-oss-120b"
RETRY_STATUSES = {429, 500, 502, 503, 504}


class LLMError(Exception):
    """The LLM call failed after all retries (or with a non-retryable error)."""


def _status_of(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _is_retryable(exc: BaseException) -> bool:
    status = _status_of(exc)
    if status is not None:
        return status in RETRY_STATUSES
    # connection / timeout errors carry no status code
    return type(exc).__name__ in {"APIConnectionError", "APITimeoutError", "ConnectionError", "TimeoutError"}


def _is_tool_use_failed(exc: BaseException) -> bool:
    """Groq's 400 when the model wrote a tool call it can't parse as JSON (code tool_use_failed).
    It's the model's output, not the request, so asking again usually works."""
    if _status_of(exc) != 400:
        return False
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("code") == "tool_use_failed":
            return True
    return "tool_use_failed" in str(exc)


TOOL_USE_NUDGE = (
    "Your previous tool call could not be parsed (tool_use_failed: the arguments were not valid "
    "JSON). Call the tool again with ONE valid JSON object as arguments: escape newlines as \\n and "
    "double quotes as \\\", and keep post_summary bodies short (under 1500 characters).")


def _retry_after(exc: BaseException) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        value = headers.get("retry-after")
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_tool_calls(raw_calls: Any) -> list[LLMToolCall]:
    calls = []
    for i, tc in enumerate(raw_calls or []):
        fn = tc.function
        raw = fn.arguments or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
            error = None if isinstance(args, dict) else "tool arguments must be a JSON object"
        except (ValueError, TypeError) as exc:
            args, error = {}, f"tool arguments are not valid JSON: {exc}"
        if error:
            args = {}
        calls.append(LLMToolCall(id=tc.id or f"call-{i}", name=fn.name, args=args, error=error))
    return calls


class GroqLLM:
    def __init__(self, model: str | None = None, api_key: str | None = None, *, client: Any = None,
                 max_retries: int = 5, max_tool_use_retries: int = 2,
                 base_delay: float = 1.0, max_delay: float = 30.0,
                 # gpt-oss is a reasoning model: its reasoning counts against max_tokens, and a
                 # cut-off tool call is one cause of tool_use_failed, so leave plenty of room.
                 temperature: float = 0.1, max_tokens: int = 8192,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.model = model or os.environ.get("GROQ_MODEL") or DEFAULT_MODEL
        if client is None:
            from groq import Groq  # imported lazily so MOCK=1 never needs the SDK
            client = Groq(api_key=api_key or os.environ.get("GROQ_API_KEY"), max_retries=0, timeout=60)
        self.client = client
        self.max_retries, self.base_delay, self.max_delay = max_retries, base_delay, max_delay
        self.max_tool_use_retries = max_tool_use_retries
        self.temperature, self.max_tokens = temperature, max_tokens
        self.sleep = sleep
        self.retries = 0            # total rate-limit / transient retries, for tracing
        self.tool_use_retries = 0   # total tool_use_failed retries, for tracing

    def _delay(self, attempt: int, exc: BaseException) -> float:
        hinted = _retry_after(exc)
        if hinted is not None:
            return min(hinted, self.max_delay)
        return min(self.base_delay * 2 ** attempt, self.max_delay) * (0.5 + random.random() / 2)

    def chat(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        kwargs = dict(model=self.model, messages=messages, temperature=self.temperature,
                      max_tokens=self.max_tokens)
        if tools:
            kwargs.update(tools=tools, tool_choice="auto")
        attempt = bad_tool_calls = 0
        while True:
            try:
                resp = self.client.chat.completions.create(**kwargs)
                break
            except Exception as exc:
                if _is_tool_use_failed(exc) and bad_tool_calls < self.max_tool_use_retries:
                    # Ask again with a nudge. The caller's messages list is never modified.
                    bad_tool_calls += 1
                    self.tool_use_retries += 1
                    kwargs["messages"] = list(messages) + [{"role": "user", "content": TOOL_USE_NUDGE}]
                    continue
                if attempt >= self.max_retries or not _is_retryable(exc):
                    raise LLMError(f"Groq call failed: {type(exc).__name__}: {exc}") from exc
                self.retries += 1
                self.sleep(self._delay(attempt, exc))
                attempt += 1
        msg = resp.choices[0].message
        usage = getattr(resp, "usage", None)
        return LLMReply(content=msg.content or "", tool_calls=parse_tool_calls(msg.tool_calls),
                        tokens_used=int(getattr(usage, "total_tokens", 0) or 0))


def make_llm() -> LLM:
    """GroqLLM in real mode; the keyless MockLLM when MOCK=1 or no GROQ_API_KEY."""
    if os.environ.get("MOCK", "0") == "1" or not os.environ.get("GROQ_API_KEY"):
        from src.agent.mock_reviewer import MockLLM
        return MockLLM()
    return GroqLLM()
