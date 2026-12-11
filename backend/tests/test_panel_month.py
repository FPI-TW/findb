"""A table's day objects of a finished month are merged into one month object."""

from __future__ import annotations

import io
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import select

from app.models.canonical import PanelPartition
from app.models.registry import DatasetRegistry
from app.services import panel_partitions as store
from app.services.ingestion import IngestionService
from app.services.intraday_merge import merge_finished_months
from app.services.intraday_partitions import delete_superseded
from app.services.normalize import intraday, panel
from tests.intraday_support import CANONICAL_BUCKET, Stores
from tests.test_panel_table_normalize import (
    DATASET,
    FETCHED,
    PUBLISHED,
    TABLE,
    _dataset_config,
    _index,
    _key,
    deliver,
    ratios,
    window,
)

EMPTY, N1, N2, N3 = date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)
DEC = date(2026, 12, 1)
MONTH_KEY = f"panel/v1/{DATASET}/table=price_earning_ratio/year=2026/month=11/part.parquet"


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(panel, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(panel, "canonical_publisher", lambda: stores.canonical)
    # The merge pass writes both kinds of month object with one publisher.
    monkeypatch.setattr(intraday, "canonical_publisher", lambda: stores.canonical)
    return stores


@pytest.fixture
async def dataset(test_session) -> None:
    test_session.add(
        DatasetRegistry(
            dataset_key=DATASET,
            name="TW market panels (early)",
            asset_class="equity",
            market="TW",
            frequency="daily",
            is_active=True,
            config=_dataset_config(),
        )
    )
    await test_session.commit()


async def _november(test_session, stores: Stores):
    """Three November dates with rows, one published without rows, and the first of December."""
    return await deliver(
        test_session,
        stores,
        window(
            {
                N1: {"2330": ratios(25.0), "1101": ratios(11.0)},
                N2: {"2330": ratios(25.1), "1101": ratios(11.1)},
                N3: {"2330": ratios(25.2)},
                DEC: {"2330": ratios(26.0)},
            }
        ),
        days={EMPTY: 0, N1: 2, N2: 2, N3: 1, DEC: 1},
    )


async def _merge(test_session, stores: Stores, *, month: int = 11) -> list[str]:
    superseded = await store.merge_month(
        test_session,
        stores.canonical,
        dataset_key=DATASET,
        table="price_earning_ratio",
        year=2026,
        month=month,
    )
    await test_session.commit()
    delete_superseded(stores.canonical, superseded)
    return superseded


def _month_rows(stores: Stores) -> list[tuple[str, date, float]]:
    return [(row["symbol"], row["data_date"], row["pe_ratio"]) for row in stores.rows(MONTH_KEY)]


@pytest.mark.asyncio
async def test_a_months_dates_are_merged_into_one_object_ordered_by_symbol(
    test_session, stores, dataset
) -> None:
    run_id, _ = await _november(test_session, stores)
    before = await _index(test_session)

    superseded = await _merge(test_session, stores)

    assert superseded == [_key(N1), _key(N2), _key(N3)]
    assert _month_rows(stores) == [
        ("1101", N1, 11.0),
        ("1101", N2, 11.1),
        ("2330", N1, 25.0),
        ("2330", N2, 25.1),
        ("2330", N3, 25.2),
    ]
    assert pq.read_schema(io.BytesIO(stores.canonical_objects()[MONTH_KEY])).equals(
        store.row_schema(TABLE)
    )
    index = await _index(test_session)
    version = stores.canonical.version(MONTH_KEY)
    for day in (N1, N2, N3):
        assert (index[day].object_layout, index[day].object_key, index[day].object_etag) == (
            "month",
            MONTH_KEY,
            version,
        )
        # What the date holds and which delivery proved it are not the merge's to change.
        assert (index[day].rows_digest, index[day].row_count, index[day].run_id) == (
            before[day].rows_digest,
            before[day].row_count,
            before[day].run_id,
        )
    # A date published without rows names no object, before and after.
    assert (index[EMPTY].row_count, index[EMPTY].object_layout, index[EMPTY].object_key) == (
        0,
        None,
        None,
    )
    assert (index[DEC].object_layout, index[DEC].run_id) == ("day", run_id)
    # The day objects are gone only after the index stopped naming them.
    assert sorted(stores.canonical_objects()) == sorted([MONTH_KEY, _key(DEC)])

    written = stores.writes()
    assert await _merge(test_session, stores) == []
    assert stores.writes() == written


@pytest.mark.asyncio
async def test_a_date_published_again_after_the_merge_is_merged_back(
    test_session, stores, dataset
) -> None:
    await _november(test_session, stores)
    await _merge(test_session, stores)

    # The provider corrects N2; the other dates of the window are unchanged.
    await deliver(
        test_session,
        stores,
        window(
            {
                N1: {"2330": ratios(25.0), "1101": ratios(11.0)},
                N2: {"2330": ratios(27.0), "1101": ratios(11.1)},
                N3: {"2330": ratios(25.2)},
                DEC: {"2330": ratios(26.0)},
            }
        ),
        days={EMPTY: 0, N1: 2, N2: 2, N3: 1, DEC: 1},
        fetched_at=FETCHED + timedelta(days=1),
        published_at=PUBLISHED + timedelta(days=1),
    )

    index = await _index(test_session)
    assert {day: index[day].object_layout for day in (N1, N2, N3)} == {
        N1: "month",
        N2: "day",
        N3: "month",
    }
    assert index[N2].object_key == _key(N2)
    # Until the next merge the month object still holds the superseded rows of N2.
    assert ("2330", N2, 25.1) in _month_rows(stores)

    assert await _merge(test_session, stores) == [_key(N2)]

    assert _month_rows(stores) == [
        ("1101", N1, 11.0),
        ("1101", N2, 11.1),
        ("2330", N1, 25.0),
        ("2330", N2, 27.0),
        ("2330", N3, 25.2),
    ]
    index = await _index(test_session)
    version = stores.canonical.version(MONTH_KEY)
    assert {index[day].object_etag for day in (N1, N2, N3)} == {version}
    assert _key(N2) not in stores.canonical_objects()


async def _stored(test_session, stores: Stores, data_date: date, rows: pa.Table) -> None:
    """A date as an earlier dictionary left it: a day object in ``rows``' own layout."""
    key = _key(data_date)
    etag = stores.canonical.write(
        key, store.encode_rows(rows), content_type=store.CONTENT_TYPE, expected_etag=None
    )
    test_session.add(
        PanelPartition(
            dataset_key=DATASET,
            table_name="price_earning_ratio",
            data_date=data_date,
            row_count=rows.num_rows,
            source="finlab",
            rows_digest=store.rows_digest(rows),
            layout_sha256="c" * 64,
            mapping_sha256="d" * 64,
            source_raw_sha256="a" * 64,
            source_rows_sha256="b" * 64,
            source_fetched_at=FETCHED,
            source_published_at=PUBLISHED,
            object_layout="day",
            object_key=key,
            object_etag=etag,
        )
    )
    await test_session.commit()


def _one_date(data_date: date, pe: float) -> pa.Table:
    return window({data_date: {"2330": ratios(pe)}}).cast(store.row_schema(TABLE))


@pytest.mark.asyncio
async def test_dates_stored_under_different_layouts_are_joined_by_column(
    test_session, stores, dataset
) -> None:
    # N1 was stored before the dictionary had ``pb_ratio``.
    await _stored(test_session, stores, N1, _one_date(N1, 25.0).drop_columns(["pb_ratio"]))
    await _stored(test_session, stores, N2, _one_date(N2, 25.1))

    await _merge(test_session, stores)

    assert [
        (row["data_date"], row["pe_ratio"], row["pb_ratio"]) for row in stores.rows(MONTH_KEY)
    ] == [
        (N1, 25.0, None),
        (N2, 25.1, 1.5),
    ]


@pytest.mark.asyncio
async def test_a_month_whose_dates_disagree_on_a_column_type_is_left_as_it_is(
    test_session, stores, dataset
) -> None:
    older = _one_date(N1, 25.0)
    position = older.schema.get_field_index("pe_ratio")
    await _stored(
        test_session,
        stores,
        N1,
        older.set_column(position, "pe_ratio", pa.array([25], pa.int64())),
    )
    await _stored(test_session, stores, N2, _one_date(N2, 25.1))
    written = stores.writes()

    with pytest.raises(store.PanelStorageError):
        await _merge(test_session, stores)
    await test_session.rollback()

    assert stores.writes() == written
    assert {row.object_layout for row in (await _index(test_session)).values()} == {"day"}


@pytest.mark.asyncio
async def test_a_day_object_that_is_not_the_indexed_version_is_not_merged(
    test_session, stores, dataset
) -> None:
    await _november(test_session, stores)
    # A newer N1 reached the bucket but its delivery has not been indexed yet.
    stores.r2.objects[(CANONICAL_BUCKET, _key(N1))] = store.encode_rows(_one_date(N1, 99.0))
    written = stores.writes()

    with pytest.raises(store.PanelStorageError):
        await _merge(test_session, stores)
    await test_session.rollback()

    assert stores.writes() == written
    assert MONTH_KEY not in stores.canonical_objects()


@pytest.mark.asyncio
async def test_a_merge_lost_before_commit_is_redone_without_losing_a_date(
    test_session, stores, dataset
) -> None:
    await _november(test_session, stores)
    # The month object is written, then the transaction is lost: no day object is deleted.
    await store.merge_month(
        test_session,
        stores.canonical,
        dataset_key=DATASET,
        table="price_earning_ratio",
        year=2026,
        month=11,
    )
    await test_session.rollback()
    assert MONTH_KEY in stores.canonical_objects()
    index = await _index(test_session)
    assert {index[day].object_layout for day in (N1, N2, N3)} == {"day"}

    assert len(await _merge(test_session, stores)) == 3

    assert len(stores.rows(MONTH_KEY)) == 5
    index = await _index(test_session)
    assert {index[day].object_etag for day in (N1, N2, N3)} == {stores.canonical.version(MONTH_KEY)}


def test_a_month_object_tells_which_row_groups_can_hold_a_symbol(monkeypatch) -> None:
    monkeypatch.setattr(store, "MONTH_ROW_GROUP_ROWS", 4)
    symbols = ["1101", "2317", "2330", "6488", "加權指數"]
    rows = window({day: {symbol: ratios(10.0) for symbol in symbols} for day in (N1, N2)})

    metadata = pq.ParquetFile(io.BytesIO(store.encode_month(rows))).metadata

    # Ten rows by (symbol, date) in groups of four: 1101 1101 2317 2317 | 2330 2330 6488 6488 | 加權 加權
    assert metadata.num_row_groups == 3
    assert store.symbol_row_groups(metadata, "1101") == [0]
    assert store.symbol_row_groups(metadata, "2330") == [1]
    assert store.symbol_row_groups(metadata, "加權指數") == [2]
    # A symbol the month does not hold is looked for only where it could sit.
    assert store.symbol_row_groups(metadata, "1500") == [0]
    assert store.symbol_row_groups(metadata, "2318") == []
    assert store.symbol_row_groups(metadata, "0050") == []


def _taipei(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, 12, 0, tzinfo=ZoneInfo("Asia/Taipei"))


async def _merge_pass(test_engine, now: datetime) -> int:
    return await merge_finished_months(
        database_url=test_engine.url.render_as_string(hide_password=False), now=now
    )


@pytest.mark.asyncio
async def test_the_worker_merges_finished_table_months_and_leaves_the_open_month(
    test_session, test_engine, stores, dataset
) -> None:
    await _november(test_session, stores)

    # Still inside November's grace days: nothing is merged, nothing is written.
    written = stores.writes()
    assert await _merge_pass(test_engine, _taipei(2026, 12, 3)) == 0
    assert stores.writes() == written

    assert await _merge_pass(test_engine, _taipei(2026, 12, 4)) == 1

    index = await _index(test_session)
    assert {day: row.object_layout for day, row in index.items()} == {
        EMPTY: None,
        N1: "month",
        N2: "month",
        N3: "month",
        DEC: "day",
    }
    assert sorted(stores.canonical_objects()) == sorted([MONTH_KEY, _key(DEC)])
    written = stores.writes()
    assert await _merge_pass(test_engine, _taipei(2026, 12, 4)) == 0
    assert stores.writes() == written


@pytest.mark.asyncio
async def test_the_table_merge_yields_to_waiting_deliveries(
    test_session, test_engine, stores, dataset
) -> None:
    await _november(test_session, stores)
    run = await IngestionService(test_session).create_ingestion_run(
        DATASET, source="finlab", schema_id="panel_table", schema_version=1
    )
    job = await IngestionService(test_session).create_normalization_job(run)
    await test_session.commit()

    assert await _merge_pass(test_engine, _taipei(2026, 12, 4)) == 0

    job.status = "completed"
    await test_session.commit()
    assert await _merge_pass(test_engine, _taipei(2026, 12, 4)) == 1


@pytest.mark.asyncio
async def test_one_table_month_that_cannot_be_merged_does_not_block_the_next(
    test_session, test_engine, stores, dataset
) -> None:
    await _november(test_session, stores)
    await _stored(test_session, stores, date(2026, 10, 30), _one_date(date(2026, 10, 30), 24.0))
    stores.r2.objects[(CANONICAL_BUCKET, _key(date(2026, 10, 30)))] = store.encode_rows(
        _one_date(date(2026, 10, 30), 99.0)
    )

    assert await _merge_pass(test_engine, _taipei(2026, 12, 4)) == 1

    rows = await test_session.scalars(select(PanelPartition.object_layout).distinct())
    assert set(rows) == {None, "day", "month"}
    assert MONTH_KEY in stores.canonical_objects()
