"""``intraday_partition.v2``: one symbol's month of history, written straight into the month object."""

from __future__ import annotations

import hashlib
import io
from datetime import date, datetime, timedelta
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from httpx import AsyncClient
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import get_settings
from app.models.canonical import IntradayPartition
from app.models.raw import RawMarketPayload
from app.models.registry import (
    DatasetRegistry,
    DeliveryMemberEvidence,
    DQIssue,
    IngestionRun,
    NormalizationJob,
)
from app.schemas.ingress import IntradayMonthIngressRequest, month_end
from app.services import ingestion as ingestion_module
from app.services import intraday_partitions as store
from app.services.ingestion import IngestionService
from app.services.ingress_contracts import get_contract_json_schema, validate_ingress_request
from app.services.normalization_queue import execute_normalization
from app.services.normalize import intraday
from app.services.normalize.intraday import IntradayMonthContractNormalizer
from app.services.source_clients import create_source_client
from tests.intraday_support import (
    ACCOUNT,
    DATASETS,
    FETCHED,
    RAW_BUCKET,
    Stores,
    bars,
    dataset_config,
    market_open,
    parquet_bytes,
    ticks,
)
from tests.test_intraday_partition_normalize import deliver

JULY = (date(2026, 7, 20), date(2026, 7, 21), date(2026, 7, 22))
MONTH_KEY = "intraday/v1/tw_equity_bar_1m/symbol=2330/year=2026/month=07/part.parquet"
MANIFEST_DIGEST = "d" * 64
MANIFEST_REF = f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/manifest/{MANIFEST_DIGEST}.json"


def _month_config(kind: str) -> dict:
    return {**dataset_config(kind), "accepted_schema_versions": [1, 2]}


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(intraday, "canonical_publisher", lambda: stores.canonical)
    return stores


@pytest.fixture
async def datasets(test_session) -> None:
    for kind, key in DATASETS.items():
        test_session.add(
            DatasetRegistry(
                dataset_key=key,
                name=key,
                asset_class="equity",
                market="TW",
                frequency="minute",
                is_active=True,
                config=_month_config(kind),
            )
        )
    await test_session.commit()


def stage_day(stores: Stores, table: pa.Table | bytes, *, kind: str = "bar_1m", day=None) -> dict:
    """Put one day's rows object in the raw bucket like a producer and describe it."""
    body = table if isinstance(table, bytes) else parquet_bytes(table)
    digest = hashlib.sha256(body).hexdigest()
    key = f"finlab/{DATASETS[kind]}/0123456789abcdef/{digest}.rows.parquet"
    stores.r2.objects[(RAW_BUCKET, key)] = body
    trade_date = day if day is not None else table["trade_date"][0].as_py()
    return {
        "trade_date": trade_date.isoformat(),
        "row_count": 1 if isinstance(table, bytes) else table.num_rows,
        "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/{key}",
        "rows_sha256": digest,
        "rows_bytes": len(body),
        "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/original/{digest}.parquet",
        "source_raw_sha256": hashlib.sha256(digest.encode()).hexdigest(),
    }


def month_payload(
    days: list[dict], *, kind: str = "bar_1m", symbol: str = "2330", year=2026, month=7
) -> dict:
    first = date(year, month, 1)
    last = month_end(first)
    return {
        "batch": {
            "data_date": last.isoformat(),
            "delivery_mode": "backfill",
            "declared_record_count": 1,
            "coverage_start_date": first.isoformat(),
            "coverage_end_date": last.isoformat(),
            "source_raw_ref": MANIFEST_REF,
            "source_raw_sha256": MANIFEST_DIGEST,
        },
        "data": [
            {
                "symbol": symbol,
                "source_symbol": symbol,
                "record_kind": kind,
                "days": days,
                "rows_format": "parquet",
                "price_adjustment": "none",
                "volume_unit": "lot",
            }
        ],
    }


async def deliver_month(
    test_session,
    stores: Stores,
    days: list[dict],
    *,
    kind: str = "bar_1m",
    fetched_at: datetime = FETCHED,
):
    payload = month_payload(days, kind=kind)
    run = await IngestionService(test_session).create_ingestion_run(
        DATASETS[kind],
        source="finlab",
        raw_records=1,
        schema_id="intraday_partition",
        schema_version=2,
        batch_data_date=date.fromisoformat(payload["batch"]["data_date"]),
        delivery_mode="backfill",
    )
    await test_session.commit()
    run_id = run.run_id
    normalizer = IntradayMonthContractNormalizer(
        test_session,
        {**_month_config(kind), "_ingest_source": "finlab", "_ingest_fetched_at": fetched_at},
    )
    result = await normalizer.process(payload, run_id)
    return run_id, result


async def _index(test_session, kind: str = "bar_1m") -> list[IntradayPartition]:
    test_session.expire_all()
    return list(
        await test_session.scalars(
            select(IntradayPartition)
            .where(IntradayPartition.dataset_key == DATASETS[kind])
            .order_by(IntradayPartition.symbol, IntradayPartition.trade_date)
        )
    )


def _row_group_dates(stores: Stores, key: str) -> list[tuple[date, date]]:
    metadata = pq.ParquetFile(io.BytesIO(stores.canonical_objects()[key])).metadata
    column = metadata.schema.names.index("trade_date")
    return [
        (stats.min, stats.max)
        for stats in (
            metadata.row_group(index).column(column).statistics
            for index in range(metadata.num_row_groups)
        )
    ]


@pytest.mark.asyncio
async def test_a_month_is_written_straight_into_one_month_object(
    test_session, stores, datasets
) -> None:
    days = [stage_day(stores, bars(day=day, minutes=(2, 0, 1))) for day in JULY]

    run_id, result = await deliver_month(test_session, stores, days)

    assert (result.success_records, result.failed_records) == (1, 0)
    rows = await _index(test_session)
    assert [(row.trade_date, row.row_count) for row in rows] == [(day, 3) for day in JULY]
    assert {(row.object_layout, row.object_key, row.run_id) for row in rows} == {
        ("month", MONTH_KEY, run_id)
    }
    assert {row.object_etag for row in rows} == {stores.canonical.version(MONTH_KEY)}
    assert [row.source_rows_sha256 for row in rows] == [day["rows_sha256"] for day in days]
    assert [row.source_raw_sha256 for row in rows] == [day["source_raw_sha256"] for day in days]
    # One write, no day objects and nothing left for the month merge to do.
    assert stores.writes() == [MONTH_KEY]
    stored = stores.rows(MONTH_KEY)
    assert [item["bar_start_time"] for item in stored] == [
        market_open(day, minute) for day in JULY for minute in (0, 1, 2)
    ]
    assert _row_group_dates(stores, MONTH_KEY) == [(day, day) for day in JULY]
    assert pq.read_schema(io.BytesIO(stores.canonical_objects()[MONTH_KEY])).equals(
        store.row_schema("bar_1m")
    )
    run = await test_session.get(IngestionRun, run_id)
    assert (run.status, run.success_records) == ("completed", 1)
    evidence = await test_session.scalars(
        select(DeliveryMemberEvidence.member_key).where(DeliveryMemberEvidence.run_id == run_id)
    )
    assert set(evidence) == {"2330"}


@pytest.mark.asyncio
async def test_a_month_of_ticks_keeps_the_sequence_order(test_session, stores, datasets) -> None:
    days = [stage_day(stores, ticks(day=day, sequences=(3, 1, 2, 0)), kind="tick") for day in JULY]

    _, result = await deliver_month(test_session, stores, days, kind="tick")

    assert result.success_records == 1
    key = MONTH_KEY.replace("tw_equity_bar_1m", "tw_equity_tick")
    assert [(item["trade_date"], item["sequence"]) for item in stores.rows(key)] == [
        (day, sequence) for day in JULY for sequence in range(4)
    ]


@pytest.mark.asyncio
async def test_a_month_joins_the_days_already_stored_and_removes_their_day_objects(
    test_session, stores, datasets
) -> None:
    # 07-20 is already in the month object, 07-21 still in its own day object.
    await deliver(test_session, stores, bars(day=JULY[0]), day=JULY[0])
    superseded = await store.merge_month(
        test_session,
        stores.canonical,
        dataset_key="tw_equity_bar_1m",
        symbol="2330",
        year=2026,
        month=7,
        kind="bar_1m",
    )
    await test_session.commit()
    store.delete_superseded(stores.canonical, superseded)
    await deliver(test_session, stores, bars(day=JULY[1], minutes=(5,)), day=JULY[1])
    day_object = store.day_key("tw_equity_bar_1m", "2330", JULY[1])
    assert day_object in stores.canonical_objects()

    july_23 = date(2026, 7, 23)
    run_id, result = await deliver_month(
        test_session,
        stores,
        [stage_day(stores, bars(day=day)) for day in (JULY[2], july_23)],
    )

    assert result.success_records == 1
    rows = await _index(test_session)
    assert [(row.trade_date, row.row_count) for row in rows] == [
        (JULY[0], 3),
        (JULY[1], 1),
        (JULY[2], 3),
        (july_23, 3),
    ]
    assert {(row.object_layout, row.object_key) for row in rows} == {("month", MONTH_KEY)}
    assert [row.run_id == run_id for row in rows] == [False, False, True, True]
    assert _row_group_dates(stores, MONTH_KEY) == [(day, day) for day in (*JULY, july_23)]
    # The day object was deleted once the index stopped naming it.
    assert list(stores.canonical_objects()) == [MONTH_KEY]


@pytest.mark.asyncio
async def test_the_same_month_again_writes_nothing_and_still_proves_its_delivery(
    test_session, stores, datasets
) -> None:
    days = [stage_day(stores, bars(day=day)) for day in JULY]
    await deliver_month(test_session, stores, days)
    writes = stores.writes()

    run_id, result = await deliver_month(
        test_session, stores, days, fetched_at=FETCHED + timedelta(hours=1)
    )

    assert result.success_records == 1 and stores.writes() == writes
    rows = await _index(test_session)
    assert {row.run_id for row in rows} == {run_id}
    assert {row.source_fetched_at for row in rows} == {FETCHED + timedelta(hours=1)}


@pytest.mark.asyncio
async def test_an_older_fetch_never_replaces_a_newer_day_but_its_other_days_are_written(
    test_session, stores, datasets
) -> None:
    later = FETCHED + timedelta(hours=1)
    await deliver(
        test_session, stores, bars(day=JULY[0], minutes=(9,)), day=JULY[0], fetched_at=later
    )

    run_id, result = await deliver_month(
        test_session, stores, [stage_day(stores, bars(day=day)) for day in JULY[:2]]
    )

    assert (result.success_records, result.failed_records) == (1, 0)
    rows = await _index(test_session)
    assert [(row.trade_date, row.row_count, row.source_fetched_at) for row in rows] == [
        (JULY[0], 1, later),
        (JULY[1], 3, FETCHED),
    ]
    assert [item["bar_start_time"] for item in stores.rows(MONTH_KEY)][0] == market_open(JULY[0], 9)
    issues = list(await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id)))
    assert [(issue.issue_type, issue.severity) for issue in issues] == [
        ("INTRADAY_PARTITION_STALE", "warning")
    ]


@pytest.mark.asyncio
async def test_a_month_whose_every_day_is_older_is_not_a_write(
    test_session, stores, datasets
) -> None:
    later = FETCHED + timedelta(hours=1)
    await deliver(
        test_session, stores, bars(day=JULY[0], minutes=(9,)), day=JULY[0], fetched_at=later
    )
    writes = stores.writes()

    _, result = await deliver_month(test_session, stores, [stage_day(stores, bars(day=JULY[0]))])

    assert (result.success_records, result.precedence_rejected_records) == (0, 1)
    assert stores.writes() == writes


@pytest.mark.asyncio
async def test_one_bad_day_rejects_the_whole_month_and_keeps_what_was_stored(
    test_session, stores, datasets
) -> None:
    await deliver(test_session, stores, bars(day=JULY[0]), day=JULY[0])
    before = dict(stores.canonical_objects())
    broken = bars(day=JULY[1], high=[90.0, 90.0, 90.0])

    run_id, result = await deliver_month(
        test_session,
        stores,
        [stage_day(stores, bars(day=JULY[0], minutes=(7,))), stage_day(stores, broken)],
    )

    assert (result.success_records, result.failed_records) == (0, 1)
    assert stores.canonical_objects() == before
    rows = await _index(test_session)
    assert [(row.trade_date, row.object_layout, row.row_count) for row in rows] == [
        (JULY[0], "day", 3)
    ]
    run = await test_session.get(IngestionRun, run_id)
    assert run.status == "completed_with_errors"
    (issue,) = await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))
    assert issue.issue_type == "INTRADAY_PARTITION_REJECTED"
    assert (issue.raw_data["rule"], issue.raw_data["trade_date"]) == (
        "ohlc_bounds",
        JULY[1].isoformat(),
    )


@pytest.mark.asyncio
async def test_a_missing_or_altered_rows_object_rejects_the_month(
    test_session, stores, datasets
) -> None:
    missing = stage_day(stores, bars(day=JULY[1]))
    del stores.r2.objects[(RAW_BUCKET, missing["rows_ref"].split(f"{RAW_BUCKET}/", 1)[1])]
    altered = stage_day(stores, bars(day=JULY[2]))
    altered["rows_sha256"] = "e" * 64

    for day in (missing, altered):
        run_id, result = await deliver_month(test_session, stores, [day])
        assert result.failed_records == 1
        (issue,) = await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))
        assert issue.raw_data["rule"] == "rows_object"
    assert stores.canonical_objects() == {} and await _index(test_session) == []


@pytest.mark.asyncio
async def test_a_day_of_another_month_or_symbol_inside_its_object_is_rejected(
    test_session, stores, datasets
) -> None:
    # The description says 07-21, the rows object holds 07-22.
    wrong_date = stage_day(stores, bars(day=JULY[2]), day=JULY[1])
    wrong_symbol = stage_day(stores, bars(symbol="0050", day=JULY[0]))

    rules = []
    for day in (wrong_date, wrong_symbol):
        run_id, _ = await deliver_month(test_session, stores, [day])
        (issue,) = await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))
        rules.append(issue.raw_data["rule"])

    assert rules == ["other_trade_date", "other_symbol"]
    assert stores.canonical_objects() == {}


# --- contract -----------------------------------------------------------------------------


def _request(**month) -> dict:
    day = {
        "trade_date": "2026-07-21",
        "row_count": 266,
        "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/rows/{'c' * 64}.parquet",
        "rows_sha256": "c" * 64,
        "rows_bytes": 14_302,
        "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/original/{'b' * 64}.parquet",
        "source_raw_sha256": "b" * 64,
    }
    payload = month_payload([day, {**day, "trade_date": "2026-07-22"}])
    payload["data"][0].update(month)
    return {
        "dataset_key": "tw_equity_bar_1m",
        "schema_id": "intraday_partition",
        "schema_version": 2,
        "source": "finlab",
        "request_key": "finlab:tw_equity_bar_1m:2330:2026-07",
        "idempotency_key": "finlab:tw_equity_bar_1m:2330:2026-07:cccccccc",
        "fetched_at": "2026-12-04T12:00:00Z",
        "payload": payload,
    }


def _changed(path: str, value) -> dict:
    request = _request()
    target = request
    *parents, leaf = path.split(".")
    for name in parents:
        target = target[int(name)] if name.isdigit() else target[name]
    if value is ...:
        del target[leaf]
    else:
        target[leaf] = value
    return request


def _published_schema_errors(request: dict) -> list:
    validator = Draft202012Validator(
        get_contract_json_schema("intraday_partition", 2), format_checker=FormatChecker()
    )
    return list(validator.iter_errors(request))


def test_a_month_is_described_day_by_day_and_carries_no_rows() -> None:
    request = validate_ingress_request(_request())

    assert isinstance(request, IntradayMonthIngressRequest)
    (month,) = request.payload.data
    assert [day.trade_date for day in month.days] == [date(2026, 7, 21), date(2026, 7, 22)]
    assert request.payload.batch.data_date == date(2026, 7, 31)
    assert _published_schema_errors(_request()) == []


@pytest.mark.parametrize(
    ("path", "value"),
    [
        # Always a backfill of one record, with the month's evidence.
        ("payload.batch.delivery_mode", "incremental"),
        ("payload.batch.declared_record_count", 2),
        ("payload.batch.source_raw_ref", ...),
        ("payload.batch.coverage_start_date", ...),
        ("payload.batch.sequence", 1),
        ("payload.data.0.days", []),
        ("payload.data.0.record_kind", "bar_60m"),
        ("payload.data.0.volume_unit", "share"),
        ("payload.data.0.symbol", "2330/../0050"),
        ("payload.data.0.days.0.rows_bytes", 16 * 1024 * 1024 + 1),
        ("payload.data.0.days.0.rows_ref", "https://example.com/rows.parquet"),
        ("payload.data.0.days.0.source_raw_sha256", ...),
        ("payload.data.0.days.0.row_count", 0),
    ],
)
def test_the_model_and_the_published_schema_refuse_the_same_shapes(path, value) -> None:
    request = _changed(path, value)

    with pytest.raises(ValidationError):
        validate_ingress_request(request)
    assert _published_schema_errors(request)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"coverage_start_date": "2026-07-02"}, "one calendar month"),
        (
            {
                "coverage_start_date": "2026-07-01",
                "coverage_end_date": "2026-08-31",
                "data_date": "2026-08-31",
            },
            "one calendar month",
        ),
        ({"data_date": "2026-07-30"}, "data_date must equal coverage_end_date"),
    ],
)
def test_the_coverage_is_exactly_one_calendar_month(change, message) -> None:
    request = _request()
    request["payload"]["batch"].update(change)

    with pytest.raises(ValidationError, match=message):
        validate_ingress_request(request)


@pytest.mark.parametrize(
    ("dates", "message"),
    [
        (["2026-07-22", "2026-07-21"], "trade_date order"),
        (["2026-07-21", "2026-07-21"], "trade_date order"),
        (["2026-07-21", "2026-08-03"], "inside the covered month"),
        (["2026-06-30", "2026-07-21"], "inside the covered month"),
    ],
)
def test_days_are_ordered_unique_and_inside_the_month(dates, message) -> None:
    request = _request()
    for day, value in zip(request["payload"]["data"][0]["days"], dates, strict=True):
        day["trade_date"] = value

    with pytest.raises(ValidationError, match=message):
        validate_ingress_request(request)


def test_a_bar_day_cannot_hold_more_minutes_than_a_day_has() -> None:
    request = _request()
    request["payload"]["data"][0]["days"][1]["row_count"] = 1441

    with pytest.raises(ValidationError, match="minutes in a day"):
        validate_ingress_request(request)
    tick = _request(record_kind="tick")
    tick["payload"]["data"][0]["days"][1]["row_count"] = 109_452
    assert validate_ingress_request(tick).payload.data[0].days[1].row_count == 109_452


def test_the_published_contract_lists_the_month_rules_and_keeps_v1_unchanged() -> None:
    month = get_contract_json_schema("intraday_partition", 2)
    rules = {rule["id"] for rule in month["x-findb-semantic-rules"]}
    assert {
        "month.single_calendar_month",
        "month.days.order",
        "month.bar_1m.row_count_bound",
        "month.rows.layout",
        "partition.record_kind.dataset_declared",
        "batch.backfill.data_date_equals_coverage_end",
    } <= rules
    assert "partition.single_trading_day" not in rules
    assert (
        month["x-findb-row-layouts"]
        == get_contract_json_schema("intraday_partition", 1)["x-findb-row-layouts"]
    )
    day_rules = {
        rule["id"]
        for rule in get_contract_json_schema("intraday_partition", 1)["x-findb-semantic-rules"]
    }
    assert not [rule for rule in day_rules if rule.startswith("month.")]


# --- Source and queue ----------------------------------------------------------------------


async def _seed(test_session, versions: list[int]) -> dict:
    test_session.add(
        DatasetRegistry(
            dataset_key="tw_equity_bar_1m",
            name="TW Equity 1-minute bars",
            asset_class="equity",
            market="TW",
            frequency="minute",
            is_active=True,
            config={**dataset_config("bar_1m"), "accepted_schema_versions": versions},
        )
    )
    _, api_key = await create_source_client(
        test_session,
        name="intraday-month-client",
        owner="tests",
        source_name="finlab",
        allowed_datasets=["tw_equity_bar_1m"],
        rate_limit_requests=100,
        rate_limit_window=60,
        commit=False,
    )
    await test_session.commit()
    return {get_settings().API_KEY_HEADER: api_key}


@pytest.mark.asyncio
async def test_a_dataset_that_accepts_only_days_refuses_a_month(
    owned_client: AsyncClient, test_session
) -> None:
    headers = await _seed(test_session, [1])

    response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=_request())

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INGRESS_SCHEMA_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_a_month_is_never_admitted_as_a_daily_delivery(
    owned_client: AsyncClient, test_session
) -> None:
    headers = await _seed(test_session, [1, 2])

    response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=_request())

    assert response.status_code == 409
    assert await test_session.scalar(select(func.count()).select_from(RawMarketPayload)) == 0


@pytest.mark.asyncio
async def test_an_admitted_month_is_stored_by_the_queue_and_its_day_objects_removed(
    owned_client: AsyncClient,
    test_session,
    test_engine,
    monkeypatch,
) -> None:
    headers = await _seed(test_session, [1, 2])
    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(intraday, "canonical_publisher", lambda: stores.canonical)

    # The month backfill brings its own admission; here every request is admitted.
    async def admitted(db, request, dataset):
        return None

    monkeypatch.setattr(ingestion_module, "validate_ingest_part", admitted)
    # A day of the month is already stored in its own object.
    await deliver(test_session, stores, bars(day=JULY[0], minutes=(4,)), day=JULY[0])
    day_object = store.day_key("tw_equity_bar_1m", "2330", JULY[0])
    request = _request()
    request["payload"] = month_payload([stage_day(stores, bars(day=day)) for day in JULY[1:]])

    response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)

    assert response.status_code == 202, response.text
    run = await test_session.get(IngestionRun, UUID(response.json()["run_id"]))
    assert (run.schema_version, run.raw_records, run.delivery_mode) == (2, 1, "backfill")
    assert day_object in stores.canonical_objects()
    run_id = run.run_id
    job = await test_session.scalar(
        select(NormalizationJob).where(NormalizationJob.run_id == run_id)
    )
    await execute_normalization(
        run_id,
        job.delivery_id,
        database_url=test_engine.url.render_as_string(hide_password=False),
    )

    test_session.expire_all()
    run = await test_session.get(IngestionRun, run_id)
    assert (run.status, run.success_records) == ("completed", 1)
    rows = await _index(test_session)
    assert [(row.trade_date, row.object_layout) for row in rows] == [(day, "month") for day in JULY]
    assert list(stores.canonical_objects()) == [MONTH_KEY]
    assert stores.rows(MONTH_KEY)[0]["bar_start_time"] == market_open(JULY[0], 4)
