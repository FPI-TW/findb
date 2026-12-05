"""Intraday datasets accept month deliveries: ``intraday_partition.v2`` (#731).

Revision ID: ff42ba86adc0
Revises: 17f1a045f163

The four FinLab intraday datasets accept versions 1 and 2. Version 1 stays the
current contract: daily delivery and single-date backfills are unchanged, and only
a month backfill delivers version 2 (one symbol's month, written straight into its
month object). A dataset whose declaration an operator changed is left as it is.

Frozen migration inputs: never import the live catalog or seed.

Downgrade restores version 1 alone; Source then refuses month deliveries, so stop
month backfills first. Backend images from before the month backfill (#861) read
an intraday dataset declaring version 2 as invalid: downgrade before rolling back
to one of them.
"""

import sqlalchemy as sa
from alembic import op

revision = "ff42ba86adc0"
down_revision = "17f1a045f163"
branch_labels = None
depends_on = None

DATASETS = ("tw_equity_bar_1m", "tw_etf_bar_1m", "tw_equity_tick", "tw_etf_tick")


def _declare(versions: list[int], previous: list[int]) -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE dataset_registry SET config = jsonb_set(config::jsonb, "
            "'{accepted_schema_versions}', CAST(:versions AS jsonb)), updated_at = now() "
            "WHERE dataset_key = ANY(:datasets) "
            "AND config::jsonb ->> 'schema_id' = 'intraday_partition' "
            "AND config::jsonb -> 'accepted_schema_versions' = CAST(:previous AS jsonb)"
        ),
        {
            "versions": str(versions),
            "previous": str(previous),
            "datasets": list(DATASETS),
        },
    )


def upgrade() -> None:
    _declare([1, 2], [1])


def downgrade() -> None:
    _declare([1], [1, 2])
