"""Make FMP the daily US equity feed: its own lane, schedule and control binding (#932).

Revision ID: a4c6e8f0b2d5
Revises: 741a8915182d

The catalog now acquires US equities daily through ``us_equity_fmp_eod`` (FMP, 17:30
New York time on the trade date, in FMP's lane ``equity``); ``us_equity_eod``
(Twelve Data) keeps only its historical feed and fills the gaps. This revision moves
what the database holds of ``us_equity_fmp_eod`` to match:

- Its provider work moves from FMP's ``default`` lane to ``equity``, finished work
  included, so every work of a dataset sits in the lane the catalog gives it. Only
  work no consumer holds may move, and unfinished work must not have run a round:
  its progress is in the default consumer's local state, which the lane consumer
  never reads (see e5979e281ba9).
- Its config gains the Full declaration every daily feed has, not enabled, and its
  schedule becomes the catalog's. Only the exact shape 17f1a045f163 installed is
  replaced.
- It is bound to FMP's control ``full_market_fmp_v1``. The control's clock stays
  that of FMP's earliest feed (20:00 Hong Kong).

Nothing of ``us_equity_eod`` or of Twelve Data's control changes: their rows keep
the shape the schedule inspection already accepts.

Frozen migration inputs: never import the live catalog or seed. This revision
replaces b7d9e1f3a5c8 as the schedule inspection used by the deploy preflight and
seed: its targets are that revision's plus this feed.

Downgrade restores the three changes while the dataset was never acquired daily and
the ``equity`` lane was never used. After that, a schema rollback cannot fold the
lane's work back or remove plans, so it refuses.
"""

import json
from copy import deepcopy
from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "a4c6e8f0b2d5"
down_revision = "741a8915182d"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.b7d9e1f3a5c8_tw_index_volume_schedule")
PROVIDER = "fmp"
DATASET = "us_equity_fmp_eod"
SCHEDULER_KEY = "full_market_fmp_v1"
LANE = "equity"
# The schedule 17f1a045f163 installed, and the catalog's.
OLD_SCHEDULE = ("Asia/Taipei", "17:00:00", 0, [PROVIDER])
NEW_SCHEDULE = ("America/New_York", "17:30:00", 0, [PROVIDER])
SCHEDULE_FIELDS = ("timezone", "local_time", "target_date_lag_days", "expected_sources")
MONITOR_FIELDS = ("deadline_local_time", "deadline_timezone", "deadline_day_offset")
FULL_MARKET = {
    "enabled": False,
    "required": True,
    "activation_date": None,
    "calendar_market": "US",
}
# dataset: provider, timezone, target clock, known old states, monitor clock, day offset
FEEDS = {
    **previous.FEEDS,
    DATASET: (PROVIDER, *NEW_SCHEDULE[:2], ((*OLD_SCHEDULE[:3], PROVIDER),), None, 0),
}
CONTROLS = previous.CONTROLS
# Tables that hold rows of the dataset once it has been acquired daily.
DAILY_TABLES = (
    "daily_delivery_plan",
    "daily_execution_decision",
    "full_market_admission_feed",
    "full_market_dataset_state",
)


def project_config(key: str, config: dict, *, reverse: bool = False) -> tuple[str, dict]:
    if key != DATASET:
        return previous.project_config(key, config, reverse=reverse)
    target, old = (OLD_SCHEDULE, NEW_SCHEDULE) if reverse else (NEW_SCHEDULE, OLD_SCHEDULE)
    projected = deepcopy(config)
    try:
        expectation = projected["delivery_expectation"]
        schedule = expectation["schedule"]
        current = tuple(schedule.get(field) for field in SCHEDULE_FIELDS)
        if type(schedule.get("target_date_lag_days")) is not int or current not in (target, old):
            return "unknown_difference", config
        if any(expectation["missing_delivery"].get(field) is not None for field in MONITOR_FIELDS):
            return "unknown_difference", config
        declared = projected.get("full_market")
        if reverse:
            # A declaration that was enabled or activated is in use: not this revision's.
            if declared not in (None, FULL_MARKET):
                return "unknown_difference", config
            projected.pop("full_market", None)
        elif declared is None:
            projected["full_market"] = dict(FULL_MARKET)
        elif not isinstance(declared, dict) or declared.get("calendar_market") != "US":
            return "unknown_difference", config
        schedule.update(zip(SCHEDULE_FIELDS, deepcopy(target), strict=True))
    except (KeyError, TypeError, AttributeError):
        return "unknown_difference", config
    return ("already_compliant" if projected == config else "known_old_default"), projected


def _changes(connection, *, lock: bool, reverse: bool) -> tuple[list[dict], list[dict]]:
    suffix = " FOR UPDATE" if lock else ""
    report, datasets = [], []
    for key, config in connection.execute(
        sa.text(
            "SELECT dataset_key, config FROM dataset_registry WHERE dataset_key = :key" + suffix
        ),
        {"key": DATASET},
    ):
        status, projected = project_config(key, config, reverse=reverse)
        report.append({"kind": "dataset", "key": key, "status": status})
        if status == "known_old_default":
            datasets.append({"key": key, "config": projected})
    return report, datasets


def inspect(connection, *, lock=False, reverse=False):
    """b7d9e1f3a5c8's report, with the FMP US equity dataset judged here."""
    report, datasets, controls = previous.inspect(connection, lock=lock, reverse=reverse)
    changed, dataset_updates = _changes(connection, lock=lock, reverse=reverse)
    return (
        [r for r in report if r["key"] != DATASET] + changed,
        [r for r in datasets if r["key"] != DATASET] + dataset_updates,
        controls,
    )


def _held_work(bind: sa.engine.Connection, lane: str) -> bool:
    """Whether a work of the dataset in ``lane`` is held by a consumer."""
    params = {"provider": PROVIDER, "lane": lane, "dataset": DATASET}
    running = bind.execute(
        sa.text(
            "SELECT 1 FROM provider_work WHERE provider = :provider AND lane = :lane "
            "AND dataset_key = :dataset AND state IN ('running', 'recovery_blocked') LIMIT 1"
        ),
        params,
    ).first()
    owned = bind.execute(
        sa.text(
            "SELECT 1 FROM provider_work_owner o "
            "JOIN provider_work_attempt a ON a.attempt_id = o.attempt_id "
            "JOIN provider_work w ON w.work_id = a.work_id "
            "WHERE o.provider = :provider AND o.lane = :lane "
            "AND w.lane = :lane AND w.dataset_key = :dataset LIMIT 1"
        ),
        params,
    ).first()
    return running is not None or owned is not None


def _started_work(bind: sa.engine.Connection) -> bool:
    """Whether unfinished default-lane work of the dataset already ran a round."""
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM provider_work w WHERE w.provider = :provider "
                "AND w.lane = 'default' AND w.dataset_key = :dataset "
                "AND w.state NOT IN ('completed', 'partial', 'failed', 'cancelled') AND ("
                "EXISTS (SELECT 1 FROM provider_work_attempt a "
                "WHERE a.work_id = w.work_id AND a.state <> 'queued') "
                "OR EXISTS (SELECT 1 FROM provider_work_prepared p WHERE p.work_id = w.work_id) "
                "OR EXISTS (SELECT 1 FROM provider_work_receipt r WHERE r.work_id = w.work_id)"
                ") LIMIT 1"
            ),
            {"provider": PROVIDER, "dataset": DATASET},
        ).first()
        is not None
    )


def _apply_config(bind: sa.engine.Connection, *, reverse: bool) -> None:
    report, datasets = _changes(bind, lock=True, reverse=reverse)
    if any(row["status"] == "unknown_difference" for row in report):
        raise RuntimeError(f"{DATASET} schedule or Full declaration has unknown differences")
    for row in datasets:
        bind.execute(
            sa.text(
                "UPDATE dataset_registry SET config = CAST(:config AS jsonb), updated_at = now() "
                "WHERE dataset_key = :key"
            ),
            {"key": row["key"], "config": json.dumps(row["config"], ensure_ascii=False)},
        )


def upgrade() -> None:
    bind = op.get_bind()
    if _held_work(bind, "default"):
        raise RuntimeError(
            "FMP US equity work is running or owned in the default lane; "
            "let the FMP historical consumer settle it before this upgrade"
        )
    if _started_work(bind):
        raise RuntimeError(
            "unfinished FMP US equity work already ran a round in the default lane; "
            "its progress is in the default consumer's local state, so let it finish "
            "before this upgrade"
        )
    bind.execute(
        sa.text(
            "UPDATE provider_work SET lane = :lane WHERE provider = :provider "
            "AND lane = 'default' AND dataset_key = :dataset"
        ),
        {"provider": PROVIDER, "lane": LANE, "dataset": DATASET},
    )
    _apply_config(bind, reverse=False)
    # Bound only where both rows exist: an empty database gets them from seed.
    bind.execute(
        sa.text(
            "INSERT INTO scheduler_dataset (scheduler_key, dataset_key) "
            "SELECT c.scheduler_key, d.dataset_key FROM scheduler_control c, dataset_registry d "
            "WHERE c.scheduler_key = :scheduler AND d.dataset_key = :dataset "
            "ON CONFLICT DO NOTHING"
        ),
        {"scheduler": SCHEDULER_KEY, "dataset": DATASET},
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in DAILY_TABLES:
        used = bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE dataset_key = :key LIMIT 1"), {"key": DATASET}
        ).first()
        if used:
            raise RuntimeError(
                f"{DATASET} has been acquired daily; downgrade is blocked (rows in {table})"
            )
    used = bind.execute(
        sa.text(
            "SELECT 1 FROM provider_work_owner WHERE provider = :provider "
            "AND lane = :lane AND (generation > 0 OR attempt_id IS NOT NULL) LIMIT 1"
        ),
        {"provider": PROVIDER, "lane": LANE},
    ).first()
    if used is not None or _held_work(bind, LANE):
        raise RuntimeError("the FMP equity lane was used; downgrade is blocked")
    bind.execute(
        sa.text(
            "DELETE FROM scheduler_dataset WHERE scheduler_key = :scheduler "
            "AND dataset_key = :dataset"
        ),
        {"scheduler": SCHEDULER_KEY, "dataset": DATASET},
    )
    _apply_config(bind, reverse=True)
    bind.execute(
        sa.text(
            "UPDATE provider_work SET lane = 'default' WHERE provider = :provider "
            "AND lane = :lane AND dataset_key = :dataset"
        ),
        {"provider": PROVIDER, "lane": LANE, "dataset": DATASET},
    )
    bind.execute(
        sa.text("DELETE FROM provider_work_owner WHERE provider = :provider AND lane = :lane"),
        {"provider": PROVIDER, "lane": LANE},
    )
