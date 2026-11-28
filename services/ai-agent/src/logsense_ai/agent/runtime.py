"""Run budgets and the step trace.

Two things separate an agent runtime from a prompt chain: a **hard ceiling** on what
one request may consume, and a **trace** of what it actually did.

The budget is enforced in code, not asked for in a prompt. A model cannot be
instructed into fiscal restraint; one pathological question must not be able to spend
a day's margin.

The trace is the Glass Box. When a plant head asks "why did it say that?", the answer
is a list of steps with their arguments, results, timings and costs — not a shrug.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from logsense_ai.llm.base import LlmUsage


class StepType(StrEnum):
    UNDERSTAND = "UNDERSTAND"
    TOOL_CALL = "TOOL_CALL"
    COMPOSE = "COMPOSE"
    VERIFY = "VERIFY"


class RunStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"


@dataclass(slots=True)
class Budget:
    """A hard ceiling per run. Exceeding any dimension ends the run gracefully.

    Graceful matters: the agent returns what it has, labelled as partial. A truncated
    answer presented as complete would be worse than no answer at all.
    """

    max_steps: int = 12
    max_tokens: int = 60_000
    max_cost_inr: float = 8.0
    deadline_seconds: float = 25.0

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps must be at least 1")


@dataclass(slots=True)
class AgentStep:
    seq: int
    type: StepType
    name: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    summary: str | None = None
    error: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    cost_inr: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "type": self.type.value,
            "name": self.name,
            "arguments": self.arguments,
            "summary": self.summary,
            "error": self.error,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "latency_ms": self.latency_ms,
            "cost_inr": round(self.cost_inr, 6),
        }


class BudgetExceeded(RuntimeError):
    """Raised when a run hits a ceiling. Callers return a partial answer."""

    def __init__(self, dimension: str) -> None:
        super().__init__(f"Run budget exceeded: {dimension}")
        self.dimension = dimension


@dataclass(slots=True)
class AgentRun:
    """One agent invocation, with its budget and its trace."""

    budget: Budget = field(default_factory=Budget)
    status: RunStatus = RunStatus.SUCCEEDED
    steps: list[AgentStep] = field(default_factory=list)
    started_at: float = field(default_factory=time.perf_counter)
    budget_dimension: str | None = None

    # -- accounting -----------------------------------------------------------------

    @property
    def total_input_tokens(self) -> int:
        return sum(s.input_tokens for s in self.steps)

    @property
    def total_output_tokens(self) -> int:
        return sum(s.output_tokens for s in self.steps)

    @property
    def total_cost_inr(self) -> float:
        return round(sum(s.cost_inr for s in self.steps), 6)

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started_at) * 1000)

    @property
    def tool_names(self) -> list[str]:
        seen: list[str] = []
        for s in self.steps:
            if s.type is StepType.TOOL_CALL and s.name and s.name not in seen:
                seen.append(s.name)
        return seen

    # -- control --------------------------------------------------------------------

    def check_budget(self) -> None:
        """Raise if any ceiling is reached. Called before each new step."""
        b = self.budget
        if len(self.steps) >= b.max_steps:
            self._exceed("max_steps")
        if self.total_input_tokens + self.total_output_tokens >= b.max_tokens:
            self._exceed("max_tokens")
        if self.total_cost_inr >= b.max_cost_inr:
            self._exceed("max_cost_inr")
        if (time.perf_counter() - self.started_at) >= b.deadline_seconds:
            self._exceed("deadline_seconds")

    def _exceed(self, dimension: str) -> None:
        self.status = RunStatus.BUDGET_EXCEEDED
        self.budget_dimension = dimension
        raise BudgetExceeded(dimension)

    def has_budget(self) -> bool:
        """Non-raising form, for loop conditions."""
        try:
            self.check_budget()
        except BudgetExceeded:
            return False
        return True

    # -- recording ------------------------------------------------------------------

    def record(
        self,
        step_type: StepType,
        *,
        name: str | None = None,
        arguments: dict[str, Any] | None = None,
        summary: str | None = None,
        error: str | None = None,
        usage: LlmUsage | None = None,
        latency_ms: int = 0,
    ) -> AgentStep:
        step = AgentStep(
            seq=len(self.steps) + 1,
            type=step_type,
            name=name,
            arguments=arguments or {},
            summary=summary,
            error=error,
            latency_ms=latency_ms,
        )
        if usage is not None:
            step.model = usage.model
            step.input_tokens = usage.input_tokens
            step.output_tokens = usage.output_tokens
            step.latency_ms = usage.latency_ms or latency_ms
            step.cost_inr = usage.cost_inr
        self.steps.append(step)
        return step

    def trace(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.steps]
