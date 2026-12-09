"""Index outbox rows by job and delivery, for the dispatcher's stale-delivery repair.

Revision ID: c4e8a2d6f1b3
Revises: ff42ba86adc0

``reconcile_stale_jobs`` runs at dispatcher start and every
``OUTBOX_RECONCILE_SECONDS``. For each queued job it reads the latest
``published_at`` of that job's delivery (``job_id`` and ``delivery_id``), and the
only outbox index on ``job_id`` is the partial one for pending or publishing rows.
So PostgreSQL scanned the whole outbox once per queued job: in production on
2026-12-09, 2.48 million rows, about 0.45 s per scan. After 1,248 jobs arrived at
once, one repair took longer than ten minutes and the dispatcher published nothing
in the meantime (#894). With this index each lookup reads the job's few rows.

Outbox rows are inserted once and later updated only in ``status``,
``published_at`` and claim columns, none of them indexed here, so updates keep their
current cost. The deploy runs migrations after the writers stop, so a plain
``CREATE INDEX`` is enough. Downgrade drops the index; no data changes either way.
"""

from alembic import op

revision = "c4e8a2d6f1b3"
down_revision = "ff42ba86adc0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_normalization_outbox_job_delivery",
        "normalization_outbox",
        ["job_id", "delivery_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_normalization_outbox_job_delivery", table_name="normalization_outbox")
