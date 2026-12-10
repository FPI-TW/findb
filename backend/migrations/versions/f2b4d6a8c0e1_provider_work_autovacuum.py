"""Vacuum the provider work delivery tables on a fixed row count, not a share of the table.

Revision ID: f2b4d6a8c0e1
Revises: e3a5c7d9f1b4

The queue projection asks, for every work that is still open, whether a prepared
delivery has no receipt yet. When every delivery has one, PostgreSQL
walks all of that work's rows in ``pk_provider_work_prepared`` and
``idx_provider_work_receipt_member`` to learn there is none. Those are index-only
scans, so a row costs nothing extra only while its heap page is marked
all-visible; otherwise each row is one more page read from the table.

Both tables keep every row. A prepared row is inserted, then updated once when the
delivery is confirmed; the new versions fill the gaps earlier updates left all over
the table, so each delivery clears the mark on old pages too. Only VACUUM sets it
again, and the server defaults start one after a share of the table changed (10 %
updated or 20 % inserted): tens of thousands of deliveries on these tables.

On staging on 2026-12-10, with 289,000 rows in each table and 81 open works holding
45,000 prepared rows, 59 % of the prepared table's pages were unmarked. More than
half of the rows needed a heap read from disk, ``GET /admin/provider-work`` took 15
to 17 seconds, and the Dashboard gave up after its 10 second limit.

A fixed threshold keeps the unmarked share small whatever the table size. The
settings only change when autovacuum starts; no row is rewritten and no lock beyond
the brief ``ALTER TABLE`` is taken. Downgrade returns both tables to the server
defaults.
"""

from alembic import op

revision = "f2b4d6a8c0e1"
down_revision = "e3a5c7d9f1b4"
branch_labels = None
depends_on = None

TABLES = ("provider_work_prepared", "provider_work_receipt")
SETTINGS = {
    "autovacuum_vacuum_scale_factor": "0",
    "autovacuum_vacuum_threshold": "1000",
    "autovacuum_vacuum_insert_scale_factor": "0",
    "autovacuum_vacuum_insert_threshold": "1000",
}


def upgrade() -> None:
    assignments = ", ".join(f"{name} = {value}" for name, value in SETTINGS.items())
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} SET ({assignments})")


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} RESET ({', '.join(SETTINGS)})")
