"""Install the FinLab daily panel feeds under the FinLab control, and schedule inspection.

Revision ID: e3a5c7d9f1b4
Revises: d1f3a5c7e9b2

The provider catalog now lists two more ``finlab`` feeds of contract
``panel_table`` v1, one per publication-time group of daily panel tables:

- ``tw_market_panel_early``, 20:00 Taipei: tables FinLab publishes by then;
- ``tw_market_panel_late``, 22:00 Taipei: tables published later that night.

Each dataset's members are the tables the panel dictionary assigns to it, and
one request carries a table's recent dates.  Both datasets are created here and
bound to the existing control ``full_market_finlab_v1``, whose clock stays its
earliest feed's (the daily bars, 19:30 Taipei).  The FinLab Fetcher's Source
credential is widened only for the deployment-owned fetcher-finlab key with
exactly the six daily and intraday datasets. Acquisition starts after an
operator publishes the first universe baseline and starts the control.

Frozen migration inputs: never import the live catalog or seed. This revision
replaces 21e8f89c680b as the schedule inspection used by the deploy preflight
and seed: its targets are that revision's plus the two feeds. Every other row is
judged by 21e8f89c680b's own frozen rules.

Downgrade removes what this revision added and refuses once a dataset has been
used, because its universes, plans, runs and stored objects cannot be removed by
a schema rollback.
"""

import functools
import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "e3a5c7d9f1b4"
down_revision = "d1f3a5c7e9b2"
branch_labels = None
depends_on = None

PROVIDER = "finlab"
SCHEDULER_KEY = "full_market_finlab_v1"
ZONE = "Asia/Taipei"
SLOT = "taiwan_market_window"
# dataset: provider, timezone, target clock, known old states, monitor clock, day offset
NEW_FEEDS = {
    "tw_market_panel_early": (PROVIDER, ZONE, "20:00:00", (), None, 0),
    "tw_market_panel_late": (PROVIDER, ZONE, "22:00:00", (), None, 0),
}
TARGET_DATE_LAGS = dict.fromkeys(NEW_FEEDS, 0)
NAMES = {
    "tw_market_panel_early": "台股每日面板表（20:00 前發布）",
    "tw_market_panel_late": "台股每日面板表（20:00 後發布）",
}
DESCRIPTION = (
    "Staged finlab panel_table.v1 daily panel tables; "
    "one fixed member per table of the panel dictionary"
)
# The FinLab Fetcher credential's scope before and after.
PREVIOUS_SCOPE = [
    "tw_equity_bar_1m",
    "tw_equity_eod",
    "tw_equity_tick",
    "tw_etf_bar_1m",
    "tw_etf_eod",
    "tw_etf_tick",
]
STAGED_SCOPE = sorted([*PREVIOUS_SCOPE, *NEW_FEEDS])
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
    "panel_partition",
)


def _config(key: str) -> dict:
    """The seed's declaration at this revision, frozen."""
    _, zone, clock, *_ = NEW_FEEDS[key]
    return {
        "schema_id": "panel_table",
        "accepted_schema_versions": [1],
        "current_schema_version": 1,
        "schema_enforcement": "enforce",
        "allowed_sources": [PROVIDER],
        "defaults": {"market": "TW", "asset_class": "equity", "currency": "TWD"},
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
                "calendar_market": "TW",
                "timezone": zone,
                "market_close_time": "13:30:00",
                "availability_grace_minutes": 120,
                "action": "warn",
            },
            "missing_delivery": {"action": "disabled", "expected_sources": []},
            "schedule": {
                "enabled": False,
                "slot_id": SLOT,
                "local_time": clock,
                "timezone": zone,
                "target_date_lag_days": 0,
                "expected_sources": [PROVIDER],
            },
        },
        "full_market": {
            "enabled": False,
            "required": True,
            "activation_date": None,
            "calendar_market": "TW",
        },
        "source_precedence": [PROVIDER],
    }


CONFIGS = {key: _config(key) for key in NEW_FEEDS}


@functools.cache
def _previous_revision():
    """The frozen 21e8f89c680b rules, loaded by path like the deploy preflight."""
    path = Path(__file__).with_name("21e8f89c680b_hsil_index_reference_feeds.py")
    spec = importlib.util.spec_from_file_location("catalog_schedule_hsil_reference", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The complete targets this revision governs, for callers that read them.
FEEDS = {**_previous_revision().FEEDS, **NEW_FEEDS}
CONTROLS = _previous_revision().CONTROLS


def _project_new(key: str, config: dict) -> tuple[str, dict]:
    """The panel feeds have no older shape: only their own targets are compliant."""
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
    """21e8f89c680b's report, with the two panel datasets judged here."""
    report, dataset_updates, control_updates = _previous_revision().inspect(
        connection, lock=lock, reverse=reverse
    )
    rows = connection.execute(
        sa.text(
            "SELECT dataset_key, config FROM dataset_registry "
            "WHERE dataset_key IN :keys ORDER BY dataset_key"
        ).bindparams(sa.bindparam("keys", expanding=True)),
        {"keys": sorted(NEW_FEEDS)},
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


def _expand_fetcher_scope(bind) -> None:
    """Match the non-expiring identity managed by Fetcher credential reconciliation."""
    bind.execute(
        sa.text(
            "UPDATE source_client SET allowed_datasets = CAST(:target AS jsonb), updated_at = now() "
            "WHERE source_name = :provider AND name = 'fetcher-finlab' AND owner = 'deployment' "
            "AND revoked_at IS NULL AND expires_at IS NULL "
            "AND CASE WHEN jsonb_typeof(allowed_datasets) = 'array' "
            "THEN jsonb_array_length(allowed_datasets) END = :size "
            "AND allowed_datasets @> CAST(:current AS jsonb)"
        ),
        {
            "provider": PROVIDER,
            "size": len(PREVIOUS_SCOPE),
            "current": json.dumps(PREVIOUS_SCOPE),
            "target": json.dumps(STAGED_SCOPE),
        },
    )


def upgrade() -> None:
    bind = op.get_bind()
    for key, config in CONFIGS.items():
        bind.execute(
            sa.text(
                "INSERT INTO dataset_registry (dataset_key, name, description, asset_class, "
                "market, frequency, is_active, config, created_at, updated_at) "
                "VALUES (:key, :name, :description, 'equity', 'TW', 'daily', true, "
                "CAST(:config AS jsonb), now(), now()) ON CONFLICT (dataset_key) DO NOTHING"
            ),
            {
                "key": key,
                "name": NAMES[key],
                "description": DESCRIPTION,
                "config": json.dumps(config),
            },
        )
        bind.execute(
            sa.text(
                "INSERT INTO scheduler_dataset (scheduler_key, dataset_key) "
                "VALUES (:scheduler, :key) ON CONFLICT DO NOTHING"
            ),
            {"scheduler": SCHEDULER_KEY, "key": key},
        )
    _expand_fetcher_scope(bind)
    # A row this revision did not write (ON CONFLICT) must still meet the targets.
    _require_compliant(bind)


def downgrade() -> None:
    bind = op.get_bind()
    for key in sorted(NEW_FEEDS):
        for table in USAGE_TABLES:
            used = bind.execute(
                sa.text(f"SELECT 1 FROM {table} WHERE dataset_key = :key LIMIT 1"), {"key": key}
            ).first()
            if used:
                raise RuntimeError(
                    f"Panel dataset {key} has been used; downgrade is blocked (rows in {table})"
                )
    # Operators may have issued narrower keys since upgrade. The older Backend
    # rejects the entire credential if even one retired dataset remains in scope.
    bind.execute(
        sa.text(
            """
            UPDATE source_client
            SET allowed_datasets = allowed_datasets - CAST(:keys AS text[]),
                revoked_at = CASE WHEN allowed_datasets - CAST(:keys AS text[]) = '[]'::jsonb
                                  THEN now() END,
                updated_at = now()
            WHERE revoked_at IS NULL AND jsonb_typeof(allowed_datasets) = 'array'
              AND allowed_datasets ?| CAST(:keys AS text[])
            """
        ),
        {"keys": sorted(NEW_FEEDS)},
    )
    for statement in (
        "DELETE FROM scheduler_dataset WHERE dataset_key IN :keys",
        "DELETE FROM dataset_registry WHERE dataset_key IN :keys",
    ):
        bind.execute(
            sa.text(statement).bindparams(sa.bindparam("keys", expanding=True)),
            {"keys": sorted(NEW_FEEDS)},
        )
