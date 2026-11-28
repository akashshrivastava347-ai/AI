"""Database engine, session management and the declarative base."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from logsense_ai.config import get_settings


class Base(DeclarativeBase):
    """Declarative base for every ORM model."""


def _engine_kwargs(url: str) -> dict:
    if url.startswith("sqlite"):
        # check_same_thread off for FastAPI's threadpool.
        return {"connect_args": {"check_same_thread": False}}

    kwargs: dict = {
        # A recycled or server-closed connection must not surface as a request error.
        "pool_pre_ping": True,
        # MySQL closes idle connections after wait_timeout (8h by default, but often
        # minutes behind a proxy). Recycling below any plausible server timeout turns
        # "MySQL server has gone away" from a user-visible 500 into a no-op.
        "pool_recycle": 1800,
        "pool_size": 5,
        "max_overflow": 10,
    }
    if url.startswith("mysql"):
        # Keep DDL and DML in one transaction where the engine allows it, and make
        # isolation explicit rather than inheriting whatever the server was tuned to.
        kwargs["isolation_level"] = "READ COMMITTED"
    return kwargs


_settings = get_settings()
_url = _settings.resolved_database_url
engine = create_engine(
    _url,
    echo=_settings.sql_echo,
    future=True,
    **_engine_kwargs(_url),
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope. Commits on success, rolls back on any exception."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session."""
    with session_scope() as session:
        yield session
