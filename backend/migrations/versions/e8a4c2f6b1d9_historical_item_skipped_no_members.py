"""Let a historical date with no member to fetch end as ``skipped_no_members``.

Revision ID: e8a4c2f6b1d9
Revises: b3d9f1a7c2e4

An intraday historical request fetches only each date's gaps, or the symbols an
operator chose (#731). A date whose gaps are all stored, or that lists none of
the chosen symbols, has nothing to fetch: its item is created already finished
with this status and no provider work, like a closed market day.

Downgrade refuses while any item holds the status, since the older constraint
cannot keep it; no data changes either way.
"""

import sqlalchemy as sa
from alembic import op

revision = "e8a4c2f6b1d9"
down_revision = "b3d9f1a7c2e4"
branch_labels = None
depends_on = None

TABLE = "historical_backfill_item"
NAME = "historical_backfill_item_status_valid"
STATUSES = ["pending", "running", "completed", "partial", "failed", "cancelled", "skipped_calendar"]


def _constraint(statuses: list[str]) -> None:
    op.drop_constraint(op.f(f"ck_{TABLE}_{NAME}"), TABLE, type_="check")
    values = ", ".join(f"'{status}'" for status in statuses)
    op.create_check_constraint(NAME, TABLE, f"status IN ({values})")


def upgrade() -> None:
    _constraint([*STATUSES, "skipped_no_members"])


def downgrade() -> None:
    used = op.get_bind().scalar(
        sa.text(f"SELECT EXISTS (SELECT 1 FROM {TABLE} WHERE status = 'skipped_no_members')")
    )
    if used:
        raise RuntimeError(
            "historical items skipped for no members exist; keep them before rollback"
        )
    _constraint(STATUSES)
