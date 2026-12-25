"""Member security names and symbol change candidates (#919).

Revision ID: b4e7c2a9d1f6
Revises: 93eebf193729

Expand-only. ``universe_member_name`` holds the security name an official list
gives a member; it sits beside ``universe_member`` like the listing date, so
existing members and release digests are unchanged. ``symbol_change_candidate``
holds listings that look like they only changed their symbol, until the Owner
confirms or dismisses them. Fetcher may send member names only after this
revision is live. Downgrade is refused once the Owner has decided a candidate.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b4e7c2a9d1f6"
down_revision = "93eebf193729"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "universe_member_name",
        sa.Column("member_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(
            ["member_id"],
            ["universe_member.member_id"],
            name=op.f("fk_universe_member_name_member_id_universe_member"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("member_id", name=op.f("pk_universe_member_name")),
    )
    op.create_table(
        "symbol_change_candidate",
        sa.Column("candidate_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("market", sa.String(length=10), nullable=False),
        sa.Column("asset_class", sa.String(length=20), nullable=False),
        sa.Column("exchange", sa.String(length=30), nullable=False),
        sa.Column("old_symbol", sa.String(length=50), nullable=False),
        sa.Column("new_symbol", sa.String(length=50), nullable=False),
        sa.Column("old_name", sa.String(length=200), nullable=False),
        sa.Column("new_name", sa.String(length=200), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("dataset_key", sa.String(length=100), nullable=False),
        sa.Column("previous_release_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("release_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("decided_by", sa.String(length=100), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("change_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('open', 'confirmed', 'dismissed')",
            name=op.f("ck_symbol_change_candidate_candidate_status_valid"),
        ),
        sa.CheckConstraint(
            "old_symbol <> new_symbol",
            name=op.f("ck_symbol_change_candidate_candidate_distinct_symbols"),
        ),
        sa.CheckConstraint(
            "(status = 'open') = (decided_at IS NULL) "
            "AND (decided_at IS NULL) = (decided_by IS NULL) "
            "AND (status = 'confirmed') = (change_id IS NOT NULL) "
            "AND (status <> 'dismissed' OR length(btrim(decision_note)) > 0)",
            name=op.f("ck_symbol_change_candidate_candidate_decision_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["previous_release_id"],
            ["universe_release.release_id"],
            name=op.f("fk_symbol_change_candidate_previous_release_id_universe_release"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["release_id"],
            ["universe_release.release_id"],
            name=op.f("fk_symbol_change_candidate_release_id_universe_release"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["change_id"],
            ["symbol_change.change_id"],
            name=op.f("fk_symbol_change_candidate_change_id_symbol_change"),
        ),
        sa.PrimaryKeyConstraint("candidate_id", name=op.f("pk_symbol_change_candidate")),
        sa.UniqueConstraint(
            "market", "asset_class", "old_symbol", "new_symbol", name="uq_symbol_change_candidate"
        ),
    )
    op.create_index(
        "idx_symbol_change_candidate_status",
        "symbol_change_candidate",
        ["status", "effective_date"],
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM symbol_change_candidate WHERE status <> 'open' LIMIT 1"))
        .first()
    ):
        raise RuntimeError("symbol_change_candidate holds Owner decisions; downgrade is blocked")
    op.drop_index("idx_symbol_change_candidate_status", table_name="symbol_change_candidate")
    op.drop_table("symbol_change_candidate")
    op.drop_table("universe_member_name")
