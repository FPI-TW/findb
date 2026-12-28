"""Financial Modeling Prep: market index daily rows and their ``market_eod.v2`` mapping.

US equities come from FMP's whole-market end-of-day file instead (``eod-bulk``, one
CSV per date), only to fill the Twelve Data dates' gaps (#852).

One ``historical-price-eod/full`` request per index and date (``from`` = ``to`` =
the target date). Indices have no splits, so these values are the index levels
themselves. FMP serves the current date before the close and never marks a row
final: the feed is scheduled after the measured settle time, and only a row dated
the target date counts. The key travels only in the ``apikey`` header and never
enters URLs, errors or durable state.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from math import isfinite
from typing import Any

import httpx

from findb_fetcher.http_response import BoundedResponseError, read_identity_response
from findb_fetcher.provider_work import durable_response

FMP_SOURCE = "fmp"
FMP_DEFAULT_BASE_URL = "https://financialmodelingprep.com"
FMP_DAILY_PATH = "/stable/historical-price-eod/full"
FMP_INDEX_LIST_PATH = "/stable/index-list"
FMP_EOD_BULK_PATH = "/stable/eod-bulk"
FMP_SYMBOL_CHANGE_PATH = "/stable/symbol-change"
FMP_SPLITS_CALENDAR_PATH = "/stable/splits-calendar"
FMP_DIVIDENDS_CALENDAR_PATH = "/stable/dividends-calendar"
# One listing's daily bars as traded, before later splits (#606). FMP names the
# prices ``adjOpen`` .. ``adjClose`` although they are unadjusted, and its ``volume``
# is sometimes the traded and sometimes the split-adjusted count: Backend decides.
FMP_NON_SPLIT_ADJUSTED_PATH = "/stable/historical-price-eod/non-split-adjusted"
# Both calendars answer at most about 90 days back from ``to`` and 4,000 rows a page
# (measured 2026-12-12): a window is asked in segments no longer than that, and a
# full page means another (dividends) or a cut-off answer (splits).
FMP_CALENDAR_SEGMENT_DAYS = 90
FMP_CALENDAR_PAGE_ROWS = 4000
FMP_CALENDAR_MAX_PAGES = 50
# The newest rows of the list one refresh reads: about five months of changes, so a
# change is still listed long after the new symbol's first row made it a listing.
FMP_SYMBOL_CHANGE_ROWS = 200
# Journal identity of one index's daily response; never rename.
FMP_DAILY_RESPONSE = "fmp_index_daily"
FMP_INDEX_LIST_RESPONSE = "fmp_index_list"
FMP_EOD_BULK_RESPONSE = "fmp_eod_bulk"
FMP_NON_SPLIT_ADJUSTED_RESPONSE = "fmp_non_split_adjusted"
# The columns a whole-market end-of-day file must carry.
_BULK_COLUMNS = frozenset({"symbol", "date", "open", "high", "low", "close", "volume"})
_MAX_RESPONSE_BYTES_HARD = 16 * 1024 * 1024
# FMP's index codes: caret indices (``^GSPC``, ``^SP500-45``) and the few it spells
# with a venue suffix (``512.HK``, ``DX-Y.NYB``). A bare ticker is a listing.
INDEX_SYMBOL = re.compile(r"^(?:\^[A-Z0-9][A-Z0-9.-]{0,19}|[A-Z0-9][A-Z0-9-]{0,14}\.[A-Z]{1,4})$")
# FMP's spelling of a US listing: a class share takes a hyphen (``BRK-B``).
HK_EQUITY_SYMBOL = re.compile(r"^[0-9]{4,5}\.HK$")
LISTING_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,19}$")
# Index levels above this do not fit the canonical NUMERIC(20, 8) column.
_MAX_LEVEL = Decimal("1000000000000")
# Bounded diagnostic vocabulary; provider messages never enter durable state.
FMP_ERROR_CATEGORIES = frozenset(
    {
        "rate_limited",
        "transport",
        "server_error",
        "auth_failed",
        "plan_restricted",
        "http_error",
        "response_too_large",
        "malformed_response",
    }
)
RETRYABLE_CATEGORIES = frozenset({"rate_limited", "transport", "server_error"})
# FMP serves a date's whole-market file while it is still writing it: 30 minutes
# after the 2026-12-14 close the file held 3,789 rows. Every other reading of three
# days, from 20 minutes after the close on, held 64,000 to 71,000 rows, and the one
# compared with the official US lists held 99.8% of their equities (#932).
BULK_MINIMUM_SHARE = 0.8


class FMPError(RuntimeError):
    """Base error for FMP integration failures."""

    # Set where a response every member of a date shares failed: the failure is the
    # cohort's, never the member's whose acquisition happened to fetch it.
    whole_file = False
    # Set where the failed response was a historical date's splits calendar (#606).
    split_calendar = False


class FMPConfigError(FMPError):
    """Raised when FMP settings are missing or invalid."""


class FMPResponseError(FMPError):
    """An FMP request failed; ``category`` is the only durable diagnostic."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        status_code: int | None = None,
        retry_after: float = 0,
        observed_bytes: int = 0,
        declared_bytes: int = 0,
    ) -> None:
        super().__init__(message)
        if category not in FMP_ERROR_CATEGORIES:
            raise ValueError("unknown FMP error category")
        self.category = category
        self.status_code = status_code
        self.retry_after = retry_after
        self.observed_bytes = observed_bytes
        self.declared_bytes = declared_bytes


class FMPPayloadError(FMPError):
    """A 200 response is not the documented JSON shape; the provider's, not a member's."""


class FMPRowNotPublishedError(FMPError):
    """The response has no row dated the target date yet."""


class FMPRowProvisionalError(FMPRowNotPublishedError):
    """The target row is FMP's placeholder before the day's bar is computed.

    High, low and close are one price while the open differs: the open sits outside
    the bar, as served for ``^W5000`` on 2026-12-02 and 2026-12-07 hours before the
    full bar (#892). It waits like an absent row; a past date never completes.
    """


class FMPBulkNotPublishedError(FMPError):
    """The whole-market file holds no row of the date yet, or only part of the market."""


class FMPBulkRowMissingError(FMPError):
    """A published whole-market file has no row of this symbol for the date."""


class FMPRowError(FMPError):
    """The target date's row cannot become a contract row; ``code`` names why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise FMPConfigError(f"{name} must be a number") from exc


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise FMPConfigError(f"{name} must be an integer") from exc


@dataclass(frozen=True, slots=True)
class FMPConfig:
    """Provider-owned configuration that never enters FinDB backend settings."""

    api_key: str = field(repr=False)
    base_url: str = FMP_DEFAULT_BASE_URL
    timeout_seconds: float = 60.0
    max_response_bytes: int = _MAX_RESPONSE_BYTES_HARD

    def __post_init__(self) -> None:
        api_key = self.api_key.strip()
        if not api_key:
            raise FMPConfigError("FMP_API_KEY is required")
        if len(api_key) > 512:
            raise FMPConfigError("FMP_API_KEY exceeds 512 characters")
        base_url = self.base_url.strip().rstrip("/")
        try:
            parsed = httpx.URL(base_url)
        except httpx.InvalidURL as exc:
            raise FMPConfigError("FMP_BASE_URL must be a valid HTTPS origin") from exc
        if (
            parsed.scheme != "https"
            or not parsed.host
            or bool(parsed.username)
            or bool(parsed.password)
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise FMPConfigError("FMP_BASE_URL must be a valid HTTPS origin")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise FMPConfigError("FMP_TIMEOUT_SECONDS must be a finite, positive number")
        if not 1 <= self.max_response_bytes <= _MAX_RESPONSE_BYTES_HARD:
            raise FMPConfigError(
                f"FMP_MAX_RESPONSE_BYTES must be between 1 and {_MAX_RESPONSE_BYTES_HARD}"
            )
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "base_url", base_url)

    @classmethod
    def from_env(cls) -> FMPConfig:
        return cls(
            api_key=os.getenv("FMP_API_KEY", ""),
            base_url=os.getenv("FMP_BASE_URL", FMP_DEFAULT_BASE_URL),
            timeout_seconds=_float_env("FMP_TIMEOUT_SECONDS", 60.0),
            max_response_bytes=_int_env("FMP_MAX_RESPONSE_BYTES", _MAX_RESPONSE_BYTES_HARD),
        )


def authorization_headers(api_key: str) -> dict[str, str]:
    # Header credentials keep the key out of URLs, tracebacks and proxies.
    return {"apikey": api_key, "Accept-Encoding": "identity"}


def redacted_message(message: object, api_key: str) -> str:
    text = message.decode("utf-8", "replace") if isinstance(message, bytes) else str(message or "")
    if api_key:
        text = text.replace(api_key, "[redacted]")
    return text[:300]


def _category(status_code: int) -> str:
    if status_code == 429:
        return "rate_limited"
    if status_code == 401:
        return "auth_failed"
    if status_code in {402, 403}:
        return "plan_restricted"
    if status_code >= 500:
        return "server_error"
    return "http_error"


def _retry_after(value: str | None) -> float:
    try:
        return max(0.0, float(value)) if value is not None else 0.0
    except ValueError:
        return 0.0


def daily_rows(raw: bytes) -> list[dict[str, Any]]:
    """The rows of one ``historical-price-eod/full`` response, newest first as served."""
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FMPPayloadError("malformed FMP daily JSON") from exc
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise FMPPayloadError("FMP daily response must be a JSON list of objects")
    return value


def target_row(raw: bytes, *, symbol: str, day: date) -> dict[str, Any]:
    """The one row of ``symbol`` dated ``day``; its absence means not yet published."""
    rows = [
        row
        for row in daily_rows(raw)
        if row.get("date") == day.isoformat() and row.get("symbol") == symbol
    ]
    if len(rows) > 1:
        raise FMPPayloadError("FMP daily response repeats the target date")
    if not rows:
        raise FMPRowNotPublishedError("fmp_row_not_published")
    if _provisional(rows[0]):
        raise FMPRowProvisionalError("fmp_row_provisional")
    return rows[0]


def _provisional(row: dict[str, Any]) -> bool:
    """High, low and close one price, the open another: a bar no day can have.

    A flat bar (all four equal) is a real quiet day and stays data.
    """
    try:
        open_, high, low, close = (
            Decimal(str(row[name])) for name in ("open", "high", "low", "close")
        )
    except (KeyError, InvalidOperation):
        return False
    if not all(value.is_finite() for value in (open_, high, low, close)):
        return False
    return high == low == close != open_


def index_list(raw: bytes) -> dict[str, dict[str, Any]]:
    """``/stable/index-list`` keyed by symbol."""
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FMPPayloadError("malformed FMP index list JSON") from exc
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise FMPPayloadError("FMP index list must be a JSON list of objects")
    listed: dict[str, dict[str, Any]] = {}
    for row in value:
        symbol = row.get("symbol")
        if isinstance(symbol, str):
            if symbol in listed:
                raise FMPPayloadError("FMP index list repeats a symbol")
            listed[symbol] = row
    return listed


_LISTED_SYMBOL = re.compile(r"[A-Za-z0-9._:-]{1,50}")


def symbol_changes(raw: bytes) -> list[dict[str, str]]:
    """``/stable/symbol-change`` as old symbol, new symbol and effective date.

    The list repeats what the exchanges announce, units and notes included. A row
    without two symbols and a date FinDB can hold is skipped: it names no listing.
    """
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FMPPayloadError("malformed FMP symbol change JSON") from exc
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise FMPPayloadError("FMP symbol change list must be a JSON list of objects")
    changes = []
    for row in value:
        old, new, day = row.get("oldSymbol"), row.get("newSymbol"), row.get("date")
        if not all(isinstance(item, str) for item in (old, new, day)):
            continue
        old, new = old.strip(), new.strip()
        try:
            effective = date.fromisoformat(day.strip())
        except ValueError:
            continue
        if _LISTED_SYMBOL.fullmatch(old) and _LISTED_SYMBOL.fullmatch(new):
            changes.append(
                {"old_symbol": old, "new_symbol": new, "effective_date": effective.isoformat()}
            )
    return changes


def _level(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise FMPRowError("FMP_VALUE_INVALID")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise FMPRowError("FMP_VALUE_INVALID") from None
    if not number.is_finite() or number <= 0 or number >= _MAX_LEVEL:
        raise FMPRowError("FMP_VALUE_INVALID")
    return number


def contract_row(native: dict[str, Any], *, symbol: str, currency: str) -> dict[str, Any]:
    """One ``market_eod.v2`` row of an index level.

    Open, high, low and close are all required: FMP serves all four for every index
    it covers, so a missing one is a malformed row, not a partial bar. Their order
    is left to Backend DQ, the one authority on bar consistency.

    Volume is FMP's figure unchanged, zero included: no other source serves index
    volume. It is not one consistent series (``^RUT`` and ``^NYA`` mostly repeat
    ``^GSPC``'s; ``^HSCE`` counts thousands of shares since 2024-10-08), which
    ``docs/dev/fmp-provider.md`` records for readers of the data.
    """
    levels = {name: _level(native.get(name)) for name in ("open", "high", "low", "close")}
    volume = native.get("volume")
    if isinstance(volume, float) and volume.is_integer():
        volume = int(volume)
    if volume is not None and (
        isinstance(volume, bool) or not isinstance(volume, int) or not 0 <= volume <= 2**63 - 1
    ):
        raise FMPRowError("FMP_VOLUME_INVALID")
    return {
        "symbol": symbol,
        "source_symbol": native["symbol"],
        "trade_date": native["date"],
        "currency": currency,
        **{name: str(number) for name, number in levels.items()},
        "volume": volume,
    }


def hk_equity_row(raw: bytes, *, symbol: str, day: date, currency: str) -> dict[str, Any]:
    """Map the non-split-adjusted endpoint. Its adj* fields are as traded."""
    ticker = f"{int(symbol):04d}.HK"
    rows = [
        row
        for row in daily_rows(raw)
        if row.get("symbol") == ticker and row.get("date") == day.isoformat()
    ]
    if not rows:
        raise FMPRowNotPublishedError("fmp_row_not_published")
    if len(rows) != 1 or rows[0].get("currency", currency) != currency:
        raise FMPRowError("FMP_HK_IDENTITY_INVALID")
    native = rows[0]
    # HKEX counts whole shares. Keep FMP's fractional print only in raw:
    # a verified bar gets the exchange volume, unverified history fails DQ.
    volume = native.get("volume")
    if isinstance(volume, float) and isfinite(volume) and volume > 0 and not volume.is_integer():
        volume = None
    return contract_row(
        {
            **native,
            "volume": volume,
            **{name: native.get("adj" + name.title()) for name in ("open", "high", "low", "close")},
        },
        symbol=symbol,
        currency=currency,
    )


def bulk_rows(
    raw: bytes, *, day: date, expected: Collection[str] | None = None
) -> dict[str, dict[str, str]]:
    """One ``eod-bulk`` CSV's rows dated ``day``, keyed by FMP symbol.

    A file without a row of the date is not published yet; a file repeating a
    symbol, or missing a column, is malformed. With ``expected``, the symbols of a
    whole market, a file holding less than ``BULK_MINIMUM_SHARE`` of them is still
    being written and is not published either.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FMPPayloadError("malformed FMP end-of-day file") from exc
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or not _BULK_COLUMNS <= set(reader.fieldnames):
        raise FMPPayloadError("FMP end-of-day file lacks its columns")
    rows: dict[str, dict[str, str]] = {}
    target = day.isoformat()
    for row in reader:
        if row.get("date") != target:
            continue
        symbol = row.get("symbol") or ""
        if symbol in rows:
            raise FMPPayloadError("FMP end-of-day file repeats a symbol")
        rows[symbol] = row
    if not rows or (
        expected and len(rows.keys() & set(expected)) < BULK_MINIMUM_SHARE * len(expected)
    ):
        raise FMPBulkNotPublishedError("fmp_bulk_not_published")
    return rows


def equity_contract_row(native: dict[str, str], *, symbol: str, currency: str) -> dict[str, Any]:
    """One ``market_eod.v2`` row of a listing from the end-of-day file.

    FMP prints a few volumes with a fraction (``35.07947``); shares are whole, so
    the fraction is dropped (floor), as the Owner decided (#852). An untraded day
    is a bar at the previous close, as Twelve Data serves one.
    """
    levels = {name: _level(native.get(name)) for name in ("open", "high", "low", "close")}
    raw_volume = (native.get("volume") or "").strip()
    volume: int | None = None
    if raw_volume:
        try:
            number = Decimal(raw_volume)
        except InvalidOperation:
            raise FMPRowError("FMP_VOLUME_INVALID") from None
        if not number.is_finite() or number < 0:
            raise FMPRowError("FMP_VOLUME_INVALID")
        volume = int(number.to_integral_value(rounding=ROUND_FLOOR))
        if volume > 2**63 - 1:
            raise FMPRowError("FMP_VOLUME_INVALID")
    return {
        "symbol": symbol,
        "source_symbol": native["symbol"],
        "trade_date": native["date"],
        "currency": currency,
        **{name: str(number) for name, number in levels.items()},
        "volume": volume,
    }


_UNADJUSTED_PRICES = {
    "unadjusted_open": "adjOpen",
    "unadjusted_high": "adjHigh",
    "unadjusted_low": "adjLow",
    "unadjusted_close": "adjClose",
}


def unadjusted_values(raw: bytes, *, symbol: str, day: date) -> dict[str, Any] | None:
    """The ``unadjusted_*`` contract fields of ``symbol`` on ``day``, or None.

    None when FMP has no row for the date or its close is unusable: the bar is then
    delivered without them and Backend writes it only if no later split applies.
    A price or volume FMP leaves out or prints invalid is left out alone.
    """
    rows = [
        row
        for row in daily_rows(raw)
        if row.get("date") == day.isoformat() and row.get("symbol") == symbol
    ]
    if len(rows) > 1:
        raise FMPPayloadError("FMP non-split-adjusted response repeats the target date")
    if not rows:
        return None
    native = rows[0]
    values: dict[str, Any] = {}
    for contract_name, name in _UNADJUSTED_PRICES.items():
        try:
            values[contract_name] = str(_level(native.get(name)))
        except FMPRowError:
            continue
    if "unadjusted_close" not in values:
        return None
    volume = native.get("volume")
    if not isinstance(volume, bool) and isinstance(volume, (int, float, str)):
        try:
            number = Decimal(str(volume))
        except InvalidOperation:
            number = Decimal(-1)
        if number.is_finite() and 0 <= number <= 2**63 - 1:
            values["unadjusted_volume"] = int(number.to_integral_value(rounding=ROUND_FLOOR))
    return values


def _unadjusted_present(value: Any, arguments: dict[str, Any]) -> bool:
    """Replay a journaled response only when it already held the date's row."""
    try:
        return (
            unadjusted_values(value, symbol=arguments["symbol"], day=arguments["day"]) is not None
        )
    except (FMPError, TypeError, KeyError):
        return False


def _bulk_present(value: Any, arguments: dict[str, Any]) -> bool:
    """Replay a journaled end-of-day file only when it already held the date.

    A partly written file is observed, never replayed: the next call fetches again.
    """
    try:
        bulk_rows(value, day=arguments["day"], expected=arguments.get("expected"))
    except (FMPError, TypeError, KeyError):
        return False
    return True


def _target_present(value: Any, arguments: dict[str, Any]) -> bool:
    """Replay a journaled response only when it already carried the target row."""
    try:
        target_row(value, symbol=arguments["symbol"], day=arguments["day"])
    except (FMPError, TypeError, KeyError):
        return False
    return True


class FMPClient:
    """Small synchronous client for the index daily and index list endpoints."""

    def __init__(self, config: FMPConfig, *, client: httpx.Client | None = None) -> None:
        self._config = config
        self._client = client or httpx.Client(timeout=config.timeout_seconds)
        self._owns_client = client is None

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _bound(self, max_response_bytes: int | None) -> int:
        bound = self._config.max_response_bytes
        if max_response_bytes is not None:
            if type(max_response_bytes) is not int or max_response_bytes < 1:
                raise ValueError("response byte bound must be a positive integer")
            bound = min(bound, max_response_bytes)
        return bound

    def _get(
        self,
        path: str,
        params: dict[str, str],
        *,
        max_response_bytes: int | None,
        on_http_rate_limited: Callable[[], None] | None,
        on_observed_bytes: Callable[[int], None] | None,
    ) -> bytes:
        """One governed GET; only an HTTP 200 body is returned."""
        from findb_fetcher.acquisition import http_acquisition

        bound = self._bound(max_response_bytes)
        url = f"{self._config.base_url}{path}"
        status_code = None
        try:
            with (
                http_acquisition(
                    FMP_SOURCE, self._client, url=url, credential=self._config.api_key, units=1
                ) as (operation, extensions),
                self._client.stream(
                    "GET",
                    url,
                    params=params,
                    headers=authorization_headers(self._config.api_key),
                    extensions=extensions,
                    # The runtime's governed client is shared; FMP keeps its own timeout.
                    timeout=self._config.timeout_seconds,
                ) as response,
            ):
                status_code = response.status_code
                if status_code == 429:
                    operation.rate_limited(response.headers.get("Retry-After"))
                    if on_http_rate_limited is not None:
                        on_http_rate_limited()
                try:
                    body = read_identity_response(response, bound=bound)
                except BoundedResponseError as exc:
                    raise FMPResponseError(
                        f"FMP {exc}",
                        status_code=status_code,
                        observed_bytes=exc.observed_bytes,
                        declared_bytes=exc.declared_bytes,
                        category=(
                            "response_too_large"
                            if max(exc.observed_bytes, exc.declared_bytes) > bound
                            else "malformed_response"
                        ),
                    ) from exc
                if on_observed_bytes is not None:
                    on_observed_bytes(len(body))
                if status_code != 200:
                    raise FMPResponseError(
                        f"FMP request failed (HTTP {status_code}): "
                        + redacted_message(body[:300], self._config.api_key),
                        status_code=status_code,
                        retry_after=_retry_after(response.headers.get("Retry-After")),
                        category=_category(status_code),
                    )
                return body
        except httpx.TransportError as exc:
            raise FMPResponseError(
                "FMP transport request failed", status_code=status_code, category="transport"
            ) from exc

    @durable_response(FMP_DAILY_RESPONSE, ("symbol", "day"), target_valid=_target_present)
    def index_daily(
        self,
        symbol: str,
        day: date,
        *,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
        on_observed_bytes: Callable[[int], None] | None = None,
    ) -> bytes:
        """The exact response bytes of one index for one date."""
        if not INDEX_SYMBOL.fullmatch(symbol):
            raise ValueError("FMP index symbol is invalid")
        return self._get(
            FMP_DAILY_PATH,
            {"symbol": symbol, "from": day.isoformat(), "to": day.isoformat()},
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    @durable_response(
        FMP_NON_SPLIT_ADJUSTED_RESPONSE, ("symbol", "day"), target_valid=_unadjusted_present
    )
    def non_split_adjusted(
        self,
        symbol: str,
        day: date,
        *,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
        on_observed_bytes: Callable[[int], None] | None = None,
    ) -> bytes:
        """The exact response bytes of one listing's unadjusted bar for one date."""
        if not (LISTING_SYMBOL.fullmatch(symbol) or HK_EQUITY_SYMBOL.fullmatch(symbol)):
            raise ValueError("FMP listing symbol is invalid")
        return self._get(
            FMP_NON_SPLIT_ADJUSTED_PATH,
            {"symbol": symbol, "from": day.isoformat(), "to": day.isoformat()},
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    @durable_response(FMP_INDEX_LIST_RESPONSE, ())
    def index_list_raw(
        self,
        *,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
        on_observed_bytes: Callable[[int], None] | None = None,
    ) -> bytes:
        """The exact bytes of FMP's index list: symbol, name, exchange and currency."""
        return self._get(
            FMP_INDEX_LIST_PATH,
            {},
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    def symbol_changes_raw(
        self,
        *,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
        on_observed_bytes: Callable[[int], None] | None = None,
    ) -> bytes:
        """The exact bytes of FMP's newest symbol changes, as the exchanges announced them."""
        return self._get(
            FMP_SYMBOL_CHANGE_PATH,
            {"limit": str(FMP_SYMBOL_CHANGE_ROWS)},
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    @durable_response(FMP_EOD_BULK_RESPONSE, ("day",), target_valid=_bulk_present)
    def eod_bulk(
        self,
        day: date,
        *,
        expected: frozenset[str] | None = None,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
        on_observed_bytes: Callable[[int], None] | None = None,
    ) -> bytes:
        """The exact bytes of FMP's whole-market end-of-day CSV for one date.

        ``expected`` only decides whether a journaled file may be replayed
        (``_bulk_present``); the request is the same.
        """
        return self._get(
            FMP_EOD_BULK_PATH,
            {"date": day.isoformat()},
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    def calendar_page(
        self,
        table: str,
        start: date,
        end: date,
        *,
        page: int = 0,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
        on_observed_bytes: Callable[[int], None] | None = None,
    ) -> bytes:
        """The exact bytes of one page of FMP's ``splits`` or ``dividends`` calendar."""
        if table == "splits":
            path, params = FMP_SPLITS_CALENDAR_PATH, {}
        elif table == "dividends":
            path, params = FMP_DIVIDENDS_CALENDAR_PATH, {"page": str(page)}
        else:
            raise ValueError("FMP calendar table is invalid")
        if end < start or (end - start).days >= FMP_CALENDAR_SEGMENT_DAYS + 1:
            raise ValueError("FMP calendar segment is invalid")
        return self._get(
            path,
            {"from": start.isoformat(), "to": end.isoformat(), **params},
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )
