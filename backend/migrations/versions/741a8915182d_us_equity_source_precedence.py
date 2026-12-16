"""Declare the US equity source precedence on both datasets that write the rows.

Revision ID: 741a8915182d
Revises: b7d9e1f3a5c8

US equity rows have two writers: ``us_equity_eod`` (Twelve Data) and
``us_equity_fmp_eod`` (FMP). A row's ``source_priority`` comes from the config of the
dataset that ingested it, and the two configs never named the same table:
``us_equity_eod`` declared nothing, so its Twelve Data rows carry the default 1000;
``us_equity_fmp_eod`` declared ``["twelve_data", "fmp"]``, so its FMP rows carry
FMP's position in that list, 1. An FMP row therefore already outranks a Twelve Data
one, the opposite of what the list reads like.

Both datasets now declare ``{"fmp": 1, "twelve_data": 1000}``: the numbers every
stored row already has. No row is restamped and no write decision changes.

Only the two exact previous values are replaced; any other shape is operator policy
and stays as it is. Downgrade restores them from exactly the new value.
"""

import sqlalchemy as sa
from alembic import op

revision = "741a8915182d"
down_revision = "b7d9e1f3a5c8"
branch_labels = None
depends_on = None

_NEW = '{"fmp": 1, "twelve_data": 1000}'
_OLD_FMP = '["twelve_data", "fmp"]'


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE dataset_registry SET config = jsonb_set(config, '{source_precedence}', "
            "CAST(:new AS jsonb), true), updated_at = now() "
            "WHERE dataset_key = 'us_equity_eod' AND NOT (config ? 'source_precedence')"
        ).bindparams(new=_NEW)
    )
    op.execute(
        sa.text(
            "UPDATE dataset_registry SET config = jsonb_set(config, '{source_precedence}', "
            "CAST(:new AS jsonb), false), updated_at = now() "
            "WHERE dataset_key = 'us_equity_fmp_eod' "
            "AND config->'source_precedence' = CAST(:old AS jsonb)"
        ).bindparams(old=_OLD_FMP, new=_NEW)
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE dataset_registry SET config = config - 'source_precedence', "
            "updated_at = now() WHERE dataset_key = 'us_equity_eod' "
            "AND config->'source_precedence' = CAST(:new AS jsonb)"
        ).bindparams(new=_NEW)
    )
    op.execute(
        sa.text(
            "UPDATE dataset_registry SET config = jsonb_set(config, '{source_precedence}', "
            "CAST(:old AS jsonb), false), updated_at = now() "
            "WHERE dataset_key = 'us_equity_fmp_eod' "
            "AND config->'source_precedence' = CAST(:new AS jsonb)"
        ).bindparams(old=_OLD_FMP, new=_NEW)
    )
