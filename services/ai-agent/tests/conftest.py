"""Shared fixtures.

Every test runs against an in-memory SQLite database and the deterministic fake
provider. No network, no API key, no cost — CI must never depend on a live LLM.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from logsense_ai.config import Settings
from logsense_ai.db import Base
from logsense_ai.domain.models import Plant
from logsense_ai.ingest.pipeline import IngestPipeline
from logsense_ai.llm.fake import FakeLlmClient
from logsense_ai.seed import seed_demo_plant

# Default: in-memory SQLite, so the suite is fast and needs no running services.
# Opt in to the real deployment engine with:
#     LOGSENSE_TEST_DATABASE_URL='mysql+pymysql://user:pw@127.0.0.1:3306/logsense_test'
# Dialect bugs — collation, JSON handling, VARCHAR index limits, timezone-naive
# DATETIME — only appear against the real engine, so CI should run both.
TEST_DATABASE_URL = os.environ.get("LOGSENSE_TEST_DATABASE_URL")


def _build_engine():  # type: ignore[no-untyped-def]
    if TEST_DATABASE_URL:
        engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True, future=True)
        # A shared server keeps state between runs; start from a known-empty schema.
        Base.metadata.drop_all(engine)
        return engine

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,  # one shared connection, so :memory: survives
        future=True,
    )

    # SQLite disables foreign keys by default, which would let a RESTRICT
    # constraint pass silently in tests and fail only in production. InnoDB and
    # PostgreSQL enforce them natively, so this is a SQLite-only workaround.
    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


@pytest.fixture
def session() -> Iterator[Session]:
    engine = _build_engine()
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    db = factory()
    try:
        yield db
    finally:
        db.close()
        if TEST_DATABASE_URL:
            Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture
def settings() -> Settings:
    return Settings(llm_provider="fake", default_auto_approve_threshold=0.80)


@pytest.fixture
def plant(session: Session) -> Plant:
    created = seed_demo_plant(session)
    session.commit()
    return created


@pytest.fixture
def fake_llm() -> FakeLlmClient:
    return FakeLlmClient()


@pytest.fixture
def pipeline(session: Session, fake_llm: FakeLlmClient, settings: Settings) -> IngestPipeline:
    return IngestPipeline(session, fake_llm, settings=settings)
