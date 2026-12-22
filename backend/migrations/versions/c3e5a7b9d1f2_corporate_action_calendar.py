"""Storage for FMP's split and dividend calendars (corporate_action_calendar.v1).

Revision ID: c3e5a7b9d1f2
Revises: 567a2df20b6e

``corporate_action`` has existed with no writer. It gains the fields the calendar
contract stores: the split kind (``action_subtype``) and its integer ratio, the
declaration date, when an event was first received and when its source stopped
listing it (``withdrawn_at``; such events are kept, not deleted).
``corporate_action_publication`` records each calendar table's stored fetch per
data date: the member's delivery evidence and the window last replaced.

No dataset writes these yet, so a previous release ignores them. Downgrade is
refused once any calendar has been stored.
"""

import sqlalchemy as sa
from alembic import op

revision = "c3e5a7b9d1f2"
down_revision = "567a2df20b6e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("corporate_action", sa.Column("action_subtype", sa.String(30), nullable=True))
    op.add_column("corporate_action", sa.Column("split_numerator", sa.BigInteger(), nullable=True))
    op.add_column(
        "corporate_action", sa.Column("split_denominator", sa.BigInteger(), nullable=True)
    )
    op.add_column("corporate_action", sa.Column("declaration_date", sa.Date(), nullable=True))
    op.add_column(
        "corporate_action",
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "corporate_action",
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("idx_ca_ex_date", "corporate_action", ["ex_date"], unique=False)
    op.create_table(
        "corporate_action_publication",
        sa.Column("publication_id", sa.UUID(), nullable=False),
        sa.Column("table_name", sa.String(length=10), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("window_start", sa.Date(), nullable=False),
        sa.Column("window_end", sa.Date(), nullable=False),
        sa.Column("dataset_key", sa.String(length=50), nullable=False),
        sa.Column("source", sa.String(length=50), nullable=False),
        sa.Column("source_fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_raw_sha256", sa.String(length=64), nullable=False),
        sa.Column("rows_sha256", sa.String(length=64), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "table_name IN ('splits', 'dividends')",
            name=op.f("ck_corporate_action_publication_table_name"),
        ),
        sa.CheckConstraint("row_count >= 0", name=op.f("ck_corporate_action_publication_rows")),
        sa.CheckConstraint(
            "window_start <= window_end", name=op.f("ck_corporate_action_publication_window")
        ),
        sa.CheckConstraint(
            "source_raw_sha256 ~ '^[0-9a-f]{64}$' AND rows_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_corporate_action_publication_sha256"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["ingestion_run.run_id"],
            name=op.f("fk_corporate_action_publication_run_id_ingestion_run"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("publication_id", name=op.f("pk_corporate_action_publication")),
        sa.UniqueConstraint("table_name", "trade_date", name="uq_corporate_action_publication"),
    )
    op.create_index(
        "idx_corporate_action_publication_run",
        "corporate_action_publication",
        ["run_id"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    stored = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM corporate_action_publication) "
            "OR EXISTS (SELECT 1 FROM corporate_action WHERE first_seen_at IS NOT NULL)"
        )
    ).scalar()
    if stored:
        raise RuntimeError(
            "corporate action calendars are stored; downgrading would drop their fields"
        )
    op.drop_index("idx_corporate_action_publication_run", table_name="corporate_action_publication")
    op.drop_table("corporate_action_publication")
    op.drop_index("idx_ca_ex_date", table_name="corporate_action")
    for column in (
        "withdrawn_at",
        "first_seen_at",
        "declaration_date",
        "split_denominator",
        "split_numerator",
        "action_subtype",
    ):
        op.drop_column("corporate_action", column)
