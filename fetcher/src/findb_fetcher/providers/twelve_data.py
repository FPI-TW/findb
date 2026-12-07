"""Twelve Data daily time-series fetch and ``market_eod.v1`` mapping."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any

import httpx

from findb_fetcher.http_response import BoundedResponseError, read_identity_response
from findb_fetcher.provider_work import durable_response

TWELVE_DATA_SOURCE = "twelve_data"
TWELVE_DATA_DEFAULT_BASE_URL = "https://api.twelvedata.com"
_DATASET_KEY_PATTERN = re.compile(r"^[a-z0-9_]{1,50}$")
_CURRENCY_PATTERN = re.compile(r"^[A-Z0-9]{3,10}$")
_INTEGER_PATTERN = re.compile(r"^[0-9]+$")
_EXCHANGE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._&/+:-]{0,99}$")
_MIC_CODE_PATTERN = re.compile(r"^[A-Z0-9]{4}$")
_DEFAULT_ALLOWED_TYPES = frozenset({"Common Stock"})
_MAX_RESPONSE_BYTES_HARD = 16 * 1024 * 1024
# Canonical EOD rows are as-traded prices; corporate actions are separate facts.
TWELVE_DATA_PRICE_ADJUSTMENT = "none"
# Durable response identity for the price basis; pre-basis bytes were split-adjusted.
TWELVE_DATA_RESPONSE_BASIS = "adjust-" + TWELVE_DATA_PRICE_ADJUSTMENT + "-v1"
TWELVE_DATA_DAILY_RESPONSE = "twelve_daily"
TWELVE_DATA_DAILY_BATCH_RESPONSE = "twelve_daily_batch"
# A single series of one named listing (``mic_code``), for a symbol listed more than once.
TWELVE_DATA_DAILY_LISTING_RESPONSE = "twelve_daily_listing"
# One frozen delivery part; the provider documents no batch ceiling.
TWELVE_DATA_MAX_BATCH_SYMBOLS = 50
_DAILY_RESPONSE_FIELDS = ("symbol", "start_date", "end_date", "outputsize", "exchange")
_LISTING_RESPONSE_FIELDS = ("symbol", "mic_code", "start_date", "end_date")
# Bounded diagnostic vocabulary. Provider messages never enter durable state.
TWELVE_DATA_ERROR_CATEGORIES = frozenset(
    {
        "rate_limited",
        "transport",
        "server_error",
        "auth_failed",
        "plan_restricted",
        "not_found",
        "no_data",
        "invalid_symbol",
        "bad_request",
        "http_error",
        "response_too_large",
        "malformed_response",
    }
)


class TwelveDataError(RuntimeError):
    """Base error for Twelve Data integration failures."""


class TwelveDataConfigError(TwelveDataError):
    """Twelve Data runtime configuration is absent or invalid."""


class TwelveDataResponseError(TwelveDataError):
    """The Twelve Data API returned an unsuccessful or malformed response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_code: int | None = None,
        dispatched: bool | None = None,
        observed_bytes: int = 0,
        declared_bytes: int = 0,
        category: str | None = None,
    ) -> None:
        if category is not None and category not in TWELVE_DATA_ERROR_CATEGORIES:
            raise ValueError("unsupported Twelve Data error category")
        self.dispatched = dispatched
        self.observed_bytes = observed_bytes
        self.declared_bytes = declared_bytes
        self.status_code = status_code
        self.provider_code = provider_code
        self._category = category
        super().__init__(message)

    @property
    def is_rate_limited(self) -> bool:
        return self.status_code == 429 or self.provider_code == 429

    @property
    def category(self) -> str:
        """Stable failure class for durable diagnostics; never provider free text."""
        if self.is_rate_limited:
            return "rate_limited"
        if self._category is not None:
            return self._category
        code = self.provider_code or self.status_code
        if code is None:
            return "transport"
        if code >= 500:
            return "server_error"
        return {401: "auth_failed", 403: "plan_restricted", 404: "not_found"}.get(
            code, "bad_request" if code == 400 else "http_error"
        )


class TwelveDataPayloadError(TwelveDataError):
    """A successful provider response cannot be mapped safely."""


class TwelveDataValueError(TwelveDataPayloadError):
    """One symbol's daily values are unusable; ``code`` is a bounded, message-free class."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TwelveDataListingMismatchError(TwelveDataPayloadError):
    """The served series is well formed but belongs to another listing of the symbol.

    Twelve Data resolves a bare symbol to one of its listings; a new US listing may
    resolve to a same-named instrument abroad (TSGB served as an LSE ETF, 2026-12-07).
    """


class TwelveDataNoNewDataError(TwelveDataError):
    """A valid provider response contains no rows after the durable checkpoint."""


class TwelveDataResponse(dict[str, Any]):
    """Parsed provider response retaining the exact bounded HTTP body."""

    def __init__(self, payload: Mapping[str, Any], *, raw_bytes: bytes) -> None:
        super().__init__(payload)
        self.raw_bytes = raw_bytes
        # The live acquisition of a batch; a journal replay has none.
        self.operation: Any = None


@dataclass(frozen=True, slots=True)
class TwelveDataConfig:
    """Provider-owned configuration that never enters FinDB backend settings."""

    api_key: str = field(repr=False)
    _identity_credential: str = field(default="", init=False, repr=False, compare=False)
    base_url: str = TWELVE_DATA_DEFAULT_BASE_URL
    timeout_seconds: float = 30.0
    max_response_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        object.__setattr__(self, "_identity_credential", self.api_key)
        api_key = self.api_key.strip()
        if not api_key:
            raise TwelveDataConfigError("TWELVE_DATA_API_KEY is required")
        if len(api_key) > 512:
            raise TwelveDataConfigError("TWELVE_DATA_API_KEY exceeds 512 characters")

        base_url = self.base_url.strip().rstrip("/")
        try:
            parsed_url = httpx.URL(base_url)
        except httpx.InvalidURL as exc:
            raise TwelveDataConfigError(
                "TWELVE_DATA_BASE_URL must be a valid HTTPS origin"
            ) from exc
        if (
            parsed_url.scheme != "https"
            or not parsed_url.host
            or bool(parsed_url.username)
            or bool(parsed_url.password)
            or parsed_url.query
            or parsed_url.fragment
            or parsed_url.path not in ("", "/")
        ):
            raise TwelveDataConfigError("TWELVE_DATA_BASE_URL must be a valid HTTPS origin")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise TwelveDataConfigError(
                "TWELVE_DATA_TIMEOUT_SECONDS must be a finite, positive number"
            )
        if not 1 <= self.max_response_bytes <= _MAX_RESPONSE_BYTES_HARD:
            raise TwelveDataConfigError(
                f"TWELVE_DATA_MAX_RESPONSE_BYTES must be between 1 and {_MAX_RESPONSE_BYTES_HARD}"
            )

        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "base_url", base_url)

    @classmethod
    def from_env(cls) -> "TwelveDataConfig":
        api_key = os.getenv("TWELVE_DATA_API_KEY", "")
        base_url = os.getenv("TWELVE_DATA_BASE_URL", TWELVE_DATA_DEFAULT_BASE_URL)
        timeout_seconds = _positive_float_env("TWELVE_DATA_TIMEOUT_SECONDS", 30.0)
        max_response_bytes = _positive_int_env("TWELVE_DATA_MAX_RESPONSE_BYTES", 8 * 1024 * 1024)
        return cls(
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
        )


def _target_rows_present(value: Any, arguments: dict[str, Any]) -> bool:
    start, end = arguments["start_date"], arguments["end_date"]
    if start is None or end is None:
        return True
    try:
        return any(date.fromisoformat(row["datetime"]) == end for row in value["values"])
    except (KeyError, TypeError, ValueError):
        return False


_BATCH_RESPONSE_FIELDS = ("symbols", "start_date", "end_date")


def _batch_target_rows_present(value: Any, arguments: dict[str, Any]) -> bool:
    """Replay a batch only when every symbol already served its target date."""
    try:
        return all(
            entry.get("status") == "ok" and _target_rows_present(entry, arguments)
            for entry in (value[symbol] for symbol in arguments["symbols"])
        )
    except (KeyError, TypeError, AttributeError):
        return False


class _Replayed:
    """A journaled batch replays without a live dispatch to rate-limit."""

    started_at = None
    possibly_started = True

    def rate_limited(self, retry_after: str | None = None) -> None:
        return None


_REPLAYED = _Replayed()


class TwelveDataClient:
    """Small synchronous client for the provider's daily time-series endpoint."""

    def __init__(
        self,
        config: TwelveDataConfig,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._client = client or httpx.Client(timeout=config.timeout_seconds)
        self._owns_client = client is None

    def _time_series(
        self,
        params: dict[str, str | int],
        *,
        bound: int,
        on_http_rate_limited: Callable[[], None] | None,
    ) -> tuple[dict[str, Any], bytes, Any]:
        """One governed ``/time_series`` dispatch, charged one unit per requested symbol.

        Returns the decoded HTTP 200 JSON object, its exact bytes and the
        acquisition; transport, HTTP and non-object failures raise here.
        """
        from findb_fetcher.acquisition import http_acquisition

        response_status_code = None
        units = len(str(params["symbol"]).split(","))
        try:
            with (
                http_acquisition(
                    "twelve_data",
                    self._client,
                    url=f"{self._config.base_url}/time_series",
                    credential=self._config._identity_credential,
                    units=units,
                ) as (operation, extensions),
                self._client.stream(
                    "GET",
                    f"{self._config.base_url}/time_series",
                    params=params,
                    # Header credentials keep the key out of URLs, tracebacks and proxies.
                    headers=authorization_headers(self._config.api_key),
                    extensions=extensions,
                ) as response,
            ):
                response_status_code = response.status_code
                if response_status_code == 429:
                    operation.rate_limited(response.headers.get("Retry-After"))
                    if on_http_rate_limited is not None:
                        on_http_rate_limited()
                try:
                    raw_bytes = read_identity_response(response, bound=bound)
                except BoundedResponseError as exc:
                    raise TwelveDataResponseError(
                        f"Twelve Data {exc}",
                        status_code=response_status_code,
                        dispatched=operation.started_at is not None or operation.possibly_started,
                        observed_bytes=exc.observed_bytes,
                        declared_bytes=exc.declared_bytes,
                        category=(
                            "response_too_large"
                            if max(exc.observed_bytes, exc.declared_bytes) > bound
                            else "malformed_response"
                        ),
                    ) from exc
        except httpx.TransportError as exc:
            observed = getattr(exc, "observed_bytes", 0)
            raise TwelveDataResponseError(
                "Twelve Data transport request failed",
                status_code=response_status_code,
                dispatched=operation.started_at is not None or operation.possibly_started,
                observed_bytes=observed,
                category="transport",
            ) from exc

        try:
            payload = json.loads(raw_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise TwelveDataResponseError(
                f"Twelve Data returned non-JSON HTTP {response_status_code}",
                status_code=response_status_code,
                dispatched=operation.started_at is not None or operation.possibly_started,
                category=None if response_status_code != 200 else "malformed_response",
            ) from exc
        if response_status_code != 200:
            # Error JSON is used only for redacted diagnostics; even an 'ok'
            # body on a partial/created response cannot become an ingress body.
            details = payload if isinstance(payload, dict) else {}
            provider_code = _provider_code(details.get("code", response_status_code))
            provider_message = _redacted_message(details.get("message"), self._config.api_key)
            raise TwelveDataResponseError(
                f"Twelve Data request failed (HTTP {response_status_code}): {provider_message}",
                status_code=response_status_code,
                dispatched=operation.started_at is not None or operation.possibly_started,
                provider_code=provider_code,
                observed_bytes=len(raw_bytes),
                category=_message_category(details.get("message"), provider_code),
            )
        if not isinstance(payload, dict):
            raise TwelveDataResponseError(
                "Twelve Data response must be a JSON object",
                status_code=response_status_code,
                dispatched=operation.started_at is not None or operation.possibly_started,
                category="malformed_response",
            )

        return payload, raw_bytes, operation

    @durable_response(
        TWELVE_DATA_DAILY_RESPONSE,
        _DAILY_RESPONSE_FIELDS,
        target_valid=_target_rows_present,
        basis=TWELVE_DATA_RESPONSE_BASIS,
    )
    def fetch_daily(
        self,
        symbol: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        outputsize: int | None = None,
        exchange: str | None = None,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
    ) -> TwelveDataResponse:
        """Fetch daily rows using inclusive exchange-local date bounds.

        The provider upper bound is the following midnight; callers must map
        only their requested dates while retaining the exact raw response.
        """
        return self._daily(
            symbol,
            start_date=start_date,
            end_date=end_date,
            outputsize=outputsize,
            exchange=exchange,
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
        )

    @durable_response(
        TWELVE_DATA_DAILY_LISTING_RESPONSE,
        _LISTING_RESPONSE_FIELDS,
        target_valid=_target_rows_present,
        basis=TWELVE_DATA_RESPONSE_BASIS,
    )
    def fetch_daily_listing(
        self,
        symbol: str,
        *,
        mic_code: str,
        start_date: date,
        end_date: date,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
    ) -> TwelveDataResponse:
        """``fetch_daily`` of the listing ``mic_code`` names, for a symbol listed twice.

        Its own journal name keeps the identity of every plain daily response unchanged.
        """
        if _MIC_CODE_PATTERN.fullmatch(mic_code) is None:
            raise ValueError("mic_code must be a four-character MIC")
        return self._daily(
            symbol,
            start_date=start_date,
            end_date=end_date,
            mic_code=mic_code,
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
        )

    def _daily(
        self,
        symbol: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        outputsize: int | None = None,
        exchange: str | None = None,
        mic_code: str | None = None,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
    ) -> TwelveDataResponse:
        if end_date == date.max:
            raise ValueError("end_date must allow a following midnight")
        bound = self._config.max_response_bytes
        if max_response_bytes is not None:
            if type(max_response_bytes) is not int or max_response_bytes < 1:
                raise ValueError("response byte bound must be a positive integer")
            bound = min(bound, max_response_bytes)
        normalized_symbol = symbol.strip()
        if not normalized_symbol or len(normalized_symbol) > 100:
            raise ValueError("symbol must contain between 1 and 100 characters")
        if start_date is not None and end_date is not None and start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        if outputsize is not None and not 1 <= outputsize <= 5000:
            raise ValueError("outputsize must be between 1 and 5000")
        if start_date is not None and end_date is not None and outputsize is not None:
            raise ValueError("outputsize must be omitted when both date bounds are set")

        params: dict[str, str | int] = {
            "symbol": normalized_symbol,
            "interval": "1day",
            "order": "asc",
            "format": "JSON",
            "adjust": TWELVE_DATA_PRICE_ADJUSTMENT,
        }
        if start_date is not None:
            params["start_date"] = start_date.isoformat()
        if end_date is not None:
            params["end_date"] = (end_date + timedelta(days=1)).isoformat()
        if outputsize is not None:
            params["outputsize"] = outputsize
        if exchange is not None:
            normalized_exchange = exchange.strip()
            if _EXCHANGE_PATTERN.fullmatch(normalized_exchange) is None:
                raise ValueError("exchange must contain 1 to 100 supported ASCII characters")
            params["exchange"] = normalized_exchange
        if mic_code is not None:
            params["mic_code"] = mic_code

        payload, raw_bytes, operation = self._time_series(
            params, bound=bound, on_http_rate_limited=on_http_rate_limited
        )
        self._raise_unless_ok(payload, operation, on_http_rate_limited)
        return TwelveDataResponse(payload, raw_bytes=raw_bytes)

    def _raise_unless_ok(
        self,
        payload: Any,
        operation: Any,
        on_http_rate_limited: Callable[[], None] | None,
    ) -> None:
        """Raise the provider-reported error of one series object, as for a single request."""
        dispatched = operation.started_at is not None or operation.possibly_started
        provider_status = payload.get("status") if isinstance(payload, dict) else None
        if provider_status == "error":
            raw_provider_code = payload.get("code", 200)
            provider_code = _provider_code(raw_provider_code)
            if provider_code == 429:
                operation.rate_limited()
                if on_http_rate_limited is not None:
                    on_http_rate_limited()
            provider_message = _redacted_message(payload.get("message"), self._config.api_key)
            raise TwelveDataResponseError(
                f"Twelve Data request failed ({raw_provider_code}): {provider_message}",
                status_code=200,
                dispatched=dispatched,
                provider_code=provider_code,
                category=_message_category(payload.get("message"), provider_code),
            )
        if provider_status != "ok":
            raise TwelveDataResponseError(
                "Twelve Data response status must be 'ok'",
                status_code=200,
                dispatched=dispatched,
                category="malformed_response",
            )

    @durable_response(
        TWELVE_DATA_DAILY_BATCH_RESPONSE,
        _BATCH_RESPONSE_FIELDS,
        target_valid=_batch_target_rows_present,
        basis=TWELVE_DATA_RESPONSE_BASIS,
    )
    def fetch_daily_batch(
        self,
        symbols: tuple[str, ...],
        *,
        start_date: date,
        end_date: date,
        max_response_bytes: int | None = None,
        on_http_rate_limited: Callable[[], None] | None = None,
    ) -> TwelveDataResponse:
        """One comma-separated ``/time_series`` request for several symbols.

        The provider charges one credit per symbol and keys the reply by the
        requested symbol; each value is a single-request series object or that
        symbol's own error. Anything but exactly the requested keys fails the
        whole batch. Use ``batch_series`` to read one symbol.
        """
        if (
            not isinstance(symbols, tuple)
            or not 2 <= len(symbols) <= TWELVE_DATA_MAX_BATCH_SYMBOLS
            or len(set(symbols)) != len(symbols)
            or any(
                not isinstance(symbol, str)
                or symbol != symbol.strip()
                or not symbol
                or len(symbol) > 100
                or "," in symbol
                for symbol in symbols
            )
        ):
            raise ValueError("batch symbols must be 2 to 50 distinct comma-free symbols")
        if start_date > end_date or end_date == date.max:
            raise ValueError("batch dates must be an ordered inclusive range")
        bound = self._config.max_response_bytes
        if max_response_bytes is not None:
            if type(max_response_bytes) is not int or max_response_bytes < 1:
                raise ValueError("response byte bound must be a positive integer")
            bound = min(bound, max_response_bytes)
        params: dict[str, str | int] = {
            "symbol": ",".join(symbols),
            "interval": "1day",
            "order": "asc",
            "format": "JSON",
            "adjust": TWELVE_DATA_PRICE_ADJUSTMENT,
            "start_date": start_date.isoformat(),
            "end_date": (end_date + timedelta(days=1)).isoformat(),
        }
        payload, raw_bytes, operation = self._time_series(
            params, bound=bound, on_http_rate_limited=on_http_rate_limited
        )
        if set(payload) != set(symbols):
            # A whole-request error (quota, auth) replaces the symbol map.
            self._raise_unless_ok(payload, operation, on_http_rate_limited)
            raise TwelveDataResponseError(
                "Twelve Data batch response must key exactly the requested symbols",
                status_code=200,
                dispatched=True,
                category="malformed_response",
            )
        if any(
            not isinstance(entry, dict) or entry.get("status") not in {"ok", "error"}
            for entry in payload.values()
        ):
            raise TwelveDataResponseError(
                "Twelve Data batch entries must be series objects",
                status_code=200,
                dispatched=True,
                category="malformed_response",
            )
        response = TwelveDataResponse(payload, raw_bytes=raw_bytes)
        response.operation = operation
        return response

    def batch_series(
        self,
        response: TwelveDataResponse,
        symbol: str,
        *,
        on_http_rate_limited: Callable[[], None] | None = None,
    ) -> TwelveDataResponse:
        """One symbol of a batch as a single-request series, over the shared batch bytes."""
        entry = response[symbol]
        operation = getattr(response, "operation", None) or _REPLAYED
        self._raise_unless_ok(entry, operation, on_http_rate_limited)
        return TwelveDataResponse(entry, raw_bytes=response.raw_bytes)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "TwelveDataClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def build_market_eod_request(
    response: Mapping[str, Any],
    *,
    dataset_key: str,
    fetched_at: datetime,
    requested_symbol: str,
    requested_exchange: str | None = None,
    requested_mic_code: str | None = None,
    canonical_symbol: str | None = None,
    allowed_instrument_types: Sequence[str] = tuple(_DEFAULT_ALLOWED_TYPES),
    from_trade_date: date | None = None,
    after_trade_date: date | None = None,
    through_trade_date: date | None = None,
    delivery: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Map a successful daily response into a deterministic ``market_eod.v1`` request."""

    if _DATASET_KEY_PATTERN.fullmatch(dataset_key) is None:
        raise TwelveDataPayloadError("dataset_key must be a stable lowercase identifier")
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise TwelveDataPayloadError("fetched_at must be timezone-aware")
    if response.get("status") != "ok":
        raise TwelveDataPayloadError("provider response status must be 'ok'")

    meta = _required_mapping(response, "meta", "response")
    if _required_string(meta, "interval", "meta") != "1day":
        raise TwelveDataPayloadError("Twelve Data interval must be '1day'")
    source_symbol = _required_string(meta, "symbol", "meta")
    if len(source_symbol) > 100:
        raise TwelveDataPayloadError("Twelve Data symbol exceeds 100 characters")
    normalized_requested_symbol = requested_symbol.strip()
    if (
        not normalized_requested_symbol
        or len(normalized_requested_symbol) > 100
        or source_symbol.casefold() != normalized_requested_symbol.casefold()
    ):
        raise TwelveDataPayloadError("Twelve Data symbol does not match the requested symbol")
    instrument_type = _required_string(meta, "type", "meta")
    if instrument_type not in set(allowed_instrument_types):
        raise TwelveDataListingMismatchError(
            f"unsupported Twelve Data instrument type: {instrument_type}"
        )
    currency = _required_string(meta, "currency", "meta").upper()
    if _CURRENCY_PATTERN.fullmatch(currency) is None:
        raise TwelveDataPayloadError("Twelve Data currency is invalid")
    exchange = _required_string(meta, "exchange", "meta")
    mic_code = _required_string(meta, "mic_code", "meta")
    if _EXCHANGE_PATTERN.fullmatch(exchange) is None:
        raise TwelveDataPayloadError("Twelve Data exchange is invalid")
    if _MIC_CODE_PATTERN.fullmatch(mic_code) is None:
        raise TwelveDataPayloadError("Twelve Data MIC code is invalid")
    if requested_exchange is not None:
        normalized_requested_exchange = requested_exchange.strip()
        if (
            _EXCHANGE_PATTERN.fullmatch(normalized_requested_exchange) is None
            or exchange.casefold() != normalized_requested_exchange.casefold()
        ):
            raise TwelveDataListingMismatchError(
                "Twelve Data exchange does not match the requested exchange"
            )
    if requested_mic_code is not None and mic_code != requested_mic_code:
        raise TwelveDataListingMismatchError(
            "Twelve Data MIC code does not match the requested listing"
        )

    target_symbol = (canonical_symbol or source_symbol).strip()
    if not target_symbol or len(target_symbol) > 50:
        raise TwelveDataPayloadError("canonical symbol must contain between 1 and 50 characters")

    values = response.get("values")
    if not isinstance(values, list) or not values:
        raise TwelveDataPayloadError("Twelve Data values must be a non-empty list")
    if len(values) > 5000:
        raise TwelveDataPayloadError("Twelve Data values exceed the 5000-row endpoint limit")

    dated_rows: list[tuple[date, dict[str, Any]]] = []
    seen_dates: set[date] = set()
    for index, value in enumerate(values):
        if not isinstance(value, Mapping):
            raise TwelveDataPayloadError(f"values[{index}] must be an object")
        trade_date = _daily_date(value, index)
        if trade_date in seen_dates:
            raise TwelveDataPayloadError(f"duplicate Twelve Data date: {trade_date.isoformat()}")
        seen_dates.add(trade_date)
        open_value = _non_negative_decimal(value, "open", index)
        high_value = _non_negative_decimal(value, "high", index)
        low_value = _non_negative_decimal(value, "low", index)
        close_value = _non_negative_decimal(value, "close", index)
        if high_value < max(open_value, low_value, close_value):
            raise TwelveDataValueError("ohlc_bounds", f"values[{index}].high violates OHLC bounds")
        if low_value > min(open_value, high_value, close_value):
            raise TwelveDataValueError("ohlc_bounds", f"values[{index}].low violates OHLC bounds")

        row: dict[str, Any] = {
            "symbol": target_symbol,
            "source_symbol": source_symbol,
            "trade_date": trade_date.isoformat(),
            "currency": currency,
            "open": _decimal_text(open_value),
            "high": _decimal_text(high_value),
            "low": _decimal_text(low_value),
            "close": _decimal_text(close_value),
        }
        volume = value.get("volume")
        if volume not in (None, ""):
            if not isinstance(volume, str) or _INTEGER_PATTERN.fullmatch(volume.strip()) is None:
                raise TwelveDataValueError(
                    "volume_not_integer", f"values[{index}].volume must be an integer string"
                )
            row["volume"] = int(volume)
        dated_rows.append((trade_date, row))

    dated_rows.sort(key=lambda item: item[0])
    if from_trade_date is not None:
        dated_rows = [item for item in dated_rows if item[0] >= from_trade_date]
    if after_trade_date is not None:
        dated_rows = [item for item in dated_rows if item[0] > after_trade_date]
    if through_trade_date is not None:
        dated_rows = [item for item in dated_rows if item[0] <= through_trade_date]
    if any(bound is not None for bound in (from_trade_date, after_trade_date, through_trade_date)):
        if not dated_rows:
            raise TwelveDataNoNewDataError(
                "Twelve Data response has no rows in the requested checkpoint window"
            )
    first_date = dated_rows[0][0]
    last_date = dated_rows[-1][0]
    rows = [row for _, row in dated_rows]
    batch: dict[str, Any] = {
        "data_date": last_date.isoformat(),
        "delivery_mode": "incremental" if first_date == last_date else "backfill",
        "declared_record_count": len(rows),
    }
    if first_date != last_date:
        batch["coverage_start_date"] = first_date.isoformat()
        batch["coverage_end_date"] = last_date.isoformat()

    identity = json.dumps(
        {
            "dataset_key": dataset_key,
            "source": TWELVE_DATA_SOURCE,
            "source_symbol": source_symbol,
            "exchange": exchange,
            "mic_code": mic_code,
            "first_date": first_date.isoformat(),
            "last_date": last_date.isoformat(),
            "schema": "market_eod.v1",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    from findb_fetcher.provider_work import scoped_identity

    identity_digest = hashlib.sha256(scoped_identity(identity)).hexdigest()
    normalized_fetched_at = fetched_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    request: dict[str, Any] = {
        "dataset_key": dataset_key,
        "schema_id": "market_eod",
        "schema_version": 1,
        "source": TWELVE_DATA_SOURCE,
        "request_key": f"twelve_data:{dataset_key}:{identity_digest[:32]}",
        "idempotency_key": f"twelve_data:{identity_digest}",
        "fetched_at": normalized_fetched_at,
        "payload": {
            "batch": batch,
            "data": rows,
        },
    }
    if delivery is not None:
        # The ingress contract owns validation; this is intentionally optional for v1 pilots.
        request["delivery"] = dict(delivery)
    return request


def _positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise TwelveDataConfigError(f"{name} must be a number") from exc
    if not isfinite(value) or value <= 0:
        raise TwelveDataConfigError(f"{name} must be a finite, positive number")
    return value


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise TwelveDataConfigError(f"{name} must be a positive integer")
    value = int(raw)
    if value <= 0:
        raise TwelveDataConfigError(f"{name} must be a positive integer")
    return value


def _provider_code(value: object) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def authorization_headers(api_key: str) -> dict[str, str]:
    """Identity-encoded request headers carrying the provider credential."""
    return {"Accept-Encoding": "identity", "Authorization": f"apikey {api_key}"}


def _message_category(value: object, provider_code: int | None) -> str | None:
    """Split generic HTTP 400 replies by their documented message families."""
    if provider_code != 400 or not isinstance(value, str):
        return None
    message = value.casefold()
    if "no data is available" in message:
        return "no_data"
    if "symbol" in message and ("not found" in message or "invalid" in message):
        return "invalid_symbol"
    return None


def _redacted_message(value: object, api_key: str) -> str:
    message = value if isinstance(value, str) and value.strip() else "provider rejected the request"
    return message.replace(api_key, "[redacted]")[:300]


def _required_mapping(parent: Mapping[str, Any], key: str, scope: str) -> Mapping[str, Any]:
    value = parent.get(key)
    if not isinstance(value, Mapping):
        raise TwelveDataPayloadError(f"{scope}.{key} must be an object")
    return value


def _required_string(parent: Mapping[str, Any], key: str, scope: str) -> str:
    value = parent.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TwelveDataPayloadError(f"{scope}.{key} must be a non-empty string")
    return value.strip()


def _daily_date(value: Mapping[str, Any], index: int) -> date:
    raw = value.get("datetime")
    if not isinstance(raw, str):
        raise TwelveDataPayloadError(f"values[{index}].datetime must be a date string")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise TwelveDataPayloadError(
            f"values[{index}].datetime must use YYYY-MM-DD for daily data"
        ) from exc
    if raw != parsed.isoformat():
        raise TwelveDataPayloadError(f"values[{index}].datetime must use canonical YYYY-MM-DD")
    return parsed


def _non_negative_decimal(value: Mapping[str, Any], key: str, index: int) -> Decimal:
    raw = value.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise TwelveDataValueError("non_numeric", f"values[{index}].{key} must be a decimal string")
    try:
        parsed = Decimal(raw)
    except InvalidOperation as exc:
        raise TwelveDataValueError("non_numeric", f"values[{index}].{key} must be numeric") from exc
    if not parsed.is_finite():
        raise TwelveDataValueError(
            "non_finite", f"values[{index}].{key} must be finite and non-negative"
        )
    if parsed < 0:
        raise TwelveDataValueError(
            "negative", f"values[{index}].{key} must be finite and non-negative"
        )
    return parsed


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")
