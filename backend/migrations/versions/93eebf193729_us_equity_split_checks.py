"""Split restoration evidence and flags for US equity daily bars (#606).

Revision ID: 93eebf193729
Revises: 7062738ebc37

``eod_split_restoration`` records each daily bar written from the provider's
split-unadjusted values: the cumulative ratio of the effective splits, the events,
the anchor the values agreed with and the incoming adjusted values. A bar whose
run matches is trusted as the next anchor.

``market_data_eod_flag`` marks a stored bar that may be wrong instead of deleting
it: ``split_unverified`` (a later split may have adjusted it) or ``price_jump``
(an unexplained jump). A write that passes the split checks resolves the date's
open flags.

``idx_dq_price_jump_created`` lets the metric publisher count the day's
``PRICE_JUMP_WITHOUT_SPLIT`` issues without reading every DQ row.

A previous release neither reads nor writes these tables. Downgrade is refused
once either has rows.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "93eebf193729"
down_revision = "7062738ebc37"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "eod_split_restoration",
        sa.Column("restoration_id", sa.UUID(), nullable=False),
        sa.Column("instrument_id", sa.UUID(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("ratio", postgresql.NUMERIC(precision=30, scale=12), nullable=False),
        sa.Column("action_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("anchor", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("volume_basis", sa.String(length=20), nullable=False),
        sa.Column("adjusted", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("ratio > 0", name=op.f("ck_eod_split_restoration_ratio")),
        sa.CheckConstraint(
            "volume_basis IN ('agree', 'bulk', 'unadjusted', 'none')",
            name=op.f("ck_eod_split_restoration_volume_basis"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.instrument_id"],
            name=op.f("fk_eod_split_restoration_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["ingestion_run.run_id"],
            name=op.f("fk_eod_split_restoration_run_id_ingestion_run"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("restoration_id", name=op.f("pk_eod_split_restoration")),
        sa.UniqueConstraint(
            "instrument_id", "trade_date", "run_id", name="uq_eod_split_restoration_run"
        ),
    )
    op.create_index(
        "idx_eod_split_restoration_bar",
        "eod_split_restoration",
        ["instrument_id", "trade_date"],
        unique=False,
    )
    op.create_table(
        "market_data_eod_flag",
        sa.Column("flag_id", sa.UUID(), nullable=False),
        sa.Column("instrument_id", sa.UUID(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(length=30), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_run_id", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "reason IN ('split_unverified', 'price_jump')",
            name=op.f("ck_market_data_eod_flag_reason"),
        ),
        sa.CheckConstraint(
            "resolved_at IS NULL OR resolved_at >= created_at",
            name=op.f("ck_market_data_eod_flag_resolved_after_created"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.instrument_id"],
            name=op.f("fk_market_data_eod_flag_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_run_id"],
            ["ingestion_run.run_id"],
            name=op.f("fk_market_data_eod_flag_resolved_run_id_ingestion_run"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("flag_id", name=op.f("pk_market_data_eod_flag")),
    )
    op.create_index(
        "uq_market_data_eod_flag_open",
        "market_data_eod_flag",
        ["instrument_id", "trade_date", "reason"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.create_index(
        "idx_dq_price_jump_created",
        "dq_issue",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("issue_type = 'PRICE_JUMP_WITHOUT_SPLIT'"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("eod_split_restoration", "market_data_eod_flag"):
        if bind.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")).scalar():
            raise RuntimeError(f"{table} has rows; refusing to drop it")
    op.drop_index("idx_dq_price_jump_created", table_name="dq_issue")
    op.drop_index("uq_market_data_eod_flag_open", table_name="market_data_eod_flag")
    op.drop_table("market_data_eod_flag")
    op.drop_index("idx_eod_split_restoration_bar", table_name="eod_split_restoration")
    op.drop_table("eod_split_restoration")
