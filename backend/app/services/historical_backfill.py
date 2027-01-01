"""Durable, provider-neutral historical backfill control plane.

The backend only validates and leases work.  Fetcher owns credentials and
acquisition, then submits data through the normal raw-first Source ingest API.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import String, cast, func, literal, literal_column, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import Label

from app.models.canonical import (
    CorporateActionPublication,
    ExchangeDailyQuote,
    Instrument,
    IntradayPartition,
    MarketDataEOD,
)
from app.models.institutional_flow import InstitutionalFlowPublication
from app.models.provider_work import DEFAULT_LANE
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPlan,
    DatasetRegistry,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
    IngestionRun,
    SchedulerControl,
    SchedulerDataset,
    UniverseMember,
    UniverseMemberListing,
    UniverseRelease,
    UniverseSupplement,
)
from app.schemas.eod_completion import EODCompletionEvidence
from app.schemas.historical_backfill import HistoricalResultEvidence
from app.schemas.ingress import (
    CorporateActionCalendarIngressRequest,
    ExchangeDailyQuoteIngressRequest,
    InstitutionalFlowStockIngressRequest,
    InstitutionalFlowSummaryIngressRequest,
    IntradayMonthIngressRequest,
    IntradayPartitionIngressRequest,
    MarketEODIngressRequest,
    MarketEODIngressRequestV2,
    month_end,
    row_trade_dates,
)
from app.services.effective_calendar import effective_days, execution_policy, market_timezone
from app.services.feed_schedule import data_ready_at
from app.services.provider_metadata import (
    acquisition_feed,
    calendar_required,
    catalog_feed,
    dataset_calendar_market,
    historical_cohort,
    historical_lookback_days,
    other_lane_datasets,
    provider_catalog,
    work_lane,
)
from app.services.universe_supplement import latest_supplement
from app.utils import utc_now, uuid7

if TYPE_CHECKING:
    from app.services.full_market import MemberState

# New-request admission only. Retired providers' requests, receipts and query
# paths remain available independently of this installed-executor inventory.
CAPABILITIES: dict[tuple[str, str], str] = {
    (feed.provider, feed.dataset_key): feed.capabilities.historical
    for feed in provider_catalog().feeds
    if feed.capabilities.historical != "unsupported"
}
STAGING_MAX_BACKFILL_DAYS = 31
PRODUCTION_MAX_BACKFILL_DAYS = 366
# One request spans at most this many calendar days even when its feed reaches further
# back: creation binds every date in one transaction behind Cloudflare's timeout, and
# deep history is submitted as consecutive segments (#754).
MAX_REQUEST_SPAN_DAYS = PRODUCTION_MAX_BACKFILL_DAYS
# Compatibility for existing staging callers; production uses the target-aware helper.
MAX_BACKFILL_DAYS = STAGING_MAX_BACKFILL_DAYS
# Cutoffs follow each feed's calendar market, matching the Fetcher clock; one
# provider's feeds may sit in different markets.
FEED_TIMEZONES: dict[tuple[str, str], str] = {
    (feed.provider, feed.dataset_key): market_timezone(feed.calendar_market).key
    for feed in provider_catalog().feeds
}
# Retired providers without catalog feeds; existing TW minute requests stay readable.
RETIRED_PROVIDER_TIMEZONES = {"shioaji": market_timezone("TW").key}


def _max_backfill_days(provider: str | None = None, dataset_key: str | None = None) -> int:
    """The latest calendar days a request may reach; a feed may extend production's."""
    if provider == "shioaji":
        return STAGING_MAX_BACKFILL_DAYS
    if os.getenv("APP_ENVIRONMENT", "staging").strip().lower() != "production":
        return STAGING_MAX_BACKFILL_DAYS
    extended = (
        historical_lookback_days(provider, dataset_key)
        if provider is not None and dataset_key is not None
        else None
    )
    return extended or PRODUCTION_MAX_BACKFILL_DAYS


def _supports_backfill(provider: str, dataset_key: str) -> bool:
    return (provider, dataset_key) in CAPABILITIES


async def _provider_scope_active(db: AsyncSession, provider: str, dataset_key: str) -> bool:
    """The provider's control covers the dataset.

    A feed acquired daily is bound to its provider's control. One that only accepts
    historical deliveries (#852) is bound to none, so its provider's control serves it.
    """
    statement = select(SchedulerControl.scheduler_key).where(SchedulerControl.provider == provider)
    if acquisition_feed(provider, dataset_key) is not None:
        statement = statement.join(
            SchedulerDataset, SchedulerDataset.scheduler_key == SchedulerControl.scheduler_key
        ).where(SchedulerDataset.dataset_key == dataset_key)
    else:
        statement = statement.where(SchedulerControl.retired_at.is_(None))
    return (await db.execute(statement.limit(1))).scalar_one_or_none() is not None


class HistoricalBackfillError(ValueError):
    pass


class HistoricalBackfillScopeError(HistoricalBackfillError):
    """A member scope the feed lacks; ``reason`` is the preview's stable code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


MAX_COHORT_MEMBERS = 10000
_COHORT_FIELDS = (
    "member_key",
    "symbol",
    "provider_symbol",
    "exchange",
    "currency",
    "asset_class",
    "classification",
    "mapping_status",
    "raw_evidence_ref",
)
_MEMBER_COLUMNS = tuple(getattr(UniverseMember, field) for field in _COHORT_FIELDS)


# Frozen request snapshot labels. ``current_hkex`` is the wire name of a
# ``current_release`` cohort that the Fetcher executor checks.
DATED_RELEASE_SNAPSHOT = "full_release"
CURRENT_RELEASE_SNAPSHOT = "current_hkex"


# A month backfill (#731): each item is one calendar month of an intraday feed, and
# every symbol's month is delivered at once (``intraday_partition.v2``) and written
# straight into its month object. It is not bound by the lookback window.
MONTH_GRANULARITY = "month"
MONTH_CONTRACT_VERSION = 2
MAX_MONTH_REQUEST_MONTHS = 60


def month_request(request: HistoricalBackfillRequest) -> bool:
    """A request whose items are calendar months of history, not single dates."""
    snapshot = request.universe_snapshot
    return isinstance(snapshot, dict) and snapshot.get("granularity") == MONTH_GRANULARITY


def _not_month_request():
    """SQL form of ``not month_request``: date requests keep their expiry window."""
    return func.coalesce(
        HistoricalBackfillRequest.universe_snapshot["granularity"].astext, ""
    ) != literal(MONTH_GRANULARITY)


async def stored_month_days(
    db: AsyncSession, item: HistoricalBackfillItem, members: list[dict]
) -> dict[str, list[str]]:
    """Each member's frozen days of the month already stored, read at claim.

    Only a hint for what to skip: a day stored again is an unchanged write, and
    completion is decided by what the month's deliveries wrote.
    """
    month = (item.calendar_snapshot or {}).get("month") or {}
    days = set(month.get("days", []))
    symbols = {member["symbol"]: member["member_key"] for member in members}
    if not days or not symbols:
        return {}
    rows = await db.execute(
        select(IntradayPartition.symbol, IntradayPartition.trade_date).where(
            IntradayPartition.dataset_key == item.request.dataset_key,
            IntradayPartition.trade_date.between(
                date.fromisoformat(month["start"]), date.fromisoformat(month["end"])
            ),
            IntradayPartition.symbol.in_(sorted(symbols)),
        )
    )
    stored: dict[str, list[str]] = {}
    for symbol, trade_date in rows:
        if trade_date.isoformat() in days:
            stored.setdefault(symbols[symbol], []).append(trade_date.isoformat())
    return {key: sorted(values) for key, values in sorted(stored.items())}


def member_cohort(request: HistoricalBackfillRequest) -> bool:
    """A request whose dates are each bound to the Full release that applied to them."""
    snapshot = request.universe_snapshot
    return isinstance(snapshot, dict) and snapshot.get("cohort") == DATED_RELEASE_SNAPSHOT


def current_release_cohort(request: HistoricalBackfillRequest) -> bool:
    """A request bound as a whole to the release current at its creation."""
    snapshot = request.universe_snapshot
    return isinstance(snapshot, dict) and snapshot.get("cohort") == CURRENT_RELEASE_SNAPSHOT


def eod_cohort(request: HistoricalBackfillRequest) -> bool:
    """Requests completed by per-member EOD evidence instead of one Source run."""
    return current_release_cohort(request) or member_cohort(request)


def futures_report_feed(provider: str, dataset_key: str) -> bool:
    """Feeds whose historical dates complete by a futures report's row evidence."""
    feed = catalog_feed(provider, dataset_key)
    return feed is not None and feed.contract.schema_id == "futures_eod"


def member_evidence_feed(provider: str, dataset_key: str) -> bool:
    """Feeds whose historical deliveries are validated against a frozen member cohort."""
    return historical_cohort(provider, dataset_key) in {"dated_release", "current_release"}


# Items with nothing to fetch: a closed market day, or a selection that left the
# date no member (#731).
SKIPPED_ITEM_STATUSES = frozenset({"skipped_calendar", "skipped_no_members"})
# A chosen symbol list stays small: it names gaps an operator found, not a universe.
MAX_SELECTED_SYMBOLS = 200


# A request's member scope (#827): a date's gaps (the default), a chosen symbol
# list, or every member of the date's cohort.
MemberScope = Literal["gaps", "symbols", "all"]


# Member-keyed contracts whose historical dates can fetch only their gaps (#827).
_DAILY_SELECTION_SCHEMAS = frozenset(
    {
        "market_eod",
        "exchange_daily_quote",
        "institutional_flow_summary",
        "institutional_flow_stock",
        # FMP's split and dividend tables, one stored fetch per table and day (#606).
        "corporate_action_calendar",
    }
)
# One fixed member per date (an index or an exchange's table): a date is a gap or
# not as a whole, so a symbol list has nothing to choose.
_SINGLE_MEMBER_PROVIDERS = frozenset({"twse", "tpex"})
# Fixed table members, not symbols: a symbol list has nothing to choose either.
_TABLE_MEMBER_SCHEMAS = frozenset({"corporate_action_calendar"})


def member_selection_feed(provider: str, dataset_key: str) -> bool:
    """Feeds whose dates can fetch only their gaps or a chosen symbol list.

    Intraday feeds (#731) and every daily feed whose dates freeze a member list,
    its own date's release or the current one (#827). TAIFEX futures learn their
    members from the date's report, so their dates always fetch it whole.
    """
    feed = catalog_feed(provider, dataset_key)
    if feed is None:
        return False
    if feed.contract.schema_id == "intraday_partition":
        return True
    return feed.contract.schema_id in _DAILY_SELECTION_SCHEMAS and historical_cohort(
        provider, dataset_key
    ) in {"dated_release", "current_release"}


def symbol_selection_feed(provider: str, dataset_key: str) -> bool:
    """Selection feeds that also take a chosen symbol list."""
    feed = catalog_feed(provider, dataset_key)
    return (
        member_selection_feed(provider, dataset_key)
        and provider not in _SINGLE_MEMBER_PROVIDERS
        and feed is not None
        and feed.contract.schema_id not in _TABLE_MEMBER_SCHEMAS
    )


def full_refetch_feed(provider: str, dataset_key: str) -> bool:
    """Selection feeds that may still fetch every member, to replace stored values.

    A daily value can be a provider's preliminary one or need a correction, so a
    daily feed keeps the whole-cohort scope. An intraday day FinLab published never
    changes, so fetching a stored one again would only spend quota and hours.
    """
    feed = catalog_feed(provider, dataset_key)
    return (
        member_selection_feed(provider, dataset_key)
        and feed is not None
        and feed.contract.schema_id != "intraday_partition"
    )


def resolve_member_scope(
    provider: str, dataset_key: str, symbols: list[str] | None, member_scope: str | None
) -> MemberScope | None:
    """The request's scope, or ``None`` for a feed that always fetches its whole cohort.

    Raises ``HistoricalBackfillError`` with a stable reason for a scope the feed lacks.
    """
    if member_scope not in (None, "gaps", "symbols", "all"):
        raise HistoricalBackfillScopeError(
            "member_scope_invalid", "member_scope must be gaps, symbols or all"
        )
    selecting = member_selection_feed(provider, dataset_key)
    if symbols:
        if not symbol_selection_feed(provider, dataset_key):
            raise HistoricalBackfillScopeError(
                "symbols_unsupported", "a symbol list applies only to feeds that select members"
            )
        if member_scope not in (None, "symbols"):
            raise HistoricalBackfillScopeError(
                "symbols_scope_conflict", "a symbol list needs the symbols scope"
            )
        return "symbols"
    if member_scope == "symbols":
        raise HistoricalBackfillScopeError("symbols_required", "the symbols scope needs symbols")
    if not selecting:
        if member_scope == "gaps":
            raise HistoricalBackfillScopeError(
                "gaps_unsupported", "this feed fetches its whole cohort on every date"
            )
        return None
    if member_scope == "all" and (
        (provider == "factset" and acquisition_feed(provider, dataset_key) is None)
        or not full_refetch_feed(provider, dataset_key)
    ):
        raise HistoricalBackfillScopeError(
            "full_refetch_unsupported",
            "FactSet only fills gaps"
            if provider == "factset"
            else "an intraday feed fetches only gaps or chosen symbols",
        )
    return "all" if member_scope == "all" else "gaps"


def _scope_error(
    provider: str, dataset_key: str, symbols: list[str] | None, member_scope: str | None
) -> str | None:
    try:
        resolve_member_scope(provider, dataset_key, symbols, member_scope)
    except HistoricalBackfillScopeError as exc:
        return exc.reason
    return None


def _selection(scope: MemberScope | None, symbols: list[str] | None) -> dict | None:
    if scope == "symbols":
        return {"mode": "symbols", "symbols": symbols}
    if scope == "gaps":
        return {"mode": "gaps"}
    return None


def request_selection(request: HistoricalBackfillRequest) -> dict | None:
    """The member selection a request froze, or ``None`` when it fetches every member."""
    snapshot = request.universe_snapshot
    selection = snapshot.get("selection") if isinstance(snapshot, dict) else None
    return selection if isinstance(selection, dict) else None


def request_symbols(request: HistoricalBackfillRequest) -> list[str] | None:
    """The symbol list a request was created with, or ``None``."""
    snapshot = request.universe_snapshot
    selection = snapshot.get("selection") if isinstance(snapshot, dict) else None
    if isinstance(selection, dict) and selection.get("mode") == "symbols":
        return list(selection["symbols"])
    return None


async def _known_days(
    db: AsyncSession, *, provider: str, dataset_key: str, day: date
) -> tuple[set[str], set[str]]:
    """Symbols with a stored day, and member keys already proven untraded on it.

    The daily plan's no-data members (FinLab's ``no_trades`` and the daily bar's
    corroboration) and an earlier historical date's no-data proof both count.
    """
    from app.services.full_market import historical_no_data

    stored = set(
        await db.scalars(
            select(IntradayPartition.symbol).where(
                IntradayPartition.dataset_key == dataset_key,
                IntradayPartition.trade_date == day,
            )
        )
    )
    no_data = set(
        await db.scalars(
            select(DailyDeliveryMember.member_key)
            .join(DailyDeliveryPlan, DailyDeliveryPlan.plan_id == DailyDeliveryMember.plan_id)
            .where(
                DailyDeliveryPlan.provider == provider,
                DailyDeliveryPlan.dataset_key == dataset_key,
                DailyDeliveryPlan.trade_date == day,
                DailyDeliveryPlan.execution_profile == "full_market",
                DailyDeliveryMember.outcome == "no_data",
            )
        )
    )
    no_data |= await historical_no_data(
        db, provider=provider, dataset_key=dataset_key, trade_date=day
    )
    return stored, no_data


async def _written_symbols(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    days: list[date],
    symbols: Collection[str],
) -> dict[date, set[str]]:
    """Each date's ``symbols`` whose canonical row this provider wrote, in one query.

    An institutional flow feed's symbols are its boards: an exchange's table for
    the day is one publication per board. A corporate action feed's symbols are its
    calendar tables, one stored fetch per table and day.
    """
    dataset = await db.get(DatasetRegistry, dataset_key)
    feed = catalog_feed(provider, dataset_key)
    if dataset is None or feed is None:
        raise HistoricalBackfillError("dataset is not active")
    written: dict[date, set[str]] = {day: set() for day in days}
    if not days or not symbols:
        return written
    schema_id = feed.contract.schema_id
    if schema_id in {"institutional_flow_summary", "institutional_flow_stock"}:
        rows = await db.execute(
            select(
                InstitutionalFlowPublication.trade_date, InstitutionalFlowPublication.board
            ).where(
                InstitutionalFlowPublication.kind == schema_id.rsplit("_", 1)[1],
                InstitutionalFlowPublication.trade_date.in_(sorted(set(days))),
                InstitutionalFlowPublication.source == provider,
                InstitutionalFlowPublication.board.in_(sorted(symbols)),
            )
        )
    elif schema_id == "corporate_action_calendar":
        rows = await db.execute(
            select(
                CorporateActionPublication.trade_date, CorporateActionPublication.table_name
            ).where(
                CorporateActionPublication.trade_date.in_(sorted(set(days))),
                CorporateActionPublication.source == provider,
                CorporateActionPublication.table_name.in_(sorted(symbols)),
            )
        )
    else:
        table: type[MarketDataEOD] | type[ExchangeDailyQuote] = (
            ExchangeDailyQuote if schema_id == "exchange_daily_quote" else MarketDataEOD
        )
        rows = await db.execute(
            select(table.trade_date, Instrument.symbol)
            .join(table, table.instrument_id == Instrument.instrument_id)
            .where(
                table.trade_date.in_(sorted(set(days))),
                *(
                    ()
                    if dataset_key in {"hk_equity_fmp_eod", "hk_equity_eod"}
                    else (table.source == provider,)
                ),
                Instrument.market == dataset.market,
                Instrument.asset_class == dataset.asset_class,
                Instrument.symbol.in_(sorted(symbols)),
            )
        )
    for day, symbol in rows:
        written[day].add(symbol)
    return written


@dataclass(frozen=True)
class _RangeStored:
    """Stored-row evidence a preview reads once for its whole range (#963)."""

    # Each date's candidate symbols whose canonical row this provider wrote.
    written: dict[date, set[str]]
    # Symbols a live record renamed by the last date; no other symbol can have moved.
    renamed: frozenset[str]


async def _range_stored(
    db: AsyncSession, *, provider: str, dataset_key: str, candidates: dict[date, list[dict]]
) -> _RangeStored | None:
    """Stored-row evidence for dates that judge gaps by stored rows, read once (#963).

    Only a feed that refetches whole dates reads stored rows member by member;
    the other feeds keep their own per-date evidence.
    """
    if not candidates or not full_refetch_feed(provider, dataset_key):
        return None
    from app.services.symbol_changes import renamed_symbols

    dataset = await db.get(DatasetRegistry, dataset_key)
    if dataset is None:
        raise HistoricalBackfillError("dataset is not active")
    written = await _written_symbols(
        db,
        provider=provider,
        dataset_key=dataset_key,
        days=list(candidates),
        symbols={member["symbol"] for members in candidates.values() for member in members},
    )
    renamed = await renamed_symbols(
        db, market=dataset.market, asset_class=dataset.asset_class, on=max(candidates)
    )
    return _RangeStored(written, frozenset(renamed))


async def _resolved_eod_members(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    day: date,
    plan: DailyDeliveryPlan | None,
    candidates: list[dict],
    range_stored: _RangeStored | None = None,
) -> set[str]:
    """Member keys a daily date already has a result for (#827).

    A member is resolved when the date has its canonical row written by this
    provider, when a no-data proof exists (the plan's own, an exchange halt, the
    daily bar's corroboration, or an earlier historical date's), or when it is
    known the provider cannot supply it. The date's daily plan classifies its
    members exactly as Full delivery does; a member outside the plan, and every
    member of a date without one, counts by its stored row, historical proof,
    the exchange feed's own halt record that completion would cite (#849), and
    its row under the symbol an Owner record says it changed to (#919).
    ``range_stored`` is the evidence a caller read for a whole range at once (#963).
    """
    from app.services.full_market import LISTING_SCHEMAS, historical_no_data

    dataset = await db.get(DatasetRegistry, dataset_key)
    feed = catalog_feed(provider, dataset_key)
    if dataset is None or feed is None:
        raise HistoricalBackfillError("dataset is not active")
    by_symbol = {member["symbol"]: member["member_key"] for member in candidates}
    schema_id = feed.contract.schema_id
    if range_stored is not None and day in range_stored.written:
        written = range_stored.written[day] & by_symbol.keys()
    else:
        written = (
            await _written_symbols(
                db, provider=provider, dataset_key=dataset_key, days=[day], symbols=by_symbol
            )
        )[day]
    resolved = {by_symbol[symbol] for symbol in written}
    resolved |= await historical_no_data(
        db, provider=provider, dataset_key=dataset_key, trade_date=day
    )
    if plan is not None:
        resolved |= {
            state.member.member_key
            for state in await _plan_states(
                db, plan, {member["member_key"] for member in candidates} - resolved
            )
            if state.state in {"data", "no_data", "unavailable"}
        }
    # A member the exchange's own feed recorded halted or not trading is cited at
    # completion (#735, #825); without a daily plan nothing above sees that proof,
    # so the date would ask the provider again for a row it never has (#849).
    unresolved = {member["member_key"] for member in candidates} - resolved
    if unresolved:
        from app.services.official_halts import official_halts

        resolved |= set(
            await official_halts(
                db, provider=provider, dataset_key=dataset_key, trade_date=day, keys=unresolved
            )
        )
    # A member the complement feed wrote counts as data, as the plan counts it (#852).
    unresolved = {member["member_key"] for member in candidates} - resolved
    if unresolved:
        from app.services.complement_feeds import complement_written

        resolved |= await complement_written(
            db, provider=provider, dataset_key=dataset_key, trade_date=day, keys=unresolved
        )
    # A member that traded under the symbol it changed to has its row there (#919).
    unresolved = {member["member_key"] for member in candidates} - resolved
    moved = {
        symbol: key
        for symbol, key in by_symbol.items()
        if key in unresolved and (range_stored is None or symbol in range_stored.renamed)
    }
    if moved and schema_id in LISTING_SCHEMAS:
        resolved |= await _renamed_keys(
            db,
            market=dataset.market,
            asset_class=dataset.asset_class,
            schema_id=schema_id,
            by_symbol=moved,
            day=day,
        )
    return resolved


async def _plan_states(
    db: AsyncSession, plan: DailyDeliveryPlan, keys: Collection[str]
) -> list[MemberState]:
    """The plan's states of only these members (#966).

    A member's state depends only on its own rows and records, so the subset
    classifies exactly as it would inside the whole plan; a member a stored row
    already resolved costs nothing.
    """
    from app.services.full_market import classify_plan

    if not keys:
        return []
    members = list(
        (
            await db.scalars(
                select(DailyDeliveryMember)
                .where(
                    DailyDeliveryMember.plan_id == plan.plan_id,
                    DailyDeliveryMember.member_key.in_(sorted(keys)),
                )
                .order_by(DailyDeliveryMember.member_key)
            )
        ).all()
    )
    return await classify_plan(db, plan, members) if members else []


async def _renamed_keys(
    db: AsyncSession,
    *,
    market: str,
    asset_class: str,
    schema_id: str,
    by_symbol: dict[str, str],
    day: date,
) -> set[str]:
    from app.services.symbol_changes import renamed_with_rows

    renamed = await renamed_with_rows(
        db,
        market=market,
        asset_class=asset_class,
        table=ExchangeDailyQuote if schema_id == "exchange_daily_quote" else MarketDataEOD,
        symbols=list(by_symbol),
        on=day,
    )
    return {by_symbol[symbol] for symbol in renamed}


async def _complement_resolved(
    db: AsyncSession,
    *,
    primary: tuple[str, str],
    day: date,
    plan: DailyDeliveryPlan | None,
    candidates: list[dict],
) -> set[str]:
    """Primary members a complement date need not fetch (#852).

    A member is resolved when the date already has its row, whichever feed wrote it,
    or when the primary feed proved it had no trading. A member the primary cannot
    supply (a mapping gap, a listing never served) is exactly what the complement is
    for, so the primary's ``unavailable`` stays a gap here.
    """
    from app.services.full_market import LISTING_SCHEMAS, historical_no_data

    provider, dataset_key = primary
    feed = catalog_feed(provider, dataset_key)
    if feed is None:
        raise HistoricalBackfillError("dataset is not active")
    by_symbol = {member["symbol"]: member["member_key"] for member in candidates}
    written = set(
        await db.scalars(
            select(Instrument.symbol)
            .join(MarketDataEOD, MarketDataEOD.instrument_id == Instrument.instrument_id)
            .where(
                MarketDataEOD.trade_date == day,
                Instrument.market == feed.market,
                Instrument.asset_class == feed.asset_class,
                Instrument.symbol.in_(sorted(by_symbol)),
            )
        )
    )
    resolved = {by_symbol[symbol] for symbol in written}
    resolved |= await historical_no_data(
        db, provider=provider, dataset_key=dataset_key, trade_date=day
    )
    if plan is not None:
        resolved |= {
            state.member.member_key
            for state in await _plan_states(
                db, plan, {member["member_key"] for member in candidates} - resolved
            )
            if state.state == "no_data"
        }
    # The primary's member that changed its symbol has the row under the new one (#919).
    unresolved = {member["member_key"] for member in candidates} - resolved
    if unresolved and feed.contract.schema_id in LISTING_SCHEMAS:
        resolved |= await _renamed_keys(
            db,
            market=feed.market,
            asset_class=feed.asset_class,
            schema_id=feed.contract.schema_id,
            by_symbol={s: key for s, key in by_symbol.items() if key in unresolved},
            day=day,
        )
    return resolved


async def _select_members(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    day: date,
    candidates: list[dict],
    symbols: list[str] | None,
    plan: DailyDeliveryPlan | None = None,
    primary: tuple[str, str] | None = None,
    range_stored: _RangeStored | None = None,
) -> list[str]:
    """The member keys a date fetches: the chosen symbols, else the date's gaps.

    ``primary`` is the feed whose plan and release the date borrowed, if it did.
    ``range_stored`` is stored-row evidence read with the rest of a range (#963).
    """
    if symbols is not None:
        chosen = set(symbols)
        # FactSet is a manual gap filler even when symbols are named explicitly.
        candidates = [member for member in candidates if member["member_key"] in chosen]
        if (provider, dataset_key) != ("factset", "hk_equity_eod"):
            return sorted(member["member_key"] for member in candidates)
    if primary is not None:
        resolved = await _complement_resolved(
            db, primary=primary, day=day, plan=plan, candidates=candidates
        )
        return sorted(
            member["member_key"] for member in candidates if member["member_key"] not in resolved
        )
    if full_refetch_feed(provider, dataset_key):
        resolved = await _resolved_eod_members(
            db,
            provider=provider,
            dataset_key=dataset_key,
            day=day,
            plan=plan,
            candidates=candidates,
            range_stored=range_stored,
        )
        return sorted(
            member["member_key"] for member in candidates if member["member_key"] not in resolved
        )
    stored, no_data = await _known_days(db, provider=provider, dataset_key=dataset_key, day=day)
    return sorted(
        member["member_key"]
        for member in candidates
        if member["symbol"] not in stored and member["member_key"] not in no_data
    )


def _cohort_digest(members: list[dict]) -> str:
    return hashlib.sha256(
        json.dumps(members, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


_MemberRow = tuple[dict, date | None]


async def _release_rows(db: AsyncSession, release_id: UUID) -> list[_MemberRow]:
    """Mapped release members in member order, each with its listing date if stated."""
    rows = await db.execute(
        select(*_MEMBER_COLUMNS, UniverseMemberListing.listed_date)
        .outerjoin(
            UniverseMemberListing, UniverseMemberListing.member_id == UniverseMember.member_id
        )
        .where(
            UniverseMember.release_id == release_id,
            UniverseMember.mapping_status == "mapped",
        )
        .order_by(UniverseMember.member_key)
    )
    return [(dict(zip(_COHORT_FIELDS, row[:-1], strict=True)), row[-1]) for row in rows]


def _listed_by(rows: list[_MemberRow], trade_date: date) -> list[dict]:
    """The rows' members already listed on the date; no listing date means listed."""
    return [dict(member) for member, listed in rows if listed is None or listed <= trade_date]


async def _release_cohort(db: AsyncSession, release_id: UUID, trade_date: date) -> list[dict]:
    """Mapped release members already listed on the date, in member order."""
    return _listed_by(await _release_rows(db, release_id), trade_date)


async def _complement_cohort(
    db: AsyncSession, release_id: UUID, trade_date: date, *, primary: tuple[str, str]
) -> list[dict]:
    """A complement feed's members for the date: every listed primary release member.

    The primary feed's mapping gaps are members too, since the complement provider
    lists symbols the primary cannot map (#852); each carries the complement's symbol.
    """
    from app.services.complement_feeds import complement_of

    complement = complement_of(*primary)
    if complement is None:
        raise HistoricalBackfillError("historical frozen universe differs from its release")
    rows = await db.execute(
        select(UniverseMemberListing.member_id, UniverseMemberListing.listed_date)
        .join(UniverseMember, UniverseMember.member_id == UniverseMemberListing.member_id)
        .where(UniverseMember.release_id == release_id)
    )
    listed: dict[UUID, date] = {member_id: listed_date for member_id, listed_date in rows}
    members = await db.scalars(
        select(UniverseMember)
        .where(UniverseMember.release_id == release_id)
        .order_by(UniverseMember.member_key)
    )
    return [
        {
            **{field: getattr(member, field) for field in _COHORT_FIELDS},
            "provider_symbol": complement.symbol(member.symbol),
            "mapping_status": "mapped",
        }
        for member in members
        if listed.get(member.member_id, trade_date) <= trade_date
    ]


async def _later_releases(db: AsyncSession, release: UniverseRelease) -> list[UniverseRelease]:
    """Releases of the same feed published after ``release``, oldest first."""
    return list(
        await db.scalars(
            select(UniverseRelease)
            .where(
                UniverseRelease.dataset_key == release.dataset_key,
                UniverseRelease.provider == release.provider,
                UniverseRelease.status == "published",
                tuple_(UniverseRelease.effective_date, UniverseRelease.created_at)
                > tuple_(literal(release.effective_date), literal(release.created_at)),
            )
            .order_by(UniverseRelease.effective_date, UniverseRelease.created_at)
        )
    )


async def _later_rows(
    db: AsyncSession,
    release_ids: list[UUID],
    *,
    listed_by: date | None = None,
    excluded: Collection[str] = (),
) -> list[_MemberRow]:
    """Mapped members of the releases with listing dates, newest release first per key.

    ``listed_by`` and ``excluded`` only narrow the read; ``_pick_supplement``
    applies the date's own filter either way.
    """
    if not release_ids:
        return []
    rows = await db.execute(
        select(*_MEMBER_COLUMNS, UniverseMemberListing.listed_date)
        .join(UniverseRelease, UniverseRelease.release_id == UniverseMember.release_id)
        .outerjoin(
            UniverseMemberListing, UniverseMemberListing.member_id == UniverseMember.member_id
        )
        .where(
            UniverseMember.release_id.in_(release_ids),
            UniverseMember.mapping_status == "mapped",
            *(
                [
                    or_(
                        UniverseMemberListing.listed_date.is_(None),
                        UniverseMemberListing.listed_date <= listed_by,
                    )
                ]
                if listed_by is not None
                else []
            ),
            *([UniverseMember.member_key.not_in(sorted(excluded))] if excluded else []),
        )
        .order_by(
            UniverseMember.member_key,
            UniverseRelease.effective_date.desc(),
            UniverseRelease.created_at.desc(),
        )
    )
    return [(dict(zip(_COHORT_FIELDS, row[:-1], strict=True)), row[-1]) for row in rows]


def _pick_supplement(
    catalogue: UniverseSupplement | None,
    later: list[_MemberRow],
    trade_date: date,
    listed: set[str],
) -> list[dict]:
    """The date's supplement from a catalogue and later-release rows, in member order."""
    found: dict[str, dict] = {}
    # Catalogue symbols the list lacked; a later release's member identity wins.
    for row in catalogue.members if catalogue else ():
        if row["symbol"] not in listed:
            found[row["symbol"]] = {
                **dict.fromkeys(_COHORT_FIELDS),
                **{key: value for key, value in row.items() if key in _COHORT_FIELDS},
                "member_key": row["symbol"],
                "mapping_status": "mapped",
            }
    # Each mapped member already listed by the date that the cohort lacks, from the
    # newest release naming it: the first such row of its key.
    taken: set[str] = set()
    for member, listed_date in later:
        key = member["member_key"]
        if key in taken or key in listed or listed_date is not None and listed_date > trade_date:
            continue
        taken.add(key)
        found[key] = dict(member)
    return [found[key] for key in sorted(found)]


async def _supplement(
    db: AsyncSession,
    release_ids: list[UUID],
    trade_date: date,
    listed: set[str],
    catalogue_id: UUID | None = None,
) -> list[dict]:
    """Mapped members of later releases not in the date's own cohort, in member order.

    A later list may name a symbol its date's list missed (a late publication); only
    FinLab's lists know listing dates, so these are requested without counting toward
    expected. The newest release states each member's identity.
    """
    catalogue = await db.get(UniverseSupplement, catalogue_id) if catalogue_id is not None else None
    later = await _later_rows(db, release_ids, listed_by=trade_date, excluded=listed)
    return _pick_supplement(catalogue, later, trade_date, listed)


class _ReleaseReads:
    """Release rows one preview reads once for all its dates (#963).

    Releases are immutable. Every date is on or after ``first_day``, so a member
    the date's release lists by then is in each date's cohort and never needs a
    later release's row.
    """

    def __init__(self, first_day: date) -> None:
        self.first_day = first_day
        self._members: dict[UUID, list[_MemberRow]] = {}
        self._later: dict[UUID, list[UUID]] = {}
        self._later_rows: dict[tuple[UUID, ...], list[_MemberRow]] = {}
        self._listed_first: dict[UUID, frozenset[str]] = {}

    async def members(self, db: AsyncSession, release: UniverseRelease) -> list[_MemberRow]:
        rows = self._members.get(release.release_id)
        if rows is None:
            rows = await _release_rows(db, release.release_id)
            self._members[release.release_id] = rows
            self._listed_first[release.release_id] = frozenset(
                member["member_key"]
                for member, listed in rows
                if listed is None or listed <= self.first_day
            )
        return rows

    async def later(self, db: AsyncSession, release: UniverseRelease) -> list[UUID]:
        later = self._later.get(release.release_id)
        if later is None:
            later = [found.release_id for found in await _later_releases(db, release)]
            self._later[release.release_id] = later
        return later

    async def later_rows(
        self, db: AsyncSession, release: UniverseRelease, release_ids: list[UUID]
    ) -> list[_MemberRow]:
        # A release's later releases are fixed, so its own rows key the read.
        rows = self._later_rows.get((release.release_id, *release_ids))
        if rows is None:
            await self.members(db, release)
            rows = await _later_rows(
                db, release_ids, excluded=self._listed_first[release.release_id]
            )
            self._later_rows[(release.release_id, *release_ids)] = rows
        return rows


# Releases and catalogue supplements are immutable, so a date's verified cohort is
# the same for every delivery of that date; each process keeps the latest few.
_COHORT_CACHE: "OrderedDict[tuple, tuple[list[dict], list[dict]]]" = OrderedDict()
_COHORT_CACHE_SIZE = 8


async def _date_release(
    db: AsyncSession, *, provider: str, dataset_key: str, day: date
) -> tuple[DailyDeliveryPlan | None, UniverseRelease | None]:
    """The date's Full plan and its release, else the latest release published by then."""
    plan = await db.scalar(
        select(DailyDeliveryPlan).where(
            DailyDeliveryPlan.dataset_key == dataset_key,
            DailyDeliveryPlan.provider == provider,
            DailyDeliveryPlan.trade_date == day,
            DailyDeliveryPlan.execution_profile == "full_market",
        )
    )
    release = (
        await db.get(UniverseRelease, plan.release_id)
        if plan is not None
        else await db.scalar(
            select(UniverseRelease)
            .where(
                UniverseRelease.dataset_key == dataset_key,
                UniverseRelease.provider == provider,
                UniverseRelease.status == "published",
                UniverseRelease.effective_date <= day,
            )
            .order_by(UniverseRelease.effective_date.desc(), UniverseRelease.created_at.desc())
            .limit(1)
        )
    )
    return plan, release


# A date before a feed's first published release freezes that earliest release instead:
# members delisted before it are absent (survivorship bias), FinLab members listed after
# the date stay out by their listing date, and the binding records this basis.
EARLIEST_RELEASE_BACKWARD = "earliest_release_backward"


async def _cohort_release(
    db: AsyncSession, *, provider: str, dataset_key: str, day: date
) -> tuple[DailyDeliveryPlan | None, UniverseRelease | None, str | None]:
    """The date's release as ``_date_release``, else the feed's earliest published one."""
    plan, release = await _date_release(db, provider=provider, dataset_key=dataset_key, day=day)
    if release is not None:
        return plan, release, None
    earliest = await db.scalar(
        select(UniverseRelease)
        .where(
            UniverseRelease.dataset_key == dataset_key,
            UniverseRelease.provider == provider,
            UniverseRelease.status == "published",
        )
        .order_by(UniverseRelease.effective_date, UniverseRelease.created_at)
        .limit(1)
    )
    return None, earliest, EARLIEST_RELEASE_BACKWARD if earliest is not None else None


def release_basis(request: HistoricalBackfillRequest, trade_date: date) -> str | None:
    """How a dated-release date chose its release: ``dated``, the earliest one, or none."""
    snapshot = request.universe_snapshot
    if not member_cohort(request) or not isinstance(snapshot, dict):
        return None
    binding = snapshot["dates"].get(trade_date.isoformat())
    if not isinstance(binding, dict):
        return None
    return binding.get("release_basis", "dated")


@dataclass(frozen=True)
class _DateCohort:
    plan: DailyDeliveryPlan | None
    release: UniverseRelease
    basis: str | None
    members: list[dict]
    later: list[UUID]
    catalogue_id: UUID | None
    supplement: list[dict]
    # The feed whose plan and release the date borrowed (#852), if it did.
    primary: tuple[str, str] | None = None


async def _date_cohort(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    day: date,
    reads: _ReleaseReads | None = None,
) -> _DateCohort | None:
    """The date's release cohort and its later-release supplement, if a release applies.

    A date the feed did not plan itself but its paired feed did (#852, #932) is that
    feed's: the plan and the release are borrowed, and no supplement is requested,
    since the cohort already holds every member of the primary. So is a date neither
    planned when the feed has no release of its own to fall back on. ``reads``
    shares release rows across a preview's dates (#963).
    """
    from app.services.complement_feeds import complemented_feed

    plan, release, basis = await _cohort_release(
        db, provider=provider, dataset_key=dataset_key, day=day
    )
    primary = complemented_feed(provider, dataset_key)
    if primary is not None and plan is None:
        theirs, borrowed, borrowed_basis = await _cohort_release(
            db, provider=primary[0], dataset_key=primary[1], day=day
        )
        if borrowed is not None and (theirs is not None or release is None):
            members = await _complement_cohort(db, borrowed.release_id, day, primary=primary)
            return _DateCohort(theirs, borrowed, borrowed_basis, members, [], None, [], primary)
    if release is None:
        return None
    if reads is None:
        members = await _release_cohort(db, release.release_id, day)
        later = [later.release_id for later in await _later_releases(db, release)]
    else:
        members = _listed_by(await reads.members(db, release), day)
        later = await reads.later(db, release)
    # The catalogue supplement the date's plan froze, else the latest observed by then.
    catalogue = (
        await db.get(UniverseSupplement, plan.supplement_id)
        if plan is not None and plan.supplement_id is not None
        else await latest_supplement(db, dataset_key=dataset_key, provider=provider, day=day)
    )
    catalogue_id = catalogue.supplement_id if catalogue else None
    listed = {member["member_key"] for member in members}
    if reads is None:
        supplement = await _supplement(db, later, day, listed, catalogue_id)
    else:
        catalogue = await db.get(UniverseSupplement, catalogue_id) if catalogue_id else None
        supplement = _pick_supplement(
            catalogue, await reads.later_rows(db, release, later), day, listed
        )
    return _DateCohort(plan, release, basis, members, later, catalogue_id, supplement)


async def _dated_cohorts(
    db: AsyncSession, *, provider: str, dataset_key: str, days: list[date]
) -> dict[date, _DateCohort | None]:
    """Each date's cohort, the dates sharing one read of each release (#963)."""
    reads = _ReleaseReads(min(days)) if days else None
    return {
        day: await _date_cohort(
            db, provider=provider, dataset_key=dataset_key, day=day, reads=reads
        )
        for day in days
    }


async def _dated_range_stored(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    cohorts: dict[date, _DateCohort | None],
) -> _RangeStored | None:
    """Stored-row evidence for every gaps date that uses its own plan and release (#963)."""
    return await _range_stored(
        db,
        provider=provider,
        dataset_key=dataset_key,
        candidates={
            day: [*found.members, *found.supplement]
            for day, found in cohorts.items()
            if found is not None and found.primary is None
        },
    )


async def preview_member_counts(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    days: list[date],
    today: date | None = None,
    symbols: list[str] | None = None,
    member_scope: str | None = None,
) -> dict[date, int]:
    """Members a request created now would freeze for each date, for operator estimates.

    A ``current_release`` request freezes today's release for every date; a
    ``dated_release`` date freezes its own release's mapped members listed by then.
    Later-release supplements are requested too but never counted here. Feeds whose
    members come from the date's own report have no count before acquisition. A
    date that fetches only gaps or chosen symbols counts exactly those (#731, #827).
    """
    cohort = historical_cohort(provider, dataset_key)
    if not days or cohort not in {"current_release", "dated_release"}:
        return {}
    try:
        scope = resolve_member_scope(provider, dataset_key, symbols, member_scope)
    except HistoricalBackfillError:
        return {}
    if cohort == "current_release":
        _, release = await _date_release(
            db,
            provider=provider,
            dataset_key=dataset_key,
            day=today or _request_today(provider, dataset_key),
        )
        if release is None:
            return {}
        if scope in {"gaps", "symbols"}:
            members = [
                {
                    "member_key": member.member_key,
                    "symbol": member.symbol,
                    "mapping_status": member.mapping_status,
                }
                for member in await db.scalars(
                    select(UniverseMember).where(UniverseMember.release_id == release.release_id)
                )
            ]
            dates = await _select_current_dates(
                db,
                provider=provider,
                dataset_key=dataset_key,
                days=days,
                members=members,
                symbols=symbols if scope == "symbols" else None,
                range_stored=(
                    await _range_stored(
                        db,
                        provider=provider,
                        dataset_key=dataset_key,
                        candidates=dict.fromkeys(days, members),
                    )
                    if scope == "gaps"
                    else None
                ),
            )
            return {day: len(dates[day.isoformat()]["selected"]) for day in days}
        count = await db.scalar(
            select(func.count())
            .select_from(UniverseMember)
            .where(UniverseMember.release_id == release.release_id)
        )
        return dict.fromkeys(days, int(count or 0))
    counts: dict[date, int] = {}
    if scope in {"gaps", "symbols"}:
        cohorts = await _dated_cohorts(db, provider=provider, dataset_key=dataset_key, days=days)
        range_stored = (
            await _dated_range_stored(
                db, provider=provider, dataset_key=dataset_key, cohorts=cohorts
            )
            if scope == "gaps"
            else None
        )
        for day, found in cohorts.items():
            if found is None:
                continue
            selected = await _select_members(
                db,
                provider=provider,
                dataset_key=dataset_key,
                day=day,
                candidates=[*found.members, *found.supplement],
                symbols=symbols if scope == "symbols" else None,
                plan=found.plan,
                primary=found.primary,
                range_stored=range_stored,
            )
            counts[day] = len(selected)
        return counts
    # Releases are immutable: each one's mapped members and listing dates are read once.
    listings: dict[UUID, list[date | None]] = {}
    for day in days:
        _, release, _ = await _cohort_release(
            db, provider=provider, dataset_key=dataset_key, day=day
        )
        if release is None:
            continue
        if release.release_id not in listings:
            rows = await db.execute(
                select(UniverseMemberListing.listed_date)
                .select_from(UniverseMember)
                .outerjoin(
                    UniverseMemberListing,
                    UniverseMemberListing.member_id == UniverseMember.member_id,
                )
                .where(
                    UniverseMember.release_id == release.release_id,
                    UniverseMember.mapping_status == "mapped",
                )
            )
            listings[release.release_id] = [listed for (listed,) in rows]
        counts[day] = sum(
            1 for listed in listings[release.release_id] if listed is None or listed <= day
        )
    return counts


async def _bind_full_releases(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    days: list[date],
    selection: dict | None = None,
) -> dict:
    """Bind each date to its Full plan's release, else the latest one published by then.

    A date before the feed's first published release binds that earliest release.
    Releases are immutable, so the request keeps only each date's release
    identity and member digest; the members are re-read and verified at claim.
    With a ``selection`` (#731) each date also freezes the member keys it fetches:
    its gaps, or the chosen symbols it lists. The dates share one read of each
    release and of the range's stored rows (#966).
    """
    cohorts = await _dated_cohorts(db, provider=provider, dataset_key=dataset_key, days=days)
    for day, found in cohorts.items():
        if found is None:
            raise HistoricalBackfillError(f"no published universe applies to {day.isoformat()}")
        if (
            not 1 <= len(found.members)
            or len(found.members) + len(found.supplement) > MAX_COHORT_MEMBERS
        ):
            raise HistoricalBackfillError(
                f"universe for {day.isoformat()} has no mapped members or exceeds its bound"
            )
    range_stored = (
        await _dated_range_stored(db, provider=provider, dataset_key=dataset_key, cohorts=cohorts)
        if selection is not None and selection.get("mode") == "gaps"
        else None
    )
    bindings: dict[str, dict] = {}
    for day, found in cohorts.items():
        assert found is not None
        members, supplement = found.members, found.supplement
        selected = (
            await _select_members(
                db,
                provider=provider,
                dataset_key=dataset_key,
                day=day,
                candidates=[*members, *supplement],
                symbols=selection.get("symbols"),
                plan=found.plan,
                primary=found.primary,
                range_stored=range_stored,
            )
            if selection is not None
            else None
        )
        bindings[day.isoformat()] = {
            "release_id": str(found.release.release_id),
            "effective_date": found.release.effective_date.isoformat(),
            "member_sha256": found.release.member_sha256,
            "plan_id": str(found.plan.plan_id) if found.plan is not None else None,
            "cohort_sha256": _cohort_digest(members),
            "member_count": len(members),
            # Later releases frozen at creation; their extra members are requested too.
            "supplement_release_ids": [str(release_id) for release_id in found.later],
            "catalogue_supplement_id": str(found.catalogue_id) if found.catalogue_id else None,
            "supplement_sha256": _cohort_digest(supplement),
            "supplement_count": len(supplement),
            # Only a borrowed release is labelled; absent means the date's own release.
            **({"release_basis": found.basis} if found.basis else {}),
            # The members this date fetches, from its cohort and supplement alike.
            **({"selected": selected} if selected is not None else {}),
        }
    return {
        "version": 3,
        "cohort": DATED_RELEASE_SNAPSHOT,
        "dates": bindings,
        **({"selection": selection} if selection is not None else {}),
    }


async def _select_current_dates(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    days: list[date],
    members: list[dict],
    symbols: list[str] | None,
    range_stored: _RangeStored | None = None,
) -> dict[str, dict]:
    """Each date's selected members of a current-release cohort.

    A member without a provider mapping can never be fetched, so only mapped
    members are gaps; a chosen symbol is fetched whatever its mapping says.
    ``range_stored`` is stored-row evidence read for the whole range (#963).
    """
    candidates = (
        members
        if symbols is not None
        else [member for member in members if member.get("mapping_status") == "mapped"]
    )
    dates: dict[str, dict] = {}
    for day in days:
        plan, _ = await _date_release(db, provider=provider, dataset_key=dataset_key, day=day)
        dates[day.isoformat()] = {
            "selected": await _select_members(
                db,
                provider=provider,
                dataset_key=dataset_key,
                day=day,
                candidates=candidates,
                symbols=symbols,
                plan=plan,
                range_stored=range_stored,
            )
        }
    return dates


async def frozen_cohort(db: AsyncSession, item: HistoricalBackfillItem) -> dict | None:
    """The item's immutable EOD cohort: the request's current release or its date's release."""
    request = item.request
    snapshot = request.universe_snapshot
    if current_release_cohort(request):
        assert isinstance(snapshot, dict)
        if month_request(request):
            # A month item hands out its own days with the request's cohort.
            month = (item.calendar_snapshot or {}).get("month")
            if not isinstance(month, dict):
                raise HistoricalBackfillError("historical month item has no frozen days")
            return {**snapshot, "month": dict(month)}
        selection = snapshot.get("selection")
        if not isinstance(selection, dict):
            return snapshot
        # A selecting request hands each date only its own members, as a dated one does.
        binding = snapshot.get("dates", {}).get(item.trade_date.isoformat())
        if not isinstance(binding, dict):
            raise HistoricalBackfillError("historical date has no frozen selection")
        chosen = set(binding["selected"])
        return {
            **{key: value for key, value in snapshot.items() if key != "dates"},
            "members": [
                dict(member) for member in snapshot["members"] if member["member_key"] in chosen
            ],
            "selection": selection["mode"],
        }
    if not member_cohort(request):
        return None
    assert isinstance(snapshot, dict)
    binding = snapshot["dates"].get(item.trade_date.isoformat())
    if not isinstance(binding, dict):
        raise HistoricalBackfillError("historical date has no frozen universe")
    catalogue_id = binding.get("catalogue_supplement_id")
    cache_key = (
        item.trade_date,
        binding["release_id"],
        binding["member_sha256"],
        binding["cohort_sha256"],
        tuple(binding.get("supplement_release_ids", [])),
        catalogue_id,
        binding.get("supplement_sha256"),
    )
    cached = _COHORT_CACHE.get(cache_key)
    if cached is not None:
        _COHORT_CACHE.move_to_end(cache_key)
        return _cohort_snapshot(item, binding, *cached)
    release = await db.get(UniverseRelease, UUID(binding["release_id"]))
    # A release of another feed was borrowed from the date's primary (``_date_cohort``).
    own = (request.provider, request.dataset_key)
    primary = (
        (release.provider, release.dataset_key)
        if release is not None and (release.provider, release.dataset_key) != own
        else None
    )
    if release is None:
        members = []
    elif primary is not None:
        members = await _complement_cohort(db, release.release_id, item.trade_date, primary=primary)
    else:
        members = await _release_cohort(db, release.release_id, item.trade_date)
    # Version 2 requests froze no later releases, so they request no supplement.
    supplement = await _supplement(
        db,
        [UUID(value) for value in binding.get("supplement_release_ids", [])],
        item.trade_date,
        {member["member_key"] for member in members},
        UUID(catalogue_id) if catalogue_id else None,
    )
    if (
        release is None
        or release.member_sha256 != binding["member_sha256"]
        or _cohort_digest(members) != binding["cohort_sha256"]
        or "supplement_sha256" in binding
        and _cohort_digest(supplement) != binding["supplement_sha256"]
    ):
        raise HistoricalBackfillError("historical frozen universe differs from its release")
    _COHORT_CACHE[cache_key] = (members, supplement)
    while len(_COHORT_CACHE) > _COHORT_CACHE_SIZE:
        _COHORT_CACHE.popitem(last=False)
    return _cohort_snapshot(item, binding, members, supplement)


def _cohort_snapshot(
    item: HistoricalBackfillItem, binding: dict, members: list[dict], supplement: list[dict]
) -> dict:
    selected = binding.get("selected")
    selection = request_selection(item.request)
    if selected is not None:
        # A selection fetches and counts its members alike, a supplement's included:
        # an operator chose them, or they are the date's gaps (#731).
        chosen = set(selected)
        members = sorted(
            (member for member in (*members, *supplement) if member["member_key"] in chosen),
            key=lambda member: member["member_key"],
        )
        supplement = []
    return {
        "version": 2,
        "cohort": DATED_RELEASE_SNAPSHOT,
        "trade_date": item.trade_date.isoformat(),
        "release_id": binding["release_id"],
        "effective_date": binding["effective_date"],
        "member_sha256": binding["member_sha256"],
        "plan_id": binding["plan_id"],
        # Copies: a caller never changes what later deliveries of the date verify.
        "members": [dict(member) for member in members],
        # Requested, never counted toward expected: data is recorded as unlisted.
        "supplementary": [dict(member) for member in supplement],
        # A narrowed list: the Fetcher delivers no unlisted rows for it (#827), since
        # every other served symbol is a member the date already has.
        **(
            {"selection": selection["mode"]}
            if selected is not None and selection is not None
            else {}
        ),
    }


class HistoricalBackfillConflictError(HistoricalBackfillError):
    pass


class HistoricalBackfillValidationError(HistoricalBackfillError):
    pass


def _feed_timezone(provider: str, dataset_key: str) -> str | None:
    return FEED_TIMEZONES.get((provider, dataset_key)) or RETIRED_PROVIDER_TIMEZONES.get(provider)


def _feed_current_date(provider: str, dataset_key: str, now: datetime) -> date:
    """Return the feed's market date for the same cutoff as its Fetcher."""
    timezone_name = _feed_timezone(provider, dataset_key)
    if timezone_name is None:
        raise HistoricalBackfillError("feed timezone is not configured")
    if now.tzinfo is None:
        raise HistoricalBackfillError("historical claim clock must be timezone-aware")
    return now.astimezone(ZoneInfo(timezone_name)).date()


def _request_today(provider: str, dataset_key: str) -> date:
    """Creation and preview use the same feed-local date as claims and expiry.

    An unknown feed has no timezone; its scope check rejects it afterwards.
    """
    now = utc_now()
    if _feed_timezone(provider, dataset_key) is None:
        return now.date()
    return _feed_current_date(provider, dataset_key, now)


def expiry_cutoff(provider: str, dataset_key: str, now: datetime) -> date:
    """One read-only feed-local boundary for claims and live acquisition.

    It is the oldest date a new request may still include, so an item expires the
    same day it would no longer be accepted.
    """
    return _feed_current_date(provider, dataset_key, now) - timedelta(
        days=_max_backfill_days(provider, dataset_key) - 1
    )


def _latest_expiry_cutoff(provider: str, now: datetime) -> date:
    """The latest cutoff across the provider's feeds: a superset filter for expiry."""
    keys = [dataset for owner, dataset in FEED_TIMEZONES if owner == provider] or [""]
    return max(expiry_cutoff(provider, dataset, now) for dataset in keys)


def _session_closed(item: HistoricalBackfillItem, now: datetime) -> bool:
    """Use the immutable request snapshot for new acquisition, never live calendar data."""
    snapshot = item.calendar_snapshot
    if now.tzinfo is None:
        raise HistoricalBackfillError("historical acquisition clock must be timezone-aware")
    if not isinstance(snapshot, dict) or snapshot.get("trade_date") != item.trade_date.isoformat():
        raise HistoricalBackfillError("historical calendar snapshot is invalid")
    try:
        ready = data_ready_at(
            item.request.provider, item.request.dataset_key, item.trade_date, snapshot
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HistoricalBackfillError("historical calendar snapshot is invalid") from exc
    return now >= ready


async def current_release(
    db: AsyncSession, *, provider: str, dataset_key: str, today: date
) -> UniverseRelease | None:
    """The provider's latest release of the dataset in effect on ``today``."""
    return await db.scalar(
        select(UniverseRelease)
        .where(
            UniverseRelease.dataset_key == dataset_key,
            UniverseRelease.provider == provider,
            UniverseRelease.status == "published",
            UniverseRelease.effective_date <= today,
        )
        .order_by(UniverseRelease.effective_date.desc(), UniverseRelease.created_at.desc())
        .limit(1)
    )


async def _current_release_snapshot(
    db: AsyncSession, dataset: DatasetRegistry, *, provider: str, dataset_key: str, today: date
) -> dict[str, Any]:
    """Freeze the release current at creation as the request's one cohort."""
    # Publication locks the same dataset; a request gets one immutable current
    # cohort, not different universe dates for its historical items.
    await db.refresh(dataset, with_for_update=True)
    release = await current_release(db, provider=provider, dataset_key=dataset_key, today=today)
    if release is None:
        raise HistoricalBackfillError(
            f"{provider} requires a published current universe for {dataset_key}"
        )
    members = list(
        await db.scalars(
            select(UniverseMember)
            .where(UniverseMember.release_id == release.release_id)
            .order_by(UniverseMember.member_key)
        )
    )
    if not 1 <= len(members) <= 10000:
        raise HistoricalBackfillError("current cohort is empty or exceeds its bound")
    return {
        "version": 1,
        "cohort": CURRENT_RELEASE_SNAPSHOT,
        "release_id": str(release.release_id),
        "effective_date": release.effective_date.isoformat(),
        "member_sha256": release.member_sha256,
        "members": [
            {
                field: getattr(member, field)
                for field in (
                    "member_key",
                    "symbol",
                    "provider_symbol",
                    "exchange",
                    "currency",
                    "asset_class",
                    "classification",
                    "mapping_status",
                    "raw_evidence_ref",
                )
            }
            for member in members
        ],
    }


# Stable reasons a month backfill's scope is refused, shared by preview and creation.
_MONTH_SCOPE_MESSAGES = {
    "month_unsupported": "a month backfill applies to intraday feeds only",
    "month_range_invalid": "a month backfill spans whole calendar months",
    "month_not_finished": "a month backfill covers finished months only",
    f"month_span_exceeds_{MAX_MONTH_REQUEST_MONTHS}": (
        f"a month backfill spans at most {MAX_MONTH_REQUEST_MONTHS} months"
    ),
}


def _month_starts(start_date: date, end_date: date) -> list[date]:
    starts: list[date] = []
    first = start_date.replace(day=1)
    while first <= end_date:
        starts.append(first)
        first = month_end(first) + timedelta(days=1)
    return starts


def _month_scope_error(
    provider: str, dataset_key: str, start_date: date, end_date: date, today: date
) -> str | None:
    """The stable reason a month backfill's feed or range is refused, if any."""
    feed = catalog_feed(provider, dataset_key)
    if feed is None or feed.contract.schema_id != "intraday_partition":
        return "month_unsupported"
    if start_date.day != 1 or end_date != month_end(end_date.replace(day=1)):
        return "month_range_invalid"
    if end_date >= today.replace(day=1):
        return "month_not_finished"
    if len(_month_starts(start_date, end_date)) > MAX_MONTH_REQUEST_MONTHS:
        return f"month_span_exceeds_{MAX_MONTH_REQUEST_MONTHS}"
    return None


async def _month_days(
    db: AsyncSession, *, provider: str, dataset_key: str, market: str, starts: list[date]
) -> tuple[list[dict], list[tuple[date, list[str]]]]:
    """The calendar of the months, and each month's open days without a daily plan."""
    start_date, end_date = starts[0], month_end(starts[-1])
    calendar = await effective_days(
        db, dataset_calendar_market(dataset_key, market), start_date, end_date
    )
    planned = {
        trade_date.isoformat()
        for trade_date in await db.scalars(
            select(DailyDeliveryPlan.trade_date).where(
                DailyDeliveryPlan.dataset_key == dataset_key,
                DailyDeliveryPlan.provider == provider,
                DailyDeliveryPlan.trade_date.between(start_date, end_date),
            )
        )
    }
    months = []
    for first in starts:
        last = month_end(first)
        months.append(
            (
                first,
                [
                    day["trade_date"]
                    for day in calendar
                    if first.isoformat() <= day["trade_date"] <= last.isoformat()
                    and day["is_open"]
                    and day["trade_date"] not in planned
                ],
            )
        )
    return calendar, months


async def preview_month_request(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    start_date: date,
    end_date: date,
    today: date | None = None,
    symbols: list[str] | None = None,
) -> tuple[str | None, str | None, list[tuple[date, int, int | None]]]:
    """A no-write preview of a month backfill: each month's days to fetch and members.

    Returns the market, the scope's refusal reason (``None`` when it can be created)
    and ``(month, days to fetch, members)`` per month.
    """
    provider = provider.lower()
    today = today or _request_today(provider, dataset_key)
    dataset = await db.get(DatasetRegistry, dataset_key)
    market = dataset.market if dataset is not None else None
    reason: str | None
    if end_date < start_date:
        reason = "date_order_invalid"
    else:
        reason = _month_scope_error(provider, dataset_key, start_date, end_date, today)
    if reason is None:
        if dataset is None or not dataset.is_active:
            reason = "dataset_inactive"
        elif not _supports_backfill(provider, dataset_key):
            reason = "provider_dataset_unsupported"
        elif symbols is not None and len(set(symbols)) > MAX_SELECTED_SYMBOLS:
            reason = "symbols_exceed_limit"
        elif not await _provider_scope_active(db, provider, dataset_key):
            reason = "provider_scope_inactive"
    members: int | None = None
    if reason is None:
        release = await current_release(db, provider=provider, dataset_key=dataset_key, today=today)
        if release is None:
            reason = "universe_unpublished"
        else:
            keys = set(
                await db.scalars(
                    select(UniverseMember.member_key).where(
                        UniverseMember.release_id == release.release_id
                    )
                )
            )
            if symbols is not None and set(symbols) - keys:
                reason = "symbols_not_listed"
            members = len(set(symbols)) if symbols is not None else len(keys)
    if reason is not None or market is None:
        return market, reason, []
    calendar, months = await _month_days(
        db,
        provider=provider,
        dataset_key=dataset_key,
        market=market,
        starts=_month_starts(start_date, end_date),
    )
    if calendar_required(provider, dataset_key) and any(
        day["calendar_source"] != "published" for day in calendar
    ):
        return market, "calendar_unpublished", []
    return market, None, [(first, len(days), members) for first, days in months]


async def _create_month_request(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    start_date: date,
    end_date: date,
    request_key: str,
    created_by: str,
    today: date,
    symbols: list[str] | None,
) -> tuple[HistoricalBackfillRequest, bool]:
    """Bind finished calendar months of an intraday feed, one item per month.

    The cohort is the feed's list current at creation (the Owner's choice for
    history, #731); an optional symbol list narrows it. A month fetches its open
    trading days that have no daily plan: those dates belong to daily delivery
    and to single-date backfills. Which of those days are already stored is read
    again at each claim, so only the missing ones are fetched.
    """
    reason = _month_scope_error(provider, dataset_key, start_date, end_date, today)
    if reason is not None:
        raise HistoricalBackfillError(_MONTH_SCOPE_MESSAGES[reason])
    starts = _month_starts(start_date, end_date)
    if symbols is not None and len(symbols) > MAX_SELECTED_SYMBOLS:
        raise HistoricalBackfillError(f"a symbol list holds at most {MAX_SELECTED_SYMBOLS} symbols")
    from app.services.provider_work import enqueue, lock_lane

    await lock_lane(db, provider, work_lane(provider, dataset_key))
    existing = (
        await db.execute(
            select(HistoricalBackfillRequest)
            .options(selectinload(HistoricalBackfillRequest.items))
            .where(HistoricalBackfillRequest.request_key == request_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if (
            existing.provider != provider
            or existing.dataset_key != dataset_key
            or existing.start_date != start_date
            or existing.end_date != end_date
            or not month_request(existing)
            or (existing.universe_snapshot or {}).get("symbols") != symbols
        ):
            raise HistoricalBackfillConflictError("request_key is already bound to another scope")
        return existing, True
    dataset = await db.get(DatasetRegistry, dataset_key)
    if dataset is None or not dataset.is_active:
        raise HistoricalBackfillError("dataset is not active")
    if not _supports_backfill(provider, dataset_key):
        raise HistoricalBackfillError("provider does not support historical backfill for dataset")
    if not await _provider_scope_active(db, provider, dataset_key):
        raise HistoricalBackfillError("provider is not active for dataset")
    universe_snapshot = await _current_release_snapshot(
        db, dataset, provider=provider, dataset_key=dataset_key, today=today
    )
    if symbols is not None:
        listed = {member["member_key"] for member in universe_snapshot["members"]}
        unknown = sorted(set(symbols) - listed)
        if unknown:
            raise HistoricalBackfillError(
                "symbols are not in the current universe: " + ", ".join(unknown[:20])
            )
        universe_snapshot["members"] = [
            member for member in universe_snapshot["members"] if member["member_key"] in symbols
        ]
        universe_snapshot["symbols"] = symbols
    universe_snapshot["granularity"] = MONTH_GRANULARITY
    calendar, months = await _month_days(
        db, provider=provider, dataset_key=dataset_key, market=dataset.market, starts=starts
    )
    unpublished = [day["trade_date"] for day in calendar if day["calendar_source"] != "published"]
    if unpublished and calendar_required(provider, dataset_key):
        raise HistoricalBackfillError(
            "published exchange calendar required for "
            f"{unpublished[0]}..{unpublished[-1]} ({len(unpublished)} days)"
        )
    policy = execution_policy(provider)
    by_date = {day["trade_date"]: day for day in calendar}
    now = utc_now()
    row = HistoricalBackfillRequest(
        request_id=uuid7(),
        request_key=request_key,
        provider=provider,
        dataset_key=dataset_key,
        market=dataset.market,
        start_date=start_date,
        end_date=end_date,
        created_by=created_by,
        status="queued",
        universe_snapshot=universe_snapshot,
    )
    items: list[HistoricalBackfillItem] = []
    for first, days in months:
        last = month_end(first)
        # The item's date is its month's first day to fetch; an empty month keeps its 1st.
        anchor = days[0] if days else first.isoformat()
        items.append(
            HistoricalBackfillItem(
                item_id=uuid7(),
                trade_date=date.fromisoformat(anchor),
                status="pending" if days else "skipped_calendar",
                completed_at=None if days else now,
                calendar_snapshot={
                    **by_date[anchor],
                    "policy": policy,
                    "snapshot_origin": "creation",
                    "month": {
                        "start": first.isoformat(),
                        "end": last.isoformat(),
                        "days": days,
                    },
                },
            )
        )
    row.items = items
    if all(item.status in SKIPPED_ITEM_STATUSES for item in items):
        row.status, row.completed_at = "completed", now
    db.add(row)
    await db.flush()
    for item in items:
        if item.status != "pending":
            continue
        assert item.calendar_snapshot is not None
        await enqueue(
            db,
            provider=provider,
            stable_key=f"historical:{item.item_id}",
            kind="historical",
            dataset_key=dataset_key,
            trade_date=item.trade_date,
            # The work's contract is the month version; see ``eod_completion.eod_contract``.
            scope={
                "item_id": str(item.item_id),
                "request_id": str(row.request_id),
                "granularity": MONTH_GRANULARITY,
            },
            not_before=data_ready_at(
                provider, dataset_key, item.trade_date, item.calendar_snapshot
            ),
        )
    return row, False


async def create_request(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    start_date: date,
    end_date: date,
    request_key: str,
    created_by: str,
    today: date | None = None,
    symbols: list[str] | None = None,
    member_scope: str | None = None,
    granularity: Literal["date", "month"] = "date",
    not_before: datetime | None = None,
    hk_t3_days: list[date] | None = None,
) -> tuple[HistoricalBackfillRequest, bool]:
    """Create a backfill request and queue its dates, or return the one the key names.

    A date is acquired once its data is ready (``data_ready_at``); ``not_before``
    holds every date of a date request until later still.
    """
    provider = provider.lower()
    if hk_t3_days is not None and (
        (provider, dataset_key) != ("fmp", "hk_equity_fmp_eod")
        or granularity != "date"
        or member_scope != "gaps"
        or symbols is not None
        or len(hk_t3_days) != 4
        or not start_date == end_date == hk_t3_days[0]
    ):
        raise HistoricalBackfillError("invalid HK T+3 scope")
    if not_before is not None and (not_before.tzinfo is None or granularity != "date"):
        raise HistoricalBackfillError("not_before needs a timezone and a date request")
    if granularity == MONTH_GRANULARITY:
        if member_scope not in (None, "gaps", "symbols"):
            raise HistoricalBackfillScopeError(
                "full_refetch_unsupported", "a month backfill fetches only missing days"
            )
        return await _create_month_request(
            db,
            provider=provider,
            dataset_key=dataset_key,
            start_date=start_date,
            end_date=end_date,
            request_key=request_key,
            created_by=created_by,
            today=today or _request_today(provider, dataset_key),
            symbols=sorted(set(symbols)) if symbols else None,
        )
    cohort = historical_cohort(provider, dataset_key)
    symbols = sorted(set(symbols)) if symbols else None
    selection = _selection(
        resolve_member_scope(provider, dataset_key, symbols, member_scope), symbols
    )
    if symbols is not None and len(symbols) > MAX_SELECTED_SYMBOLS:
        raise HistoricalBackfillError(f"a symbol list holds at most {MAX_SELECTED_SYMBOLS} symbols")
    if cohort == "current_release":
        from app.services.provider_work import lock_lane

        await lock_lane(db, provider, work_lane(provider, dataset_key))
    today = today or _request_today(provider, dataset_key)
    max_days = _max_backfill_days(provider, dataset_key)
    if start_date < today - timedelta(days=max_days - 1) or end_date > today:
        raise HistoricalBackfillError(
            f"backfill dates must be within the latest {max_days} calendar days"
        )
    span = min(max_days, MAX_REQUEST_SPAN_DAYS)
    if (end_date - start_date).days >= span:
        raise HistoricalBackfillError(f"backfill range exceeds {span} days")
    existing = (
        await db.execute(
            select(HistoricalBackfillRequest)
            .options(selectinload(HistoricalBackfillRequest.items))
            .where(HistoricalBackfillRequest.request_key == request_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if (
            existing.provider != provider
            or existing.dataset_key != dataset_key
            or existing.start_date != start_date
            or existing.end_date != end_date
            or request_selection(existing) != selection
        ):
            raise HistoricalBackfillConflictError("request_key is already bound to another scope")
        return existing, True
    dataset = await db.get(DatasetRegistry, dataset_key)
    if dataset is None or not dataset.is_active:
        raise HistoricalBackfillError("dataset is not active")
    if not _supports_backfill(provider, dataset_key):
        raise HistoricalBackfillError("provider does not support historical backfill for dataset")
    if not await _provider_scope_active(db, provider, dataset_key):
        raise HistoricalBackfillError("provider is not active for dataset")
    universe_snapshot: dict[str, Any] | None = None
    if cohort == "current_release":
        universe_snapshot = await _current_release_snapshot(
            db, dataset, provider=provider, dataset_key=dataset_key, today=today
        )
    calendar = await effective_days(
        db, dataset_calendar_market(dataset_key, dataset.market), start_date, end_date
    )
    unpublished = [day["trade_date"] for day in calendar if day["calendar_source"] != "published"]
    if unpublished and calendar_required(provider, dataset_key):
        raise HistoricalBackfillError(
            "published exchange calendar required for "
            f"{unpublished[0]}..{unpublished[-1]} ({len(unpublished)} days)"
        )
    # Historical dates follow the same calendar switch as the provider's daily plans.
    policy = execution_policy(provider)
    if cohort == "dated_release":
        # Every acquired date backfills its whole mapped Full release, never a static list.
        universe_snapshot = await _bind_full_releases(
            db,
            provider=provider,
            dataset_key=dataset_key,
            days=[
                date.fromisoformat(day["trade_date"])
                for day in calendar
                if not (policy["skip_non_trading_days"] and not day["is_open"])
            ],
            # A date fetches only its gaps or the chosen symbols unless the request
            # asked for every member (#731, #827).
            selection=selection,
        )
    elif cohort == "current_release" and selection is not None:
        assert universe_snapshot is not None
        # The current cohort serves every date; each date freezes its own gaps or the
        # chosen symbols from it (#827), reading the range's stored rows once (#966).
        current_days = [
            date.fromisoformat(day["trade_date"])
            for day in calendar
            if not (policy["skip_non_trading_days"] and not day["is_open"])
        ]
        candidates = universe_snapshot["members"]
        if hk_t3_days is not None:
            from app.services.hk_t3 import eligible_members

            candidates = await eligible_members(db, hk_t3_days, candidates)
        universe_snapshot = {
            **universe_snapshot,
            "selection": selection,
            "dates": await _select_current_dates(
                db,
                provider=provider,
                dataset_key=dataset_key,
                days=current_days,
                members=candidates,
                symbols=selection.get("symbols"),
                range_stored=(
                    await _range_stored(
                        db,
                        provider=provider,
                        dataset_key=dataset_key,
                        candidates=dict.fromkeys(current_days, candidates),
                    )
                    if selection.get("mode") == "gaps"
                    else None
                ),
            ),
        }
    if symbols is not None and universe_snapshot is not None:
        listed = {
            key
            for binding in universe_snapshot.get("dates", {}).values()
            for key in binding["selected"]
        }
        if provider == "factset":
            # Already filled symbols are known, even when all dates skip them.
            listed = {member["member_key"] for member in universe_snapshot["members"]}
        unknown = sorted(set(symbols) - listed)
        if unknown:
            raise HistoricalBackfillError(
                "symbols are in no date's universe: " + ", ".join(unknown[:20])
            )
    now = utc_now()
    row = HistoricalBackfillRequest(
        request_id=uuid7(),
        request_key=request_key,
        provider=provider,
        dataset_key=dataset_key,
        market=dataset.market,
        start_date=start_date,
        end_date=end_date,
        created_by=created_by,
        status="queued",
        universe_snapshot=universe_snapshot,
    )

    def item_status(day: dict) -> str:
        if policy["skip_non_trading_days"] and not day["is_open"]:
            return "skipped_calendar"
        binding = (universe_snapshot or {}).get("dates", {}).get(day["trade_date"], {})
        # A selection that leaves the date no member fetches nothing (#731).
        return "skipped_no_members" if binding.get("selected") == [] else "pending"

    statuses = {day["trade_date"]: item_status(day) for day in calendar}
    row.items = [
        HistoricalBackfillItem(
            item_id=uuid7(),
            trade_date=date.fromisoformat(day["trade_date"]),
            status=statuses[day["trade_date"]],
            completed_at=now if statuses[day["trade_date"]] in SKIPPED_ITEM_STATUSES else None,
            calendar_snapshot={**day, "policy": policy, "snapshot_origin": "creation"},
        )
        for day in calendar
    ]
    if all(item.status in SKIPPED_ITEM_STATUSES for item in row.items):
        row.status, row.completed_at = "completed", now
    db.add(row)
    await db.flush()
    from app.services.provider_work import enqueue

    for item in row.items:
        if item.status != "pending":
            continue
        snapshot = item.calendar_snapshot
        assert snapshot is not None
        ready = data_ready_at(provider, dataset_key, item.trade_date, snapshot)
        await enqueue(
            db,
            provider=provider,
            stable_key=f"historical:{item.item_id}",
            kind="historical",
            dataset_key=dataset_key,
            trade_date=item.trade_date,
            scope={
                "item_id": str(item.item_id),
                "request_id": str(row.request_id),
                **({"hk_t3_days": [day.isoformat() for day in hk_t3_days]} if hk_t3_days else {}),
                # Only newly requested full HK refetches can replace legacy bars.
                **(
                    {"hk_replace_factset": True}
                    if (provider, dataset_key, member_scope) == ("fmp", "hk_equity_fmp_eod", "all")
                    else {}
                ),
            },
            not_before=max(ready, not_before) if not_before else ready,
        )
    return row, False


async def list_requests(
    db: AsyncSession, *, page: int, page_size: int
) -> tuple[list[HistoricalBackfillRequest], int]:
    from sqlalchemy import func

    total = int(
        (await db.execute(select(func.count()).select_from(HistoricalBackfillRequest))).scalar_one()
    )
    rows = (
        (
            await db.execute(
                select(HistoricalBackfillRequest)
                .options(selectinload(HistoricalBackfillRequest.items))
                .order_by(
                    HistoricalBackfillRequest.created_at.desc(),
                    HistoricalBackfillRequest.request_id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .unique()
        .all()
    )
    return list(rows), total


ITEM_SUMMARY_FIELDS = (
    "item_id",
    "trade_date",
    "status",
    "unlisted_symbols",
    "started_at",
    "completed_at",
    "failure_code",
    "failure_message",
    "run_id",
)


# Members of a settled date that wrote no data, counted by reason (else outcome).
_MEMBER_REASONS: Label[Any] = literal_column(
    """(
        SELECT jsonb_object_agg(reason, members)
        FROM (
            SELECT coalesce(member->>'reason', member->>'outcome') AS reason,
                   count(*) AS members
            FROM jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(historical_backfill_item.result_evidence->'members')
                        = 'array'
                    THEN historical_backfill_item.result_evidence->'members'
                    ELSE '[]'::jsonb
                END
            ) AS member
            WHERE member->>'outcome' IS NOT NULL AND member->>'outcome' <> 'data'
            GROUP BY 1
        ) AS reasons
    )"""
).label("member_reasons")


async def list_request_summaries(
    db: AsyncSession, *, page: int, page_size: int, include_items: bool = True
) -> tuple[list[tuple[HistoricalBackfillRequest, dict[str, int], list[dict]]], int]:
    """A page of requests with per-status item counts, in a fixed number of reads.

    Items carry only their summary fields; calendar snapshots and result evidence
    stay with the per-request item read, so a page never grows with evidence size.
    """
    from sqlalchemy import func

    total = int(
        (await db.execute(select(func.count()).select_from(HistoricalBackfillRequest))).scalar_one()
    )
    requests = list(
        (
            await db.scalars(
                select(HistoricalBackfillRequest)
                .order_by(
                    HistoricalBackfillRequest.created_at.desc(),
                    HistoricalBackfillRequest.request_id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    )
    ids = [row.request_id for row in requests]
    counts: dict[Any, dict[str, int]] = {request_id: {} for request_id in ids}
    items: dict[Any, list[dict]] = {request_id: [] for request_id in ids}
    if ids:
        for request_id, status, count in (
            await db.execute(
                select(
                    HistoricalBackfillItem.request_id,
                    HistoricalBackfillItem.status,
                    func.count(),
                )
                .where(HistoricalBackfillItem.request_id.in_(ids))
                .group_by(HistoricalBackfillItem.request_id, HistoricalBackfillItem.status)
            )
        ).all():
            counts[request_id][status] = count
        if include_items:
            columns = [getattr(HistoricalBackfillItem, name) for name in ITEM_SUMMARY_FIELDS]
            for row in (
                await db.execute(
                    select(HistoricalBackfillItem.request_id, *columns)
                    .where(HistoricalBackfillItem.request_id.in_(ids))
                    .order_by(HistoricalBackfillItem.request_id, HistoricalBackfillItem.trade_date)
                )
            ).mappings():
                items[row["request_id"]].append({name: row[name] for name in ITEM_SUMMARY_FIELDS})
        by_id = {row.request_id: row for row in requests}
        for request_id, rows in items.items():
            for item in rows:
                item["release_basis"] = release_basis(by_id[request_id], item["trade_date"])
    return [(row, counts[row.request_id], items[row.request_id]) for row in requests], total


async def list_request_items(
    db: AsyncSession,
    request_id: Any,
    *,
    page: int,
    page_size: int,
    include_evidence: bool = False,
) -> tuple[list[dict], int] | None:
    """One request's items by trade date; evidence only when asked for."""
    from sqlalchemy import func

    request = await db.get(HistoricalBackfillRequest, request_id)
    if request is None:
        return None
    names = (
        (*ITEM_SUMMARY_FIELDS, "calendar_snapshot", "result_evidence")
        if include_evidence
        else (ITEM_SUMMARY_FIELDS)
    )
    total = int(
        await db.scalar(
            select(func.count())
            .select_from(HistoricalBackfillItem)
            .where(HistoricalBackfillItem.request_id == request_id)
        )
        or 0
    )
    rows = (
        await db.execute(
            select(*(getattr(HistoricalBackfillItem, name) for name in names), _MEMBER_REASONS)
            .where(HistoricalBackfillItem.request_id == request_id)
            .order_by(HistoricalBackfillItem.trade_date)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).mappings()
    return [
        {
            **{name: row[name] for name in names},
            "member_reasons": row["member_reasons"],
            "release_basis": release_basis(request, row["trade_date"]),
        }
        for row in rows
    ], total


async def list_enabled_scopes(db: AsyncSession) -> list[tuple[str, str, str, bool]]:
    """Expose only configured active scopes; no credential information leaks."""
    rows: list[tuple[str, str, str, bool]] = []
    for (provider, dataset_key), capability in CAPABILITIES.items():
        if not _supports_backfill(provider, dataset_key):
            continue
        dataset = await db.get(DatasetRegistry, dataset_key)
        if dataset is None or not dataset.is_active:
            continue
        if await _provider_scope_active(db, provider, dataset_key):
            rows.append(
                (
                    provider,
                    dataset_key,
                    dataset.market,
                    capability == "executable" or capability == "declared",
                )
            )
    return rows


async def preview_request(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    start_date: date,
    end_date: date,
    today: date | None = None,
    symbols: list[str] | None = None,
    member_scope: str | None = None,
) -> tuple[str | None, str | None, list[tuple[date, bool, str | None]]]:
    """Return a no-write operator preview; every selected day is explained."""
    provider = provider.lower()
    today = today or _request_today(provider, dataset_key)
    dataset = await db.get(DatasetRegistry, dataset_key)
    market = dataset.market if dataset is not None else None
    max_days = _max_backfill_days(provider, dataset_key)
    scope_reason: str | None = None
    if end_date < start_date:
        scope_reason = "date_order_invalid"
    elif start_date < today - timedelta(days=max_days - 1) or end_date > today:
        scope_reason = f"outside_latest_{max_days}_days"
    elif (end_date - start_date).days >= min(max_days, MAX_REQUEST_SPAN_DAYS):
        # Creation refuses it; a longer reach is submitted as consecutive segments.
        scope_reason = f"range_exceeds_{min(max_days, MAX_REQUEST_SPAN_DAYS)}_days"
    elif dataset is None or not dataset.is_active:
        scope_reason = "dataset_inactive"
    elif not _supports_backfill(provider, dataset_key):
        scope_reason = "provider_dataset_unsupported"
    elif (scope_error := _scope_error(provider, dataset_key, symbols, member_scope)) is not None:
        # Creation refuses a scope the feed lacks, such as a symbol list for a feed
        # that fetches its whole cohort.
        scope_reason = scope_error
    elif not await _provider_scope_active(db, provider, dataset_key):
        scope_reason = "provider_scope_inactive"
    if end_date < start_date:
        return market, scope_reason, []
    calendar_rows = (
        {
            date.fromisoformat(day["trade_date"]): day
            for day in await effective_days(
                db, dataset_calendar_market(dataset_key, market), start_date, end_date
            )
        }
        if market is not None
        else {}
    )
    # Creation refuses the whole range, so the preview does too.
    if (
        scope_reason is None
        and calendar_required(provider, dataset_key)
        and any(day["calendar_source"] != "published" for day in calendar_rows.values())
    ):
        scope_reason = "calendar_unpublished"
    # The same switch creation applies; an out-of-scope preview marks no closed days.
    skip_non_trading = scope_reason is None and execution_policy(provider)["skip_non_trading_days"]
    days: list[tuple[date, bool, str | None]] = []
    current = start_date
    while current <= end_date:
        if scope_reason is not None:
            days.append((current, False, scope_reason))
        elif skip_non_trading and not calendar_rows[current]["is_open"]:
            days.append((current, False, "market_closed"))
        else:
            days.append((current, True, None))
        current += timedelta(days=1)
    return market, scope_reason, days


async def _cancel_queued_item_work(
    db: AsyncSession, item: HistoricalBackfillItem, *, provider: str, now: datetime
) -> None:
    """Project a terminal domain decision without abandoning retained deliveries.

    Callers hold the provider transaction lock before locking request/item rows.
    """
    from app.models.provider_work import ProviderWork, ProviderWorkAttempt, ProviderWorkReceipt
    from app.services.provider_work import environment, has_prepared

    work = await db.scalar(
        select(ProviderWork).where(
            ProviderWork.environment == environment(),
            ProviderWork.provider == provider,
            ProviderWork.stable_key == f"historical:{item.item_id}",
        )
    )
    if work is None or work.state != "queued":
        return
    retained = await has_prepared(db, work.work_id) or bool(
        await db.scalar(
            select(ProviderWorkReceipt.run_id)
            .where(ProviderWorkReceipt.work_id == work.work_id)
            .limit(1)
        )
    )
    if not retained:
        work.state, work.completed_at = "cancelled", now
    for attempt in await db.scalars(
        select(ProviderWorkAttempt).where(
            ProviderWorkAttempt.work_id == work.work_id, ProviderWorkAttempt.state == "queued"
        )
    ):
        if retained:
            attempt.drain_only = True
        else:
            attempt.state, attempt.outcome, attempt.settled_at = "settled", "cancelled", now


async def cancel_request(
    db: AsyncSession, request_id: UUID, *, actor: str
) -> HistoricalBackfillRequest:
    from app.services.provider_work import lock_lane

    initial = await db.get(HistoricalBackfillRequest, request_id)
    if initial is not None:
        await lock_lane(db, initial.provider, work_lane(initial.provider, initial.dataset_key))
    row = (
        await db.execute(
            select(HistoricalBackfillRequest)
            .options(selectinload(HistoricalBackfillRequest.items))
            .where(HistoricalBackfillRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise HistoricalBackfillError("backfill request not found")
    if row.status in {"completed", "partial", "failed", "cancelled"}:
        raise HistoricalBackfillConflictError("backfill request is already terminal")
    now = utc_now()
    row.status, row.cancelled_by, row.cancelled_at = "cancelled", actor, now
    for item in row.items:
        await _cancel_queued_item_work(db, item, provider=row.provider, now=now)
        if item.status in {"pending", "running"}:
            item.status, item.completed_at = "cancelled", now
            item.lease_token, item.lease_expires_at = None, None
    await db.flush()
    return row


def _in_lane(provider: str, lane: str):
    """Requests whose dataset's work runs in ``lane``; historical follows the feed's lane."""
    elsewhere = other_lane_datasets(provider)
    if lane != DEFAULT_LANE:
        return HistoricalBackfillRequest.dataset_key.in_(
            sorted(key for key, other in elsewhere.items() if other == lane)
        )
    if not elsewhere:
        return literal(True)
    return HistoricalBackfillRequest.dataset_key.not_in(sorted(elsewhere))


async def expire_requests(
    db: AsyncSession, *, provider: str, now: datetime, lane: str = DEFAULT_LANE
) -> None:
    """Apply the original window under the lane lock, preserving retained drains."""
    # Rows past the latest feed cutoff are a superset; each is checked against its own feed.
    expiry_date = _latest_expiry_cutoff(provider, now)
    expired = (
        (
            await db.execute(
                select(HistoricalBackfillItem)
                .join(HistoricalBackfillRequest)
                .options(
                    selectinload(HistoricalBackfillItem.request).selectinload(
                        HistoricalBackfillRequest.items
                    )
                )
                .where(
                    HistoricalBackfillRequest.provider == provider,
                    _in_lane(provider, lane),
                    HistoricalBackfillRequest.status.in_(("queued", "running")),
                    HistoricalBackfillItem.status.in_(("pending", "running")),
                    HistoricalBackfillItem.trade_date < expiry_date,
                    # A month backfill is not bound by the lookback window (#731).
                    _not_month_request(),
                )
                .order_by(HistoricalBackfillRequest.created_at, HistoricalBackfillItem.trade_date)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .unique()
    )
    for item in expired:
        # Rows are selected before the first request is failed. Skip stale
        # sibling objects in that materialized result so one expired earliest
        # date fails and every later date remains cancelled.
        if item.status not in {"pending", "running"} or item.request.status not in {
            "queued",
            "running",
        }:
            continue
        if item.trade_date >= expiry_cutoff(provider, item.request.dataset_key, now):
            continue
        item.status, item.completed_at = "failed", now
        item.failure_code, item.failure_message = "BACKFILL_EXPIRED", "historical date expired"
        item.lease_token, item.lease_expires_at = None, None
        request = item.request
        request.status, request.completed_at = "failed", now
        request.failure_code, request.failure_message = (
            "BACKFILL_EXPIRED",
            "historical date expired",
        )
        for sibling in request.items:
            if sibling.status in {"pending", "running"}:
                sibling.status, sibling.completed_at = "cancelled", now
                sibling.lease_token, sibling.lease_expires_at = None, None
            await _cancel_queued_item_work(db, sibling, provider=provider, now=now)


async def reconcile_cancelled_queue(
    db: AsyncSession, *, provider: str, lane: str = DEFAULT_LANE, now: datetime | None = None
) -> None:
    """Defend the lane's FIFO eligibility against expiry or a terminal domain transition."""
    from app.models.provider_work import ProviderWork
    from app.services.provider_work import environment

    await expire_requests(db, provider=provider, now=now or utc_now(), lane=lane)
    # Cancelled dates stay cancelled; only those whose work is still queued need
    # projecting. Re-checking every one cost a statement each on every claim (#791).
    for item in await db.scalars(
        select(HistoricalBackfillItem)
        .join(HistoricalBackfillRequest)
        .join(
            ProviderWork,
            (ProviderWork.environment == environment())
            & (ProviderWork.provider == provider)
            & (ProviderWork.lane == lane)
            & (
                ProviderWork.stable_key
                == func.concat("historical:", cast(HistoricalBackfillItem.item_id, String))
            ),
        )
        .where(
            HistoricalBackfillRequest.provider == provider,
            HistoricalBackfillRequest.status.in_(("cancelled", "failed")),
            HistoricalBackfillItem.status == "cancelled",
            ProviderWork.state == "queued",
        )
    ):
        await _cancel_queued_item_work(db, item, provider=provider, now=utc_now())


async def claim_next_item(
    db: AsyncSession,
    *,
    provider: str,
    allowed_datasets: list[str] | None,
    now: datetime | None = None,
) -> HistoricalBackfillItem | None:
    """Project the fenced FIFO owner's historical date into its item lease.

    Dates initially enqueue in order, but a delayed tail retry does not block
    later runnable dates. This projection never selects an independent lease.
    """
    now = now or utc_now()

    from app.services.provider_work import ProviderWorkError, fence, has_prepared, lock_work_lane

    identity = db.info.get("provider_work")
    if identity is None:
        raise HistoricalBackfillConflictError("provider work protocol is required")
    # The owner's work names the lane; a historical date runs in its feed's lane.
    lane = (await lock_work_lane(db, provider, identity["work_id"])).lane
    await expire_requests(db, provider=provider, now=now, lane=lane)
    try:
        work, _, owner = await fence(
            db,
            provider=provider,
            work_id=identity["work_id"],
            generation=identity["generation"],
            token=identity["token"],
            # A recovered closed round may only replay its prepared
            # receipts and prove completion; per-operation authorization
            # still rejects every new acquisition in that state.
            acquisition=False,
        )
    except ProviderWorkError as exc:
        raise HistoricalBackfillConflictError(str(exc)) from exc
    if work.kind != "historical" or work.dataset_key not in (allowed_datasets or []):
        raise HistoricalBackfillConflictError("provider work historical scope differs")
    item_id = UUID(work.scope.get("item_id", work.scope.get("legacy_id")))
    item = await db.scalar(
        select(HistoricalBackfillItem)
        .options(selectinload(HistoricalBackfillItem.request))
        .where(HistoricalBackfillItem.item_id == item_id)
    )
    from app.models.provider_work import ProviderWorkReceipt

    retained = await has_prepared(db, work.work_id) or bool(
        await db.scalar(
            select(ProviderWorkReceipt.run_id)
            .where(ProviderWorkReceipt.work_id == work.work_id)
            .limit(1)
        )
    )
    cancelled_prepared = bool(item and item.request.status in {"cancelled", "failed"} and retained)
    if (
        item is None
        or (not cancelled_prepared and item.request.status not in {"queued", "running"})
        or not _session_closed(item, now)
    ):
        return None
    if cancelled_prepared:
        item.lease_token, item.lease_expires_at = owner.token, owner.expires_at
        await db.flush()
        return item
    item.status, item.started_at = "running", item.started_at or now
    item.lease_token, item.lease_expires_at = owner.token, owner.expires_at
    item.lease_attempt += 1
    item.request.status, item.request.started_at = "running", item.request.started_at or now
    await db.flush()
    return item


async def authorize_item(
    db: AsyncSession,
    item_id: UUID,
    *,
    provider: str,
    allowed_datasets: list[str] | None,
    lease_token: UUID,
) -> tuple[bool, datetime, datetime | None, UUID, str]:
    """Read the current lease without renewing it or changing work state."""
    row = (
        await db.execute(
            select(HistoricalBackfillItem, HistoricalBackfillRequest)
            .join(HistoricalBackfillRequest)
            .where(
                HistoricalBackfillItem.item_id == item_id,
                HistoricalBackfillRequest.provider == provider,
            )
            .execution_options(populate_existing=True)
        )
    ).first()
    checked_at = utc_now()
    if row is None:
        raise HistoricalBackfillError("backfill item not found")
    item, request = row
    from app.services.source_clients import PROVIDER_DATASET_SCOPE

    expected = PROVIDER_DATASET_SCOPE.get(provider, ())
    if (
        not isinstance(allowed_datasets, list)
        or not allowed_datasets
        or any(not isinstance(key, str) or key not in expected for key in allowed_datasets)
        or len(allowed_datasets) != len(set(allowed_datasets))
        or request.dataset_key not in allowed_datasets
    ):
        raise HistoricalBackfillError("backfill item not found")
    projected_expiry = None
    from app.models.provider_work import ProviderWork, ProviderWorkAttempt, ProviderWorkOwner
    from app.services.provider_work import environment

    owner = await db.get(
        ProviderWorkOwner,
        (environment(), provider, work_lane(provider, request.dataset_key)),
        populate_existing=True,
    )
    attempt = (
        await db.get(ProviderWorkAttempt, owner.attempt_id) if owner and owner.attempt_id else None
    )
    work = await db.get(ProviderWork, attempt.work_id) if attempt else None
    allowed = bool(
        work
        and work.stable_key == f"historical:{item_id}"
        and owner
        and owner.token == lease_token
        and owner.expires_at
        and owner.expires_at > checked_at
        and attempt
        and attempt.state == "open"
        and request.status in {"queued", "running"}
        and item.status == "running"
        and (
            month_request(request)
            or item.trade_date >= expiry_cutoff(provider, request.dataset_key, checked_at)
        )
        and _session_closed(item, checked_at)
    )
    if allowed and owner:
        projected_expiry = owner.expires_at
    return (
        allowed,
        checked_at,
        projected_expiry if allowed else None,
        request.request_id,
        request.dataset_key,
    )


async def complete_item(
    db: AsyncSession,
    item_id: UUID,
    *,
    provider: str,
    outcome: Literal["completed", "partial", "failed"],
    lease_token: UUID,
    run_id: UUID | None,
    failure_code: str | None,
    failure_message: str | None,
    result_evidence: dict | None = None,
) -> HistoricalBackfillItem:
    from app.services import provider_work as queue

    lock_identity = db.info.get("provider_work")
    lane = (
        await queue.lock_work_lane(db, provider, lock_identity["work_id"])
        if lock_identity is not None
        else await queue.lock_lane(db, provider, DEFAULT_LANE)
    ).lane
    item = (
        await db.execute(
            select(HistoricalBackfillItem)
            .join(HistoricalBackfillRequest)
            .options(
                selectinload(HistoricalBackfillItem.request).selectinload(
                    HistoricalBackfillRequest.items
                )
            )
            .where(
                HistoricalBackfillItem.item_id == item_id,
                HistoricalBackfillRequest.provider == provider,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if item is None:
        raise HistoricalBackfillError("backfill item not found")
    completion_report = {
        "outcome": outcome,
        "run_id": str(run_id) if run_id else None,
        "failure_code": failure_code,
        "failure_message": failure_message,
        "result_evidence": result_evidence,
    }
    eod = eod_cohort(item.request)
    if eod:
        from app.models.provider_work import ProviderWork, ProviderWorkAttempt

        replay_identity = db.info.get("provider_work")
        if replay_identity is not None:
            previous = await db.scalar(
                select(ProviderWorkAttempt)
                .join(ProviderWork)
                .where(
                    ProviderWork.work_id == replay_identity["work_id"],
                    ProviderWork.environment == queue.environment(),
                    ProviderWork.provider == provider,
                    ProviderWork.stable_key == f"historical:{item_id}",
                    ProviderWorkAttempt.generation == replay_identity["generation"],
                    ProviderWorkAttempt.token == lease_token,
                    ProviderWorkAttempt.state == "settled",
                )
            )
            if previous is not None:
                if (
                    replay_identity["token"] != lease_token
                    or (previous.proof or {}).get("historical_completion") != completion_report
                    or item.status
                    != (previous.proof or {}).get("historical_item_status", previous.outcome)
                ):
                    raise HistoricalBackfillConflictError("historical completion replay differs")
                return item
    now = utc_now()
    if outcome == "partial" and not eod:
        raise HistoricalBackfillValidationError("partial is restricted to per-member EOD evidence")

    from app.models.provider_work import ProviderWorkOwner
    from app.services.provider_work import environment, fence, prepared_keys

    owner = await db.get(ProviderWorkOwner, (environment(), provider, lane))
    identity = db.info.get("provider_work")
    if identity is None or owner is None:
        raise HistoricalBackfillConflictError("provider work protocol is required")
    owned_work, _, _ = await fence(
        db,
        provider=provider,
        work_id=identity["work_id"],
        generation=identity["generation"],
        token=lease_token,
    )
    if owned_work.kind != "historical" or owned_work.stable_key != f"historical:{item.item_id}":
        raise HistoricalBackfillConflictError("historical completion owner scope differs")
    # An active owner can cross the date boundary before another claim.
    # Apply the domain decision only on this authenticated write path;
    # authorization itself remains a pure observation.
    await expire_requests(db, provider=provider, now=now, lane=lane)
    item.lease_expires_at = owner.expires_at
    if item.request.status == "cancelled" or (
        item.request.status == "failed" and item.status in {"cancelled", "failed"}
    ):
        # Cancellation preserves its terminal decision, while the same
        # fenced owner drains prepared/accepted deliveries. It cannot
        # turn missing members into completed or no-data evidence.
        fence_identity = {
            "provider": provider,
            "work_id": owned_work.work_id,
            "generation": identity["generation"],
            "token": lease_token,
        }
        await queue.close(db, **fence_identity)
        await queue.settle(
            db,
            **fence_identity,
            outcome="failed"
            if outcome == "failed" and failure_code == "PREPARED_DELIVERY_MANUAL_REVIEW"
            else "cancelled",
            failure_code=failure_code
            if failure_code == "PREPARED_DELIVERY_MANUAL_REVIEW"
            else None,
            proof={
                "historical_item_id": str(item_id),
                "cancelled_prepared_drain": True,
                **(
                    {
                        "historical_completion": completion_report,
                        "historical_item_status": item.status,
                    }
                    if eod
                    else {}
                ),
                **(
                    {
                        "manual_pending_prepared": await prepared_keys(db, owned_work.work_id),
                        "manual_reason": "permanent_prepared_delivery_rejection",
                        "source_rejection": failure_message,
                    }
                    if failure_code == "PREPARED_DELIVERY_MANUAL_REVIEW"
                    else {}
                ),
            },
        )
        return item
    if (
        item.request.status == "cancelled"
        or item.status != "running"
        or item.lease_token != lease_token
        or item.lease_expires_at is None
        or item.lease_expires_at <= now
    ):
        raise HistoricalBackfillConflictError("backfill item is not leased")
    eod_evidence = None
    unavailable: dict[str, str] = {}
    halted: dict[str, str] = {}
    complemented: set[str] = set()
    if outcome in {"completed", "partial"} and eod:
        try:
            eod_evidence = EODCompletionEvidence.model_validate(result_evidence)
        except ValueError as exc:
            raise HistoricalBackfillValidationError("EOD completion evidence is invalid") from exc
        try:
            cohort = await frozen_cohort(db, item)
        except HistoricalBackfillError as exc:
            raise HistoricalBackfillValidationError(str(exc)) from exc
        if (
            eod_evidence.item_id != item.item_id
            or eod_evidence.request_id != item.request_id
            or eod_evidence.trade_date != item.trade_date
            or not cohort
            or {member.member_key for member in eod_evidence.members}
            != {member["member_key"] for member in cohort["members"]}
            or eod_evidence.schema_version != _contract_version(item.request)
            or eod_evidence.schema_id != _contract_schema(item.request)
            # A no-data member always cites its durable raw observation.
            or any(
                member.outcome == "no_data" and member.raw is None
                for member in eod_evidence.members
            )
            # A dated release freezes only mapped members.
            or (
                member_cohort(item.request)
                and any(member.outcome == "mapping_gap" for member in eod_evidence.members)
            )
        ):
            raise HistoricalBackfillValidationError("EOD evidence differs from the frozen request")
        from app.services.eod_completion import (
            complemented_members,
            halted_members,
            unavailable_members,
        )

        unavailable = await unavailable_members(
            db,
            provider=provider,
            dataset_key=item.request.dataset_key,
            evidence=eod_evidence,
            current_release=current_release_cohort(item.request),
        )
        # A month takes FinLab's manifest as the answer for a day without a
        # partition (the Owner's choice for history, #731); no daily bar is asked.
        halted = (
            {}
            if month_request(item.request)
            else await halted_members(
                db,
                provider=provider,
                dataset_key=item.request.dataset_key,
                evidence=eod_evidence,
                exclude=set(unavailable),
            )
        )
        partial = _eod_partial(eod_evidence, unavailable.keys() | halted.keys())
        if (
            member_cohort(item.request)
            and outcome != ("partial" if partial else "completed")
            # The Fetcher cannot tell which intraday member without a partition the
            # daily bar explains; Source decides that here (#731).
            and not (outcome == "partial" and eod_evidence.schema_id == "intraday_partition")
        ):
            raise HistoricalBackfillValidationError("EOD outcome differs from its member evidence")
        if outcome == "partial" and not partial:
            # Only unavailable or exchange-halted members are absent: the Fetcher
            # cannot tell a member listed after the date or the exchange's halt
            # record, and an older one counts mapping gaps too.
            outcome = "completed"
        complemented = await complemented_members(
            db,
            provider=provider,
            dataset_key=item.request.dataset_key,
            evidence=eod_evidence,
            exclude=unavailable.keys() | halted.keys(),
        )
        if (
            outcome == "partial"
            and complemented
            and not _eod_partial(eod_evidence, unavailable.keys() | halted.keys() | complemented)
        ):
            # The complement feed already wrote every member still missing (#852).
            outcome = "completed"
        item.result_evidence = eod_evidence.model_dump(mode="json")
    elif outcome == "completed" and futures_report_feed(provider, item.request.dataset_key):
        await _validate_futures_completion(db, item, run_id, result_evidence, now)
        item.result_evidence = result_evidence
    elif outcome == "completed":
        # Every historical date completes by its frozen members' or its report's
        # evidence; requests from before cohorts existed have drained.
        raise HistoricalBackfillValidationError("completed item requires member or report evidence")
    identity = db.info["provider_work"]
    fence_identity = {
        "provider": provider,
        "work_id": identity["work_id"],
        "generation": identity["generation"],
        "token": lease_token,
    }
    await queue.close(db, **fence_identity)
    db.info["historical_completion_validated"] = identity["work_id"]
    no_data = (
        [
            f"{row.product_code}|{row.contract_code}|{row.session}"
            for row in HistoricalResultEvidence.model_validate(result_evidence).rows
            if row.no_trade
        ]
        if futures_report_feed(provider, item.request.dataset_key) and result_evidence
        else []
    )
    from app.services.eod_completion import official_no_data_proof

    await queue.settle(
        db,
        **fence_identity,
        outcome=outcome,
        proof={
            "historical_item_id": str(item_id),
            **(
                {
                    "historical_completion": completion_report,
                    "historical_item_status": outcome,
                }
                if eod
                else {}
            ),
            "no_data": no_data,
            **({"eod": eod_evidence.model_dump(mode="json")} if eod_evidence else {}),
            # Members the provider cannot supply for the date, and why (#593).
            **({"unavailable": unavailable} if unavailable else {}),
            # Missing members the exchange's own feed recorded halted, or listed by
            # neither of its reports (no_trade), for the date.
            **official_no_data_proof(halted),
            # Missing members the complement feed wrote for the date (#852).
            **({"complemented": sorted(complemented)} if complemented else {}),
            **(
                {
                    "manual_pending_prepared": await prepared_keys(db, owned_work.work_id),
                    "manual_reason": "permanent_prepared_delivery_rejection",
                    "source_rejection": failure_message,
                }
                if outcome == "failed" and failure_code == "PREPARED_DELIVERY_MANUAL_REVIEW"
                else {}
            ),
        },
        failure_code=failure_code,
    )
    if eod_evidence is not None:
        from app.services.unlisted_symbols import work_unlisted

        # Writes outside the date's own cohort: supplementary members or unlisted rows.
        item.unlisted_symbols = (
            await work_unlisted(
                db, identity["work_id"], {member.member_key for member in eod_evidence.members}
            )
            or None
        )
    item.status, item.completed_at, item.run_id = outcome, now, run_id
    item.lease_token, item.lease_expires_at = None, None
    item.failure_code = failure_code if outcome == "failed" else None
    item.failure_message = failure_message if outcome == "failed" else None
    request = item.request
    if outcome == "failed":
        request.status, request.completed_at = "failed", now
        request.failure_code, request.failure_message = (
            failure_code or "PROVIDER_FAILED",
            failure_message,
        )
        for sibling in request.items:
            if sibling.status in {"pending", "running"} and sibling.item_id != item.item_id:
                sibling.status, sibling.completed_at = "cancelled", now
                sibling.lease_token, sibling.lease_expires_at = None, None
                await _cancel_queued_item_work(db, sibling, provider=provider, now=now)
    elif all(
        sibling.status in {"completed", "partial", *SKIPPED_ITEM_STATUSES}
        for sibling in request.items
    ):
        request.status = (
            "partial"
            if any(sibling.status == "partial" for sibling in request.items)
            else "completed"
        )
        request.completed_at = now
    await db.flush()
    from app.services.delivery_plan_summary import refresh_summaries_for_historical_members

    proven: set[str] = set()
    if eod_evidence is not None:
        # Written members already refreshed with their runs; no-data proof has no run.
        proven = {
            member.member_key
            for member in eod_evidence.members
            if member.outcome == "no_data" and member.raw is not None
        }
        if eod_evidence.schema_id == "intraday_partition":
            # Members without a partition the daily bar showed untraded (#731).
            proven |= {key for key, reason in halted.items() if reason == "no_trade"}
    elif outcome == "completed" and futures_report_feed(provider, item.request.dataset_key):
        # A futures run's writes count only once this item completes.
        proven = {
            f"{row.product_code}|{row.contract_code}|{row.session}"
            for row in HistoricalResultEvidence.model_validate(result_evidence).rows
        }
    await refresh_summaries_for_historical_members(
        db,
        provider=provider,
        dataset_key=item.request.dataset_key,
        trade_date=item.trade_date,
        member_keys=proven,
    )
    if eod_evidence is not None and proven:
        from app.services.official_halts import citing_feeds

        # An exchange date's halted members reclassify a provider feed citing them.
        for cited_provider, cited_dataset in citing_feeds(provider, item.request.dataset_key):
            await refresh_summaries_for_historical_members(
                db,
                provider=cited_provider,
                dataset_key=cited_dataset,
                trade_date=item.trade_date,
                member_keys=proven,
            )
        await recheck_citing_dates(
            db, provider=provider, dataset_key=item.request.dataset_key, trade_date=item.trade_date
        )
    if eod_evidence is not None and outcome in {"completed", "partial"}:
        from app.services.complement_feeds import complemented_feed

        if complemented_feed(provider, item.request.dataset_key) is not None:
            # The primary feed's partial dates may now hold only members written here.
            await recheck_citing_dates(
                db,
                provider=provider,
                dataset_key=item.request.dataset_key,
                trade_date=item.trade_date,
            )
    return item


async def recheck_citing_dates(
    db: AsyncSession, *, provider: str, dataset_key: str, trade_date: date
) -> list[HistoricalBackfillItem]:
    """Complete a citing feed's partial dates the exchange's newer record now explains.

    A FactSet date reads HKEX's halt and no-trade records once, at its completion. When
    HKEX records the date afterwards (its own backfill or daily ran later), the date's
    remaining gaps may all be members HKEX now proves not trading. Daily plans already
    reclassify on that record; this settles the historical date the same way, so the
    order the two feeds run in no longer decides the outcome. Only ``partial`` becomes
    ``completed``: the stored member evidence and its provider settlement stay as made.
    """
    from app.services.complement_feeds import complemented_feed
    from app.services.eod_completion import (
        complemented_members,
        halted_members,
        unavailable_members,
    )
    from app.services.official_halts import citing_feeds

    # A complement feed's writes settle its primary feed's dates the same way (#852).
    primary = complemented_feed(provider, dataset_key)
    citing = [*citing_feeds(provider, dataset_key), *([primary] if primary else [])]
    settled: list[HistoricalBackfillItem] = []
    for cited_provider, cited_dataset in citing:
        items = await db.scalars(
            select(HistoricalBackfillItem)
            .join(HistoricalBackfillRequest)
            .options(
                selectinload(HistoricalBackfillItem.request).selectinload(
                    HistoricalBackfillRequest.items
                )
            )
            .where(
                HistoricalBackfillRequest.provider == cited_provider,
                HistoricalBackfillRequest.dataset_key == cited_dataset,
                HistoricalBackfillItem.trade_date == trade_date,
                HistoricalBackfillItem.status == "partial",
                HistoricalBackfillItem.result_evidence.is_not(None),
            )
        )
        for item in items:
            try:
                evidence = EODCompletionEvidence.model_validate(item.result_evidence)
            except ValueError:
                continue
            unavailable = await unavailable_members(
                db,
                provider=cited_provider,
                dataset_key=cited_dataset,
                evidence=evidence,
                current_release=current_release_cohort(item.request),
            )
            halted = await halted_members(
                db,
                provider=cited_provider,
                dataset_key=cited_dataset,
                evidence=evidence,
                exclude=set(unavailable),
            )
            complemented = await complemented_members(
                db,
                provider=cited_provider,
                dataset_key=cited_dataset,
                evidence=evidence,
                exclude=unavailable.keys() | halted.keys(),
            )
            if _eod_partial(evidence, unavailable.keys() | halted.keys() | complemented):
                continue
            item.status = "completed"
            request = item.request
            if request.status == "partial" and not any(
                sibling.status == "partial" for sibling in request.items
            ):
                request.status = "completed"
            settled.append(item)
    if settled:
        await db.flush()
    return settled


async def validate_eod_historical_delivery(
    db: AsyncSession,
    request: MarketEODIngressRequest
    | MarketEODIngressRequestV2
    | ExchangeDailyQuoteIngressRequest
    | InstitutionalFlowSummaryIngressRequest
    | InstitutionalFlowStockIngressRequest
    | IntradayPartitionIngressRequest
    | IntradayMonthIngressRequest
    | CorporateActionCalendarIngressRequest,
) -> None:
    """One frozen-cohort member delivery (current or dated release cohort) of a leased date.

    A month item (#731) takes one symbol's month instead: every delivered day must be
    one of the month's frozen days, and nothing outside the cohort is accepted.
    """
    from app.services.provider_work import fence, prepared_descriptors

    provider = request.source
    if request.delivery is None:
        raise HistoricalBackfillValidationError("historical EOD delivery requires fenced work")
    try:
        item_id = UUID(request.delivery.work_item_id.removeprefix("historical:"))
    except ValueError as exc:
        raise HistoricalBackfillValidationError("historical work identity is invalid") from exc
    item = await db.scalar(
        select(HistoricalBackfillItem)
        .options(selectinload(HistoricalBackfillItem.request))
        .where(HistoricalBackfillItem.item_id == item_id)
    )
    identity = db.info.get("provider_work")
    if item is None or identity is None:
        raise HistoricalBackfillValidationError("historical work is unavailable")
    if item.request.provider != provider or not eod_cohort(item.request):
        raise HistoricalBackfillValidationError("historical delivery is outside its frozen cohort")
    work, _, _ = await fence(
        db, provider=provider, **{key: identity[key] for key in ("work_id", "generation", "token")}
    )
    descriptor = (await prepared_descriptors(db, work.work_id, request.idempotency_key)).get(
        request.idempotency_key
    )
    retained = descriptor is not None and descriptor["body_sha256"] == db.info.get(
        "provider_work_body_sha256"
    )
    now = utc_now()
    try:
        snapshot = await frozen_cohort(db, item) or {}
    except HistoricalBackfillError as exc:
        raise HistoricalBackfillValidationError(str(exc)) from exc
    # Supplementary members are identity-checked like members; only expected differs.
    members = {
        row["symbol"]: row
        for row in (*snapshot.get("members", []), *snapshot.get("supplementary", []))
    }
    unlisted = {row.symbol for row in request.payload.data} - set(members)
    if unlisted and month_request(item.request):
        raise HistoricalBackfillValidationError("historical delivery is outside its frozen cohort")
    if unlisted:
        from app.services.ingress_contracts import parse_dataset_contract_declaration
        from app.services.unlisted_symbols import unlisted_allowed

        dataset = await db.get(DatasetRegistry, request.dataset_key)
        declaration = parse_dataset_contract_declaration(dataset.config) if dataset else None
        # Served rows outside the cohort are written in the dataset's own currency.
        if (
            declaration is None
            or any(
                row.symbol in unlisted
                and (getattr(row, "currency", None) or declaration.defaults.currency)
                != declaration.defaults.currency
                for row in request.payload.data
            )
            or not await unlisted_allowed(
                db, provider=provider, dataset_key=request.dataset_key, symbols=unlisted
            )
        ):
            raise HistoricalBackfillValidationError(
                "historical delivery is outside its frozen cohort"
            )
    # A current-release cohort always states the listing; Full release rows may
    # leave it to the member.
    strict_symbol = current_release_cohort(item.request)
    if (
        work.kind != "historical"
        or work.stable_key != f"historical:{item.item_id}"
        or item.request.dataset_key != request.dataset_key
        or request.schema_version != _contract_version(item.request)
        or (
            not retained
            and (
                item.request.status not in {"queued", "running"}
                or item.status != "running"
                or item.lease_token != identity["token"]
                or item.lease_expires_at is None
                or item.lease_expires_at <= now
            )
        )
        or request.payload.batch.delivery_mode != "backfill"
        or not _delivered_dates_frozen(item, request)
        or request.delivery.target_data_date != item.trade_date
        or request.fetched_at > now + timedelta(minutes=5)
        or not _session_closed(item, request.fetched_at)
        or any(
            members[row.symbol]["mapping_status"] != "mapped"
            or (strict_symbol or _source_symbol(row) is not None)
            and _source_symbol(row) != members[row.symbol]["provider_symbol"]
            # An intraday row states no currency, so there is none to compare.
            or hasattr(row, "currency")
            and (strict_symbol or row.currency is not None)
            and row.currency != members[row.symbol]["currency"]
            for row in request.payload.data
            if row.symbol in members
        )
    ):
        raise HistoricalBackfillValidationError("historical delivery is outside its frozen cohort")


def _delivered_dates_frozen(item: HistoricalBackfillItem, request) -> bool:
    """A date's delivery covers exactly its date; a month's, its month and frozen days."""
    batch = request.payload.batch
    if not month_request(item.request):
        return (
            not isinstance(request, IntradayMonthIngressRequest)
            and batch.data_date == item.trade_date
            and batch.coverage_start_date == item.trade_date
            and batch.coverage_end_date == item.trade_date
            and all(row.trade_date == item.trade_date for row in request.payload.data)
        )
    month = (item.calendar_snapshot or {}).get("month") or {}
    allowed = {day for day in month.get("days", [])}
    return (
        isinstance(request, IntradayMonthIngressRequest)
        and batch.coverage_start_date.isoformat() == month.get("start")
        and batch.coverage_end_date.isoformat() == month.get("end")
        and all(
            trade_date.isoformat() in allowed
            for row in request.payload.data
            for trade_date in row_trade_dates(row)
        )
    )


def _source_symbol(row) -> str | None:
    """The provider's own symbol; an exchange's quote is keyed by the listed code itself."""
    return getattr(row, "source_symbol", row.symbol)


def _contract_schema(request: HistoricalBackfillRequest) -> str:
    feed = catalog_feed(request.provider, request.dataset_key)
    if feed is None:
        raise HistoricalBackfillValidationError("historical feed is not in the catalog")
    return feed.contract.schema_id


def _contract_version(request: HistoricalBackfillRequest) -> int:
    """Every historical delivery uses its feed's current contract version.

    A month backfill delivers whole months, the intraday contract's month version.
    """
    if month_request(request):
        return MONTH_CONTRACT_VERSION
    feed = catalog_feed(request.provider, request.dataset_key)
    if feed is None:
        raise HistoricalBackfillValidationError("historical feed is not in the catalog")
    return feed.contract.current_version


def _eod_partial(evidence: EODCompletionEvidence, resolved: Collection[str]) -> bool:
    """A date stays partial only for a member the provider could still supply.

    ``resolved`` names members that are unavailable or that the exchange recorded not
    trading (halted, or listed by neither report).
    """
    return any(
        member.outcome not in {"data", "no_data"} and member.member_key not in resolved
        for member in evidence.members
    )


def _valid_completed_run(run: IngestionRun | None, item: HistoricalBackfillItem) -> bool:
    if run is None or item.request is None:
        return False
    return (
        run.source == item.request.provider
        and run.dataset_key == item.request.dataset_key
        and run.batch_data_date == item.trade_date
        and run.status == "completed"
        and isinstance(run.schema_id, str)
        and run.schema_version is not None
        and isinstance(run.delivery_mode, str)
        and run.total_records == run.success_records
        and run.failed_records == 0
    )


async def _validate_futures_completion(
    db: AsyncSession,
    item: HistoricalBackfillItem,
    run_id: UUID | None,
    evidence: dict | None,
    now: datetime,
) -> None:
    from app.models.raw import RawMarketPayload
    from app.models.registry import DeliveryMemberEvidence

    try:
        proof = HistoricalResultEvidence.model_validate(evidence)
    except ValidationError as exc:
        raise HistoricalBackfillValidationError("futures completion evidence is invalid") from exc
    if (
        proof.item_id != item.item_id
        or proof.request_id != item.request_id
        or proof.trade_date != item.trade_date
        or not futures_report_feed(item.request.provider, item.request.dataset_key)
        or proof.fetched_at > now + timedelta(minutes=5)
        or not _session_closed(item, proof.fetched_at)
    ):
        raise HistoricalBackfillValidationError("futures evidence scope or clock differs")
    data_rows = [row for row in proof.rows if not row.no_trade]
    if not data_rows:
        if run_id is not None:
            raise HistoricalBackfillValidationError(
                "no-data-only completion must not include a run"
            )
        return
    run = await db.get(IngestionRun, run_id, with_for_update=True) if run_id else None
    if not _valid_completed_run(run, item):
        raise HistoricalBackfillValidationError("Source run does not match completed backfill item")
    assert run is not None
    expected_work_item = f"historical:{item.item_id}"
    if (
        run.schema_id != "futures_eod"
        or run.schema_version != _contract_version(item.request)
        or run.delivery_mode != "backfill"
        or run.coverage_start_date != item.trade_date
        or run.coverage_end_date != item.trade_date
        or run.total_records != len(data_rows)
        or (run.metadata_ or {}).get("delivery", {}).get("work_item_id") != expected_work_item
    ):
        raise HistoricalBackfillValidationError("Source run is outside the historical item")
    raw = await db.get(RawMarketPayload, run.raw_payload_id) if run.raw_payload_id else None
    batch = raw.payload.get("batch", {}) if raw is not None else {}
    if (
        raw is None
        or batch.get("source_raw_ref") != proof.manifest.ref
        or batch.get("source_raw_sha256") != proof.manifest.sha256
        or raw.fetched_at != proof.fetched_at
        or raw.payload.get("data") != [row.model_dump(mode="json") for row in data_rows]
    ):
        raise HistoricalBackfillValidationError("Source raw manifest differs from completion proof")
    canonical = (
        await db.scalars(
            select(DeliveryMemberEvidence.member_key).where(
                DeliveryMemberEvidence.run_id == run.run_id
            )
        )
    ).all()
    expected = {f"{row.product_code}|{row.contract_code}|{row.session}" for row in data_rows}
    if set(canonical) != expected:
        raise HistoricalBackfillValidationError("futures canonical member proof is incomplete")


async def validate_futures_historical_delivery(db: AsyncSession, request) -> None:
    """A leased historical item is the authority for this Source-only write path."""
    try:
        item_id = UUID(request.delivery.work_item_id.removeprefix("historical:"))
    except (AttributeError, ValueError) as exc:
        raise HistoricalBackfillValidationError("historical item identity is invalid") from exc
    item = (
        await db.scalars(
            select(HistoricalBackfillItem)
            .options(selectinload(HistoricalBackfillItem.request))
            .where(HistoricalBackfillItem.item_id == item_id)
        )
    ).one_or_none()
    now = utc_now()

    cancelled_prepared = False
    if item is not None:
        from app.models.provider_work import ProviderWork, ProviderWorkOwner
        from app.services.provider_work import environment, fence

        owner = await db.get(
            ProviderWorkOwner,
            (
                environment(),
                item.request.provider,
                work_lane(item.request.provider, item.request.dataset_key),
            ),
        )
        if owner is not None:
            item.lease_expires_at = owner.expires_at
        identity = db.info.get("provider_work")
        if identity and (
            item.request.status == "cancelled"
            or item.request.status == "failed"
            and item.status in {"cancelled", "failed"}
        ):
            from app.services.provider_work import prepared_descriptors

            work = await db.get(ProviderWork, identity["work_id"])
            descriptor = (
                (await prepared_descriptors(db, work.work_id, request.idempotency_key)).get(
                    request.idempotency_key
                )
                if work
                else None
            )
            if (
                work
                and work.kind == "historical"
                and work.stable_key == f"historical:{item.item_id}"
                and descriptor
                and descriptor["body_sha256"] == db.info.get("provider_work_body_sha256")
            ):
                await fence(
                    db,
                    provider=item.request.provider,
                    work_id=work.work_id,
                    generation=identity["generation"],
                    token=identity["token"],
                )
                cancelled_prepared = True
    if item is None or (
        not futures_report_feed(item.request.provider, item.request.dataset_key)
        or item.request.dataset_key != request.dataset_key
        or (
            not cancelled_prepared
            and (
                item.request.status not in {"queued", "running"}
                or item.status != "running"
                or item.lease_expires_at is None
                or item.lease_expires_at <= now
            )
        )
        or request.source != item.request.provider
        or request.schema_id != "futures_eod"
        or request.schema_version != _contract_version(item.request)
        or request.payload.batch.delivery_mode != "backfill"
        or request.payload.batch.data_date != item.trade_date
        or request.payload.batch.coverage_start_date != item.trade_date
        or request.payload.batch.coverage_end_date != item.trade_date
        or request.delivery.target_data_date != item.trade_date
        or any(row.trade_date != item.trade_date for row in request.payload.data)
        or request.fetched_at > now + timedelta(minutes=5)
        or not _session_closed(item, request.fetched_at)
    ):
        raise HistoricalBackfillValidationError("historical delivery is outside its leased scope")
