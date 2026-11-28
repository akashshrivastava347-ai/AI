"""The Copilot, its tool registry and its budget.

End-to-end: a question in, a verified answer out, against the deterministic adapter.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from logsense_ai.agent import Copilot
from logsense_ai.agent.runtime import AgentRun, Budget, BudgetExceeded, StepType
from logsense_ai.agent.schemas import BlockLabel, Intent
from logsense_ai.agent.tools import TOOLS, ToolCall, ToolExecutor
from logsense_ai.analytics import AnalyticsService
from logsense_ai.config import Settings
from logsense_ai.domain.enums import RecordKind, RecordSource
from logsense_ai.domain.models import Machine, MaintenanceRecord, Plant, RawRecord
from logsense_ai.llm.fake import FakeLlmClient, hallucinating_composer


@pytest.fixture
def history(session: Session, plant: Plant) -> None:
    """Realistic recent history: a recurring bearing failure plus two other machines."""
    machines = {
        m.asset_code: m
        for m in session.scalars(select(Machine).where(Machine.plant_id == plant.id))
    }
    rows = [
        ("CONV-L3-MTR-01", 30, "Bearing Failure", ["6205ZZ"], 4.2),
        ("CONV-L3-MTR-01", 122, "Bearing Failure", ["6205ZZ"], None),
        ("CONV-L3-MTR-01", 214, "Bearing Failure", ["6205ZZ"], 3.0),
        ("CONV-L3-MTR-01", 306, "Bearing Failure", ["6205ZZ"], 2.5),
        ("FILL-L1-PMP-01", 60, "Bearing Failure", ["6205ZZ"], 1.5),
        ("CAP-L2-MTR-01", 90, "VFD Trip", [], 0.5),
    ]
    for code, days_ago, mode, parts, downtime in rows:
        raw = RawRecord(
            tenant_id=plant.tenant_id,
            plant_id=plant.id,
            source=RecordSource.IMPORT,
            external_id=f"{code}-{days_ago}",
            raw_text=f"MTR brng noise {code}, replcd {parts[0] if parts else 'n/a'}",
        )
        session.add(raw)
        session.flush()
        session.add(
            MaintenanceRecord(
                tenant_id=plant.tenant_id,
                plant_id=plant.id,
                raw_record_id=raw.id,
                machine_id=machines[code].id,
                occurred_on=date.today() - timedelta(days=days_ago),
                failure_mode=mode,
                action="Bearing replaced",
                parts=parts,
                downtime_hours=downtime,
                kind=RecordKind.BREAKDOWN,
            )
        )
    session.flush()


@pytest.fixture
def copilot(session: Session, settings: Settings) -> Copilot:
    return Copilot(session, FakeLlmClient(), settings=settings)


# --- intent classification ----------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Line 3 ke conveyor motor pe pichle 2 saal mein kya kya hua?", Intent.MACHINE_HISTORY),
        ("total downtime for bearing failures", Intent.STAT_QUERY),
        ("6205ZZ bearing kahan kahan lagi hai?", Intent.PART_USAGE),
        ("Line 3 conveyor motor kitni baar fail hua?", Intent.REPEATED_FAILURES),
        ("which machines are worst", Intent.TOP_MACHINES),
        ("कुल डाउनटाइम कितना है?", Intent.STAT_QUERY),
        ("why does the Line 3 motor keep failing", Intent.ROOT_CAUSE_INVESTIGATION),
    ],
)
def test_intent_classification(
    copilot: Copilot, plant: Plant, history: None, question: str, expected: Intent
) -> None:
    answer, _ = copilot.ask(question, plant_id=plant.id)
    assert answer.intent is expected


def test_short_keyword_does_not_match_inside_a_word(
    copilot: Copilot, plant: Plant, history: None
) -> None:
    """ "rs" must not fire on "yea<rs>" or "wo<rs>t" and turn everything into a cost query."""
    for question in ("total downtime last 2 years", "which machines are worst"):
        answer, _ = copilot.ask(question, plant_id=plant.id)
        assert answer.intent is not Intent.DOWNTIME_COST


def test_out_of_scope_question_is_refused(copilot: Copilot, plant: Plant, history: None) -> None:
    """An irrelevant confident answer is worse than a refusal: it looks right."""
    answer, _ = copilot.ask("what is the weather today", plant_id=plant.id)

    assert answer.intent is Intent.OUT_OF_SCOPE
    assert answer.tools_used == []
    assert "maintenance history" in answer.blocks[0].text


# --- grounded answers ---------------------------------------------------------------


def test_machine_history_answer_is_grounded_and_cited(
    copilot: Copilot, plant: Plant, history: None
) -> None:
    answer, _ = copilot.ask(
        "Line 3 ke conveyor motor pe pichle 2 saal mein kya kya hua?", plant_id=plant.id
    )

    assert answer.machine_name == "Line 3 Conveyor Motor"
    assert answer.citation_count > 0
    assert any(b.label is BlockLabel.FACT for b in answer.blocks)
    assert not answer.degraded


def test_reported_numbers_match_the_sql(
    copilot: Copilot, session: Session, plant: Plant, history: None
) -> None:
    """The product's whole credibility: the answer equals the query."""
    from logsense_ai.analytics.service import RecordFilter

    motor = session.scalars(select(Machine).where(Machine.asset_code == "CONV-L3-MTR-01")).one()
    expected = AnalyticsService(session).downtime(
        RecordFilter(plant_id=plant.id, machine_id=motor.id)
    )
    total = expected.values["total_downtime_hours"]

    answer, _ = copilot.ask("Line 3 conveyor motor total downtime", plant_id=plant.id)
    assert any(str(total) in b.text for b in answer.blocks)


def test_failure_mode_narrows_the_answer(
    copilot: Copilot, session: Session, plant: Plant, history: None
) -> None:
    """ "downtime for bearing failures" must exclude the VFD trip."""
    from logsense_ai.analytics.service import RecordFilter

    analytics = AnalyticsService(session)
    bearing_only = analytics.downtime(
        RecordFilter(plant_id=plant.id, failure_mode="Bearing Failure")
    ).values["total_downtime_hours"]
    everything = analytics.downtime(RecordFilter(plant_id=plant.id)).values["total_downtime_hours"]
    assert bearing_only != everything  # the fixture must make this distinguishable

    answer, _ = copilot.ask("total downtime for bearing failures", plant_id=plant.id)
    assert any(str(bearing_only) in b.text for b in answer.blocks)
    assert not any(str(everything) in b.text for b in answer.blocks)


def test_part_usage_reports_concentration(copilot: Copilot, plant: Plant, history: None) -> None:
    answer, _ = copilot.ask("6205ZZ bearing kahan kahan lagi hai?", plant_id=plant.id)

    assert answer.intent is Intent.PART_USAGE
    assert any("6205ZZ" in b.text for b in answer.blocks)
    assert any("80.0" in b.text for b in answer.blocks)  # 4 of 5 uses on one machine


def test_recurrence_is_a_hypothesis_not_a_conclusion(
    copilot: Copilot, plant: Plant, history: None
) -> None:
    answer, _ = copilot.ask("Line 3 conveyor motor kitni baar fail hua?", plant_id=plant.id)

    hypotheses = [b for b in answer.blocks if b.label is BlockLabel.HYPOTHESIS]
    assert hypotheses, "a regular 92-day interval should be surfaced"
    assert all(h.disclaimer for h in hypotheses)
    assert all(h.confidence for h in hypotheses)


def test_devanagari_question_answers_in_hindi(
    copilot: Copilot, plant: Plant, history: None
) -> None:
    answer, _ = copilot.ask("कुल डाउनटाइम कितना है?", plant_id=plant.id)
    assert answer.language == "hi"
    assert any(b.label is BlockLabel.CALCULATED for b in answer.blocks)


def test_empty_plant_says_so_plainly(copilot: Copilot, plant: Plant) -> None:
    answer, _ = copilot.ask("total downtime", plant_id=plant.id)
    assert not answer.degraded
    assert "No maintenance records" in answer.blocks[0].text


# --- the guardrail in the pipeline --------------------------------------------------


def test_hallucinated_numbers_never_reach_the_user(
    session: Session, plant: Plant, history: None, settings: Settings
) -> None:
    copilot = Copilot(session, FakeLlmClient(composer=hallucinating_composer), settings=settings)
    answer, _ = copilot.ask("Line 3 conveyor motor downtime", plant_id=plant.id)

    assert not any("999.9" in b.text or "4242" in b.text for b in answer.blocks)
    assert not any("77 times" in b.text for b in answer.blocks)
    assert answer.guardrail_actions


def test_a_lone_hypothesis_is_never_the_whole_answer(
    session: Session, plant: Plant, history: None, settings: Settings
) -> None:
    """A hypothesis resting on nothing reads as a conclusion. Evidence is restored."""
    copilot = Copilot(session, FakeLlmClient(composer=hallucinating_composer), settings=settings)
    answer, _ = copilot.ask("Line 3 conveyor motor downtime", plant_id=plant.id)

    labels = {b.label for b in answer.blocks}
    assert labels & {BlockLabel.FACT, BlockLabel.CALCULATED}, "grounded figures missing"
    assert answer.degraded
    assert answer.degraded_reason


# --- degradation --------------------------------------------------------------------


def test_provider_outage_still_returns_the_numbers(
    session: Session, plant: Plant, history: None, settings: Settings
) -> None:
    """Deterministic figures survive a dead provider. The product does not go dark."""
    copilot = Copilot(session, FakeLlmClient(fail_times=99), settings=settings)
    answer, _ = copilot.ask("Line 3 conveyor motor total downtime", plant_id=plant.id)

    assert answer.degraded
    assert answer.blocks
    assert any(b.label is BlockLabel.CALCULATED for b in answer.blocks)


def test_copilot_never_writes(
    copilot: Copilot, session: Session, plant: Plant, history: None
) -> None:
    """Read-only by construction: no tool in the registry can mutate state."""
    before = session.scalar(select(MaintenanceRecord).limit(1)) is not None
    count_before = len(list(session.scalars(select(MaintenanceRecord))))

    copilot.ask("Line 3 conveyor motor history", plant_id=plant.id)

    assert before is True
    assert len(list(session.scalars(select(MaintenanceRecord)))) == count_before


# --- tool registry ------------------------------------------------------------------


def test_unknown_tool_is_an_error_not_a_crash(session: Session, plant: Plant) -> None:
    executor = ToolExecutor(AnalyticsService(session), plant_id=plant.id)
    outcome = executor.execute(ToolCall("drop_all_tables", {}))

    assert not outcome.ok
    assert "Unknown tool" in (outcome.error or "")


def test_tool_limits_are_clamped_server_side(session: Session, plant: Plant, history: None) -> None:
    """A model asking for 10,000 rows gets the maximum, not the request."""
    executor = ToolExecutor(AnalyticsService(session), plant_id=plant.id)
    outcome = executor.execute(ToolCall("machine_history", {"limit": 10_000}))

    assert outcome.ok
    assert outcome.result is not None
    assert outcome.result.values["returned"] <= 20


def test_tool_scope_cannot_be_overridden_by_arguments(
    session: Session, plant: Plant, history: None
) -> None:
    """Passing another plant_id must not change what the tool can see."""
    other = Plant(tenant_id="other", name="Other", code="OTHER-9")
    session.add(other)
    session.flush()

    executor = ToolExecutor(AnalyticsService(session), plant_id=other.id)
    outcome = executor.execute(ToolCall("downtime_stats", {"plant_id": plant.id}))

    assert outcome.ok
    assert outcome.result is not None
    assert outcome.result.values["record_count"] == 0


def test_missing_required_argument_is_reported(session: Session, plant: Plant) -> None:
    executor = ToolExecutor(AnalyticsService(session), plant_id=plant.id)
    outcome = executor.execute(ToolCall("part_usage", {}))

    assert not outcome.ok
    assert "part_code" in (outcome.error or "")


def test_no_tool_is_a_write_tool() -> None:
    """Structural: the Copilot's registry contains no mutation capability."""
    forbidden = {"create", "update", "delete", "insert", "write", "approve", "propose"}
    for name in TOOLS:
        assert not any(word in name.lower() for word in forbidden)


# --- budget -------------------------------------------------------------------------


def test_budget_stops_at_max_steps() -> None:
    run = AgentRun(budget=Budget(max_steps=2))
    run.record(StepType.TOOL_CALL, name="a")
    run.record(StepType.TOOL_CALL, name="b")

    assert not run.has_budget()
    with pytest.raises(BudgetExceeded, match="max_steps"):
        run.check_budget()


def test_budget_stops_on_cost() -> None:
    from logsense_ai.llm.base import LlmUsage

    run = AgentRun(budget=Budget(max_cost_inr=0.5))
    run.record(StepType.COMPOSE, name="compose", usage=LlmUsage(model="m", cost_inr=0.9))

    with pytest.raises(BudgetExceeded, match="max_cost_inr"):
        run.check_budget()


def test_budget_exhaustion_still_yields_an_answer(
    session: Session, plant: Plant, history: None, settings: Settings
) -> None:
    """Hitting a ceiling degrades gracefully; it never returns nothing."""
    copilot = Copilot(session, FakeLlmClient(), settings=settings, budget=Budget(max_steps=1))
    answer, run = copilot.ask("Line 3 conveyor motor downtime", plant_id=plant.id)

    assert answer.blocks
    assert len(run.steps) <= 3  # the understand step plus bookkeeping


def test_trace_is_replayable(copilot: Copilot, plant: Plant, history: None) -> None:
    """The Glass Box: every step, with its arguments and cost."""
    _, run = copilot.ask("Line 3 conveyor motor total downtime", plant_id=plant.id)
    trace = run.trace()

    assert trace
    assert [s["seq"] for s in trace] == list(range(1, len(trace) + 1))
    assert any(s["type"] == StepType.TOOL_CALL.value for s in trace)
    assert any(s["type"] == StepType.VERIFY.value for s in trace)
