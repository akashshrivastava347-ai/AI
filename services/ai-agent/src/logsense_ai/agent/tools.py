"""The tool registry.

Every capability the agent has is declared here, and nothing else is reachable. Three
properties are enforced in code rather than requested in a prompt:

1. **Read-only.** No tool in this registry writes. The worst outcome of a hostile log
   line or a bad plan is a wasted query, never a mutation.
2. **Plant-scoped.** The caller's plant is injected by the executor, not supplied by
   the model, so a question cannot reach another tenant's data.
3. **Argument-clamped.** Limits are applied server-side regardless of what the model
   asks for. A model requesting 10,000 rows gets the maximum, not the request.

No tool executes free-form SQL. That is the difference between a bounded system and a
text-to-SQL engine pointed at production.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from logsense_ai.analytics.service import AnalyticsService, RecordFilter, StatResult

# Hard ceilings. These are not defaults to be overridden by the caller; they are the
# maximum the system will do for one tool call.
MAX_HISTORY_ROWS = 20
MAX_RANKING_ROWS = 10
MAX_MONTHS_BACK = 240


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    # Declared for prompt construction and validated before execution.
    parameters: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class ToolOutcome:
    name: str
    arguments: dict[str, Any]
    result: StatResult | None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.result is not None


class ToolError(ValueError):
    """An invalid tool call. Raised before execution, never after."""


TOOLS: dict[str, ToolSpec] = {
    "machine_history": ToolSpec(
        name="machine_history",
        description=(
            "Chronological maintenance records for a machine or plant, newest first. "
            "Use for 'what happened to X' questions."
        ),
        parameters={"machine_id": "optional", "months_back": "optional", "limit": "optional"},
    ),
    "downtime_stats": ToolSpec(
        name="downtime_stats",
        description=(
            "Total, mean and maximum downtime in hours, with coverage. Use for any "
            "'how much downtime' question."
        ),
        parameters={
            "machine_id": "optional",
            "failure_mode": "optional",
            "line": "optional",
            "months_back": "optional",
        },
    ),
    "record_counts": ToolSpec(
        name="record_counts",
        description="Record and breakdown counts and the date span they cover.",
        parameters={
            "machine_id": "optional",
            "failure_mode": "optional",
            "months_back": "optional",
        },
    ),
    "reliability_kpis": ToolSpec(
        name="reliability_kpis",
        description=(
            "MTTR in hours, MTBF in days and the intervals between breakdowns. Use for "
            "recurrence questions such as 'how often does this fail'."
        ),
        parameters={
            "machine_id": "optional",
            "failure_mode": "optional",
            "months_back": "optional",
        },
    ),
    "failure_pareto": ToolSpec(
        name="failure_pareto",
        description="Failure modes ranked by frequency with cumulative share.",
        parameters={"machine_id": "optional", "line": "optional", "months_back": "optional"},
    ),
    "top_machines": ToolSpec(
        name="top_machines",
        description="Machines ranked by downtime, breakdowns or record count.",
        parameters={"metric": "downtime|breakdowns|records", "months_back": "optional"},
    ),
    "part_usage": ToolSpec(
        name="part_usage",
        description=(
            "Where a part has been consumed, its share per machine and the mean "
            "replacement interval. Use for 'where is part X used'."
        ),
        parameters={"part_code": "required", "months_back": "optional"},
    ),
    "downtime_cost": ToolSpec(
        name="downtime_cost",
        description=(
            "Downtime converted to rupees using the plant's own configured rate. Use "
            "only when the question asks about cost or money."
        ),
        parameters={
            "machine_id": "optional",
            "failure_mode": "optional",
            "months_back": "optional",
        },
    ),
}


def tool_catalogue() -> str:
    """Render the registry for the prompt. Stable text, so it stays cacheable."""
    lines: list[str] = []
    for spec in TOOLS.values():
        params = ", ".join(f"{k} ({v})" for k, v in spec.parameters.items()) or "none"
        lines.append(f"- {spec.name}({params}): {spec.description}")
    return "\n".join(lines)


class ToolExecutor:
    """Validates and runs tool calls against the deterministic analytics layer."""

    def __init__(self, analytics: AnalyticsService, *, plant_id: str) -> None:
        self._analytics = analytics
        # Injected, never taken from the model. This is the tenancy boundary.
        self._plant_id = plant_id
        self.calls: list[ToolOutcome] = []

    # -- argument handling ----------------------------------------------------------

    def _filter(self, args: dict[str, Any]) -> RecordFilter:
        months = args.get("months_back")
        if months is not None:
            try:
                months = max(1, min(int(months), MAX_MONTHS_BACK))
            except (TypeError, ValueError):
                months = None

        base = {
            "machine_id": args.get("machine_id") or None,
            "failure_mode": args.get("failure_mode") or None,
            "line": args.get("line") or None,
        }
        if months:
            return RecordFilter.for_months(self._plant_id, months, **base)
        return RecordFilter(plant_id=self._plant_id, **base)

    @staticmethod
    def _clamp(value: Any, default: int, maximum: int) -> int:
        try:
            return max(1, min(int(value), maximum))
        except (TypeError, ValueError):
            return default

    # -- execution ------------------------------------------------------------------

    def execute(self, call: ToolCall) -> ToolOutcome:
        """Run one tool call. Invalid calls become a recorded error, not an exception.

        A bad plan should cost the agent a step and a note it can react to, not crash
        the request — the user still deserves whatever answer the rest of the data
        supports.
        """
        if call.name not in TOOLS:
            outcome = ToolOutcome(
                call.name,
                call.arguments,
                None,
                error=f"Unknown tool {call.name!r}. Available: {', '.join(TOOLS)}.",
            )
            self.calls.append(outcome)
            return outcome

        args = dict(call.arguments or {})
        try:
            result = self._dispatch(call.name, args)
            outcome = ToolOutcome(call.name, args, result)
        except ToolError as exc:
            outcome = ToolOutcome(call.name, args, None, error=str(exc))
        except Exception as exc:  # defensive: a tool bug must not 500 the request
            outcome = ToolOutcome(call.name, args, None, error=f"{type(exc).__name__}: {exc}")

        self.calls.append(outcome)
        return outcome

    def _dispatch(self, name: str, args: dict[str, Any]) -> StatResult:
        handlers: dict[str, Callable[[], StatResult]] = {
            "machine_history": lambda: self._analytics.machine_history(
                self._filter(args),
                limit=self._clamp(args.get("limit"), 10, MAX_HISTORY_ROWS),
            ),
            "downtime_stats": lambda: self._analytics.downtime(self._filter(args)),
            "record_counts": lambda: self._analytics.counts(self._filter(args)),
            "reliability_kpis": lambda: self._analytics.kpis(self._filter(args)),
            "failure_pareto": lambda: self._analytics.failure_pareto(
                self._filter(args),
                limit=self._clamp(args.get("limit"), 10, MAX_RANKING_ROWS),
            ),
            "top_machines": lambda: self._analytics.top_machines(
                self._filter(args),
                metric=self._metric(args),
                limit=self._clamp(args.get("limit"), 5, MAX_RANKING_ROWS),
            ),
            "part_usage": lambda: self._analytics.part_usage(
                self._filter(args), self._required(args, "part_code")
            ),
            "downtime_cost": lambda: self._analytics.downtime_cost(self._filter(args)),
        }
        return handlers[name]()

    @staticmethod
    def _metric(args: dict[str, Any]) -> str:
        metric = str(args.get("metric") or "downtime").lower()
        if metric not in {"downtime", "breakdowns", "records"}:
            raise ToolError(f"Invalid metric {metric!r}. Use downtime, breakdowns or records.")
        return metric

    @staticmethod
    def _required(args: dict[str, Any], key: str) -> str:
        value = args.get(key)
        if not value or not str(value).strip():
            raise ToolError(f"Tool requires {key!r}.")
        return str(value).strip()

    # -- evidence -------------------------------------------------------------------

    def collected_record_ids(self) -> list[str]:
        """Every record any successful tool touched — the citable evidence set."""
        seen: list[str] = []
        for outcome in self.calls:
            if outcome.result is None:
                continue
            for rid in outcome.result.record_ids:
                if rid not in seen:
                    seen.append(rid)
        return seen

    def successful_results(self) -> dict[str, dict[str, Any]]:
        """Tool outputs keyed by name, for prompt injection and numeric verification."""
        out: dict[str, dict[str, Any]] = {}
        for outcome in self.calls:
            if outcome.result is not None:
                out[outcome.name] = outcome.result.to_dict()
        return out
