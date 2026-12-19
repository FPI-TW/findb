"""Blocked members name why: no row in the provider's file, or Source refused the row (#932)."""

import json
import time
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from findb_fetcher.config import FetcherConfig
from findb_fetcher.full_market_client import FullMarketProtocolError, FullMarketSourceClient
from findb_fetcher.full_market_universe import canonical_bytes
from findb_fetcher.provider_adapters.base import FailureKind
from findb_fetcher.provider_adapters.fmp import FMPAdapter
from findb_fetcher.providers.fmp import FMPBulkRowMissingError
from provider_work_support import owned_unit_work
from test_full_market import _plan, _runtime
from test_full_market_error_outcomes import _members, _skip_waits, _statuses
from test_no_data_final_evidence import _absent


def test_a_listing_missing_from_the_published_file_is_reported_as_no_source_row(
    tmp_path, monkeypatch
):
    failure = FMPAdapter().classify(FMPBulkRowMissingError("fmp_no_source_row"), "member")
    assert (failure.kind, failure.absent, failure.reason) == (
        FailureKind.MEMBER,
        True,
        "no_source_row",
    )

    reports, status, asked = _absent(tmp_path, monkeypatch, None, failure=failure)

    # Not halted either: blocked for the row the file lacks, not a provider error.
    assert reports == [("ACA", "no_source_row", None)]
    assert status == ("manual", "member_unavailable")
    assert asked == ["ACA"]


@pytest.mark.parametrize(
    "run",
    [
        {"status": "completed", "failed_records": 1, "success_records": 0},
        {"status": "failed", "failed_records": 0, "success_records": 0},
    ],
    ids=["dq_error", "run_failed"],
)
def test_a_row_source_refused_is_reported_as_normalization_failed(tmp_path, run):
    runtime, source, _ = _runtime(tmp_path)
    runtime._acquisition_allowed = lambda: True
    plan = _plan()
    plan["parts"][0]["member_keys"] = ["MPU"]
    runtime.state.record_plan(plan, runtime.provider)
    request = {
        "idempotency_key": "full:mpu",
        "dataset_key": "us_equity_eod",
        "schema_id": "market_eod",
        "schema_version": 1,
    }
    key = "fp1:123:MPU"
    runtime.state.prepare(key, canonical_bytes([request]))
    runtime.state.save_sequence_receipt(key, "full:mpu", str(UUID(int=9)))
    runtime.state.finish(key, status="prepared", reason="normalizing", now=time.time())

    class Delivery:
        def get_run_status(self, run_id, *, expected):
            return SimpleNamespace(total_records=1, **run)

    runtime.delivery = Delivery()
    _skip_waits(runtime)
    try:
        with owned_unit_work(runtime.provider, tmp_path):
            runtime._deliver_plan(plan, _members("MPU"), runtime.feeds[0])
        assert [(row["member_key"], row["reason"]) for row in source.outcomes] == [
            ("MPU", "normalization_failed")
        ]
        assert _statuses(runtime)["MPU"][:2] == ("manual", "normalization_failed")
    finally:
        runtime.close()


def _source(replies):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return replies.pop(0)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = FullMarketSourceClient(
        FetcherConfig("https://source.example", "offline-key"), client=http
    )
    return client, sent


def _report(client, reason):
    return client.outcome("plan", work_item_id="part", member_key="MPU", reason=reason)


@pytest.mark.parametrize("reason", ["no_source_row", "normalization_failed"])
def test_a_source_before_the_reasons_records_a_source_error(reason):
    client, sent = _source(
        [httpx.Response(422, json={"detail": "reason"}), httpx.Response(200, json={"ok": True})]
    )

    assert _report(client, reason) == {"ok": True}
    assert [(body["outcome"], body["reason"]) for body in sent] == [
        ("blocked", reason),
        ("blocked", "source_error"),
    ]


@pytest.mark.parametrize(
    "reason,status",
    [("no_source_row", 409), ("source_error", 422), ("rate_limited", 422)],
)
def test_other_refusals_are_not_rewritten(reason, status):
    client, sent = _source([httpx.Response(status, json={"detail": "refused"})])

    with pytest.raises(FullMarketProtocolError) as refused:
        _report(client, reason)

    assert refused.value.status_code == status
    assert [body["reason"] for body in sent] == [reason]
