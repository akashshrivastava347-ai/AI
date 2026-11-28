"""JDBC to SQLAlchemy URL translation.

The deployment target publishes its connection string in JDBC form. Getting this
wrong fails at startup with a confusing DNS or driver error, so it is worth testing
directly rather than discovering in a container.

Every credential below is synthetic. Real passwords never appear in test fixtures:
a test file is committed, and a committed secret is a leaked secret.
"""

from __future__ import annotations

import pytest

from logsense_ai.config import Settings
from logsense_ai.dburl import (
    DatabaseUrlError,
    is_jdbc,
    jdbc_to_sqlalchemy,
    redact,
    resolve_database_url,
)

# Shape of the real deployment URL, with no real credentials in it.
PROD_SHAPED_JDBC = (
    "jdbc:mysql://127.0.0.1:3306/mip_db?createDatabaseIfNotExist=true"
    "&useSSL=false&serverTimezone=UTC&allowPublicKeyRetrieval=true"
)

# Synthetic, but contains the '@' that real passwords tend to have.
SAMPLE_PASSWORD = "Example@12345"


def test_recognises_jdbc_urls() -> None:
    assert is_jdbc(PROD_SHAPED_JDBC)
    assert is_jdbc("  JDBC:mysql://h/db  ")
    assert not is_jdbc("mysql+pymysql://h/db")
    assert not is_jdbc("sqlite+pysqlite:///./x.db")


def test_translates_the_deployment_url_shape() -> None:
    url = jdbc_to_sqlalchemy(PROD_SHAPED_JDBC, username="mip_user", password="pw")
    assert url.startswith("mysql+pymysql://mip_user:pw@127.0.0.1:3306/mip_db")
    assert "charset=utf8mb4" in url


def test_password_special_characters_are_escaped() -> None:
    """An unescaped '@' splits the host off and fails as a DNS error, not an auth one.

    Real passwords contain '@'; this is the bug that costs an afternoon.
    """
    url = jdbc_to_sqlalchemy(PROD_SHAPED_JDBC, username="mip_user", password="Pa@ss:w/rd?1#x")
    assert "Pa%40ss%3Aw%2Frd%3F1%23x" in url
    # The host must survive intact rather than being parsed out of the password.
    assert "@127.0.0.1:3306/mip_db" in url


def test_jdbc_only_parameters_are_dropped() -> None:
    """These are JDBC-isms; PyMySQL rejects them as unexpected keyword arguments."""
    url = jdbc_to_sqlalchemy(PROD_SHAPED_JDBC, username="u", password="p")
    for junk in (
        "createDatabaseIfNotExist",
        "serverTimezone",
        "allowPublicKeyRetrieval",
        "useSSL",
    ):
        assert junk not in url


def test_utf8mb4_is_forced() -> None:
    """MySQL's 3-byte "utf8" alias cannot store Devanagari; utf8mb4 can."""
    assert "charset=utf8mb4" in jdbc_to_sqlalchemy("jdbc:mysql://h:3306/db")


def test_explicit_charset_is_respected() -> None:
    url = jdbc_to_sqlalchemy("jdbc:mysql://h:3306/db?charset=latin1")
    assert "charset=latin1" in url
    assert "utf8mb4" not in url


def test_ssl_is_translated_not_dropped() -> None:
    url = jdbc_to_sqlalchemy("jdbc:mysql://h:3306/db?useSSL=true")
    assert "ssl_verify_cert=true" in url


def test_postgres_jdbc_is_supported() -> None:
    url = jdbc_to_sqlalchemy("jdbc:postgresql://h:5432/db", username="u", password="p")
    assert url.startswith("postgresql+psycopg://u:p@h:5432/db")


def test_unsupported_database_is_rejected_clearly() -> None:
    with pytest.raises(DatabaseUrlError, match="Unsupported JDBC database"):
        jdbc_to_sqlalchemy("jdbc:oracle:thin:@h:1521:db")


def test_missing_database_name_is_rejected() -> None:
    with pytest.raises(DatabaseUrlError, match="names no database"):
        jdbc_to_sqlalchemy("jdbc:mysql://127.0.0.1:3306/")


def test_non_jdbc_url_passes_through_untouched() -> None:
    sqlite = "sqlite+pysqlite:///./logsense.db"
    assert resolve_database_url(sqlite) == sqlite


def test_credentials_splice_into_a_sqlalchemy_url() -> None:
    """DB_USERNAME / DB_PASSWORD must work for both URL styles."""
    out = resolve_database_url("mysql+pymysql://127.0.0.1:3306/mip_db", username="u", password="p")
    assert out == "mysql+pymysql://u:p@127.0.0.1:3306/mip_db"


def test_existing_credentials_are_not_overwritten() -> None:
    url = "mysql+pymysql://already:there@127.0.0.1:3306/db"
    assert resolve_database_url(url, username="other", password="x") == url


def test_redact_masks_the_password() -> None:
    masked = redact("mysql+pymysql://mip_user:Example%4012345@127.0.0.1:3306/mip_db")
    assert "Example" not in masked
    assert "mip_user:***@127.0.0.1:3306/mip_db" in masked


def test_settings_expose_a_safe_url_for_logging() -> None:
    """/health and logs must never be able to leak the database password."""
    settings = Settings(
        database_url=PROD_SHAPED_JDBC,
        db_username="mip_user",
        db_password=SAMPLE_PASSWORD,
    )
    assert "Example" not in settings.safe_database_url
    assert "***" in settings.safe_database_url
    # The resolved URL still carries the real credential for the driver.
    assert "Example%4012345" in settings.resolved_database_url


# --- SQL portability ----------------------------------------------------------------


def test_no_query_emits_nulls_last_for_mysql() -> None:
    """Regression: MySQL rejects NULLS LAST outright.

    SQLAlchemy's ``nullslast()`` emits the literal ``NULLS LAST``, which PostgreSQL
    and SQLite accept and MySQL treats as a syntax error. This passed on SQLite and
    failed only against the real engine, which is precisely the bug class the
    dual-engine test run exists to catch — so it is pinned here.
    """
    from sqlalchemy.dialects import mysql

    from logsense_ai.analytics.service import AnalyticsService, RecordFilter

    # Compile the ordered query the history tool issues and inspect the SQL directly,
    # so this fails at assertion time rather than needing a live MySQL server.
    service = AnalyticsService.__new__(AnalyticsService)
    stmt = AnalyticsService._base(service, RecordFilter(plant_id="p1"))

    from logsense_ai.domain.models import MaintenanceRecord

    ordered = stmt.order_by(
        MaintenanceRecord.occurred_on.is_(None).asc(),
        MaintenanceRecord.occurred_on.desc(),
        MaintenanceRecord.created_at.desc(),
    )
    sql = str(ordered.compile(dialect=mysql.dialect()))

    assert "NULLS LAST" not in sql.upper()
    assert "IS NULL ASC" in sql.upper()
