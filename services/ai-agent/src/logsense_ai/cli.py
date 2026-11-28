"""Command-line entry point.

Exists so the pipeline is reviewable today: no WhatsApp credentials, no API key,
no server. ``logsense demo`` runs a scripted technician conversation against the
deterministic adapter and prints exactly what would be stored.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict

from sqlalchemy import select

from logsense_ai.agent import Copilot
from logsense_ai.config import get_settings
from logsense_ai.db import Base, engine, session_scope
from logsense_ai.domain.enums import RecordSource
from logsense_ai.domain.models import MaintenanceRecord, StagedRecord
from logsense_ai.ingest.pipeline import IngestPipeline
from logsense_ai.llm import build_llm_client
from logsense_ai.llm.fake import FakeLlmClient
from logsense_ai.seed import seed_demo_plant

# Messages of the kind this product actually receives: Hinglish, Devanagari,
# shorthand, and one deliberately vague message that must NOT be auto-approved.
DEMO_MESSAGES: list[tuple[str, str]] = [
    ("Ramesh", "Line 3 ka conveyor motor band tha, bearing change kiya, 2 ghante"),
    ("Suresh", "MTR brng noise L3 conv, replcd 6205ZZ, algnmnt chk, OK"),
    ("Priya", "लाइन 2 कैपिंग मोटर गरम हो रहा था, बेयरिंग बदला, डेढ़ घंटा बंद"),
    ("Amit", "L1 filling pump seal leakage, replaced seal, 45 min downtime"),
    ("Vikram", "machine kharab hai"),
    ("Ramesh", "Utilities air compressor ka belt tuta, naya belt lagaya, ek shift"),
]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="logsense", description="LogSense AI agent service")
    parser.add_argument(
        "--provider",
        choices=["openai", "fake"],
        help="Override the configured LLM provider. 'fake' needs no API key.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Create tables directly (dev only; prefer alembic upgrade head)")
    sub.add_parser("seed", help="Create or update the demo plant")
    sub.add_parser("demo", help="Run the scripted technician conversation end to end")

    ingest = sub.add_parser("ingest", help="Ingest one message")
    ingest.add_argument("text", help="The technician's message")
    ingest.add_argument("--reporter", default=None)
    ingest.add_argument("--external-id", default=None)

    sub.add_parser("show", help="Show stored records and the review queue")

    ask = sub.add_parser("ask", help="Ask the Copilot a question")
    ask.add_argument("question", help="e.g. 'Line 3 conveyor motor pe kya kya hua?'")
    ask.add_argument("--trace", action="store_true", help="Print the agent step trace")

    sub.add_parser("ask-demo", help="Run a scripted set of questions against seeded history")
    return parser


def _client(provider: str | None):
    settings = get_settings()
    if provider == "fake" or (provider is None and settings.llm_provider == "fake"):
        return FakeLlmClient()
    if provider:
        return build_llm_client(settings.model_copy(update={"llm_provider": provider}))
    return build_llm_client(settings)


BADGE = {
    "SUMMARY": "        ",
    "FACT": "  FACT  ",
    "CALCULATED": "  CALC  ",
    "HYPOTHESIS": " GUESS  ",
}


def _print_answer(question: str, answer) -> None:
    print("\n" + "=" * 78)
    print(f"  Q: {question}")
    print(
        f"     intent={answer.intent.value}  lang={answer.language}"
        + (f"  machine={answer.machine_name}" if answer.machine_name else "")
    )
    if answer.tools_used:
        print(f"     tools: {', '.join(answer.tools_used)}")
    print()
    for block in answer.blocks:
        badge = BADGE.get(block.label.value, block.label.value)
        for i, line in enumerate(block.text.splitlines()):
            print(f"   [{badge}] {line}" if i == 0 else f"   {' ' * (len(badge) + 2)} {line}")
        if block.coverage:
            print(f"   {' ' * (len(badge) + 2)} ({block.coverage})")
        if block.disclaimer:
            print(f"   {' ' * (len(badge) + 2)} {block.disclaimer}")
    print()
    if answer.guardrail_actions:
        print(f"     guardrail: {'; '.join(answer.guardrail_actions)}")
    if answer.degraded:
        print(f"     DEGRADED: {answer.degraded_reason}")
    print(
        f"     citations={answer.citation_count} steps={answer.steps} "
        f"latency={answer.latency_ms}ms cost=Rs{answer.cost_inr:.4f}"
    )


def _seed_history(session, plant) -> None:
    """Seed a few months of plausible breakdown history for the demo questions."""
    from datetime import date, timedelta

    from sqlalchemy import select as _select

    from logsense_ai.domain.models import Machine as _Machine
    from logsense_ai.domain.models import MaintenanceRecord as _Record
    from logsense_ai.domain.models import RawRecord as _Raw

    # Idempotent on ITS OWN rows, not on any row at all. Checking for "any record"
    # meant that running `demo` first (which creates undated WhatsApp records) made
    # this skip entirely, so `ask` then answered from one dateless record and looked
    # broken. The marker prefix keeps the two seeds independent.
    already_seeded = session.scalars(
        _select(_Raw).where(_Raw.external_id.like("demo-%")).limit(1)
    ).first()
    if already_seeded is not None:
        return

    def _machine(code: str):
        return session.scalars(_select(_Machine).where(_Machine.asset_code == code)).one()

    rows = [
        ("CONV-L3-MTR-01", 30, "Bearing Failure", "Bearing replaced", ["6205ZZ"], 4.2),
        ("CONV-L3-MTR-01", 122, "Bearing Failure", "Bearing replaced", ["6205ZZ"], None),
        ("CONV-L3-MTR-01", 214, "Bearing Failure", "Bearing replaced", ["6205ZZ"], 3.0),
        ("CONV-L3-MTR-01", 306, "Bearing Failure", "Bearing replaced", ["6205ZZ"], 2.5),
        ("FILL-L1-PMP-01", 60, "Bearing Failure", "Bearing replaced", ["6205ZZ"], 1.5),
        ("CAP-L2-MTR-01", 90, "VFD Trip", "Drive reset", [], 0.5),
        ("PACK-L4-CNV-01", 15, "Belt Failure", "Belt replaced", ["BELT-220"], 6.0),
    ]
    for code, days_ago, mode, action, parts, downtime in rows:
        raw = _Raw(
            tenant_id=plant.tenant_id,
            plant_id=plant.id,
            source=RecordSource.IMPORT,
            external_id=f"demo-{code}-{days_ago}",
            raw_text=f"{code} {mode}: {action}",
        )
        session.add(raw)
        session.flush()
        session.add(
            _Record(
                tenant_id=plant.tenant_id,
                plant_id=plant.id,
                raw_record_id=raw.id,
                machine_id=_machine(code).id,
                occurred_on=date.today() - timedelta(days=days_ago),
                failure_mode=mode,
                action=action,
                parts=parts,
                downtime_hours=downtime,
            )
        )
    session.flush()


def _print_result(label: str, text: str, result) -> None:
    mark = "AUTO-APPROVED" if result.auto_approved else f"-> {result.status.value}"
    print(f"\n  [{label}] {text}")
    print(f"      {mark}  confidence={result.overall_confidence:.2f}")
    if result.machine_name:
        print(f"      machine: {result.machine_name}")
    if result.review_reasons:
        print(f"      flags:   {', '.join(result.review_reasons[:4])}")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=get_settings().log_level, format="%(levelname)s %(name)s: %(message)s"
    )

    # Every command that touches data needs the schema. Creating it per-command meant
    # `demo` worked and `ingest` crashed with "no such table" on a fresh database —
    # the kind of inconsistency that makes someone think the product is broken.
    # Idempotent, and only ever additive.
    if args.command != "init-db":
        Base.metadata.create_all(engine)

    if args.command == "init-db":
        Base.metadata.create_all(engine)
        print(f"schema created at {get_settings().safe_database_url}")
        return 0

    if args.command == "seed":
        with session_scope() as session:
            plant = seed_demo_plant(session)
            print(f"demo plant ready: {plant.name}  id={plant.id}")
        return 0

    if args.command == "demo":
        with session_scope() as session:
            plant = seed_demo_plant(session)
            pipeline = IngestPipeline(session, _client(args.provider))
            print(f"\nPlant: {plant.name}  (auto-approve at {plant.auto_approve_threshold:.2f})")
            print("=" * 72)
            approved = 0
            for reporter, text in DEMO_MESSAGES:
                result = pipeline.ingest_message(
                    plant_id=plant.id, raw_text=text, reporter=reporter
                )
                _print_result(reporter, text, result)
                approved += int(result.auto_approved)
            total = len(DEMO_MESSAGES)
            print("\n" + "=" * 72)
            print(
                f"  auto-approved {approved}/{total} "
                f"({approved / total:.0%})  |  {total - approved} queued for review"
            )
            print("  This rate is THE number the business rests on (docs/00 section 10).")
        return 0

    if args.command == "ingest":
        with session_scope() as session:
            plant = seed_demo_plant(session)
            pipeline = IngestPipeline(session, _client(args.provider))
            result = pipeline.ingest_message(
                plant_id=plant.id,
                raw_text=args.text,
                source=RecordSource.API,
                external_id=args.external_id,
                reporter=args.reporter,
            )
            print(json.dumps(asdict(result), indent=2, default=str))
        return 0

    if args.command in {"ask", "ask-demo"}:
        with session_scope() as session:
            plant = seed_demo_plant(session)
            _seed_history(session, plant)
            cop = Copilot(session, _client(args.provider))

            questions = (
                [args.question]
                if args.command == "ask"
                else [
                    "Line 3 ke conveyor motor pe pichle 2 saal mein kya kya hua?",
                    "total downtime for bearing failures",
                    "6205ZZ bearing kahan kahan lagi hai?",
                    "Line 3 conveyor motor kitni baar fail hua?",
                    "which machines are worst",
                    "कुल डाउनटाइम कितना है?",
                    "what is the weather today",
                ]
            )
            for question in questions:
                answer, run = cop.ask(question, plant_id=plant.id)
                _print_answer(question, answer)
                if getattr(args, "trace", False):
                    print("\n      --- agent trace ---")
                    for step in run.trace():
                        print(
                            f"      {step['seq']}. {step['type']:<11} "
                            f"{step['name'] or '':<20} "
                            f"{step['summary'] or step['error'] or ''}"
                        )
        return 0

    if args.command == "show":
        with session_scope() as session:
            records = list(session.scalars(select(MaintenanceRecord)))
            queued = list(
                session.scalars(select(StagedRecord).where(StagedRecord.status == "PENDING_REVIEW"))
            )
            print(f"\nMaintenance records ({len(records)}):")
            for r in records:
                print(
                    f"  - {r.failure_mode or '?':22} {r.action or '?':24} "
                    f"downtime={r.downtime_hours}  conf={r.confidence:.2f}"
                )
            print(f"\nReview queue ({len(queued)}):")
            for s in queued:
                print(
                    f"  - {s.machine_text or '?':28} conf={s.overall_confidence:.2f}  "
                    f"{', '.join(s.review_reasons[:2])}"
                )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
