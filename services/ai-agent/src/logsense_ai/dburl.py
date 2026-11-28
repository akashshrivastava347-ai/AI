"""Database URL handling.

The deployment target supplies a **JDBC** URL (the original blueprint was Java):

    jdbc:mysql://127.0.0.1:3306/mip_db?createDatabaseIfNotExist=true&useSSL=false...

SQLAlchemy cannot read that. Rather than make somebody hand-translate it into
``mysql+pymysql://...`` and get the credentials or the query string subtly wrong, we
accept the JDBC form directly and convert it. Credentials are never part of the URL
we accept from configuration — they arrive as separate settings, so a URL can be
logged without leaking a password.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

# JDBC flags that mean nothing to a Python driver. Passing them through produces
# "unexpected keyword argument" errors from PyMySQL, so they are dropped explicitly
# rather than silently.
_JDBC_ONLY_PARAMS = {
    "createdatabaseifnotexist",
    "allowpublickeyretrieval",
    "servertimezone",
    "usessl",
    "useunicode",
    "characterencoding",
    "zerodatetimebehavior",
    "autoreconnect",
    "nulldatabasemeansCurrent".lower(),
    "rewritebatchedstatements",
    "cachePrepStmts".lower(),
    "useserverprepstmts",
}

_DRIVER_BY_SCHEME = {
    "mysql": "mysql+pymysql",
    "mariadb": "mysql+pymysql",
    "postgresql": "postgresql+psycopg",
    "postgres": "postgresql+psycopg",
}


class DatabaseUrlError(ValueError):
    """The configured database URL cannot be used."""


def is_jdbc(url: str) -> bool:
    return url.strip().lower().startswith("jdbc:")


def jdbc_to_sqlalchemy(
    jdbc_url: str, *, username: str | None = None, password: str | None = None
) -> str:
    """Translate a JDBC URL into a SQLAlchemy URL.

    ``createDatabaseIfNotExist=true`` is intentionally NOT honoured. Creating a
    schema as a side effect of connecting is a JDBC convenience that hides a real
    decision; the database is created once, deliberately, by whoever owns it, and
    migrations manage everything inside it.
    """
    raw = jdbc_url.strip()
    if not is_jdbc(raw):
        raise DatabaseUrlError(f"Not a JDBC URL: {raw[:40]!r}")

    # jdbc:mysql://host:port/db?params  ->  mysql://host:port/db?params
    body = raw[len("jdbc:") :]
    scheme = body.split(":", 1)[0].lower()
    driver = _DRIVER_BY_SCHEME.get(scheme)
    if driver is None:
        raise DatabaseUrlError(
            f"Unsupported JDBC database {scheme!r}. Supported: "
            f"{', '.join(sorted(_DRIVER_BY_SCHEME))}."
        )

    parts = urlsplit(body)
    database = parts.path.lstrip("/")
    if not database:
        raise DatabaseUrlError(f"JDBC URL names no database: {raw[:60]!r}")

    kept: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in _JDBC_ONLY_PARAMS:
            continue
        kept.append((key, value))

    # TLS is expressed differently per driver, so translate rather than drop.
    jdbc_params = {k.lower(): v.lower() for k, v in parse_qsl(parts.query)}
    if driver.startswith("mysql") and jdbc_params.get("usessl") == "true":
        kept.append(("ssl_verify_cert", "true"))

    # utf8mb4 is not MySQL's historical default, and the 3-byte "utf8" alias cannot
    # store Devanagari. Forcing it here is what lets a Hindi machine name round-trip.
    if driver.startswith("mysql") and not any(k.lower() == "charset" for k, _ in kept):
        kept.append(("charset", "utf8mb4"))

    credentials = ""
    if username:
        # Quoted because a password may contain @ : / ? # — e.g. "Pa@ss1" would
        # otherwise split the host off at the @ and fail with a confusing DNS error.
        credentials = quote(username, safe="")
        if password:
            credentials += f":{quote(password, safe='')}"
        credentials += "@"

    query = f"?{urlencode(kept)}" if kept else ""
    return f"{driver}://{credentials}{parts.netloc}/{database}{query}"


def resolve_database_url(
    url: str, *, username: str | None = None, password: str | None = None
) -> str:
    """Return a SQLAlchemy URL, accepting either a JDBC or a SQLAlchemy URL."""
    if is_jdbc(url):
        return jdbc_to_sqlalchemy(url, username=username, password=password)

    # A SQLAlchemy URL with no credentials, plus separately configured ones: splice
    # them in so DB_USERNAME / DB_PASSWORD work the same way for both URL styles.
    if username and "@" not in url.split("://", 1)[-1].split("/", 1)[0]:
        scheme, _, rest = url.partition("://")
        creds = quote(username, safe="")
        if password:
            creds += f":{quote(password, safe='')}"
        return f"{scheme}://{creds}@{rest}"
    return url


def redact(url: str) -> str:
    """Mask the password so a URL can be logged or shown in /health safely."""
    return re.sub(r"://([^:/@]+):[^@]*@", r"://\1:***@", url)
