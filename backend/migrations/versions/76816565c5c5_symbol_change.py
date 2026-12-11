"""Owner-confirmed ticker changes (#919).

Revision ID: 76816565c5c5
Revises: 24ce90bf5a17

A record says that from ``effective_date`` the predecessor instrument trades as
the successor.  Both instruments stay; records are retired, never deleted.  Among
live records an instrument has at most one successor and one predecessor.
Downgrade is refused once any record exists, since dropping the table would
lose the Owner's confirmations.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "76816565c5c5"
down_revision = "24ce90bf5a17"
branch_labels = None
depends_on = None

LIVE = "retired_at IS NULL"


def upgrade() -> None:
    op.create_table(
        "symbol_change",
        sa.Column("change_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("predecessor_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("successor_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retired_by", sa.String(length=100), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "predecessor_id <> successor_id", name=op.f("ck_symbol_change_distinct_sides")
        ),
        sa.CheckConstraint(
            "length(btrim(evidence)) > 0", name=op.f("ck_symbol_change_evidence_present")
        ),
        sa.CheckConstraint(
            "(retired_at IS NULL) = (retired_by IS NULL) "
            "AND (retired_at IS NULL) = (retired_reason IS NULL)",
            name=op.f("ck_symbol_change_retirement_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["predecessor_id"],
            ["instruments.instrument_id"],
            name=op.f("fk_symbol_change_predecessor_id_instruments"),
        ),
        sa.ForeignKeyConstraint(
            ["successor_id"],
            ["instruments.instrument_id"],
            name=op.f("fk_symbol_change_successor_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("change_id", name=op.f("pk_symbol_change")),
    )
    op.create_index(
        "uq_symbol_change_live_predecessor",
        "symbol_change",
        ["predecessor_id"],
        unique=True,
        postgresql_where=sa.text(LIVE),
    )
    op.create_index(
        "uq_symbol_change_live_successor",
        "symbol_change",
        ["successor_id"],
        unique=True,
        postgresql_where=sa.text(LIVE),
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM symbol_change LIMIT 1")).first():
        raise RuntimeError("symbol_change holds Owner records; downgrade is blocked")
    op.drop_index("uq_symbol_change_live_successor", table_name="symbol_change")
    op.drop_index("uq_symbol_change_live_predecessor", table_name="symbol_change")
    op.drop_table("symbol_change")
