"""Offline-verifiable mapping for reviewed FinLab daily dataset bundles.

This module deliberately has no FinLab SDK import.  A production runtime may
adapt its SDK behind :class:`FinLabDatasetGateway`; the Fetcher boundary only
accepts a small, deterministic table representation and persists that exact
canonical bundle before it prepares Source delivery.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime, timezone
from datetime import time as clock_time
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from findb_fetcher.finlab_credentials import effective_token, installed_token, sdk_credential_scope
from findb_fetcher.full_market_state import QuotaBlockedError
from findb_fetcher.provider_work import ProviderWorkAcquisitionStopped, durable_response
from findb_fetcher.raw_storage import RawPayloadStore, attach_raw_object

FINLAB_SOURCE = "finlab"
# The only SDK release whose internals this module is reviewed against; the
# optional dependency, the adapter and the readiness probe all pin it.
FINLAB_SDK_VERSION = "2.3.11"
_IDENTIFIER = re.compile(r"^[a-z0-9_]{1,50}$")
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,49}$")
_REQUIRED_FIELDS = ("open", "high", "low", "close", "volume")
# The reviewed OHLCV field datasets, in acquisition order; the only copy.
FINLAB_FIELD_DATASETS: Mapping[str, str] = MappingProxyType(
    {
        "open": "price:開盤價",
        "high": "price:最高價",
        "low": "price:最低價",
        "close": "price:收盤價",
        "volume": "price:成交股數",
    }
)
_MAX_SOURCE_REQUEST_BYTES = 1024 * 1024
# One table fetch normally takes 3-10 seconds; the supervisor's default of 30
# minutes would let five stuck tables hold the provider owner for hours.
FINLAB_GET_TIMEOUT_SECONDS = 10 * 60
# Rows of each unlisted column the worker returns: enough to carry an earlier close.
UNLISTED_HISTORY_ROWS = 60
# FinLab's own security data that classifies a symbol outside the frozen lists.
# Companies listed on TWSE (sii) or TPEx (otc) are equities, except depositary
# receipts; the emerging board (rotc) is no listed market. A symbol with an ETF
# NAV series is an ETF. Anything else (preferred shares, ETNs, REITs) is neither.
FINLAB_COMPANY_DATASET = "company_basic_info"
FINLAB_ETF_NAV_DATASET = "tw_etf_nav_daily:淨值"
FINLAB_LISTED_MARKETS = frozenset({"sii", "otc"})
FINLAB_DEPOSITARY_RECEIPT_INDUSTRY = "存託憑證"
# A usage read answers in under a second; it must never hold the owner for long.
FINLAB_USAGE_TIMEOUT_SECONDS = 60
# The table whose metadata reports the account's usage. Asked with a copy dated
# now, FinLab answers without a download URL, so the read costs no quota.
FINLAB_USAGE_PROBE_DATASET = "price:收盤價.recent"
_FRAME_JSON_COLUMN_BATCH = 16
# Latest dates kept as evidence when a table does not serve the target date yet.
_NOT_READY_TAIL_DATES = 5
# FinLab updates the price tables at 15:32, 16:32, 18:32 and 21:32 Taipei, and its
# catalog declares them final after the 18:32 run (``final_after``). An earlier
# copy lacks the day's block-trade volume, so a table is taken for a trade date only
# once its published revision is at or after that run. Every run re-dates the
# revision, even one that changes nothing, so a quiet day still becomes final.
FINLAB_TIMEZONE = ZoneInfo("Asia/Taipei")
FINLAB_FINAL_AFTER = clock_time(18, 32)
# When neither the 18:32 nor the 21:32 run has published by then, the table is
# taken as it is (logged). This is a cut-off of its own: since #710 the publication
# wait lasts until 30 minutes before the feed's completion deadline, next morning.
FINLAB_FINAL_FALLBACK = clock_time(22, 15)


class FinLabError(RuntimeError):
    """Base error for the deliberately narrow FinLab Fetcher boundary."""


class FinLabConfigError(FinLabError):
    """Reviewed FinLab mapping configuration is invalid."""


class FinLabPayloadError(FinLabError):
    """A gateway table cannot safely become a market_eod contract."""


class FinLabValueError(FinLabPayloadError):
    """One symbol's observation is unusable; ``code`` is a bounded, message-free class."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class FinLabSdkError(FinLabError):
    """The optional FinLab SDK is unavailable or returned an unsafe table."""


class FinLabOperationalError(FinLabSdkError):
    """Acquisition or accounting failed; never classify this as a mapping gap.

    ``code`` is a bounded class of what failed (auth, quota, network, timeout,
    killed, ...); the provider's own message never travels with it.
    """

    def __init__(self, message: str, code: str = "sdk_error") -> None:
        super().__init__(message)
        self.code = code


class FinLabNativeError(Exception):
    """A FinLab API answer the worker classifies itself, without its message."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.native_failure_code = code


class FinLabTargetNotReadyError(FinLabSdkError, FinLabPayloadError):
    """The provider has not published the requested target trading date yet."""


@dataclass(frozen=True, slots=True)
class FinLabDatasetTable:
    """One provider dataset expressed without pandas or an SDK dependency."""

    dates: tuple[str, ...]
    symbols: tuple[str, ...]
    values: tuple[tuple[object, ...], ...]
    # Close table only: (symbol, date, close) of the latest earlier observed close,
    # for each symbol whose target close is empty.
    previous: tuple[tuple[str, str, object], ...] = ()
    # A table without the target date only: per kept date, how many reviewed
    # symbols have a value. ``symbols`` and ``values`` then stay empty.
    observed: tuple[int, ...] = ()
    # Served symbols outside the reviewed list, appended after them in ``symbols``.
    unlisted: tuple[str, ...] = ()


def unobserved(value: object) -> bool:
    """FinLab leaves a cell empty (None or a non-finite number) when it has no value."""
    if value is None or isinstance(value, bool):
        return value is None
    try:
        return not math.isfinite(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


class FinLabDatasetGateway(Protocol):
    """Injectable production seam; implementations must not leak credentials."""

    def fetch_dataset(
        self,
        dataset: str,
        *,
        target_date: date,
        symbols: Sequence[str],
    ) -> FinLabDatasetTable: ...


@dataclass(frozen=True, slots=True)
class FinLabSdkGateway:
    """Headless, lazy gateway for the pinned FinLab SDK (``FINLAB_SDK_VERSION``).

    Importing this module never imports FinLab.  The SDK is loaded only when a
    disabled-by-default caller explicitly invokes ``fetch_dataset``.  Tokens
    are accepted solely through this object or ``FINLAB_API_TOKEN`` and are
    deliberately excluded from representations and error messages.  The SDK's
    browser-based login is never used: the worker selects the API token through
    the legacy ``login(token)`` and refuses every interactive login afterwards.
    """

    api_token: str = dataclass_field(repr=False, compare=False)
    _identity_credential: str = dataclass_field(default="", init=False, repr=False, compare=False)
    _sdk: object | None = None
    on_response_bytes: Callable[[int], None] | None = dataclass_field(
        default=None, repr=False, compare=False
    )
    # Full daily narrows a table to the listed symbols FinLab serves and isolates
    # the rest per member; the historical bundle keeps the strict whole-scope check.
    allow_missing_symbols: bool = False
    # Per dataset fetched natively by this gateway: the latest trading date before the
    # target and each listed symbol's value on it, as FinLab serves them now. Never
    # journaled; a replayed table leaves no entry.
    prior_rows: dict[str, tuple[str, dict[str, object]]] = dataclass_field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "_identity_credential", self.api_token)
        token = effective_token(self.api_token)
        if not token:
            raise FinLabConfigError("FINLAB_API_TOKEN is required for FinLab SDK access")
        object.__setattr__(self, "api_token", token)

    @classmethod
    def from_env(
        cls,
        *,
        on_response_bytes: Callable[[int], None] | None = None,
        allow_missing_symbols: bool = False,
    ) -> "FinLabSdkGateway":
        return cls(
            api_token=installed_token(),
            on_response_bytes=on_response_bytes,
            allow_missing_symbols=allow_missing_symbols,
        )

    def __repr__(self) -> str:
        return "FinLabSdkGateway(api_token=<redacted>)"

    def fetch_dataset(
        self,
        dataset: str,
        *,
        target_date: date,
        symbols: Sequence[str],
    ) -> FinLabDatasetTable:
        if not isinstance(target_date, date) or isinstance(target_date, datetime):
            raise FinLabConfigError("FinLab target_date must be a date")
        table = self._fetch(dataset, target_date=target_date, symbols=symbols)
        if table.dates != (target_date.isoformat(),):
            raise FinLabTargetNotReadyError(
                "FinLab dataset does not contain exactly one target date"
            )
        return table

    def fetch_market_dataset(
        self,
        dataset: str,
        *,
        target_date: date,
        symbols: Sequence[str],
    ) -> FinLabDatasetTable:
        """``fetch_dataset`` plus every other symbol the table serves on the date.

        The list only measures gaps: a whole-market table's other columns are
        provider data too, appended after the reviewed symbols as ``unlisted``.
        """
        if not isinstance(target_date, date) or isinstance(target_date, datetime):
            raise FinLabConfigError("FinLab target_date must be a date")
        table = self._fetch_market(dataset, target_date=target_date, symbols=symbols)
        if table.dates != (target_date.isoformat(),):
            raise FinLabTargetNotReadyError(
                "FinLab dataset does not contain exactly one target date"
            )
        return table

    def fetch_security_types(self) -> dict[str, tuple[str, ...]]:
        """Symbols FinLab's own security data classifies as listed equities and ETFs."""
        return {
            "equity": tuple(self._security_table(FINLAB_COMPANY_DATASET)),
            "etf": tuple(self._security_table(FINLAB_ETF_NAV_DATASET)),
        }

    @durable_response("finlab_security_table", ("dataset",))
    def _security_table(self, dataset: str) -> tuple[str, ...]:
        if dataset not in {FINLAB_COMPANY_DATASET, FINLAB_ETF_NAV_DATASET}:
            raise FinLabConfigError("FinLab security dataset is not reviewed")
        from findb_fetcher.acquisition import Acquisition

        try:
            with (
                sdk_credential_scope(),
                Acquisition("finlab", credential=self._identity_credential) as operation,
            ):
                try:
                    if self._sdk is None:
                        from findb_fetcher.provider_process import supervised_call

                        symbols, observed, usage = supervised_call(
                            "finlab.security_table",
                            {"token": self.api_token, "dataset": dataset},
                            checkpoint=operation.dispatch_checkpoint,
                            timeout=FINLAB_GET_TIMEOUT_SECONDS,
                        )
                    else:
                        operation.dispatch_checkpoint()
                        getattr(self._sdk, "login")(self.api_token)
                        frame = getattr(self._sdk, "data").get(dataset)
                        symbols = security_symbols(dataset, frame)
                        observed, usage = _dataframe_response_bytes(frame), None
                except QuotaBlockedError:
                    raise
                except Exception as exc:
                    from findb_fetcher.provider_process import ProviderProcessError
                    from findb_fetcher.provider_worker import failure_code

                    code = exc.code if isinstance(exc, ProviderProcessError) else failure_code(exc)
                    _log_sdk_failure(dataset, code)
                    raise FinLabOperationalError(
                        "FinLab SDK dataset retrieval failed", code
                    ) from None
                if usage is not None:
                    _record_usage(operation, dataset, usage)
            if self.on_response_bytes is not None and observed is not None:
                self.on_response_bytes(observed)
        except QuotaBlockedError as exc:
            if exc.quota_wait and not exc.dispatched:
                raise
            raise FinLabOperationalError("FinLab acquisition failed", "account_quota") from None
        except FinLabSdkError:
            raise
        except Exception:
            raise FinLabOperationalError("FinLab acquisition failed", "acquisition") from None
        if not symbols or any(
            not isinstance(symbol, str) or _SYMBOL.fullmatch(symbol) is None for symbol in symbols
        ):
            raise FinLabSdkError("FinLab security dataset failed validation")
        return tuple(sorted(set(symbols)))

    def fetch_catalogue(self, *, symbols: Sequence[str]) -> FinLabDatasetTable:
        """Observe column presence, without claiming any trading-date data exists."""
        return self._fetch("price:收盤價", target_date=None, symbols=symbols)

    @durable_response(
        "finlab_dataset",
        ("dataset", "target_date", "symbols"),
        target_valid=lambda table, args: (
            args["target_date"] is None or table.dates == (args["target_date"].isoformat(),)
        ),
    )
    def _fetch(
        self, dataset: str, *, target_date: date | None, symbols: Sequence[str]
    ) -> FinLabDatasetTable:
        return self._get(dataset, target_date=target_date, symbols=symbols, unlisted=False)

    # A separate journal name keeps every existing reviewed-only replay key unchanged.
    @durable_response(
        "finlab_market_dataset",
        ("dataset", "target_date", "symbols"),
        target_valid=lambda table, args: table.dates == (args["target_date"].isoformat(),),
    )
    def _fetch_market(
        self, dataset: str, *, target_date: date, symbols: Sequence[str]
    ) -> FinLabDatasetTable:
        return self._get(dataset, target_date=target_date, symbols=symbols, unlisted=True)

    def _get(
        self,
        dataset: str,
        *,
        target_date: date | None,
        symbols: Sequence[str],
        unlisted: bool,
    ) -> FinLabDatasetTable:
        if not isinstance(dataset, str) or not dataset.strip():
            raise FinLabConfigError("FinLab dataset name must be a non-empty string")
        reviewed_symbols = tuple(symbols)
        if (
            not reviewed_symbols
            or len(set(reviewed_symbols)) != len(reviewed_symbols)
            or any(
                not isinstance(symbol, str) or _SYMBOL.fullmatch(symbol) is None
                for symbol in reviewed_symbols
            )
        ):
            raise FinLabConfigError("FinLab reviewed symbols are invalid")
        sdk = self._sdk
        if sdk is None:
            try:
                sdk = importlib.import_module("finlab")
            except ImportError as exc:
                raise FinLabOperationalError("FinLab SDK is not installed") from exc
        login = getattr(sdk, "login", None)
        data = getattr(sdk, "data", None)
        if data is None:
            try:
                data = importlib.import_module("finlab.data")
            except ImportError:
                data = None
        get = getattr(data, "get", None)
        if not callable(login) or not callable(get):
            raise FinLabOperationalError(
                "FinLab SDK does not expose the required headless data API"
            )
        from findb_fetcher.acquisition import Acquisition

        account = self.on_response_bytes is not None
        try:
            with sdk_credential_scope():
                storages = _file_storages(data, get)
                _disable_frame_cache(storages)
                try:
                    # Operational failures must not become catalogue mapping gaps.
                    with Acquisition("finlab", credential=self._identity_credential) as operation:
                        try:
                            if self._sdk is None:
                                from findb_fetcher.provider_process import supervised_call

                                frame, observed, usage = supervised_call(
                                    "finlab.get",
                                    {
                                        "token": self.api_token,
                                        "dataset": dataset.strip(),
                                        "symbols": reviewed_symbols,
                                        "account": account,
                                        "unlisted": unlisted,
                                        # Unlisted rows are cut at the target date,
                                        # so an old backfilled date keeps its own rows.
                                        "target_date": target_date.isoformat()
                                        if target_date is not None
                                        else None,
                                    },
                                    checkpoint=operation.dispatch_checkpoint,
                                    timeout=FINLAB_GET_TIMEOUT_SECONDS,
                                )
                            else:
                                # The pinned login(token) only installs the token locally;
                                # one grant covers it and the dataset get I/O.
                                operation.dispatch_checkpoint()
                                login(self.api_token)
                                frame = get(dataset.strip())
                                observed = usage = None
                        except QuotaBlockedError:
                            # __exit__ records whether get already dispatched;
                            # only the outer boundary may classify a quota wait.
                            raise
                        except Exception as exc:
                            from findb_fetcher.provider_process import ProviderProcessError
                            from findb_fetcher.provider_worker import failure_code

                            code = (
                                exc.code
                                if isinstance(exc, ProviderProcessError)
                                else failure_code(exc)
                            )
                            _log_sdk_failure(dataset.strip(), code)
                            raise FinLabOperationalError(
                                "FinLab SDK dataset retrieval failed", code
                            ) from None
                        if usage is not None:
                            _record_usage(operation, dataset.strip(), usage)
                        # Still under the account lock the get ran in (see _published_at).
                        published = (
                            _published_at(data, get, dataset.strip())
                            if target_date is not None
                            else None
                        )
                    if account:
                        try:
                            if observed is None:
                                observed = _dataframe_response_bytes(frame)
                            if self.on_response_bytes is not None:
                                self.on_response_bytes(observed)
                        except Exception:
                            raise FinLabOperationalError(
                                "FinLab response accounting failed"
                            ) from None
                    try:
                        if target_date is None:
                            return _catalogue_from_dataframe(
                                frame, reviewed_symbols=reviewed_symbols
                            )
                        table = _table_from_dataframe(
                            frame,
                            target_date=target_date,
                            reviewed_symbols=reviewed_symbols,
                            allow_missing_symbols=self.allow_missing_symbols,
                            carry_previous=dataset.strip() == FINLAB_FIELD_DATASETS["close"],
                        )
                        if unlisted and table.dates == (target_date.isoformat(),):
                            table = _with_unlisted(
                                frame,
                                table,
                                target_date=target_date,
                                carry_previous=dataset.strip() == FINLAB_FIELD_DATASETS["close"],
                            )
                        if table.dates != (target_date.isoformat(),):
                            _log_target_not_ready(dataset.strip(), target_date, table)
                        else:
                            _require_final(
                                dataset.strip(),
                                target_date,
                                published,
                                datetime.now(timezone.utc),
                            )
                            prior = _prior_row(
                                frame,
                                target_date=target_date,
                                symbols=table.symbols[: len(table.symbols) - len(table.unlisted)],
                            )
                            if prior is not None:
                                self.prior_rows[dataset.strip()] = prior
                        return table
                    except FinLabSdkError as exc:
                        raise type(exc)(str(exc)) from None
                    except Exception:
                        raise FinLabSdkError(
                            "FinLab SDK dataset result failed validation"
                        ) from None
                finally:
                    # get() can replace its storage while the package re-export
                    # still retains the old instance. Release both under the lock.
                    _disable_frame_cache((*storages, *_file_storages(data, get)))
        except QuotaBlockedError as exc:
            if exc.quota_wait and not exc.dispatched:
                raise
            raise FinLabOperationalError("FinLab acquisition failed", "account_quota") from None
        except FinLabSdkError:
            raise
        except Exception:
            # Never expose provider/credential context, including scope failures.
            raise FinLabOperationalError("FinLab acquisition failed", "acquisition") from None

    def record_usage(self, dataset: str) -> dict[str, float] | None:
        """Record the account's daily usage under ``dataset``, without downloading a table.

        Paths that fetch no table (intraday partitions) call this once per round.
        Returns the usage read (``used_mb``, ``limit_mb``), or ``None`` when it could
        not be read. It never raises: a failed read is one bounded log line, not a
        failed round.
        A round that ends because its control stopped is denied the read; that denial
        crosses ``except Exception`` by design, so it is caught here by name.
        """
        from findb_fetcher.acquisition import Acquisition
        from findb_fetcher.provider_process import ProviderProcessError, supervised_call
        from findb_fetcher.provider_worker import failure_code

        try:
            with (
                sdk_credential_scope(),
                Acquisition("finlab", credential=self._identity_credential) as operation,
            ):
                usage = supervised_call(
                    "finlab.usage",
                    {"token": self.api_token},
                    checkpoint=operation.dispatch_checkpoint,
                    timeout=FINLAB_USAGE_TIMEOUT_SECONDS,
                )
                if usage is None:
                    raise FinLabNativeError("bad_response")
                _record_usage(operation, dataset, usage)
                observed = {
                    "used_mb": float(usage["used_mb"]),
                    "limit_mb": float(usage["limit_mb"]),
                }
        except ProviderWorkAcquisitionStopped:
            code = "acquisition_stopped"
        except Exception as exc:
            code = (
                exc.code
                if isinstance(exc, ProviderProcessError)
                else "account_quota"
                if isinstance(exc, QuotaBlockedError)
                else failure_code(exc)
            )
        else:
            return observed
        print(
            json.dumps(
                {"finlab_quota_unavailable": {"dataset": dataset, "code": code}},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            flush=True,
        )
        return None


def native_usage(payload: dict[str, Any], authorize: Callable[[], None]) -> dict[str, float] | None:
    """Worker-side read of the account's daily usage; no table is downloaded.

    The metadata request names a copy dated now, so FinLab returns no download
    URL, only the usage it reports with every reply. Staging read it six times
    back to back on 2026-11-18 and the usage did not move.
    """
    from collections import OrderedDict

    sdk = importlib.import_module("finlab")
    data = importlib.import_module("finlab.data")
    utils: Any = importlib.import_module("finlab.utils")
    utils.check_version = lambda: None
    seams = _sdk_seams(sdk, data)
    usage = _observe_api_usage(seams.metadata)
    authorize()
    _select_api_token(sdk, payload["token"])
    try:
        seams.metadata.fetch_metadata_batch(
            OrderedDict([(FINLAB_USAGE_PROBE_DATASET, datetime.now(timezone.utc))])
        )
    except seams.quota_error:
        raise FinLabNativeError("quota") from None
    except seams.auth_error:
        raise FinLabNativeError("auth") from None
    return usage or None


def security_symbols(dataset: str, frame: Any) -> tuple[str, ...]:
    """The listed equities or ETFs one reviewed FinLab security dataset names."""
    try:
        if dataset == FINLAB_ETF_NAV_DATASET:
            return tuple(str(column).strip() for column in frame.columns)
        rows = zip(frame["stock_id"], frame["市場別"], frame["產業類別"], strict=True)
        return tuple(
            str(symbol).strip()
            for symbol, market, industry in rows
            if str(market).strip() in FINLAB_LISTED_MARKETS
            and str(industry).strip() != FINLAB_DEPOSITARY_RECEIPT_INDUSTRY
        )
    except Exception:
        raise FinLabSdkError("FinLab security dataset cannot be read") from None


def native_security_table(
    payload: dict[str, Any], authorize: Callable[[], None]
) -> tuple[tuple[str, ...], int, dict[str, float] | None]:
    """Worker-side get of one reviewed security dataset, reduced to its symbols."""
    if payload["dataset"] not in {FINLAB_COMPANY_DATASET, FINLAB_ETF_NAV_DATASET}:
        raise FinLabNativeError("bad_response")
    sdk = importlib.import_module("finlab")
    data = importlib.import_module("finlab.data")
    utils: Any = importlib.import_module("finlab.utils")
    utils.check_version = lambda: None
    seams = _sdk_seams(sdk, data)
    _disable_frame_cache(_file_storages(data, data.get))
    usage = _observe_api_usage(seams.metadata)
    authorize()
    _select_api_token(sdk, payload["token"])
    try:
        with seams.download_usage() as receipts:
            frame = data.get(payload["dataset"])
    except seams.quota_error:
        raise FinLabNativeError("quota") from None
    except seams.auth_error:
        raise FinLabNativeError("auth") from None
    billed = _billed_bytes(receipts)
    if usage and billed is not None:
        usage["billed_bytes"] = billed
    return (
        security_symbols(payload["dataset"], frame),
        _dataframe_response_bytes(frame),
        usage or None,
    )


def native_get(
    payload: dict[str, Any], authorize: Callable[[], None]
) -> tuple[object, int | None, dict[str, float] | None]:
    """Worker-side pinned SDK dataset get with one fresh grant before native I/O.

    Returns the frame narrowed to reviewed columns, the complete frame's
    response bytes when the parent accounts usage, and the account's daily
    quota usage when the FinLab API reported it. The full table never crosses
    the pipe, so the parent does not hold a second copy of it.
    """
    # Arrow's default allocator keeps freed memory. Merging a daily update into a
    # full table then peaks about 200 MB higher; it must be chosen before the
    # SDK imports Arrow.
    os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")
    sdk = importlib.import_module("finlab")
    data = importlib.import_module("finlab.data")
    # check_version() asks PyPI for the newest release on a fresh machine cache;
    # the SDK version is pinned, so the check never informs acquisition.
    utils: Any = importlib.import_module("finlab.utils")
    utils.check_version = lambda: None
    seams = _sdk_seams(sdk, data)
    get = data.get
    _disable_frame_cache(_file_storages(data, get))
    usage = _observe_api_usage(seams.metadata)
    authorize()
    _select_api_token(sdk, payload["token"])
    try:
        with seams.download_usage() as receipts:
            frame = get(payload["dataset"])
    except seams.quota_error:
        raise FinLabNativeError("quota") from None
    except seams.auth_error:
        raise FinLabNativeError("auth") from None
    billed = _billed_bytes(receipts)
    if usage and billed is not None:
        usage["billed_bytes"] = billed
    observed = _dataframe_response_bytes(frame) if payload["account"] else None
    return (
        _reviewed_columns(
            frame,
            payload["symbols"],
            unlisted=bool(payload.get("unlisted")),
            until=payload.get("target_date"),
        ),
        observed,
        usage or None,
    )


@dataclass(frozen=True, slots=True)
class _SdkSeams:
    """The pinned SDK's own names this worker relies on, resolved once."""

    metadata: Any
    download_usage: Callable[[], Any]
    quota_error: type[BaseException]
    auth_error: type[BaseException]


def _sdk_seams(sdk: object, data: object) -> _SdkSeams:
    """Fail closed when the installed SDK is not shaped like the reviewed release.

    Without these names an auth answer would open the SDK's browser login, a
    quota answer would look like any other failure, and usage would silently
    stop being recorded.
    """
    try:
        metadata = importlib.import_module("finlab.data.get")
        exceptions = importlib.import_module("finlab.exceptions")
    except ImportError:
        raise FinLabNativeError("sdk_contract") from None
    download_usage = getattr(data, "download_usage", None)
    quota_error = getattr(exceptions, "QuotaExceededError", None)
    auth_error = getattr(exceptions, "AuthError", None)
    if not (
        callable(getattr(sdk, "login", None))
        and callable(getattr(sdk, "get_token", None))
        and callable(getattr(metadata, "fetch_metadata_batch", None))
        and callable(download_usage)
        and isinstance(quota_error, type)
        and issubclass(quota_error, BaseException)
        and isinstance(auth_error, type)
        and issubclass(auth_error, BaseException)
    ):
        raise FinLabNativeError("sdk_contract")
    return _SdkSeams(metadata, download_usage, quota_error, auth_error)


def verify_sdk_contract() -> None:
    """Offline check that the installed SDK is the reviewed release and shape."""
    import importlib.metadata

    if importlib.metadata.version("finlab") != FINLAB_SDK_VERSION:
        raise FinLabSdkError("FinLab SDK version is unsupported")
    try:
        _sdk_seams(importlib.import_module("finlab"), importlib.import_module("finlab.data"))
    except FinLabNativeError:
        raise FinLabSdkError("FinLab SDK does not expose the reviewed data API") from None
    from findb_fetcher.providers.finlab_intraday import verify_intraday_contract

    verify_intraday_contract()
    from findb_fetcher.providers.finlab_panel import verify_panel_contract

    verify_panel_contract()


def _refused_login(*args: object, **kwargs: object) -> None:
    raise FinLabNativeError("auth")


def _select_api_token(sdk: Any, token: str) -> None:
    """Select the API token locally and leave the SDK no other way to log in.

    The pinned SDK answers an auth error, or a missing token, by starting its
    browser login. It also prefers a saved browser session over the API token;
    the accounted identity would then not be the one that downloads.

    A reused worker (FinLab intraday) selects it again for every call: login is
    already refused there, so only the selected token is checked.
    """
    if getattr(sdk, "login", None) is not _refused_login:
        sdk.login(token)
    sdk.login = _refused_login
    if sdk.get_token() != (effective_token(token), "api_token"):
        raise FinLabNativeError("auth")


def _observe_api_usage(metadata: Any) -> dict[str, float]:
    """Capture the daily quota usage the FinLab API reports with a table request.

    Every metadata reply carries ``quota`` and ``limit_size`` (both in MB); the dict
    returned here is filled when a request reaches the API, and stays empty when
    the SDK serves the table from its local cache without asking.
    """
    usage: dict[str, float] = {}
    fetch = metadata.fetch_metadata_batch

    def observed(*args: Any, **kwargs: Any) -> Any:
        results = fetch(*args, **kwargs)
        # One reply repeats the account's usage on every item; the highest is
        # the usage after the whole request, and a later reply replaces it.
        latest: tuple[float, float] | None = None
        for result in results.values() if isinstance(results, Mapping) else ():
            reported = [getattr(result, "quota", None), getattr(result, "limit_size", None)]
            megabytes = [
                float(value)
                for value in reported
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and value >= 0
            ]
            if len(megabytes) == 2 and (latest is None or megabytes[0] > latest[0]):
                latest = (megabytes[0], megabytes[1])
        if latest is not None:
            usage.update(used_mb=latest[0], limit_mb=latest[1])
        return results

    metadata.fetch_metadata_batch = observed
    return usage


def _billed_bytes(receipts: object) -> int | None:
    """Bytes the API says it charged for this get; ``None`` when it did not say."""
    billed = [
        row.get("billed_bytes")
        for row in (receipts if isinstance(receipts, list) else ())
        if isinstance(row, dict)
    ]
    counted = [value for value in billed if isinstance(value, int) and not isinstance(value, bool)]
    return sum(counted) if counted and all(value >= 0 for value in counted) else None


def _record_usage(operation: Any, dataset: str, usage: Mapping[str, float]) -> None:
    """Keep the account's reported daily usage in the governor ledger and the log."""
    megabyte = 1024 * 1024
    used, limit = int(usage["used_mb"] * megabyte), int(usage["limit_mb"] * megabyte)
    try:
        operation.usage(
            {
                "observed_at": time.time(),
                "bytes": used,
                "limit_bytes": limit,
                "remaining_bytes": max(0, limit - used),
            }
        )
    except sqlite3.Error:
        # The sample is informational; a ledger hiccup never fails the fetch it rode on.
        pass
    line: dict[str, object] = {
        "dataset": dataset,
        "used_mb": round(usage["used_mb"], 1),
        "limit_mb": round(usage["limit_mb"], 1),
    }
    if "billed_bytes" in usage:
        line["billed_bytes"] = int(usage["billed_bytes"])
    print(
        json.dumps(
            {"finlab_quota": line},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        flush=True,
    )


def _reviewed_columns(
    frame: Any, symbols: Sequence[str], *, unlisted: bool = False, until: str | None = None
) -> object:
    """The reviewed columns whole, plus (``unlisted``) the other columns' recent rows.

    The recent rows end at ``until`` (the target date) when given, so a backfill of
    an old date reads that date and the closes just before it, not today's.
    """
    try:
        _frame_axes(frame)
        keep = frame.columns.isin(symbols)
    except Exception:
        # Not a valid pandas frame: return it whole so the parent raises the
        # same typed validation failure as the in-process path.
        return frame
    if not unlisted:
        return frame.loc[:, keep]
    import pandas

    recent = frame
    if until is not None:
        recent = frame.loc[pandas.to_datetime(frame.index) <= pandas.Timestamp(until)]
    # Earlier rows of an unlisted column are left empty; only a recent close is carried.
    return pandas.concat(
        [frame.loc[:, keep], recent.iloc[-UNLISTED_HISTORY_ROWS:].loc[:, ~keep]], axis=1
    )


def _with_unlisted(
    frame: object, table: FinLabDatasetTable, *, target_date: date, carry_previous: bool
) -> FinLabDatasetTable:
    """Append the frame's other symbol columns, read exactly as reviewed ones are."""
    _, _, columns = _frame_axes(frame)
    reviewed = set(table.symbols)
    extras = tuple(
        sorted(
            {
                str(column)
                for column in columns
                if str(column) not in reviewed and _SYMBOL.fullmatch(str(column))
            }
        )
    )
    if not extras:
        return table
    served = _table_from_dataframe(
        frame,
        target_date=target_date,
        reviewed_symbols=extras,
        carry_previous=carry_previous,
    )
    return FinLabDatasetTable(
        dates=table.dates,
        symbols=(*table.symbols, *served.symbols),
        values=((*table.values[0], *served.values[0]),),
        previous=(*table.previous, *served.previous),
        unlisted=served.symbols,
    )


def _file_storages(data: object, get: object) -> tuple[Any, ...]:
    """Resolve only the pinned SDK's concrete disk-backed storage instances."""
    storage_type = getattr(data, "FileStorage", None)
    if not isinstance(storage_type, type):
        return ()
    namespace = getattr(get, "__globals__", {})
    actual = namespace.get("_storage") if isinstance(namespace, dict) else None
    candidates = (getattr(data, "_storage", None), actual)
    return tuple(storage for storage in candidates if type(storage) is storage_type)


def _disable_frame_cache(storages: tuple[Any, ...]) -> None:
    for storage in storages:
        cache = getattr(storage, "_cache", None)
        if type(cache) is dict:
            # Native FileStorage still reads/writes its existing cache files.
            # Do not call clear(): it deletes disk data. CacheStorage must retain
            # its memory-only data to avoid additional upstream downloads.
            storage.use_cache = False
            cache.clear()


@dataclass(frozen=True, slots=True)
class FinLabSymbol:
    """A reviewed source-to-canonical symbol mapping; never inferred at runtime."""

    source_symbol: str
    canonical_symbol: str

    @property
    def symbol(self) -> str:
        """Generic-universe spelling for the provider symbol."""

        return self.source_symbol


@dataclass(frozen=True, slots=True)
class FinLabDatasetConfig:
    """Explicit reviewed scope for one asset class and one daily OHLCV feed."""

    dataset_key: str
    market: str
    asset_class: str
    currency: str | None
    field_datasets: Mapping[str, str]
    symbols: tuple[FinLabSymbol, ...]
    production_scope: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "field_datasets", MappingProxyType(dict(self.field_datasets)))
        object.__setattr__(self, "symbols", tuple(self.symbols))
        if _IDENTIFIER.fullmatch(self.dataset_key) is None:
            raise FinLabConfigError("dataset_key must be a lowercase identifier")
        if self.market != "TW":
            raise FinLabConfigError("FinLab v1 mapping supports only market TW")
        if self.asset_class != "equity" and not (
            self.production_scope and self.asset_class == "etf"
        ):
            raise FinLabConfigError("FinLab staging feed supports only asset_class equity")
        if self.dataset_key != {"equity": "tw_equity_eod", "etf": "tw_etf_eod"}[self.asset_class]:
            raise FinLabConfigError("asset_class must match its fixed FinLab Source dataset key")
        if self.currency not in {None, "TWD"}:
            raise FinLabConfigError("currency must be TWD or null")
        if dict(self.field_datasets) != dict(FINLAB_FIELD_DATASETS):
            raise FinLabConfigError("field_datasets must match the reviewed FinLab OHLCV datasets")
        if not self.symbols:
            raise FinLabConfigError("reviewed FinLab symbol scope must not be empty")
        source_symbols: set[str] = set()
        canonical_symbols: set[str] = set()
        for symbol in self.symbols:
            if _SYMBOL.fullmatch(symbol.source_symbol) is None:
                raise FinLabConfigError("reviewed source symbol is invalid")
            if _SYMBOL.fullmatch(symbol.canonical_symbol) is None:
                raise FinLabConfigError("reviewed canonical symbol is invalid")
            if (
                symbol.source_symbol in source_symbols
                or symbol.canonical_symbol in canonical_symbols
            ):
                raise FinLabConfigError("reviewed symbol mapping contains duplicates")
            source_symbols.add(symbol.source_symbol)
            canonical_symbols.add(symbol.canonical_symbol)


@dataclass(frozen=True, slots=True)
class FinLabDatasetBundle:
    """Canonical, content-addressed representation of a provider dataset snapshot."""

    config: FinLabDatasetConfig
    target_date: date
    field_values: Mapping[str, Mapping[str, str]]
    raw_bytes: bytes
    sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.config, FinLabDatasetConfig):
            raise FinLabPayloadError("bundle config is invalid")
        if not isinstance(self.target_date, date) or isinstance(self.target_date, datetime):
            raise FinLabPayloadError("bundle target date is invalid")
        if not isinstance(self.raw_bytes, bytes):
            raise FinLabPayloadError("bundle raw bytes are invalid")
        frozen_fields = MappingProxyType(
            {field: MappingProxyType(dict(values)) for field, values in self.field_values.items()}
        )
        object.__setattr__(self, "field_values", frozen_fields)
        expected_bytes = _bundle_bytes(
            config=self.config,
            target_date=self.target_date,
            field_values=frozen_fields,
        )
        expected_sha256 = hashlib.sha256(expected_bytes).hexdigest()
        if self.raw_bytes != expected_bytes or self.sha256 != expected_sha256:
            raise FinLabPayloadError("bundle bytes, checksum, config, and fields must agree")


def fetch_finlab_dataset_bundle(
    gateway: FinLabDatasetGateway,
    *,
    config: FinLabDatasetConfig,
    target_date: date,
) -> FinLabDatasetBundle:
    """Fetch the configured datasets through an injected gateway and canonicalize them."""
    reviewed_symbols = tuple(symbol.source_symbol for symbol in config.symbols)
    tables = {
        field: gateway.fetch_dataset(
            dataset,
            target_date=target_date,
            symbols=reviewed_symbols,
        )
        for field, dataset in config.field_datasets.items()
    }
    return build_finlab_dataset_bundle(config=config, target_date=target_date, tables=tables)


def build_finlab_dataset_bundle(
    *,
    config: FinLabDatasetConfig,
    target_date: date,
    tables: Mapping[str, FinLabDatasetTable],
) -> FinLabDatasetBundle:
    """Validate table grids and serialize a deterministic ``finlab_dataset_bundle.v1``."""
    if set(tables) != set(_REQUIRED_FIELDS):
        raise FinLabPayloadError("FinLab tables must contain exactly OHLCV")
    expected_symbols = tuple(symbol.source_symbol for symbol in config.symbols)
    normalized: dict[str, dict[str, str]] = {}
    expected_grid: tuple[tuple[str, ...], tuple[str, ...]] | None = None
    for field in _REQUIRED_FIELDS:
        table = tables[field]
        dates, symbols, values = _validate_table(table, field=field, target_date=target_date)
        grid = (dates, symbols)
        if expected_grid is None:
            expected_grid = grid
        elif grid != expected_grid:
            raise FinLabPayloadError("FinLab logical field grids do not match")
        if set(symbols) != set(expected_symbols):
            raise FinLabPayloadError("FinLab table symbols do not match reviewed scope")
        row = values[0]
        normalized[field] = {
            source_symbol: _numeric_text(row[symbols.index(source_symbol)], field=field)
            for source_symbol in sorted(expected_symbols)
        }

    _validate_ohlcv(normalized, expected_symbols)
    raw_bytes = _bundle_bytes(config=config, target_date=target_date, field_values=normalized)
    return FinLabDatasetBundle(
        config=config,
        target_date=target_date,
        field_values=normalized,
        raw_bytes=raw_bytes,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def build_market_eod_request(
    bundle: FinLabDatasetBundle,
    *,
    fetched_at: datetime,
    delivery: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Map only the reviewed bundle scope to a provider-neutral ingress request."""
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise FinLabPayloadError("fetched_at must be timezone-aware")
    rows: list[dict[str, Any]] = []
    for symbol in sorted(bundle.config.symbols, key=lambda item: item.canonical_symbol):
        row: dict[str, Any] = {
            "symbol": symbol.canonical_symbol,
            "source_symbol": symbol.source_symbol,
            "trade_date": bundle.target_date.isoformat(),
            "currency": bundle.config.currency,
            "open": bundle.field_values["open"][symbol.source_symbol],
            "high": bundle.field_values["high"][symbol.source_symbol],
            "low": bundle.field_values["low"][symbol.source_symbol],
            "close": bundle.field_values["close"][symbol.source_symbol],
            "volume": _integer_value(bundle.field_values["volume"][symbol.source_symbol]),
        }
        rows.append(row)
    from findb_fetcher.provider_work import scoped_identity

    identity = hashlib.sha256(scoped_identity(bundle.raw_bytes)).hexdigest()
    request: dict[str, Any] = {
        "dataset_key": bundle.config.dataset_key,
        "schema_id": "market_eod",
        "schema_version": 1,
        "source": FINLAB_SOURCE,
        "request_key": f"finlab:{bundle.config.dataset_key}:{identity[:32]}",
        "idempotency_key": f"finlab:{identity}",
        "fetched_at": fetched_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "payload": {
            "batch": {
                "data_date": bundle.target_date.isoformat(),
                # The reviewed FinLab bundle is a complete snapshot of its
                # governed two-symbol universe.  It must never be interpreted
                # as a partial/incremental update by Source normalization.
                "delivery_mode": "full_snapshot",
                "declared_record_count": len(rows),
            },
            "data": rows,
        },
    }
    if delivery is not None:
        request["delivery"] = dict(delivery)
    encoded = json.dumps(
        request,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) >= _MAX_SOURCE_REQUEST_BYTES:
        raise FinLabPayloadError("FinLab Source request must be smaller than 1 MiB")
    return request


def prepare_market_eod_delivery(
    bundle: FinLabDatasetBundle,
    *,
    fetched_at: datetime,
    raw_store: RawPayloadStore,
    delivery: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist raw bytes before preparing a request; the returned state has raw provenance."""
    raw_object = raw_store.persist(
        bundle.raw_bytes,
        dataset_key=bundle.config.dataset_key,
        source_symbol="dataset_bundle",
        provider=FINLAB_SOURCE,
    )
    if raw_object.sha256 != bundle.sha256 or raw_object.size_bytes != len(bundle.raw_bytes):
        raise FinLabPayloadError("persisted FinLab raw object does not match the bundle")
    request = build_market_eod_request(bundle, fetched_at=fetched_at, delivery=delivery)
    attach_raw_object(request, raw_object)
    return request


def _validate_table(
    table: FinLabDatasetTable,
    *,
    field: str,
    target_date: date,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[object, ...], ...]]:
    if not isinstance(table, FinLabDatasetTable):
        raise FinLabPayloadError(f"{field} table has an unsupported representation")
    if not table.dates or len(table.dates) != len(table.values):
        raise FinLabPayloadError(f"{field} table date grid is invalid")
    if len(set(table.dates)) != len(table.dates):
        raise FinLabPayloadError(f"{field} table has duplicate dates")
    if target_date.isoformat() not in table.dates:
        raise FinLabTargetNotReadyError(f"{field} table does not match target date")
    if tuple(table.dates) != (target_date.isoformat(),):
        raise FinLabPayloadError(f"{field} table does not match target date")
    if not table.symbols or len(set(table.symbols)) != len(table.symbols):
        raise FinLabPayloadError(f"{field} table symbol grid is invalid")
    if any(_SYMBOL.fullmatch(symbol) is None for symbol in table.symbols):
        raise FinLabPayloadError(f"{field} table contains an invalid symbol")
    if any(len(row) != len(table.symbols) for row in table.values):
        raise FinLabPayloadError(f"{field} table value grid is inconsistent")
    return table.dates, table.symbols, table.values


def _dataframe_response_bytes(frame: Any) -> int:
    """Count the complete columns JSON without retaining its full string/bytes copies."""
    if not frame.columns.is_unique or not frame.index.is_unique:
        raise FinLabSdkError("FinLab dataset axes must be unique")
    size = 2  # One outer object, including the zero-column case.
    for start in range(0, len(frame.columns), _FRAME_JSON_COLUMN_BATCH):
        fragment = frame.iloc[:, start : start + _FRAME_JSON_COLUMN_BATCH].to_json().encode("utf-8")
        if not fragment.startswith(b"{") or not fragment.endswith(b"}"):
            raise FinLabSdkError("FinLab dataset JSON representation is invalid")
        # Each default orient=columns slice owns complete column values. Replace
        # its outer braces with a comma between slices, preserving the exact size.
        size += len(fragment) - 2 + int(start > 0)
        del fragment
    return size


def _frame_axes(frame: object) -> tuple[tuple[object, ...], tuple[date, ...], tuple[str, ...]]:
    index = getattr(frame, "index", None)
    columns = getattr(frame, "columns", None)
    if index is None or columns is None:
        raise FinLabSdkError("FinLab dataset result is not a DataFrame")
    try:
        index_values = tuple(index)
        column_values = tuple(columns)
    except TypeError as exc:
        raise FinLabSdkError("FinLab dataset axes are not iterable") from exc
    dates = tuple(_frame_index_date(value) for value in index_values)
    if len(set(dates)) != len(dates):
        raise FinLabSdkError("FinLab dataset has duplicate date index values")
    if any(not isinstance(value, str) for value in column_values):
        raise FinLabSdkError("FinLab dataset has non-string symbol columns")
    if len(set(column_values)) != len(column_values):
        raise FinLabSdkError("FinLab dataset has duplicate symbol columns")
    return index_values, dates, column_values


def _catalogue_from_dataframe(
    frame: object, *, reviewed_symbols: tuple[str, ...]
) -> FinLabDatasetTable:
    _, _, columns = _frame_axes(frame)
    present = set(columns)
    return FinLabDatasetTable(
        (), tuple(symbol for symbol in reviewed_symbols if symbol in present), ()
    )


def _column_reader(
    frame: Any, index_values: tuple[object, ...], symbol: str
) -> Callable[[int], object]:
    """Read one column's cells by row position.

    A symbol empty on the target date can be empty over the table's whole history
    (an unlisted column is padded with empty rows), so the search for its last close
    reads thousands of cells. One label lookup per cell took about three minutes a
    date; the column is taken once instead.
    """
    if hasattr(frame, "iloc"):
        column = frame[symbol].to_numpy()
        return lambda position: column[position]
    return lambda position: frame.loc[index_values[position], symbol]


def _table_from_dataframe(
    frame: object,
    *,
    target_date: date,
    reviewed_symbols: tuple[str, ...],
    allow_missing_symbols: bool = False,
    carry_previous: bool = False,
) -> FinLabDatasetTable:
    """Narrow a pandas-like FinLab frame to exactly one validated date row.

    With ``allow_missing_symbols`` the table keeps only reviewed symbols present
    as columns, so a symbol FinLab does not serve yet stays a per-member gap.
    With ``carry_previous`` each symbol whose target value is empty also carries
    its latest earlier observed value, the only history that leaves the frame.
    """
    index_values, dates, column_values = _frame_axes(frame)
    loc = getattr(frame, "loc", None)
    if loc is None:
        raise FinLabSdkError("FinLab dataset result is not a DataFrame")
    missing_symbols = set(reviewed_symbols).difference(column_values)
    if missing_symbols and allow_missing_symbols:
        reviewed_symbols = tuple(
            symbol for symbol in reviewed_symbols if symbol not in missing_symbols
        )
        if not reviewed_symbols:
            raise FinLabSdkError("FinLab dataset serves none of the reviewed symbols")
    elif missing_symbols:
        raise FinLabSdkError("FinLab dataset is missing reviewed symbols")
    matching = [position for position, value in enumerate(dates) if value == target_date]
    if len(matching) != 1:
        from findb_fetcher.provider_work import active

        if active() is None:
            raise FinLabTargetNotReadyError(
                "FinLab dataset does not contain exactly one target date"
            )
        # Negative evidence, not replay authority, and bounded: the latest dates the
        # table serves and how many reviewed symbols each has a value for. Cell values
        # of a full history table never leave the frame.
        tail = sorted((value, position) for position, value in enumerate(dates))[
            -_NOT_READY_TAIL_DATES:
        ]
        try:
            observed = tuple(
                sum(
                    not unobserved(loc[index_values[position], symbol])
                    for symbol in reviewed_symbols
                )
                for _, position in tail
            )
        except Exception:
            raise FinLabSdkError("FinLab dataset observation cannot be read") from None
        return FinLabDatasetTable(
            dates=tuple(value.isoformat() for value, _ in tail),
            symbols=(),
            values=(),
            observed=observed,
        )
    try:
        row = tuple(loc[index_values[matching[0]], symbol] for symbol in reviewed_symbols)
    except Exception as exc:
        raise FinLabSdkError("FinLab dataset target row cannot be read") from exc
    previous: list[tuple[str, str, object]] = []
    if carry_previous:
        # Latest first; the frame's own row order is never trusted.
        earlier = sorted(
            ((value, position) for position, value in enumerate(dates) if value < target_date),
            reverse=True,
        )
        try:
            for symbol, value in zip(reviewed_symbols, row, strict=True):
                if not unobserved(value):
                    continue
                cell = _column_reader(frame, index_values, symbol)
                for day, position in earlier:
                    close = cell(position)
                    if not unobserved(close):
                        previous.append((symbol, day.isoformat(), _snapshot_scalar(close)))
                        break
        except FinLabSdkError:
            raise
        except Exception as exc:
            raise FinLabSdkError("FinLab dataset earlier rows cannot be read") from exc
    return FinLabDatasetTable(
        dates=(target_date.isoformat(),),
        symbols=reviewed_symbols,
        values=(row,),
        previous=tuple(previous),
    )


def _prior_row(
    frame: object, *, target_date: date, symbols: tuple[str, ...]
) -> tuple[str, dict[str, object]] | None:
    """The latest date before the target and each symbol's value on it, or ``None``.

    Only an observation for comparison: a frame that cannot be read this way
    leaves the target table it already produced untouched.
    """
    try:
        index_values, dates, _ = _frame_axes(frame)
        earlier = [(value, position) for position, value in enumerate(dates) if value < target_date]
        if not earlier:
            return None
        day, position = max(earlier)
        loc = getattr(frame, "loc")
        return day.isoformat(), {
            symbol: _snapshot_scalar(loc[index_values[position], symbol]) for symbol in symbols
        }
    except Exception:
        return None


def _published_at(data: object, get: object, dataset: str) -> datetime | None:
    """The published revision of the cached table the get just read, or ``None``.

    The SDK dates its cache file at the revision it downloaded or confirmed. The
    worker shares this file system. The caller reads this inside the acquisition
    that ran the get, under the FinLab account lock: every FinLab consumer (each
    lane and the historical one) takes that lock before the SDK touches the shared
    cache, so none can replace the file between the get and this read. The host
    lock is per lane and does not exclude another lane's consumer.
    """
    for storage in _file_storages(data, get):
        try:
            published = storage.get_time_created(dataset)
        except Exception:
            continue
        if isinstance(published, datetime) and published.tzinfo is not None:
            return published
    return None


def finlab_final(target_date: date, published: datetime | None, now: datetime) -> str | None:
    """Whether a table published at ``published`` is final for ``target_date``.

    ``"published"`` once its revision is at or after the target date's 18:32 run,
    ``"fallback"`` when that run never published and the fallback time has passed,
    else ``None``: the table is not final yet.
    """
    final_after = datetime.combine(target_date, FINLAB_FINAL_AFTER, FINLAB_TIMEZONE)
    if published is not None and published >= final_after:
        return "published"
    fallback = datetime.combine(target_date, FINLAB_FINAL_FALLBACK, FINLAB_TIMEZONE)
    return "fallback" if now >= fallback else None


def _require_final(
    dataset: str, target_date: date, published: datetime | None, now: datetime
) -> None:
    """Refuse a table FinLab may still revise for the target date, as not ready."""
    final = finlab_final(target_date, published, now)
    if final == "published":
        return
    line = {
        "dataset": dataset,
        "target_date": target_date.isoformat(),
        "published_at": None if published is None else published.isoformat(),
    }
    kind = "finlab_final_publication_missing" if final else "finlab_target_not_final"
    print(
        json.dumps({kind: line}, ensure_ascii=False, separators=(",", ":")),
        flush=True,
    )
    if final is None:
        raise FinLabTargetNotReadyError("FinLab has not published the final table yet")


def _log_target_not_ready(dataset: str, target_date: date, table: FinLabDatasetTable) -> None:
    """One line per poll: what the table served instead of the target date."""
    print(
        json.dumps(
            {
                "finlab_target_not_ready": {
                    "dataset": dataset,
                    "target_date": target_date.isoformat(),
                    "latest": [list(pair) for pair in zip(table.dates, table.observed)],
                }
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        flush=True,
    )


def _log_sdk_failure(dataset: str, code: str) -> None:
    """One line per failed table fetch: which table, and the bounded failure class."""
    print(
        json.dumps(
            {"finlab_sdk_failure": {"dataset": dataset, "code": code}},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        flush=True,
    )


def _snapshot_scalar(value: object) -> object:
    """Serialize only table scalar types, never arbitrary object repr/str."""
    if value is None or type(value) in {bool, int, float, str}:
        return value
    if isinstance(value, Decimal):
        return str(value)
    # NumPy scalar values returned by pandas expose item(); do not invoke an
    # arbitrary SDK object's method or stringify it into durable evidence.
    if type(value).__module__ == "numpy":
        return _snapshot_scalar(value.item())  # type: ignore[attr-defined]
    raise FinLabSdkError("FinLab dataset observation contains an unsupported scalar")


def _frame_index_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    as_date = getattr(value, "date", None)
    if callable(as_date):
        candidate = as_date()
        if isinstance(candidate, date):
            return candidate
    raise FinLabSdkError("FinLab dataset index must contain date values")


def _bundle_bytes(
    *,
    config: FinLabDatasetConfig,
    target_date: date,
    field_values: Mapping[str, Mapping[str, str]],
) -> bytes:
    payload = {
        "bundle_schema": "finlab_dataset_bundle.v1",
        "dataset_key": config.dataset_key,
        "market": config.market,
        "asset_class": config.asset_class,
        "currency": config.currency,
        "target_date": target_date.isoformat(),
        "field_datasets": {
            field: config.field_datasets[field] for field in sorted(_REQUIRED_FIELDS)
        },
        "fields": {field: dict(field_values[field]) for field in sorted(_REQUIRED_FIELDS)},
        "symbols": [
            {"source_symbol": item.source_symbol, "canonical_symbol": item.canonical_symbol}
            for item in sorted(config.symbols, key=lambda item: item.source_symbol)
        ],
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _numeric_text(value: object, *, field: str) -> str:
    if isinstance(value, bool) or value is None:
        raise FinLabValueError("non_numeric", f"{field} contains a non-numeric value")
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise FinLabValueError("non_numeric", f"{field} contains a non-numeric value") from exc
    if not decimal.is_finite():
        raise FinLabValueError("non_finite", f"{field} must be finite and non-negative")
    if decimal < 0:
        raise FinLabValueError("negative", f"{field} must be finite and non-negative")
    return format(decimal, "f")


def _integer_value(value: str) -> int:
    decimal = Decimal(value)
    if decimal != decimal.to_integral_value():
        raise FinLabValueError("volume_not_integer", "volume must be an integer")
    return int(decimal)


def _validate_ohlcv(values: Mapping[str, Mapping[str, str]], symbols: Sequence[str]) -> None:
    for symbol in symbols:
        open_value = Decimal(values["open"][symbol])
        high_value = Decimal(values["high"][symbol])
        low_value = Decimal(values["low"][symbol])
        close_value = Decimal(values["close"][symbol])
        if high_value < max(open_value, low_value, close_value):
            raise FinLabValueError("ohlc_bounds", f"{symbol} high violates OHLC bounds")
        if low_value > min(open_value, high_value, close_value):
            raise FinLabValueError("ohlc_bounds", f"{symbol} low violates OHLC bounds")
        _integer_value(values["volume"][symbol])
