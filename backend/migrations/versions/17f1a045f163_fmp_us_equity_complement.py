"""Install the FMP complement of Twelve Data US equities: one historical-only dataset (#852).

Revision ID: 17f1a045f163
Revises: 7f2aee5ed129

``us_equity_fmp_eod`` accepts FMP's end-of-day rows for the US listings a Twelve
Data date has no result for. It is filled by historical backfills only: it has no
daily schedule, no Full declaration and no scheduler binding, so the FMP control's
daily scope is unchanged. Its rows rank below Twelve Data in source precedence.

The FMP Fetcher's Source credential is widened to it only while it still holds
exactly the three index datasets; any other scope is an operator's and is kept.
Deployment's credential reconciliation applies the catalog scope as well.

Frozen migration inputs: never import the live catalog or seed. The schedule
inspection used by the deploy preflight and seed stays 21e8f89c680b's: this
dataset has no schedule to inspect.

Downgrade removes what this revision added and refuses once the dataset has been
used, because its runs, requests and rows cannot be removed by a schema rollback.
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "17f1a045f163"
down_revision = "7f2aee5ed129"
branch_labels = None
depends_on = None

DATASET = "us_equity_fmp_eod"
NAME = "美股日K（FMP 互補）"
DESCRIPTION = "fmp market_eod.v2 historical complement of twelve_data"
# The FMP Fetcher credential's scope before and after, in the catalog's order.
PREVIOUS_SCOPE = ["hk_index_eod", "us_dollar_index_eod", "us_index_eod"]
STAGED_SCOPE = ["hk_index_eod", "us_dollar_index_eod", "us_equity_fmp_eod", "us_index_eod"]
# Tables that hold rows of a dataset once it has been used.
USAGE_TABLES = ("ingestion_run", "provider_work", "historical_backfill_request")
# The seed's declaration at this revision, frozen.
CONFIG = {
    "schema_id": "market_eod",
    "accepted_schema_versions": [2],
    "current_schema_version": 2,
    "schema_enforcement": "enforce",
    "allowed_sources": ["fmp"],
    "defaults": {"market": "US", "asset_class": "equity", "currency": "USD"},
    "delivery_expectation": {
        "delivery_mode": "full_snapshot",
        "baseline": {
            "strategy": "rolling_median",
            "scope": "dataset_source_schema",
            "window_size": 7,
            "minimum_history": 3,
        },
        "record_count": {
            "minimum_record_count": 0,
            "maximum_count_drop_ratio": 0.1,
            "action": "warn",
        },
        "freshness": {
            "maximum_fetch_age_hours": 36,
            "allowed_clock_skew_minutes": 5,
            "action": "warn",
        },
        "latest_date": {
            "calendar_market": "US",
            "timezone": "America/New_York",
            "market_close_time": "16:00:00",
            "availability_grace_minutes": 120,
            "action": "warn",
        },
        "missing_delivery": {"action": "disabled", "expected_sources": []},
        "schedule": {
            "enabled": False,
            "slot_id": "western_markets_window",
            "local_time": "17:00:00",
            "timezone": "Asia/Taipei",
            "target_date_lag_days": 0,
            "expected_sources": ["fmp"],
        },
    },
    "source_precedence": ["twelve_data", "fmp"],
}


def _set_scope(bind, current: list[str], target: list[str]) -> None:
    """Move the FMP Source credential between scopes, only from exactly ``current``."""
    bind.execute(
        sa.text(
            "UPDATE source_client SET allowed_datasets = CAST(:target AS jsonb), updated_at = now() "
            "WHERE lower(trim(source_name)) = 'fmp' AND revoked_at IS NULL "
            "AND jsonb_typeof(allowed_datasets) = 'array' "
            "AND allowed_datasets @> CAST(:current AS jsonb) "
            "AND allowed_datasets <@ CAST(:current AS jsonb)"
        ),
        {"target": json.dumps(target), "current": json.dumps(current)},
    )


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "INSERT INTO dataset_registry (dataset_key, name, description, asset_class, "
            "market, frequency, is_active, config, created_at, updated_at) "
            "VALUES (:key, :name, :description, 'equity', 'US', 'daily', true, "
            "CAST(:config AS jsonb), now(), now()) ON CONFLICT (dataset_key) DO NOTHING"
        ),
        {
            "key": DATASET,
            "name": NAME,
            "description": DESCRIPTION,
            "config": json.dumps(CONFIG, ensure_ascii=False),
        },
    )
    _set_scope(bind, PREVIOUS_SCOPE, STAGED_SCOPE)


def downgrade() -> None:
    bind = op.get_bind()
    for table in USAGE_TABLES:
        used = bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE dataset_key = :key LIMIT 1"), {"key": DATASET}
        ).first()
        if used:
            raise RuntimeError(
                f"FMP dataset {DATASET} has been used; downgrade is blocked (rows in {table})"
            )
    _set_scope(bind, STAGED_SCOPE, PREVIOUS_SCOPE)
    bind.execute(sa.text("DELETE FROM dataset_registry WHERE dataset_key = :key"), {"key": DATASET})
