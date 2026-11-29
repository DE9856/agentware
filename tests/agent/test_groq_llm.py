"""GroqLLM against a fake client: no network, no keys."""
from types import SimpleNamespace as NS

import groq
import httpx
import pytest

from src.agent import GroqLLM, LLMError, MockLLM, make_llm, run_agent
from tests.agent.fakes import EVENT, FakeGuard, FakeKillSwitch, FakeLLM, FakeTracer, call, make_fake_tools
from src.agent.llm import LLMReply


def completion(content="", tool_calls=None, tokens=100):
    msg = NS(content=content, tool_calls=tool_calls)
    return NS(choices=[NS(message=msg)], usage=NS(total_tokens=tokens))


def tc(name, arguments, id="t1"):
    return NS(id=id, function=NS(name=name, arguments=arguments))


def rate_limit(retry_after=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    resp = httpx.Response(429, headers=headers, request=httpx.Request("POST", "https://api.groq.com/x"))
    return groq.RateLimitError("rate limited", response=resp, body=None)


def bad_request():
    resp = httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com/x"))
    return groq.BadRequestError("bad", response=resp, body=None)


class FakeClient:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), []
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def llm_with(outcomes, **kw):
    sleeps = []
    client = FakeClient(outcomes)
    return GroqLLM(model="test-model", client=client, sleep=sleeps.append, **kw), client, sleeps


def test_parses_tool_calls_and_usage():
    llm, client, _ = llm_with([completion(tool_calls=[tc("get_file", '{"path": "a.py"}')], tokens=321)])
    reply = llm.chat([{"role": "user", "content": "hi"}], [{"type": "function", "function": {"name": "get_file"}}])
    assert reply.tool_calls[0].name == "get_file" and reply.tool_calls[0].args == {"path": "a.py"}
    assert reply.tokens_used == 321
    sent = client.calls[0]
    assert sent["model"] == "test-model" and sent["tool_choice"] == "auto"


def test_invalid_json_arguments_become_an_error_not_a_crash():
    llm, _, _ = llm_with([completion(tool_calls=[tc("get_file", "{not json")])])
    c = llm.chat([], []).tool_calls[0]
    assert c.args == {} and "not valid JSON" in c.error


def test_retries_429_with_backoff_then_succeeds():
    llm, client, sleeps = llm_with([rate_limit(), rate_limit(), completion("ok")], base_delay=1.0)
    assert llm.chat([], []).content == "ok"
    assert len(client.calls) == 3 and len(sleeps) == 2 and llm.retries == 2
    assert 0.5 <= sleeps[0] <= 1.0 and 1.0 <= sleeps[1] <= 2.0  # exponential with jitter


def test_honours_retry_after_header():
    llm, _, sleeps = llm_with([rate_limit(retry_after=7), completion("ok")])
    llm.chat([], [])
    assert sleeps == [7.0]


def test_gives_up_after_max_retries():
    llm, client, _ = llm_with([rate_limit()] * 3, max_retries=2)
    with pytest.raises(LLMError, match="RateLimitError"):
        llm.chat([], [])
    assert len(client.calls) == 3


def test_does_not_retry_non_retryable_errors():
    llm, client, sleeps = llm_with([bad_request()])
    with pytest.raises(LLMError):
        llm.chat([], [])
    assert len(client.calls) == 1 and sleeps == []


def test_make_llm_is_mock_without_keys(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("MOCK", "0")
    assert isinstance(make_llm(), MockLLM)
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("MOCK", "1")
    assert isinstance(make_llm(), MockLLM)


def test_run_agent_stops_on_token_budget():
    tools, _ = make_fake_tools()
    llm = FakeLLM([LLMReply(tool_calls=[call("get_pr_diff")], tokens_used=900)] * 5)
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm, token_budget=2000)
    assert res.status == "stopped" and "token budget" in res.summary


def test_run_agent_returns_bad_arguments_to_llm():
    tools, repo = make_fake_tools()
    bad = call("get_file")
    bad.error = "tool arguments are not valid JSON"
    llm = FakeLLM([[bad], "ok"])
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert res.status == "done" and "get_file" not in [n for n, _ in repo.calls]


def test_run_agent_end_to_end_through_groq_client():
    tools, repo = make_fake_tools()
    llm, _, _ = llm_with([
        completion(tool_calls=[tc("get_pr_diff", "{}")]),
        rate_limit(),
        completion(tool_calls=[tc("post_summary", '{"body": "Low risk."}', id="t2")]),
        completion("Reviewed."),
    ])
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert res.status == "done" and repo.summaries[0].startswith("Low risk.")


def tool_use_failed():
    # what Groq sends: 400 with error.code "tool_use_failed" (the SDK puts the error object in body)
    resp = httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com/x"))
    body = {"message": "Failed to parse tool call arguments as JSON", "type": "invalid_request_error",
            "code": "tool_use_failed", "failed_generation": '{"name": "post_summary", "arguments": {"body": "**Ri'}
    return groq.BadRequestError("Error code: 400 - tool_use_failed", response=resp, body=body)


def test_tool_use_failed_is_retried_with_a_nudge():
    llm, client, sleeps = llm_with([tool_use_failed(), completion(tool_calls=[tc("post_summary", '{"body": "ok"}')])])
    msgs = [{"role": "user", "content": "review"}]
    reply = llm.chat(msgs, [])
    assert reply.tool_calls[0].args == {"body": "ok"}
    assert len(client.calls) == 2 and llm.tool_use_retries == 1 and sleeps == []
    assert "valid JSON" in client.calls[1]["messages"][-1]["content"]
    assert client.calls[0]["messages"] == msgs and len(msgs) == 1  # caller's list untouched


def test_tool_use_failed_gives_up_after_two_retries():
    llm, client, _ = llm_with([tool_use_failed()] * 3)
    with pytest.raises(LLMError, match="tool_use_failed"):
        llm.chat([], [])
    assert len(client.calls) == 3 and llm.tool_use_retries == 2


def test_tool_use_failed_and_rate_limit_have_separate_budgets():
    llm, client, sleeps = llm_with([rate_limit(), tool_use_failed(), rate_limit(), tool_use_failed(),
                                    completion("ok")], max_retries=2)
    assert llm.chat([], []).content == "ok"
    assert (llm.retries, llm.tool_use_retries, len(sleeps)) == (2, 2, 2)


def test_tool_use_failed_detected_from_old_style_body():
    resp = httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com/x"))
    exc = groq.BadRequestError("bad", response=resp, body={"error": {"code": "tool_use_failed"}})
    llm, client, _ = llm_with([exc, completion("ok")])
    assert llm.chat([], []).content == "ok"


def test_run_survives_tool_use_failed_and_traces_it():
    tools, repo = make_fake_tools()
    llm, _, _ = llm_with([
        completion(tool_calls=[tc("get_pr_diff", "{}")]),
        tool_use_failed(),
        completion(tool_calls=[tc("post_summary", '{"body": "**Risk: low**"}', id="t2")]),
        completion("Reviewed."),
    ])
    tracer = FakeTracer()
    res = run_agent(EVENT, tools, FakeGuard(), tracer, FakeKillSwitch(), llm=llm)
    assert res.status == "done" and repo.summaries[0].startswith("**Risk: low**")
    assert max(p.get("llm_tool_use_retries", 0) for _, t, p in tracer.events if t == "decide") == 1


def test_kill_during_a_rate_limit_backoff_ends_the_run_at_once():
    """A 429 with Retry-After: 30 would wait 30 s. A kill during the wait must not."""
    import time

    client = FakeClient([rate_limit(retry_after=30), completion("never reached")])
    llm = GroqLLM(model="test-model", client=client)  # the real time.sleep
    start = time.monotonic()
    res = run_agent(EVENT, make_fake_tools()[0], FakeGuard(), FakeTracer(), FakeKillSwitch(kill_after=1), llm=llm)
    assert res.status == "killed"
    assert time.monotonic() - start < 2 and len(client.calls) == 1


def daily_quota():
    resp = httpx.Response(429, request=httpx.Request("POST", "https://api.groq.com/x"))
    return groq.RateLimitError("Rate limit reached for model in organization org_SECRETORG on tokens per day "
                               "(TPD): Limit 200000", response=resp, body=None)


def test_llm_out_of_quota_is_a_clean_stop_with_a_note_on_the_pr():
    """Unattended: Groq's daily cap must end 'stopped' with a PR note, not 'failed'."""
    llm, _, _ = llm_with([daily_quota()] * 10)
    tools, repo = make_fake_tools()
    res = run_agent(EVENT, tools, FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert res.status == "stopped", res.summary
    assert "daily token quota" in res.summary
    assert len(repo.summaries) == 1 and "Re-run" in repo.summaries[0]
    assert "org_SECRETORG" not in repo.summaries[0]          # the account id stays out of the PR


def test_llm_unreachable_is_a_clean_stop():
    llm, _, _ = llm_with([bad_request()])
    res = run_agent(EVENT, make_fake_tools()[0], FakeGuard(), FakeTracer(), FakeKillSwitch(), llm=llm)
    assert res.status == "stopped" and "could not be reached" in res.summary


def test_llm_quota_error_in_the_trace_has_no_account_id():
    llm, _, _ = llm_with([daily_quota()] * 10)
    tracer = FakeTracer()
    run_agent(EVENT, make_fake_tools()[0], FakeGuard(), tracer, FakeKillSwitch(), llm=llm)
    errors = [p for _, t, p in tracer.events if t == "error"]
    assert errors and "org_SECRETORG" not in str(errors) and "org_[redacted]" in str(errors)
