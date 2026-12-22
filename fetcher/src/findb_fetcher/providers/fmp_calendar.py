"""FMP's split and dividend calendars as ``corporate_action_calendar.v1`` rows objects.

A calendar lists every market's events by ex-date. FinDB keeps the US listings only
(symbols without an exchange suffix); the complete responses are still persisted as
evidence. A table is delivered only once its whole window was read: splits answer
one page per segment, dividends page by page until a short page.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any

from findb_fetcher.providers.fmp import (
    FMP_CALENDAR_PAGE_ROWS,
    FMP_CALENDAR_SEGMENT_DAYS,
    FMPPayloadError,
)

TABLES = ("splits", "dividends")
# The published layouts (``x-findb-row-layouts`` of the contract), in order.
COLUMNS: dict[str, tuple[str, ...]] = {
    "splits": ("symbol", "ex_date", "numerator", "denominator", "provider_type"),
    "dividends": (
        "symbol",
        "ex_date",
        "cash_amount",
        "record_date",
        "pay_date",
        "declaration_date",
        "frequency",
    ),
}
# A US listing as FMP spells it: no exchange suffix (``2838.TW``), share classes with ``-``.
US_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,19}$")
# The daily window: 90 days back for revisions and late additions, 90 ahead so an
# event is stored before its ex-date's prices are.
DAILY_DAYS_BACK = 90
DAILY_DAYS_AHEAD = 90
# A historical date covers the days since the previous trading day; a week spans
# every US market closure since 2000 but 9/11 (four sessions), which it still covers.
HISTORICAL_DAYS_BACK = 6
_MAX_INT = 10**12
_MAX_CASH = Decimal(10**12)


def daily_window(day: date) -> tuple[date, date]:
    return day - timedelta(days=DAILY_DAYS_BACK), day + timedelta(days=DAILY_DAYS_AHEAD)


def historical_window(day: date) -> tuple[date, date]:
    return day - timedelta(days=HISTORICAL_DAYS_BACK), day


def segments(start: date, end: date) -> list[tuple[date, date]]:
    """Consecutive ranges of at most ``FMP_CALENDAR_SEGMENT_DAYS`` days covering the window."""
    if end < start:
        raise ValueError("calendar window is inverted")
    parts = []
    current = start
    while current <= end:
        last = min(end, current + timedelta(days=FMP_CALENDAR_SEGMENT_DAYS - 1))
        parts.append((current, last))
        current = last + timedelta(days=1)
    return parts


def page_rows(raw: bytes) -> list[dict[str, Any]]:
    """One calendar response: a JSON list of objects."""
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FMPPayloadError("malformed FMP calendar JSON") from exc
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise FMPPayloadError("FMP calendar must be a JSON list of objects")
    return value


def check_split_segment(rows: Sequence[dict[str, Any]]) -> None:
    """A splits answer is one page: a full one may have been cut off."""
    if len(rows) >= FMP_CALENDAR_PAGE_ROWS:
        raise FMPPayloadError("FMP splits calendar answer may be truncated")


# A long segment of every market's calendar has events within its first week (about
# nine splits and hundreds of dividends a day, 2026); an answer starting later was cut
# short by FMP's look-back, not empty. Short segments (historical dates) are not judged.
EARLIEST_CHECK_MIN_DAYS = 60
EARLIEST_CHECK_SLACK_DAYS = 7


def check_segment_start(rows: Sequence[dict[str, Any]], *, start: date, end: date) -> None:
    """A long segment's answer must reach back to about its start."""
    if (end - start).days + 1 < EARLIEST_CHECK_MIN_DAYS:
        return
    dates = [day for row in rows if (day := _date(row.get("date"))) is not None]
    if not dates or min(dates) > start + timedelta(days=EARLIEST_CHECK_SLACK_DAYS):
        raise FMPPayloadError("FMP calendar answer does not reach back to the segment start")


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _ratio_part(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and isfinite(value) and value.is_integer():
        value = int(value)
    if type(value) is int and 0 < value <= _MAX_INT:
        return value
    return None


def _cash(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0 or amount >= _MAX_CASH:
        return None
    return format(amount.normalize(), "f")


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:50] or None


def us_rows(
    table: str, rows: Sequence[dict[str, Any]], *, start: date, end: date
) -> tuple[list[list[Any]], dict[str, int]]:
    """The window's US events in the table's layout, and counts of what was left out.

    Rows of other markets, outside the window or exactly repeated are dropped; a US
    row FinDB cannot hold (no date, a ratio that is not two positive integers, a
    negative or missing amount) is counted as ``invalid`` and dropped too.
    """
    kept: list[list[Any]] = []
    seen: set[tuple[Any, ...]] = set()
    counts = {"listed": len(rows), "other_markets": 0, "outside_window": 0, "repeated": 0}
    counts["invalid"] = 0
    for row in rows:
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not US_SYMBOL.fullmatch(symbol.strip()):
            counts["other_markets"] += 1
            continue
        symbol = symbol.strip()
        ex_date = _date(row.get("date"))
        if ex_date is None:
            counts["invalid"] += 1
            continue
        if not start <= ex_date <= end:
            counts["outside_window"] += 1
            continue
        if table == "splits":
            numerator = _ratio_part(row.get("numerator"))
            denominator = _ratio_part(row.get("denominator"))
            if numerator is None or denominator is None:
                counts["invalid"] += 1
                continue
            values: list[Any] = [
                symbol,
                ex_date.isoformat(),
                numerator,
                denominator,
                _text(row.get("splitType")),
            ]
        else:
            cash = _cash(row.get("dividend"))
            if cash is None:
                counts["invalid"] += 1
                continue
            values = [
                symbol,
                ex_date.isoformat(),
                cash,
                *(
                    day.isoformat() if (day := _date(row.get(name))) else None
                    for name in ("recordDate", "paymentDate", "declarationDate")
                ),
                _text(row.get("frequency")),
            ]
        identity = tuple(values)
        if identity in seen:
            counts["repeated"] += 1
            continue
        seen.add(identity)
        kept.append(values)
    kept.sort(key=lambda values: (values[1], values[0], json.dumps(values[2:])))
    return kept, counts


def rows_object(table: str, rows: Sequence[Sequence[Any]]) -> bytes:
    return json.dumps(
        {"columns": list(COLUMNS[table]), "rows": [list(row) for row in rows]},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
