"""A delivered panel window becomes one canonical object per date that changed."""

from __future__ import annotations

import copy
import hashlib
import io
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.models.canonical import PanelPartition
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    DatasetRegistry,
    DeliveryMemberEvidence,
    DQIssue,
    IngestionRun,
    NormalizationJob,
)
from app.panel_dictionary import load_panel_dictionary, parse_panel_dictionary
from app.schemas.full_market import UniverseSubmitRequest
from app.services import panel_partitions as store
from app.services.delivery_plan_summary import refresh_plan_summary, refresh_summaries_for_run
from app.services.full_market import reconcile_plan
from app.services.ingestion import CONTRACT_NORMALIZER_MAP, IngestionService
from app.services.normalization_queue import execute_normalization
from app.services.normalize import panel
from app.services.normalize.panel import PanelTableContractNormalizer
from app.services.source_clients import create_source_client
from app.utils import utc_now, uuid7
from scripts.seed_data import seed_datasets
from tests.intraday_support import ACCOUNT, RAW_BUCKET, Stores, parquet_bytes
from tests.test_full_market import EVIDENCE
from tests.test_member_historical import _publish

DATASET = "tw_market_panel_early"
TABLE = load_panel_dictionary().table("price_earning_ratio")
D1, D2, D3 = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
FETCHED = datetime(2026, 12, 7, 12, 30, tzinfo=timezone.utc)
PUBLISHED = datetime(2026, 12, 7, 10, 15, tzinfo=timezone.utc)
Values = dict[date, dict[str, dict[str, Any]]]


def _dataset_config() -> dict:
    return {
        "schema_id": "panel_table",
        "accepted_schema_versions": [1],
        "current_schema_version": 1,
        "schema_enforcement": "enforce",
        "allowed_sources": ["finlab"],
        "defaults": {"market": "TW", "asset_class": "equity"},
    }


def _delivered_schema(table=TABLE) -> pa.Schema:
    """A producer's file has the layout's names and types; it need not declare nullability."""
    return pa.schema([pa.field(field.name, field.type) for field in store.row_schema(table)])


def window(values: Values, table=TABLE) -> pa.Table:
    """Rows of a delivered window: ``values[date][symbol]`` holds the field values."""
    fields = [field.field for field in table.fields]
    columns: dict[str, list] = {name: [] for name in ("data_date", "symbol", "source_label")}
    columns.update({name: [] for name in fields})
    for data_date, symbols in values.items():
        for symbol, row in symbols.items():
            columns["data_date"].append(data_date)
            columns["symbol"].append(symbol)
            columns["source_label"].append(f"{symbol} 名稱")
            for name in fields:
                columns[name].append(row.get(name))
    return pa.table(columns, schema=_delivered_schema(table))


def ratios(pe: float, pb: float = 1.5, dividend: float | None = 3.2) -> dict[str, Any]:
    return {"pe_ratio": pe, "pb_ratio": pb, "dividend_yield_pct": dividend}


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(panel, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(panel, "canonical_publisher", lambda: stores.canonical)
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


async def deliver(
    test_session,
    stores: Stores,
    rows: pa.Table | bytes,
    *,
    days: dict[date, int],
    fetched_at: datetime = FETCHED,
    published_at: datetime = PUBLISHED,
    table=TABLE,
    part_id: UUID | None = None,
    **changes,
):
    """Stage the rows object like a producer, then normalize its delivery.

    With ``part_id`` the run is a daily plan's delivery, and the plan summaries it
    can change are refreshed as the queue does after normalizing.
    """
    body = rows if isinstance(rows, bytes) else parquet_bytes(rows)
    digest = hashlib.sha256(body).hexdigest()
    key = f"finlab/{DATASET}/0123456789abcdef/{digest}.rows.parquet"
    stores.r2.objects[(RAW_BUCKET, key)] = body
    data_date = max(days)
    payload = {
        "batch": {
            "data_date": data_date.isoformat(),
            "delivery_mode": "incremental",
            "declared_record_count": 1,
            "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/original/{digest}.json",
            "source_raw_sha256": hashlib.sha256(digest.encode()).hexdigest(),
        },
        "data": [
            {
                "symbol": table.table,
                "trade_date": data_date.isoformat(),
                "mapping_sha256": table.mapping_sha256(),
                "days": [
                    {"data_date": day.isoformat(), "row_count": count}
                    for day, count in sorted(days.items())
                ],
                "row_count": sum(days.values()),
                "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/{key}",
                "rows_sha256": digest,
                "rows_bytes": len(body),
                "rows_format": "parquet",
                "source_published_at": published_at.isoformat(),
                **changes,
            }
        ],
    }
    run = await IngestionService(test_session).create_ingestion_run(
        DATASET,
        source="finlab",
        raw_records=1,
        schema_id="panel_table",
        schema_version=1,
        batch_data_date=data_date,
        delivery_mode="incremental",
        delivery_part_id=part_id,
    )
    await test_session.commit()
    run_id = run.run_id
    normalizer = PanelTableContractNormalizer(
        test_session,
        {**_dataset_config(), "_ingest_source": "finlab", "_ingest_fetched_at": fetched_at},
    )
    result = await normalizer.process(payload, run_id)
    if part_id is not None:
        await refresh_summaries_for_run(test_session, await test_session.get(IngestionRun, run_id))
        await test_session.commit()
    return run_id, result


async def _index(test_session) -> dict[date, PanelPartition]:
    test_session.expire_all()
    rows = await test_session.scalars(
        select(PanelPartition).where(PanelPartition.dataset_key == DATASET)
    )
    return {row.data_date: row for row in rows}


async def _evidence(test_session, run_id) -> set[str]:
    return set(
        await test_session.scalars(
            select(DeliveryMemberEvidence.member_key).where(DeliveryMemberEvidence.run_id == run_id)
        )
    )


async def _issues(test_session, run_id) -> list[tuple[str, str, str | None]]:
    rows = await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))
    return [(row.issue_type, row.severity, (row.raw_data or {}).get("rule")) for row in rows]


def _key(day: date) -> str:
    return (
        f"panel/v1/{DATASET}/table=price_earning_ratio/year={day.year:04d}"
        f"/month={day.month:02d}/day={day.day:02d}/part.parquet"
    )


def test_the_contract_has_a_normalizer() -> None:
    assert CONTRACT_NORMALIZER_MAP[("panel_table", 1)] is PanelTableContractNormalizer


@pytest.mark.asyncio
async def test_a_delivered_window_is_stored_per_date_indexed_and_counted_as_evidence(
    test_session, stores, dataset
) -> None:
    rows = window(
        {
            D1: {"2330": ratios(25.1), "1101": ratios(11.0)},
            D2: {"2330": ratios(25.4), "1101": ratios(11.2), "2317": ratios(14.0, dividend=None)},
        }
    )

    run_id, result = await deliver(test_session, stores, rows, days={D1: 2, D2: 3})

    assert (result.success_records, result.failed_records) == (1, 0)
    index = await _index(test_session)
    assert {day: row.row_count for day, row in index.items()} == {D1: 2, D2: 3}
    newest = index[D2]
    assert (newest.table_name, newest.object_layout, newest.object_key) == (
        "price_earning_ratio",
        "day",
        _key(D2),
    )
    assert (newest.source, newest.run_id) == ("finlab", run_id)
    assert (newest.source_fetched_at, newest.source_published_at) == (FETCHED, PUBLISHED)
    assert (newest.layout_sha256, newest.mapping_sha256) == (
        TABLE.layout_sha256(),
        TABLE.mapping_sha256(),
    )
    assert newest.object_etag == stores.canonical.version(_key(D2))
    # Stored in symbol order, in the dictionary layout including which columns may be empty.
    stored = stores.rows(_key(D2))
    assert [item["symbol"] for item in stored] == ["1101", "2317", "2330"]
    assert stored[1]["dividend_yield_pct"] is None and stored[2]["pe_ratio"] == 25.4
    assert stored[0]["source_label"] == "1101 名稱"
    assert pq.read_schema(io.BytesIO(stores.canonical_objects()[_key(D2)])).equals(
        store.row_schema(TABLE)
    )
    run = await test_session.get(IngestionRun, run_id)
    assert (run.status, run.success_records) == ("completed", 1)
    # The table is the daily plan's member.
    assert await _evidence(test_session, run_id) == {"price_earning_ratio"}


@pytest.mark.asyncio
async def test_the_next_window_rewrites_only_the_dates_whose_rows_changed(
    test_session, stores, dataset
) -> None:
    first, _ = await deliver(
        test_session,
        stores,
        window({D1: {"2330": ratios(25.1)}, D2: {"2330": ratios(25.4)}}),
        days={D1: 1, D2: 1},
    )
    before = await _index(test_session)
    etags = {day: row.object_etag for day, row in before.items()}
    written = stores.writes()

    # The provider corrected D2 and published D3; D1 is the same as before.
    second, result = await deliver(
        test_session,
        stores,
        window(
            {D1: {"2330": ratios(25.1)}, D2: {"2330": ratios(26.0)}, D3: {"2330": ratios(26.3)}}
        ),
        days={D1: 1, D2: 1, D3: 1},
        fetched_at=FETCHED + timedelta(days=1),
        published_at=PUBLISHED + timedelta(days=1),
    )

    assert result.success_records == 1
    assert stores.writes()[len(written) :] == [_key(D2), _key(D3)]
    index = await _index(test_session)
    assert (index[D1].run_id, index[D1].object_etag) == (first, etags[D1])
    assert (index[D2].run_id, index[D2].rows_digest) != (first, before[D2].rows_digest)
    assert stores.rows(_key(D2))[0]["pe_ratio"] == 26.0
    assert index[D3].run_id == second
    # Each run is the delivery of its own data date only.
    assert await _evidence(test_session, first) == {"price_earning_ratio"}
    assert await _evidence(test_session, second) == {"price_earning_ratio"}


@pytest.mark.asyncio
async def test_the_same_rows_again_write_nothing_and_still_prove_the_delivery(
    test_session, stores, dataset
) -> None:
    rows = window({D1: {"2330": ratios(25.1)}, D2: {"2330": ratios(25.4)}})
    first, _ = await deliver(test_session, stores, rows, days={D1: 1, D2: 1})
    written = stores.writes()

    again, result = await deliver(
        test_session,
        stores,
        # A different file with the same values, as a producer on another release writes it.
        window({D2: {"2330": ratios(25.4)}, D1: {"2330": ratios(25.1)}}),
        days={D1: 1, D2: 1},
        fetched_at=FETCHED + timedelta(hours=1),
    )

    assert result.success_records == 1
    assert stores.writes() == written
    index = await _index(test_session)
    # Only the delivery's own data date takes the new run as its evidence.
    assert (index[D1].run_id, index[D2].run_id) == (first, again)
    assert index[D2].source_fetched_at == FETCHED + timedelta(hours=1)
    assert await _evidence(test_session, again) == {"price_earning_ratio"}


@pytest.mark.asyncio
async def test_a_date_published_without_rows_is_indexed_without_an_object(
    test_session, stores, dataset
) -> None:
    run_id, result = await deliver(
        test_session,
        stores,
        window({D1: {"2330": ratios(25.1)}}),
        days={D1: 1, D2: 0},
    )

    assert result.success_records == 1
    index = await _index(test_session)
    empty = index[D2]
    assert (empty.row_count, empty.object_layout, empty.object_key, empty.object_etag) == (
        0,
        None,
        None,
        None,
    )
    assert _key(D2) not in stores.canonical_objects()
    # The provider published the date; having no rows for it is still a delivery.
    assert await _evidence(test_session, run_id) == {"price_earning_ratio"}


@pytest.mark.asyncio
async def test_rows_that_disappear_leave_the_date_without_an_object(
    test_session, stores, dataset
) -> None:
    await deliver(test_session, stores, window({D2: {"2330": ratios(25.4)}}), days={D2: 1})

    await deliver(
        test_session,
        stores,
        window({D3: {"2330": ratios(26.3)}}),
        days={D2: 0, D3: 1},
        fetched_at=FETCHED + timedelta(days=1),
        published_at=PUBLISHED + timedelta(days=1),
    )

    index = await _index(test_session)
    assert (index[D2].row_count, index[D2].object_key) == (0, None)
    assert index[D3].row_count == 1


@pytest.mark.asyncio
async def test_an_older_publication_does_not_replace_a_newer_one(
    test_session, stores, dataset
) -> None:
    first, _ = await deliver(
        test_session, stores, window({D2: {"2330": ratios(25.4)}}), days={D2: 1}
    )
    written = stores.writes()

    late, result = await deliver(
        test_session,
        stores,
        window({D2: {"2330": ratios(24.0)}}),
        days={D2: 1},
        fetched_at=FETCHED - timedelta(hours=2),
        published_at=PUBLISHED - timedelta(hours=2),
    )

    assert (result.success_records, result.precedence_rejected_records) == (0, 1)
    assert stores.writes() == written
    index = await _index(test_session)
    assert index[D2].run_id == first
    assert stores.rows(_key(D2))[0]["pe_ratio"] == 25.4
    assert await _issues(test_session, late) == [("PANEL_TABLE_STALE", "warning", None)]
    run = await test_session.get(IngestionRun, late)
    assert run.status == "completed"
    assert await _evidence(test_session, late) == set()


def _without_column(rows: pa.Table) -> pa.Table:
    return rows.drop_columns(["pb_ratio"])


def _retyped(rows: pa.Table) -> pa.Table:
    index = rows.schema.get_field_index("pe_ratio")
    return rows.set_column(index, "pe_ratio", rows["pe_ratio"].cast(pa.float32()))


@pytest.mark.parametrize(
    ("values", "days", "change", "rule"),
    [
        ({D2: {"2330": ratios(25.4)}}, {D2: 1}, _without_column, "layout"),
        ({D2: {"2330": ratios(25.4)}}, {D2: 1}, _retyped, "layout"),
        ({D2: {"2330": ratios(25.4)}}, {D2: 2}, None, "row_count"),
        (
            {D1: {"2330": ratios(25.1)}, D2: {"2330": ratios(25.4), "1101": ratios(11.2)}},
            {D1: 2, D2: 1},
            None,
            "day_row_count",
        ),
        ({D1: {"2330": ratios(25.1)}, D2: {"2330": ratios(25.4)}}, {D2: 2}, None, "day_row_count"),
        ({D2: {"2330": ratios(float("nan"))}}, {D2: 1}, None, "not_finite"),
        ({D2: {"2330": ratios(float("inf"))}}, {D2: 1}, None, "not_finite"),
        ({D2: {"2330": {}}}, {D2: 1}, None, "row_without_values"),
        ({D2: {" ": ratios(25.4)}}, {D2: 1}, None, "empty_value"),
    ],
)
@pytest.mark.asyncio
async def test_a_window_that_breaks_a_rule_stores_nothing(
    test_session, stores, dataset, values, days, change, rule
) -> None:
    rows = window(values)
    if change is not None:
        rows = change(rows)

    run_id, result = await deliver(test_session, stores, rows, days=days)

    assert (result.success_records, result.failed_records) == (0, 1)
    assert await _index(test_session) == {}
    assert stores.canonical_objects() == {}
    assert await _issues(test_session, run_id) == [("PANEL_TABLE_REJECTED", "error", rule)]
    run = await test_session.get(IngestionRun, run_id)
    assert run.status == "completed_with_errors"
    assert await _evidence(test_session, run_id) == set()


@pytest.mark.asyncio
async def test_a_symbol_named_twice_on_a_date_rejects_the_window(
    test_session, stores, dataset
) -> None:
    rows = pa.concat_tables(
        [window({D2: {"2330": ratios(25.4)}}), window({D2: {"2330": ratios(25.5)}})]
    )

    run_id, result = await deliver(test_session, stores, rows, days={D2: 2})

    assert result.failed_records == 1
    assert await _issues(test_session, run_id) == [
        ("PANEL_TABLE_REJECTED", "error", "duplicate_symbol")
    ]


@pytest.mark.asyncio
async def test_a_bad_window_leaves_what_is_stored_untouched(test_session, stores, dataset) -> None:
    first, _ = await deliver(
        test_session, stores, window({D2: {"2330": ratios(25.4)}}), days={D2: 1}
    )
    written = stores.writes()

    await deliver(
        test_session,
        stores,
        window({D2: {"2330": ratios(float("nan"))}, D3: {"2330": ratios(26.3)}}),
        days={D2: 1, D3: 1},
        fetched_at=FETCHED + timedelta(days=1),
        published_at=PUBLISHED + timedelta(days=1),
    )

    # One bad date rejects the whole window, the good date included.
    assert stores.writes() == written
    index = await _index(test_session)
    assert set(index) == {D2} and index[D2].run_id == first


@pytest.mark.asyncio
async def test_a_rows_object_that_is_missing_or_altered_is_rejected(
    test_session, stores, dataset
) -> None:
    run_id, result = await deliver(
        test_session,
        stores,
        window({D2: {"2330": ratios(25.4)}}),
        days={D2: 1},
        rows_sha256="f" * 64,
    )

    assert result.failed_records == 1
    assert await _issues(test_session, run_id) == [("PANEL_TABLE_REJECTED", "error", "rows_object")]
    assert await _index(test_session) == {}

    run_id, result = await deliver(test_session, stores, b"not a parquet file", days={D2: 1})
    assert await _issues(test_session, run_id) == [("PANEL_TABLE_REJECTED", "error", "not_parquet")]


@pytest.mark.asyncio
async def test_rows_mapped_by_another_dictionary_are_not_stored(
    test_session, stores, dataset, monkeypatch
) -> None:
    # The dictionary changes between acceptance and normalization.
    document = copy.deepcopy(load_panel_dictionary().model_dump(mode="json"))
    changed = next(table for table in document["tables"] if table["table"] == "price_earning_ratio")
    changed["fields"][0]["unit"] = "ratio"
    monkeypatch.setattr(panel, "load_panel_dictionary", lambda: parse_panel_dictionary(document))

    run_id, result = await deliver(
        test_session, stores, window({D2: {"2330": ratios(25.4)}}), days={D2: 1}
    )

    assert result.failed_records == 1
    assert await _issues(test_session, run_id) == [("PANEL_TABLE_REJECTED", "error", "mapping")]
    assert await _index(test_session) == {}


@pytest.mark.asyncio
async def test_a_table_of_another_dataset_is_not_stored(test_session, stores, dataset) -> None:
    margin = load_panel_dictionary().table("margin_transactions")
    rows = window({D2: {"2330": {"margin_buy": 12, "note": "停止融券"}}}, table=margin)

    run_id, result = await deliver(test_session, stores, rows, days={D2: 1}, table=margin)

    assert result.failed_records == 1
    assert await _issues(test_session, run_id) == [("PANEL_TABLE_REJECTED", "error", "table")]


def test_a_date_digest_follows_the_values_not_the_file() -> None:
    one = store.read_window(
        parquet_bytes(window({D2: {"2330": ratios(25.4), "1101": ratios(11.2)}})),
        table=TABLE,
        days={D2: 2},
    )[D2]
    # The same rows in another order, written with other Parquet settings.
    sink = io.BytesIO()
    pq.write_table(
        window({D2: {"1101": ratios(11.2), "2330": ratios(25.4)}}),
        sink,
        compression="snappy",
        use_dictionary=False,
    )
    other = store.read_window(sink.getvalue(), table=TABLE, days={D2: 2})[D2]
    changed = store.read_window(
        parquet_bytes(window({D2: {"2330": ratios(25.4), "1101": ratios(11.3)}})),
        table=TABLE,
        days={D2: 2},
    )[D2]
    emptied = store.read_window(
        parquet_bytes(window({D2: {"2330": ratios(25.4), "1101": ratios(11.2, dividend=None)}})),
        table=TABLE,
        days={D2: 2},
    )[D2]

    assert store.rows_digest(one) == store.rows_digest(other)
    assert store.rows_digest(changed) != store.rows_digest(one)
    # A value that became empty is a change too.
    assert store.rows_digest(emptied) != store.rows_digest(one)


def test_integer_text_and_flag_columns_keep_their_types() -> None:
    margin = load_panel_dictionary().table("margin_transactions")
    rows = window(
        {D2: {"2330": {"margin_buy": 12, "note": "停止融券", "margin_utilization_pct": 3.5}}},
        table=margin,
    )

    stored = store.read_window(parquet_bytes(rows), table=margin, days={D2: 1})[D2]

    assert stored.schema.equals(store.row_schema(margin))
    row = stored.to_pylist()[0]
    assert (row["margin_buy"], row["note"], row["margin_sell"]) == (12, "停止融券", None)


@pytest.mark.asyncio
async def test_an_accepted_delivery_is_stored_by_the_queue_from_its_reference(
    owned_client: AsyncClient, test_session, test_engine, stores, dataset
) -> None:
    _, api_key = await create_source_client(
        test_session,
        name="panel-source-client",
        owner="tests",
        source_name="finlab",
        allowed_datasets=[DATASET],
        rate_limit_requests=100,
        rate_limit_window=60,
        commit=False,
    )
    await test_session.commit()
    body = parquet_bytes(window({D1: {"2330": ratios(25.1)}, D2: {"2330": ratios(25.4)}}))
    digest = hashlib.sha256(body).hexdigest()
    key = f"finlab/{DATASET}/0123456789abcdef/{digest}.rows.parquet"
    stores.r2.objects[(RAW_BUCKET, key)] = body
    request = {
        "dataset_key": DATASET,
        "schema_id": "panel_table",
        "schema_version": 1,
        "source": "finlab",
        "request_key": f"finlab:{DATASET}:price_earning_ratio:{D2}",
        "idempotency_key": f"finlab:{DATASET}:price_earning_ratio:{D2}:{digest[:16]}",
        "fetched_at": FETCHED.isoformat(),
        "payload": {
            "batch": {
                "data_date": D2.isoformat(),
                "delivery_mode": "incremental",
                "declared_record_count": 1,
                "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/original/{digest}.json",
                "source_raw_sha256": "b" * 64,
            },
            "data": [
                {
                    "symbol": "price_earning_ratio",
                    "trade_date": D2.isoformat(),
                    "mapping_sha256": TABLE.mapping_sha256(),
                    "days": [
                        {"data_date": D1.isoformat(), "row_count": 1},
                        {"data_date": D2.isoformat(), "row_count": 1},
                    ],
                    "row_count": 2,
                    "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/{key}",
                    "rows_sha256": digest,
                    "rows_bytes": len(body),
                    "rows_format": "parquet",
                    "source_published_at": PUBLISHED.isoformat(),
                }
            ],
        },
    }

    response = await owned_client.post(
        "/api/v1/source/ingest", headers={get_settings().API_KEY_HEADER: api_key}, json=request
    )

    assert response.status_code == 202, response.text
    run_id = UUID(response.json()["run_id"])
    delivery_id = await test_session.scalar(
        select(NormalizationJob.delivery_id).where(NormalizationJob.run_id == run_id)
    )
    await execute_normalization(
        run_id,
        delivery_id,
        database_url=test_engine.url.render_as_string(hide_password=False),
    )
    index = await _index(test_session)
    assert {day: row.row_count for day, row in index.items()} == {D1: 1, D2: 1}
    assert (index[D2].source, index[D2].source_fetched_at) == ("finlab", FETCHED)
    assert index[D2].source_raw_sha256 == "b" * 64
    run = await test_session.get(IngestionRun, run_id)
    assert (run.status, run.failure_code, run.success_records) == ("completed", None, 1)
    assert await _evidence(test_session, run_id) == {"price_earning_ratio"}


@pytest.fixture
async def seeded(test_session) -> None:
    """The dataset as seed declares it: a plan needs its full-market governance."""
    await seed_datasets(test_session)
    await test_session.commit()


async def _plans(test_session, days: list[date]) -> dict[date, tuple[UUID, UUID]]:
    """Each date's daily plan holding the table, as frozen before its delivery."""
    release = await _publish(
        test_session,
        UniverseSubmitRequest(
            version=1,
            dataset_key=DATASET,
            provider="finlab",
            effective_date=min(days),
            observed_at=utc_now(),
            source_timezone="Asia/Taipei",
            evidence=[EVIDENCE],
            members=[
                {
                    "symbol": TABLE.table,
                    "provider_symbol": TABLE.table,
                    "exchange": "TW",
                    "currency": "TWD",
                    "asset_class": "equity",
                }
            ],
        ),
        first=True,
    )
    plans: dict[date, tuple[UUID, UUID]] = {}
    for day in days:
        plan = DailyDeliveryPlan(
            plan_id=uuid7(),
            dataset_key=DATASET,
            provider="finlab",
            trade_date=day,
            release_id=release.release_id,
            execution_profile="full_market",
            activation_cutoff=day,
            deadline_at=datetime.combine(day, datetime.min.time(), timezone.utc)
            + timedelta(days=1),
            member_sha256="a" * 64,
            expected_count=1,
        )
        test_session.add(plan)
        await test_session.flush()
        part = DailyDeliveryPart(
            part_id=uuid7(),
            plan_id=plan.plan_id,
            part_number=1,
            work_item_id="fp1:" + uuid7().hex,
            member_sha256="a" * 64,
            expected_count=1,
        )
        test_session.add(part)
        await test_session.flush()
        test_session.add(
            DailyDeliveryMember(
                member_id=uuid7(),
                plan_id=plan.plan_id,
                part_id=part.part_id,
                member_key=TABLE.table,
                symbol=TABLE.table,
                provider_symbol=TABLE.table,
                mapping_status="mapped",
            )
        )
        await refresh_plan_summary(test_session, plan.plan_id)
        plans[day] = (plan.plan_id, part.part_id)
    await test_session.commit()
    return plans


async def _block(test_session, plan_id: UUID) -> None:
    """The date's own delivery failed: the Fetcher reported the table blocked."""
    member = await test_session.scalar(
        select(DailyDeliveryMember).where(DailyDeliveryMember.plan_id == plan_id)
    )
    member.outcome, member.outcome_reason, member.outcome_at = "blocked", "source_error", FETCHED
    await refresh_plan_summary(test_session, plan_id)
    await test_session.commit()


async def _counts(test_session, plan_id: UUID) -> tuple[int, int, int]:
    """The stored (data, missing, blocked) counts, which must equal a fresh classification."""
    summary = await test_session.get(DailyDeliveryPlanSummary, plan_id, populate_existing=True)
    stored = (summary.data_count, summary.missing_count, summary.blocked_count)
    fresh = await reconcile_plan(test_session, await test_session.get(DailyDeliveryPlan, plan_id))
    assert (fresh.data, fresh.missing, fresh.blocked) == stored
    return stored


@pytest.mark.asyncio
async def test_a_later_window_that_stores_a_failed_date_counts_in_that_dates_plan(
    test_session, stores, seeded
) -> None:
    plans = await _plans(test_session, [D2, D3])
    await _block(test_session, plans[D2][0])
    assert await _counts(test_session, plans[D2][0]) == (0, 0, 1)

    # The next delivery's window still covers D2 and stores it.
    run_id, result = await deliver(
        test_session,
        stores,
        window({D2: {"2330": ratios(25.4)}, D3: {"2330": ratios(26.3)}}),
        days={D2: 1, D3: 1},
        part_id=plans[D3][1],
    )

    assert result.success_records == 1
    assert (await _index(test_session))[D2].run_id == run_id
    assert await _counts(test_session, plans[D3][0]) == (1, 0, 0)
    assert await _counts(test_session, plans[D2][0]) == (1, 0, 0)
    # The run is still the delivery of its own data date only.
    assert await _evidence(test_session, run_id) == {"price_earning_ratio"}


@pytest.mark.asyncio
async def test_a_date_no_delivery_stored_stays_missing_in_its_plan(
    test_session, stores, seeded
) -> None:
    plans = await _plans(test_session, [D1, D3])

    # FinLab has no D1 in the window any more: nothing stores it.
    await deliver(
        test_session,
        stores,
        window({D2: {"2330": ratios(25.4)}, D3: {"2330": ratios(26.3)}}),
        days={D2: 1, D3: 1},
        part_id=plans[D3][1],
    )

    assert await _counts(test_session, plans[D3][0]) == (1, 0, 0)
    assert await _counts(test_session, plans[D1][0]) == (0, 1, 0)


@pytest.mark.asyncio
async def test_a_rejected_window_repairs_no_earlier_plan(test_session, stores, seeded) -> None:
    plans = await _plans(test_session, [D2, D3])

    _, result = await deliver(
        test_session,
        stores,
        window({D2: {"2330": ratios(25.4)}, D3: {"2330": ratios(26.3)}}),
        days={D2: 1, D3: 2},
        part_id=plans[D3][1],
    )

    assert result.failed_records == 1
    assert await _index(test_session) == {}
    assert await _counts(test_session, plans[D2][0]) == (0, 1, 0)
