"""Schedule the TWSE and TPEx institutional feeds at 22:00 Taipei, after the revisions.

Revision ID: 567a2df20b6e
Revises: a4c6e8f0b2d5

The exchanges revise the day's investment trust figures of both institutional tables
after FinDB read them (2026-12-04 to 12-17: TWSE's at 15:31 and 16:46, TPEx's at
17:31 all differ from the same tables read later that night, #948), so the four
institutional feeds move to 22:00 Taipei on their trade date while the revision time
is measured. The index feeds stay at 18:15.

Each control's clock is its earliest feed's, which is now the index's 18:15 for both
``full_market_twse_v1`` (from 15:30) and ``full_market_tpex_v1`` (from 17:30).

Frozen migration inputs: never import the live catalog or seed. This revision
replaces a4c6e8f0b2d5 as the schedule inspection used by the deploy preflight and
seed: its targets are that revision's with the four institutional feeds and two
controls moved. Every other row is judged by a4c6e8f0b2d5's own frozen rules.
"""

import json
from copy import deepcopy
from datetime import time
from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "567a2df20b6e"
down_revision = "a4c6e8f0b2d5"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.a4c6e8f0b2d5_us_equity_fmp_primary")
ZONE = "Asia/Taipei"
SLOT = "taiwan_market_window"
NEW_CLOCK = "22:00:00"
# dataset: provider, old clock
DATASETS = {
    "tw_twse_institutional_summary": ("twse", "15:30:00"),
    "tw_twse_institutional_stock": ("twse", "16:45:00"),
    "tw_tpex_institutional_summary": ("tpex", "17:30:00"),
    "tw_tpex_institutional_stock": ("tpex", "17:30:00"),
}
# provider: scheduler key, known old clocks (oldest first), new clock (its earliest feed's).
# A database at the rollback floor still has the 14:15 clock b7d9e1f3a5c8 moves later in
# the same upgrade, so the preflight must accept it too; a downgrade restores the last one.
MOVED_CONTROLS = {
    "twse": ("full_market_twse_v1", (time(14, 15), time(15, 30)), time(18, 15)),
    "tpex": ("full_market_tpex_v1", (time(14, 15), time(17, 30)), time(18, 15)),
}
FEEDS = {
    **previous.FEEDS,
    **{
        key: (provider, ZONE, NEW_CLOCK, ((ZONE, old, 0, provider),), None, 0)
        for key, (provider, old) in DATASETS.items()
    },
}
CONTROLS = {
    **previous.CONTROLS,
    **{
        provider: (ZONE, new.isoformat(), tuple((ZONE, clock.isoformat()) for clock in olds))
        for provider, (_, olds, new) in MOVED_CONTROLS.items()
    },
}


def project_config(key: str, config: dict, *, reverse: bool = False) -> tuple[str, dict]:
    if key not in DATASETS:
        return previous.project_config(key, config, reverse=reverse)
    old = DATASETS[key][1]
    projected = deepcopy(config)
    try:
        schedule = projected["delivery_expectation"]["schedule"]
        if schedule["local_time"] not in (old, NEW_CLOCK):
            return "unknown_difference", config
        # Let the previous inspection validate the rest of this feed's policy.
        schedule["local_time"] = old
    except (KeyError, TypeError):
        return "unknown_difference", config
    if previous.project_config(key, projected)[0] != "already_compliant":
        return "unknown_difference", config
    schedule["local_time"] = old if reverse else NEW_CLOCK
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
    for provider, (key, olds, new) in MOVED_CONTROLS.items():
        target, current_olds = (olds[-1], (new,)) if reverse else (new, olds)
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
                elif row[1] in current_olds:
                    status = "known_old_default"
                    controls.append({"key": key, "clock": target})
            report.append({"kind": "control", "key": key, "status": status})
    return report, datasets, controls


def inspect(connection, *, lock=False, reverse=False):
    """a4c6e8f0b2d5's report, with the four institutional feeds and two controls judged here."""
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
        raise RuntimeError("TW institutional schedule unknown differences: " + ", ".join(unknown))
    for row in datasets:
        connection.execute(
            sa.text(
                "UPDATE dataset_registry SET config=CAST(:config AS jsonb), updated_at=now() "
                "WHERE dataset_key=:key"
            ),
            {"key": row["key"], "config": json.dumps(row["config"], ensure_ascii=False)},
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
