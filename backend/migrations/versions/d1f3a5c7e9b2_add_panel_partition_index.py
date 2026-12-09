"""Index the canonical panel objects by dataset, table and data date.

Revision ID: d1f3a5c7e9b2
Revises: c4e8a2d6f1b3

Daily panel tables (``panel_table`` contract) are stored as Parquet objects in
the canonical bucket.  This table is the only record of which object currently
holds a table's data date and at which version, and of which dates a delivery
covered without rows, so completeness and Serve never list the bucket.  The
table is additive: a previous release ignores it.  Downgrade is refused while
it has rows, because dropping them would orphan every object.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "d1f3a5c7e9b2"
down_revision = "c4e8a2d6f1b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "panel_partition",
        sa.Column(
            "dataset_key",
            sa.String(50),
            sa.ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("table_name", sa.String(64), primary_key=True),
        sa.Column("data_date", sa.Date(), primary_key=True),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("rows_digest", sa.String(64), nullable=False),
        sa.Column("layout_sha256", sa.String(64), nullable=False),
        sa.Column("mapping_sha256", sa.String(64), nullable=False),
        sa.Column("source_raw_sha256", sa.String(64), nullable=False),
        sa.Column("source_rows_sha256", sa.String(64), nullable=False),
        sa.Column("source_fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("object_layout", sa.String(10), nullable=True),
        sa.Column("object_key", sa.String(1024), nullable=True),
        sa.Column("object_etag", sa.String(100), nullable=True),
        sa.Column(
            "run_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "table_name ~ '^[a-z][a-z0-9_]{0,63}$'",
            name="panel_partition_table_key_safe",
        ),
        sa.CheckConstraint("row_count >= 0", name="panel_partition_row_count_non_negative"),
        sa.CheckConstraint(
            "rows_digest ~ '^[0-9a-f]{64}$' AND source_rows_sha256 ~ '^[0-9a-f]{64}$' "
            "AND source_raw_sha256 ~ '^[0-9a-f]{64}$' AND layout_sha256 ~ '^[0-9a-f]{64}$' "
            "AND mapping_sha256 ~ '^[0-9a-f]{64}$'",
            name="panel_partition_sha256",
        ),
        sa.CheckConstraint(
            "(row_count = 0 AND object_layout IS NULL AND object_key IS NULL "
            "AND object_etag IS NULL) OR (row_count >= 1 AND object_layout IS NOT NULL "
            "AND object_layout IN ('day', 'month') AND object_key IS NOT NULL "
            "AND object_key <> '' AND object_etag IS NOT NULL AND object_etag <> '')",
            name="panel_partition_object_matches_rows",
        ),
    )
    op.create_index(
        "idx_panel_partition_dataset_date",
        "panel_partition",
        ["dataset_key", "data_date"],
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM panel_partition LIMIT 1")).first():
        raise RuntimeError("panel_partition indexes stored canonical objects; downgrade is blocked")
    op.drop_index("idx_panel_partition_dataset_date", table_name="panel_partition")
    op.drop_table("panel_partition")
