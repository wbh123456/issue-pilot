from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Callable

from harness.limits import AGENT_TEMPERATURE, MAX_AGENT_STEPS
from harness.progress import ProgressReporter, get_reporter
from .tools import TOOLS, execute_tool

if TYPE_CHECKING:
    from sandbox.runner import SandboxRunner

SYSTEM_PROMPT = """
You are a coding agent fixing one issue in a sandboxed repository.

Inspect relevant files before editing.
Make the smallest correct change.
Use run_tests after editing.
Use git_diff to inspect your final changes.
Do not modify tests.
When the issue is fixed and tests pass, respond with a concise final answer
and make no further tool calls.
"""

LEGACY_RESULT_KEYS = (
    "final_answer",
    "termination",
    "steps",
    "tool_call_count",
    "file_reads",
    "prompt_tokens",
    "completion_tokens",
    "tokens",
    "latency",
    "trajectory",
    "messages",
)


class LoopAbort(Exception):
    """Stop the shared loop without turning the failure into a tool string."""

    def __init__(self, termination: str, reason: str = "") -> None:
        super().__init__(reason or termination)
        self.termination = termination
        self.reason = reason or termination


def run_loop(
    *,
    client,
    model: str,
    messages: list[dict[str, Any]],
    tool_schemas: list,
    dispatch: Callable[[str, dict[str, Any]], Any],
    max_steps: int,
    budget=None,
    stop_condition: Callable[[], str | None] | None = None,
    progress: ProgressReporter | None = None,
    temperature: float = AGENT_TEMPERATURE,
    legacy_tool_errors: bool = False,
    request_kwargs: dict[str, Any] | None = None,
    prepare_messages: Callable[[list[dict[str, Any]]], None] | None = None,
) -> dict[str, Any]:
    """Shared ReAct loop with injectable prompt, tools, dispatch, and budget.

    ``dispatch`` may return a string or an object with ``text`` and optional
    ``stop`` / ``skip_rest`` / ``fatal`` fields. Legacy callers keep returning
    strings and ``legacy_tool_errors=True``.
    """
    reporter = get_reporter(progress)
    trajectory: list[dict[str, Any]] = []
    tool_call_count = 0
    file_reads = 0
    prompt_tokens = 0
    completion_tokens = 0
    final_answer = ""
    termination = "max_steps"
    stop_reason = ""
    finish_reason = None
    output_capped = False
    started_at = time.perf_counter()
    extra_request = dict(request_kwargs or {})

    for step in range(max_steps):
        if prepare_messages is not None:
            prepare_messages(messages)
        if budget is not None:
            budget.before_model_call(messages, tool_schemas)

        create_kwargs = {
            "model": model,
            "messages": messages,
            "tools": tool_schemas,
            "tool_choice": "auto",
            "temperature": temperature,
            **extra_request,
        }
        if budget is not None:
            timeout = budget.request_timeout()
            if timeout is not None:
                create_kwargs["timeout"] = timeout
            max_tokens = budget.max_output_tokens()
            if max_tokens is not None:
                create_kwargs["max_tokens"] = max_tokens

        response = client.chat.completions.create(**create_kwargs)

        choice = response.choices[0]
        message = choice.message
        tool_calls = message.tool_calls or []
        finish_reason = getattr(choice, "finish_reason", None)

        assistant_message = {
            "role": "assistant",
            "content": message.content,
        }
        if tool_calls:
            assistant_message["tool_calls"] = [
                call.model_dump() for call in tool_calls
            ]
        messages.append(assistant_message)

        usage = getattr(response, "usage", None)
        completion_now = getattr(usage, "completion_tokens", None) if usage is not None else None
        if usage:
            prompt_tokens += usage.prompt_tokens or 0
            completion_tokens += usage.completion_tokens or 0
        if budget is not None:
            budget.after_model_call(response, messages, tool_schemas)
        requested_max = create_kwargs.get("max_tokens")
        output_capped = finish_reason == "length" or (
            requested_max is not None
            and completion_now is not None
            and int(completion_now) >= int(requested_max)
        )

        if not tool_calls:
            final_answer = message.content or ""
            termination = "completed"
            steps = step + 1
            break

        skip_rest = False
        for call in tool_calls:
            name = call.function.name
            if skip_rest:
                result_text = "skipped_after_submit"
                args: dict[str, Any] = {}
                trajectory.append({
                    "step": step + 1,
                    "tool_call_id": call.id,
                    "tool": name,
                    "arguments": args,
                    "result": result_text,
                })
                reporter.tool(step + 1, name, args, result_text)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": result_text,
                })
                tool_call_count += 1
                continue

            try:
                args = json.loads(call.function.arguments or "{}")
                raw = dispatch(name, args)
            except json.JSONDecodeError as exc:
                raw_arguments = call.function.arguments or ""
                args = {} if legacy_tool_errors else {"_unparsed": raw_arguments}
                raw = f"Error: invalid tool arguments: {exc}"
            except LoopAbort:
                raise
            except Exception as exc:
                if not legacy_tool_errors:
                    raise
                raw = (
                    f"Error executing {name}: "
                    f"{type(exc).__name__}: {exc}"
                )

            outcome = _normalize_dispatch(raw)
            result_text = outcome["text"]
            tool_call_count += 1
            if name == "read_file":
                file_reads += 1

            trajectory.append({
                "step": step + 1,
                "tool_call_id": call.id,
                "tool": name,
                "arguments": args,
                "result": result_text,
            })
            reporter.tool(step + 1, name, args, result_text)
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": result_text,
            })

            if outcome.get("fatal"):
                raise LoopAbort(str(outcome["fatal"]), str(outcome.get("reason") or outcome["fatal"]))
            if outcome.get("stop") or outcome.get("skip_rest"):
                skip_rest = True

        if stop_condition is not None:
            signal = stop_condition()
            if signal:
                termination = signal
                stop_reason = signal
                steps = step + 1
                break
        if skip_rest:
            termination = "submitted"
            steps = step + 1
            break
    else:
        steps = max_steps

    return {
        "final_answer": final_answer,
        "termination": termination,
        "steps": steps,
        "tool_call_count": tool_call_count,
        "file_reads": file_reads,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "tokens": prompt_tokens + completion_tokens,
        "latency": time.perf_counter() - started_at,
        "trajectory": trajectory,
        "messages": messages,
        "stop_reason": stop_reason,
        "finish_reason": finish_reason,
        "output_capped": output_capped,
    }


def _normalize_dispatch(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        return {"text": raw}
    if isinstance(raw, dict):
        text = raw.get("text")
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        return {
            "text": text,
            "stop": bool(raw.get("stop")),
            "skip_rest": bool(raw.get("skip_rest") or raw.get("stop")),
            "fatal": raw.get("fatal"),
            "reason": raw.get("reason"),
        }
    text = getattr(raw, "text", None)
    if isinstance(text, str):
        return {
            "text": text,
            "stop": bool(getattr(raw, "stop", False)),
            "skip_rest": bool(getattr(raw, "skip_rest", False) or getattr(raw, "stop", False)),
            "fatal": getattr(raw, "fatal", None),
            "reason": getattr(raw, "reason", None),
        }
    return {"text": str(raw)}


def run_agent(
    *,
    client,
    issue: str,
    repo_path: str,
    test_command: str,
    model: str = "deepseek-v4-flash",
    max_steps: int = MAX_AGENT_STEPS,
    workflow_context: str | None = None,
    sandbox: SandboxRunner | None = None,
    tools: list | None = None,
    search_code_enabled: bool = False,
    embedder=None,
    progress: ProgressReporter | None = None,
) -> dict:
    """Run the V0 ReAct tool loop.

    ``workflow_context`` is an optional V1-only seam: when provided, it is
    appended to the user message. Default ``None`` keeps the V0 prompt and
    return shape unchanged for ablation comparisons.

    ``sandbox`` is runtime configuration (not part of the result contract).
    Command tools require it; file tools do not.

    ``tools`` defaults to the six V0/V1 tools. V2 passes ``V2_TOOLS``.
    ``search_code_enabled`` must stay false on V0/V1 so a hallucinated
    ``search_code`` call returns ``unknown tool``.
    """
    tool_schemas = tools if tools is not None else TOOLS
    user_content = f"Fix this issue:\n\n{issue}"
    if workflow_context:
        user_content += f"\n\nWorkflow context:\n{workflow_context}"

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]

    def dispatch(name: str, args: dict[str, Any]) -> str:
        return execute_tool(
            name,
            args,
            repo_path=repo_path,
            test_command=test_command,
            sandbox=sandbox,
            search_code_enabled=search_code_enabled,
            embedder=embedder,
        )

    result = run_loop(
        client=client,
        model=model,
        messages=messages,
        tool_schemas=tool_schemas,
        dispatch=dispatch,
        max_steps=max_steps,
        progress=progress,
        legacy_tool_errors=True,
    )
    return {key: result[key] for key in LEGACY_RESULT_KEYS}
