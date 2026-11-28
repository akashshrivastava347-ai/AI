"""HTTP surface."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from logsense_ai.api.main import app, get_pipeline
from logsense_ai.config import Settings
from logsense_ai.db import get_session
from logsense_ai.domain.models import Plant
from logsense_ai.ingest.pipeline import IngestPipeline
from logsense_ai.llm.fake import FakeLlmClient


@pytest.fixture
def client(session: Session, plant: Plant, settings: Settings) -> Iterator[TestClient]:
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_pipeline] = lambda: IngestPipeline(
        session, FakeLlmClient(), settings=settings
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_health(client: TestClient) -> None:
    body = client.get("/health").json()
    assert body["status"] == "ok"


def test_ingest_returns_the_routing_decision(client: TestClient, plant: Plant) -> None:
    response = client.post(
        "/api/v1/messages",
        json={
            "plant_id": plant.id,
            "text": "Line 3 ka conveyor motor band tha, bearing change kiya, 2 ghante",
            "reporter": "Ramesh",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["auto_approved"] is True
    assert body["machine_name"] == "Line 3 Conveyor Motor"
    assert body["maintenance_record_id"]


def test_unknown_plant_returns_404(client: TestClient) -> None:
    response = client.post(
        "/api/v1/messages", json={"plant_id": "nope", "text": "bearing replaced"}
    )
    assert response.status_code == 404


def test_empty_text_is_rejected(client: TestClient, plant: Plant) -> None:
    response = client.post("/api/v1/messages", json={"plant_id": plant.id, "text": ""})
    assert response.status_code == 422


def test_review_queue_lists_only_uncertain_rows(client: TestClient, plant: Plant) -> None:
    client.post(
        "/api/v1/messages",
        json={
            "plant_id": plant.id,
            "text": "Line 3 ka conveyor motor band tha, bearing change kiya, 2 ghante",
        },
    )
    client.post("/api/v1/messages", json={"plant_id": plant.id, "text": "machine kharab hai"})

    queue = client.get(f"/api/v1/plants/{plant.id}/review-queue").json()
    records = client.get(f"/api/v1/plants/{plant.id}/records").json()

    assert len(queue) == 1
    assert len(records) == 1
    assert queue[0]["review_reasons"]


def test_view_source_returns_the_original_message(client: TestClient, plant: Plant) -> None:
    """Every record must be traceable to exactly what the technician wrote."""
    text = "L1 filling pump seal leakage, replaced seal, 45 min downtime"
    ingest = client.post("/api/v1/messages", json={"plant_id": plant.id, "text": text}).json()

    source = client.get(f"/api/v1/raw-records/{ingest['raw_record_id']}").json()
    assert source["raw_text"] == text


def test_view_source_404_for_unknown_id(client: TestClient) -> None:
    assert client.get("/api/v1/raw-records/nope").status_code == 404


def test_machines_endpoint_is_plant_scoped(client: TestClient, plant: Plant) -> None:
    machines = client.get(f"/api/v1/plants/{plant.id}/machines").json()
    assert len(machines) == 7
    assert all(m["asset_code"] for m in machines)


def test_llm_unavailable_returns_actionable_503(session: Session, plant: Plant) -> None:
    """A missing API key must not surface as an opaque 500."""
    from logsense_ai.llm.base import LlmError

    def _broken_pipeline() -> IngestPipeline:
        raise LlmError("No LLM API key configured.", retryable=False)

    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_pipeline] = _broken_pipeline
    try:
        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/api/v1/messages", json={"plant_id": plant.id, "text": "bearing replaced"}
        )
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "LLM_UNAVAILABLE"
        assert "fake" in body["hint"]
    finally:
        app.dependency_overrides.clear()


# --- assistant ----------------------------------------------------------------------


def _seed_history(session: Session, plant: Plant) -> None:
    from datetime import date, timedelta

    from sqlalchemy import select as _select

    from logsense_ai.domain.enums import RecordKind, RecordSource
    from logsense_ai.domain.models import Machine, MaintenanceRecord, RawRecord

    motor = session.scalars(_select(Machine).where(Machine.asset_code == "CONV-L3-MTR-01")).one()
    for i, downtime in enumerate([4.2, 3.0, 2.5]):
        raw = RawRecord(
            tenant_id=plant.tenant_id,
            plant_id=plant.id,
            source=RecordSource.IMPORT,
            external_id=f"api-{i}",
            raw_text="MTR brng noise L3 conv, replcd 6205ZZ",
        )
        session.add(raw)
        session.flush()
        session.add(
            MaintenanceRecord(
                tenant_id=plant.tenant_id,
                plant_id=plant.id,
                raw_record_id=raw.id,
                machine_id=motor.id,
                occurred_on=date.today() - timedelta(days=30 + 92 * i),
                failure_mode="Bearing Failure",
                action="Bearing replaced",
                parts=["6205ZZ"],
                downtime_hours=downtime,
                kind=RecordKind.BREAKDOWN,
            )
        )
    session.flush()


@pytest.fixture
def assistant_client(session: Session, plant: Plant, settings: Settings) -> Iterator[TestClient]:
    from logsense_ai.agent import Copilot
    from logsense_ai.api.main import get_copilot

    _seed_history(session, plant)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_copilot] = lambda: Copilot(
        session, FakeLlmClient(), settings=settings
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_ask_returns_labelled_blocks(assistant_client: TestClient, plant: Plant) -> None:
    """Clients render trust badges straight off the label, so it must always be present."""
    response = assistant_client.post(
        "/api/v1/assistant/ask",
        json={
            "plant_id": plant.id,
            "question": "Line 3 ke conveyor motor pe pichle 2 saal mein kya kya hua?",
        },
    )
    assert response.status_code == 200
    body = response.json()

    assert body["intent"] == "MACHINE_HISTORY"
    assert body["machine_name"] == "Line 3 Conveyor Motor"
    assert body["blocks"]
    assert all(b["label"] for b in body["blocks"])
    assert body["citation_count"] > 0


def test_ask_numbers_match_the_database(
    assistant_client: TestClient, session: Session, plant: Plant
) -> None:
    from logsense_ai.analytics import AnalyticsService
    from logsense_ai.analytics.service import RecordFilter

    expected = AnalyticsService(session).downtime(RecordFilter(plant_id=plant.id))
    total = expected.values["total_downtime_hours"]

    body = assistant_client.post(
        "/api/v1/assistant/ask",
        json={"plant_id": plant.id, "question": "total downtime"},
    ).json()

    assert any(str(total) in b["text"] for b in body["blocks"])


def test_trace_is_opt_in(assistant_client: TestClient, plant: Plant) -> None:
    """A mobile client should not be forced to download the trace."""
    without = assistant_client.post(
        "/api/v1/assistant/ask",
        json={"plant_id": plant.id, "question": "total downtime"},
    ).json()
    assert without["trace"] is None

    with_trace = assistant_client.post(
        "/api/v1/assistant/ask",
        json={"plant_id": plant.id, "question": "total downtime", "include_trace": True},
    ).json()
    assert with_trace["trace"]
    assert any(step["type"] == "VERIFY" for step in with_trace["trace"])


def test_ask_unknown_plant_is_404(assistant_client: TestClient) -> None:
    response = assistant_client.post(
        "/api/v1/assistant/ask", json={"plant_id": "nope", "question": "total downtime"}
    )
    assert response.status_code == 404


def test_ask_rejects_an_empty_question(assistant_client: TestClient, plant: Plant) -> None:
    response = assistant_client.post(
        "/api/v1/assistant/ask", json={"plant_id": plant.id, "question": ""}
    )
    assert response.status_code == 422


def test_ask_refuses_out_of_scope(assistant_client: TestClient, plant: Plant) -> None:
    body = assistant_client.post(
        "/api/v1/assistant/ask",
        json={"plant_id": plant.id, "question": "what is the weather today"},
    ).json()

    assert body["intent"] == "OUT_OF_SCOPE"
    assert body["tools_used"] == []


def test_ask_is_plant_scoped(assistant_client: TestClient, session: Session, plant: Plant) -> None:
    """A question against another plant must not see this plant's records."""
    other = Plant(tenant_id="other-tenant", name="Other Plant", code="OTHER-77")
    session.add(other)
    session.flush()

    body = assistant_client.post(
        "/api/v1/assistant/ask",
        json={"plant_id": other.id, "question": "total downtime"},
    ).json()

    assert "No maintenance records" in body["blocks"][0]["text"]


def test_health_reports_a_masked_database_url(client: TestClient) -> None:
    body = client.get("/health").json()
    assert "database" in body
    assert "logsense" in body["database"] or "sqlite" in body["database"]
