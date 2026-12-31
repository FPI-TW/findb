"""Keep a bounded HK retry projection beside the stored plan counts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b61e3a1c7f04"
down_revision = "d5a1f7c38902"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("daily_delivery_plan_summary", sa.Column("hk_t3", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("daily_delivery_plan_summary", "hk_t3")
