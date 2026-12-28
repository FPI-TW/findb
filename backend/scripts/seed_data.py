"""Seed bounded and staged full-market feed contract declarations."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.execution_profiles import scheduler_key
from app.models.base import Base
from app.models.registry import DatasetRegistry, SchedulerControl, SchedulerDataset
from app.provider_catalog import FeedDefinition
from app.services.effective_calendar import MARKETS
from app.services.ingress_contracts import INTRADAY_DATASET_FREQUENCY
from app.services.provider_metadata import acquisition_feeds, provider_catalog
from app.utils import utc_now
from app.vocabulary import DATASET_NAMES
from scripts.preflight_catalog_schedule import migration_module

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
settings = get_settings()


SUPPORTED_DATASETS = (
    "us_equity_eod",
    "tw_equity_eod",
    "tw_equity_minute",
    "tw_etf_minute",
    "hk_equity_eod",
    "hk_equity_fmp_eod",
    "hk_equity_official_eod",
    "hk_index_constituents",
    "hk_index_changes",
    "hk_index_eod",
    "us_index_eod",
    "us_dollar_index_eod",
    "us_equity_fmp_eod",
    "us_corporate_action",
    "tw_twse_index_eod",
    "tw_tpex_index_eod",
    "tw_twse_institutional_summary",
    "tw_twse_institutional_stock",
    "tw_tpex_institutional_summary",
    "tw_tpex_institutional_stock",
    "tw_etf_eod",
    "tw_futures_eod",
    "tw_equity_bar_1m",
    "tw_etf_bar_1m",
    "tw_equity_tick",
    "tw_etf_tick",
    "tw_market_panel_early",
    "tw_market_panel_late",
)


def _eod_delivery_expectation(
    *,
    mode: str,
    market: str,
    source: str,
    minimum_count: int,
    slot_id: str,
    local_time: str,
    monitor_deadline: str = "17:00:00",
    target_date_lag_days: int = 0,
) -> dict:
    timezone, _, close = MARKETS[market]
    return {
        "delivery_mode": mode,
        "baseline": {
            "strategy": "rolling_median",
            "scope": "dataset_source_schema",
            "window_size": 7,
            "minimum_history": 3,
        },
        "record_count": {
            "minimum_record_count": minimum_count,
            "maximum_count_drop_ratio": 0.1,
            "action": "warn",
        },
        "freshness": {
            "maximum_fetch_age_hours": 36,
            "allowed_clock_skew_minutes": 5,
            "action": "warn",
        },
        "latest_date": {
            "calendar_market": market,
            "timezone": timezone,
            "market_close_time": close.isoformat(),
            "availability_grace_minutes": 120,
            "action": "warn",
        },
        "missing_delivery": {
            "action": "warn",
            "expected_sources": [source],
            "deadline_local_time": monitor_deadline,
        },
        "schedule": {
            "enabled": True,
            "slot_id": slot_id,
            "local_time": local_time,
            "timezone": "Asia/Taipei",
            "target_date_lag_days": target_date_lag_days,
            "expected_sources": [source],
        },
    }


def _minute_delivery_expectation() -> dict:
    timezone, _, close = MARKETS["TW"]
    return {
        "delivery_mode": "sequenced_snapshot",
        "baseline": {
            "enabled": False,
            "strategy": "rolling_median",
            "scope": "dataset_source_schema",
            "window_size": 7,
            "minimum_history": 3,
        },
        "record_count": {
            "minimum_record_count": 0,
            "maximum_count_drop_ratio": 0.0,
            "action": "disabled",
        },
        "freshness": {
            "maximum_fetch_age_hours": 6,
            "allowed_clock_skew_minutes": 5,
            "action": "warn",
        },
        "latest_date": {
            "calendar_market": "TW",
            "timezone": timezone,
            "market_close_time": close.isoformat(),
            "availability_grace_minutes": 60,
            "action": "warn",
        },
        "missing_delivery": {
            "action": "disabled",
            "expected_sources": [],
            "deadline_local_time": "17:00:00",
        },
        "schedule": {
            "enabled": False,
            "slot_id": "taiwan_market_window",
            "local_time": "14:30:00",
            "timezone": "Asia/Taipei",
            "target_date_lag_days": 0,
            "expected_sources": [],
        },
    }


def _contract_config(
    *,
    schema_id: str,
    market: str,
    asset_class: str,
    currency: str | None,
    allowed_sources: list[str],
    delivery_expectation: dict,
    accepted_schema_versions: list[int] | None = None,
    current_schema_version: int = 1,
    record_kind: str | None = None,
) -> dict:
    """Return only contract, scope, and delivery policy keys.

    Provider-specific ``source_format``/``field_mapping``/``data_path`` keys
    are intentionally not seeded; adapters must produce the versioned body.
    """
    return {
        "schema_id": schema_id,
        "accepted_schema_versions": accepted_schema_versions or [1],
        "current_schema_version": current_schema_version,
        "schema_enforcement": "enforce",
        "allowed_sources": allowed_sources,
        "defaults": {
            "market": market,
            "asset_class": asset_class,
            "currency": currency,
            **(
                {"market_timezone": "Asia/Taipei", "price_adjustment": "none"}
                if schema_id in {"market_minute", "intraday_partition"}
                else {}
            ),
            **({"record_kind": record_kind} if record_kind is not None else {}),
        },
        "delivery_expectation": delivery_expectation,
    }


def _contract_label(feed: FeedDefinition) -> str:
    """The contract a staged feed's description names: its current catalog version."""
    return f"{feed.contract.schema_id}.v{feed.contract.current_version}"


def _catalog_feed(dataset_key: str) -> FeedDefinition:
    """Return the dataset's only Source feed; its identity is catalog-owned.

    Provider, market, asset class, frequency, calendar market and contract
    versions come from ``provider_catalog.v1.json``. A multi-provider dataset
    would need an explicit seed precedence decision, so it fails loudly here.
    """
    feeds = [
        feed
        for feed in provider_catalog().feeds
        if feed.dataset_key == dataset_key and feed.capabilities.source
    ]
    if len(feeds) != 1:
        raise ValueError(f"Seed requires exactly one catalog Source feed: {dataset_key}")
    return feeds[0]


def _catalog_contract_config(
    dataset_key: str, *, currency: str | None, delivery_expectation: dict
) -> dict:
    feed = _catalog_feed(dataset_key)
    # An intraday dataset stores one kind of record; the catalog frequency names it.
    record_kinds = {frequency: kind for kind, frequency in INTRADAY_DATASET_FREQUENCY.items()}
    return _contract_config(
        record_kind=(
            record_kinds[feed.frequency]
            if feed.contract.schema_id == "intraday_partition"
            else None
        ),
        schema_id=feed.contract.schema_id,
        market=feed.market,
        asset_class=feed.asset_class,
        currency=currency,
        allowed_sources=[feed.provider],
        delivery_expectation=delivery_expectation,
        accepted_schema_versions=sorted(feed.contract.accepted_versions),
        current_schema_version=feed.contract.current_version,
    )


def _catalog_dataset(dataset_key: str, *, description: str, config: dict) -> dict:
    feed = _catalog_feed(dataset_key)
    return {
        "dataset_key": dataset_key,
        "name": DATASET_NAMES[dataset_key],
        "description": description,
        "asset_class": feed.asset_class,
        "market": feed.market,
        "frequency": feed.frequency,
        "is_active": True,
        "config": config,
    }


# US equity rows have two writers, the datasets ``us_equity_fmp_eod`` (FMP, acquired
# daily since #932) and ``us_equity_eod`` (Twelve Data, which fills FMP's gaps): a
# lower number wins, and the same provider's newer fetch replaces its own row. An FMP
# row is never replaced by a Twelve Data one.
# These are the values both datasets already stamped before they were declared: a
# list entry's position for FMP, and the default for a dataset without a declaration.
US_EQUITY_SOURCE_PRECEDENCE = {"fmp": 1, "twelve_data": 1000}

DATASETS: list[dict[str, Any]] = [
    _catalog_dataset(
        "us_equity_eod",
        description="Twelve Data provider-neutral market_eod.v1 美國股票每日 OHLCV 資料，補 FMP 的缺口",
        config={
            **_catalog_contract_config(
                "us_equity_eod",
                currency="USD",
                delivery_expectation=_eod_delivery_expectation(
                    mode="incremental",
                    market=_catalog_feed("us_equity_eod").calendar_market,
                    source=_catalog_feed("us_equity_eod").provider,
                    minimum_count=1,
                    slot_id="western_markets_window",
                    local_time="08:15:00",
                    monitor_deadline="09:15:00",
                    target_date_lag_days=1,
                ),
            ),
            "source_precedence": dict(US_EQUITY_SOURCE_PRECEDENCE),
        },
    ),
    _catalog_dataset(
        "tw_equity_eod",
        description="FinLab provider-neutral market_eod.v1 台灣股票每日 OHLCV 資料",
        config=_catalog_contract_config(
            "tw_equity_eod",
            currency="TWD",
            delivery_expectation=_eod_delivery_expectation(
                mode="full_snapshot",
                market=_catalog_feed("tw_equity_eod").calendar_market,
                source=_catalog_feed("tw_equity_eod").provider,
                minimum_count=2,
                slot_id="taiwan_market_window",
                local_time="14:30:00",
                monitor_deadline="17:00:00",
                target_date_lag_days=0,
            ),
        ),
    ),
    # Retained historical minute datasets have no catalog feed (Shioaji retired).
    {
        "dataset_key": "tw_equity_minute",
        "name": DATASET_NAMES["tw_equity_minute"],
        "description": "Retained historical provider-neutral market_minute.v1 台灣股票一分鐘 OHLCV 資料",
        "asset_class": "equity",
        "market": "TW",
        "frequency": "minute",
        "is_active": True,
        "config": {
            **_contract_config(
                schema_id="market_minute",
                market="TW",
                asset_class="equity",
                currency="TWD",
                allowed_sources=[],
                delivery_expectation=_minute_delivery_expectation(),
            ),
            "governance": {
                "sequence_symbol_limit": 50,
                "sequence_row_limit": 15000,
                "request_rate_limit": {"requests": 50, "window_seconds": 60},
                "request_max_attempts": 3,
                "universe_change_limit": {
                    "absolute": 20,
                    "ratio": 0.02,
                    "fail_when_either_exceeded": True,
                },
                "schedule": {
                    "timezone": "Asia/Taipei",
                    "universe_refresh": "14:00:00",
                    "acquisition_start": "14:30:00",
                    "retry_deadline": "17:00:00",
                },
            },
        },
    },
    {
        "dataset_key": "tw_etf_minute",
        "name": DATASET_NAMES["tw_etf_minute"],
        "description": "Retained historical provider-neutral market_minute.v1 台灣 ETF 一分鐘 OHLCV 資料",
        "asset_class": "etf",
        "market": "TW",
        "frequency": "minute",
        "is_active": True,
        "config": {
            **_contract_config(
                schema_id="market_minute",
                market="TW",
                asset_class="etf",
                currency="TWD",
                allowed_sources=[],
                delivery_expectation=_minute_delivery_expectation(),
            ),
            "governance": {
                "sequence_symbol_limit": 50,
                "sequence_row_limit": 15000,
                "request_rate_limit": {"requests": 50, "window_seconds": 60},
                "request_max_attempts": 3,
                "universe_change_limit": {
                    "absolute": 20,
                    "ratio": 0.02,
                    "fail_when_either_exceeded": True,
                },
                "schedule": {
                    "timezone": "Asia/Taipei",
                    "universe_refresh": "14:00:00",
                    "acquisition_start": "14:30:00",
                    "retry_deadline": "17:00:00",
                },
            },
        },
    },
]


for _dataset in DATASETS:
    if _dataset["dataset_key"] in {
        "us_equity_eod",
        "tw_equity_eod",
        "tw_equity_minute",
        "tw_etf_minute",
    }:
        _dataset["config"]["full_market"] = {
            "enabled": False,
            "required": False,
            "activation_date": None,
        }


def _staged_eod_dataset(dataset_key: str, *, currency: str | None) -> dict[str, Any]:
    feed = _catalog_feed(dataset_key)
    provider, calendar_market = feed.provider, feed.calendar_market
    expectation = _eod_delivery_expectation(
        mode="full_snapshot",
        market=calendar_market,
        source=provider,
        minimum_count=0,
        slot_id="taiwan_market_window",
        local_time="14:30:00",
        monitor_deadline="23:00:00",
    )
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(
        dataset_key, currency=currency, delivery_expectation=expectation
    )
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": calendar_market,
    }
    config["source_precedence"] = [provider]
    return _catalog_dataset(
        dataset_key,
        description=f"Staged {provider} {_contract_label(feed)} full-market daily feed",
        config=config,
    )


def _shared_rows_eod_dataset(
    dataset_key: str, *, currency: str, source_precedence: dict[str, int]
) -> dict[str, Any]:
    """A daily feed whose rows another provider's dataset also writes (#852, #932).

    Staged like every later daily feed. Both datasets declare the same source
    precedence, because their rows are the same rows.
    """
    feed = _catalog_feed(dataset_key)
    provider, calendar_market = feed.provider, feed.calendar_market
    expectation = _eod_delivery_expectation(
        mode="full_snapshot",
        market=calendar_market,
        source=provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time="17:00:00",
        monitor_deadline="23:00:00",
    )
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(
        dataset_key, currency=currency, delivery_expectation=expectation
    )
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": calendar_market,
    }
    config["source_precedence"] = dict(source_precedence)
    return _catalog_dataset(
        dataset_key,
        description=f"Staged {provider} {_contract_label(feed)} full-market daily feed",
        config=config,
    )


def _staged_quote_dataset(dataset_key: str) -> dict[str, Any]:
    """An exchange's own daily quotation: delivered member by member, only inside a plan.

    The rows correct the provider's EOD rows field by field, so the market and
    asset class must be the provider feed's; each row states its own currency.
    """
    feed = _catalog_feed(dataset_key)
    assert feed.schedule is not None
    expectation = _eod_delivery_expectation(
        mode="incremental",
        market=feed.calendar_market,
        source=feed.provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
    )
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(dataset_key, currency=None, delivery_expectation=expectation)
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": feed.calendar_market,
    }
    config["source_precedence"] = [feed.provider]
    return _catalog_dataset(
        dataset_key,
        description=(
            f"Staged {feed.provider} {_contract_label(feed)} exchange daily quotation; "
            "corrects provider EOD close, high, low, volume and turnover"
        ),
        config=config,
    )


def _staged_flow_dataset(dataset_key: str) -> dict[str, Any]:
    """An exchange's three institutional investors table: one fixed member, the board.

    One request carries the whole day's table, so completeness is the frozen
    plan's; a row count or a bounded monitor would measure nothing.
    """
    feed = _catalog_feed(dataset_key)
    assert feed.schedule is not None
    expectation = _eod_delivery_expectation(
        mode="incremental",
        market=feed.calendar_market,
        source=feed.provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
    )
    expectation["baseline"]["enabled"] = False
    expectation["record_count"]["action"] = "disabled"
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(dataset_key, currency="TWD", delivery_expectation=expectation)
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": feed.calendar_market,
    }
    config["source_precedence"] = [feed.provider]
    return _catalog_dataset(
        dataset_key,
        description=(
            f"Staged {feed.provider} {_contract_label(feed)} three institutional investors "
            "table; one fixed member per board"
        ),
        config=config,
    )


def _staged_corporate_action_dataset(dataset_key: str) -> dict[str, Any]:
    """FMP's split and dividend calendars: one fixed member per table.

    One request carries a table's whole window, so completeness is the frozen
    plan's; a row count or a bounded monitor would measure nothing.
    """
    feed = _catalog_feed(dataset_key)
    assert feed.schedule is not None
    expectation = _eod_delivery_expectation(
        mode="incremental",
        market=feed.calendar_market,
        source=feed.provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
    )
    expectation["baseline"]["enabled"] = False
    expectation["record_count"]["action"] = "disabled"
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(dataset_key, currency="USD", delivery_expectation=expectation)
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": feed.calendar_market,
    }
    config["source_precedence"] = [feed.provider]
    return _catalog_dataset(
        dataset_key,
        description=(
            f"Staged {feed.provider} {_contract_label(feed)} split and dividend calendars; "
            "one fixed member per table"
        ),
        config=config,
    )


def _staged_panel_dataset(dataset_key: str) -> dict[str, Any]:
    """Daily panel tables of one publication-time group: one fixed member per table.

    The panel dictionary names the dataset's tables. One request carries a
    table's recent dates, so completeness is the frozen plan's; a row count or
    a bounded monitor would measure nothing.
    """
    feed = _catalog_feed(dataset_key)
    assert feed.schedule is not None
    expectation = _eod_delivery_expectation(
        mode="incremental",
        market=feed.calendar_market,
        source=feed.provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
    )
    expectation["baseline"]["enabled"] = False
    expectation["record_count"]["action"] = "disabled"
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(dataset_key, currency="TWD", delivery_expectation=expectation)
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": feed.calendar_market,
    }
    config["source_precedence"] = [feed.provider]
    return _catalog_dataset(
        dataset_key,
        description=(
            f"Staged {feed.provider} {_contract_label(feed)} daily panel tables; "
            "one fixed member per table of the panel dictionary"
        ),
        config=config,
    )


def _staged_reference_dataset(dataset_key: str, description: str) -> dict[str, Any]:
    """A publisher's index reference documents: one whole document part per plan member.

    The delivery policy does not judge documents by market baselines, so only the
    frozen plan decides completeness.
    """
    feed = _catalog_feed(dataset_key)
    assert feed.schedule is not None
    expectation = _eod_delivery_expectation(
        mode="full_snapshot",
        market=feed.calendar_market,
        source=feed.provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
    )
    expectation["baseline"]["enabled"] = False
    expectation["record_count"]["action"] = "disabled"
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(dataset_key, currency=None, delivery_expectation=expectation)
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": feed.calendar_market,
    }
    config["source_precedence"] = [feed.provider]
    return _catalog_dataset(dataset_key, description=description, config=config)


def _staged_intraday_dataset(dataset_key: str) -> dict[str, Any]:
    """One FinLab intraday dataset: delivered per symbol-day, only inside a daily plan.

    Like every governed dataset it is active from the start; nothing is acquired
    until its own universe baseline is published and the control is started.
    """
    feed = _catalog_feed(dataset_key)
    assert feed.schedule is not None
    expectation = _eod_delivery_expectation(
        mode="incremental",
        market=feed.calendar_market,
        source=feed.provider,
        minimum_count=0,
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
    )
    # Completeness is the frozen plan's, never an aggregate count or a bounded monitor.
    expectation["baseline"]["enabled"] = False
    expectation["record_count"]["action"] = "disabled"
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"] = {"action": "disabled", "expected_sources": []}
    config = _catalog_contract_config(dataset_key, currency="TWD", delivery_expectation=expectation)
    config["full_market"] = {
        "enabled": False,
        "required": True,
        "activation_date": None,
        "calendar_market": feed.calendar_market,
    }
    config["source_precedence"] = [feed.provider]
    return _catalog_dataset(
        dataset_key,
        description=(
            f"Staged {feed.provider} {_contract_label(feed)} intraday feed; "
            "rows are canonical objects, volume in lots"
        ),
        config=config,
    )


DATASETS.extend(
    [
        _staged_intraday_dataset("tw_equity_bar_1m"),
        _staged_intraday_dataset("tw_etf_bar_1m"),
        _staged_intraday_dataset("tw_equity_tick"),
        _staged_intraday_dataset("tw_etf_tick"),
    ]
)

DATASETS.extend(
    [
        # HK contract versions (current v2, accepted v1/v2 so retained v1 raw stays
        # schema-valid) come from the catalog; new FactSet acquisition is separately
        # gated by the explicit HK cutover transaction.
        _staged_eod_dataset("hk_equity_eod", currency=None),
        _staged_eod_dataset("hk_equity_fmp_eod", currency=None),
        _staged_eod_dataset("tw_etf_eod", currency="TWD"),
        _staged_eod_dataset("tw_futures_eod", currency="TWD"),
        _staged_quote_dataset("hk_equity_official_eod"),
        # HSIL index reference documents, read by the HKEX runtime.
        _staged_reference_dataset(
            "hk_index_constituents",
            "Staged hkex index_constituents.v1 HSIL constituent reports (HSI, HSCI): lists, weights, HSICS",
        ),
        _staged_reference_dataset(
            "hk_index_changes",
            "Staged hkex index_constituent_changes.v1 HSIL change workbooks: effective changes per index",
        ),
        # Market indices: one dataset per publication-time group (FMP).
        _staged_eod_dataset("hk_index_eod", currency="HKD"),
        _staged_eod_dataset("us_index_eod", currency="USD"),
        _staged_eod_dataset("us_dollar_index_eod", currency="USD"),
        # US equities, acquired daily from FMP; Twelve Data fills the gaps (#932).
        _shared_rows_eod_dataset(
            "us_equity_fmp_eod",
            currency="USD",
            source_precedence=US_EQUITY_SOURCE_PRECEDENCE,
        ),
        # US equity splits and dividends, FMP's two calendars (#606).
        _staged_corporate_action_dataset("us_corporate_action"),
        # Taiwan market indices: one dataset per exchange (TWSE, TPEx official).
        _staged_eod_dataset("tw_twse_index_eod", currency="TWD"),
        _staged_eod_dataset("tw_tpex_index_eod", currency="TWD"),
        # Three institutional investors tables (TWSE, TPEx official): amounts and shares.
        _staged_flow_dataset("tw_twse_institutional_summary"),
        _staged_flow_dataset("tw_twse_institutional_stock"),
        _staged_flow_dataset("tw_tpex_institutional_summary"),
        _staged_flow_dataset("tw_tpex_institutional_stock"),
        # FinLab daily panel tables, one dataset per publication-time group (#904).
        _staged_panel_dataset("tw_market_panel_early"),
        _staged_panel_dataset("tw_market_panel_late"),
    ]
)


# Only schedule/deadline representation is catalog-owned. Other policies remain
# operator-owned, including disabled monitors and legal delivery slot values.
def _project_schedule(dataset_key: str, config: dict) -> dict:
    result = deepcopy(config)
    feed = next((f for f in acquisition_feeds() if f.dataset_key == dataset_key), None)
    if feed is None or feed.schedule is None:
        return _former_clocks(dataset_key, result)
    expectation = result["delivery_expectation"]
    expectation["schedule"].update(
        slot_id=feed.delivery.slot_id,
        local_time=time.fromisoformat(feed.schedule.local_time).isoformat(),
        timezone=feed.schedule.timezone,
        target_date_lag_days=feed.schedule.target_date_lag_days,
        expected_sources=[feed.provider],
    )
    if feed.bounded_monitor.deadline is not None:
        policy = feed.bounded_monitor.deadline
        expectation["missing_delivery"].update(
            deadline_local_time=time.fromisoformat(policy.local_time).isoformat(),
            deadline_timezone=policy.timezone,
            deadline_day_offset=policy.trade_date_day_offset,
        )
    return result


def _former_clocks(dataset_key: str, config: dict) -> dict:
    """A dataset the catalog no longer acquires daily keeps the clocks it last had.

    The schedule inspection still judges its row (``us_equity_eod`` since #932), so
    seed keeps restoring that revision's targets as it did while the catalog held them.
    """
    target = migration_module().FEEDS.get(dataset_key)
    if target is None:
        return config
    provider, zone, clock, _, deadline, offset = target
    expectation = config["delivery_expectation"]
    expectation["schedule"].update(
        local_time=clock, timezone=zone, target_date_lag_days=0, expected_sources=[provider]
    )
    if deadline is not None:
        expectation["missing_delivery"].update(
            deadline_local_time=deadline,
            deadline_timezone="Asia/Taipei",
            deadline_day_offset=offset,
        )
    return config


def _switched_off(dataset_key: str, config: dict) -> dict:
    """A new database's default for such a dataset: nothing is scheduled or monitored.

    An existing row keeps what it holds; a dataset with Full state is monitored through
    its plans either way.
    """
    acquired = any(feed.dataset_key == dataset_key for feed in acquisition_feeds())
    if acquired or dataset_key not in migration_module().FEEDS:
        return config
    expectation = config["delivery_expectation"]
    expectation["schedule"]["enabled"] = False
    expectation["missing_delivery"].update(action="disabled", expected_sources=[])
    return config


for _dataset in DATASETS:
    _dataset["config"] = _switched_off(
        _dataset["dataset_key"], _project_schedule(_dataset["dataset_key"], _dataset["config"])
    )


_LEGACY_CONFIG_KEYS = {
    "source_format",
    "field_mapping",
    "data_path",
    "symbol_field",
    "name_field",
    "source_field",
    "identifier_field",
    "identifier_type",
}
_CONTRACT_CONFIG_KEYS = {
    "schema_id",
    "accepted_schema_versions",
    "current_schema_version",
    "schema_enforcement",
    "allowed_sources",
    "defaults",
}


def _merge_operator_config(
    dataset_key: str,
    seed_config: dict,
    existing_config: dict | None,
) -> dict:
    """Apply seed declarations while retaining operator-owned policy metadata.

    Contract discriminators/defaults are authoritative seed values.  Delivery
    policy and governance are recursively merged with existing values winning,
    so an operator override survives a repeatable seed.  Retired provider
    mapping keys (and the old minute universe limit key) are always removed.
    """
    merged = deepcopy(seed_config)
    if not isinstance(existing_config, dict):
        return merged

    migration = migration_module()
    if dataset_key in migration.FEEDS and any(
        field in existing_config.get("delivery_expectation", {})
        for field in ("schedule", "missing_delivery")
    ):
        status, _ = migration.project_config(dataset_key, existing_config)
        if status == "unknown_difference":
            raise ValueError(f"Unknown schedule differences: {dataset_key}")

    def merge_mapping(defaults: dict, overrides: dict) -> dict:
        result = deepcopy(defaults)
        for key, value in overrides.items():
            if isinstance(result.get(key), dict) and isinstance(value, dict):
                result[key] = merge_mapping(result[key], value)
            else:
                result[key] = deepcopy(value)
        return result

    for key, value in existing_config.items():
        if key in _LEGACY_CONFIG_KEYS or key in _CONTRACT_CONFIG_KEYS:
            continue
        if key == "governance" and isinstance(value, dict):
            governance = dict(value)
            governance.pop("universe_symbol_limit", None)
            merged[key] = merge_mapping(merged.get(key, {}), governance)
            continue
        if key == "delivery_expectation" and isinstance(value, dict):
            merged[key] = merge_mapping(merged.get(key, {}), value)
            if "missing_delivery" in value:
                merged[key]["missing_delivery"] = deepcopy(value["missing_delivery"])
            continue
        merged[key] = deepcopy(value)

    # Operator overrides must never resurrect a retired acquisition provider.
    for name in ("schedule", "missing_delivery"):
        policy = merged.get("delivery_expectation", {}).get(name, {})
        sources = policy.get("expected_sources", [])
        if "shioaji" in sources:
            policy["expected_sources"] = [source for source in sources if source != "shioaji"]
            if not policy["expected_sources"]:
                if name == "schedule":
                    policy["enabled"] = False
                else:
                    policy["action"] = "disabled"
    return _project_schedule(dataset_key, merged)


# Clocks of different timezones are ordered as instants on one fixed local day;
# feeds sharing a timezone keep their wall-clock order, wherever seed runs.
_CLOCK_REFERENCE_DATE = date(2026, 1, 15)


def earliest_feed(feeds: list[FeedDefinition]) -> FeedDefinition:
    """The feed whose scheduled start comes first, ties broken by dataset."""

    def start(feed: FeedDefinition) -> tuple[datetime, str]:
        assert feed.schedule is not None
        local = datetime.combine(
            _CLOCK_REFERENCE_DATE,
            time.fromisoformat(feed.schedule.local_time),
            ZoneInfo(feed.schedule.timezone),
        )
        return local.astimezone(timezone.utc), feed.dataset_key

    return min(feeds, key=start)


async def seed_datasets(session: AsyncSession) -> None:
    """Upsert bounded feeds and inactive new full-market declarations."""
    logger.info("Seeding supported datasets: %s", ", ".join(SUPPORTED_DATASETS))
    # Validate the complete projection before seed can overwrite any clocks.
    report, _, _ = await session.run_sync(
        lambda sync: migration_module().inspect(sync.connection(), lock=True)
    )
    unknown = [row["key"] for row in report if row["status"] == "unknown_difference"]
    if unknown:
        raise ValueError("Unknown schedule differences: " + ", ".join(unknown))
    for dataset in DATASETS:
        existing = await session.get(DatasetRegistry, dataset["dataset_key"])
        if existing is None:
            session.add(
                DatasetRegistry(
                    dataset_key=dataset["dataset_key"],
                    name=dataset["name"],
                    description=dataset["description"],
                    asset_class=dataset["asset_class"],
                    market=dataset["market"],
                    frequency=dataset["frequency"],
                    is_active=dataset["is_active"],
                    config=deepcopy(dataset["config"]),
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            continue

        existing.name = dataset["name"]
        existing.description = dataset["description"]
        existing.asset_class = dataset["asset_class"]
        existing.market = dataset["market"]
        existing.frequency = dataset["frequency"]
        if dataset["dataset_key"] not in {
            "hk_equity_eod",
            "hk_equity_fmp_eod",
            "hk_equity_official_eod",
            "hk_index_constituents",
            "hk_index_changes",
            "hk_index_eod",
            "us_index_eod",
            "us_dollar_index_eod",
            "us_equity_fmp_eod",
            "us_corporate_action",
            "tw_twse_index_eod",
            "tw_tpex_index_eod",
            "tw_twse_institutional_summary",
            "tw_twse_institutional_stock",
            "tw_tpex_institutional_summary",
            "tw_tpex_institutional_stock",
            "tw_market_panel_early",
            "tw_market_panel_late",
            "tw_etf_eod",
            "tw_futures_eod",
        }:
            existing.is_active = dataset["is_active"]
        existing.config = _merge_operator_config(
            dataset["dataset_key"],
            dataset["config"],
            existing.config,
        )
        existing.updated_at = utc_now()
    await session.flush()
    for provider in sorted({feed.provider for feed in acquisition_feeds()}):
        feeds = [feed for feed in acquisition_feeds() if feed.provider == provider]
        # The control shows when the provider's day starts: its earliest feed.
        feed = earliest_feed(feeds)
        assert feed.schedule is not None
        datasets = [item.dataset_key for item in feeds]
        slot = feed.delivery.slot_id
        clock = time.fromisoformat(feed.schedule.local_time)
        zone = feed.schedule.timezone
        key = scheduler_key(provider)
        await session.execute(
            insert(SchedulerControl)
            .values(
                scheduler_key=key,
                provider=provider,
                execution_profile="full_market",
                slot_id=slot,
                scheduled_local_time=clock,
                timezone=zone,
                desired_state="stopped",
                observed_state="stopped",
                revision=1,
            )
            .on_conflict_do_update(
                index_elements=["scheduler_key"],
                set_={"slot_id": slot, "scheduled_local_time": clock, "timezone": zone},
                where=SchedulerControl.retired_at.is_(None),
            )
        )
        for dataset_key in datasets:
            await session.execute(
                insert(SchedulerDataset)
                .values(
                    scheduler_key=key,
                    dataset_key=dataset_key,
                )
                .on_conflict_do_nothing()
            )
    await _seed_complement_controls(session)
    await session.commit()
    logger.info("Seeded %d datasets", len(DATASETS))


async def _seed_complement_controls(session: AsyncSession) -> None:
    """Keep a control for a provider whose feeds the catalog no longer acquires daily.

    Its historical work (the gap backfills of #932) is authorized through the
    provider's control (``historical_backfill._provider_scope_active``), and its daily
    consumer still reports to it. An existing row is the operator's and is left as it
    is; a new database gets the clock the schedule inspection expects of it.
    """
    acquiring = {feed.provider for feed in acquisition_feeds()}
    inspected = migration_module().CONTROLS
    for provider in sorted(inspected.keys() - acquiring):
        feeds = [
            feed
            for feed in provider_catalog().feeds
            if feed.provider == provider and feed.capabilities.source
        ]
        if not feeds:
            continue
        zone, clock, _ = inspected[provider]
        key = scheduler_key(provider)
        await session.execute(
            insert(SchedulerControl)
            .values(
                scheduler_key=key,
                provider=provider,
                execution_profile="full_market",
                slot_id=feeds[0].delivery.slot_id,
                scheduled_local_time=time.fromisoformat(clock),
                timezone=zone,
                desired_state="stopped",
                observed_state="stopped",
                revision=1,
            )
            .on_conflict_do_nothing()
        )
        for feed in feeds:
            await session.execute(
                insert(SchedulerDataset)
                .values(scheduler_key=key, dataset_key=feed.dataset_key)
                .on_conflict_do_nothing()
            )


async def main() -> None:
    """Create the local schema and seed supported registry rows."""
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    async_session = async_sessionmaker(engine, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE SCHEMA IF NOT EXISTS raw"))
        await conn.run_sync(Base.metadata.create_all)
    async with async_session() as session:
        await seed_datasets(session)
    await engine.dispose()
    logger.info("Database seeding completed")


if __name__ == "__main__":
    asyncio.run(main())
