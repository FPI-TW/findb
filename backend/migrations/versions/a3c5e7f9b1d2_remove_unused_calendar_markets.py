"""Remove the calendar market rows that never held a calendar.

Revision ID: a3c5e7f9b1d2
Revises: f2b4d6a8c0e1

The calendar management migration seeded one row for every code of the early market
vocabulary. Seven of them were never used:

- ``WTX`` is named "臺灣期貨", the same as ``TAIFEX``. Taiwan futures calendars are
  published under ``TAIFEX``, the calendar market of the TAIFEX feed, so the calendar
  page listed two markets with one name and only one of them held calendars.
- ``GLOBAL`` and ``FX`` are not exchanges with trading days.
- ``DE``, ``IN``, ``JP`` and ``SE`` have no feed.

On 2026-12-10 neither staging nor production had any other row for these codes: no
calendar revision or import batch, no instrument, dataset, trading calendar row,
backfill request or frozen decision. ``CN``, ``MACRO`` and ``CRYPTO`` stay (Owner
decision, 2026-12-10).

``calendar_market`` has no foreign keys, so the upgrade checks the two calendar
tables itself and stops instead of leaving revisions without a market. Downgrade
puts the seeded rows back. A removed market can be created again with
``PUT /admin/calendars/markets/{market}``.
"""

from alembic import op
from sqlalchemy import text

revision = "a3c5e7f9b1d2"
down_revision = "f2b4d6a8c0e1"
branch_labels = None
depends_on = None

# market, display name and timezone exactly as f8a9b0c1d2e3 seeded them; all seven
# had Saturday and Sunday as weekend days and no default session.
MARKETS = (
    ("DE", "德國", "Europe/Berlin"),
    ("FX", "外匯", "UTC"),
    ("GLOBAL", "全球", "UTC"),
    ("IN", "印度", "Asia/Kolkata"),
    ("JP", "日本", "Asia/Tokyo"),
    ("SE", "瑞典", "Europe/Stockholm"),
    ("WTX", "臺灣期貨", "Asia/Taipei"),
)


def upgrade() -> None:
    connection = op.get_bind()
    codes = [market for market, _, _ in MARKETS]
    for table in ("calendar_year_revision", "calendar_import_batch"):
        used = connection.execute(
            text(
                f"SELECT market, count(*) FROM {table} "
                "WHERE market = ANY(:codes) GROUP BY market ORDER BY market"
            ),
            {"codes": codes},
        ).all()
        if used:
            detail = ", ".join(f"{market} ({count})" for market, count in used)
            raise RuntimeError(f"{table} still has rows for calendar markets: {detail}")
    connection.execute(
        text("DELETE FROM calendar_market WHERE market = ANY(:codes)"), {"codes": codes}
    )


def downgrade() -> None:
    connection = op.get_bind()
    for market, display_name, timezone in MARKETS:
        connection.execute(
            text(
                "INSERT INTO calendar_market "
                "(market, display_name, timezone, weekend_days, active, created_at, updated_at) "
                "VALUES (:market, :display_name, :timezone, '[5, 6]'::jsonb, true, now(), now()) "
                "ON CONFLICT (market) DO NOTHING"
            ),
            {"market": market, "display_name": display_name, "timezone": timezone},
        )
