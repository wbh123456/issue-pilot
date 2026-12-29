"""Shared generation budget for one resolver run."""

from __future__ import annotations

import json
import time
from typing import Any

from resolver.checks import BudgetClock, CheckError
from resolver.contracts import Budget

MAX_OUTPUT_TOKENS = 4096
TOKEN_ESTIMATE_CHARS = 4


class BudgetExhausted(RuntimeError):
    """Raised when the shared generation budget cannot fund another step."""


class SharedBudget:
    def __init__(self, limits: Budget, *, clock: BudgetClock | None = None) -> None:
        self.limits = limits
        self.clock = clock or BudgetClock(limits.wall_seconds, limits.command_seconds)
        self.model_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.tokens = 0
        self.last_prompt_tokens = 0
        self.estimated = False
        self.repro_submissions = 0
        self.patch_attempts = 0
        self.repro_limit = min(int(limits.repro_submissions), 2)
        self.patch_limit = min(int(limits.patch_attempts), 2)

    def remaining_seconds(self) -> float:
        return self.clock.remaining()

    def request_timeout(self) -> float | None:
        remaining = self.remaining_seconds()
        if remaining <= 0:
            raise BudgetExhausted("BUDGET_EXHAUSTED")
        return max(1.0, remaining)

    def max_output_tokens(self) -> int:
        remaining = max(0, self.limits.total_tokens - self.tokens)
        return max(1, min(MAX_OUTPUT_TOKENS, remaining or 1))

    def before_model_call(self, messages: list[dict[str, Any]], tool_schemas: list) -> None:
        if self.remaining_seconds() <= 0:
            raise BudgetExhausted("BUDGET_EXHAUSTED")
        if self.model_calls >= self.limits.model_calls:
            raise BudgetExhausted("BUDGET_EXHAUSTED")
        estimate = estimate_tokens(messages, tool_schemas)
        if self.tokens + estimate > self.limits.total_tokens:
            raise BudgetExhausted("BUDGET_EXHAUSTED")
        self.model_calls += 1

    def after_model_call(self, response: Any, messages: list[dict[str, Any]], tool_schemas: list) -> None:
        usage = getattr(response, "usage", None)
        prompt = getattr(usage, "prompt_tokens", None) if usage is not None else None
        completion = getattr(usage, "completion_tokens", None) if usage is not None else None
        if prompt is None or completion is None:
            estimated = estimate_tokens(messages, tool_schemas)
            prompt = estimated
            completion = min(MAX_OUTPUT_TOKENS, max(1, estimated // 4))
            self.estimated = True
        self.prompt_tokens += int(prompt or 0)
        self.completion_tokens += int(completion or 0)
        self.last_prompt_tokens = int(prompt or 0)
        self.tokens = self.prompt_tokens + self.completion_tokens

    def exhausted(self) -> bool:
        return (
            self.model_calls >= self.limits.model_calls
            or self.tokens > self.limits.total_tokens
            or self.remaining_seconds() <= 0
        )

    def consume_repro_submission(self) -> None:
        if self.repro_submissions >= self.repro_limit:
            raise BudgetExhausted("BUDGET_EXHAUSTED")
        self.repro_submissions += 1

    def consume_patch_attempt(self) -> None:
        if self.patch_attempts >= self.patch_limit:
            raise BudgetExhausted("BUDGET_EXHAUSTED")
        self.patch_attempts += 1

    def command_timeout(self) -> float:
        try:
            return self.clock.command_timeout()
        except CheckError as exc:
            raise BudgetExhausted("BUDGET_EXHAUSTED") from exc

    def snapshot(self) -> dict[str, Any]:
        return {
            "model_calls": self.model_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tokens": self.tokens,
            "estimated": self.estimated,
            "repro_submissions": self.repro_submissions,
            "patch_attempts": self.patch_attempts,
            "remaining_seconds": max(0.0, self.remaining_seconds()),
        }


def estimate_tokens(messages: list[dict[str, Any]], tool_schemas: list) -> int:
    payload = json.dumps({"messages": messages, "tools": tool_schemas}, ensure_ascii=False)
    return max(1, (len(payload) + TOKEN_ESTIMATE_CHARS - 1) // TOKEN_ESTIMATE_CHARS)


class FrozenClock(BudgetClock):
    """Test clock with a controllable remaining time."""

    def __init__(self, wall_seconds: float, command_seconds: float, *, now: float | None = None) -> None:
        super().__init__(wall_seconds, command_seconds)
        self._now = time.monotonic() if now is None else now
        self.started = self._now

    def remaining(self) -> float:
        return self.wall_seconds - (self._now - self.started)

    def advance(self, seconds: float) -> None:
        self._now += float(seconds)
