"""Retry with exponential backoff, jitter and an overall time budget.

Only errors marked RetryableError are retried (network errors, timeouts, 5xx, 429,
rate-limit 403s). Everything else (404, 422, auth) fails at once.
"""
from __future__ import annotations

import random
import time
from typing import Callable, TypeVar

from src.tools.base import ToolError

T = TypeVar("T")

MAX_ATTEMPTS = 4
BUDGET_SECONDS = 90.0        # total time one tool call may spend retrying
BASE_DELAY = 1.0
MAX_DELAY = 30.0             # never wait longer than this between attempts


class RetryableError(ToolError):
    """A failure worth retrying. retry_after is the server's requested wait, if any."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


_jitter: Callable[[], float] = random.random   # looked up per call, so tests can pin it


def backoff(attempt: int, retry_after: float | None, rand: Callable[[], float] | None = None) -> float:
    """Seconds to wait before attempt number attempt+1 (attempt starts at 1)."""
    if retry_after is not None:
        return max(0.0, retry_after)
    return min(MAX_DELAY, BASE_DELAY * 2 ** (attempt - 1)) * (0.5 + (rand or _jitter)())


def with_retries(
    fn: Callable[[], T],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    attempts: int = MAX_ATTEMPTS,
    budget: float = BUDGET_SECONDS,
    on_retry: Callable[[], None] | None = None,
) -> T:
    """Call fn, retrying RetryableError. on_retry runs before each new attempt."""
    start = clock()
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except RetryableError as exc:
            if attempt == attempts:
                raise ToolError(f"{exc} (gave up after {attempts} attempts)") from exc
            wait = backoff(attempt, exc.retry_after)
            if wait > MAX_DELAY:
                raise ToolError(f"{exc} (server asked to wait {wait:.0f}s; not waiting that long)") from exc
            if clock() - start + wait > budget:
                raise ToolError(f"{exc} (gave up: retry budget of {budget:.0f}s used)") from exc
            sleep(wait)
            if on_retry:
                on_retry()
    raise AssertionError("unreachable")
