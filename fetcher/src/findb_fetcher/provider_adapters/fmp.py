"""FMP: one daily request per market index, and one whole-market file for US equities.

The index lists are fixed here: each dataset holds the indices that settle at
about the same time (``docs/dev/fmp-provider.md``). A universe refresh checks
them against FMP's own index list and publishes that list as the evidence.

US equities (``us_equity_fmp_eod``) are read from the date's end-of-day file, which
every member shares. Their list is the two Nasdaq Trader directories; FMP spells a
class share with a hyphen.

US corporate actions (``us_corporate_action``) are two fixed members, the split and
the dividend calendar: each delivery is one whole table of an ex-date window.
"""

from __future__ import annotations

import gzip
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from findb_fetcher.full_market_errors import (
    MemberUnavailableError,
    ReadinessBlockedError,
    retryable_http_status,
)
from findb_fetcher.full_market_universe import (
    HKEX_URL,
    MEMBER_NAME_LENGTH,
    NASDAQ_HALTS_URL,
    NASDAQ_URLS,
    canonical_bytes,
    checksum,
    nasdaq_effective_date,
    nasdaq_halt_evidence,
    nasdaq_security_names,
    parse_hkex,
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
from findb_fetcher.providers import fmp_calendar
from findb_fetcher.providers.fmp import (
    FMP_CALENDAR_MAX_PAGES,
    FMP_CALENDAR_PAGE_ROWS,
    FMP_DIVIDENDS_CALENDAR_PATH,
    FMP_INDEX_LIST_PATH,
    FMP_NON_SPLIT_ADJUSTED_PATH,
    FMP_SPLITS_CALENDAR_PATH,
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
    hk_equity_row,
    index_list,
    symbol_changes,
    target_row,
    unadjusted_values,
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
HK_EQUITY_DATASET = "hk_equity_fmp_eod"
# A cohort this large is a whole market, and a date this recent may still be being
# written: only then is the file held to ``BULK_MINIMUM_SHARE`` of the cohort. A gap
# backfill asks for the few listings other sources lack, and an old date's file is
# as complete as it will be.
WHOLE_MARKET_MEMBERS = 1000
PUBLISHING_DAYS = 2
# FMP's split and dividend calendars: one table per member (#606).
CORPORATE_ACTION_DATASET = "us_corporate_action"
_CALENDAR_PATHS = {"splits": FMP_SPLITS_CALENDAR_PATH, "dividends": FMP_DIVIDENDS_CALENDAR_PATH}
# A historical date's whole-market file is adjusted for every split since: listings
# FMP's splits calendar shows from the date to this many days after the fetch also
# send FMP's unadjusted bar, so Backend can restore and verify it (#606). The days
# after the fetch cover a split the endpoint applies before its listed date.
SPLIT_LOOKAHEAD_DAYS = 7
NEW_YORK = ZoneInfo("America/New_York")
# Failures of the whole file a later fetch may clear; the rest end the work.
_BULK_RETRYABLE = RETRYABLE_CATEGORIES | {"malformed_response"}


def _historical(context: AcquisitionContext) -> bool:
    return str(context.delivery.get("work_item_id", "")).startswith("historical:")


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
        # One historical date's split screen: the listings to restore and its evidence.
        self._splits: tuple[str, frozenset[str], RawObject] | None = None

    def reset(self) -> None:
        self._bulk = None
        self._splits = None

    def waits_for_same_day_universe(self, dataset_key: str) -> bool:
        # A listing new today is in the day's Nasdaq directories, not yesterday's
        # release; an index list is the same on every date.
        return dataset_key in {EQUITY_DATASET, HK_EQUITY_DATASET}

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
        known = {*INDEX_UNIVERSES, EQUITY_DATASET, HK_EQUITY_DATASET, CORPORATE_ACTION_DATASET}
        if unknown := sorted(set(datasets) - known):
            raise ReadinessBlockedError(f"FMP has no index list for {unknown}")
        groups = {}
        if HK_EQUITY_DATASET in datasets:
            raw = context.snapshot(HKEX_URL)
            observed = context.observed_at.astimezone(context.zones[HK_EQUITY_DATASET]).date()
            effective, members = parse_hkex(raw, observed_date=observed)
            for member in members:
                if member["classification"] != "classification_gap":
                    member.update(
                        provider_symbol=f"{int(member['symbol']):04d}.HK", mapping_status="mapped"
                    )
            groups[HK_EQUITY_DATASET] = UniverseSnapshot(effective, members, {HKEX_URL: raw})
        if EQUITY_DATASET in datasets:
            groups[EQUITY_DATASET] = self._equity_universe(context)
        if CORPORATE_ACTION_DATASET in datasets:
            groups[CORPORATE_ACTION_DATASET] = self._calendar_universe(context)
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
        # The directories' security names let Source find a listing that only
        # changed its symbol (#919); they are not part of the list's identity.
        names = nasdaq_security_names(snapshots[NASDAQ_URLS[0]]) | nasdaq_security_names(
            snapshots[NASDAQ_URLS[1]], other=True
        )
        for member in members:
            member["provider_symbol"] = fmp_symbol(member["symbol"])
            member["mapping_status"] = "mapped"
            if name := " ".join(names.get(member["symbol"], "").split())[:MEMBER_NAME_LENGTH]:
                member["name"] = name
        return UniverseSnapshot(next(iter(dates)), members, snapshots)

    def _calendar_universe(self, context: UniverseContext) -> UniverseSnapshot:
        """The two calendar tables, evidenced by the split calendar of the effective date."""
        if context.http is None:
            raise ReadinessBlockedError("FMP universe refresh needs the governed HTTP client")
        lag = (context.target_date_lags or {}).get(CORPORATE_ACTION_DATASET)
        if type(lag) is not int or lag < 0:
            raise ReadinessBlockedError("FMP universe needs the published target date lag")
        local = context.observed_at.astimezone(context.zones[CORPORATE_ACTION_DATASET]).date()
        effective = local - timedelta(days=lag)
        client = self.client(context.http)
        raw = self._native(
            context.observe_response,
            lambda: client.calendar_page(
                "splits", effective, effective, on_observed_bytes=context.observe_response
            ),
        )
        fmp_calendar.page_rows(raw)
        members = [
            {
                "symbol": table,
                "provider_symbol": table,
                "exchange": "FMP",
                "currency": "USD",
                "asset_class": "equity",
                "mapping_status": "mapped",
            }
            for table in fmp_calendar.TABLES
        ]
        return UniverseSnapshot(
            effective, members, {client.base_url + FMP_SPLITS_CALENDAR_PATH: raw}
        )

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
        if _historical(context):
            symbols, screen = self._split_screen(context)
            if member["provider_symbol"] in symbols:
                row, stored = self._unadjusted(member, context, row, stored, screen)
        return AcquisitionResult.data(self._request(context, row), stored)

    def _split_screen(self, context: AcquisitionContext) -> tuple[frozenset[str], RawObject]:
        """The listings with a split from the date to a week after the fetch.

        Read once per date from FMP's splits calendar, whose symbols are FMP's own
        spelling; the pages and a manifest of them are kept as evidence. A calendar
        failure is the cohort's, like the file's.
        """
        day = context.trade_date
        if self._splits is None or self._splits[0] != day.isoformat():
            fetched = context.fetched_at.astimezone(NEW_YORK).date()
            start, end = day, max(day, fetched) + timedelta(days=SPLIT_LOOKAHEAD_DAYS)
            try:
                pages = self._calendar_pages("splits", start, end, context)
            except (FMPResponseError, FMPPayloadError) as exc:
                exc.whole_file = True
                exc.split_calendar = True
                raise
            listed: list[dict[str, Any]] = []
            manifest_pages = []
            for parameters, raw in pages:
                stored_page = context.persist(raw, "splits")
                manifest_pages.append(
                    {
                        "path": FMP_SPLITS_CALENDAR_PATH,
                        "parameters": parameters,
                        "ref": stored_page.ref,
                        "sha256": stored_page.sha256,
                        "bytes": len(raw),
                    }
                )
                listed.extend(fmp_calendar.page_rows(raw))
            rows, counts = fmp_calendar.us_rows("splits", listed, start=start, end=end)
            symbols = frozenset(str(row[0]) for row in rows if row[2] != row[3])
            screen = context.persist(
                canonical_bytes(
                    {
                        "table": "splits",
                        "window": [start.isoformat(), end.isoformat()],
                        "pages": manifest_pages,
                        "counts": counts,
                        "symbols": sorted(symbols),
                    }
                ),
                "splits",
            )
            self._splits = (day.isoformat(), symbols, screen)
        _, symbols, screen = self._splits
        return symbols, screen

    def _unadjusted(
        self,
        member: Mapping[str, Any],
        context: AcquisitionContext,
        row: dict[str, Any],
        bulk: RawObject,
        screen: RawObject,
    ) -> tuple[dict[str, Any], RawObject]:
        """The row with FMP's unadjusted bar, and a manifest citing all three sources.

        A response without the date's bar leaves the row as the file has it; Backend
        then writes it only when no later split applies.
        """
        day, symbol = context.trade_date, str(member["provider_symbol"])
        client = self.client(context.http)
        raw = self._native(
            context.observe_response,
            lambda: client.non_split_adjusted(
                symbol,
                day,
                max_response_bytes=context.max_response_bytes,
                on_http_rate_limited=context.rate_limited,
                on_observed_bytes=context.observe_response,
            ),
        )
        stored = context.persist(raw, symbol)
        values = unadjusted_values(raw, symbol=symbol, day=day)
        manifest = context.persist(
            canonical_bytes(
                {
                    "symbol": symbol,
                    "eod_bulk": {"ref": bulk.ref, "sha256": bulk.sha256},
                    "split_screen": {"ref": screen.ref, "sha256": screen.sha256},
                    "non_split_adjusted": {
                        "path": FMP_NON_SPLIT_ADJUSTED_PATH,
                        "parameters": {"from": day.isoformat(), "to": day.isoformat()},
                        "ref": stored.ref,
                        "sha256": stored.sha256,
                        "bytes": len(raw),
                        "row": values is not None,
                    },
                }
            ),
            symbol,
        )
        return ({**row, **values} if values else row), manifest

    def _calendar_pages(
        self, table: str, start: date, end: date, context: AcquisitionContext
    ) -> list[tuple[dict[str, Any], bytes]]:
        """Every page of the table's window, each with its request parameters."""
        client = self.client(context.http)
        pages: list[tuple[dict[str, Any], bytes]] = []
        for first, last in fmp_calendar.segments(start, end):
            segment_rows: list[dict[str, Any]] = []
            for page in range(FMP_CALENDAR_MAX_PAGES):
                raw = self._native(
                    context.observe_response,
                    lambda first=first, last=last, page=page: client.calendar_page(
                        table,
                        first,
                        last,
                        page=page,
                        max_response_bytes=context.max_response_bytes,
                        on_http_rate_limited=context.rate_limited,
                        on_observed_bytes=context.observe_response,
                    ),
                )
                rows = fmp_calendar.page_rows(raw)
                parameters: dict[str, Any] = {"from": first.isoformat(), "to": last.isoformat()}
                if table == "dividends":
                    parameters["page"] = page
                pages.append((parameters, raw))
                segment_rows.extend(rows)
                if table == "splits":
                    fmp_calendar.check_split_segment(rows)
                    break
                if len(rows) < FMP_CALENDAR_PAGE_ROWS:
                    break
            else:
                raise FMPPayloadError("FMP dividends calendar has too many pages")
            # Dividends page newest first: only the whole segment shows its earliest date.
            fmp_calendar.check_segment_start(segment_rows, start=first, end=last)
        return pages

    def _acquire_calendar(
        self, member: Mapping[str, Any], context: AcquisitionContext
    ) -> AcquisitionResult:
        """One whole calendar table of the date's ex-date window.

        A daily fetch covers 90 days on each side of the date; a historical date the
        days since the previous trading day. Every page is kept, then a manifest of
        them is the request's raw evidence.
        """
        if context.contract is None:
            raise ReadinessBlockedError("FMP contract metadata is unavailable")
        table = str(member["symbol"])
        if table not in fmp_calendar.TABLES:
            raise MemberUnavailableError("fmp_calendar_unknown")
        day = context.trade_date
        historical = _historical(context)
        start, end = (
            fmp_calendar.historical_window(day) if historical else fmp_calendar.daily_window(day)
        )
        pages = self._calendar_pages(table, start, end, context)
        listed: list[dict[str, Any]] = []
        manifest_pages = []
        for parameters, raw in pages:
            stored_page = context.persist(raw, table)
            manifest_pages.append(
                {
                    "path": _CALENDAR_PATHS[table],
                    "parameters": parameters,
                    "ref": stored_page.ref,
                    "sha256": stored_page.sha256,
                    "bytes": len(raw),
                }
            )
            listed.extend(fmp_calendar.page_rows(raw))
        rows, counts = fmp_calendar.us_rows(table, listed, start=start, end=end)
        body = fmp_calendar.rows_object(table, rows)
        stored_rows = context.persist(body, table)
        manifest = context.persist(
            canonical_bytes(
                {
                    "table": table,
                    "window": [start.isoformat(), end.isoformat()],
                    "pages": manifest_pages,
                    "counts": counts,
                    "rows_sha256": checksum(body),
                }
            ),
            table,
        )
        request = {
            "dataset_key": context.dataset_key,
            "schema_id": context.contract["schema_id"],
            "schema_version": context.contract["current_version"],
            "source": self.provider,
            "fetched_at": context.fetched_at.isoformat(),
            "payload": {
                "batch": {
                    "data_date": day.isoformat(),
                    "delivery_mode": "incremental",
                    "declared_record_count": 1,
                },
                "data": [
                    {
                        "symbol": table,
                        "trade_date": day.isoformat(),
                        "window_start": start.isoformat(),
                        "window_end": end.isoformat(),
                        "row_count": len(rows),
                        "rows_ref": stored_rows.ref,
                        "rows_sha256": stored_rows.sha256,
                        "rows_bytes": stored_rows.size_bytes,
                        "rows_format": "json",
                    }
                ],
            },
            "delivery": dict(context.delivery),
        }
        return AcquisitionResult.data(request, manifest)

    def acquire(self, member: Mapping[str, Any], context: AcquisitionContext) -> AcquisitionResult:
        if context.dataset_key == HK_EQUITY_DATASET:
            ticker = member["provider_symbol"]
            if ticker != f"{int(member['symbol']):04d}.HK":
                raise MemberUnavailableError("fmp_hk_mapping_invalid")
            raw = self._native(
                context.observe_response,
                lambda: self.client(context.http).non_split_adjusted(
                    ticker,
                    context.trade_date,
                    max_response_bytes=context.max_response_bytes,
                    on_http_rate_limited=context.rate_limited,
                    on_observed_bytes=context.observe_response,
                ),
            )
            stored = context.persist(raw, ticker)
            try:
                row = hk_equity_row(
                    raw,
                    symbol=member["symbol"],
                    day=context.trade_date,
                    currency=member["currency"],
                )
            except FMPRowError as exc:
                raise MemberUnavailableError(exc.code.lower()) from None
            return AcquisitionResult.data(self._request(context, row), stored)
        if context.dataset_key == EQUITY_DATASET:
            return self._acquire_equity(member, context)
        if context.dataset_key == CORPORATE_ACTION_DATASET:
            return self._acquire_calendar(member, context)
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
        if getattr(exc, "split_calendar", False) and phase == "member":
            # Every listing of the date waits on the splits calendar, as on the file.
            if isinstance(exc, FMPResponseError) and exc.category not in _BULK_RETRYABLE:
                return ProviderFailure(FailureKind.WORK_FAILED, code=exc.category)
            return ProviderFailure(
                FailureKind.ROUND_RETRY, wait="publication", code="fmp_split_calendar_unavailable"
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
