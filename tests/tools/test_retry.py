import pytest

from src.tools.base import ToolError
from src.tools.retry import MAX_DELAY, RetryableError, backoff, with_retries


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s

    def __call__(self):
        return self.now


def failing(times, result="ok", retry_after=None):
    calls = []

    def fn():
        calls.append(1)
        if len(calls) <= times:
            raise RetryableError("flaky", retry_after)
        return result
    return fn, calls


def test_succeeds_after_retries():
    clock = Clock()
    fn, calls = failing(2)
    assert with_retries(fn, sleep=clock.sleep, clock=clock) == "ok"
    assert len(calls) == 3 and len(clock.sleeps) == 2


def test_non_retryable_errors_pass_straight_through():
    def fn():
        raise ToolError("404")
    with pytest.raises(ToolError, match="404"):
        with_retries(fn, sleep=lambda s: pytest.fail("should not sleep"))


def test_budget_stops_retrying():
    clock = Clock()
    fn, calls = failing(10, retry_after=20)
    with pytest.raises(ToolError, match="retry budget"):
        with_retries(fn, sleep=clock.sleep, clock=clock, budget=50, attempts=10)
    assert sum(clock.sleeps) <= 50 and len(calls) == 3


def test_on_retry_runs_before_each_new_attempt():
    clock, seen = Clock(), []
    fn, _ = failing(2)
    with_retries(fn, sleep=clock.sleep, clock=clock, on_retry=lambda: seen.append(1))
    assert len(seen) == 2


@pytest.mark.parametrize("attempt", [1, 2, 3, 6, 10])
def test_backoff_is_exponential_with_jitter_and_capped(attempt):
    lo, hi = backoff(attempt, None, rand=lambda: 0.0), backoff(attempt, None, rand=lambda: 0.999)
    base = min(MAX_DELAY, 2 ** (attempt - 1))
    assert lo == pytest.approx(base * 0.5) and hi == pytest.approx(base * 1.499)


def test_backoff_uses_server_retry_after():
    assert backoff(1, 12.0) == 12.0
