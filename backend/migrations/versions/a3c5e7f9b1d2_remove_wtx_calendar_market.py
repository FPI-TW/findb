"""Remove the unused WTX calendar market row.

Revision ID: a3c5e7f9b1d2
Revises: f2b4d6a8c0e1

The calendar management migration seeded a ``WTX`` row named "臺灣期貨" from the
early market vocabulary. Taiwan futures calendars have since been published under
``TAIFEX``, the calendar market of the TAIFEX feed, so the calendar page listed two
markets with the same name and only one of them held calendars.

On 2026-12-10 neither staging nor production had any other row for ``WTX``: no
calendar revision or import batch, no instrument, dataset, trading calendar row,
backfill request or frozen decision. ``calendar_market`` has no foreign keys, so the
upgrade checks the two calendar tables itself and stops instead of leaving
revisions without a market. Downgrade puts the seeded row back.
"""

from alembic import op
from sqlalchemy import text

revision = "a3c5e7f9b1d2"
down_revision = "f2b4d6a8c0e1"
branch_labels = None
depends_on = None

MARKET = "WTX"


def upgrade() -> None:
    connection = op.get_bind()
    for table in ("calendar_year_revision", "calendar_import_batch"):
        used = connection.execute(
            text(f"SELECT count(*) FROM {table} WHERE market = :market"), {"market": MARKET}
        ).scalar_one()
        if used:
            raise RuntimeError(f"{table} still has {used} row(s) for calendar market {MARKET}")
    connection.execute(
        text("DELETE FROM calendar_market WHERE market = :market"), {"market": MARKET}
    )


def downgrade() -> None:
    op.get_bind().execute(
        text(
            "INSERT INTO calendar_market "
            "(market, display_name, timezone, weekend_days, active, created_at, updated_at) "
            "VALUES (:market, '臺灣期貨', 'Asia/Taipei', '[5, 6]'::jsonb, true, now(), now()) "
            "ON CONFLICT (market) DO NOTHING"
        ),
        {"market": MARKET},
    )
