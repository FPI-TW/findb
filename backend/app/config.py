"""
Application configuration management.
"""

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Application
    APP_NAME: str = "FinDB"
    APP_VERSION: str = "0.1.0"
    APP_ROLE: str = "all"
    DEBUG: bool = False
    PORT: int = 8080
    APP_ENVIRONMENT: Literal["local", "staging", "production"] = "local"
    HK_T3_ALERT_MODE: Literal["off", "shadow", "active"] = "shadow"
    EOD_LONG_GAP_TRADING_DAYS: int = Field(default=5, ge=1, le=366)
    # Kept as a deployment assertion: the legacy execution protocol is retired.
    PROVIDER_WORK_REQUIRED: bool = True

    @field_validator("PROVIDER_WORK_REQUIRED", mode="after")
    @classmethod
    def require_provider_work_protocol(cls, value: Any) -> bool:
        if not value:
            raise ValueError(
                "PROVIDER_WORK_REQUIRED cannot be false; provider work protocol is required"
            )
        return True

    TWELVE_DATA_SKIP_NON_TRADING_DAYS: bool = True
    FINLAB_SKIP_NON_TRADING_DAYS: bool = True
    TAIFEX_SKIP_NON_TRADING_DAYS: bool = True
    FACTSET_SKIP_NON_TRADING_DAYS: bool = True
    HKEX_SKIP_NON_TRADING_DAYS: bool = True
    FMP_SKIP_NON_TRADING_DAYS: bool = True
    TWSE_SKIP_NON_TRADING_DAYS: bool = True
    TPEX_SKIP_NON_TRADING_DAYS: bool = True

    @field_validator(
        "TWELVE_DATA_SKIP_NON_TRADING_DAYS",
        "FINLAB_SKIP_NON_TRADING_DAYS",
        "TAIFEX_SKIP_NON_TRADING_DAYS",
        "FACTSET_SKIP_NON_TRADING_DAYS",
        "HKEX_SKIP_NON_TRADING_DAYS",
        "FMP_SKIP_NON_TRADING_DAYS",
        "TWSE_SKIP_NON_TRADING_DAYS",
        "TPEX_SKIP_NON_TRADING_DAYS",
        mode="before",
    )
    @classmethod
    def validate_provider_calendar_policy(cls, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value in {"true", "false"}:
            return value == "true"
        raise ValueError("provider calendar switch must be true or false")

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://findb:findb@localhost:5435/findb"
    FINDB_REMOTE_DATABASE_URL: str = "postgresql+asyncpg://findb:findb@localhost:5435/findb"
    DATABASE_POOL_SIZE: int = 5
    DATABASE_MAX_OVERFLOW: int = 10

    # API
    API_V1_PREFIX: str = "/api/v1"
    API_KEY_HEADER: str = "X-API-Key"

    # Source API clients are DB-backed; no shared runtime credential exists.
    SOURCE_TRUST_PROXY_HEADERS: bool = False
    SOURCE_MAX_PAYLOAD_BYTES: int = 1_000_000
    SOURCE_MAX_DATA_ITEMS: int = 5_000

    # Cloudflare R2. Each credential is given to one role only (see
    # docs/operations/deployment.md): Worker holds the Raw reader and the Canonical
    # publisher, Serve the Canonical reader. Empty means this role has none.
    CLOUDFLARE_R2_ACCOUNT_ID: str = ""
    CLOUDFLARE_R2_RAW_BUCKET: str = ""
    CLOUDFLARE_R2_RAW_READER_ACCESS_KEY_ID: str = ""
    CLOUDFLARE_R2_RAW_READER_SECRET_ACCESS_KEY: str = ""
    CLOUDFLARE_R2_RAW_READER_SESSION_TOKEN: str = ""
    CLOUDFLARE_R2_CANONICAL_BUCKET: str = ""
    CLOUDFLARE_R2_CANONICAL_PUBLISHER_ACCESS_KEY_ID: str = ""
    CLOUDFLARE_R2_CANONICAL_PUBLISHER_SECRET_ACCESS_KEY: str = ""
    CLOUDFLARE_R2_CANONICAL_PUBLISHER_SESSION_TOKEN: str = ""
    CLOUDFLARE_R2_CANONICAL_READER_ACCESS_KEY_ID: str = ""
    CLOUDFLARE_R2_CANONICAL_READER_SECRET_ACCESS_KEY: str = ""
    CLOUDFLARE_R2_CANONICAL_READER_SESSION_TOKEN: str = ""

    # Intraday and panel day objects are merged into month objects by the Worker in
    # idle time.  A month is merged once it ended more than the grace days ago
    # (calendar days in the exchange time zone, not trading days); an interval of 0
    # disables the merge loop.  The batch size applies to each of the two kinds.
    INTRADAY_MERGE_INTERVAL_SECONDS: int = 900
    INTRADAY_MERGE_GRACE_DAYS: int = 3
    INTRADAY_MERGE_BATCH_SIZE: int = 100
    # Serve reads of canonical intraday objects, per process: concurrent reads,
    # how long a query waits for a free read before answering 503, and the bytes
    # of recently read days kept in memory.
    INTRADAY_SERVE_MAX_CONCURRENT_READS: int = 4
    INTRADAY_SERVE_READ_WAIT_SECONDS: float = 2.0
    INTRADAY_SERVE_CACHE_BYTES: int = 64 * 1024 * 1024
    # Lifetime of the presigned object URLs in an intraday download manifest.
    INTRADAY_DOWNLOAD_URL_TTL_SECONDS: int = 900

    # Durable normalization queue
    CELERY_BROKER_URL: str = "amqp://findb:findb@localhost:5672/%2Ffindb"
    NORMALIZATION_EXCHANGE: str = "findb.ingestion.v1"
    NORMALIZATION_QUEUE: str = "findb.normalize.v1"
    NORMALIZATION_DLQ: str = "findb.normalize.dlq.v1"
    NORMALIZATION_MAX_ATTEMPTS: int = 5
    NORMALIZATION_RETRY_BASE_SECONDS: int = 30
    NORMALIZATION_RETRY_MAX_SECONDS: int = 900
    NORMALIZATION_TASK_SOFT_TIME_LIMIT: int = 1_800
    NORMALIZATION_TASK_TIME_LIMIT: int = 2_100
    NORMALIZATION_LEASE_SECONDS: int = 2_400
    # Bounded wait for a held dataset lock before falling back to a delayed redelivery.
    NORMALIZATION_LOCK_WAIT_MS: int = 10_000
    NORMALIZATION_CONSUMER_TIMEOUT_MS: int = 3_600_000
    OUTBOX_POLL_SECONDS: float = 1.0
    OUTBOX_BATCH_SIZE: int = 100
    OUTBOX_CLAIM_SECONDS: int = 60
    OUTBOX_RECONCILE_SECONDS: int = 30
    # The dispatcher never waits without a limit (#894). RabbitMQ gets this long to
    # accept and to confirm one publish.
    OUTBOX_PUBLISH_TIMEOUT_SECONDS: float = Field(default=10, gt=0)
    # PostgreSQL cancels any dispatcher statement that runs longer than this.
    DISPATCHER_STATEMENT_TIMEOUT_SECONDS: float = Field(default=60, gt=0)
    # Without publish-loop progress for this long the dispatcher exits and is
    # restarted. Keep it above the statement, publish and TCP keepalive limits.
    DISPATCHER_STALL_EXIT_SECONDS: float = Field(default=180, gt=0)
    INGESTION_ATTEMPT_STALE_SECONDS: int = Field(default=300, gt=0)
    INGESTION_ATTEMPT_RECONCILE_BATCH_SIZE: int = Field(default=100, gt=0, le=1_000)
    DELIVERY_MONITOR_SECONDS: float = Field(default=60, gt=0)
    DELIVERY_MONITOR_TIMEOUT_SECONDS: float = Field(default=30, gt=0)
    # Overdue plans fully reclassified per scan to correct summary drift, in rotation.
    DELIVERY_MONITOR_AUDIT_PLANS: int = Field(default=10, ge=0, le=100)
    # Dashboard heartbeat/cycle thresholds only; Backend never drives Fetcher
    # polling. Must match Fetcher bootstrap ``poll_seconds`` (30 in every environment).
    SCHEDULER_EXPECTED_CYCLE_INTERVAL_SECONDS: int = Field(default=30, ge=1, le=30)

    # Serve API access is provided only by DB-backed keys when enabled.
    SERVE_REQUIRE_AUTH: bool = False

    # Admin machine access is DB-backed. This key is bootstrap/recovery only.
    ADMIN_BREAK_GLASS_API_KEY: str = ""
    ADMIN_SESSION_HOURS: int = Field(default=8, ge=1, le=168)
    ADMIN_LOGIN_RATE_LIMIT_REQUESTS: int = Field(default=5, ge=1)
    ADMIN_LOGIN_RATE_LIMIT_WINDOW: int = Field(default=300, ge=1)
    # Total login attempts per trusted client IP across all usernames.
    ADMIN_LOGIN_IP_RATE_LIMIT_REQUESTS: int = Field(default=20, ge=1)
    # Wrong current passwords one session may submit to change-password before it is revoked.
    ADMIN_PASSWORD_CHANGE_MAX_FAILURES: int = Field(default=5, ge=1)
    CREDENTIAL_USAGE_FLUSH_SECONDS: int = Field(default=60, ge=1)

    # Rate Limiting
    RATE_LIMIT_REQUESTS: int = 100
    RATE_LIMIT_WINDOW: int = 60  # seconds
    # Upper bound on tracked identities per in-process limiter; the least recently
    # used identity is evicted first.
    RATE_LIMIT_MAX_TRACKED_KEYS: int = Field(default=10_000, ge=1)

    # Raw Data Retention
    RAW_RETENTION_ENABLED: bool = True
    RAW_RETENTION_DAYS: int = 30

    # Server-side copies cleared by the daily raw-cleanup pass (scripts/retention.py)
    PREPARED_BODY_RETENTION_DAYS: int = Field(default=7, ge=1)
    CALENDAR_IMPORT_PREVIEW_RETENTION_DAYS: int = Field(default=1, ge=1)
    ADMIN_SESSION_RETENTION_DAYS: int = Field(default=30, ge=1)

    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        case_sensitive=True,
        extra="ignore",
    )

    @model_validator(mode="after")
    def validate_environment_metadata(self) -> "Settings":
        legacy = os.getenv("DEPLOYMENT_TARGET")
        if legacy is not None and (
            "APP_ENVIRONMENT" not in self.model_fields_set or legacy != self.APP_ENVIRONMENT
        ):
            raise ValueError("APP_ENVIRONMENT conflicts with legacy deployment metadata")
        return self

    @model_validator(mode="before")
    @classmethod
    def validate_environment_input(cls, value: Any) -> Any:
        if isinstance(value, dict) and "DEPLOYMENT_TARGET" in value:
            if value.get("APP_ENVIRONMENT") != value["DEPLOYMENT_TARGET"]:
                raise ValueError("APP_ENVIRONMENT conflicts with legacy deployment metadata")
        return value


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
