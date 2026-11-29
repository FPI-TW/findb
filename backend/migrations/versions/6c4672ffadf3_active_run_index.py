"""Index the runs that are not yet terminal, for provider work claims.

Revision ID: 6c4672ffadf3
Revises: 21e8f89c680b

Fetcher claims, the provider-work projection and the cutover check ask whether a
work still has a run that is not terminal (``status NOT IN ('completed',
'completed_with_errors', 'failed', 'cancelled')``). ``NOT IN`` cannot use
``idx_run_status``, so PostgreSQL scanned every run: in production on
2026-11-28, 660,000 runs and 883 MB, about 0.5 s per claim while a daily work
waited in the lane or a cooldown was active (#791). The partial index holds only
the few dozen runs that are still queued or processing, and its predicate is the
same expression the queries use.

``status`` is already indexed, so updates that finish a run were never HOT and
the write cost does not change. The deploy runs migrations after the writers
stop, so a plain ``CREATE INDEX`` is enough. Downgrade drops the index; no data
changes either way.
"""

import sqlalchemy as sa
from alembic import op

revision = "6c4672ffadf3"
down_revision = "21e8f89c680b"
branch_labels = None
depends_on = None

ACTIVE = "status NOT IN ('completed', 'completed_with_errors', 'failed', 'cancelled')"


def upgrade() -> None:
    op.create_index(
        "idx_run_active",
        "ingestion_run",
        ["run_id"],
        postgresql_where=sa.text(ACTIVE),
    )


def downgrade() -> None:
    op.drop_index("idx_run_active", table_name="ingestion_run")
