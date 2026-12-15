"""Schedule the TWSE and TPEx index feeds at 18:15 Taipei, after their market volume.

Revision ID: b7d9e1f3a5c8
Revises: 76816565c5c5

Each index row now carries its exchange's market volume, value and trades (#928),
and a row is delivered only once both reports hold the day. TWSE's ``FMTQIK``
revises the day at about 17:30 when the block trades join it, and TPEx's
``tradingIndexRpk`` appears at about 17:46, so both index feeds move from 14:15
to 18:15 Taipei on their trade date.

Each control's clock is its earliest feed's. With the index at 18:15 that is
``tw_twse_institutional_summary`` (15:30) for ``full_market_twse_v1`` and the two
TPEx institutional feeds (17:30) for ``full_market_tpex_v1``.

Frozen migration inputs: never import the live catalog or seed. This revision
replaces 24ce90bf5a17 as the schedule inspection used by the deploy preflight and
seed: its targets are that revision's with the two index feeds and two controls
moved. Every other row is judged by 24ce90bf5a17's own frozen rules.
"""

import json
from copy import deepcopy
from datetime import time
from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "b7d9e1f3a5c8"
down_revision = "76816565c5c5"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.24ce90bf5a17_fmp_us_index_schedule")
ZONE = "Asia/Taipei"
SLOT = "taiwan_market_window"
OLD_CLOCK = "14:15:00"
NEW_CLOCK = "18:15:00"
# dataset: provider
DATASETS = {"tw_twse_index_eod": "twse", "tw_tpex_index_eod": "tpex"}
# provider: scheduler key, old clock, new clock (its earliest feed's)
MOVED_CONTROLS = {
    "twse": ("full_market_twse_v1", time(14, 15), time(15, 30)),
    "tpex": ("full_market_tpex_v1", time(14, 15), time(17, 30)),
}
FEEDS = {
    **previous.FEEDS,
    **{
        key: (provider, ZONE, NEW_CLOCK, ((ZONE, OLD_CLOCK, 0, provider),), None, 0)
        for key, provider in DATASETS.items()
    },
}
CONTROLS = {
    **previous.CONTROLS,
    **{
        provider: (ZONE, new.isoformat(), ((ZONE, old.isoformat()),))
        for provider, (_, old, new) in MOVED_CONTROLS.items()
    },
}


def project_config(key: str, config: dict, *, reverse: bool = False) -> tuple[str, dict]:
    if key not in DATASETS:
        return previous.project_config(key, config, reverse=reverse)
    projected = deepcopy(config)
    try:
        schedule = projected["delivery_expectation"]["schedule"]
        if schedule["local_time"] not in (OLD_CLOCK, NEW_CLOCK):
            return "unknown_difference", config
        # Let the previous inspection validate the rest of this feed's policy.
        schedule["local_time"] = OLD_CLOCK
    except (KeyError, TypeError):
        return "unknown_difference", config
    if previous.project_config(key, projected)[0] != "already_compliant":
        return "unknown_difference", config
    schedule["local_time"] = OLD_CLOCK if reverse else NEW_CLOCK
    return ("already_compliant" if projected == config else "known_old_default"), projected


def _changes(connection, *, lock, reverse):
    suffix = " FOR UPDATE" if lock else ""
    report, datasets, controls = [], [], []
    for key, config in connection.execute(
        sa.text(
            "SELECT dataset_key, config FROM dataset_registry WHERE dataset_key IN :keys "
            "ORDER BY dataset_key" + suffix
        ).bindparams(sa.bindparam("keys", expanding=True)),
        {"keys": sorted(DATASETS)},
    ):
        status, projected = project_config(key, config, reverse=reverse)
        report.append({"kind": "dataset", "key": key, "status": status})
        if status == "known_old_default":
            datasets.append({"key": key, "config": projected})
    for provider, (key, old, new) in MOVED_CONTROLS.items():
        target, current_old = (old, new) if reverse else (new, old)
        for row in connection.execute(
            sa.text(
                "SELECT timezone, scheduled_local_time, slot_id, provider, execution_profile "
                "FROM scheduler_control WHERE scheduler_key=:key AND retired_at IS NULL" + suffix
            ),
            {"key": key},
        ):
            status = "unknown_difference"
            if row[2:] == (SLOT, provider, "full_market") and row[0] == ZONE:
                if row[1] == target:
                    status = "already_compliant"
                elif row[1] == current_old:
                    status = "known_old_default"
                    controls.append({"key": key, "clock": target})
            report.append({"kind": "control", "key": key, "status": status})
    return report, datasets, controls


def inspect(connection, *, lock=False, reverse=False):
    report, datasets, controls = previous.inspect(connection, lock=lock, reverse=reverse)
    changed, dataset_updates, control_updates = _changes(connection, lock=lock, reverse=reverse)
    owned = {*DATASETS, *(key for key, _, _ in MOVED_CONTROLS.values())}
    return (
        [r for r in report if r["key"] not in owned] + changed,
        [r for r in datasets if r["key"] not in owned] + dataset_updates,
        [r for r in controls if r["key"] not in owned] + control_updates,
    )


def _move(*, reverse: bool):
    connection = op.get_bind()
    report, datasets, controls = _changes(connection, lock=True, reverse=reverse)
    unknown = [r["key"] for r in report if r["status"] == "unknown_difference"]
    if unknown:
        raise RuntimeError("TW index schedule unknown differences: " + ", ".join(unknown))
    for row in datasets:
        connection.execute(
            sa.text(
                "UPDATE dataset_registry SET config=CAST(:config AS jsonb), updated_at=now() "
                "WHERE dataset_key=:key"
            ),
            {"key": row["key"], "config": json.dumps(row["config"])},
        )
    for row in controls:
        connection.execute(
            sa.text(
                "UPDATE scheduler_control SET scheduled_local_time=:clock, updated_at=now() "
                "WHERE scheduler_key=:key"
            ),
            row,
        )


def upgrade() -> None:
    _move(reverse=False)


def downgrade() -> None:
    _move(reverse=True)
