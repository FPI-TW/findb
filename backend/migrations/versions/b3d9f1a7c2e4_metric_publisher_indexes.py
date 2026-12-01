"""Index the rare rows the metric publisher counts every five minutes.

Revision ID: b3d9f1a7c2e4
Revises: 6c4672ffadf3

The publisher counts the active feeds' empty snapshots and blocking DQ issues of
the last ten minutes. ``COALESCE(completed_at, started_at)`` had no index, so
PostgreSQL ran a parallel scan of every run, 1.3 million rows and 2 GB in
production on 2026-12-01, every five minutes; it and the lineage scan were the
largest database load outside the daily work (#725). Both partial indexes hold only
the rows the counts look for, using the same predicates as the queries: runs
with no records (five in production, plus runs not yet normalized) and error-level
DQ issues (85).

Finishing a run already updates the indexed ``status``, so these updates were
never HOT and the write cost does not change. The deploy runs migrations after the
writers stop, so a plain ``CREATE INDEX`` is enough. Downgrade drops the indexes;
no data changes either way.
"""

import sqlalchemy as sa
from alembic import op

revision = "b3d9f1a7c2e4"
down_revision = "6c4672ffadf3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_run_empty_snapshot",
        "ingestion_run",
        [sa.text("COALESCE(completed_at, started_at)")],
        postgresql_where=sa.text("is_rerun IS false AND total_records = 0"),
    )
    op.create_index(
        "idx_dq_error_created",
        "dq_issue",
        ["created_at"],
        postgresql_where=sa.text("severity = 'error'"),
    )


def downgrade() -> None:
    op.drop_index("idx_dq_error_created", table_name="dq_issue")
    op.drop_index("idx_run_empty_snapshot", table_name="ingestion_run")
