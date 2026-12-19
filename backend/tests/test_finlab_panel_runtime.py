"""The Fetcher's daily loop delivers FinLab panel tables through the real Source to Serve.

Only FinLab's own answers (its public publication index and what the supervised
worker returns for a table: FinLab's files and their rows in the layout the
Fetcher asked for) and the R2 service are replaced: the Fetcher's runtime, adapter
and raw store, the Source API, the queue's normalizer, the plan's counting and the
Serve read are the real ones, on the dataset exactly as seed declares it.  The
worker's own column mapping is covered by the Fetcher's tests.
"""

import asyncio
import importlib.metadata
import io
import json
import sqlite3
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pyarrow as pa
import pyarrow.feather as feather
import pyarrow.parquet as pq
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.canonical import CalendarYearRevision, PanelPartition
from app.models.provider_work import ProviderWorkAttempt
from app.models.raw import RawMarketPayload
from app.models.registry import (
    DailyDeliveryMember,
    DatasetRegistry,
    IngestionRun,
    SchedulerControl,
    SchedulerDataset,
)
from app.panel_dictionary import load_panel_dictionary
from app.schemas.full_market import (
    DeliveryPlanCreateRequest,
    UniversePublishRequest,
    UniverseSubmitRequest,
)
from app.services import serve_intraday, serve_panels
from app.services.api_keys import create_api_key
from app.services.full_market import create_plan, get_plan, publish_universe, submit_universe
from app.services.normalize import panel
from app.services.source_clients import PROVIDER_DATASET_SCOPE, create_source_client
from app.utils import utc_now
from scripts.seed_data import DATASETS
from tests.full_market_fixtures import historical_admission
from tests.intraday_support import ACCOUNT, DAY, RAW_BUCKET, Stores
from tests.test_canonical_ingest_api import _execute_run
from tests.test_full_market import EVIDENCE, _calendar, _dataset
from tests.test_panel_table_contract import _request as panel_request

DATASET = "tw_market_panel_early"
EARLIER = DAY - timedelta(days=1)
# FinLab's labels of the ratio table: code and name.
LABELS = {"2330": "2330 台積電", "0050": "0050 元大台灣50"}
PUBLISHED = datetime(2026, 7, 21, 12, 5, tzinfo=timezone.utc)


ARROW_TYPES = {
    "string": pa.string(),
    "date32[day]": pa.date32(),
    "double": pa.float64(),
    "int64": pa.int64(),
}


def finlab_file(labels: dict[str, str], values: dict[date, float]) -> bytes:
    """One key's differential as FinLab serves it: a ``date`` column, one column per label."""
    table = pa.table(
        {
            "date": pa.array(list(values), type=pa.date32()),
            labels["2330"]: list(values.values()),
            labels["0050"]: [value + 1 for value in values.values()],
        }
    )
    sink = io.BytesIO()
    feather.write_feather(table, sink)
    return sink.getvalue()


def worker_rows(payload: dict, labels: dict[str, str], values: dict[str, dict[date, float]]):
    """The rows object the worker maps those files to, in the layout it was asked for."""
    keys = sorted((day, code) for day in (EARLIER, DAY) for code in labels)
    kinds = dict(payload["columns"])
    data: dict[str, list] = {
        "data_date": [day for day, _ in keys],
        "symbol": [code for _, code in keys],
        "source_label": [labels[code] for _, code in keys],
    }
    for field in payload["fields"]:
        cast = int if kinds[field["field"]] == "int64" else float
        data[field["field"]] = [
            cast(values[field["source_key"]][day] + (code == "0050")) for day, code in keys
        ]
    table = pa.table(
        data, schema=pa.schema([(name, ARROW_TYPES[kind]) for name, kind in payload["columns"]])
    )
    sink = io.BytesIO()
    pq.write_table(table, sink, compression="zstd")
    return sink.getvalue()


async def _panel_plan(db, dataset, day: date, symbols: dict[str, str]):
    """Publish the table-to-provider mapping and freeze it in a daily plan."""
    await _calendar(db, "TW", [day])
    release = await submit_universe(
        db,
        UniverseSubmitRequest(
            version=1,
            dataset_key=dataset.dataset_key,
            provider="finlab",
            effective_date=day,
            observed_at=utc_now(),
            source_timezone="Asia/Taipei",
            evidence=[EVIDENCE],
            members=[
                {
                    "symbol": symbol,
                    "provider_symbol": provider_symbol,
                    "exchange": "TW",
                    "currency": "TWD",
                    "asset_class": "equity",
                }
                for symbol, provider_symbol in symbols.items()
            ],
        ),
        allowed_datasets=[dataset.dataset_key],
    )
    await publish_universe(
        db,
        release.release_id,
        UniversePublishRequest(
            evidence_note="Verified official first baseline.", first_baseline_approved=True
        ),
        actor="test-owner",
    )
    await db.commit()
    revision = await db.scalar(
        select(CalendarYearRevision).where(CalendarYearRevision.market == "TW")
    )
    await historical_admission(db, dataset, release, day, revision.id)
    return await create_plan(
        db,
        DeliveryPlanCreateRequest(
            version=1,
            dataset_key=dataset.dataset_key,
            provider="finlab",
            trade_date=day,
            release_id=release.release_id,
        ),
        allowed_datasets=[dataset.dataset_key],
    )


@pytest.mark.parametrize(
    ("provider_symbol", "source_symbol", "expected"),
    [
        ("margin_transactions", None, 202),
        ("other_table", None, 409),
        ("other_table", "other_table", 202),
        ("margin_transactions", "other_table", 409),
    ],
)
async def test_panel_ingest_checks_the_frozen_provider_symbol(
    owned_client, test_session, provider_symbol, source_symbol, expected
):
    body = panel_request(source_symbol=source_symbol)
    row = body["payload"]["data"][0]
    if source_symbol is None:
        del row["source_symbol"]
    dataset = await _dataset(test_session, body["dataset_key"])
    day = date.fromisoformat(row["trade_date"])
    plan = await _panel_plan(test_session, dataset, day, {row["symbol"]: provider_symbol})
    body["delivery"] = {
        "slot_id": "taiwan_market_window",
        "scheduled_for": body["fetched_at"],
        "target_data_date": day.isoformat(),
        "work_item_id": plan.parts[0].work_item_id,
    }
    _, secret = await create_source_client(
        test_session,
        name="panel-source",
        source_name="finlab",
        allowed_datasets=[dataset.dataset_key],
        rate_limit_requests=100,
        rate_limit_window=60,
    )
    response = await owned_client.post(
        "/api/v1/source/ingest", headers={get_settings().API_KEY_HEADER: secret}, json=body
    )
    assert response.status_code == expected, response.text
    if expected == 409:
        assert "provider symbol differs" in response.text
        assert await test_session.scalar(select(RawMarketPayload)) is None


@pytest.mark.asyncio
async def test_the_daily_loop_stores_each_table_once_finlab_publishes_it(
    client, test_session, test_engine, monkeypatch, tmp_path
):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "fetcher/src"))
    import findb_fetcher.full_market_runtime as daily_runtime
    from findb_fetcher import provider_process
    from findb_fetcher import provider_work as coordinator
    from findb_fetcher.client import SourceAPIClient
    from findb_fetcher.config import FetcherConfig
    from findb_fetcher.contracts import ContractRegistry
    from findb_fetcher.full_market_client import FullMarketSourceClient
    from findb_fetcher.full_market_runtime import FullMarketRuntime
    from findb_fetcher.full_market_state import FullMarketState
    from findb_fetcher.providers.finlab import FINLAB_SDK_VERSION, FinLabSdkGateway
    from findb_fetcher.providers.finlab_panel import REVISION_INDEX_URL, blob_name
    from findb_fetcher.raw_storage import R2RawPayloadStore, RawStorageConfig

    monkeypatch.setattr(get_settings(), "PROVIDER_WORK_REQUIRED", True)
    monkeypatch.setattr(get_settings(), "FINLAB_SKIP_NON_TRADING_DAYS", False)
    monkeypatch.setenv("PROVIDER_WORK_REQUIRED", "true")
    monkeypatch.setenv("APP_ENVIRONMENT", "local")
    monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(tmp_path / "account/governor.sqlite3"))
    monkeypatch.setenv("FETCHER_CONTRACTS_DIR", str(root / "contracts"))
    from app.services.provider_work import CUTOVER_PROVIDERS
    from tests.test_provider_work import attest_cutover

    inodes = {}
    for provider in CUTOVER_PROVIDERS:
        with coordinator.host_lock(provider) as (_, inode):
            inodes[provider] = inode
    await attest_cutover(test_session, inodes)

    # Both buckets as one service: what the Fetcher uploads is what the Worker and Serve read.
    stores = Stores()
    monkeypatch.setattr(panel, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(panel, "canonical_publisher", lambda: stores.canonical)
    monkeypatch.setattr(serve_panels, "canonical_reader", lambda: stores.canonical)
    serve_intraday.reset_read_state()
    serve_panels.reset_read_state()
    raw_store = R2RawPayloadStore(
        RawStorageConfig(ACCOUNT, RAW_BUCKET, "fetcher-id", "fetcher-secret"), client=stores.r2
    )

    # FinLab's whole scope exactly as seed declares it; only one dataset gets a baseline.
    finlab_scope = PROVIDER_DATASET_SCOPE["finlab"]
    assert DATASET in finlab_scope
    for item in DATASETS:
        if item["dataset_key"] in finlab_scope:
            test_session.add(DatasetRegistry(**deepcopy(item)))
    await test_session.commit()
    dataset = await test_session.get(DatasetRegistry, DATASET)
    # The plan here holds two of the dataset's tables, as a first baseline could.
    tables = [
        table
        for table in load_panel_dictionary().tables_for(DATASET)
        if table.table in {"price", "price_earning_ratio"}
    ]
    assert sorted(table.table for table in tables) == ["price", "price_earning_ratio"]
    plan = await _panel_plan(
        test_session, dataset, DAY, {table.table: table.table for table in tables}
    )
    key = "full_market_finlab_v1"
    control = await test_session.get(SchedulerControl, key)
    control.observed_state = "running"
    for dataset_key in finlab_scope:
        test_session.add(SchedulerDataset(scheduler_key=key, dataset_key=dataset_key))
    _, secret = await create_source_client(
        test_session,
        name="panel-runtime",
        source_name="finlab",
        allowed_datasets=list(finlab_scope),
        rate_limit_requests=100000,
        rate_limit_window=60,
        commit=False,
    )
    _, serve_key = await create_api_key(
        test_session,
        owner="panel-runtime",
        tier="standard",
        scopes=["serve"],
        rate_limit_requests=100,
        rate_limit_window=60,
        page_size_limit=5000,
        kind="serve",
        name="panel-runtime",
        role=None,
        commit=False,
    )
    await test_session.commit()

    # FinLab's public index: the ratio keys reach the day, the price keys stop a day earlier.
    by_table = {table.table: table for table in tables}
    published_through = {"price_earning_ratio": DAY, "price": EARLIER}

    def index() -> bytes:
        label_dates = {
            field.source_key: published_through[table.table]
            for table in tables
            for field in table.fields
        }
        names = [blob_name(source_key) for source_key in label_dates]
        return json.dumps(
            {
                "version": 1,
                # Each key's revision is the time FinLab published it.
                "datasets": {
                    name: [(PUBLISHED - (DAY - label)).timestamp(), 0, 0]
                    for name, label in zip(names, label_dates.values(), strict=True)
                },
                "publications": {name: ["hash", position] for position, name in enumerate(names)},
                "publication_profiles": [
                    {"data_period": {"label_date": label.isoformat()}}
                    for label in label_dates.values()
                ],
            }
        ).encode()

    config = FetcherConfig(
        "https://source.test", secret, contracts_dir=root / "contracts", max_attempts=1
    )
    monkeypatch.setattr(FetcherConfig, "from_env", classmethod(lambda cls: config))
    registry = ContractRegistry(config.contracts_dir)
    loop = asyncio.get_running_loop()
    refused: list[tuple[str, int, str]] = []
    index_reads: list[str] = []

    def handle(request):
        if str(request.url) == REVISION_INDEX_URL:
            # Public and unauthenticated: the FinLab token never travels with it.
            assert "authorization" not in request.headers
            assert "offline-finlab" not in str(request.url) + str(request.headers.items())
            index_reads.append(str(request.url))
            return httpx.Response(200, content=index(), request=request)

        async def invoke():
            response = await client.request(
                request.method,
                str(request.url),
                content=request.content,
                headers=dict(request.headers),
            )
            if response.status_code >= 400:
                refused.append((request.url.path, response.status_code, response.text[:300]))
            if request.url.path == "/api/v1/source/ingest" and response.status_code == 202:
                await _execute_run(test_session, test_engine, UUID(response.json()["run_id"]))
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                content=response.content,
                request=request,
            )

        return asyncio.run_coroutine_threadsafe(invoke(), loop).result(timeout=20)

    def http():
        # The governed dispatch boundary accepts httpx's own transports only.
        return httpx.Client(transport=httpx.MockTransport(handle))

    # What FinLab's worker downloads for a table: each key's last dates, as feather files.
    native: list[dict] = []
    originals: dict[str, list[tuple[str, bytes]]] = {}

    def supervised_call(operation, payload, *, timeout=None, checkpoint=None, reuse=False):
        assert operation == "finlab.panel" and payload["token"] == "offline-finlab"
        if checkpoint is not None:
            checkpoint()
        native.append({"table": payload["table"], "trade_date": payload["trade_date"]})
        table = by_table[payload["table"]]
        assert (payload["column_kind"], payload["label_format"]) == (
            table.column_kind,
            table.label_format,
        )
        # The ratio table's labels carry the name; the price table's are bare codes.
        labels = LABELS if table.label_format == "code_name" else {code: code for code in LABELS}
        values = {
            field["source_key"]: {EARLIER: 10.0 + position, DAY: 20.0 + position}
            for position, field in enumerate(payload["fields"])
        }
        files = [
            (blob_name(source_key), finlab_file(labels, held))
            for source_key, held in values.items()
        ]
        originals[table.table] = files
        days = [(EARLIER.isoformat(), 2), (DAY.isoformat(), 2)]
        return days, 4, worker_rows(payload, labels, values), files, None

    monkeypatch.setattr(provider_process, "supervised_call", supervised_call)
    monkeypatch.setattr(
        FinLabSdkGateway,
        "from_env",
        classmethod(
            lambda cls, **kwargs: FinLabSdkGateway(
                "offline-finlab", _sdk=SimpleNamespace(login=lambda token: None), **kwargs
            )
        ),
    )
    version = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: FINLAB_SDK_VERSION if name == "finlab" else version(name),
    )

    # 20:30 Taipei: after the early panel feed's 20:00 start, before the late one's 22:00.
    moment = [datetime(2026, 7, 21, 12, 30, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment[0].astimezone(tz) if tz else moment[0].replace(tzinfo=None)

    monkeypatch.setattr(daily_runtime, "datetime", Clock)

    def run_daily():
        state = FullMarketState(tmp_path / "full_market.sqlite3")
        state.bind_profile("full_market")
        state.refresh("finlab", now=0, result=[], next_at=2**40)
        with (
            FullMarketSourceClient(
                config, client=http(), execution_profile="full_market"
            ) as source,
            SourceAPIClient(config, registry, client=http()) as delivery,
        ):
            runtime = FullMarketRuntime(
                provider="finlab",
                config={"feeds": []},
                state=state,
                source=source,
                delivery=delivery,
                raw_store=raw_store,
                execution_profile="full_market",
                client=http(),
            )
            try:
                return runtime.cycle()
            finally:
                runtime.close()

    health = await asyncio.wait_for(asyncio.to_thread(run_daily), 25)

    # The index answered for both tables in one read; only the published one was downloaded.
    assert len(index_reads) == 1
    assert native == [{"table": "price_earning_ratio", "trade_date": DAY.isoformat()}]
    assert refused == []
    test_session.expire_all()
    summary = (
        await get_plan(test_session, plan.plan_id, provider="finlab", allowed_datasets=[DATASET])
    ).summary
    counts = (summary.expected, summary.data, summary.no_data, summary.missing, summary.blocked)
    assert counts == (2, 1, 0, 0, 1)
    members = {
        member.symbol: (member.outcome, member.outcome_reason)
        for member in await test_session.scalars(select(DailyDeliveryMember))
    }
    # The unpublished table is reported and kept for its bounded retries.
    assert members == {"price_earning_ratio": (None, None), "price": ("blocked", "empty_response")}
    assert [item["counts"] for item in health["plans"]] == [{"complete": 1, "pending": 1}]

    # Each date of the window is one canonical object, indexed with the delivery's lineage.
    ratios = by_table["price_earning_ratio"]
    partitions = {
        partition.data_date: partition
        for partition in await test_session.scalars(select(PanelPartition))
    }
    assert set(partitions) == {EARLIER, DAY}
    for data_date, partition in partitions.items():
        assert (partition.dataset_key, partition.table_name) == (DATASET, "price_earning_ratio")
        assert (partition.row_count, partition.mapping_sha256) == (2, ratios.mapping_sha256())
        assert partition.source_published_at == PUBLISHED
        assert partition.object_key == (
            f"panel/v1/{DATASET}/table=price_earning_ratio/year=2026/month=07/"
            f"day={data_date.day:02d}/part.parquet"
        )
    assert set(stores.canonical_objects()) == {p.object_key for p in partitions.values()}

    # Raw keeps FinLab's own files as the evidence and the mapped rows as what was delivered.
    run = await test_session.get(IngestionRun, partitions[DAY].run_id)
    payload = (await test_session.get(RawMarketPayload, run.raw_payload_id)).payload
    batch, row = payload["batch"], payload["data"][0]
    prefix = f"r2://{ACCOUNT}/{RAW_BUCKET}/"
    evidence = json.loads(
        stores.r2.objects[(RAW_BUCKET, batch["source_raw_ref"].removeprefix(prefix))]
    )
    uploaded = set(stores.r2.objects.values())
    files = originals["price_earning_ratio"]
    assert len(files) == len(ratios.fields) and {body for _, body in files} <= uploaded
    assert json.dumps(evidence).count(".feather") >= len(ratios.fields)
    assert (row["symbol"], row["row_count"], row["rows_format"]) == (
        "price_earning_ratio",
        4,
        "parquet",
    )
    assert row["days"] == [
        {"data_date": EARLIER.isoformat(), "row_count": 2},
        {"data_date": DAY.isoformat(), "row_count": 2},
    ]

    # Serve lists the table with what is stored and returns the day's values by field name.
    headers = {get_settings().API_KEY_HEADER: serve_key}
    listed = await client.get("/api/v1/serve/panels", headers=headers)
    assert listed.status_code == 200, listed.text
    coverage = {item["table"]: item["coverage"] for item in listed.json()["data"]}
    stored = coverage["price_earning_ratio"]
    assert (stored["first_date"], stored["latest_date"], stored["dates"]) == (
        EARLIER.isoformat(),
        DAY.isoformat(),
        2,
    )
    # The table still waiting for FinLab is listed with nothing stored.
    assert coverage["price"] is None
    served = await client.get(
        "/api/v1/serve/panels/price_earning_ratio",
        params={"date": DAY.isoformat()},
        headers=headers,
    )
    assert served.status_code == 200, served.text
    # The Fetcher asks the worker for the fields in the dictionary's order.
    position = [field.field for field in ratios.fields].index("pe_ratio")
    assert [(item["symbol"], item["values"]["pe_ratio"]) for item in served.json()["data"]] == [
        ("0050", 21.0 + position),
        ("2330", 20.0 + position),
    ]

    # FinLab publishes the price table; once the retry wait (30 minutes, kept by the
    # Fetcher for the member and by the queue for the plan's work) has passed, the next
    # round downloads only that table.
    published_through["price"] = DAY
    moment[0] += timedelta(minutes=30)
    attempt = (
        await test_session.scalars(
            select(ProviderWorkAttempt).where(ProviderWorkAttempt.state == "queued")
        )
    ).one()
    attempt.not_before = utc_now() - timedelta(seconds=1)
    await test_session.commit()
    with sqlite3.connect(tmp_path / "full_market.sqlite3") as state:
        assert state.execute("SELECT count(*) FROM full_no_data_round").fetchone() == (1,)
        state.execute("UPDATE full_no_data_round SET not_before=0")
        state.execute("UPDATE full_work SET next_at=0")
    health = await asyncio.wait_for(asyncio.to_thread(run_daily), 25)

    assert [call["table"] for call in native] == ["price_earning_ratio", "price"]
    assert refused == []
    test_session.expire_all()
    summary = (
        await get_plan(test_session, plan.plan_id, provider="finlab", allowed_datasets=[DATASET])
    ).summary
    counts = (summary.expected, summary.data, summary.no_data, summary.missing, summary.blocked)
    assert counts == (2, 2, 0, 0, 0)
    assert health["plans"] == []
    listed = await client.get("/api/v1/serve/panels", headers=headers)
    coverage = {item["table"]: item["coverage"] for item in listed.json()["data"]}
    assert coverage["price"]["latest_date"] == DAY.isoformat()
    served = await client.get(
        "/api/v1/serve/panels/price", params={"symbol": "2330"}, headers=headers
    )
    assert served.status_code == 200, served.text
    # Integer fields arrive as integers; the price table's label is the bare code.
    latest = served.json()["data"][-1]
    position = [field.field for field in by_table["price"].fields].index("trade_count")
    assert (latest["data_date"], latest["values"]["trade_count"]) == (
        DAY.isoformat(),
        20 + position,
    )
