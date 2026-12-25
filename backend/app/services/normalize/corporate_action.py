"""Normalizer for FMP's split and dividend calendars (``corporate_action_calendar.v1``).

A table is all or nothing: any malformed row rejects the whole table as a DQ
error and the stored events stay as they were. An accepted table replaces the
source's events of its ex-date window. Events it no longer lists are kept and
marked withdrawn (they may be corrections, cancellations or a temporarily
incomplete response); a later listing clears the mark on the same row. A fetch
older than a stored event leaves that event alone.

Events link only to existing US equities, and only from their first stored
price on: US symbols are reused, so an earlier event may belong to an earlier
company.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import Date, func, select, true, tuple_, values
from sqlalchemy import column as sql_column
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from app.models.canonical import (
    CorporateAction,
    CorporateActionPublication,
    Instrument,
    InstrumentStats,
    MarketDataEOD,
)
from app.models.registry import IngestionRun
from app.schemas.ingress import (
    CORPORATE_ACTION_COLUMNS,
    CORPORATE_ACTION_SYMBOL_PATTERN,
    CorporateActionCalendarPayload,
    CorporateActionCalendarRow,
)
from app.services.dq.validators import DQIssueRecord
from app.services.effective_calendar import effective_days
from app.services.normalize.base import BaseNormalizer, NormalizeResult
from app.services.object_storage import ObjectIntegrityError, ObjectNotFoundError
from app.utils import utc_now, uuid7
from app.utils.datetime_utils import ensure_utc

# DQ issue types. A rejected table is one invalid member (the table) of its day.
TABLE_REJECTED = "CORPORATE_ACTION_TABLE_REJECTED"
TABLE_STALE = "CORPORATE_ACTION_TABLE_STALE"
SPLIT_RATIO_ONE = "CORPORATE_ACTION_SPLIT_RATIO_ONE"
DIVIDEND_LARGE = "CORPORATE_ACTION_DIVIDEND_LARGE"
EX_DATE_CLOSED = "CORPORATE_ACTION_EX_DATE_NOT_TRADING_DAY"
EVENT_REPEATED = "CORPORATE_ACTION_EVENT_REPEATED"

SPLIT = "split"
CASH_DIVIDEND = "cash_dividend"
SPECIAL_CASH_DIVIDEND = "special_cash_dividend"
TABLE_ACTION_TYPES: Mapping[str, tuple[str, ...]] = {
    "splits": (SPLIT,),
    "dividends": (CASH_DIVIDEND, SPECIAL_CASH_DIVIDEND),
}
# FMP ``splitType`` to the stored split kind; a stock split is forward or reverse
# by its ratio.
SPLIT_SUBTYPES: Mapping[str, str] = {
    "stock-dividend": "stock_dividend",
    "bonus-issue": "bonus_issue",
    "spin-off": "spin_off",
    "rights-issue": "rights_issue",
    "adr-change": "adr_ratio_change",
}
MARKET = "US"
ASSET_CLASS = "equity"
CURRENCY = "USD"
# A response that would withdraw more than this share of a window's listed events
# (of at least ``WITHDRAWAL_GUARD_MIN_EVENTS``) is taken to be incomplete.
WITHDRAWAL_GUARD_FRACTION = Decimal("0.2")
WITHDRAWAL_GUARD_MIN_EVENTS = 20
# A cash dividend above this share of the previous close is flagged.
DIVIDEND_LARGE_FRACTION = Decimal("0.5")
_RATIO_QUANTUM = Decimal("0.00000001")
_MAX_INT = 10**12


class TableRejectedError(ValueError):
    """The table breaks a rule; ``rule`` and ``detail`` are bounded diagnostics."""

    def __init__(self, rule: str, detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(rule)
        self.rule = rule
        self.detail = dict(detail or {})


@dataclass(frozen=True)
class CalendarEvent:
    """One event as the table lists it, in FinDB's fields."""

    symbol: str  # FinDB's spelling: ``BRK.B``
    provider_symbol: str
    action_type: str
    ex_date: date
    action_subtype: str | None = None
    numerator: int | None = None
    denominator: int | None = None
    ratio: Decimal | None = None
    cash_amount: Decimal | None = None
    record_date: date | None = None
    pay_date: date | None = None
    declaration_date: date | None = None
    extra: Mapping[str, Any] | None = None

    @property
    def key(self) -> tuple[str, str, date]:
        return (self.symbol, self.action_type, self.ex_date)


def findb_symbol(provider_symbol: str) -> str:
    """FMP spells share classes with ``-`` (``BRK-B``); FinDB with ``.``."""
    return provider_symbol.replace("-", ".")


def split_ratio(numerator: int, denominator: int) -> Decimal:
    """Shares after per share before, as stored in ``ratio``."""
    return (Decimal(numerator) / Decimal(denominator)).quantize(
        _RATIO_QUANTUM, rounding=ROUND_HALF_EVEN
    )


def split_subtype(provider_type: str | None, numerator: int, denominator: int) -> str:
    if provider_type is not None and provider_type in SPLIT_SUBTYPES:
        return SPLIT_SUBTYPES[provider_type]
    if provider_type == "stock-split" and numerator != denominator:
        return "forward_split" if numerator > denominator else "reverse_split"
    return "unknown"


def _date(value: Any, *, nullable: bool, where: Mapping[str, Any], column: str) -> date | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise TableRejectedError("value_type", {**where, "column": column})
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise TableRejectedError("value_type", {**where, "column": column}) from None


def _positive_int(value: Any, *, where: Mapping[str, Any], column: str) -> int:
    if type(value) is not int or not 0 < value <= _MAX_INT:
        raise TableRejectedError("split_ratio", {**where, "column": column})
    return value


def _optional_text(value: Any, *, where: Mapping[str, Any], column: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 50:
        raise TableRejectedError("value_type", {**where, "column": column})
    return value.strip() or None


def _cash(value: Any, *, where: Mapping[str, Any]) -> Decimal:
    if not isinstance(value, str):
        raise TableRejectedError("value_type", {**where, "column": "cash_amount"})
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise TableRejectedError("value_type", {**where, "column": "cash_amount"}) from None
    if not amount.is_finite() or abs(amount) >= 10**12:
        raise TableRejectedError("value_type", {**where, "column": "cash_amount"})
    # FMP's amounts are binary floats rendered in decimal: keep the stored precision.
    amount = amount.quantize(_RATIO_QUANTUM, rounding=ROUND_HALF_EVEN)
    if amount < 0:
        raise TableRejectedError("negative_dividend", where)
    return amount


@dataclass(frozen=True)
class CalendarRows:
    """A table's events, and the events it lists more than once with different values."""

    events: list[CalendarEvent]
    # Every row of a symbol, category and day listed twice; none of them is written.
    repeated: dict[tuple[str, str, date], list[CalendarEvent]]


def read_calendar_rows(
    body: bytes, *, table: str, row_count: int, window_start: date, window_end: date
) -> CalendarRows:
    """The rows object as published by the table's layout, checked row by row."""
    columns = [column.name for column in CORPORATE_ACTION_COLUMNS[table]]
    try:
        document = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise TableRejectedError("rows_object_json") from None
    if not isinstance(document, dict) or set(document) != {"columns", "rows"}:
        raise TableRejectedError("rows_object_shape")
    if document["columns"] != columns:
        raise TableRejectedError("rows_object_layout")
    rows = document["rows"]
    if not isinstance(rows, list) or len(rows) != row_count:
        raise TableRejectedError("row_count", {"declared": row_count})
    pattern = re.compile(CORPORATE_ACTION_SYMBOL_PATTERN)
    listed: dict[tuple[str, str, date], list[CalendarEvent]] = {}
    for position, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != len(columns):
            raise TableRejectedError("row_shape", {"row": position})
        values = dict(zip(columns, row, strict=True))
        provider_symbol = values["symbol"]
        if not isinstance(provider_symbol, str) or not pattern.fullmatch(provider_symbol):
            raise TableRejectedError("symbol", {"row": position})
        where = {"symbol": provider_symbol, "row": position}
        ex_date = _date(values["ex_date"], nullable=False, where=where, column="ex_date")
        assert ex_date is not None
        if not window_start <= ex_date <= window_end:
            raise TableRejectedError("ex_date_outside_window", {**where, "ex_date": str(ex_date)})
        if table == "splits":
            numerator = _positive_int(values["numerator"], where=where, column="numerator")
            denominator = _positive_int(values["denominator"], where=where, column="denominator")
            provider_type = _optional_text(
                values["provider_type"], where=where, column="provider_type"
            )
            event = CalendarEvent(
                symbol=findb_symbol(provider_symbol),
                provider_symbol=provider_symbol,
                action_type=SPLIT,
                ex_date=ex_date,
                action_subtype=split_subtype(provider_type, numerator, denominator),
                numerator=numerator,
                denominator=denominator,
                ratio=split_ratio(numerator, denominator),
                extra={"provider_type": provider_type},
            )
        else:
            frequency = _optional_text(values["frequency"], where=where, column="frequency")
            event = CalendarEvent(
                symbol=findb_symbol(provider_symbol),
                provider_symbol=provider_symbol,
                action_type=SPECIAL_CASH_DIVIDEND if frequency == "Special" else CASH_DIVIDEND,
                ex_date=ex_date,
                cash_amount=_cash(values["cash_amount"], where=where),
                record_date=_date(
                    values["record_date"], nullable=True, where=where, column="record_date"
                ),
                pay_date=_date(values["pay_date"], nullable=True, where=where, column="pay_date"),
                declaration_date=_date(
                    values["declaration_date"],
                    nullable=True,
                    where=where,
                    column="declaration_date",
                ),
                extra={"frequency": frequency},
            )
        listed.setdefault(event.key, []).append(event)
    # Never summed or chosen: two rows of one category on one day are a source error
    # of that symbol and day only, so the rest of the table is still written (#606).
    return CalendarRows(
        events=[found[0] for found in listed.values() if len(found) == 1],
        repeated={key: found for key, found in listed.items() if len(found) > 1},
    )


# Stored fields an event's listing sets; a change of any is a revision.
_EVENT_FIELDS = (
    "action_subtype",
    "split_numerator",
    "split_denominator",
    "ratio",
    "cash_amount",
    "record_date",
    "pay_date",
    "declaration_date",
    "extra",
)


def _event_values(event: CalendarEvent) -> dict[str, Any]:
    return {
        "action_subtype": event.action_subtype,
        "split_numerator": event.numerator,
        "split_denominator": event.denominator,
        "ratio": event.ratio,
        "cash_amount": event.cash_amount,
        "record_date": event.record_date,
        "pay_date": event.pay_date,
        "declaration_date": event.declaration_date,
        "extra": dict(event.extra) if event.extra is not None else None,
    }


class CorporateActionCalendarNormalizer(BaseNormalizer):
    """``corporate_action_calendar.v1``: FMP's splits or dividends of an ex-date window."""

    market = MARKET
    asset_class = ASSET_CLASS

    def map_fields(self, raw_data: dict) -> list[Any]:
        values = raw_data.get("data", [])
        return values if isinstance(values, list) else []

    async def _issue(
        self,
        result: NormalizeResult,
        run_id: UUID,
        *,
        issue_type: str,
        severity: str,
        description: str,
        table: str | None,
        trade_date: date | None,
        detail: Mapping[str, Any] | None = None,
        instrument_id: UUID | None = None,
    ) -> None:
        issue = DQIssueRecord(
            issue_type=issue_type,
            severity=severity,
            description=description,
            trade_date=(
                datetime.combine(trade_date, time.min, timezone.utc) if trade_date else None
            ),
            # ``symbol`` is the plan member, so a rejected table settles that member.
            raw_data={**(detail or {}), "symbol": table},
        )
        await self.record_dq_issue(issue, run_id, instrument_id)
        result.dq_issues.append(issue)

    async def _reject(
        self,
        result: NormalizeResult,
        run_id: UUID,
        rule: str,
        table: str | None,
        trade_date: date | None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        await self._issue(
            result,
            run_id,
            issue_type=TABLE_REJECTED,
            severity="error",
            description=f"Corporate action {table or 'calendar'} table rejected: {rule}",
            table=table,
            trade_date=trade_date,
            detail={"rule": rule, **(detail or {})},
        )
        result.failed_records = 1
        result.error_message = f"Corporate action table rejected: {rule}"

    async def _publish(
        self,
        run: IngestionRun,
        table: CorporateActionCalendarRow,
        *,
        source_raw_sha256: str,
        fetched_at: datetime,
    ) -> UUID | None:
        """Claim the table's stored fetch of its day; None when a newer one is kept."""
        source = str(self.dataset_config.get("_ingest_source") or run.source)
        stored = await self.db.scalar(
            select(CorporateActionPublication)
            .where(
                CorporateActionPublication.table_name == table.symbol,
                CorporateActionPublication.trade_date == table.trade_date,
            )
            .with_for_update()
        )
        now = utc_now()
        if stored is None:
            stored = CorporateActionPublication(
                publication_id=uuid7(),
                table_name=table.symbol,
                trade_date=table.trade_date,
                created_at=now,
            )
            self.db.add(stored)
        elif ensure_utc(stored.source_fetched_at) > fetched_at:
            return None
        stored.window_start = table.window_start
        stored.window_end = table.window_end
        stored.dataset_key = run.dataset_key
        stored.source = source
        stored.source_fetched_at = fetched_at
        stored.source_raw_sha256 = source_raw_sha256
        stored.rows_sha256 = table.rows_sha256
        stored.row_count = table.row_count
        stored.run_id = run.run_id
        stored.updated_at = now
        await self.db.flush()
        return stored.publication_id

    async def _market_first_price(self) -> date | None:
        """The first stored price of any US equity: the date FinDB's history begins.

        Read from each listing's stats, which every EOD write lowers to its earliest
        date; probing the bars themselves visits every yearly partition per listing.
        """
        return await self.db.scalar(
            select(func.min(InstrumentStats.eod_first_date))
            .join(Instrument, Instrument.instrument_id == InstrumentStats.instrument_id)
            .where(Instrument.market == MARKET, Instrument.asset_class == ASSET_CLASS)
        )

    async def _instruments(self, symbols: set[str]) -> dict[str, tuple[UUID, date | None]]:
        """Existing US equities by symbol, with the date of their first stored price."""
        if not symbols:
            return {}
        rows = (
            await self.db.execute(
                select(Instrument.symbol, Instrument.instrument_id).where(
                    Instrument.market == MARKET,
                    Instrument.asset_class == ASSET_CLASS,
                    Instrument.symbol.in_(sorted(symbols)),
                )
            )
        ).all()
        ids = {symbol: instrument_id for symbol, instrument_id in rows}
        if not ids:
            return {}
        first: dict[UUID, date] = {
            instrument_id: first_date
            for instrument_id, first_date in (
                await self.db.execute(
                    select(MarketDataEOD.instrument_id, func.min(MarketDataEOD.trade_date))
                    .where(MarketDataEOD.instrument_id.in_(list(ids.values())))
                    .group_by(MarketDataEOD.instrument_id)
                )
            ).tuples()
        }
        return {
            symbol: (instrument_id, first.get(instrument_id))
            for symbol, instrument_id in ids.items()
        }

    async def _previous_closes(
        self, keys: Sequence[tuple[UUID, date]]
    ) -> dict[tuple[UUID, date], Decimal]:
        """Each instrument's last stored close before the given date, in one read."""
        if not keys:
            return {}
        wanted = values(
            sql_column("instrument_id", PG_UUID(as_uuid=True)),
            sql_column("ex_date", Date()),
            name="wanted",
        ).data(list(dict.fromkeys(keys)))
        previous = (
            select(MarketDataEOD.close)
            .where(
                MarketDataEOD.instrument_id == wanted.c.instrument_id,
                MarketDataEOD.trade_date < wanted.c.ex_date,
                MarketDataEOD.close.is_not(None),
            )
            .order_by(MarketDataEOD.trade_date.desc())
            .limit(1)
            .lateral("previous")
        )
        rows = await self.db.execute(
            select(wanted.c.instrument_id, wanted.c.ex_date, previous.c.close).join(
                previous, true()
            )
        )
        return {(instrument_id, ex_date): close for instrument_id, ex_date, close in rows}

    async def _store(self, raw_payload: dict, run: IngestionRun, result: NormalizeResult) -> None:
        try:
            payload = CorporateActionCalendarPayload.model_validate(raw_payload)
        except ValueError:
            await self._reject(result, run.run_id, "payload", None, None)
            return
        table = payload.data[0]
        from app.services.normalize.intraday import raw_reader

        try:
            body = await asyncio.to_thread(
                raw_reader().read,
                table.rows_ref,
                sha256=table.rows_sha256,
                max_bytes=table.rows_bytes,
            )
        except (ObjectNotFoundError, ObjectIntegrityError) as exc:
            await self._reject(
                result,
                run.run_id,
                "rows_object",
                table.symbol,
                table.trade_date,
                {"reason": str(exc)[:200]},
            )
            return
        try:
            calendar = read_calendar_rows(
                body,
                table=table.symbol,
                row_count=table.row_count,
                window_start=table.window_start,
                window_end=table.window_end,
            )
        except TableRejectedError as exc:
            await self._reject(
                result, run.run_id, exc.rule, table.symbol, table.trade_date, exc.detail
            )
            return

        fetched_at = ensure_utc(self.dataset_config["_ingest_fetched_at"])
        source = str(self.dataset_config.get("_ingest_source") or run.source)
        events = calendar.events
        instruments = await self._instruments(
            {event.symbol for event in events} | {key[0] for key in calendar.repeated}
        )
        history_start = await self._market_first_price() if instruments else None

        def instrument_of(event: CalendarEvent) -> UUID | None:
            found = instruments.get(event.symbol)
            if found is None:
                return None
            instrument_id, first_price = found
            # Before any US equity price FinDB holds, an event adjusts nothing stored and
            # may be an earlier company's under a reused symbol. Within that history it
            # is kept even before the listing's own first price: a backfill can still
            # write that listing's earlier bars, and restoring them needs the split
            # (production 2026-12-25: LNAI 05-22, YFOR 06-23, #606).
            if first_price is None or history_start is None or event.ex_date < history_start:
                return None
            return instrument_id

        linked: dict[tuple[UUID, str, date], CalendarEvent] = {}
        for event in events:
            if (instrument_id := instrument_of(event)) is not None:
                linked[(instrument_id, event.action_type, event.ex_date)] = event
        # A repeated event of a FinDB listing keeps what is stored and is reported;
        # one FinDB does not hold is left out like any other unlinked row.
        held: dict[tuple[UUID, str, date], list[CalendarEvent]] = {}
        for found in calendar.repeated.values():
            if (instrument_id := instrument_of(found[0])) is not None:
                held[(instrument_id, found[0].action_type, found[0].ex_date)] = found

        action_types = TABLE_ACTION_TYPES[table.symbol]
        stored_rows = (
            (
                await self.db.execute(
                    select(CorporateAction)
                    .where(
                        CorporateAction.action_type.in_(action_types),
                        CorporateAction.ex_date >= table.window_start,
                        CorporateAction.ex_date <= table.window_end,
                        CorporateAction.source == source,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        stored = {(row.instrument_id, row.action_type, row.ex_date): row for row in stored_rows}
        # Keys stored outside the source filter would collide on insert.
        foreign_keys = [key for key in linked if key not in stored]
        if foreign_keys:
            taken = (
                (
                    await self.db.execute(
                        select(CorporateAction).where(
                            tuple_(
                                CorporateAction.instrument_id,
                                CorporateAction.action_type,
                                CorporateAction.ex_date,
                            ).in_(foreign_keys)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in taken:
                stored[(row.instrument_id, row.action_type, row.ex_date)] = row

        def older(row: CorporateAction) -> bool:
            return row.source_fetched_at is None or ensure_utc(row.source_fetched_at) <= fetched_at

        listed = [
            row
            for row in stored_rows
            if row.withdrawn_at is None and older(row) and row.first_seen_at is not None
        ]
        withdrawing = [
            row
            for row in listed
            if (key := (row.instrument_id, row.action_type, row.ex_date)) not in linked
            and key not in held
        ]
        if len(listed) >= WITHDRAWAL_GUARD_MIN_EVENTS and Decimal(
            len(withdrawing)
        ) > WITHDRAWAL_GUARD_FRACTION * len(listed):
            await self._reject(
                result,
                run.run_id,
                "withdrawal_guard",
                table.symbol,
                table.trade_date,
                {"listed": len(listed), "withdrawing": len(withdrawing)},
            )
            return

        publication_id = await self._publish(
            run, table, source_raw_sha256=payload.batch.source_raw_sha256, fetched_at=fetched_at
        )
        if publication_id is None:
            result.precedence_rejected_records = 1
            await self._issue(
                result,
                run.run_id,
                issue_type=TABLE_STALE,
                severity="warning",
                description="A newer fetch of this calendar table is already stored",
                table=table.symbol,
                trade_date=table.trade_date,
            )
            return

        now = utc_now()
        revised: list[tuple[UUID, CalendarEvent]] = []
        for key, event in linked.items():
            fields = _event_values(event)
            current = stored.get(key)
            if current is None:
                self.db.add(
                    CorporateAction(
                        action_id=uuid7(),
                        instrument_id=key[0],
                        action_type=event.action_type,
                        ex_date=event.ex_date,
                        currency=CURRENCY,
                        source=source,
                        source_fetched_at=fetched_at,
                        asof_ts=fetched_at,
                        run_id=run.run_id,
                        first_seen_at=now,
                        created_at=now,
                        updated_at=now,
                        **fields,
                    )
                )
                revised.append((key[0], event))
                continue
            if not older(current):
                continue
            changed = current.withdrawn_at is not None or any(
                getattr(current, name) != value for name, value in fields.items()
            )
            for name, value in fields.items():
                setattr(current, name, value)
            current.currency = CURRENCY
            current.source = source
            current.source_fetched_at = fetched_at
            current.asof_ts = fetched_at
            current.run_id = run.run_id
            current.withdrawn_at = None
            if current.first_seen_at is None:
                current.first_seen_at = now
            current.updated_at = now
            if changed:
                revised.append((key[0], event))
        for row in withdrawing:
            row.withdrawn_at = now
            row.updated_at = now
        await self.db.flush()
        await self._warn(result, run.run_id, table, revised)
        for (instrument_id, _, ex_date), found in held.items():
            await self._issue(
                result,
                run.run_id,
                issue_type=EVENT_REPEATED,
                severity="warning",
                description="The table lists one event more than once; none was written",
                table=table.symbol,
                trade_date=table.trade_date,
                detail={
                    "event_symbol": found[0].provider_symbol,
                    "ex_date": ex_date.isoformat(),
                    "type": found[0].action_type,
                    "values": [
                        str(event.cash_amount if event.cash_amount is not None else event.ratio)
                        for event in found
                    ],
                },
                instrument_id=instrument_id,
            )
        result.success_records = 1

    async def _warn(
        self,
        result: NormalizeResult,
        run_id: UUID,
        table: CorporateActionCalendarRow,
        revised: list[tuple[UUID, CalendarEvent]],
    ) -> None:
        """Warnings for events new or changed in this fetch, so a daily refetch is quiet."""
        if not revised:
            return
        days = await effective_days(self.db, MARKET, table.window_start, table.window_end)
        closed = {date.fromisoformat(day["trade_date"]) for day in days if not day["is_open"]}
        closes = (
            await self._previous_closes(
                [
                    (instrument_id, event.ex_date)
                    for instrument_id, event in revised
                    if event.cash_amount
                ]
            )
            if table.symbol == "dividends"
            else {}
        )
        for instrument_id, event in revised:
            detail = {"event_symbol": event.provider_symbol, "ex_date": event.ex_date.isoformat()}
            if event.ex_date in closed:
                await self._issue(
                    result,
                    run_id,
                    issue_type=EX_DATE_CLOSED,
                    severity="warning",
                    description="The event's ex-date is not a US trading day",
                    table=table.symbol,
                    trade_date=table.trade_date,
                    detail=detail,
                    instrument_id=instrument_id,
                )
            if event.action_type == SPLIT and event.numerator == event.denominator:
                await self._issue(
                    result,
                    run_id,
                    issue_type=SPLIT_RATIO_ONE,
                    severity="warning",
                    description="A split of one share for one",
                    table=table.symbol,
                    trade_date=table.trade_date,
                    detail=detail,
                    instrument_id=instrument_id,
                )
            close = closes.get((instrument_id, event.ex_date))
            if (
                event.cash_amount is not None
                and close is not None
                and close > 0
                and event.cash_amount > DIVIDEND_LARGE_FRACTION * close
            ):
                await self._issue(
                    result,
                    run_id,
                    issue_type=DIVIDEND_LARGE,
                    severity="warning",
                    description="A cash dividend above half the previous close",
                    table=table.symbol,
                    trade_date=table.trade_date,
                    detail={
                        **detail,
                        "cash_amount": str(event.cash_amount),
                        "previous_close": str(close),
                    },
                    instrument_id=instrument_id,
                )

    async def process(
        self, raw_payload: dict, run_id: UUID, *, commit: bool = True
    ) -> NormalizeResult:
        result = NormalizeResult(run_id=run_id, total_records=1)
        try:
            await self.update_run_status(run_id, "processing", 0, 0, 0)
            run = await self.db.get(IngestionRun, run_id)
            if run is None:
                raise RuntimeError("ingestion run disappeared during normalization")
            await self._store(raw_payload, run, result)
            await self.update_run_status(
                run_id,
                "completed" if result.failed_records == 0 else "completed_with_errors",
                result.total_records,
                result.success_records,
                result.failed_records,
                result.error_message,
            )
            if commit:
                await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return result
