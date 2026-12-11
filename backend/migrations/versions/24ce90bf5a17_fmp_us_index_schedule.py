"""Schedule US indices at 19:15 New York on their trade date.

For a given local date Hong Kong at 20:00 now precedes both New York feeds,
so the shared control takes the Hong Kong clock and slot, as it does in seed.
"""

import json
from copy import deepcopy
from datetime import time
from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "24ce90bf5a17"
down_revision = "a3c5e7f9b1d2"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.e3a5c7d9f1b4_finlab_panel_feeds")
DATASET = "us_index_eod"
CONTROL = "full_market_fmp_v1"
OLD = {"timezone": "Asia/Taipei", "local_time": "08:30:00", "target_date_lag_days": 1}
NEW = {"timezone": "America/New_York", "local_time": "19:15:00", "target_date_lag_days": 0}
OLD_CONTROL = ("Asia/Taipei", time(8, 30), "western_markets_window")
NEW_CONTROL = ("Asia/Hong_Kong", time(20), "asia_pacific_markets_window")
FEEDS = {
    **previous.FEEDS,
    DATASET: (
        "fmp",
        NEW["timezone"],
        NEW["local_time"],
        (("Asia/Taipei", "08:30:00", 1, "fmp"),),
        None,
        0,
    ),
}
CONTROLS = {
    **previous.CONTROLS,
    "fmp": ("Asia/Hong_Kong", "20:00:00", (("Asia/Taipei", "08:30:00"),)),
}


def project_config(key: str, config: dict, *, reverse: bool = False) -> tuple[str, dict]:
    if key != DATASET:
        return previous.project_config(key, config, reverse=reverse)
    projected = deepcopy(config)
    try:
        schedule = projected["delivery_expectation"]["schedule"]
        if type(schedule["target_date_lag_days"]) is not int or {
            field: schedule[field] for field in OLD
        } not in (OLD, NEW):
            return "unknown_difference", config
        # Let the previous inspection validate the rest of this feed's policy.
        schedule.update(OLD)
    except (KeyError, TypeError):
        return "unknown_difference", config
    if previous.project_config(key, projected)[0] != "already_compliant":
        return "unknown_difference", config
    schedule.update(OLD if reverse else NEW)
    return ("already_compliant" if projected == config else "known_old_default"), projected


def _changes(connection, *, lock, reverse):
    suffix = " FOR UPDATE" if lock else ""
    report, datasets, controls = [], [], []
    for (config,) in connection.execute(
        sa.text("SELECT config FROM dataset_registry WHERE dataset_key=:key" + suffix),
        {"key": DATASET},
    ):
        status, projected = project_config(DATASET, config, reverse=reverse)
        report.append({"kind": "dataset", "key": DATASET, "status": status})
        if status == "known_old_default":
            datasets.append({"key": DATASET, "config": json.dumps(projected)})
    target, old = (OLD_CONTROL, NEW_CONTROL) if reverse else (NEW_CONTROL, OLD_CONTROL)
    for row in connection.execute(
        sa.text(
            "SELECT timezone, scheduled_local_time, slot_id, provider, execution_profile "
            "FROM scheduler_control WHERE scheduler_key=:key AND retired_at IS NULL" + suffix
        ),
        {"key": CONTROL},
    ):
        status = "unknown_difference"
        if row[3:] == ("fmp", "full_market"):
            if row[:3] == target:
                status = "already_compliant"
            elif row[:3] == old:
                status = "known_old_default"
                zone, clock, slot = target
                controls.append({"key": CONTROL, "zone": zone, "clock": clock, "slot": slot})
        report.append({"kind": "control", "key": CONTROL, "status": status})
    return report, datasets, controls


def inspect(connection, *, lock=False, reverse=False):
    report, datasets, controls = previous.inspect(connection, lock=lock, reverse=reverse)
    changed, dataset_updates, control_updates = _changes(connection, lock=lock, reverse=reverse)
    return (
        [r for r in report if r["key"] not in (DATASET, CONTROL)] + changed,
        [r for r in datasets if r["key"] != DATASET] + dataset_updates,
        [r for r in controls if r["key"] != CONTROL] + control_updates,
    )


def _move(*, reverse: bool):
    connection = op.get_bind()
    report, datasets, controls = _changes(connection, lock=True, reverse=reverse)
    unknown = [r["key"] for r in report if r["status"] == "unknown_difference"]
    if unknown:
        raise RuntimeError("FMP schedule unknown differences: " + ", ".join(unknown))
    for row in datasets:
        connection.execute(
            sa.text(
                "UPDATE dataset_registry SET config=CAST(:config AS jsonb), updated_at=now() WHERE dataset_key=:key"
            ),
            row,
        )
    for row in controls:
        connection.execute(
            sa.text(
                "UPDATE scheduler_control SET timezone=:zone, scheduled_local_time=:clock, slot_id=:slot WHERE scheduler_key=:key"
            ),
            row,
        )


def upgrade() -> None:
    _move(reverse=False)


def downgrade() -> None:
    _move(reverse=True)
