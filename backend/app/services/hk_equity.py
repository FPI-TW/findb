"""Hong Kong publication rules. The exchange owns trading status and quoted fields."""

from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import ExchangeDailyQuote, Instrument, MarketDataEOD, MarketDataEODFlag
from app.models.provider_work import ProviderWork, ProviderWorkReceipt
from app.services.dq.validators import DQIssueRecord
from app.services.normalize.types import MappedRecord
from app.services.official_halts import (
    HK_FMP,
    HKEX_FROM,
    official_halts,
    unverified_history_allowed,
)
from app.utils import utc_now, uuid7

UNVERIFIED = "hkex_unverified"
SCALE = Decimal("1.8")


def different_scale(a: Decimal, b: Decimal) -> bool:
    return min(a, b) <= 0 or max(a, b) >= SCALE * min(a, b)


async def historical_policy(
    db: AsyncSession, run_id: UUID
) -> tuple[list[date] | None, date | None]:
    """Return the T+3 window or the date authorized for legacy replacement by Source.

    Only a server-owned historical work receipt grants either policy. Older
    work and unbound runs cannot opt in through provider payload metadata.
    """
    work = (
        await db.execute(
            select(ProviderWork.trade_date, ProviderWork.scope)
            .join(ProviderWorkReceipt, ProviderWorkReceipt.work_id == ProviderWork.work_id)
            .where(
                ProviderWorkReceipt.run_id == run_id,
                ProviderWork.kind == "historical",
                ProviderWork.provider == "fmp",
                ProviderWork.dataset_key == HK_FMP,
            )
        )
    ).one_or_none()
    if work is None:
        return None, None
    days = work.scope.get("hk_t3_days")
    if days is not None:
        return [date.fromisoformat(day) for day in days], None
    return None, work.trade_date if work.scope.get("hk_replace_factset") is True else None


async def check_bar(
    db: AsyncSession,
    record: MappedRecord,
    instrument: Instrument,
    *,
    historical: bool,
    retry_days: list[date] | None = None,
) -> tuple[DQIssueRecord | None, bool]:
    """Called under the quote-date lock. Only historical gaps before coverage may bypass HKEX."""
    day = record.trade_date.date()

    def reject(code: str) -> tuple[DQIssueRecord, bool]:
        return DQIssueRecord(
            code,
            "error",
            f"HK equity publication blocked: {code}",
            record.trade_date,
            record.raw_data,
        ), False

    if record.symbol != instrument.symbol or record.currency != instrument.currency:
        return reject("HK_IDENTITY_MISMATCH")
    if record.source == "fmp" and (
        len(record.symbol) != 5
        or not record.symbol.isascii()
        or not record.symbol.isdigit()
        or record.identifier_value != f"{int(record.symbol):04d}.HK"
    ):
        return reject("HK_IDENTITY_MISMATCH")
    if record.open is None or record.close is None or min(record.open, record.close) <= 0:
        return reject("HK_PRICE_INVALID")
    if retry_days is not None:
        from app.services.hk_t3 import safe_to_publish

        if not await safe_to_publish(db, record, instrument.instrument_id, retry_days):
            return reject("HK_T3_UNVERIFIED")
    if await official_halts(
        db, provider="fmp", dataset_key=HK_FMP, trade_date=day, keys={record.symbol}
    ):
        return reject("HKEX_NOT_TRADING")
    quote = await db.get(
        ExchangeDailyQuote, (instrument.instrument_id, day), populate_existing=True
    )
    if quote is not None:
        if quote.source != "hkex" or quote.trading_status != "traded" or quote.volume <= 0:
            return reject("HKEX_NOT_TRADING")
        if record.currency != quote.currency:
            return reject("HK_IDENTITY_MISMATCH")
        # An HK close can legitimately be outside the traded range. Reject scale
        # errors in the open, which the official report cannot replace.
        low = quote.low or quote.close
        high = quote.high or quote.close
        if low is None or high is None:
            return reject("HKEX_PENDING")
        if (record.open < low and different_scale(record.open, low)) or (
            record.open > high and different_scale(record.open, high)
        ):
            return reject("HK_OPEN_SCALE")
        return None, False
    if not historical or not await unverified_history_allowed(db, day):
        return reject("HKEX_PENDING")
    if (
        record.high is None
        or record.low is None
        or record.low <= 0
        or record.high < record.low
        or not record.volume
        or record.volume < 0
        or different_scale(record.open, record.close)
        or different_scale(record.high, record.low)
        or different_scale(record.open, record.low)
        or different_scale(record.close, record.high)
    ):
        return reject("HK_HISTORY_INVALID")
    # Check both directions so a descending backfill has an anchor too.
    bars = MarketDataEOD
    for bound, order in (
        (bars.trade_date < day, bars.trade_date.desc()),
        (bars.trade_date > day, bars.trade_date.asc()),
    ):
        anchor = await db.scalar(
            select(bars.close)
            .where(
                bars.instrument_id == instrument.instrument_id,
                bound,
                bars.trade_date.between(day - timedelta(days=7), day + timedelta(days=7)),
                bars.close > 0,
                ~select(MarketDataEODFlag.flag_id)
                .where(
                    MarketDataEODFlag.instrument_id == bars.instrument_id,
                    MarketDataEODFlag.trade_date == bars.trade_date,
                    MarketDataEODFlag.resolved_at.is_(None),
                )
                .exists(),
            )
            .order_by(order)
            .limit(1)
        )
        if anchor is not None and different_scale(record.close, anchor):
            return reject("HK_HISTORY_PRICE_JUMP")
    return None, True


async def mark_unverified(db: AsyncSession, instrument_id: UUID, day: date, run_id: UUID) -> None:
    now = utc_now()
    stmt = insert(MarketDataEODFlag).values(
        flag_id=uuid7(),
        instrument_id=instrument_id,
        trade_date=day,
        reason=UNVERIFIED,
        evidence={"run_id": str(run_id), "official_from": HKEX_FROM.isoformat()},
        created_at=now,
        updated_at=now,
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["instrument_id", "trade_date", "reason"],
            index_where=MarketDataEODFlag.resolved_at.is_(None),
            set_={"updated_at": now, "evidence": stmt.excluded.evidence},
        )
    )


async def resolve_verified(db: AsyncSession, instrument_id: UUID, day: date, run_id: UUID) -> None:
    now = utc_now()
    await db.execute(
        update(MarketDataEODFlag)
        .where(
            MarketDataEODFlag.instrument_id == instrument_id,
            MarketDataEODFlag.trade_date == day,
            MarketDataEODFlag.reason == UNVERIFIED,
            MarketDataEODFlag.resolved_at.is_(None),
        )
        .values(resolved_at=now, updated_at=now, resolved_run_id=run_id)
    )
