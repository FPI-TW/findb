from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def contracts_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "contracts"


@pytest.fixture
def market_request() -> dict[str, Any]:
    return {
        "dataset_key": "tw_market_eod",
        "schema_id": "market_eod",
        "schema_version": 1,
        "source": "test_provider",
        "request_key": "test-provider:tw-market-eod:2026-07-23",
        "idempotency_key": "test-provider:tw-market-eod:2026-07-23:v1",
        "fetched_at": "2026-07-23T12:00:00Z",
        "payload": {
            "batch": {
                "data_date": "2026-07-23",
                "delivery_mode": "full_snapshot",
                "declared_record_count": 1,
            },
            "data": [
                {
                    "symbol": "2330",
                    "trade_date": "2026-07-23",
                    "close": "1135.0",
                    "currency": "TWD",
                }
            ],
        },
    }


# Modules that exercise Twelve Data's daily path. The catalog acquires US equities
# daily from FMP since #932 and Twelve Data only fills gaps, but its daily code stays
# in the image until it is removed, so these keep running it as before the switch.
TWELVE_DATA_DAILY_MODULES = {
    # Generic runtime tests written around Twelve Data's daily feed.
    "test_execution_config.py",
    "test_full_market.py",
    "test_provider_adapters.py",
    "test_runtime_owner_contract.py",
    "test_member_scoped_errors.py",
    "test_provider_adapter_golden.py",
    "test_provider_universe_golden.py",
    "test_twelve_data_batch.py",
    "test_twelve_data_catalogue_scope.py",
}


def install_twelve_data_daily(monkeypatch, tmp_path) -> None:
    install_legacy_daily(monkeypatch, tmp_path, "twelve_data", "us_equity_eod")


def install_legacy_daily(monkeypatch, tmp_path, provider, key):
    """Load pre-switch descriptors for retained daily runtime tests."""
    import hashlib
    import json

    from findb_fetcher import execution_metadata, full_market_cli

    value = json.loads(execution_metadata.METADATA_PATH.read_text())
    value.pop("projection_sha256")
    (feed,) = [f for f in value["feeds"] if f["dataset_key"] == key]
    feed["capabilities"]["acquisition"] = True
    value["projection_sha256"] = hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    path = tmp_path / f"{provider}-daily-descriptors.json"
    path.write_text(json.dumps(value))
    monkeypatch.setattr(execution_metadata, "METADATA_PATH", path)
    monkeypatch.setitem(full_market_cli._SCOPES, provider, {key})
    monkeypatch.setitem(full_market_cli._LANES, provider, {"default": {key}})


@pytest.fixture
def twelve_data_daily(monkeypatch, tmp_path) -> None:
    install_twelve_data_daily(monkeypatch, tmp_path)


@pytest.fixture(autouse=True)
def _twelve_data_daily_modules(request, monkeypatch, tmp_path) -> None:
    if request.path.name in TWELVE_DATA_DAILY_MODULES:
        install_twelve_data_daily(monkeypatch, tmp_path)
    if request.path.name in {
        "test_daily_calendar_guard.py",
        "test_provider_adapter_golden.py",
        "test_provider_adapters.py",
        "test_provider_publication_wait.py",
        "test_provider_universe_golden.py",
    }:
        install_legacy_daily(monkeypatch, tmp_path, "factset", "hk_equity_eod")


@pytest.fixture(autouse=True)
def isolated_unit_work_boundary(request, monkeypatch, tmp_path):
    """Stub the separately integration-tested ownership boundary in layer unit tests.

    Account/SDK/mapper tests supply their own authorization and transport harness.
    Protocol, lifecycle, and retirement tests keep the real boundary untouched.
    """
    # Delivery transport tests trust the owner header boundary; dedicated protocol
    # tests verify its real behavior, including rejection before transport.
    from findb_fetcher import client as delivery_client

    if request.path.name in {"test_client.py", "test_twelve_data.py"}:
        monkeypatch.setattr(
            delivery_client,
            "_provider_work_headers",
            lambda delivery: {"X-FinDB-Work-Id": "owned-transport-fixture"},
        )
    modules = {
        "test_acquisition_boundary.py",
        "test_acquisition_repairs.py",
        "test_local_account_config.py",
        "test_finlab.py",
        "test_finlab_revision_check.py",
        "test_finlab_final_publication.py",
        "test_finlab_file_cache.py",
        "test_finlab_dataframe_bytes.py",
        "test_finlab_native_identity.py",
        "test_twelve_data.py",
        "test_twelve_data_batch.py",
        "test_twelve_data_catalogue_scope.py",
        "test_taifex_dated_universe.py",
        "test_full_market.py",
        "test_provider_adapter_golden.py",
        "test_provider_universe_golden.py",
        "test_symbol_change_list.py",
        "test_member_scoped_errors.py",
        "test_full_market_governor.py",
        "test_full_market_finlab_rate.py",
        "test_daily_runtime_policy.py",
        "test_taifex_historical.py",
        "test_full_market_recovery.py",
        "test_full_market_idle.py",
        "test_execution_profile_parity.py",
        "test_historical_backfill.py",
        "test_hkex.py",
        "test_hsil.py",
        "test_fmp.py",
        "test_fmp_equity_complement.py",
        "test_fmp_corporate_action.py",
        "test_tw_official.py",
    }
    if request.path.name not in modules:
        yield
        return
    from findb_fetcher import provider_work

    class UnitOwner:
        """Explicit owner double for mapper/account tests, not queue integration."""

        dispatch_observations = 0
        journal = None
        work = {"kind": "daily", "state": "open"}

        def restore(self, *, member_key):
            return []

        def authorize(self):
            return None

        def reserve(self, request):
            return None

        def request(self, action):
            # Daily rounds probe the current calendar before the first acquisition.
            assert action == "calendar-status"
            return {"work_id": None, "trade_date": None, "repair_required": False}

    monkeypatch.setattr(
        provider_work, "require_owner", lambda provider: provider_work.active() or UnitOwner()
    )
    monkeypatch.setattr(provider_work, "require_acquisition", lambda provider, **kwargs: True)
    monkeypatch.setattr(
        provider_work, "acquisition_dispatch_deadline", lambda provider, deadline: deadline
    )
    with provider_work.host_lock("unit-boundary", root=tmp_path):
        yield


@pytest.fixture(autouse=True)
def no_reused_worker_across_tests():
    """A reused SDK worker never outlives the test that started it (#753)."""
    yield
    from findb_fetcher.provider_process import close_reusable

    close_reusable()
