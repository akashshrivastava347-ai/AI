"""Deterministic analytics.

These tests pin the numbers. If one of them changes, a figure somewhere in the product
changed, and that must be a deliberate decision rather than a side effect.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from logsense_ai.analytics import AnalyticsService
from logsense_ai.analytics.service import RecordFilter
from logsense_ai.domain.enums import RecordKind, RecordSource, RecordStatus
from logsense_ai.domain.models import Machine, MaintenanceRecord, Plant, RawRecord


def _add_record(
    session: Session,
    plant: Plant,
    machine: Machine,
    *,
    days_ago: int,
    failure_mode: str = "Bearing Failure",
    downtime: float | None = 2.0,
    parts: list[str] | None = None,
    kind: RecordKind = RecordKind.BREAKDOWN,
) -> MaintenanceRecord:
    raw = RawRecord(
        tenant_id=plant.tenant_id,
        plant_id=plant.id,
        source=RecordSource.IMPORT,
        external_id=f"{machine.asset_code}-{days_ago}-{failure_mode}",
        raw_text=f"{failure_mode} on {machine.name}",
    )
    session.add(raw)
    session.flush()
    record = MaintenanceRecord(
        tenant_id=plant.tenant_id,
        plant_id=plant.id,
        raw_record_id=raw.id,
        machine_id=machine.id,
        occurred_on=date.today() - timedelta(days=days_ago),
        failure_mode=failure_mode,
        action="Replaced",
        parts=parts or [],
        downtime_hours=downtime,
        kind=kind,
    )
    session.add(record)
    session.flush()
    return record


@pytest.fixture
def motor(session: Session, plant: Plant) -> Machine:
    return session.scalars(select(Machine).where(Machine.asset_code == "CONV-L3-MTR-01")).one()


@pytest.fixture
def history(session: Session, plant: Plant, motor: Machine) -> None:
    """Four bearing failures 92 days apart; one has no stated duration."""
    for i, downtime in enumerate([4.2, None, 3.0, 2.5]):
        _add_record(
            session, plant, motor, days_ago=30 + 92 * i, downtime=downtime, parts=["6205ZZ"]
        )
    session.flush()


def test_null_downtime_is_excluded_not_zeroed(
    session: Session, plant: Plant, motor: Machine, history: None
) -> None:
    """Treating an unrecorded duration as zero would understate every total."""
    result = AnalyticsService(session).downtime(
        RecordFilter(plant_id=plant.id, machine_id=motor.id)
    )

    assert result.values["total_downtime_hours"] == pytest.approx(9.7)  # 4.2+3.0+2.5
    assert result.values["mean_downtime_hours"] == pytest.approx(3.23)
    assert result.coverage.considered == 4
    assert result.coverage.with_value == 3


def test_coverage_is_reported_so_thin_data_is_visible(
    session: Session, plant: Plant, motor: Machine
) -> None:
    _add_record(session, plant, motor, days_ago=5, downtime=None)
    _add_record(session, plant, motor, days_ago=6, downtime=None)
    result = AnalyticsService(session).downtime(RecordFilter(plant_id=plant.id))

    assert result.values["total_downtime_hours"] == 0
    assert result.coverage.is_thin
    assert any("duration" in note for note in result.notes)


def test_mtbf_from_intervals(session: Session, plant: Plant, motor: Machine, history: None) -> None:
    result = AnalyticsService(session).kpis(RecordFilter(plant_id=plant.id, machine_id=motor.id))
    assert result.values["mtbf_days"] == pytest.approx(92.0)
    assert result.values["intervals_days"] == [92, 92, 92]


def test_mtbf_unavailable_rather_than_misleading(
    session: Session, plant: Plant, motor: Machine
) -> None:
    """One breakdown cannot yield an interval. Null beats a confident zero."""
    _add_record(session, plant, motor, days_ago=10)
    result = AnalyticsService(session).kpis(RecordFilter(plant_id=plant.id))

    assert result.values["mtbf_days"] is None
    assert any("at least two" in note for note in result.notes)


def test_analytics_are_deterministic(
    session: Session, plant: Plant, motor: Machine, history: None
) -> None:
    """Same data, same number — today and after any model change."""
    analytics = AnalyticsService(session)
    f = RecordFilter(plant_id=plant.id, machine_id=motor.id)
    assert analytics.downtime(f).values == analytics.downtime(f).values
    assert analytics.kpis(f).values == analytics.kpis(f).values
    assert analytics.failure_pareto(f).values == analytics.failure_pareto(f).values


def test_deleted_records_never_contribute(session: Session, plant: Plant, motor: Machine) -> None:
    """A soft-deleted record must not appear in a statistic or as a citation."""
    kept = _add_record(session, plant, motor, days_ago=5, downtime=3.0)
    removed = _add_record(session, plant, motor, days_ago=6, downtime=100.0)
    removed.status = RecordStatus.DELETED
    session.flush()

    result = AnalyticsService(session).downtime(RecordFilter(plant_id=plant.id))
    assert result.values["total_downtime_hours"] == pytest.approx(3.0)
    assert result.record_ids == [kept.id]


def test_failure_mode_filter_narrows_the_answer(
    session: Session, plant: Plant, motor: Machine
) -> None:
    """Asking about bearings must not return downtime for every failure."""
    _add_record(session, plant, motor, days_ago=5, failure_mode="Bearing Failure", downtime=3.0)
    _add_record(session, plant, motor, days_ago=6, failure_mode="VFD Trip", downtime=10.0)

    analytics = AnalyticsService(session)
    bearing = analytics.downtime(RecordFilter(plant_id=plant.id, failure_mode="Bearing Failure"))
    everything = analytics.downtime(RecordFilter(plant_id=plant.id))

    assert bearing.values["total_downtime_hours"] == pytest.approx(3.0)
    assert everything.values["total_downtime_hours"] == pytest.approx(13.0)


def test_pareto_shares_and_stable_order(session: Session, plant: Plant, motor: Machine) -> None:
    for _ in range(3):
        _add_record(session, plant, motor, days_ago=_ + 1, failure_mode="Bearing Failure")
    _add_record(session, plant, motor, days_ago=40, failure_mode="VFD Trip")

    result = AnalyticsService(session).failure_pareto(RecordFilter(plant_id=plant.id))
    rows = result.values["pareto"]

    assert rows[0]["failure_mode"] == "Bearing Failure"
    assert rows[0]["count"] == 3
    assert rows[0]["share_percent"] == pytest.approx(75.0)
    assert rows[-1]["cumulative_percent"] == pytest.approx(100.0)


def test_part_usage_concentration(session: Session, plant: Plant, motor: Machine) -> None:
    """Concentration on one machine is the signal the product exists to surface."""
    pump = session.scalars(select(Machine).where(Machine.asset_code == "FILL-L1-PMP-01")).one()
    for i in range(4):
        _add_record(session, plant, motor, days_ago=10 + i * 30, parts=["6205ZZ"])
    _add_record(session, plant, pump, days_ago=20, parts=["6205ZZ"])

    result = AnalyticsService(session).part_usage(RecordFilter(plant_id=plant.id), "6205 zz")

    assert result.values["total_uses"] == 5
    assert result.values["machines"][0]["share_percent"] == pytest.approx(80.0)


def test_part_code_matching_is_normalised(session: Session, plant: Plant, motor: Machine) -> None:
    _add_record(session, plant, motor, days_ago=5, parts=["6205ZZ"])
    analytics = AnalyticsService(session)
    for spelling in ("6205ZZ", "6205 zz", " 6205zz "):
        assert (
            analytics.part_usage(RecordFilter(plant_id=plant.id), spelling).values["total_uses"]
            == 1
        )


def test_downtime_cost_uses_the_plants_own_rate(
    session: Session, plant: Plant, motor: Machine
) -> None:
    """The customer's configured rate, never an industry average."""
    plant.downtime_cost_per_hour_inr = 100000.0
    _add_record(session, plant, motor, days_ago=5, downtime=2.0)
    session.flush()

    result = AnalyticsService(session).downtime_cost(RecordFilter(plant_id=plant.id))
    assert result.values["estimated_cost_inr"] == pytest.approx(200000.0)
    assert any("industry average" in note for note in result.notes)


def test_top_machines_ranking(session: Session, plant: Plant, motor: Machine) -> None:
    pump = session.scalars(select(Machine).where(Machine.asset_code == "FILL-L1-PMP-01")).one()
    _add_record(session, plant, motor, days_ago=5, downtime=10.0)
    _add_record(session, plant, pump, days_ago=6, downtime=1.0)

    result = AnalyticsService(session).top_machines(RecordFilter(plant_id=plant.id))
    assert result.values["machines"][0]["machine_name"] == motor.name
    assert result.values["machines"][0]["downtime_hours"] == pytest.approx(10.0)


def test_unknown_metric_is_rejected(session: Session, plant: Plant) -> None:
    with pytest.raises(ValueError, match="Unknown metric"):
        AnalyticsService(session).top_machines(RecordFilter(plant_id=plant.id), metric="vibes")


def test_analytics_are_plant_scoped(session: Session, plant: Plant, motor: Machine) -> None:
    """A statistic must never reach across tenants."""
    other = Plant(tenant_id="other-tenant", name="Other", code="OTHER-1")
    session.add(other)
    session.flush()
    other_machine = Machine(
        tenant_id=other.tenant_id, plant_id=other.id, name="M", asset_code="M-1"
    )
    session.add(other_machine)
    session.flush()
    _add_record(session, other, other_machine, days_ago=5, downtime=500.0)
    _add_record(session, plant, motor, days_ago=5, downtime=2.0)

    result = AnalyticsService(session).downtime(RecordFilter(plant_id=plant.id))
    assert result.values["total_downtime_hours"] == pytest.approx(2.0)
