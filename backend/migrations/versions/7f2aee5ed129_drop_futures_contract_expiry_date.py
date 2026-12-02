"""Drop the retired futures contract expiry date and its index.

Revision ID: 7f2aee5ed129
Revises: e8a4c2f6b1d9

FinDB records neither expiry nor final settlement dates (#733).
``futures_contract.expiry_date`` was never written, and the previous release
stopped mapping it and ``idx_futures_expiry``. Downgrade restores the nullable
column and its index empty; no release reads them.
"""

import sqlalchemy as sa
from alembic import op

revision = "7f2aee5ed129"
down_revision = "e8a4c2f6b1d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("idx_futures_expiry", table_name="futures_contract")
    op.drop_column("futures_contract", "expiry_date")


def downgrade() -> None:
    op.add_column("futures_contract", sa.Column("expiry_date", sa.Date(), nullable=True))
    op.create_index("idx_futures_expiry", "futures_contract", ["expiry_date"], unique=False)
