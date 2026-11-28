"""Deterministic analytics.

**The prime directive.** Every operational figure a user ever sees is computed here,
in SQL, and injected into the model's prompt as data. The model's job is language —
understanding the question and phrasing the answer — never arithmetic.

Two consequences worth stating, because they are the product's whole credibility:

* Answers are **reproducible**. The same data yields the same number, today and after
  any model upgrade. A plant head can act on it.
* The model is **swappable**. Changing provider cannot change a single number
  anywhere, because no number ever came from a provider.

Null downtime is never treated as zero. A record whose duration nobody wrote down is
counted in ``Coverage`` and excluded from sums, so "18.7 hours across 7 of 9 records"
stays honest instead of quietly becoming "18.7 hours".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from sqlalchemy import Select, and_, func, select
from sqlalchemy.orm import Session

from logsense_ai.domain.enums import RecordKind, RecordStatus
from logsense_ai.domain.models import Machine, MaintenanceRecord, Plant


@dataclass(slots=True)
class Coverage:
    """How much of the data a statistic actually rests on.

    Rendered alongside every computed figure. A mean built from 2 of 40 records is
    arithmetically fine and practically worthless; the reader must be able to tell.
    """

    considered: int
    with_value: int

    @property
    def percent(self) -> float:
        if self.considered == 0:
            return 0.0
        return round(self.with_value / self.considered * 100, 1)

    @property
    def is_thin(self) -> bool:
        """True when a figure should be presented with an explicit caveat."""
        return self.with_value < 3 or self.percent < 50.0

    def describe(self) -> str:
        return f"{self.considered} records · {self.with_value}/{self.considered} with a value"

    def to_dict(self) -> dict[str, Any]:
        return {
            "considered": self.considered,
            "with_value": self.with_value,
            "percent": self.percent,
            "thin": self.is_thin,
        }


@dataclass(slots=True)
class StatResult:
    """A computed statistic plus the evidence behind it.

    ``record_ids`` is what lets an answer be cited: the exact rows that produced the
    number, so a reader can open them.
    """

    values: dict[str, Any]
    coverage: Coverage
    record_ids: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "values": self.values,
            "coverage": self.coverage.to_dict(),
            "record_ids": self.record_ids,
            "notes": self.notes,
        }


@dataclass(slots=True)
class RecordFilter:
    """Filters shared by every analytics call. Always plant-scoped."""

    plant_id: str
    machine_id: str | None = None
    line: str | None = None
    failure_mode: str | None = None
    part_code: str | None = None
    kind: RecordKind | None = None
    date_from: date | None = None
    date_to: date | None = None

    @classmethod
    def for_months(cls, plant_id: str, months: int, **kwargs: Any) -> RecordFilter:
        today = datetime.now(UTC).date()
        # Approximate a month as 30 days deliberately: a question phrased as
        # "pichle 2 saal" wants a window, not calendar-exact month arithmetic.
        return cls(
            plant_id=plant_id,
            date_from=today - timedelta(days=30 * months),
            date_to=today,
            **kwargs,
        )


class AnalyticsService:
    """SQL-only statistics over maintenance records."""

    def __init__(self, session: Session) -> None:
        self._session = session

    # -- query construction ---------------------------------------------------------

    def _base(self, f: RecordFilter) -> Select:
        """Build the filtered record query.

        Soft-deleted records are excluded everywhere: a rejected or deleted row must
        never contribute to a statistic or appear as a citation.
        """
        stmt = select(MaintenanceRecord).where(
            MaintenanceRecord.plant_id == f.plant_id,
            MaintenanceRecord.status != RecordStatus.DELETED,
        )
        if f.machine_id:
            stmt = stmt.where(MaintenanceRecord.machine_id == f.machine_id)
        if f.failure_mode:
            stmt = stmt.where(MaintenanceRecord.failure_mode == f.failure_mode)
        if f.kind:
            stmt = stmt.where(MaintenanceRecord.kind == f.kind)
        if f.date_from:
            stmt = stmt.where(MaintenanceRecord.occurred_on >= f.date_from)
        if f.date_to:
            stmt = stmt.where(MaintenanceRecord.occurred_on <= f.date_to)
        if f.line:
            stmt = stmt.join(Machine, MaintenanceRecord.machine_id == Machine.id).where(
                Machine.line == f.line
            )
        return stmt

    def _records(self, f: RecordFilter) -> list[MaintenanceRecord]:
        return list(self._session.scalars(self._base(f)))

    # -- core aggregates ------------------------------------------------------------

    def downtime(self, f: RecordFilter) -> StatResult:
        """Total and mean downtime in hours.

        Records with no stated duration are excluded from the sum and reported in
        coverage. Counting them as zero would understate every total in the product.
        """
        records = self._records(f)
        with_downtime = [r for r in records if r.downtime_hours is not None]
        total = round(sum(r.downtime_hours or 0.0 for r in with_downtime), 2)

        coverage = Coverage(considered=len(records), with_value=len(with_downtime))
        notes: list[str] = []
        if records and not with_downtime:
            notes.append("No record in this selection states a duration.")
        elif coverage.is_thin and records:
            notes.append(f"Only {len(with_downtime)} of {len(records)} records state a duration.")

        return StatResult(
            values={
                "total_downtime_hours": total,
                "mean_downtime_hours": (
                    round(total / len(with_downtime), 2) if with_downtime else None
                ),
                "max_downtime_hours": (
                    max(r.downtime_hours or 0.0 for r in with_downtime) if with_downtime else None
                ),
                "record_count": len(records),
            },
            coverage=coverage,
            record_ids=[r.id for r in with_downtime],
            notes=notes,
        )

    def counts(self, f: RecordFilter) -> StatResult:
        """Record and breakdown counts, and the span they cover."""
        records = self._records(f)
        breakdowns = [r for r in records if r.kind == RecordKind.BREAKDOWN]
        dated = sorted(r.occurred_on for r in records if r.occurred_on)

        return StatResult(
            values={
                "record_count": len(records),
                "breakdown_count": len(breakdowns),
                "first_occurred_on": dated[0].isoformat() if dated else None,
                "last_occurred_on": dated[-1].isoformat() if dated else None,
            },
            coverage=Coverage(considered=len(records), with_value=len(records)),
            record_ids=[r.id for r in records],
        )

    def kpis(self, f: RecordFilter) -> StatResult:
        """MTTR and MTBF, with their assumptions stated rather than implied.

        MTTR = mean repair duration over records that state one.
        MTBF = mean interval between consecutive dated breakdowns.

        MTBF needs at least two dated breakdowns to mean anything; with fewer, it is
        reported as unavailable rather than as a misleading zero.
        """
        records = self._records(f)
        repairs = [r.downtime_hours for r in records if r.downtime_hours is not None]
        mttr = round(sum(repairs) / len(repairs), 2) if repairs else None

        breakdown_dates = sorted(
            r.occurred_on for r in records if r.kind == RecordKind.BREAKDOWN and r.occurred_on
        )
        mtbf_days: float | None = None
        intervals: list[int] = []
        if len(breakdown_dates) >= 2:
            intervals = [(b - a).days for a, b in pairwise(breakdown_dates)]
            mtbf_days = round(sum(intervals) / len(intervals), 1)

        notes: list[str] = []
        if mtbf_days is None:
            notes.append(
                "MTBF needs at least two dated breakdowns; not enough data in this selection."
            )

        return StatResult(
            values={
                "mttr_hours": mttr,
                "mtbf_days": mtbf_days,
                "breakdown_count": len(breakdown_dates),
                "intervals_days": intervals,
            },
            coverage=Coverage(considered=len(records), with_value=len(repairs)),
            record_ids=[r.id for r in records],
            notes=notes,
        )

    def failure_pareto(self, f: RecordFilter, *, limit: int = 10) -> StatResult:
        """Failure modes ranked by frequency, with cumulative share."""
        records = [r for r in self._records(f) if r.failure_mode]
        tally: dict[str, dict[str, Any]] = {}
        for r in records:
            entry = tally.setdefault(
                r.failure_mode, {"count": 0, "downtime_hours": 0.0, "record_ids": []}
            )
            entry["count"] += 1
            entry["downtime_hours"] += r.downtime_hours or 0.0
            entry["record_ids"].append(r.id)

        # Sorted by count, then name, so repeated calls return a stable order.
        ranked = sorted(tally.items(), key=lambda kv: (-kv[1]["count"], kv[0]))[:limit]
        total = len(records)
        running = 0
        rows: list[dict[str, Any]] = []
        for mode, entry in ranked:
            running += entry["count"]
            rows.append(
                {
                    "failure_mode": mode,
                    "count": entry["count"],
                    "downtime_hours": round(entry["downtime_hours"], 2),
                    "share_percent": round(entry["count"] / total * 100, 1) if total else 0.0,
                    "cumulative_percent": round(running / total * 100, 1) if total else 0.0,
                }
            )

        return StatResult(
            values={"pareto": rows, "total_records": total},
            coverage=Coverage(considered=len(self._records(f)), with_value=total),
            record_ids=[r.id for r in records],
        )

    def top_machines(
        self, f: RecordFilter, *, metric: str = "downtime", limit: int = 5
    ) -> StatResult:
        """Machines ranked by downtime, breakdown count or record count."""
        if metric not in {"downtime", "breakdowns", "records"}:
            raise ValueError(f"Unknown metric {metric!r}. Use downtime, breakdowns or records.")

        records = self._records(f)
        by_machine: dict[str, dict[str, Any]] = {}
        for r in records:
            if not r.machine_id:
                continue
            entry = by_machine.setdefault(
                r.machine_id,
                {"downtime": 0.0, "breakdowns": 0, "records": 0, "record_ids": []},
            )
            entry["downtime"] += r.downtime_hours or 0.0
            entry["breakdowns"] += int(r.kind == RecordKind.BREAKDOWN)
            entry["records"] += 1
            entry["record_ids"].append(r.id)

        names = {
            m.id: m
            for m in self._session.scalars(
                select(Machine).where(Machine.id.in_(by_machine.keys() or ["-"]))
            )
        }
        ranked = sorted(
            by_machine.items(),
            # Machine name breaks ties so the order is deterministic.
            key=lambda kv: (-kv[1][metric], names[kv[0]].name if kv[0] in names else ""),
        )[:limit]

        rows = [
            {
                "machine_id": mid,
                "machine_name": names[mid].name if mid in names else "(unknown)",
                "asset_code": names[mid].asset_code if mid in names else None,
                "line": names[mid].line if mid in names else None,
                "downtime_hours": round(entry["downtime"], 2),
                "breakdown_count": entry["breakdowns"],
                "record_count": entry["records"],
            }
            for mid, entry in ranked
        ]

        return StatResult(
            values={"metric": metric, "machines": rows},
            coverage=Coverage(considered=len(records), with_value=len(records)),
            record_ids=[r.id for r in records],
        )

    def part_usage(self, f: RecordFilter, part_code: str) -> StatResult:
        """Where a part has been consumed, and how concentrated that use is.

        Concentration is the signal: one part accounting for most of a line's
        replacements is the shape of a systemic problem, not a coincidence.
        """
        wanted = part_code.strip().upper().replace(" ", "")
        records = [
            r
            for r in self._records(f)
            if any(str(p).upper().replace(" ", "") == wanted for p in (r.parts or []))
        ]

        by_machine: dict[str, int] = {}
        for r in records:
            if r.machine_id:
                by_machine[r.machine_id] = by_machine.get(r.machine_id, 0) + 1

        names = {
            m.id: m
            for m in self._session.scalars(
                select(Machine).where(Machine.id.in_(by_machine.keys() or ["-"]))
            )
        }
        total = len(records)
        rows = sorted(
            (
                {
                    "machine_id": mid,
                    "machine_name": names[mid].name if mid in names else "(unknown)",
                    "line": names[mid].line if mid in names else None,
                    "uses": count,
                    "share_percent": round(count / total * 100, 1) if total else 0.0,
                }
                for mid, count in by_machine.items()
            ),
            key=lambda row: (-row["uses"], row["machine_name"]),
        )

        dates = sorted(r.occurred_on for r in records if r.occurred_on)
        mean_interval: float | None = None
        if len(dates) >= 2:
            mean_interval = round((dates[-1] - dates[0]).days / (len(dates) - 1), 1)

        return StatResult(
            values={
                "part_code": wanted,
                "total_uses": total,
                "machines": rows,
                "mean_replacement_interval_days": mean_interval,
            },
            coverage=Coverage(considered=total, with_value=total),
            record_ids=[r.id for r in records],
        )

    def machine_history(self, f: RecordFilter, *, limit: int = 20) -> StatResult:
        """Chronological records, newest first. The retrieval the Copilot cites."""
        stmt = (
            self._base(f)
            .order_by(
                # Portable "nulls last". SQLAlchemy's nullslast() emits the literal
                # NULLS LAST, which PostgreSQL and SQLite accept but MySQL rejects as
                # a syntax error. Ordering by the IS NULL predicate works everywhere:
                # it is 0/1 in MySQL and SQLite, and false < true in PostgreSQL, so
                # dated records always sort ahead of undated ones.
                MaintenanceRecord.occurred_on.is_(None).asc(),
                MaintenanceRecord.occurred_on.desc(),
                MaintenanceRecord.created_at.desc(),
            )
            .limit(limit)
        )
        records = list(self._session.scalars(stmt))
        machines = {
            m.id: m
            for m in self._session.scalars(
                select(Machine).where(
                    Machine.id.in_([r.machine_id for r in records if r.machine_id] or ["-"])
                )
            )
        }

        rows = [
            {
                "record_id": r.id,
                "occurred_on": r.occurred_on.isoformat() if r.occurred_on else None,
                "machine_name": (machines[r.machine_id].name if r.machine_id in machines else None),
                "failure_mode": r.failure_mode,
                "action": r.action,
                "parts": list(r.parts or []),
                "downtime_hours": r.downtime_hours,
                "technician": r.technician,
                "raw_record_id": r.raw_record_id,
            }
            for r in records
        ]

        return StatResult(
            values={"records": rows, "returned": len(rows)},
            coverage=Coverage(considered=len(rows), with_value=len(rows)),
            record_ids=[r.id for r in records],
        )

    def downtime_cost(self, f: RecordFilter) -> StatResult:
        """Downtime expressed in rupees, using the plant's own configured rate.

        The plant's number, never an industry average: a figure the customer
        themselves set is one they will defend in their own budget meeting.
        """
        plant = self._session.get(Plant, f.plant_id)
        rate = plant.downtime_cost_per_hour_inr if plant else 0.0
        downtime = self.downtime(f)
        hours = downtime.values["total_downtime_hours"] or 0.0

        return StatResult(
            values={
                "total_downtime_hours": hours,
                "cost_per_hour_inr": rate,
                "estimated_cost_inr": round(hours * rate, 2),
            },
            coverage=downtime.coverage,
            record_ids=downtime.record_ids,
            notes=[
                "Cost uses this plant's configured downtime rate, not an industry average.",
                *downtime.notes,
            ],
        )

    # -- helpers --------------------------------------------------------------------

    def distinct_failure_modes(self, plant_id: str) -> list[str]:
        rows = self._session.execute(
            select(MaintenanceRecord.failure_mode)
            .where(
                MaintenanceRecord.plant_id == plant_id,
                MaintenanceRecord.failure_mode.is_not(None),
                MaintenanceRecord.status != RecordStatus.DELETED,
            )
            .group_by(MaintenanceRecord.failure_mode)
            .order_by(func.count().desc())
        ).all()
        return [r[0] for r in rows]

    def plant_summary(self, plant_id: str, *, months: int = 24) -> dict[str, Any]:
        """Compact context for prompt construction — not a user-facing figure."""
        f = RecordFilter.for_months(plant_id, months)
        machines = list(
            self._session.scalars(
                select(Machine).where(
                    and_(Machine.plant_id == plant_id, Machine.is_active.is_(True))
                )
            )
        )
        return {
            "machine_names": [m.name for m in machines],
            "lines": sorted({m.line for m in machines if m.line}),
            "failure_modes": self.distinct_failure_modes(plant_id),
            "record_count": self.counts(f).values["record_count"],
        }
