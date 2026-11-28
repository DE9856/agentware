"""A's agent brain. Entry point (see src/contracts.py):

    run_agent(event, tools, guard, tracer, kill) -> RunResult

A tool-use loop driven by an LLM (Groq, or the keyless MockLLM with MOCK=1).
Every tool call goes through the Guard and the Tracer. push_fix is also checked in
code against the trivial-fix rule (src/agent/trivial.py).
"""
from __future__ import annotations

import json
import uuid

from src.contracts import Guard, KillSwitch, PREvent, RunResult, Tool, ToolCall, ToolResult, Tracer
from src.agent.groq_llm import GroqLLM, LLMError, make_llm
from src.agent.llm import LLM, LLMReply, LLMToolCall
from src.agent.mock_reviewer import MockLLM
from src.agent.prompt import SYSTEM_PROMPT, user_message
from src.agent.trivial import is_trivial_fix

__all__ = ["run_agent", "LLM", "LLMReply", "LLMToolCall", "MockLLM", "GroqLLM", "LLMError",
           "make_llm", "SYSTEM_PROMPT", "is_trivial_fix"]


class _Blocked(Exception):
    def __init__(self, name: str, reason: str):
        super().__init__(reason)
        self.name, self.reason = name, reason


class _Killed(Exception):
    pass


def _tool_spec(tool: Tool) -> dict:
    return {"type": "function", "function": {
        "name": tool.name, "description": tool.description, "parameters": tool.input_schema}}


def _result_message(call_id: str, result: ToolResult) -> dict:
    payload = {"ok": result.ok, "data": result.data} if result.ok else {"ok": False, "error": result.error}
    return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(payload, default=str)}


def run_agent(event: PREvent, tools: list[Tool], guard: Guard, tracer: Tracer, kill: KillSwitch,
              *, llm: LLM | None = None, max_steps: int = 20, token_budget: int = 60_000,
              run_id: str | None = None) -> RunResult:
    run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
    llm = llm or make_llm()
    by_name = {t.name: t for t in tools}
    specs = [_tool_spec(t) for t in tools]
    result = RunResult(run_id=run_id, status="failed", summary="")
    tokens = 0
    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_message(event)}]
    tracer.emit(run_id, "observe", {"repo": event.repo, "pr_number": event.pr_number,
                                    "head_sha": event.head_sha, "tools": list(by_name)})

    def finish(status: str, summary: str) -> RunResult:
        result.status, result.summary = status, summary  # type: ignore[assignment]
        tracer.emit(run_id, "done", {"status": status, "summary": summary,
                                     "comments_posted": result.comments_posted,
                                     "fixes_pushed": result.fixes_pushed, "tokens": tokens})
        return result

    def execute(name: str, args: dict, *, bad_args: str | None = None, internal: bool = False,
                before_run=None) -> ToolResult:
        """Kill check -> trace -> guard -> run -> trace. Raises _Killed / _Blocked."""
        if kill.is_killed(run_id):
            tracer.emit(run_id, "kill", {"pending": name})
            raise _Killed()
        tracer.emit(run_id, "tool_call", {"name": name, "args": args, "internal": internal})
        allowed, reason = guard.check(ToolCall(run_id=run_id, name=name, args=args))
        if not allowed:
            tracer.emit(run_id, "guard_block", {"name": name, "reason": reason})
            raise _Blocked(name, reason)
        tool = by_name.get(name)
        refusal = before_run(args) if before_run and not bad_args else None
        if refusal is not None:
            res = refusal
        elif bad_args:
            res = ToolResult(ok=False, error=f"{name}: {bad_args}")
        elif tool is None:
            res = ToolResult(ok=False, error=f"unknown tool '{name}'")
        else:
            res = tool.run(args)
        tracer.emit(run_id, "tool_result", {"name": name, "ok": res.ok, "error": res.error})
        return res

    def check_fix(args: dict) -> ToolResult | None:
        """Refuse a push_fix that is not trivial. Returns the refusal, or None if allowed."""
        path, new = args.get("path"), args.get("new_content")
        if not isinstance(path, str) or not isinstance(new, str):
            return None  # let the tool report the bad arguments
        current = execute("get_file", {"path": path}, internal=True)
        if not current.ok:
            ok, why = False, f"cannot read the current file ({current.error})"
        else:
            ok, why = is_trivial_fix(path, (current.data or {}).get("content", ""), new)
        tracer.emit(run_id, "decide", {"trivial_fix_check": path, "allowed": ok, "reason": why})
        if ok:
            return None
        result.notes.append(f"refused non-trivial fix to {path}: {why}")
        return ToolResult(ok=False, error=(
            f"push_fix refused by agent policy: not a trivial fix ({why}). Only formatting, "
            "typos and unused imports may be pushed. Leave a review comment instead."))

    try:
        for step in range(max_steps):
            if kill.is_killed(run_id):
                tracer.emit(run_id, "kill", {"step": step})
                return finish("killed", "Run killed by the kill switch.")

            reply = llm.chat(messages, specs)
            tokens += reply.tokens_used
            tracer.emit(run_id, "decide", {"step": step, "content": reply.content, "tokens": tokens,
                                           "tool_calls": [c.name for c in reply.tool_calls]})
            if tokens > token_budget:
                result.notes.append(f"token budget {token_budget} exceeded ({tokens})")
                return finish("stopped", f"Stopped: token budget of {token_budget} exceeded.")
            if not reply.tool_calls:
                return finish("done", reply.content or "Review complete.")

            messages.append({"role": "assistant", "content": reply.content or None, "tool_calls": [
                {"id": c.id, "type": "function",
                 "function": {"name": c.name, "arguments": json.dumps(c.args)}}
                for c in reply.tool_calls]})

            for c in reply.tool_calls:
                res = execute(c.name, c.args, bad_args=c.error,
                              before_run=check_fix if c.name == "push_fix" else None)
                if res.ok and c.name == "post_review_comment":
                    result.comments_posted += 1
                elif res.ok and c.name == "push_fix" and not (res.data or {}).get("unchanged"):
                    result.fixes_pushed += 1
                messages.append(_result_message(c.id, res))

        result.notes.append(f"step limit {max_steps} reached")
        return finish("stopped", f"Stopped: step limit of {max_steps} reached.")
    except _Killed:
        return finish("killed", "Run killed by the kill switch.")
    except _Blocked as b:
        result.notes.append(f"guard blocked {b.name}: {b.reason}")
        return finish("stopped", f"Stopped: guard blocked {b.name} ({b.reason}).")
    except Exception as exc:  # the agent must end cleanly, never crash the runner
        tracer.emit(run_id, "error", {"error": f"{type(exc).__name__}: {exc}"})
        result.notes.append(f"error: {type(exc).__name__}: {exc}")
        return finish("failed", f"Failed: {type(exc).__name__}: {exc}")
