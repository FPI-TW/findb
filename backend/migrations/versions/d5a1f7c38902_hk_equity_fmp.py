"""Install HK equity EOD under the FMP control, preserving FactSet history (#1012)."""

import json
from copy import deepcopy
from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "d5a1f7c38902"
down_revision = "b4e7c2a9d1f6"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.7062738ebc37_fmp_corporate_action_feed")
PROVIDER = "fmp"
DATASET = "hk_equity_fmp_eod"
SCHEDULER_KEY = "full_market_fmp_v1"
NAME = "港股日K（FMP）"
DESCRIPTION = "Staged fmp market_eod.v2 full-market daily feed"
CONFIG = {
    "accepted_schema_versions": [2],
    "allowed_sources": ["fmp"],
    "current_schema_version": 2,
    "defaults": {"asset_class": "equity", "currency": None, "market": "HK"},
    "delivery_expectation": {
        "baseline": {
            "minimum_history": 3,
            "scope": "dataset_source_schema",
            "strategy": "rolling_median",
            "window_size": 7,
        },
        "delivery_mode": "full_snapshot",
        "freshness": {
            "action": "warn",
            "allowed_clock_skew_minutes": 5,
            "maximum_fetch_age_hours": 36,
        },
        "latest_date": {
            "action": "warn",
            "availability_grace_minutes": 120,
            "calendar_market": "HK",
            "market_close_time": "16:10:00",
            "timezone": "Asia/Hong_Kong",
        },
        "missing_delivery": {"action": "disabled", "expected_sources": []},
        "record_count": {
            "action": "warn",
            "maximum_count_drop_ratio": 0.1,
            "minimum_record_count": 0,
        },
        "schedule": {
            "enabled": False,
            "expected_sources": ["fmp"],
            "local_time": "22:30:00",
            "slot_id": "asia_pacific_markets_window",
            "target_date_lag_days": 0,
            "timezone": "Asia/Hong_Kong",
        },
    },
    "full_market": {
        "activation_date": None,
        "calendar_market": "HK",
        "enabled": False,
        "required": True,
    },
    "schema_enforcement": "enforce",
    "schema_id": "market_eod",
    "source_precedence": ["fmp"],
}
NEW_FEEDS = {DATASET: (PROVIDER, "Asia/Hong_Kong", "22:30:00", (), None, 0)}
TARGET_DATE_LAGS = {DATASET: 0}
FEEDS = {**previous.FEEDS, **NEW_FEEDS}
CONTROLS = previous.CONTROLS
PREVIOUS_SCOPE = previous.STAGED_SCOPE
STAGED_SCOPE = sorted([*PREVIOUS_SCOPE, DATASET])
USAGE_TABLES = previous.USAGE_TABLES


def _flag_constraint(include_hk: bool) -> None:
    name = op.f("ck_market_data_eod_flag_reason")
    op.drop_constraint(name, "market_data_eod_flag", type_="check")
    reasons = "'split_unverified', 'price_jump'"
    if include_hk:
        reasons += ", 'hkex_unverified'"
    op.create_check_constraint(name, "market_data_eod_flag", f"reason IN ({reasons})")


def _project_new(key: str, config: dict) -> tuple[str, dict]:
    """The HK equity feed has no older shape: only its own targets are compliant."""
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
    return previous.project_config(key, config, reverse=reverse)


def inspect(
    connection, *, lock: bool = False, reverse: bool = False
) -> tuple[list[dict], list[dict], list[dict]]:
    """7062738ebc37's report, with the HK equity dataset judged here."""
    report, dataset_updates, control_updates = previous.inspect(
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
            "VALUES (:key, :name, :description, 'equity', 'HK', 'daily', true, "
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
    _flag_constraint(True)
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
    _flag_constraint(False)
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
