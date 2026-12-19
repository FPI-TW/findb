"""Source-backed desired-state control polled by every Fetcher consumer.

The scheduler control endpoint is deliberately kept independent from the
Fetcher-owned SQLite state.  PostgreSQL is the durable source of truth for
whether a scheduler is allowed to start another provider cycle; a transport or
protocol failure therefore fails closed and leaves the container alive to poll
again later.
"""

from __future__ import annotations

import json
import logging
import re
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from datetime import time as clock_time
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from findb_fetcher import rpc_timing
from findb_fetcher.account_governor import source_permit
from findb_fetcher.config import FetcherConfig
from findb_fetcher.source_http import source_http_client
from findb_fetcher.source_recovery import (
    source_retry_sleep,
    source_stop_scope,
    transient_source_status,
)

_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_ERROR_CHARS = 512
_SCHEDULER_KEY_PATTERN = re.compile(r"^[a-z0-9_]{1,100}$")
_LANE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
_CONTROL_VALUE = Literal["running", "stopped"]
_LOGGER = logging.getLogger(__name__)


class SchedulerControlError(RuntimeError):
    """Base class for bounded scheduler-control transport/protocol failures."""


class SchedulerControlResponseError(SchedulerControlError):
    """The control endpoint returned a non-success HTTP status."""

    def __init__(self, status_code: int, *, retry_after: float = 0) -> None:
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(f"scheduler control returned HTTP {status_code}")


class SchedulerControlProtocolError(SchedulerControlError):
    """The control endpoint violated the fixed public response contract."""


class SchedulerControlTransportError(SchedulerControlError):
    """Control transport retries were exhausted."""


@contextmanager
def scheduler_stop_event(
    existing: threading.Event | None = None,
) -> Iterator[threading.Event]:
    """Translate process termination signals into a graceful loop stop.

    Callers may inject an existing event for tests or embedding.  Production
    CLIs omit it, so SIGTERM from the container runtime and interactive SIGINT
    both request a stop without interrupting an active provider cycle.
    """

    if existing is not None:
        with source_stop_scope(existing):
            yield existing
        return

    stopper = threading.Event()
    installed: dict[signal.Signals, Any] = {}

    def request_stop(_signum: int, _frame: Any) -> None:
        stopper.set()

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous = signal.getsignal(signum)
            signal.signal(signum, request_stop)
            installed[signum] = previous
        with source_stop_scope(stopper):
            yield stopper
    finally:
        for signum, previous in installed.items():
            signal.signal(signum, previous)


@dataclass(frozen=True, slots=True)
class SchedulerControlResponse:
    """Validated desired state returned by one control poll."""

    scheduler_key: str
    provider: str
    dataset_keys: tuple[str, ...]
    slot_id: str
    scheduled_local_time: clock_time
    timezone: str
    desired_state: _CONTROL_VALUE
    revision: int
    server_time: datetime


class SchedulerControlClient:
    """Small, identity-safe HTTP client for the scheduler control endpoint."""

    def __init__(
        self,
        config: FetcherConfig,
        scheduler_key: str,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        lane: str = "default",
    ) -> None:
        if (
            not isinstance(scheduler_key, str)
            or _SCHEDULER_KEY_PATTERN.fullmatch(scheduler_key) is None
        ):
            raise ValueError("scheduler control key is invalid")
        if not isinstance(lane, str) or _LANE_PATTERN.fullmatch(lane) is None:
            raise ValueError("scheduler control lane is invalid")
        self._config = config
        self.scheduler_key = scheduler_key
        # The consumer's execution lane. Only a non-default lane reports it, so a
        # default consumer's poll stays byte-identical to the pre-lane protocol.
        self.lane = lane
        self._client = client or source_http_client(config)
        self._owns_client = client is None
        self._sleep = sleep
        self._now = now

    def poll(
        self,
        *,
        observed_state: _CONTROL_VALUE,
        cycle_started_at: datetime | None = None,
        cycle_completed_at: datetime | None = None,
        last_error: str | None = None,
    ) -> SchedulerControlResponse:
        """Report scheduler state and return the authoritative desired state.

        The request is immutable across retry attempts.  Datetimes are encoded
        as UTC ``Z`` timestamps and the optional error is bounded before it is
        sent, so a provider traceback or credential cannot accidentally become
        an unbounded control-plane payload.
        """

        if observed_state not in ("running", "stopped"):
            raise ValueError("observed_state must be running or stopped")
        body_payload = {
            "observed_state": observed_state,
            "cycle_started_at": _encode_datetime(cycle_started_at),
            "cycle_completed_at": _encode_datetime(cycle_completed_at),
            "last_error": _bound_error(last_error) if last_error else None,
        }
        if self.lane != "default":
            body_payload["lane"] = self.lane
        body = json.dumps(
            body_payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        payload = self._request(body)
        if payload.get("success") is not True:
            raise SchedulerControlProtocolError("scheduler control acknowledgement was invalid")
        key = payload.get("scheduler_key")
        if key != self.scheduler_key:
            raise SchedulerControlProtocolError("scheduler control identity mismatch")
        desired = payload.get("desired_state")
        if desired not in ("running", "stopped"):
            raise SchedulerControlProtocolError("scheduler control desired state was invalid")
        revision = payload.get("revision")
        if type(revision) is not int or revision < 1:
            raise SchedulerControlProtocolError("scheduler control revision was invalid")
        provider = payload.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            raise SchedulerControlProtocolError("scheduler control provider was invalid")
        dataset_keys = _parse_dataset_keys(payload.get("dataset_keys"))
        slot_id = payload.get("slot_id")
        if not isinstance(slot_id, str) or not slot_id.strip():
            raise SchedulerControlProtocolError("scheduler control slot_id was invalid")
        scheduled_local_time = _parse_local_time(payload.get("scheduled_local_time"))
        timezone_name = payload.get("timezone")
        if not isinstance(timezone_name, str) or not timezone_name.strip():
            raise SchedulerControlProtocolError("scheduler control timezone was invalid")
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise SchedulerControlProtocolError("scheduler control timezone was invalid") from exc
        server_time = _parse_utc_datetime(payload.get("server_time"), "server_time")
        return SchedulerControlResponse(
            scheduler_key=self.scheduler_key,
            provider=provider,
            dataset_keys=dataset_keys,
            slot_id=slot_id,
            scheduled_local_time=scheduled_local_time,
            timezone=timezone_name,
            desired_state=desired,
            revision=revision,
            server_time=server_time,
        )

    # ``report`` reads naturally at call sites and is retained as an alias for
    # tests/integrations that describe this operation as a report rather than a
    # poll.
    report = poll

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> SchedulerControlClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _request(self, body: bytes) -> dict[str, Any]:
        with rpc_timing.timed("POST scheduler-controls/{key}/poll"):
            return self._request_attempts(body)

    def _request_attempts(self, body: bytes) -> dict[str, Any]:
        url = (
            f"{self._config.source_api_url.rstrip('/')}/api/v1/source/scheduler-controls/"
            f"{self.scheduler_key}/poll"
        )
        headers = {
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
            "X-API-Key": self._config.source_client_key,
        }
        for attempt in range(1, self._config.max_attempts + 1):
            source_permit(self._config.source_client_key)
            request = self._client.build_request(
                "POST",
                url,
                content=body,
                headers=headers,
                timeout=self._config.request_timeout_seconds,
            )
            try:
                response = self._client.send(request, stream=True)
            except httpx.TransportError:
                if attempt == self._config.max_attempts:
                    raise SchedulerControlTransportError(
                        "scheduler control transport retries exhausted"
                    ) from None
                source_retry_sleep(self._backoff_seconds(attempt), self._sleep)
                continue
            try:
                retry_delay = self._retry_delay(response, attempt)
                body_bytes = _read_bounded(response)
            except httpx.TransportError:
                if attempt == self._config.max_attempts:
                    raise SchedulerControlTransportError(
                        "scheduler control transport retries exhausted"
                    ) from None
                source_retry_sleep(self._backoff_seconds(attempt), self._sleep)
                continue
            finally:
                response.close()

            if 200 <= response.status_code < 300:
                return _decode_object(body_bytes)
            if (
                not transient_source_status(response.status_code)
                or attempt == self._config.max_attempts
            ):
                raise SchedulerControlResponseError(response.status_code, retry_after=retry_delay)
            source_retry_sleep(retry_delay, self._sleep)
        raise AssertionError("scheduler control retry loop ended unexpectedly")

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        value = response.headers.get("Retry-After")
        if value is None:
            return self._backoff_seconds(attempt)
        try:
            seconds = float(value)
        except ValueError:
            seconds = -1.0
        if isfinite(seconds) and seconds >= 0:
            return min(seconds, self._config.max_retry_after_seconds)
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return self._backoff_seconds(attempt)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return min(
            max(0.0, (retry_at - self._now()).total_seconds()),
            self._config.max_retry_after_seconds,
        )

    def _backoff_seconds(self, attempt: int) -> float:
        return min(float(2 ** (attempt - 1)), self._config.max_retry_after_seconds)


def _encode_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = _utc_now(value)
    return normalized.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _utc_now(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scheduler control datetimes must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_dataset_keys(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise SchedulerControlProtocolError("scheduler control dataset_keys was invalid")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise SchedulerControlProtocolError("scheduler control dataset_keys was invalid")
    if len(set(value)) != len(value):
        raise SchedulerControlProtocolError("scheduler control dataset_keys was duplicated")
    return tuple(value)


def _parse_local_time(value: object) -> clock_time:
    if not isinstance(value, str):
        raise SchedulerControlProtocolError("scheduler control scheduled_local_time was invalid")
    for format_value in ("%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(value, format_value).time()
        except ValueError:
            continue
        if parsed.tzinfo is None:
            return parsed
    raise SchedulerControlProtocolError("scheduler control scheduled_local_time was invalid")


def _parse_utc_datetime(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise SchedulerControlProtocolError(f"scheduler control {field} was invalid")
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SchedulerControlProtocolError(f"scheduler control {field} was invalid") from exc
    offset = parsed.utcoffset()
    if parsed.tzinfo is None or offset is None or offset.total_seconds() != 0:
        raise SchedulerControlProtocolError(f"scheduler control {field} must be UTC")
    return parsed.astimezone(timezone.utc)


def _read_bounded(response: httpx.Response) -> bytes:
    content_encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if content_encoding not in {"", "identity"}:
        raise SchedulerControlProtocolError("scheduler control response encoding was not allowed")
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise SchedulerControlProtocolError(
                "scheduler control Content-Length was invalid"
            ) from exc
        if declared < 0 or declared > _MAX_RESPONSE_BYTES:
            raise SchedulerControlProtocolError("scheduler control response exceeded size limit")
    body = bytearray()
    try:
        chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
        for chunk in chunks:
            body.extend(chunk)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise SchedulerControlProtocolError(
                    "scheduler control response exceeded size limit"
                )
    except httpx.StreamError as exc:
        raise SchedulerControlProtocolError("scheduler control response stream failed") from exc
    return bytes(body)


def _decode_object(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SchedulerControlProtocolError(
            "scheduler control response was not valid JSON"
        ) from exc
    if not isinstance(value, dict):
        raise SchedulerControlProtocolError("scheduler control response was not an object")
    return value


_SECRET_PATTERN = re.compile(
    r"(?i)\b(secret[_-]?access[_-]?key|access[_-]?key|api[_-]?key|secret|token|password|authorization|credential|key)\b\s*([:=])\s*[^\s,;]+"
)
_BEARER_PATTERN = re.compile(r"(?i)\bbearer\s+[^\s,;]+")


def _bound_error(value: str | None) -> str | None:
    if not value:
        return None
    clean = " ".join(str(value).split())
    clean = _BEARER_PATTERN.sub("Bearer <redacted>", clean)
    clean = _SECRET_PATTERN.sub(lambda match: f"{match.group(1)}{match.group(2)}<redacted>", clean)
    return clean[:_MAX_ERROR_CHARS]


__all__ = [
    "SchedulerControlClient",
    "SchedulerControlError",
    "SchedulerControlProtocolError",
    "SchedulerControlResponse",
    "SchedulerControlResponseError",
    "SchedulerControlTransportError",
    "scheduler_stop_event",
]
