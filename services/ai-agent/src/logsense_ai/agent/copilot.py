"""The Reliability Copilot.

    question -> understand -> plan -> tools -> compose -> VERIFY -> answer

Understanding and composition are the model's work; planning is constrained to the
registry; the tools are pure SQL; verification is deterministic and mandatory.

The Copilot is strictly **read-only**. It answers questions and never writes a record,
an alias or a document. Agent write paths go through a proposal a human approves —
that is a separate story, and keeping this one read-only means a hostile question
cannot change the plant's data.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from logsense_ai.agent import guardrail
from logsense_ai.agent.prompts import (
    COMPOSE_SYSTEM,
    PLAN_SYSTEM,
    UNDERSTAND_SYSTEM,
    build_compose_prompt,
    build_plan_prompt,
    build_understand_prompt,
)
from logsense_ai.agent.runtime import AgentRun, Budget, BudgetExceeded, StepType
from logsense_ai.agent.schemas import (
    AnswerBlock,
    AssistantAnswer,
    BlockLabel,
    Citation,
    ComposedAnswer,
    Intent,
    QueryUnderstanding,
)
from logsense_ai.agent.tools import ToolCall, ToolExecutor
from logsense_ai.analytics.service import AnalyticsService
from logsense_ai.config import Settings, get_settings
from logsense_ai.domain.models import MaintenanceRecord, RawRecord
from logsense_ai.llm.base import LlmClient, LlmError
from logsense_ai.resolution.resolver import MachineResolver

logger = logging.getLogger(__name__)

OUT_OF_SCOPE_REPLY = (
    "I can only answer questions about this plant's maintenance history — breakdowns, "
    "downtime, failure patterns, spare-part usage and machine history. I cannot answer "
    'this one. Try asking something like: "Line 3 ke conveyor motor pe pichle 2 saal '
    'mein kya kya hua?" or "total downtime for bearing failures last year".'
)

# Default tool plans per intent. Used when planning is skipped or the model's plan is
# unusable, so a question still gets a competent answer rather than an apology.
_FALLBACK_PLANS: dict[Intent, list[str]] = {
    Intent.MACHINE_HISTORY: ["machine_history", "record_counts", "downtime_stats"],
    Intent.STAT_QUERY: ["downtime_stats", "record_counts"],
    Intent.REPEATED_FAILURES: ["reliability_kpis", "machine_history"],
    Intent.PART_USAGE: ["part_usage"],
    Intent.TOP_MACHINES: ["top_machines"],
    Intent.FAILURE_BREAKDOWN: ["failure_pareto", "record_counts"],
    Intent.DOWNTIME_COST: ["downtime_cost"],
    Intent.ROOT_CAUSE_INVESTIGATION: [
        "reliability_kpis",
        "machine_history",
        "failure_pareto",
        "downtime_stats",
    ],
}


class _PlannedCalls(BaseModel):
    """Schema for the planning step's reply."""

    calls: list[dict[str, Any]] = Field(default_factory=list)


class Copilot:
    def __init__(
        self,
        session: Session,
        llm: LlmClient,
        *,
        settings: Settings | None = None,
        budget: Budget | None = None,
    ) -> None:
        self._session = session
        self._settings = settings or get_settings()
        self._llm = llm
        self._analytics = AnalyticsService(session)
        self._resolver = MachineResolver(session, fuzzy_floor=self._settings.fuzzy_match_floor)
        self._budget = budget or Budget()

    # -- public ---------------------------------------------------------------------

    def ask(self, question: str, *, plant_id: str) -> tuple[AssistantAnswer, AgentRun]:
        """Answer one question. Returns the answer and its replayable trace."""
        run = AgentRun(budget=self._budget)

        understanding = self._understand(question, run)
        if understanding.intent is Intent.OUT_OF_SCOPE:
            return self._out_of_scope(question, understanding, run), run

        machine_id, machine_name = self._resolve_machine(understanding, plant_id)

        executor = ToolExecutor(self._analytics, plant_id=plant_id)
        self._run_tools(question, understanding, executor, run, machine_id)

        tool_results = executor.successful_results()
        citations = self._build_citations(executor.collected_record_ids())

        blocks, degraded, reason = self._compose(
            question, understanding, machine_name, tool_results, citations, run
        )

        # Verification is mandatory and deterministic. It runs on every answer,
        # including the degraded one, so no path reaches a user unchecked.
        valid_ids = {c.record_id for c in citations}
        report = guardrail.verify(blocks, tool_results=tool_results, valid_record_ids=valid_ids)
        run.record(
            StepType.VERIFY,
            name="guardrail",
            summary=(
                f"{len(report.blocks)} blocks kept; "
                f"{len(report.actions)} action(s): {', '.join(report.actions) or 'none'}"
            ),
        )

        final_blocks = report.blocks

        # A hypothesis with no surviving evidence is the one output this product must
        # never produce: it reads as a conclusion while resting on nothing. If
        # verification removed all the grounded content, restore the deterministic
        # figures ahead of whatever speculation survived.
        #
        # "No records matched" is a different case entirely. There a SUMMARY-only
        # answer is the CORRECT answer, so it is neither restored nor marked degraded —
        # there is nothing to restore and nothing went wrong.
        has_evidence = any((payload.get("record_ids") or []) for payload in tool_results.values())
        has_grounded = any(
            b.label in {BlockLabel.FACT, BlockLabel.CALCULATED} for b in final_blocks
        )
        if not final_blocks or (not has_grounded and has_evidence):
            if final_blocks:
                logger.warning("verification left no grounded blocks; restoring computed figures")
            else:
                logger.warning("all composed blocks failed verification; using fallback")
            deterministic = guardrail.fallback_blocks(tool_results, citations)
            # Keep any surviving hypothesis, but only behind real evidence.
            survivors = [b for b in final_blocks if b.label is BlockLabel.HYPOTHESIS]
            final_blocks = deterministic + survivors
            degraded = True
            reason = reason or "generated answer failed verification"

        answer = AssistantAnswer(
            question=question,
            intent=understanding.intent,
            language=understanding.language,
            blocks=final_blocks,
            machine_id=machine_id,
            machine_name=machine_name,
            tools_used=run.tool_names,
            citation_count=sum(len(b.citations) for b in final_blocks),
            guardrail_actions=report.actions,
            degraded=degraded,
            degraded_reason=reason,
            input_tokens=run.total_input_tokens,
            output_tokens=run.total_output_tokens,
            latency_ms=run.elapsed_ms,
            cost_inr=run.total_cost_inr,
            steps=len(run.steps),
        )
        return answer, run

    # -- stages ---------------------------------------------------------------------

    def _understand(self, question: str, run: AgentRun) -> QueryUnderstanding:
        """Classify intent and extract entities. Falls back to a keyword heuristic."""
        try:
            run.check_budget()
            response = self._llm.complete_json(
                system=UNDERSTAND_SYSTEM,
                user=build_understand_prompt(question),
                schema=QueryUnderstanding,
                model=self._settings.llm_model_extract,
            )
            run.record(
                StepType.UNDERSTAND,
                name="query_understanding",
                summary=f"intent={response.parsed.intent.value}",
                usage=response.usage,
            )
            return response.parsed
        except (LlmError, ValidationError, BudgetExceeded) as exc:
            # A provider outage must not make the assistant useless; a keyword guess
            # plus deterministic tools still answers most real questions.
            logger.warning("query understanding unavailable (%s); using heuristic", exc)
            run.record(
                StepType.UNDERSTAND,
                name="query_understanding",
                error=str(exc),
                summary="heuristic fallback",
            )
            return _heuristic_understanding(question)

    def _resolve_machine(
        self, understanding: QueryUnderstanding, plant_id: str
    ) -> tuple[str | None, str | None]:
        if not understanding.machine_text:
            return None, None
        outcome = self._resolver.resolve(understanding.machine_text, plant_id=plant_id)
        if not outcome.resolved:
            return None, None
        machine = outcome.candidates[0] if outcome.candidates else None
        return outcome.machine_id, machine.machine_name if machine else None

    def _run_tools(
        self,
        question: str,
        understanding: QueryUnderstanding,
        executor: ToolExecutor,
        run: AgentRun,
        machine_id: str | None,
    ) -> None:
        planned = self._plan(question, understanding, run)

        shared = {
            "machine_id": machine_id,
            "failure_mode": understanding.failure_mode,
            "line": understanding.line,
            "months_back": understanding.months_back,
        }
        shared = {k: v for k, v in shared.items() if v is not None}

        for call in planned:
            if not run.has_budget():
                logger.info("budget exhausted after %s steps", len(run.steps))
                break

            # Entities resolved from the question win over whatever the planner echoed:
            # the resolver has already mapped the machine to a real asset id.
            arguments = {**call.arguments, **shared}
            if call.name == "part_usage" and understanding.part_code:
                arguments["part_code"] = understanding.part_code

            started = time.perf_counter()
            outcome = executor.execute(ToolCall(call.name, arguments))
            latency = int((time.perf_counter() - started) * 1000)

            run.record(
                StepType.TOOL_CALL,
                name=outcome.name,
                arguments=arguments,
                summary=(f"{len(outcome.result.record_ids)} records" if outcome.result else None),
                error=outcome.error,
                latency_ms=latency,
            )

    def _plan(
        self, question: str, understanding: QueryUnderstanding, run: AgentRun
    ) -> list[ToolCall]:
        """Choose tools. The model may select, but only from the registry."""
        fallback = [
            ToolCall(name, {})
            for name in _FALLBACK_PLANS.get(
                understanding.intent, ["downtime_stats", "record_counts"]
            )
        ]
        try:
            run.check_budget()
            response = self._llm.complete_json(
                system=PLAN_SYSTEM,
                user=build_plan_prompt(question, understanding.model_dump(mode="json")),
                schema=_PlannedCalls,
                model=self._settings.llm_model_extract,
            )
            calls = [
                ToolCall(str(c.get("name")), dict(c.get("arguments") or {}))
                for c in response.parsed.calls
                if c.get("name")
            ]
            if not calls:
                return fallback
            # Capped so a runaway plan cannot consume the whole step budget.
            return calls[: max(1, self._budget.max_steps - 3)]
        except (LlmError, ValidationError, BudgetExceeded) as exc:
            logger.info("planning unavailable (%s); using intent default", exc)
            return fallback

    def _compose(
        self,
        question: str,
        understanding: QueryUnderstanding,
        machine_name: str | None,
        tool_results: dict[str, Any],
        citations: list[Citation],
        run: AgentRun,
    ) -> tuple[list[AnswerBlock], bool, str | None]:
        """Turn tool output into prose. Degrades to deterministic blocks on failure."""
        if not tool_results:
            return (
                [
                    AnswerBlock(
                        label=BlockLabel.SUMMARY,
                        text="No maintenance records matched this question.",
                    )
                ],
                False,
                None,
            )
        try:
            run.check_budget()
            response = self._llm.complete_json(
                system=COMPOSE_SYSTEM,
                user=build_compose_prompt(
                    question,
                    language=understanding.language,
                    machine_name=machine_name,
                    tool_results=tool_results,
                ),
                schema=ComposedAnswer,
                model=self._settings.llm_model_reason,
            )
            run.record(
                StepType.COMPOSE,
                name="answer_composition",
                summary=f"{len(response.parsed.blocks)} blocks",
                usage=response.usage,
            )
            blocks = response.parsed.blocks or guardrail.fallback_blocks(tool_results, citations)
            return blocks, False, None
        except (LlmError, ValidationError, BudgetExceeded) as exc:
            logger.warning("composition unavailable (%s); returning deterministic blocks", exc)
            run.record(StepType.COMPOSE, name="answer_composition", error=str(exc))
            reason = (
                f"budget exceeded ({exc.dimension})"
                if isinstance(exc, BudgetExceeded)
                else "AI composition unavailable; showing computed figures only"
            )
            return guardrail.fallback_blocks(tool_results, citations), True, reason

    # -- helpers --------------------------------------------------------------------

    def _build_citations(self, record_ids: list[str]) -> list[Citation]:
        """Build citations, each carrying the raw-record link for View Source."""
        if not record_ids:
            return []
        records = {
            r.id: r
            for r in self._session.query(MaintenanceRecord)
            .filter(MaintenanceRecord.id.in_(record_ids))
            .all()
        }
        raws = {
            r.id: r
            for r in self._session.query(RawRecord)
            .filter(RawRecord.id.in_([rec.raw_record_id for rec in records.values()] or ["-"]))
            .all()
        }

        citations: list[Citation] = []
        for rid in record_ids:
            record = records.get(rid)
            if record is None:
                continue
            raw = raws.get(record.raw_record_id)
            citations.append(
                Citation(
                    record_id=record.id,
                    raw_record_id=record.raw_record_id,
                    occurred_on=(record.occurred_on.isoformat() if record.occurred_on else None),
                    # The technician's own words, which is what makes a citation
                    # worth clicking.
                    excerpt=(raw.raw_text[:280] if raw else None),
                )
            )
        return citations

    def _out_of_scope(
        self, question: str, understanding: QueryUnderstanding, run: AgentRun
    ) -> AssistantAnswer:
        return AssistantAnswer(
            question=question,
            intent=Intent.OUT_OF_SCOPE,
            language=understanding.language,
            blocks=[AnswerBlock(label=BlockLabel.SUMMARY, text=OUT_OF_SCOPE_REPLY)],
            tools_used=[],
            input_tokens=run.total_input_tokens,
            output_tokens=run.total_output_tokens,
            latency_ms=run.elapsed_ms,
            cost_inr=run.total_cost_inr,
            steps=len(run.steps),
        )


# -- heuristic fallback -------------------------------------------------------------

_INTENT_KEYWORDS: list[tuple[Intent, tuple[str, ...]]] = [
    # Checked in order; the first match wins. Cost is first because a question about
    # money is unambiguous, but note its keywords are matched on WORD boundaries:
    # a bare substring "rs" would otherwise fire on "yea<rs>" and "wo<rs>t" and
    # misclassify most questions as cost queries.
    (Intent.DOWNTIME_COST, ("cost", "rupee", "rupees", "rs", "money", "paisa", "कीमत", "खर्च")),
    (
        Intent.PART_USAGE,
        ("part", "parts", "spare", "spares", "kahan lagi", "kahan use", "पुर्जा"),
    ),
    (
        Intent.REPEATED_FAILURES,
        (
            "how often",
            "recurring",
            "recurrence",
            "repeat",
            "repeatedly",
            "baar baar",
            "kitni baar",
            "interval",
            "बार",
        ),
    ),
    (
        Intent.TOP_MACHINES,
        ("worst", "top", "most problematic", "sabse", "zyada", "सबसे"),
    ),
    (
        Intent.FAILURE_BREAKDOWN,
        ("pareto", "which failure", "failure type", "breakdown type"),
    ),
    (
        Intent.ROOT_CAUSE_INVESTIGATION,
        ("why", "root cause", "kyun", "kyon", "क्यों", "कारण"),
    ),
    (
        Intent.STAT_QUERY,
        ("downtime", "total", "how much", "kitna", "average", "कुल", "डाउनटाइम"),
    ),
    (
        Intent.MACHINE_HISTORY,
        ("history", "kya hua", "kya kya", "what happened", "इतिहास", "क्या हुआ"),
    ),
]


def _matches_keyword(text: str, keyword: str) -> bool:
    """Whole-word keyword match, for Latin and Devanagari alike.

    ``\\b`` cannot be used: Devanagari vowel signs are not word characters, so a
    trailing ``\\b`` after "डाउनटाइम" never matches. Lookarounds on ``\\w`` behave
    correctly for both scripts.
    """
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text, re.IGNORECASE) is not None


# A question must show at least one maintenance signal before the heuristic will
# answer it. Without this gate, "what is the weather today" falls through to a default
# intent and gets a confident answer full of plant data — which is worse than a
# refusal, because it looks right.
_DOMAIN_SIGNALS: tuple[str, ...] = (
    "machine",
    "motor",
    "pump",
    "conveyor",
    "compressor",
    "gearbox",
    "bearing",
    "belt",
    "seal",
    "vfd",
    "sensor",
    "valve",
    "line",
    "plant",
    "downtime",
    "breakdown",
    "failure",
    "fail",
    "repair",
    "maintenance",
    "spare",
    "part",
    "fault",
    "stoppage",
    "mttr",
    "mtbf",
    "pareto",
    "history",
    "record",
    # Hinglish
    "kharab",
    "band",
    "brng",
    "mtr",
    "m/c",
    "ghante",
    "marammat",
    "badla",
    "lagi",
    "awaaz",
    "garam",
    "saaf",
    # Devanagari (Hindi / Marathi)
    "मशीन",
    "मोटर",
    "पंप",
    "कन्वेयर",
    "बेयरिंग",
    "बेअरिंग",
    "बंद",
    "खराब",
    "मरम्मत",
    "डाउनटाइम",
    "बिगाड",
    "दुरुस्ती",
    "कंप्रेसर",
    "बेल्ट",
    "पुर्जा",
)

# Part codes as technicians write them: 6205ZZ, 6205 ZZ, SKF-6205.
_PART_CODE_RE = re.compile(r"\b([A-Z]{0,3}-?\d{4,5}\s?[A-Z]{0,3})\b", re.IGNORECASE)

# Failure modes the heuristic can recognise, mapped to the canonical taxonomy value.
# Without this, "total downtime for bearing failures" silently returns downtime for
# EVERY failure — an answer that is wrong while looking perfectly reasonable.
_FAILURE_MODE_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("bearing", "brng", "brg", "बेयरिंग", "बेअरिंग"), "Bearing Failure"),
    (("belt", "बेल्ट"), "Belt Failure"),
    (("vfd", "drive trip", "ड्राइव"), "VFD Trip"),
    (("seal", "leak", "leakage", "गळती"), "Seal Leak"),
    (("sensor", "proximity", "सेंसर"), "Sensor Fault"),
    (("overheat", "overheating", "garam", "गरम"), "Overheating"),
    (("lubric", "grease", "oil"), "Lubrication Issue"),
    (("motor burn", "motor failure", "मोटर खराब"), "Motor Failure"),
)


def _heuristic_understanding(question: str) -> QueryUnderstanding:
    """Keyword classification used when the model is unavailable.

    Deliberately crude. Its job is to keep the deterministic tools reachable during a
    provider outage, not to match the model's accuracy — but it must still refuse a
    question it has no business answering.
    """
    lowered = question.lower()

    language = "en"
    if any("ऀ" <= ch <= "ॿ" for ch in question):
        language = "hi"
    elif any(k in lowered for k in ("kya", "kitna", "kahan", "kyun", "ka ", "ke ", "mein")):
        language = "hi-Latn"

    part_match = _PART_CODE_RE.search(question)
    part_code = part_match.group(1).strip().upper().replace(" ", "") if part_match else None

    # Refuse rather than answer irrelevantly. A part code counts as a signal on its own.
    if not part_code and not any(signal in lowered for signal in _DOMAIN_SIGNALS):
        return QueryUnderstanding(intent=Intent.OUT_OF_SCOPE, language=language)

    intent = Intent.PART_USAGE if part_code else Intent.MACHINE_HISTORY
    for candidate, keywords in _INTENT_KEYWORDS:
        if any(_matches_keyword(lowered, k) for k in keywords):
            intent = candidate
            break
    # An explicit part code outweighs a generic keyword: "where is 6205ZZ used" is a
    # part question even though it contains "used".
    if part_code and intent is Intent.MACHINE_HISTORY:
        intent = Intent.PART_USAGE

    months: int | None = None
    if any(k in lowered for k in ("2 saal", "two year", "last 2 year", "2 years")):
        months = 24
    elif any(k in lowered for k in ("is saal", "this year", "last year", "1 saal")):
        months = 12
    elif any(k in lowered for k in ("mahine", "month")):
        months = 1

    failure_mode: str | None = None
    for hints, canonical in _FAILURE_MODE_HINTS:
        if any(hint in lowered for hint in hints):
            failure_mode = canonical
            break

    # The question itself is passed as machine_text so the resolver gets a chance;
    # it refuses rather than guesses when nothing matches well.
    return QueryUnderstanding(
        intent=intent,
        machine_text=question[:300],
        failure_mode=failure_mode,
        part_code=part_code,
        months_back=months,
        language=language,
    )


def answer_to_dict(answer: AssistantAnswer) -> dict[str, Any]:
    """JSON-ready form, for the API and the CLI."""
    return json.loads(answer.model_dump_json())
