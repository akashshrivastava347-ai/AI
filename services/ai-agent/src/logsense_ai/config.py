"""Runtime configuration.

Every secret is read from the environment. Nothing sensitive is ever hard-coded,
committed, or logged — see docs/03-INDUSTRY-READINESS.md section 3.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="LOGSENSE_",
        extra="ignore",
    )

    # --- storage -------------------------------------------------------------------
    # Accepts either a SQLAlchemy URL or a JDBC URL (the deployment target is MySQL
    # and its connection string is published in JDBC form). Credentials are kept
    # OUT of this value so it can be logged; they come from the two fields below.
    database_url: str = Field(
        default="sqlite+pysqlite:///./logsense.db",
        description="SQLAlchemy or JDBC URL. SQLite for local dev; MySQL/PostgreSQL otherwise.",
    )
    db_username: str | None = None
    db_password: str | None = Field(default=None, repr=False)
    sql_echo: bool = False

    @property
    def resolved_database_url(self) -> str:
        """The SQLAlchemy URL, with JDBC translated and credentials spliced in."""
        from logsense_ai.dburl import resolve_database_url

        return resolve_database_url(
            self.database_url, username=self.db_username, password=self.db_password
        )

    @property
    def safe_database_url(self) -> str:
        """Password-masked form, safe to log or expose on /health."""
        from logsense_ai.dburl import redact

        return redact(self.resolved_database_url)

    # --- LLM provider --------------------------------------------------------------
    # The API key is NEVER stored in code or committed. Export it, or put it in a
    # .env file that is git-ignored:  LOGSENSE_LLM_API_KEY=sk-...
    llm_provider: str = Field(default="openai", description="openai | gemini | fake")
    llm_api_key: str | None = Field(default=None, repr=False)
    llm_base_url: str | None = None

    # Cheap, fast model for bulk row and message extraction. Quality model is used
    # later for planning and answer composition (Story 3+).
    # Defaults suit OpenAI. For Gemini, set these explicitly — model aliases there
    # are retired without notice, and a retired alias is a silent outage.
    llm_model_extract: str = "gpt-4o-mini"
    llm_model_reason: str = "gpt-4o"

    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2

    # Gemini only. Extraction is a mechanical transformation, not a reasoning task, so
    # thinking tokens buy nothing and cost ~30% more latency (measured: 13.7s -> 9.7s
    # per row). Set to 0 to disable, None to leave the model's default alone. Ignored
    # by providers with no equivalent.
    llm_thinking_budget: int | None = None

    # Cost tracking, USD per 1M tokens. These DEFAULTS ARE OPENAI'S gpt-4o-mini rates.
    # Set them explicitly for any other provider, or recorded costs will be wrong —
    # they are a per-tenant margin input, not a decoration (docs/03 section 6).
    # Recorded costs are never recomputed retroactively when rates change.
    llm_cost_input_per_mtok_usd: float = 0.15
    llm_cost_output_per_mtok_usd: float = 0.60
    usd_to_inr: float = 88.0

    # --- extraction / routing ------------------------------------------------------
    default_auto_approve_threshold: float = Field(
        default=0.80,
        ge=0.0,
        le=1.0,
        description="Overall confidence at or above which a record skips human review. "
        "Overridable per plant.",
    )
    fuzzy_match_floor: float = Field(
        default=0.60,
        ge=0.0,
        le=1.0,
        description="Below this, the resolver reports no candidate rather than guessing.",
    )

    # --- app -----------------------------------------------------------------------
    app_env: str = "dev"
    log_level: str = "INFO"

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in {"prod", "production"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
