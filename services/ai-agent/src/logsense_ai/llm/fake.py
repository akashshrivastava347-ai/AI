"""Deterministic in-memory adapter.

Used by the entire test suite and by ``--provider fake`` so the pipeline is
reviewable without an API key, without network, and without cost. CI never calls a
live provider: tests that do are slow, flaky, and fail during someone else's incident.

The fake is rule-based, not random. Same input always yields the same extraction,
which is what makes assertions about routing and confidence meaningful.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from pydantic import ValidationError

from logsense_ai.llm.base import LlmError, LlmResponse, LlmUsage, T

# Minimal knowledge the fake needs to imitate a competent extractor on the kinds of
# messages this product actually receives.
_FAILURE_PATTERNS: list[tuple[str, str]] = [
    (r"\b(brng|bearing|beyring|बेयरिंग|बेअरिंग)\b", "Bearing Failure"),
    (r"\b(belt|बेल्ट)\b", "Belt Failure"),
    (r"\b(vfd|drive|ड्राइव)\b", "VFD Trip"),
    (r"\b(motor|mtr|मोटर)\s*(burn|jam|hot|fail)", "Motor Failure"),
    (r"\b(seal|leak|leakage|रिसाव)\b", "Seal Leak"),
    (r"\b(sensor|प्रॉक्सी|proximity|prox)\b", "Sensor Fault"),
    (r"\b(overheat|heating|garam|गरम)\b", "Overheating"),
    (r"\b(oil|lubric|grease)\b", "Lubrication Issue"),
]

_ACTION_PATTERNS: list[tuple[str, str]] = [
    (r"\b(replac|change|badl|बदल|चेंज)\w*", "Component replaced"),
    (r"\b(clean|saaf|साफ)\w*", "Cleaned"),
    (r"\b(tight|kas|कस)\w*", "Tightened"),
    (r"\b(align|algn|अलाइन)\w*", "Alignment checked"),
    (r"\b(reset|restart)\w*", "Reset"),
    (r"\b(repair|marammat|मरम्मत)\w*", "Repaired"),
    (r"\b(lagaya|lagayi|laga|install|fit)\w*", "Component installed"),
    (r"\b(nikala|remov)\w*", "Component removed"),
]

# Part codes as technicians actually write them: 6205ZZ, 6205 ZZ, SKF-6205.
_PART_RE = re.compile(r"\b([A-Z]{0,3}-?\d{4,5}\s?[A-Z]{0,3})\b", re.IGNORECASE)

# A bare "l" only qualifies as a line marker when a digit follows, so the "l" in
# "seal leakage" is not mistaken for "Line".
_LINE_QUAL = r"(?:lines?|l(?=\s*-?\s*\d)|लाइन|utilities|utility|util)\s*-?\s*\d*"
_MACHINE_NOUN = (
    r"(?:motor|mtr|conveyor|conv|pump|compressor|fan|blower|gearbox|gbx|vfd"
    r"|capping|filling|packing|labeller"
    r"|मोटर|पंप|कन्वेयर|कैपिंग|फिलिंग|पैकिंग|कंप्रेसर)"
)
# The trailing-noun group lets "line 2 capping motor" capture in full rather than
# stopping at the first noun. The reverse form's gap is kept tight so a phrase like
# "MTR brng noise L3" cannot be swallowed whole as one machine name.
_MACHINE_RE = re.compile(
    rf"({_LINE_QUAL}[^,.;]{{0,20}}?{_MACHINE_NOUN}(?:\s+{_MACHINE_NOUN})?"
    rf"|{_MACHINE_NOUN}(?:\s+{_MACHINE_NOUN})?[^,.;]{{0,8}}?{_LINE_QUAL})",
    re.IGNORECASE,
)


def _first_match(text: str, patterns: list[tuple[str, str]]) -> str | None:
    for pattern, value in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return value
    return None


def default_extractor(user_prompt: str) -> dict:
    """Imitate an extraction good enough to exercise every downstream branch."""
    from logsense_ai.extraction.dictionary import expand_shorthand, parse_downtime_hours

    # The prompt carries the raw message inside a fenced block; pull it back out.
    fenced = re.search(r"<<<MESSAGE\n(.*?)\n>>>", user_prompt, re.DOTALL)
    text = fenced.group(1) if fenced else user_prompt
    expanded = expand_shorthand(text)

    machine_match = _MACHINE_RE.search(text)
    machine_text = machine_match.group(1).strip() if machine_match else None

    failure_mode = _first_match(expanded, _FAILURE_PATTERNS)
    action = _first_match(expanded, _ACTION_PATTERNS)
    downtime = parse_downtime_hours(text)
    parts = [p.strip().upper().replace(" ", "") for p in _PART_RE.findall(text)]

    confidence = {
        "machine_text": 0.94 if machine_text else 0.0,
        "failure_mode": 0.93 if failure_mode else 0.0,
        "action": 0.88 if action else 0.0,
        "parts": 0.91 if parts else 0.0,
        "downtime_hours": 0.90 if downtime is not None else 0.0,
        "occurred_on": 0.0,
    }

    return {
        "occurred_on": None,
        "machine_text": machine_text,
        "failure_mode": failure_mode,
        "action": action,
        "parts": parts,
        "downtime_hours": downtime,
        "technician": None,
        "kind": "BREAKDOWN",
        "field_confidence": confidence,
    }


def understand_question(user_prompt: str) -> dict:
    """Imitate query understanding, reusing the production heuristic.

    Deliberately delegates to the same keyword classifier the Copilot falls back to
    during a provider outage, so the offline path exercises real code rather than a
    second, divergent implementation that could drift.
    """
    from logsense_ai.agent.copilot import _heuristic_understanding

    fenced = re.search(r"<<<DATA\n(.*?)\n>>>", user_prompt, re.DOTALL)
    question = fenced.group(1) if fenced else user_prompt
    return _heuristic_understanding(question).model_dump(mode="json")


def _coverage_text(block: dict) -> str:
    coverage = block.get("coverage") or {}
    considered = coverage.get("considered", 0)
    with_value = coverage.get("with_value", 0)
    return f"{considered} records · {with_value}/{considered} with a value"


def compose_answer(user_prompt: str) -> dict:
    """Build grounded answer blocks from the TOOL_RESULTS in the prompt.

    Every number is copied out of the tool output, exactly as a well-behaved model
    would, so the offline path produces answers that genuinely pass the guardrail
    instead of being waved through.
    """
    match = re.search(
        r"TOOL_RESULTS \(the ONLY permitted source of numbers\):\n(\{.*?\})\n\nQuestion:",
        user_prompt,
        re.DOTALL,
    )
    if not match:
        return {"blocks": [{"label": "SUMMARY", "text": "No tool output was provided."}]}

    try:
        results = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {"blocks": [{"label": "SUMMARY", "text": "Tool output was unreadable."}]}

    blocks: list[dict] = []

    counts = results.get("record_counts", {}).get("values", {})
    downtime = results.get("downtime_stats", {}).get("values", {})
    kpis = results.get("reliability_kpis", {}).get("values", {})
    history = results.get("machine_history", {}).get("values", {})
    pareto = results.get("failure_pareto", {}).get("values", {})
    parts = results.get("part_usage", {}).get("values", {})
    tops = results.get("top_machines", {}).get("values", {})
    cost = results.get("downtime_cost", {}).get("values", {})

    record_count = counts.get("record_count", history.get("returned", 0))

    # "Total downtime 0 hours" is a claim about the PLANT; "no records" is a claim
    # about the DATA. Reporting the first when the second is true tells a maintenance
    # manager their line ran perfectly, which is the opposite of the truth.
    any_evidence = any(
        (results.get(tool, {}).get("record_ids") or [])
        for tool in (
            "record_counts",
            "downtime_stats",
            "machine_history",
            "reliability_kpis",
            "part_usage",
            "failure_pareto",
            "top_machines",
            "downtime_cost",
        )
    )
    if not any_evidence and not record_count:
        return {
            "blocks": [
                {
                    "label": "SUMMARY",
                    "text": (
                        "No maintenance records match this question, so there is nothing "
                        "to report. This means no data, not zero downtime."
                    ),
                }
            ]
        }

    if record_count:
        blocks.append(
            {
                "label": "SUMMARY",
                "text": f"Found {record_count} maintenance records matching this question.",
            }
        )

    if downtime.get("total_downtime_hours") is not None and downtime.get("record_count"):
        blocks.append(
            {
                "label": "CALCULATED",
                "text": (
                    f"Total downtime {downtime['total_downtime_hours']} hours"
                    + (
                        f", mean {downtime['mean_downtime_hours']} hours per event"
                        if downtime.get("mean_downtime_hours") is not None
                        else ""
                    )
                    + "."
                ),
                "tool": "downtime_stats",
                "coverage": _coverage_text(results.get("downtime_stats", {})),
            }
        )

    if kpis.get("mtbf_days") is not None:
        blocks.append(
            {
                "label": "CALCULATED",
                "text": (
                    f"Mean interval between breakdowns {kpis['mtbf_days']} days "
                    f"over {kpis.get('breakdown_count', 0)} breakdowns"
                    + (
                        f"; mean repair time {kpis['mttr_hours']} hours."
                        if kpis.get("mttr_hours") is not None
                        else "."
                    )
                ),
                "tool": "reliability_kpis",
                "coverage": _coverage_text(results.get("reliability_kpis", {})),
            }
        )

    if cost.get("estimated_cost_inr"):
        blocks.append(
            {
                "label": "CALCULATED",
                "text": (
                    f"At this plant's rate of {cost['cost_per_hour_inr']} per hour, "
                    f"{cost['total_downtime_hours']} hours of downtime is "
                    f"{cost['estimated_cost_inr']} rupees."
                ),
                "tool": "downtime_cost",
                "coverage": _coverage_text(results.get("downtime_cost", {})),
            }
        )

    if parts.get("total_uses"):
        machines = ", ".join(
            f"{row['machine_name']} ({row['uses']} uses, {row['share_percent']}%)"
            for row in parts.get("machines", [])[:4]
        )
        blocks.append(
            {
                "label": "CALCULATED",
                "text": (
                    f"Part {parts['part_code']} used {parts['total_uses']} times: {machines}."
                ),
                "tool": "part_usage",
                "coverage": _coverage_text(results.get("part_usage", {})),
            }
        )

    if pareto.get("pareto"):
        top = ", ".join(
            f"{row['failure_mode']} ({row['count']} events, {row['share_percent']}%)"
            for row in pareto["pareto"][:3]
        )
        blocks.append(
            {
                "label": "CALCULATED",
                "text": f"Most frequent failure modes: {top}.",
                "tool": "failure_pareto",
                "coverage": _coverage_text(results.get("failure_pareto", {})),
            }
        )

    if tops.get("machines"):
        ranked = ", ".join(
            f"{row['machine_name']} ({row['downtime_hours']} hours, "
            f"{row['breakdown_count']} breakdowns)"
            for row in tops["machines"][:3]
        )
        blocks.append(
            {
                "label": "CALCULATED",
                "text": f"Ranked by {tops.get('metric', 'downtime')}: {ranked}.",
                "tool": "top_machines",
                "coverage": _coverage_text(results.get("top_machines", {})),
            }
        )

    rows = history.get("records") or []
    if rows:
        lines = [
            f"- {row.get('occurred_on') or 'undated'}: "
            f"{row.get('failure_mode') or 'unspecified'}"
            f"{' — ' + row['action'] if row.get('action') else ''}"
            for row in rows[:5]
        ]
        blocks.append(
            {
                "label": "FACT",
                "text": "Recent records:\n" + "\n".join(lines),
                "citations": [
                    {"record_id": row["record_id"]} for row in rows[:5] if row.get("record_id")
                ],
            }
        )

    # A regular recurrence is worth flagging, but only ever as a hypothesis, and with
    # no numbers of its own — exactly what the guardrail enforces.
    intervals = kpis.get("intervals_days") or []
    if len(intervals) >= 2 and max(intervals) - min(intervals) <= max(intervals) * 0.35:
        blocks.append(
            {
                "label": "HYPOTHESIS",
                "text": (
                    "The intervals between these failures are regular, which can indicate "
                    "a wear-driven or alignment-related cause rather than random failure."
                ),
                "confidence": "POSSIBLE",
            }
        )

    if not blocks:
        blocks.append({"label": "SUMMARY", "text": "No maintenance records matched this question."})
    return {"blocks": blocks}


def hallucinating_composer(user_prompt: str) -> dict:
    """Compose an answer containing invented figures.

    Used to prove the numeric guardrail actually fires. A guardrail that has never
    been shown to reject anything is an assumption, not a control.
    """
    return {
        "blocks": [
            {
                "label": "CALCULATED",
                "text": "Total downtime was 999.9 hours across 4242 records.",
                "tool": "downtime_stats",
                "coverage": "made up",
            },
            {
                "label": "FACT",
                "text": "The motor failed 77 times last quarter.",
                "citations": [{"record_id": "does-not-exist"}],
            },
            {
                "label": "SUMMARY",
                "text": "Failures happen because of poor lubrication.",
            },
        ]
    }


class FakeLlmClient:
    """Rule-based stand-in for a real provider.

    Dispatches on the requested schema, so one adapter serves extraction, query
    understanding, planning and answer composition.
    """

    def __init__(
        self,
        extractor: Callable[[str], dict] | None = None,
        *,
        model: str = "fake-extract-v1",
        fail_times: int = 0,
        composer: Callable[[str], dict] | None = None,
    ) -> None:
        self._extractor = extractor or default_extractor
        self._composer = composer or compose_answer
        self._model = model
        # Lets tests exercise the retry and degradation paths deterministically.
        self._fail_times = fail_times
        self.calls: list[tuple[str, str]] = []

    def _payload_for(self, schema_name: str, user: str) -> dict:
        if schema_name == "QueryUnderstanding":
            return understand_question(user)
        if schema_name == "ComposedAnswer":
            return self._composer(user)
        if schema_name == "_PlannedCalls":
            # Empty plan: the Copilot then uses its per-intent default, which is the
            # deterministic path worth exercising offline.
            return {"calls": []}
        return self._extractor(user)

    def complete_json(
        self,
        *,
        system: str,
        user: str,
        schema: type[T],
        model: str | None = None,
        temperature: float = 0.0,
    ) -> LlmResponse[T]:
        self.calls.append((system, user))

        if self._fail_times > 0:
            self._fail_times -= 1
            raise LlmError("fake provider outage", retryable=True)

        payload = self._payload_for(schema.__name__, user)
        raw_text = json.dumps(payload, default=str)
        try:
            parsed = schema.model_validate(payload)
        except ValidationError as exc:  # pragma: no cover - guards fake misconfiguration
            raise LlmError(f"fake produced schema-invalid output: {exc}", retryable=False) from exc

        return LlmResponse(
            parsed=parsed,
            usage=LlmUsage(
                model=model or self._model,
                input_tokens=len(user) // 4,
                output_tokens=len(raw_text) // 4,
                latency_ms=1,
                cost_inr=0.0,
            ),
            raw_text=raw_text,
        )
