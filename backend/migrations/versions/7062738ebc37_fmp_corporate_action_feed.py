"""Install FMP's US corporate action feed under the FMP control, and schedule inspection.

Revision ID: 7062738ebc37
Revises: c3e5a7b9d1f2

The provider catalog now lists ``us_corporate_action`` (FMP, 08:00 New York time on
the trade date, contract ``corporate_action_calendar`` v1): the split and dividend
calendars, one fixed member per table (#606). The dataset is created here and bound
to the existing control ``full_market_fmp_v1``, whose clock stays that of FMP's
earliest feed (20:00 Hong Kong). The FMP Source credential is widened only from
exactly the four datasets it holds. Acquisition starts after an operator publishes
the first universe baseline and starts the control.

Frozen migration inputs: never import the live catalog or seed. This revision
replaces 567a2df20b6e as the schedule inspection used by the deploy preflight and
seed: its targets are that revision's plus this feed. Every other row is judged by
567a2df20b6e's own frozen rules.

Downgrade removes what this revision added and refuses once the dataset has been
used, because its universes, plans, runs and stored calendars cannot be removed by
a schema rollback.
"""

import functools
import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "7062738ebc37"
down_revision = "c3e5a7b9d1f2"
branch_labels = None
depends_on = None

PROVIDER = "fmp"
DATASET = "us_corporate_action"
SCHEDULER_KEY = "full_market_fmp_v1"
ZONE = "America/New_York"
# dataset: provider, timezone, target clock, known old states, monitor clock, day offset
NEW_FEEDS = {DATASET: (PROVIDER, ZONE, "08:00:00", (), None, 0)}
TARGET_DATE_LAGS = {DATASET: 0}
NAME = "美股分割與股息"
DESCRIPTION = (
    "Staged fmp corporate_action_calendar.v1 split and dividend calendars; "
    "one fixed member per table"
)
# The FMP Source credential's scope before and after.
PREVIOUS_SCOPE = ["hk_index_eod", "us_dollar_index_eod", "us_equity_fmp_eod", "us_index_eod"]
STAGED_SCOPE = sorted([*PREVIOUS_SCOPE, DATASET])
# Tables that hold rows of a dataset once it has been used.
USAGE_TABLES = (
    "universe_release",
    "daily_delivery_plan",
    "daily_execution_decision",
    "full_market_admission_feed",
    "full_market_dataset_state",
    "ingestion_run",
    "provider_work",
    "historical_backfill_request",
    "corporate_action_publication",
)
# The seed's declaration at this revision, frozen.
CONFIG = {
    "schema_id": "corporate_action_calendar",
    "accepted_schema_versions": [1],
    "current_schema_version": 1,
    "schema_enforcement": "enforce",
    "allowed_sources": [PROVIDER],
    "defaults": {"market": "US", "asset_class": "equity", "currency": "USD"},
    "delivery_expectation": {
        "delivery_mode": "incremental",
        "baseline": {
            "strategy": "rolling_median",
            "scope": "dataset_source_schema",
            "window_size": 7,
            "minimum_history": 3,
            "enabled": False,
        },
        "record_count": {
            "minimum_record_count": 0,
            "maximum_count_drop_ratio": 0.1,
            "action": "disabled",
        },
        "freshness": {
            "maximum_fetch_age_hours": 36,
            "allowed_clock_skew_minutes": 5,
            "action": "warn",
        },
        "latest_date": {
            "calendar_market": "US",
            "timezone": ZONE,
            "market_close_time": "16:00:00",
            "availability_grace_minutes": 120,
            "action": "warn",
        },
        "missing_delivery": {"action": "disabled", "expected_sources": []},
        "schedule": {
            "enabled": False,
            "slot_id": "western_markets_window",
            "local_time": "08:00:00",
            "timezone": ZONE,
            "target_date_lag_days": 0,
            "expected_sources": [PROVIDER],
        },
    },
    "full_market": {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": "US",
    },
    "source_precedence": [PROVIDER],
}


@functools.cache
def _previous_revision():
    """The frozen 567a2df20b6e rules, loaded by path like the deploy preflight."""
    path = Path(__file__).with_name("567a2df20b6e_tw_institutional_schedule.py")
    spec = importlib.util.spec_from_file_location("catalog_schedule_tw_institutional", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The complete targets this revision governs, for callers that read them.
FEEDS = {**_previous_revision().FEEDS, **NEW_FEEDS}
CONTROLS = _previous_revision().CONTROLS


def _project_new(key: str, config: dict) -> tuple[str, dict]:
    """The corporate action feed has no older shape: only its own targets are compliant."""
    provider, zone, clock, _, _, _ = NEW_FEEDS[key]
    try:
        expectation = config["delivery_expectation"]
        schedule = expectation["schedule"]
        fields = ("timezone", "local_time", "target_date_lag_days", "expected_sources")
        current = tuple(schedule.get(field) for field in fields)
        if type(schedule.get("target_date_lag_days")) is not int or current != (
            zone,
            clock,
            TARGET_DATE_LAGS[key],
            [provider],
        ):
            return "unknown_difference", config
        monitor = expectation["missing_delivery"]
        if any(
            monitor.get(field) is not None
            for field in ("deadline_local_time", "deadline_timezone", "deadline_day_offset")
        ):
            return "unknown_difference", config
    except (KeyError, TypeError, AttributeError):
        return "unknown_difference", config
    return "already_compliant", deepcopy(config)


def project_config(key: str, config: dict, *, reverse: bool = False) -> tuple[str, dict]:
    if key in NEW_FEEDS:
        return _project_new(key, config)
    return _previous_revision().project_config(key, config, reverse=reverse)


def inspect(
    connection, *, lock: bool = False, reverse: bool = False
) -> tuple[list[dict], list[dict], list[dict]]:
    """567a2df20b6e's report, with the corporate action dataset judged here."""
    report, dataset_updates, control_updates = _previous_revision().inspect(
        connection, lock=lock, reverse=reverse
    )
    rows = connection.execute(
        sa.text("SELECT dataset_key, config FROM dataset_registry WHERE dataset_key = :key"),
        {"key": DATASET},
    ).mappings()
    for row in rows:
        status, _ = _project_new(row["dataset_key"], row["config"])
        report.append({"kind": "dataset", "key": row["dataset_key"], "status": status})
    return report, dataset_updates, control_updates


def _require_compliant(connection) -> None:
    report, _, _ = inspect(connection, lock=True)
    unknown = [row["key"] for row in report if row["status"] == "unknown_difference"]
    if unknown:
        raise RuntimeError("Catalog schedule preflight unknown differences: " + ", ".join(unknown))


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
        {"key": DATASET, "name": NAME, "description": DESCRIPTION, "config": json.dumps(CONFIG)},
    )
    bind.execute(
        sa.text(
            "INSERT INTO scheduler_dataset (scheduler_key, dataset_key) "
            "VALUES (:scheduler, :key) ON CONFLICT DO NOTHING"
        ),
        {"scheduler": SCHEDULER_KEY, "key": DATASET},
    )
    _set_scope(bind, PREVIOUS_SCOPE, STAGED_SCOPE)
    # A row this revision did not write (ON CONFLICT) must still meet the targets.
    _require_compliant(bind)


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
    # Operators may have issued narrower keys since upgrade. The older Backend
    # rejects the entire credential if even one retired dataset remains in scope.
    bind.execute(
        sa.text(
            """
            UPDATE source_client
            SET allowed_datasets = allowed_datasets - CAST(:key AS text),
                revoked_at = CASE WHEN allowed_datasets - CAST(:key AS text) = '[]'::jsonb
                                  THEN now() END,
                updated_at = now()
            WHERE revoked_at IS NULL AND jsonb_typeof(allowed_datasets) = 'array'
              AND allowed_datasets ? CAST(:key AS text)
            """
        ),
        {"key": DATASET},
    )
    bind.execute(
        sa.text("DELETE FROM scheduler_dataset WHERE dataset_key = :key"), {"key": DATASET}
    )
    bind.execute(sa.text("DELETE FROM dataset_registry WHERE dataset_key = :key"), {"key": DATASET})
