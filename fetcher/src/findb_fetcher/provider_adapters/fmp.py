"""FMP: one daily request per market index, and one whole-market file for US equities.

The index lists are fixed here: each dataset holds the indices that settle at
about the same time (``docs/dev/fmp-provider.md``). A universe refresh checks
them against FMP's own index list and publishes that list as the evidence.

US equities (``us_equity_fmp_eod``) are read from the date's end-of-day file, which
every member shares. Their list is the two Nasdaq Trader directories; FMP spells a
class share with a hyphen.
"""

from __future__ import annotations

import gzip
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from findb_fetcher.full_market_errors import (
    MemberUnavailableError,
    ReadinessBlockedError,
    retryable_http_status,
)
from findb_fetcher.full_market_universe import (
    NASDAQ_HALTS_URL,
    NASDAQ_URLS,
    nasdaq_effective_date,
    nasdaq_halt_evidence,
    parse_nasdaq,
)
from findb_fetcher.provider_adapters.base import (
    PASSTHROUGH,
    AcquisitionContext,
    AcquisitionResult,
    FailureKind,
    Phase,
    ProviderAdapter,
    ProviderFailure,
    SymbolChangeList,
    UniverseContext,
    UniverseSnapshot,
)
from findb_fetcher.providers.fmp import (
    FMP_INDEX_LIST_PATH,
    FMP_SYMBOL_CHANGE_PATH,
    RETRYABLE_CATEGORIES,
    FMPBulkNotPublishedError,
    FMPBulkRowMissingError,
    FMPClient,
    FMPConfig,
    FMPPayloadError,
    FMPResponseError,
    FMPRowError,
    FMPRowNotPublishedError,
    FMPRowProvisionalError,
    bulk_rows,
    contract_row,
    equity_contract_row,
    index_list,
    symbol_changes,
    target_row,
)
from findb_fetcher.raw_storage import RawObject

# Dataset -> FMP symbol -> currency. Each group is one schedule; see the catalog.
INDEX_UNIVERSES: dict[str, dict[str, str]] = {
    "hk_index_eod": {"^HSI": "HKD", "^HSCE": "HKD", "512.HK": "HKD"},
    "us_index_eod": {
        # First batch
        "^GSPC": "USD",
        "^NDX": "USD",
        "^DJI": "USD",
        "^IXIC": "USD",
        "^RUT": "USD",
        "^VIX": "USD",
        "^SOX": "USD",
        "^NYA": "USD",
        # Broad market and Russell
        "^DJT": "USD",
        "^DJU": "USD",
        "^XAX": "USD",
        "^OEX": "USD",
        "^MID": "USD",
        "^SPXEW": "USD",
        "^W5000": "USD",
        "^DWCF": "USD",
        "^RUI": "USD",
        "^RUA": "USD",
        "^RLG": "USD",
        "^RLV": "USD",
        # Sectors and industries
        "^GSPE": "USD",
        "^SP500-15": "USD",
        "^SP500-20": "USD",
        "^SP500-25": "USD",
        "^SP500-30": "USD",
        "^SP500-35": "USD",
        "^SP500-40": "USD",
        "^SP500-45": "USD",
        "^SP500-50": "USD",
        "^SP500-55": "USD",
        "^SP500-60": "USD",
        "^SIXB": "USD",
        "^SIXC": "USD",
        "^SIXE": "USD",
        "^SIXI": "USD",
        "^SIXM": "USD",
        "^SIXR": "USD",
        "^SIXRE": "USD",
        "^SIXT": "USD",
        "^SIXU": "USD",
        "^SIXV": "USD",
        "^SIXY": "USD",
        "^DJUSSC": "USD",
        "^BKX": "USD",
        "^NBI": "USD",
        "^SPSIBI": "USD",
        "^ICEBIO": "USD",
        "^DJUSPM": "USD",
        "^PSE": "USD",
        "^EMCLOUD": "USD",
        "^TRAN": "USD",
        "^AMZ": "USD",
        # Volatility, rates, the dollar and commodities
        "^VIX1D": "USD",
        "^VIX9D": "USD",
        "^VIX3M": "USD",
        "^VIX6M": "USD",
        "^VIX1Y": "USD",
        "^VVIX": "USD",
        "^VXN": "USD",
        "^RVX": "USD",
        "^VXD": "USD",
        "^GVZ": "USD",
        "^OVX": "USD",
        "^VXSLV": "USD",
        "^VXTLT": "USD",
        "^VIXEQ": "USD",
        "^IRX": "USD",
        "^FVX": "USD",
        "^TNX": "USD",
        "^TYX": "USD",
        "^IDCTCRT": "USD",
        "^SPGSCI": "USD",
    },
    # The dollar index trades around the clock: fetched after its 17:00 New York
    # settlement and before the next session replaces FMP's row for the date.
    "us_dollar_index_eod": {"DX-Y.NYB": "USD"},
}


# US listings from FMP's whole-market file: Twelve Data's gaps (#852), and the whole
# list once FMP is the daily source (#932).
EQUITY_DATASET = "us_equity_fmp_eod"
# A cohort this large is a whole market, and a date this recent may still be being
# written: only then is the file held to ``BULK_MINIMUM_SHARE`` of the cohort. A gap
# backfill asks for the few listings other sources lack, and an old date's file is
# as complete as it will be.
WHOLE_MARKET_MEMBERS = 1000
PUBLISHING_DAYS = 2
# Failures of the whole file a later fetch may clear; the rest end the work.
_BULK_RETRYABLE = RETRYABLE_CATEGORIES | {"malformed_response"}


def fmp_symbol(symbol: str) -> str:
    """FMP's spelling of a canonical US symbol: a class share takes a hyphen (BRK-B)."""
    return symbol.replace(".", "-")


class FMPAdapter(ProviderAdapter):
    provider = "fmp"
    # The index list is read inside ``build_universe`` with the account key.
    catalogue_datasets = None
    # Every index settles at its own time (``^W5000`` well after ``^GSPC``). The
    # equity file is one publication: ``pending_shared_fetch`` holds its whole plan.
    publication_per_member = True

    def __init__(self) -> None:
        self._client: FMPClient | None = None
        # One date's end-of-day file, read once and cited by every member of the date.
        self._bulk: tuple[str, dict[str, dict[str, str]], RawObject] | None = None

    def reset(self) -> None:
        self._bulk = None

    def waits_for_same_day_universe(self, dataset_key: str) -> bool:
        # A listing new today is in the day's Nasdaq directories, not yesterday's
        # release; an index list is the same on every date.
        return dataset_key == EQUITY_DATASET

    def pending_shared_fetch(self, dataset_key: str, trade_date: date) -> bool:
        return dataset_key == EQUITY_DATASET and (
            self._bulk is None or self._bulk[0] != trade_date.isoformat()
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def client(self, http) -> FMPClient:
        if self._client is None:
            self._client = FMPClient(FMPConfig.from_env(), client=http)
        return self._client

    def _native(self, observe_response, call):
        try:
            return call()
        except FMPResponseError as exc:
            if exc.observed_bytes or exc.declared_bytes:
                try:
                    observe_response(exc.observed_bytes, declared=exc.declared_bytes)
                except ReadinessBlockedError:
                    # Overage debt is retained without erasing the known HTTP status.
                    raise exc from None
            raise

    def build_universe(
        self, feeds: Sequence[Mapping[str, Any]], context: UniverseContext
    ) -> dict[str, UniverseSnapshot]:
        """Each configured index, as FMP lists it; a missing or re-denominated one stops.

        The equity list comes from the official directories alone.
        """
        datasets = [feed["dataset_key"] for feed in feeds]
        if unknown := sorted(set(datasets) - set(INDEX_UNIVERSES) - {EQUITY_DATASET}):
            raise ReadinessBlockedError(f"FMP has no index list for {unknown}")
        groups = {}
        if EQUITY_DATASET in datasets:
            groups[EQUITY_DATASET] = self._equity_universe(context)
        feeds = [feed for feed in feeds if feed["dataset_key"] in INDEX_UNIVERSES]
        if not feeds:
            return groups
        if context.http is None:
            raise ReadinessBlockedError("FMP universe refresh needs the governed HTTP client")
        client = self.client(context.http)
        raw = self._native(
            context.observe_response,
            lambda: client.index_list_raw(on_observed_bytes=context.observe_response),
        )
        listed = index_list(raw)
        evidence_url = client.base_url + FMP_INDEX_LIST_PATH
        for feed in feeds:
            dataset = feed["dataset_key"]
            members = []
            for symbol, currency in INDEX_UNIVERSES[dataset].items():
                row = listed.get(symbol)
                if row is None or row.get("currency") != currency:
                    raise ReadinessBlockedError(f"FMP index list does not carry {symbol}")
                members.append(
                    {
                        "symbol": symbol,
                        "provider_symbol": symbol,
                        "exchange": str(row.get("exchange") or "FMP"),
                        "currency": currency,
                        "asset_class": "index",
                        "mapping_status": "mapped",
                    }
                )
            # The list is effective for the market date the feed's next run fetches;
            # only Source publishes the lag (packaged descriptors carry no schedule).
            lag = (context.target_date_lags or {}).get(dataset)
            if type(lag) is not int or lag < 0:
                raise ReadinessBlockedError("FMP universe needs the published target date lag")
            local = context.observed_at.astimezone(context.zones[dataset]).date()
            effective = local - timedelta(days=lag)
            groups[dataset] = UniverseSnapshot(effective, members, {evidence_url: raw})
        return groups

    def _equity_universe(self, context: UniverseContext) -> UniverseSnapshot:
        """Every equity the two Nasdaq Trader directories list, under FMP's symbol.

        The directories' own name rules decide the scope (``parse_nasdaq``): FMP has
        no catalogue of security types to narrow it further, and its file is not
        asked which listings it holds, so a listing it lacks stays an expected member.
        """
        snapshots = {url: context.snapshot(url) for url in NASDAQ_URLS}
        observed = context.observed_at.astimezone(context.zones[EQUITY_DATASET]).date()
        members = parse_nasdaq(snapshots[NASDAQ_URLS[0]]) + parse_nasdaq(
            snapshots[NASDAQ_URLS[1]], other=True
        )
        dates = {
            nasdaq_effective_date(snapshots[url], observed_date=observed) for url in NASDAQ_URLS
        }
        if len(dates) != 1:
            raise ReadinessBlockedError(
                "Nasdaq official directories have different effective dates"
            )
        for member in members:
            member["provider_symbol"] = fmp_symbol(member["symbol"])
            member["mapping_status"] = "mapped"
        return UniverseSnapshot(next(iter(dates)), members, snapshots)

    def symbol_change_list(
        self, dataset_key: str, context: UniverseContext
    ) -> SymbolChangeList | None:
        """FMP's list of the changes US exchanges announced, for the equity universe."""
        if dataset_key != EQUITY_DATASET or context.http is None:
            return None
        client = self.client(context.http)
        raw = self._native(
            context.observe_response,
            lambda: client.symbol_changes_raw(on_observed_bytes=context.observe_response),
        )
        return SymbolChangeList(client.base_url + FMP_SYMBOL_CHANGE_PATH, raw, symbol_changes(raw))

    def _whole_market(self, context: AcquisitionContext) -> frozenset[str] | None:
        """The cohort's FMP symbols when the file must hold most of them to be published."""
        mapped = [
            member["provider_symbol"]
            for member in context.cohort or ()
            if member.get("mapping_status") == "mapped"
        ]
        recent = (context.fetched_at.date() - context.trade_date).days < PUBLISHING_DAYS
        return frozenset(mapped) if recent and len(mapped) >= WHOLE_MARKET_MEMBERS else None

    def _bulk_rows(
        self, context: AcquisitionContext
    ) -> tuple[dict[str, dict[str, str]], RawObject]:
        """The date's end-of-day file: persisted once, gzip compressed, then read."""
        day = context.trade_date
        if self._bulk is None or self._bulk[0] != day.isoformat():
            client = self.client(context.http)
            expected = self._whole_market(context)
            try:
                raw = self._native(
                    context.observe_response,
                    lambda: client.eod_bulk(
                        day,
                        expected=expected,
                        max_response_bytes=context.max_response_bytes,
                        on_http_rate_limited=context.rate_limited,
                        on_observed_bytes=context.observe_response,
                    ),
                )
                stored = context.persist(
                    gzip.compress(raw, mtime=0), "eod_bulk", payload_format="csv_gzip"
                )
                rows = bulk_rows(raw, day=day, expected=expected)
            except (FMPResponseError, FMPPayloadError) as exc:
                # The failure is the file's, so the cohort's: see ``classify``.
                exc.whole_file = True
                raise
            self._bulk = (day.isoformat(), rows, stored)
        _, rows, stored = self._bulk
        return rows, stored

    def _request(self, context: AcquisitionContext, row: dict[str, Any]) -> dict[str, Any]:
        if context.contract is None:
            raise ReadinessBlockedError("FMP contract metadata is unavailable")
        return {
            "dataset_key": context.dataset_key,
            "schema_id": context.contract["schema_id"],
            "schema_version": context.contract["current_version"],
            "source": self.provider,
            "fetched_at": context.fetched_at.isoformat(),
            "payload": {
                "batch": {
                    "data_date": context.trade_date.isoformat(),
                    "delivery_mode": "incremental",
                    "declared_record_count": 1,
                },
                "data": [row],
            },
            "delivery": dict(context.delivery),
        }

    def _acquire_equity(
        self, member: Mapping[str, Any], context: AcquisitionContext
    ) -> AcquisitionResult:
        """A listing's row from the date's end-of-day file; its symbol is FMP's own."""
        rows, stored = self._bulk_rows(context)
        native = rows.get(member["provider_symbol"])
        if native is None:
            raise FMPBulkRowMissingError("fmp_no_source_row")
        try:
            row = equity_contract_row(native, symbol=member["symbol"], currency=member["currency"])
        except FMPRowError as exc:
            raise MemberUnavailableError(exc.code.lower()) from None
        return AcquisitionResult.data(self._request(context, row), stored)

    def acquire(self, member: Mapping[str, Any], context: AcquisitionContext) -> AcquisitionResult:
        if context.dataset_key == EQUITY_DATASET:
            return self._acquire_equity(member, context)
        day, symbol = context.trade_date, member["provider_symbol"]
        client = self.client(context.http)
        raw = self._native(
            context.observe_response,
            lambda: client.index_daily(
                symbol,
                day,
                max_response_bytes=context.max_response_bytes,
                on_http_rate_limited=context.rate_limited,
                on_observed_bytes=context.observe_response,
            ),
        )
        # Kept before reading, so a missing or invalid row still cites what FMP served.
        stored = context.persist(raw, symbol)
        native = target_row(raw, symbol=symbol, day=day)
        try:
            row = contract_row(native, symbol=member["symbol"], currency=member["currency"])
        except FMPRowError as exc:
            raise MemberUnavailableError(exc.code.lower()) from None
        return AcquisitionResult.data(self._request(context, row), stored)

    def classify(self, exc: BaseException, phase: Phase) -> ProviderFailure:
        if isinstance(exc, FMPBulkNotPublishedError):
            # The whole file waits as one: its date retries, never a member.
            return ProviderFailure(
                FailureKind.ROUND_RETRY, wait="publication", code="fmp_bulk_not_published"
            )
        if getattr(exc, "whole_file", False) and phase == "member":
            # No member can be read without the file. A failure a later fetch may
            # clear waits like an unpublished file, charging no member; any other
            # (credential, plan, an oversized file) would repeat for every member.
            if isinstance(exc, FMPResponseError) and exc.category not in _BULK_RETRYABLE:
                return ProviderFailure(FailureKind.WORK_FAILED, code=exc.category)
            return ProviderFailure(
                FailureKind.ROUND_RETRY, wait="publication", code="fmp_bulk_unavailable"
            )
        if isinstance(exc, FMPBulkRowMissingError) and phase == "member":
            # A published whole-market file without the listing will not gain it.
            return ProviderFailure(
                FailureKind.MEMBER, reason="no_source_row", code="fmp_no_source_row", absent=True
            )
        if isinstance(exc, FMPRowProvisionalError) and phase == "member":
            # FMP's placeholder before the full bar: wait for it like an absent row.
            return ProviderFailure(
                FailureKind.ROUND_RETRY, wait="publication", code="fmp_row_provisional"
            )
        if isinstance(exc, FMPRowNotPublishedError) and phase == "member":
            # FMP serves a date only once it has a row for it; nothing marks it final.
            return ProviderFailure(
                FailureKind.ROUND_RETRY, wait="publication", code="fmp_row_not_published"
            )
        if isinstance(exc, FMPPayloadError):
            # A malformed index list is retried like a malformed daily row; the
            # work's attempt budget bounds how often.
            return ProviderFailure(FailureKind.ROUND_RETRY, code="fmp_payload_invalid")
        if not isinstance(exc, FMPResponseError):
            return PASSTHROUGH
        if phase == "member":
            if exc.category == "rate_limited":
                return ProviderFailure(
                    FailureKind.QUOTA_WAIT, reason="rate_limited", retry_after=exc.retry_after
                )
            if exc.category == "plan_restricted":
                # The plan does not cover this index; the others are unaffected.
                return ProviderFailure(FailureKind.MEMBER, code=exc.category)
            return ProviderFailure(FailureKind.ROUND_RETRY, code=exc.category)
        # Maintenance and daily planning settle only a retry or a failure, so a 429
        # retries the round; the governor has already recorded its cooldown.
        if exc.status_code is None:
            retryable = exc.category in RETRYABLE_CATEGORIES
            return ProviderFailure(
                FailureKind.ROUND_RETRY if retryable else FailureKind.WORK_FAILED,
                code=exc.category,
            )
        return ProviderFailure(
            FailureKind.ROUND_RETRY
            if retryable_http_status(exc.status_code)
            else FailureKind.WORK_FAILED,
            http=True,
            status_code=exc.status_code,
        )

    def no_data_evidence(
        self, member: Mapping[str, Any], context: AcquisitionContext
    ) -> dict[str, Any] | None:
        """A US listing Nasdaq lists as halted before the trade date and not yet resumed.

        FMP writes no row for a listing that did not trade, so the file alone cannot
        tell a halt from a row it lacks.
        """
        if context.dataset_key != EQUITY_DATASET:
            return None
        return nasdaq_halt_evidence(
            context.snapshot(NASDAQ_HALTS_URL),
            symbol=str(member["symbol"]),
            source_symbol=member["provider_symbol"],
            day=context.trade_date,
            observed_at=context.fetched_at,
        )

    def member_outcome(self, exc: BaseException) -> tuple[str, str | None] | None:
        # A past date's placeholder will not become a bar: a row that cannot be data.
        if isinstance(exc, FMPRowProvisionalError):
            return ("invalid", "row_structure_invalid")
        # A past date FMP has no row for will not gain one by retrying.
        if isinstance(exc, (FMPRowNotPublishedError, FMPBulkRowMissingError)):
            return ("missing", "no_source_row")
        return super().member_outcome(exc)

    def diagnostic(self, exc: BaseException) -> dict[str, Any] | None:
        if isinstance(exc, FMPResponseError):
            return {"category": exc.category, "http_status": exc.status_code}
        return None
