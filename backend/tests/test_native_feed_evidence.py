"""Native acceptance must bind durable lineage to the daily plan."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts import export_native_feed_evidence as evidence
from tests.test_execution_profiles import (
    test_shared_five_feed_source_queue_canonical_serve as populate_pipeline,
)
from tests.test_full_market import DAY
from tests.test_staging_feed_evidence import _sample_record


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize(
    "key",
    [
        "us_equity_eod",
        "hk_equity_eod",
        "tw_equity_eod",
        "tw_etf_eod",
        "tw_futures_eod",
    ],
)
async def test_native_evidence_binds_daily_plan_lineage(
    test_session, test_engine, owned_client, monkeypatch, environment, key
):
    # This regression exercises the v1 evidence path. Current FactSet v2 acquisition
    # is covered by the fenced FactSet integration acceptance tests.
    if key == "hk_equity_eod":
        import json
        from pathlib import Path

        original_read = Path.read_text

        def retained_catalog(path, *args, **kwargs):
            raw = original_read(path, *args, **kwargs)
            if str(path) == "configs/execution_feeds.v1.json":
                catalog = json.loads(raw)
                for feed in catalog["feeds"]:
                    if feed["dataset_key"] == key:
                        feed["schema_version"] = 1
                return json.dumps(catalog)
            return raw

        monkeypatch.setattr(Path, "read_text", retained_catalog)
    original_post = owned_client.post

    async def post_with_raw_provenance(url, **kwargs):
        if url == "/api/v1/source/ingest":
            request = kwargs["json"]
            batch = request["payload"]["batch"]
            batch["source_raw_ref"] = (
                "r2://"
                + "a" * 32
                + "/fixture-raw/"
                + request["source"]
                + "/"
                + request["dataset_key"]
                + "/fixture/"
                + "b" * 64
                + ".json"
            )
            batch["source_raw_sha256"] = "b" * 64
        return await original_post(url, **kwargs)

    monkeypatch.setattr(owned_client, "post", post_with_raw_provenance)
    await populate_pipeline(test_session, test_engine, owned_client, monkeypatch, environment, key)
    monkeypatch.setattr(evidence.get_settings(), "APP_ENVIRONMENT", environment)
    await test_session.execute(text("UPDATE normalization_outbox SET status='published'"))
    await test_session.commit()
    monkeypatch.setattr(
        evidence, "async_session_maker", async_sessionmaker(test_engine, expire_on_commit=False)
    )
    monkeypatch.setattr(
        evidence,
        "_serve_probe",
        lambda schema, sample: {
            "success": bool(evidence._canonical_projection(schema, sample["sample_record"]))
        },
    )
    result = await evidence.export(
        {
            "environment": environment,
            "execution_profile": "full_market",
            "trade_date": DAY.isoformat(),
        }
    )
    # Every sampled daily feed: five EOD, FMP's US and HK equities and three indices, two TW
    # official indices and FinLab's four intraday feeds. (This suite's catalog still
    # acquires ``us_equity_eod`` daily.)
    assert len(result["feeds"]) == 16
    assert result["passed"] is False  # Other feeds lack plans.
    feed = next(f for f in result["feeds"] if f["dataset_key"] == key)
    assert feed["passed"] is True, feed
    assert feed["plan"]["execution_profile"] == "full_market"
    assert feed["plan"]["summary"]["data"] > 0
    assert feed["sample"]["success_records"] > 0
    assert feed["sample"]["source_request_sha256"]
    assert feed["sample"]["sample_run_id"] == feed["sample"]["run_id"]


@pytest.mark.parametrize("schema", ["market_eod", "market_minute", "futures_eod"])
@pytest.mark.parametrize("mode", ["ok", "mismatch", "http_error", "oversize", "failure"])
def test_native_serve_exact_projection_and_failures(monkeypatch, schema, mode):
    import json
    from io import BytesIO

    record = _sample_record(schema)
    sample = {
        "sample_instrument_id": record["instrument_id"],
        "sample_trade_date": record["trade_date"],
        "sample_contract_code": record.get("contract_code"),
        "sample_session": record.get("session"),
        "sample_record": record,
    }
    returned = dict(record)
    if mode == "mismatch":
        returned["close"] = "999"
    raw = (
        b"x" * (4 * 1024 * 1024 + 1)
        if mode == "oversize"
        else json.dumps({"success": True, "data": [returned]}).encode()
    )
    stream = BytesIO(raw)
    stream.status = 503 if mode == "http_error" else 200

    def open_response(request, timeout):
        assert timeout == 10
        assert request.headers["X-api-key"] == "fixture-key"
        from urllib.parse import parse_qs, urlsplit

        query = parse_qs(urlsplit(request.full_url).query)
        # /eod names instruments through its multi-instrument parameter.
        named = "instruments" if schema == "market_eod" else "instrument_id"
        assert query[named] == [str(record["instrument_id"])]
        if mode == "failure":
            raise RuntimeError("sensitive failure must not escape")
        return stream

    monkeypatch.setenv("FINDB_STATIC_CACHE_SERVE_API_KEY", "fixture-key")
    monkeypatch.setattr(evidence, "urlopen", open_response)
    result = evidence._serve_probe(schema, sample)
    assert result["success"] is (mode == "ok")
    assert "sensitive" not in str(result)
    if mode != "failure":
        assert stream.closed


@pytest.mark.parametrize("case", ["sampled", "other_file", "too_many_rows"])
async def test_native_evidence_samples_an_intraday_day_through_its_index(
    owned_client, test_session, test_engine, monkeypatch, case
):
    """An intraday plan is proven by a delivered day whose index row names its provider file.

    A day indexed from another provider file, or too long to read back whole, is no sample.
    """
    from uuid import UUID

    from sqlalchemy import select

    from app.models.canonical import Instrument
    from app.services.normalize import intraday
    from app.services.normalize.intraday import IntradayPartitionContractNormalizer
    from app.utils import utc_now
    from tests.intraday_support import DAY as INTRADAY_DAY
    from tests.intraday_support import Stores
    from tests.test_intraday_partition_plan import DATASET, _delivery, _plan

    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(intraday, "canonical_publisher", lambda: stores.canonical)
    dataset, plan, headers = await _plan(test_session, count=1)
    if not await test_session.scalar(select(Instrument).where(Instrument.symbol == "0001")):
        test_session.add(Instrument(symbol="0001", market="TW", asset_class="equity", name="0001"))
        await test_session.commit()
    request = _delivery(plan, stores, "0001")
    response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)
    assert response.status_code == 202, response.text
    run_id = UUID(response.json()["run_id"])
    normalizer = IntradayPartitionContractNormalizer(
        test_session,
        {**dataset.config, "_ingest_source": "finlab", "_ingest_fetched_at": utc_now()},
    )
    await normalizer.process(request["payload"], run_id)
    await test_session.execute(
        text("UPDATE normalization_job SET status='completed' WHERE run_id=:run"), {"run": run_id}
    )
    await test_session.execute(text("UPDATE normalization_outbox SET status='published'"))
    await test_session.execute(
        text(
            "UPDATE ingestion_run SET status='completed', success_records=1, total_records=1 WHERE run_id=:run"
        ),
        {"run": run_id},
    )
    if case == "other_file":
        await test_session.execute(
            text("UPDATE intraday_partition SET source_raw_sha256=:other"), {"other": "e" * 64}
        )
    if case == "too_many_rows":
        monkeypatch.setattr(evidence, "INTRADAY_PROBE_MAX_ROWS", 2)
    await test_session.commit()
    monkeypatch.setattr(evidence.get_settings(), "APP_ENVIRONMENT", "staging")
    monkeypatch.setattr(
        evidence, "async_session_maker", async_sessionmaker(test_engine, expire_on_commit=False)
    )
    probed = []
    monkeypatch.setattr(
        evidence,
        "_serve_probe",
        lambda schema, sample: probed.append((schema, dict(sample))) or {"success": True},
    )

    result = await evidence.export(
        {
            "environment": "staging",
            "execution_profile": "full_market",
            "trade_date": INTRADAY_DAY.isoformat(),
        }
    )

    feed = next(f for f in result["feeds"] if f["dataset_key"] == DATASET)
    if case != "sampled":
        assert (feed["passed"], feed["reason"], probed) == (
            False,
            "nonzero_native_sample_missing",
            [],
        )
        return
    assert feed["passed"] is True, feed
    assert feed["sample"]["run_id"] == str(run_id)
    assert feed["sample"]["source_raw_ref"] == request["payload"]["batch"]["source_raw_ref"]
    [(schema, sample)] = probed
    assert schema == "intraday_partition"
    assert sample["sample_record"]["record_kind"] == "bar_1m"
    assert sample["sample_record"]["row_count"] == 3
    assert "sample_record" not in feed["sample"]


def _intraday_sample(kind="bar_1m"):
    return {
        "sample_instrument_id": "11111111-1111-1111-1111-111111111111",
        "sample_record": {
            "trade_date": "2026-11-13",
            "row_count": 3,
            "source": "finlab",
            "source_fetched_at": "2026-11-13T09:00:00+00:00",
            "record_kind": kind,
        },
    }


@pytest.mark.parametrize("kind", ["bar_1m", "tick"])
@pytest.mark.parametrize(
    "mode",
    ["ok", "short", "other_day", "other_fetch", "endless", "http_error", "oversize", "failure"],
)
def test_intraday_serve_probe_reads_the_whole_indexed_day(monkeypatch, kind, mode):
    """Every page of the day must match its index row, and together hold exactly its rows."""
    import json
    from io import BytesIO
    from urllib.parse import parse_qs, urlsplit

    row = {
        "trade_date": "2026-11-13",
        "source": "finlab",
        # The same instant, written the way Serve writes it.
        "source_fetched_at": "2026-11-13T09:00:00Z",
    }
    pages = [[row, row], [row]]
    if mode == "short":
        pages = [[row, row]]
    if mode == "other_day":
        pages = [[row, {**row, "trade_date": "2026-11-14"}], [row]]
    if mode == "other_fetch":
        pages = [[row, row], [{**row, "source_fetched_at": "2026-11-13T09:00:01Z"}]]
    requests = []

    def open_response(request, timeout):
        assert timeout == 10
        assert request.headers["X-api-key"] == "fixture-key"
        if mode == "failure":
            raise RuntimeError("sensitive failure must not escape")
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        requests.append((url.path, query))
        index = len(requests) - 1
        last = mode != "endless" and index == len(pages) - 1
        body = {
            "success": True,
            "data": pages[min(index, len(pages) - 1)],
            "pagination": {"next_cursor": None if last else f"c{index}"},
        }
        raw = b"x" * (4 * 1024 * 1024 + 1) if mode == "oversize" else json.dumps(body).encode()
        stream = BytesIO(raw)
        stream.status = 503 if mode == "http_error" else 200
        return stream

    monkeypatch.setenv("FINDB_STATIC_CACHE_SERVE_API_KEY", "fixture-key")
    monkeypatch.setattr(evidence, "urlopen", open_response)
    result = evidence._serve_probe("intraday_partition", _intraday_sample(kind))
    assert result["success"] is (mode == "ok"), result
    assert "sensitive" not in str(result)
    if mode == "ok":
        assert result["returned_projection"] == result["canonical_projection"]
        path, first = requests[0]
        if kind == "tick":
            assert path.endswith("/serve/intraday/ticks")
            assert first["trade_date"] == ["2026-11-13"]
        else:
            assert path.endswith("/serve/intraday/bars")
            assert (first["interval"], first["start_date"], first["end_date"]) == (
                ["1m"],
                ["2026-11-13"],
                ["2026-11-13"],
            )
        assert "cursor" not in first and requests[1][1]["cursor"] == ["c0"]
    if mode == "endless":
        assert result["reason"] == "serve_pages_exceeded"
        assert len(requests) == evidence.INTRADAY_PROBE_MAX_ROWS // 1000 + 1


def test_intraday_serve_probe_needs_a_serve_key(monkeypatch):
    monkeypatch.delenv("FINDB_STATIC_CACHE_SERVE_API_KEY", raising=False)
    assert evidence._serve_probe("intraday_partition", _intraday_sample()) == {
        "success": False,
        "reason": "serve_credential_missing",
    }
