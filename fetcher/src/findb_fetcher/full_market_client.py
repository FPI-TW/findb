"""Bounded Source governance protocol, independent of backend imports."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any
from urllib.parse import urlencode

import httpx

from findb_fetcher import rpc_timing
from findb_fetcher.account_governor import source_permit
from findb_fetcher.config import FetcherConfig, app_environment
from findb_fetcher.execution_metadata import acquisition_feeds, provider_ids
from findb_fetcher.full_market_universe import canonical_bytes
from findb_fetcher.source_http import source_http_client
from findb_fetcher.source_recovery import source_retry_sleep, transient_source_status

# Source refused a no-trade claim it could not corroborate; the member stays retryable.
NO_DATA_NOT_CORROBORATED = "no_data_not_corroborated"
# Plan conflict answered by submitting the date's dated universe; the value predates
# provider-neutral naming and is shared with deployed Backends.
DATED_UNIVERSE_REQUIRED = "taifex_dated_universe_required"
# Plan conflict for a calendar-required feed whose date has no published calendar.
CALENDAR_UNPUBLISHED = "CALENDAR_UNPUBLISHED"
# Blocked reasons that name what ``source_error`` used to cover: the provider's shared
# file has no row for the member, or Source refused the delivered row (#932).
SOURCE_ERROR_REFINEMENTS = frozenset({"no_source_row", "normalization_failed"})
# Only fixed protocol vocabulary may enter logs; response details can contain
# private scope or credentials and must never be copied into an exception.
PROVIDER_WORK_CONFLICT_CODES = frozenset(
    {
        "PROVIDER_WORK_CONFLICT",
        "PROVIDER_WORK_FROZEN_FEED",
        "PROVIDER_WORK_FENCE_MISMATCH",
        "PROVIDER_WORK_RECOVERY_REQUIRED",
        "PROVIDER_WORK_NOT_CLOSED",
        "PROVIDER_WORK_INVALID_PROOF",
        "PROVIDER_WORK_INVALID_RETRY",
        "PROVIDER_WORK_REPLAY_MISMATCH",
    }
)


class FullMarketProtocolError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retryable: bool = False,
        retry_after: float = 0,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


class FullMarketSourceClient:
    def __init__(
        self,
        config: FetcherConfig,
        *,
        client: httpx.Client | None = None,
        execution_profile: str = "full_market",
    ) -> None:
        if execution_profile != "full_market":
            raise ValueError("Unsupported execution profile")
        self.execution_profile = execution_profile
        self.config = config
        self.client = client or source_http_client(config)
        self.owns_client = client is None

    def __enter__(self) -> "FullMarketSourceClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        if self.owns_client:
            self.client.close()

    def execution_config(self) -> dict[str, Any]:
        """Fetch one bounded, non-cacheable complete schedule response."""
        source_permit(self.config.source_client_key)
        try:
            with self.client.stream(
                "GET",
                self.config.source_api_url + "/api/v1/source/execution-config",
                params={"execution_profile": self.execution_profile, "schema_version": 1},
                headers={"X-API-Key": self.config.source_client_key, "Accept-Encoding": "identity"},
            ) as response:
                if response.status_code != 200:
                    raise FullMarketProtocolError(
                        "Execution config unavailable",
                        status_code=response.status_code,
                        retryable=transient_source_status(response.status_code),
                        retry_after=self._retry_delay(response, 0, bounded=False),
                    )
                if response.headers.get("cache-control", "").lower() != "no-store":
                    raise FullMarketProtocolError("Execution config cache policy invalid")
                raw = bytearray()
                for chunk in response.iter_bytes():
                    if len(raw) + len(chunk) > 65536:
                        raise FullMarketProtocolError("Execution config exceeds bound")
                    raw.extend(chunk)
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ValueError("Execution config must be an object")
                return value
        except (httpx.TransportError, ValueError) as exc:
            raise FullMarketProtocolError(
                "Execution config unavailable", retryable=isinstance(exc, httpx.TransportError)
            ) from exc

    def authorization(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        expected: dict[str, Any] | None = None,
        required_dataset: str | None = None,
    ) -> Any:
        result = self.request(method, path, body, _authorization=True)
        if any(result.get(key) != value for key, value in (expected or {}).items()):
            raise FullMarketProtocolError("acquisition authorization identity mismatch")
        if required_dataset is not None and required_dataset not in result.get(
            "authorized_dataset_keys", result.get("admitted_dataset_keys", [])
        ):
            raise FullMarketProtocolError("acquisition dataset is not authorized")
        return result["_authorization"]

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        _authorization: bool = False,
    ) -> dict[str, Any]:
        with rpc_timing.timed(rpc_timing.route(method, path)):
            return self._request(method, path, body, _authorization=_authorization)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        *,
        _authorization: bool,
    ) -> dict[str, Any]:
        encoded = canonical_bytes(body) if body is not None else None
        for attempt in range(self.config.max_attempts):
            source_permit(self.config.source_client_key)
            from findb_fetcher.http_boundary import extensions, prepare_transport

            url = self.config.source_api_url + "/api/v1/source/" + path
            origin_samples: list[tuple[float, float]] = []
            if _authorization:
                prepare_transport(self.client, url, source=True)

            def received(_status: int, _headers: httpx.Headers) -> None:
                if not origin_samples:
                    origin_samples.append((time.monotonic(), time.time()))

            sent_monotonic = time.monotonic()
            try:
                with self.client.stream(
                    method,
                    url,
                    extensions=extensions(headers=received) if _authorization else None,
                    content=encoded,
                    headers={
                        "X-API-Key": self.config.source_client_key,
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    if _authorization and not origin_samples:
                        raise FullMarketProtocolError(
                            "Source transport lacks header origin evidence"
                        )
                    origin, receipt_utc = (
                        origin_samples[0] if origin_samples else (time.monotonic(), time.time())
                    )
                    if response.headers.get("Content-Encoding", "identity") != "identity":
                        raise FullMarketProtocolError("Source governance encoding invalid")
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 16 * 1024 * 1024:
                            raise FullMarketProtocolError(
                                "Source governance response exceeded bound"
                            )
                    if (
                        transient_source_status(response.status_code)
                        and attempt + 1 < self.config.max_attempts
                    ):
                        source_retry_sleep(self._retry_delay(response, attempt), time.sleep)
                        continue
                    if not 200 <= response.status_code < 300:
                        code = None
                        if response.status_code == 409:
                            reported = response.headers.get("X-FinDB-Error-Code")
                            if reported in PROVIDER_WORK_CONFLICT_CODES:
                                code = reported
                            try:
                                error = json.loads(raw)
                            except (ValueError, UnicodeError):
                                error = None
                            if isinstance(error, dict) and error.get("detail") == {
                                "code": DATED_UNIVERSE_REQUIRED
                            }:
                                code = DATED_UNIVERSE_REQUIRED
                            elif isinstance(error, dict) and error.get("detail") == {
                                "code": NO_DATA_NOT_CORROBORATED
                            }:
                                code = NO_DATA_NOT_CORROBORATED
                            elif isinstance(error, dict) and error.get("detail") == {
                                "code": CALENDAR_UNPUBLISHED
                            }:
                                code = CALENDAR_UNPUBLISHED
                            elif isinstance(error, dict) and error.get("detail") == {
                                "code": "PROVIDER_WORK_PREPARED_DRAINING"
                            }:
                                code = "PROVIDER_WORK_PREPARED_DRAINING"
                            elif isinstance(error, dict) and error.get("detail") == {
                                "code": "PROVIDER_WORK_DRAINING"
                            }:
                                code = "PROVIDER_WORK_DRAINING"
                            elif isinstance(error, dict) and error.get("detail") == {
                                "code": "PROVIDER_WORK_SUSPENDED"
                            }:
                                code = "PROVIDER_WORK_SUSPENDED"
                        raise FullMarketProtocolError(
                            f"Source governance returned HTTP {response.status_code}"
                            + (f" ({code})" if code else ""),
                            status_code=response.status_code,
                            code=code,
                            retryable=transient_source_status(response.status_code),
                            retry_after=self._retry_delay(response, attempt, bounded=False),
                        )
                    result = json.loads(raw)
                    if not isinstance(result, dict):
                        raise FullMarketProtocolError("Source governance response shape invalid")
                    if _authorization:
                        from findb_fetcher.acquisition import REMOTE_AGE_SECONDS, Authorization

                        if (
                            result.get("acquisition_allowed") is False
                            and result.get("acquisition_blockers")
                            == ["daily_acquisition_window_closed"]
                            and result.get("daily_runtime_window", {}).get("open") is False
                        ):
                            raise FullMarketProtocolError(
                                "daily acquisition window closed",
                                code="DAILY_ACQUISITION_WINDOW_CLOSED",
                            )
                        try:
                            header_at = datetime.fromisoformat(
                                response.headers["X-FinDB-Acquisition-Checked-At"]
                            )
                            body_at = datetime.fromisoformat(result["checked_at"])
                            if header_at.tzinfo is None or body_at != header_at:
                                raise ValueError
                            checked_at = header_at.timestamp()
                            expires = result.get("lease_expires_at")
                            expires_at = (
                                datetime.fromisoformat(expires).timestamp() if expires else None
                            )
                            provider = result["provider"]
                            if (
                                result.get("acquisition_allowed") is not True
                                or result.get("max_age_seconds") != 5
                                or not -0.250 <= receipt_utc - checked_at < REMOTE_AGE_SECONDS
                                or origin - sent_monotonic >= REMOTE_AGE_SECONDS
                                or provider not in provider_ids()
                            ):
                                raise ValueError
                        except (KeyError, TypeError, ValueError):
                            raise FullMarketProtocolError(
                                "current acquisition authorization denied or stale"
                            ) from None
                        result["_authorization"] = Authorization(
                            origin, receipt_utc, checked_at, expires_at, provider
                        )
                    return result
            except httpx.TransportError:
                if attempt + 1 == self.config.max_attempts:
                    raise FullMarketProtocolError(
                        "Source governance transport failed", retryable=True
                    ) from None
                source_retry_sleep(
                    min(float(2**attempt), self.config.max_retry_after_seconds), time.sleep
                )
        raise FullMarketProtocolError("Source governance retries exhausted")

    def _retry_delay(
        self, response: httpx.Response, attempt: int, *, bounded: bool = True
    ) -> float:
        fallback = min(float(2**attempt), self.config.max_retry_after_seconds)
        value = response.headers.get("Retry-After")
        if value is None:
            return fallback
        try:
            seconds = float(value)
        except ValueError:
            seconds = -1.0
        if isfinite(seconds) and seconds >= 0:
            return min(seconds, self.config.max_retry_after_seconds) if bounded else seconds
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return fallback
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        delay = max(0.0, retry_at.timestamp() - time.time())
        return min(delay, self.config.max_retry_after_seconds) if bounded else delay

    def universes(self, dataset: str, provider: str, as_of: str | None = None) -> dict[str, Any]:
        return self.request(
            "GET",
            "universes?"
            + urlencode(
                {
                    "dataset_key": dataset,
                    "execution_profile": self.execution_profile,
                    "provider": provider,
                    **({"as_of": as_of} if as_of else {}),
                }
            ),
        )

    def release(self, release_id: str) -> dict[str, Any]:
        return self.request("GET", f"universes/{release_id}")

    def submit(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "universes", body)

    def submit_symbol_changes(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "symbol-changes", body)

    def plan(
        self, *, dataset: str, provider: str, trade_date: str, release_id: str
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "delivery-plans",
            {
                "version": 1,
                "dataset_key": dataset,
                "execution_profile": self.execution_profile,
                "provider": provider,
                "trade_date": trade_date,
                "release_id": release_id,
            },
        )

    def plans_for_date(self, *, dataset: str, trade_date: str) -> dict[str, Any]:
        return self.request(
            "GET",
            "delivery-plans?"
            + urlencode(
                {
                    "dataset_key": dataset,
                    "execution_profile": self.execution_profile,
                    "start_date": trade_date,
                    "end_date": trade_date,
                    "limit": 1,
                }
            ),
        )

    def evaluate(self, plan_id: str) -> dict[str, Any]:
        return self.request("GET", f"delivery-plans/{plan_id}")

    def outcome(
        self,
        plan_id: str,
        *,
        work_item_id: str,
        member_key: str,
        reason: str,
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = {
            "version": 1,
            "work_item_id": work_item_id,
            "member_key": member_key,
            "outcome": "no_data" if reason in {"no_trade", "halted"} else "blocked",
            "reason": reason,
        }
        if evidence is not None:
            body["evidence"] = evidence
        path = f"delivery-plans/{plan_id}/outcomes"
        try:
            return self.request("POST", path, body)
        except FullMarketProtocolError as exc:
            if exc.status_code != 422 or reason not in SOURCE_ERROR_REFINEMENTS:
                raise
        # A Source before these reasons (findb-v0.1.82 and earlier) records the member
        # as a source error, as it did before.
        return self.request("POST", path, {**body, "reason": "source_error"})


def check_private_source(config: FetcherConfig, provider: str) -> None:
    """Verify the private route and credential scope before replacing a worker."""
    if httpx.URL(config.source_api_url).port == 8443:
        with FullMarketSourceClient(config) as source:
            if acquisition_feeds(provider):
                snapshot = source.execution_config()
            else:
                # Historical-only providers have no execution-config. The read-only
                # projection still identifies the credential when controls are stopped.
                snapshot = source.request("GET", "full-market/authorization?consumer=full_market")
                if "full_market_source_binding_invalid" in snapshot.get("acquisition_blockers", []):
                    raise FullMarketProtocolError("Private Source credential scope invalid")
        if snapshot.get("environment") != app_environment() or snapshot.get("provider") != provider:
            raise FullMarketProtocolError("Private Source identity mismatch")
