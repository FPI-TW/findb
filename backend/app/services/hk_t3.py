"""One gap-only FMP retry after the third published HK exchange session.

Only HKEX can establish continuity across the intervening sessions. The price
checks are deliberately conservative: never apply a split factor or swap codes.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.execution_profiles import scheduler_key
from app.models.canonical import (
    ExchangeDailyQuote,
    ExchangeReportArchive,
    Instrument,
    MarketDataEOD,
)
from app.models.provider_work import ProviderWork, ProviderWorkReceipt
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPlan,
    HistoricalBackfillRequest,
    SchedulerControl,
    SchedulerDataset,
    UniverseMember,
)
from app.services.effective_calendar import effective_days
from app.services.official_halts import HK_FMP
from app.services.provider_metadata import acquisition_feed
from app.utils import utc_now

if TYPE_CHECKING:
    from app.services.normalize.types import MappedRecord

HK = ZoneInfo("Asia/Hong_Kong")
RETRY_AT = time(21, 30)
CREATED_BY = "system:hk-fmp-t3"


async def session_window(db: AsyncSession, today: date) -> list[date]:
    """T through T+3. Never bridge a day on the weekday fallback calendar."""
    calendar = await effective_days(db, "HK", today - timedelta(days=28), today)
    sessions = []
    for day in reversed(calendar):
        if day["calendar_source"] != "published":
            break
        if day["is_open"]:
            sessions.append(date.fromisoformat(day["trade_date"]))
            if len(sessions) == 4:
                return sessions[::-1]
    return []


def temporary(symbol: str) -> bool:
    # HKEX Stock Code Allocation Plan: Main Board, GEM, RMB Main Board.
    return (
        "02900" <= symbol <= "02999" or "08551" <= symbol <= "08600" or "82900" <= symbol <= "82999"
    )


def valid_quote(
    row: ExchangeDailyQuote | None, board: str, currency: str, previous: ExchangeDailyQuote | None
) -> bool:
    return (
        row is not None
        and row.source == "hkex"
        and row.board == board
        and row.currency == currency
        and row.close is not None
        and row.close > 0
        and (previous is None or row.previous_close == previous.close)
    )


def continuous(quotes: dict[date, ExchangeDailyQuote], days: list[date], currency: str) -> bool:
    if len(days) != 4 or any(day not in quotes for day in days):
        return False
    first = quotes[days[0]]
    if first.trading_status != "traded" or first.volume <= 0:
        return False
    previous = None
    for day in days:
        row = quotes[day]
        if not valid_quote(row, first.board, currency, previous):
            return False
        previous = row
    return True


async def candidate_reasons(
    db: AsyncSession, days: list[date], members: list[dict]
) -> tuple[dict[str, str], bool]:
    """Assess the original gaps against the available prefix of HKEX sessions."""

    plan, member = DailyDeliveryPlan, DailyDeliveryMember
    rows = (
        await db.execute(
            select(
                member.member_key,
                member.provider_symbol,
                UniverseMember.currency,
                Instrument.instrument_id,
            )
            .select_from(plan)
            .join(member, member.plan_id == plan.plan_id)
            .join(
                UniverseMember,
                (UniverseMember.release_id == plan.release_id)
                & (UniverseMember.member_key == member.member_key),
            )
            .join(
                Instrument,
                (Instrument.symbol == member.symbol)
                & (Instrument.market == "HK")
                & (Instrument.asset_class == "equity"),
            )
            .where(
                plan.provider == "fmp",
                plan.dataset_key == HK_FMP,
                plan.execution_profile == "full_market",
                plan.trade_date == days[0],
                member.mapping_status == "mapped",
                member.outcome == "blocked",
                member.outcome_reason == "no_source_row",
                ~select(MarketDataEOD.instrument_id)
                .where(
                    MarketDataEOD.instrument_id == Instrument.instrument_id,
                    MarketDataEOD.trade_date == days[0],
                )
                .exists(),
            )
        )
    ).all()
    reasons = {key: "temporary" for key, _, _, _ in rows if temporary(key)}
    originals = {
        (key, ticker, currency): iid
        for key, ticker, currency, iid in rows
        if not temporary(key) and currency != "CNY"
    }
    if not originals:
        return reasons, False
    by_id: dict[UUID, dict[date, ExchangeDailyQuote]] = {}
    for quote in await db.scalars(
        select(ExchangeDailyQuote).where(
            ExchangeDailyQuote.instrument_id.in_(list(originals.values())),
            ExchangeDailyQuote.trade_date.in_(days),
            ExchangeDailyQuote.source == "hkex",
        )
    ):
        by_id.setdefault(quote.instrument_id, {})[quote.trade_date] = quote
    # Do not freeze a partial selection while a board's report is still pending.
    boards = {quotes[days[0]].board for quotes in by_id.values() if days[0] in quotes}
    seen = set(
        (
            await db.execute(
                select(ExchangeReportArchive.board, ExchangeReportArchive.trade_date).where(
                    ExchangeReportArchive.source == "hkex",
                    ExchangeReportArchive.trade_date.in_(days),
                )
            )
        ).tuples()
    )
    pending = any((board, day) not in seen for board in boards for day in days)
    current = {m["member_key"]: m for m in members}
    for (key, ticker, currency), iid in originals.items():
        listing = current.get(key)
        quotes = by_id.get(iid, {})
        first = quotes.get(days[0])
        if (
            not listing
            or listing["mapping_status"] != "mapped"
            or (ticker, currency) != (listing["provider_symbol"], listing["currency"])
        ):
            reasons[key] = "identity_changed"
        elif not first or first.trading_status != "traded" or first.volume <= 0:
            reasons[key] = "no_verified_trade"
        else:
            # A report that has not yet arrived cannot prove discontinuity.
            # Check all known sessions, including a missing symbol on a published day.
            previous = None
            reasons[key] = "reports_pending" if pending else "eligible"
            for day in days:
                row = quotes.get(day)
                if row is None and (first.board, day) not in seen:
                    previous = None
                    continue
                if not valid_quote(row, first.board, currency, previous):
                    reasons[key] = "discontinuous"
                    break
                previous = row
    return reasons, pending


async def eligible_members(db: AsyncSession, days: list[date], members: list[dict]) -> list[dict]:
    """Freeze only a full, verified four-session selection."""
    if len(days) != 4:
        return []
    reasons, pending = await candidate_reasons(db, days, members)
    if pending:
        raise ReportsPendingError
    return [m for m in members if reasons.get(m["member_key"]) == "eligible"]


class ReportsPendingError(Exception):
    """The dispatcher can try again when both relevant reports have arrived."""


async def enabled(db: AsyncSession) -> bool:
    if acquisition_feed("fmp", HK_FMP) is None:
        return False
    active = await db.scalar(
        select(SchedulerControl.scheduler_key)
        .join(SchedulerDataset)
        .where(
            SchedulerControl.scheduler_key == scheduler_key("fmp"),
            SchedulerControl.desired_state == "running",
            SchedulerControl.retired_at.is_(None),
            SchedulerDataset.dataset_key == HK_FMP,
        )
    )
    return bool(active)


def request_key(day: date) -> str:
    return f"hk-t3:{HK_FMP}:{day}"


async def schedule_due_hk_t3(
    db: AsyncSession, *, now: datetime | None = None
) -> HistoricalBackfillRequest | None:
    from app.services.historical_backfill import create_request

    local = (now or utc_now()).astimezone(HK)
    if not await enabled(db):
        return None
    days = await session_window(db, local.date())
    if not days or (days[-1] == local.date() and local.time() < RETRY_AT):
        return None
    target = days[0]
    key = request_key(target)
    if await db.scalar(
        select(HistoricalBackfillRequest.request_id).where(
            HistoricalBackfillRequest.request_key == key
        )
    ):
        return None
    if not await db.scalar(
        select(DailyDeliveryPlan.plan_id)
        .join(DailyDeliveryMember)
        .where(
            DailyDeliveryPlan.provider == "fmp",
            DailyDeliveryPlan.dataset_key == HK_FMP,
            DailyDeliveryPlan.trade_date == target,
            DailyDeliveryPlan.execution_profile == "full_market",
            DailyDeliveryMember.outcome == "blocked",
            DailyDeliveryMember.outcome_reason == "no_source_row",
        )
        .limit(1)
    ):
        return None
    try:
        request, existing = await create_request(
            db,
            provider="fmp",
            dataset_key=HK_FMP,
            start_date=target,
            end_date=target,
            request_key=key,
            created_by=CREATED_BY,
            member_scope="gaps",
            today=local.date(),
            hk_t3_days=days,
        )
    except ReportsPendingError:
        await db.rollback()
        return None
    await db.commit()
    return None if existing else request


async def retry_window(db: AsyncSession, run_id: UUID) -> list[date] | None:
    """Use the server's work receipt, never a provider-supplied flag."""
    days = await db.scalar(
        select(ProviderWork.scope["hk_t3_days"])
        .join(ProviderWorkReceipt, ProviderWorkReceipt.work_id == ProviderWork.work_id)
        .where(
            ProviderWorkReceipt.run_id == run_id,
            ProviderWork.kind == "historical",
            ProviderWork.provider == "fmp",
            ProviderWork.dataset_key == HK_FMP,
        )
    )
    return [date.fromisoformat(day) for day in days] if days is not None else None


async def safe_to_publish(
    db: AsyncSession, record: MappedRecord, instrument_id: UUID, days: list[date]
) -> bool:
    """Revalidate after queuing, including a delayed worker crossing another open day."""
    from app.services.normalize.exchange_overlay import lock_quote_date

    today = utc_now().astimezone(HK).date()
    if (
        len(days) != 4
        or record.trade_date.date() != days[0]
        or temporary(record.symbol)
        or days != await session_window(db, today)
    ):
        return False
    # The normalizer already holds the target date's shared lock.
    for day in days[1:]:
        await lock_quote_date(db, "HK", day, exclusive=False)
    quotes = {
        row.trade_date: row
        for row in await db.scalars(
            select(ExchangeDailyQuote)
            .where(
                ExchangeDailyQuote.instrument_id == instrument_id,
                ExchangeDailyQuote.trade_date.in_(days),
            )
            .execution_options(populate_existing=True)
        )
    }
    if not record.currency or not continuous(quotes, days, record.currency):
        return False
    first = quotes[days[0]]
    # Never splice an adjusted open into the official bar. Without a published
    # range, accept only a flat provider bar at the official close.
    if first.low is None or first.high is None:
        return record.open == record.high == record.low == record.close == first.close
    return record.open is not None and first.low <= record.open <= first.high
