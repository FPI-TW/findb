"""Maintain exact trading days by writing dataset and member for Lookup.

The trigger and the initial snapshot run in one transaction. The trigger lock
prevents concurrent writes from being missed between snapshot and cutover.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import DATEMULTIRANGE

revision = "c9a3e7b21f06"
down_revision = "c3e5a7b9d1f2"
branch_labels = None
depends_on = None

# Partition trigger instances have the child name, so do not branch on TG_TABLE_NAME.
SOURCES = {
    "market_data_eod": (
        "instrument_id::text",
        "(SELECT dataset_key FROM public.ingestion_run WHERE run_id = {row}.run_id)",
    ),
    "intraday_partition": ("symbol", "{row}.dataset_key"),
}


def install_triggers(connection: sa.Connection) -> None:
    for table, (member, dataset) in SOURCES.items():
        # Date-set arithmetic on the locked target row also handles concurrent
        # backfills. Removing an endpoint exposes the next day without rescanning.
        connection.execute(
            sa.text(f"""
            CREATE FUNCTION public.track_{table}_coverage() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE
                old_key text;
                new_key text;
            BEGIN
                IF TG_OP <> 'INSERT' THEN
                    old_key := {dataset.format(row="OLD")};
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    new_key := {dataset.format(row="NEW")};
                END IF;
                IF TG_OP = 'UPDATE' AND old_key IS NOT DISTINCT FROM new_key
                    AND OLD.{member} = NEW.{member} AND OLD.trade_date = NEW.trade_date THEN
                    RETURN NULL;
                END IF;
                IF old_key IS NOT NULL THEN
                    UPDATE public.lookup_coverage
                    SET days = days - datemultirange(daterange(OLD.trade_date, OLD.trade_date, '[]'))
                    WHERE dataset_key = old_key AND member = OLD.{member};
                    DELETE FROM public.lookup_coverage
                    WHERE dataset_key = old_key AND member = OLD.{member} AND isempty(days);
                END IF;
                IF new_key IS NOT NULL THEN
                    INSERT INTO public.lookup_coverage AS c (dataset_key, member, days)
                    VALUES (new_key, NEW.{member},
                            datemultirange(daterange(NEW.trade_date, NEW.trade_date, '[]')))
                    ON CONFLICT (dataset_key, member) DO UPDATE SET days = c.days + excluded.days;
                END IF;
                RETURN NULL;
            END
            $$""")
        )
        connection.execute(
            sa.text(f"""
            CREATE TRIGGER track_coverage AFTER INSERT OR UPDATE OR DELETE ON public.{table}
            FOR EACH ROW EXECUTE FUNCTION public.track_{table}_coverage()""")
        )


def upgrade() -> None:
    op.create_table(
        "lookup_coverage",
        sa.Column("dataset_key", sa.String(50), primary_key=True),
        sa.Column("member", sa.String(50), primary_key=True),
        sa.Column("days", DATEMULTIRANGE(), nullable=False),
        sa.Column("first_date", sa.Date, sa.Computed("lower(days)")),
        sa.Column("latest_date", sa.Date, sa.Computed("upper(days) - 1")),
    )
    install_triggers(op.get_bind())
    op.execute("""
        INSERT INTO lookup_coverage (dataset_key, member, days)
        SELECT r.dataset_key, e.instrument_id::text,
               range_agg(daterange(e.trade_date, e.trade_date, '[]'))
        FROM market_data_eod e JOIN ingestion_run r ON r.run_id = e.run_id
        GROUP BY r.dataset_key, e.instrument_id
    """)
    op.execute("""
        INSERT INTO lookup_coverage (dataset_key, member, days)
        SELECT dataset_key, symbol, range_agg(daterange(trade_date, trade_date, '[]'))
        FROM intraday_partition GROUP BY dataset_key, symbol
    """)
    op.execute("ANALYZE lookup_coverage")


def downgrade() -> None:
    for table in SOURCES:
        op.execute(f"DROP TRIGGER track_coverage ON public.{table}")
        op.execute(f"DROP FUNCTION public.track_{table}_coverage()")
    op.drop_table("lookup_coverage")
