"""FinLab: five shared OHLCV field tables per date, split into one request per member.

Intraday datasets differ: FinLab serves one partition per symbol and trade date,
so each member is its own provider request and nothing is shared across members.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from findb_fetcher import rpc_timing
from findb_fetcher.full_market_errors import MemberUnavailableError, ReadinessBlockedError
from findb_fetcher.full_market_universe import (
    TW_COMPANY_URLS,
    TW_ISIN_ETF_URLS,
    TW_ISIN_STOCK_URLS,
    canonical_bytes,
    checksum,
    parse_tw_companies,
    parse_tw_etfs,
    parse_tw_ordinary,
)
from findb_fetcher.provider_adapters.base import (
    PASSTHROUGH,
    AcquisitionContext,
    AcquisitionResult,
    FailureKind,
    Phase,
    ProviderAdapter,
    ProviderFailure,
    UniverseContext,
    UniverseSnapshot,
)
from findb_fetcher.provider_work import ProviderWorkAcquisitionStopped
from findb_fetcher.providers.finlab import (
    FINLAB_FIELD_DATASETS,
    FINLAB_SDK_VERSION,
    FinLabConfigError,
    FinLabDatasetConfig,
    FinLabDatasetTable,
    FinLabOperationalError,
    FinLabPayloadError,
    FinLabSdkError,
    FinLabSdkGateway,
    FinLabSymbol,
    FinLabTargetNotReadyError,
    FinLabValueError,
    build_finlab_dataset_bundle,
    unobserved,
)
from findb_fetcher.providers.finlab import (
    build_market_eod_request as finlab_request,
)
from findb_fetcher.providers.finlab_intraday import (
    FINLAB_INTRADAY_PARALLEL,
    FinLabIntradayNotReadyError,
    FinLabIntradaySymbolError,
    IntradayPartition,
    fetch_days,
    fetch_partition,
    fetch_partitions,
    manifest_bytes,
)
from findb_fetcher.providers.finlab_panel import (
    REVISION_INDEX_URL,
    FinLabPanelMappingError,
    FinLabPanelNotPublishedError,
    PanelTable,
    blob_name,
    evidence_bytes,
    fetch_revision_index,
    fetch_table,
    finished_without_date,
    load_panel_tables,
    publication,
)
from findb_fetcher.raw_storage import DEFAULT_MAX_OBJECT_BYTES, RawObject

# Shared FinLab evidence URL; the bundle checksum identifies the exact observation.
FINLAB_PRICE_EVIDENCE_URL = "https://www.finlab.tw/data/price-close?dataset={dataset}"
# The manifest entry FinLab answered for one symbol's trading day.
FINLAB_INTRADAY_EVIDENCE_URL = "https://www.finlab.tw/data/intraday?dataset={dataset}"
# Intraday datasets: the kind of record each stores and the daily dataset whose
# official member list it shares.
INTRADAY_DATASETS: Mapping[str, tuple[str, str]] = {
    "tw_equity_bar_1m": ("bar_1m", "tw_equity_eod"),
    "tw_equity_tick": ("tick", "tw_equity_eod"),
    "tw_etf_bar_1m": ("bar_1m", "tw_etf_eod"),
    "tw_etf_tick": ("tick", "tw_etf_eod"),
}
FINLAB_PRICE_FIELDS = ("open", "high", "low", "close")
# One read of FinLab's public publication index serves the panel tables asked
# about within this long; a later round reads it again.
FINLAB_REVISION_INDEX_TTL_SECONDS = 120
# A table that cannot be fetched fails for every member alike. The plan retries it
# as a whole after this delay until its completion deadline; no member is charged.
FINLAB_OUTAGE_DELAY_SECONDS = 5 * 60
# The daily quota does not come back within minutes.
FINLAB_QUOTA_DELAY_SECONDS = 30 * 60
# Failure classes of one symbol's intraday request that say nothing about the
# provider: the SDK raised, FinLab answered malformed JSON, or a local OS error.
# That symbol keeps its bounded retries and the other members go on; a run of
# them stops the round (#711, #747). Network, timeout, quota and process failures
# still hold the plan as a provider outage.
FINLAB_INTRADAY_MEMBER_CODES = frozenset({"sdk_error", "bad_response", "os_error"})
# A partition fetched beside another member serves only the pass that fetched it,
# as Twelve Data's batched series do; a later pass fetches anew.
FINLAB_PAIRED_PARTITION_TTL_SECONDS = 300
# At most this many no-trade members of the previous trade date are asked about
# again per intraday feed and day; each question is one manifest request.
FINLAB_NO_TRADE_RECHECK_LIMIT = 100
# A symbol's month whose days were partly fetched keeps them for its retry, for at
# most this many symbols at once (the others' retries follow within the same date).
FINLAB_MONTH_RETAINED_SYMBOLS = 16
# Raw objects of one symbol's month stored at once: its evidence, and each trading
# day's FinLab file and mapped rows (39 for 19 days). One after another they took
# 5.6 of a symbol's 16.3 seconds in production's month backfill (2026-12-07).
FINLAB_MONTH_PERSIST_PARALLEL = 8
# FinLab resets the account's daily quota at 00:00 UTC (08:00 Taipei).
FINLAB_QUOTA_RESET_MARGIN_SECONDS = 5 * 60


@dataclass(frozen=True)
class MonthAcquisition:
    """One symbol's month (#731): the request for its days with partitions, if any.

    ``evidence`` is what FinLab answered about every asked day, kept in Raw R2:
    the partitions it listed, ``no_trades``, or no partition at all.
    """

    request: dict[str, Any] | None
    evidence: RawObject


# Failure classes no retry can clear: the work ends at once. The value is the
# maintenance work's failure code.
_FINLAB_PERMANENT = {
    "auth": "MAINTENANCE_FINLAB_AUTH",
    # The installed SDK is not the reviewed release; only a new image clears it.
    "sdk_contract": "MAINTENANCE_FINLAB_CONFIG",
}


# Revisions of an already delivered day; any of them is worth an alert.
FINLAB_REVISION_KINDS = (
    "no_trade_now_valued",
    "delivered_changed",
    "delivered_now_empty",
    "delivered_now_missing",
)


def finlab_no_trade(values: Mapping[str, object]) -> bool:
    """FinLab leaves every price empty, with no positive volume, on a day without trades."""
    volume = values["volume"]
    return all(unobserved(values[field]) for field in FINLAB_PRICE_FIELDS) and (
        unobserved(volume) or volume == 0
    )


def _same_number(served: object, delivered: object) -> bool:
    if unobserved(served) or delivered is None:
        return False
    try:
        return Decimal(str(served)) == Decimal(str(delivered))
    except (InvalidOperation, ValueError):
        return False


def finlab_revision_check(
    *,
    prior: Mapping[str, Mapping[str, object]],
    delivered: Mapping[str, Mapping[str, Any] | None] | None,
    members: Mapping[str, str],
    target_close: Mapping[str, object],
) -> dict[str, Any]:
    """Bounded counts of how FinLab now serves a day this runtime already delivered.

    ``prior`` is each OHLCV field's row of that day as served now (provider symbol
    to value); ``delivered`` is what was delivered then, by member key; ``members``
    maps today's member keys to provider symbols. No value leaves this function.
    """
    symbols = [symbol for symbol in members.values() if symbol in prior["close"]]
    previous_valued = sum(not unobserved(prior["close"][symbol]) for symbol in symbols)
    target_valued = sum(not unobserved(value) for value in target_close.values())
    result: dict[str, Any] = {
        "target_valued": target_valued,
        "previous_valued_now": previous_valued,
        "target_to_previous": round(target_valued / previous_valued, 4)
        if previous_valued
        else None,
        "compared": None,
        "previous_valued_delivered": None,
        **dict.fromkeys(FINLAB_REVISION_KINDS),
    }
    if delivered is None:
        return result
    counts = dict.fromkeys(("compared", "previous_valued_delivered", *FINLAB_REVISION_KINDS), 0)
    for member_key, row in delivered.items():
        symbol = members.get(member_key)
        if symbol is None:
            continue  # No longer listed: nothing to compare it with.
        counts["compared"] += 1
        counts["previous_valued_delivered"] += row is not None
        if symbol not in prior["close"]:
            counts["delivered_now_missing"] += row is not None
            continue
        values = {field: prior[field].get(symbol) for field in prior}
        if row is None:
            counts["no_trade_now_valued"] += not finlab_no_trade(values)
        elif finlab_no_trade(values):
            counts["delivered_now_empty"] += 1
        else:
            # A day delivered with every price carried from an earlier close keeps
            # those prices empty; only its volume can change.
            fields = (
                ("volume",)
                if all(unobserved(values[field]) for field in FINLAB_PRICE_FIELDS)
                else (*FINLAB_PRICE_FIELDS, "volume")
            )
            counts["delivered_changed"] += not all(
                _same_number(values[field], row.get(field)) for field in fields
            )
    return {**result, **counts}


def _table_payload(table: FinLabDatasetTable) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "dates": table.dates,
        "symbols": table.symbols,
        "values": [[str(value) for value in row] for row in table.values],
    }
    if table.previous:
        # Provenance of every carried price: the earlier close and its date.
        payload["previous"] = [[symbol, day, str(value)] for symbol, day, value in table.previous]
    return payload


def table_bytes(table: FinLabDatasetTable) -> bytes:
    """The exact detached bytes of one SDK table, as accounted and persisted."""
    return canonical_bytes(_table_payload(table))


class FinLabAdapter(ProviderAdapter):
    provider = "finlab"
    # The five field tables of a date are one shared observation of the cohort.
    shared_response_prefix = "finlab_dataset:"
    # Catalogue presence is an SDK observation inside ``build_universe``.
    catalogue_datasets = None
    outage_holds_plan = True
    # Official lists observed at the scheduled time are effective on that Taipei date.
    daily_waits_for_same_day_universe = True
    # Intraday members of one part fetched together, each in its own worker (#753).
    # Daily tables never ask for candidates, so they are unaffected.
    member_batch_limit = FINLAB_INTRADAY_PARALLEL

    def batch_limit(self, dataset_key: str) -> int:
        # Daily tables keep their one-member call shape.
        return self.member_batch_limit if dataset_key in INTRADAY_DATASETS else 0

    def __init__(self) -> None:
        self.bundles: dict[tuple[str, date], Any] = {}
        # (dataset, date, provider symbol) -> (fetched monotonic, the member's own
        # outcome): what a paired fetch got for the member after this one.
        self.paired: dict[tuple[str, date, str], tuple[float, Any]] = {}
        # FinLab's own equity and ETF symbol sets, read once a day: they describe
        # today's listings, so every backfilled date of a day shares them.
        self.security_types: dict[str, tuple[str, ...]] | None = None
        self.security_types_day: date | None = None
        self.layouts: dict[tuple[Any, Any, str], list[dict[str, Any]]] = {}
        # (dataset, trade date) whose previous day was rechecked by this process.
        self.rechecked: set[tuple[str, date]] = set()
        # (dataset, provider symbol, month) -> the days of a month backfill already
        # answered, kept until the symbol's month is delivered (#731).
        self.month_days: dict[tuple[str, str, date], dict[date, IntradayPartition]] = {}
        # The installed panel dictionary, read once; ``{}`` when the image has none.
        self.panel: dict[str, PanelTable] | None = None
        # (read monotonic, FinLab's publication index).
        self.revision_index: tuple[float, Mapping[str, Any]] | None = None

    def reset(self) -> None:
        self.bundles.clear()
        self.paired.clear()
        self.month_days.clear()
        self.revision_index = None

    def panel_tables(self, dataset_key: str | None = None) -> dict[str, PanelTable]:
        """The dictionary's tables, of one dataset when given.

        A dataset is a panel dataset when the dictionary assigns it a table, so
        the daily and intraday datasets never depend on the dictionary.
        """
        if self.panel is None:
            try:
                self.panel = load_panel_tables()
            except FinLabConfigError:
                self.panel = {}
        if dataset_key is None:
            return self.panel
        return {
            name: table for name, table in self.panel.items() if table.dataset_key == dataset_key
        }

    def account_usage(self, dataset_key: str) -> dict[str, float] | None:
        """The account's daily usage, with the seconds until FinLab resets it.

        ``None`` when the usage cannot be read; the read is logged like a round's.
        """
        if dataset_key not in INTRADAY_DATASETS:
            return None
        try:
            usage = self.gateway(lambda size: None).record_usage(dataset_key)
        except Exception:
            return None
        if usage is None:
            return None
        now = datetime.now(timezone.utc)
        midnight = datetime.combine(now.date(), datetime.min.time(), timezone.utc)
        resets = (midnight - now).total_seconds() + 86400 + FINLAB_QUOTA_RESET_MARGIN_SECONDS
        return {**usage, "resets_in_seconds": resets}

    def acquire_month(
        self,
        member: Mapping[str, Any],
        context: AcquisitionContext,
        days: Sequence[date],
        month: tuple[date, date],
    ) -> MonthAcquisition:
        """Fetch one symbol's trading days of a month and describe them as one request.

        Each day is asked by itself, a few in parallel (``fetch_days``). A day's own
        failure is raised after the other days are kept, so the symbol's retry asks
        only the days still unanswered. The request (``intraday_partition.v2``)
        lists every day with a partition; ``None`` when FinLab holds none of them.
        """
        dataset = context.dataset_key
        record_kind = INTRADAY_DATASETS[dataset][0]
        provider_symbol, symbol = str(member["provider_symbol"]), str(member["symbol"])
        key = (dataset, provider_symbol, month[0])
        answered = self.month_days.setdefault(key, {})
        pending = [day for day in days if day not in answered]
        if pending:
            outcomes = fetch_days(
                self.gateway(context.observe_response),
                record_kind=record_kind,
                provider_symbol=provider_symbol,
                symbol=symbol,
                days=pending,
                layout=self._row_layout(context, record_kind),
            )
            failure: BaseException | None = None
            for day, outcome in zip(pending, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    failure = failure or outcome
                else:
                    answered[day] = outcome
            while len(self.month_days) > FINLAB_MONTH_RETAINED_SYMBOLS:
                del self.month_days[next(iter(self.month_days))]
            if failure is not None:
                raise failure
        del self.month_days[key]
        ready = [day for day in days if answered[day].status == "ready"]
        evidence, *stored = _persist_all(
            context,
            provider_symbol,
            [
                (
                    json.dumps(
                        {
                            "dataset": dataset,
                            "symbol": provider_symbol,
                            "month": month[0].isoformat()[:7],
                            "days": {day.isoformat(): dict(answered[day].manifest) for day in days},
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8"),
                    "json",
                ),
                *(
                    (raw, "parquet")
                    for day in ready
                    for raw in (answered[day].original, answered[day].rows)
                ),
            ],
        )
        described = []
        for index, day in enumerate(ready):
            partition = answered[day]
            original, rows = stored[2 * index], stored[2 * index + 1]
            described.append(
                {
                    "trade_date": day.isoformat(),
                    "row_count": partition.row_count,
                    "rows_ref": rows.ref,
                    "rows_sha256": rows.sha256,
                    "rows_bytes": rows.size_bytes,
                    "source_raw_ref": original.ref,
                    "source_raw_sha256": original.sha256,
                }
            )
        if not described:
            return MonthAcquisition(None, evidence)
        contract = context.contract or {}
        first, last = month
        identity = f"finlab:{dataset}:{provider_symbol}:{first.isoformat()[:7]}"
        request: dict[str, Any] = {
            "dataset_key": dataset,
            "schema_id": contract["schema_id"],
            "schema_version": 2,
            "source": "finlab",
            "request_key": identity,
            "idempotency_key": identity,
            "fetched_at": context.fetched_at.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "payload": {
                "batch": {
                    "data_date": last.isoformat(),
                    "delivery_mode": "backfill",
                    "coverage_start_date": first.isoformat(),
                    "coverage_end_date": last.isoformat(),
                    "declared_record_count": 1,
                    "source_raw_ref": evidence.ref,
                    "source_raw_sha256": evidence.sha256,
                },
                "data": [
                    {
                        "symbol": symbol,
                        "source_symbol": provider_symbol,
                        "record_kind": record_kind,
                        "days": described,
                        "rows_format": "parquet",
                        "price_adjustment": "none",
                        "volume_unit": "lot",
                    }
                ],
            },
        }
        if context.delivery is not None:
            request["delivery"] = dict(context.delivery)
        return MonthAcquisition(request, evidence)

    def round_started(self, context: AcquisitionContext) -> None:
        """Ask again about the previous trade date's no-trade members of an intraday feed.

        A member accepted as no trade because FinLab held no partition could have had
        one that was only late. A day later FinLab would have published it, so its
        manifest is asked again: manifest only, nothing is downloaded or billed. The
        answer is a log line; nothing delivered changes.
        """
        dataset = context.dataset_key
        if dataset not in INTRADAY_DATASETS or (dataset, context.trade_date) in self.rechecked:
            return
        self.rechecked.add((dataset, context.trade_date))
        try:
            earlier = context.earlier_plan_date() if context.earlier_plan_date else None
            delivered = context.delivered(earlier) if earlier and context.delivered else None
            if earlier is None or delivered is None:
                return
            symbols = {
                str(item.get("member_key") or item["symbol"]): str(item["provider_symbol"])
                for item in context.cohort or ()
                if item.get("mapping_status") == "mapped"
            }
            keys = sorted(key for key, row in delivered.items() if row is None and key in symbols)
            gateway = self.gateway(context.observe_response)
            published: list[str] = []
            unanswered = 0
            for position, key in enumerate(keys[:FINLAB_NO_TRADE_RECHECK_LIMIT]):
                try:
                    partition = fetch_partition(
                        gateway,
                        record_kind=INTRADAY_DATASETS[dataset][0],
                        provider_symbol=symbols[key],
                        symbol=key,
                        trade_date=earlier,
                        layout=(),
                        manifest_only=True,
                    )
                except FinLabIntradayNotReadyError:
                    unanswered += 1  # Listed but still being built: not a definite answer.
                    continue
                except FinLabSdkError:
                    # The provider or the account is failing; stop asking for today.
                    unanswered += len(keys[:FINLAB_NO_TRADE_RECHECK_LIMIT]) - position
                    break
                if partition.status == "ready":
                    published.append(key)
        except ProviderWorkAcquisitionStopped:
            return  # The control stopped; this is no reason to hold the round.
        except Exception:
            return
        line = {
            "dataset": dataset,
            "trade_date": earlier.isoformat(),
            "no_trade_members": len(keys),
            "checked": min(len(keys), FINLAB_NO_TRADE_RECHECK_LIMIT),
            "unanswered": unanswered,
            "now_published": len(published),
            "symbols": published[:20],
        }
        print(json.dumps({"finlab_no_trade_recheck": line}, separators=(",", ":")), flush=True)
        if published:
            print(
                json.dumps({"finlab_no_trade_partition_found": line}, separators=(",", ":")),
                flush=True,
            )

    def round_finished(self, dataset_key: str) -> None:
        # Intraday partitions are no table fetch, so no reply reports the account's
        # usage; one read per round shows what each round cost (#601).
        if dataset_key not in INTRADAY_DATASETS:
            return
        try:
            gateway = self.gateway(lambda size: None)
        except Exception:
            return
        gateway.record_usage(dataset_key)

    def gateway(self, observe_response: Callable[[int], None]) -> FinLabSdkGateway:
        try:
            if importlib.metadata.version("finlab") != FINLAB_SDK_VERSION:
                raise ReadinessBlockedError("FinLab SDK version is unsupported")
        except importlib.metadata.PackageNotFoundError:
            raise ReadinessBlockedError("FinLab pinned SDK is unavailable") from None
        return FinLabSdkGateway.from_env(
            on_response_bytes=observe_response, allow_missing_symbols=True
        )

    def build_universe(
        self, feeds: Sequence[Mapping[str, Any]], context: UniverseContext
    ) -> dict[str, UniverseSnapshot]:
        """TWSE/TPEx official lists, mapped by FinLab SDK column presence."""
        # Each dataset downloads only its own lists; a refresh covers one dataset.
        cohorts: dict[str, list[dict[str, Any]]] = {}
        official: dict[str, dict[str, bytes]] = {}
        panel = [dataset for dataset in context.zones if self.panel_tables(dataset)]
        if panel:
            groups = self._panel_universe(panel, context)
            if len(panel) == len(context.zones):
                return groups
            rest = {key: zone for key, zone in context.zones.items() if key not in groups}
            return groups | self.build_universe(feeds, replace(context, zones=rest))
        intraday = [dataset for dataset in INTRADAY_DATASETS if dataset in context.zones]
        if intraday:
            groups = self._intraday_universe(intraday, context)
            if len(intraday) == len(context.zones):
                return groups
            # A refresh of FinLab's whole scope carries daily datasets too.
            daily = {key: zone for key, zone in context.zones.items() if key not in groups}
            return groups | self.build_universe(feeds, replace(context, zones=daily))
        if "tw_equity_eod" in context.zones:
            snapshots = {
                url: context.snapshot(url) for url in (*TW_COMPANY_URLS, *TW_ISIN_STOCK_URLS)
            }
            companies = {
                (member["symbol"], member["exchange"])
                for index, url in enumerate(TW_COMPANY_URLS)
                for member in parse_tw_companies(snapshots[url], otc=bool(index))
            }
            equity = [
                member
                for index, url in enumerate(TW_ISIN_STOCK_URLS)
                for member in parse_tw_ordinary(snapshots[url], otc=bool(index))
            ]
            for member in equity:
                if (member["symbol"], member["exchange"]) not in companies:
                    member["classification"] = "classification_gap"
            cohorts["tw_equity_eod"], official["tw_equity_eod"] = equity, snapshots
        if "tw_etf_eod" in context.zones:
            snapshots = {url: context.snapshot(url) for url in TW_ISIN_ETF_URLS}
            cohorts["tw_etf_eod"] = [
                member
                for index, url in enumerate(TW_ISIN_ETF_URLS)
                for member in parse_tw_etfs(snapshots[url], otc=bool(index))
            ]
            official["tw_etf_eod"] = snapshots
        # Catalogue presence is independent of daily OHLCV completeness.
        catalogue_snapshots: dict[str, dict[str, bytes]] = {}
        context.refresh_limits()
        gateway = self.gateway(context.observe_response)
        for dataset, members in cohorts.items():
            if dataset not in context.dataset_keys:
                continue
            try:
                try:
                    table = gateway.fetch_catalogue(
                        symbols=tuple(member["provider_symbol"] for member in members),
                    )
                finally:
                    context.pace()
            except FinLabOperationalError:
                raise
            except FinLabSdkError:
                for member in members:
                    member["mapping_status"] = "gap"
                continue
            detached = table_bytes(table)
            context.observe_response(len(detached))
            url = FINLAB_PRICE_EVIDENCE_URL.format(dataset=dataset)
            context.snapshot_objects[url] = context.persist(detached, dataset, "provider_catalogue")
            catalogue_snapshots[dataset] = {url: detached}
            for member in members:
                # The list measures gaps, never withholds data: an official member
                # FinLab serves is mapped even when its company listing is missing.
                member["mapping_status"] = (
                    "mapped" if member["provider_symbol"] in table.symbols else "gap"
                )
        groups = {
            dataset: UniverseSnapshot(
                context.observed_at.astimezone(context.zones[dataset]).date(),
                members,
                official[dataset],
            )
            for dataset, members in cohorts.items()
        }
        for dataset, evidence in catalogue_snapshots.items():
            groups[dataset].evidence.update(evidence)
        return groups

    def _panel_universe(
        self, datasets: Sequence[str], context: UniverseContext
    ) -> dict[str, UniverseSnapshot]:
        """Each dataset's tables from the installed dictionary, one member per table.

        The evidence is FinLab's public publication index: a table whose keys it
        all lists is mapped, any other is a gap until FinLab publishes them.
        """
        raw = context.snapshot(REVISION_INDEX_URL)
        try:
            published = json.loads(raw)["datasets"]
            if not isinstance(published, Mapping):
                raise ValueError("unsupported index")
        except (ValueError, KeyError, TypeError):
            raise FinLabOperationalError(
                "FinLab publication index is malformed", "bad_response"
            ) from None
        return {
            dataset: UniverseSnapshot(
                context.observed_at.astimezone(context.zones[dataset]).date(),
                [
                    {
                        "symbol": table.table,
                        "provider_symbol": table.table,
                        # A table spans both boards; the market is its only venue.
                        "exchange": "TW",
                        "currency": "TWD",
                        "asset_class": "equity",
                        "mapping_status": (
                            "mapped"
                            if all(
                                blob_name(field.source_key) in published for field in table.fields
                            )
                            else "gap"
                        ),
                    }
                    for table in self.panel_tables(dataset).values()
                ],
                {REVISION_INDEX_URL: raw},
            )
            for dataset in datasets
        }

    def _acquire_panel(
        self, member: Mapping[str, Any], context: AcquisitionContext
    ) -> AcquisitionResult:
        dataset, day = context.dataset_key, context.trade_date
        table = self.panel_tables(dataset).get(str(member["symbol"]))
        contract = context.contract or {}
        if table is None or contract.get("schema_id") != "panel_table":
            raise FinLabConfigError("FinLab panel dataset has no such table")
        gateway = self.gateway(context.observe_response)
        now = time.monotonic()
        if (
            self.revision_index is None
            or now - self.revision_index[0] > FINLAB_REVISION_INDEX_TTL_SECONDS
        ):
            index, _ = fetch_revision_index(
                gateway, context.http, on_observed_bytes=context.observe_response
            )
            self.revision_index = (now, index)
        revisions = self.revision_index[1]
        ready, published_at = publication(revisions, table, day)
        empty_allowed = False
        if ready is False:
            if not (table.sparse_days and finished_without_date(revisions, table, day)):
                # Asked before any download: an unpublished table costs no quota.
                raise FinLabPanelNotPublishedError("FinLab has not published the panel table")
            # FinLab's last check of the date found nothing: it has no rows.
            empty_allowed = True
        window = fetch_table(
            gateway, table, day, published_at=published_at, empty_allowed=empty_allowed
        )
        # A file larger than one raw object is kept as consecutive parts; the
        # evidence names the whole file and its parts in order.
        limit = context.max_object_bytes or DEFAULT_MAX_OBJECT_BYTES
        pieces = [
            [body[start : start + limit] for start in range(0, len(body), limit)]
            if len(body) > limit
            else [body]
            for _, body in window.originals
        ]
        stored = iter(
            _persist_all(
                context,
                table.table,
                [
                    (piece, "feather" if len(parts) == 1 else "feather_part")
                    for parts in pieces
                    for piece in parts
                ],
            )
        )
        evidence = context.persist(
            evidence_bytes(
                table,
                day,
                [
                    (name, checksum(body), len(body), [next(stored) for _ in parts])
                    for (name, body), parts in zip(window.originals, pieces, strict=True)
                ],
            ),
            table.table,
        )
        rows = context.persist(window.rows, table.table, payload_format="parquet")
        request = {
            "dataset_key": dataset,
            "schema_id": contract["schema_id"],
            "schema_version": contract["current_version"],
            "source": "finlab",
            "request_key": f"finlab:{dataset}:{table.table}:{day.isoformat()}",
            "idempotency_key": f"finlab:{dataset}:{table.table}:{day.isoformat()}",
            "fetched_at": context.fetched_at.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "payload": {
                "batch": {
                    "data_date": day.isoformat(),
                    "delivery_mode": "incremental",
                    "declared_record_count": 1,
                },
                "data": [
                    {
                        "symbol": table.table,
                        "source_symbol": table.table,
                        "trade_date": day.isoformat(),
                        "mapping_sha256": table.mapping_sha256,
                        "days": [
                            {"data_date": data_date, "row_count": count}
                            for data_date, count in window.days
                        ],
                        "row_count": window.row_count,
                        "rows_ref": rows.ref,
                        "rows_sha256": rows.sha256,
                        "rows_bytes": rows.size_bytes,
                        "rows_format": "parquet",
                        "source_published_at": window.published_at.astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                ],
            },
        }
        if context.delivery is not None:
            request["delivery"] = dict(context.delivery)
        return AcquisitionResult.data(request, evidence)

    def _intraday_universe(
        self, datasets: Sequence[str], context: UniverseContext
    ) -> dict[str, UniverseSnapshot]:
        """The same official lists as the daily datasets.

        FinLab has no listing of the symbols it serves intraday, and it serves some
        the daily price table does not carry yet (a new listing, for one). Every
        classified member is therefore attempted; a symbol FinLab does not have is
        found out by its own partition request.

        An ordinary share the company lists lack yet (``classification_gap``, a
        first trading day after listing or a move to TPEx) is mapped as on the daily
        dataset: when FinLab's daily price table carries the symbol (#767). Only
        those members are looked up, once per refresh; a failed lookup leaves
        them a gap.
        """
        groups: dict[str, UniverseSnapshot] = {}
        # One price-table lookup per refresh, shared by both equity datasets.
        catalogue: tuple[frozenset[str], bytes | None] | None = None
        for dataset in datasets:
            if INTRADAY_DATASETS[dataset][1] == "tw_equity_eod":
                snapshots = {
                    url: context.snapshot(url) for url in (*TW_COMPANY_URLS, *TW_ISIN_STOCK_URLS)
                }
                companies = {
                    (member["symbol"], member["exchange"])
                    for index, url in enumerate(TW_COMPANY_URLS)
                    for member in parse_tw_companies(snapshots[url], otc=bool(index))
                }
                members = [
                    member
                    for index, url in enumerate(TW_ISIN_STOCK_URLS)
                    for member in parse_tw_ordinary(snapshots[url], otc=bool(index))
                ]
                for member in members:
                    if (member["symbol"], member["exchange"]) not in companies:
                        member["classification"] = "classification_gap"
            else:
                snapshots = {url: context.snapshot(url) for url in TW_ISIN_ETF_URLS}
                members = [
                    member
                    for index, url in enumerate(TW_ISIN_ETF_URLS)
                    for member in parse_tw_etfs(snapshots[url], otc=bool(index))
                ]
            unclassified = [m for m in members if m["classification"] == "classification_gap"]
            if unclassified and catalogue is None:
                catalogue = self._price_table_symbols(
                    tuple(member["provider_symbol"] for member in unclassified), context
                )
            served, table = catalogue if unclassified and catalogue else (frozenset(), None)
            for member in members:
                member["mapping_status"] = (
                    "mapped"
                    if member["classification"] != "classification_gap"
                    or member["provider_symbol"] in served
                    else "gap"
                )
            evidence = dict(snapshots)
            if table is not None:
                # Each dataset's own URL: a refresh of the whole scope also records
                # the daily dataset's (wider) table under its own.
                url = FINLAB_PRICE_EVIDENCE_URL.format(dataset=dataset)
                context.snapshot_objects[url] = context.persist(
                    table, dataset, "provider_catalogue"
                )
                evidence[url] = table
            groups[dataset] = UniverseSnapshot(
                context.observed_at.astimezone(context.zones[dataset]).date(), members, evidence
            )
        return groups

    def _price_table_symbols(
        self, symbols: Sequence[str], context: UniverseContext
    ) -> tuple[frozenset[str], bytes | None]:
        """Which of ``symbols`` FinLab's daily price table carries, and its exact bytes.

        The daily dataset's own lookup; an SDK failure answers none (no table), so
        those members stay a gap. An account or quota failure stops the refresh as
        on the daily dataset.
        """
        context.refresh_limits()
        gateway = self.gateway(context.observe_response)
        try:
            try:
                table = gateway.fetch_catalogue(symbols=symbols)
            finally:
                context.pace()
        except FinLabOperationalError:
            raise
        except FinLabSdkError:
            return frozenset(), None
        detached = table_bytes(table)
        context.observe_response(len(detached))
        return frozenset(table.symbols), detached

    def _acquire_intraday(
        self, member: Mapping[str, Any], context: AcquisitionContext
    ) -> AcquisitionResult:
        dataset, day = context.dataset_key, context.trade_date
        record_kind = INTRADAY_DATASETS[dataset][0]
        provider_symbol = member["provider_symbol"]
        outcome = self._partition(member, context, record_kind)
        if isinstance(outcome, BaseException):
            raise outcome
        partition = outcome
        if partition.status in {"no_trades", "absent"}:
            # FinLab states no trades itself; an absent partition is only accepted as
            # no trade once Source finds the same day's daily bar without a board lot.
            absent = partition.status == "absent"
            evidence = manifest_bytes(partition, dataset=dataset)
            return AcquisitionResult.no_trade_evidence(
                {
                    "url": FINLAB_INTRADAY_EVIDENCE_URL.format(dataset=dataset),
                    "sha256": checksum(evidence),
                    "observed_at": context.fetched_at.isoformat(),
                    "source_symbol": provider_symbol,
                    "trade_date": day.isoformat(),
                    "session": member.get("session"),
                    "source_status": "no_record" if absent else "no_trade",
                    "source_excerpt": evidence.decode()[:500],
                },
                context.persist(evidence, provider_symbol),
                unconfirmed=FinLabIntradayNotReadyError("partition") if absent else None,
            )
        # The provider's file is the evidence; the mapped rows are what is delivered.
        original = context.persist(partition.original, provider_symbol, payload_format="parquet")
        rows = context.persist(partition.rows, provider_symbol, payload_format="parquet")
        contract = context.contract or {}
        request = {
            "dataset_key": dataset,
            "schema_id": contract["schema_id"],
            "schema_version": contract["current_version"],
            "source": "finlab",
            "request_key": f"finlab:{dataset}:{provider_symbol}:{day.isoformat()}",
            "idempotency_key": f"finlab:{dataset}:{provider_symbol}:{day.isoformat()}",
            "fetched_at": context.fetched_at.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "payload": {
                "batch": {
                    "data_date": day.isoformat(),
                    "delivery_mode": "incremental",
                    "declared_record_count": 1,
                },
                "data": [
                    {
                        "symbol": member["symbol"],
                        "source_symbol": provider_symbol,
                        "trade_date": day.isoformat(),
                        "record_kind": record_kind,
                        "row_count": partition.row_count,
                        "rows_ref": rows.ref,
                        "rows_sha256": rows.sha256,
                        "rows_bytes": rows.size_bytes,
                        "rows_format": "parquet",
                        "price_adjustment": "none",
                        "volume_unit": "lot",
                    }
                ],
            },
        }
        if context.delivery is not None:
            request["delivery"] = dict(context.delivery)
        return AcquisitionResult.data(request, original)

    def _partition(
        self, member: Mapping[str, Any], context: AcquisitionContext, record_kind: str
    ) -> IntradayPartition | BaseException:
        """This member's partition, or its own failure, fetched with the next member.

        The next candidate of the part is fetched in parallel and kept for its own
        turn, which then delivers it without asking FinLab again. Only an answer
        that is that member's own is kept: an account or provider failure is
        raised for this member, and the next one asks again on its turn.
        """
        dataset, day = context.dataset_key, context.trade_date
        now = time.monotonic()
        for key in [
            key
            for key, (fetched, _) in self.paired.items()
            if now - fetched > FINLAB_PAIRED_PARTITION_TTL_SECONDS
        ]:
            del self.paired[key]
        cached = self.paired.pop((dataset, day, member["provider_symbol"]), None)
        if cached is not None:
            return cached[1]
        symbols = {
            str(item["provider_symbol"]): str(item["symbol"]) for item in context.cohort or ()
        }
        members = [(str(member["provider_symbol"]), str(member["symbol"]))]
        candidates = context.batch_candidates() if context.batch_candidates else ()
        if candidates and candidates[0] == members[0][0]:
            members += [
                (other, symbols[other])
                for other in candidates[1:FINLAB_INTRADAY_PARALLEL]
                if other in symbols and other != members[0][0]
            ]
        outcomes = fetch_partitions(
            self.gateway(context.observe_response),
            record_kind=record_kind,
            members=members,
            trade_date=day,
            layout=self._row_layout(context, record_kind),
        )
        fetched = time.monotonic()
        for (other, _), outcome in zip(members[1:], outcomes[1:], strict=True):
            if isinstance(outcome, IntradayPartition) or self._member_own(outcome):
                self.paired[(dataset, day, other)] = (fetched, outcome)
        return outcomes[0]

    @staticmethod
    def _member_own(exc: BaseException) -> bool:
        """Whether a failure belongs to that member alone (see ``classify``)."""
        if isinstance(exc, FinLabIntradayNotReadyError):
            return exc.scope == "partition"
        return isinstance(exc, FinLabIntradaySymbolError) and exc.code in (
            FINLAB_INTRADAY_MEMBER_CODES
        )

    def _row_layout(self, context: AcquisitionContext, record_kind: str) -> list[dict[str, Any]]:
        """The column layout the installed contract publishes for this record kind."""
        contract = context.contract or {}
        key = (contract.get("schema_id"), contract.get("current_version"), record_kind)
        if key not in self.layouts:
            if contract.get("schema_id") != "intraday_partition":
                raise FinLabConfigError("FinLab intraday dataset has no partition contract")
            path = (
                Path(os.getenv("FETCHER_CONTRACTS_DIR", "/app/contracts"))
                / "intraday_partition"
                / f"v{int(contract['current_version'])}.schema.json"
            )
            try:
                columns = json.loads(path.read_text(encoding="utf-8"))["x-findb-row-layouts"][
                    record_kind
                ]["columns"]
            except (OSError, ValueError, KeyError, TypeError):
                raise FinLabConfigError("FinLab intraday row layout is unavailable") from None
            self.layouts[key] = [dict(column) for column in columns]
        return self.layouts[key]

    def _log_revision_check(
        self,
        gateway: FinLabSdkGateway,
        config: FinLabDatasetConfig,
        tables: Mapping[str, FinLabDatasetTable],
        context: AcquisitionContext,
    ) -> None:
        """Compare the previous trading day, as served now, with what was delivered then.

        Only a log: delivery never waits for it or depends on it, and it makes no
        FinLab request of its own. A table replayed from the journal leaves nothing
        to compare, so the check is skipped.
        """
        try:
            rows = {
                field: gateway.prior_rows.get(name) for field, name in config.field_datasets.items()
            }
            if any(row is None for row in rows.values()):
                return
            days = {row[0] for row in rows.values() if row is not None}
            if len(days) != 1:
                return
            (previous_date,) = days
            delivered = (
                context.delivered(date.fromisoformat(previous_date))
                if context.delivered is not None
                else None
            )
            members = {
                str(item.get("member_key") or item["symbol"]): str(item["provider_symbol"])
                for item in context.cohort or ()
                if item.get("mapping_status") == "mapped"
            }
            close = tables["close"]
            result = finlab_revision_check(
                prior={field: row[1] for field, row in rows.items() if row is not None},
                delivered=delivered,
                members=members,
                target_close=dict(zip(close.symbols, close.values[0], strict=True)),
            )
        except Exception:
            return
        line = {
            "dataset": context.dataset_key,
            "trade_date": context.trade_date.isoformat(),
            "previous_date": previous_date,
            **result,
        }
        print(json.dumps({"finlab_revision_check": line}, separators=(",", ":")), flush=True)
        if any(result[kind] for kind in FINLAB_REVISION_KINDS):
            print(json.dumps({"finlab_revision_detected": line}, separators=(",", ":")), flush=True)

    def acquire(self, member: Mapping[str, Any], context: AcquisitionContext) -> AcquisitionResult:
        if context.dataset_key in INTRADAY_DATASETS:
            return self._acquire_intraday(member, context)
        if self.panel_tables(context.dataset_key):
            return self._acquire_panel(member, context)
        return self._member_result(member, context, *self._bundle(context))

    def unlisted_requests(self, context: AcquisitionContext) -> list[tuple[str, AcquisitionResult]]:
        """Served rows of symbols outside the frozen list that belong to this dataset.

        The list only measures gaps. A symbol FinLab's tables serve on the date is
        delivered when FinLab's own security data classifies it as this dataset's
        asset class; other classes (preferred shares, ETNs, REITs, depositary
        receipts) belong to no dataset and are left out, as are no-trade rows.
        """
        from findb_fetcher.execution_metadata import delivers_unlisted

        if context.dataset_key in INTRADAY_DATASETS or not delivers_unlisted(
            "finlab", context.dataset_key
        ):
            return []
        bundle = self._bundle(context)
        tables = bundle[1]
        listed = {str(item["provider_symbol"]) for item in context.cohort or ()}
        served = set.intersection(*(set(table.unlisted) for table in tables.values())) - listed
        if not served:
            return []
        today = datetime.now(timezone.utc).date()
        if self.security_types is None or self.security_types_day != today:
            self.security_types = self.gateway(context.observe_response).fetch_security_types()
            self.security_types_day = today
        kind = context.feed["asset_class"]
        other = "etf" if kind == "equity" else "equity"
        classified = set(self.security_types[kind]) - set(self.security_types[other])
        results = []
        for symbol in sorted(served & classified):
            member = {"member_key": symbol, "symbol": symbol, "provider_symbol": symbol}
            try:
                result = self._member_result(member, context, *bundle)
            except MemberUnavailableError:
                continue
            if result.request is not None:
                results.append((symbol, result))
        skipped = len(served) - len(results)
        print(
            json.dumps(
                {
                    "finlab_unlisted": {
                        "dataset": context.dataset_key,
                        "trade_date": context.trade_date.isoformat(),
                        "served": len(served),
                        "delivered": len(results),
                        "skipped": skipped,
                    }
                },
                separators=(",", ":"),
            ),
            flush=True,
        )
        return results

    def _bundle(self, context: AcquisitionContext) -> Any:
        """The date's five shared tables, downloaded once per adapter round."""
        from findb_fetcher.execution_metadata import delivers_unlisted

        dataset, day = context.dataset_key, context.trade_date
        cache_key = (dataset, day)
        if cache_key not in self.bundles:
            if context.cohort is None:
                raise KeyError("members")
            config = FinLabDatasetConfig(
                dataset_key=dataset,
                market="TW",
                asset_class=context.feed["asset_class"],
                currency="TWD",
                field_datasets=dict(FINLAB_FIELD_DATASETS),
                # Gap members never reach a provider call, so they never
                # constrain the table FinLab serves for the mapped ones.
                symbols=tuple(
                    FinLabSymbol(item["provider_symbol"], item["symbol"])
                    for item in context.cohort
                    if item["mapping_status"] == "mapped"
                ),
                production_scope=True,
            )
            gateway = self.gateway(context.observe_response)
            # A feed that delivers unlisted symbols keeps every served column.
            fetch = (
                gateway.fetch_market_dataset
                if delivers_unlisted("finlab", dataset)
                else gateway.fetch_dataset
            )
            tables = {}
            for field, name in config.field_datasets.items():
                tables[field] = fetch(
                    name,
                    target_date=day,
                    symbols=tuple(item.source_symbol for item in config.symbols),
                )
                context.observe_response(len(table_bytes(tables[field])))
            self._log_revision_check(gateway, config, tables, context)
            table_raw = canonical_bytes(
                {field: _table_payload(table) for field, table in tables.items()}
            )
            # Five independent field responses share a bounded derived bundle.
            if len(table_raw) > 5 * context.max_response_bytes + 64:
                raise ReadinessBlockedError("SDK derived bundle exceeds aggregate bound")
            table_stored = context.persist(table_raw, "dataset_bundle")
            self.bundles[cache_key] = (config, tables, table_raw, table_stored)
        return self.bundles[cache_key]

    def _member_result(
        self,
        member: Mapping[str, Any],
        context: AcquisitionContext,
        full_config: Any,
        tables: dict[str, Any],
        raw: bytes,
        stored: Any,
    ) -> AcquisitionResult:
        dataset, day = context.dataset_key, context.trade_date
        provider_symbol = member["provider_symbol"]
        if any(provider_symbol not in table.symbols for table in tables.values()):
            raise MemberUnavailableError("missing_symbol")
        values = {
            field: table.values[0][table.symbols.index(provider_symbol)]
            for field, table in tables.items()
        }
        if finlab_no_trade(values):
            return AcquisitionResult.no_trade_evidence(
                {
                    "url": FINLAB_PRICE_EVIDENCE_URL.format(dataset=dataset),
                    "sha256": checksum(raw),
                    "observed_at": context.fetched_at.isoformat(),
                    "source_symbol": provider_symbol,
                    "trade_date": day.isoformat(),
                    "session": member.get("session"),
                    "source_status": "no_trade",
                    "source_excerpt": canonical_bytes(
                        {field: str(value) for field, value in sorted(values.items())}
                    ).decode()[:500],
                },
                stored,
            )
        if all(unobserved(values[field]) for field in FINLAB_PRICE_FIELDS):
            # Positive volume with every price empty: open, high, low and close are
            # the latest earlier close; volume stays as served.
            earlier = {symbol: close for symbol, _, close in tables["close"].previous}
            carried = earlier.get(provider_symbol)
            if carried is not None:
                values.update(dict.fromkeys(FINLAB_PRICE_FIELDS, carried))
        single_config = FinLabDatasetConfig(
            dataset_key=dataset,
            market="TW",
            asset_class=context.feed["asset_class"],
            currency="TWD",
            field_datasets=full_config.field_datasets,
            symbols=(FinLabSymbol(member["provider_symbol"], member["symbol"]),),
            production_scope=True,
        )
        single_tables = {
            field: FinLabDatasetTable(
                dates=table.dates, symbols=(provider_symbol,), values=((values[field],),)
            )
            for field, table in tables.items()
        }
        try:
            bundle = build_finlab_dataset_bundle(
                config=single_config, target_date=day, tables=single_tables
            )
        except FinLabValueError as exc:
            # The shared table passed validation; only this member's values are unusable.
            raise MemberUnavailableError(exc.code) from None
        request = finlab_request(bundle, fetched_at=context.fetched_at, delivery=context.delivery)
        request["payload"]["data"] = [
            row for row in request["payload"]["data"] if row["symbol"] == member["symbol"]
        ]
        request["payload"]["batch"]["declared_record_count"] = 1
        request["payload"]["batch"]["delivery_mode"] = "incremental"
        return AcquisitionResult.data(request, stored)

    def classify(self, exc: BaseException, phase: Phase) -> ProviderFailure:
        if phase == "member" and isinstance(exc, FinLabIntradayNotReadyError):
            if exc.scope == "calendar":
                # FinLab has not verified the trade date: no symbol can be served yet.
                return ProviderFailure(
                    FailureKind.ROUND_RETRY,
                    wait="publication",
                    code="finlab_target_not_ready",
                )
            # Only this symbol has no partition: not built yet, or not carried at
            # all. It keeps its bounded retries and the other members go on; a long
            # unbroken run of them holds the plan, which covers a day whose
            # partitions are still being built.
            return ProviderFailure(
                FailureKind.MEMBER,
                reason="empty_response",
                no_data=True,
                code="finlab_partition_not_ready",
            )
        if phase == "member" and isinstance(exc, FinLabPanelNotPublishedError):
            # Each table is published on its own: this one waits for its bounded
            # retries while the round goes on with the others.
            return ProviderFailure(
                FailureKind.MEMBER,
                reason="empty_response",
                no_data=True,
                code="finlab_panel_not_published",
            )
        if phase == "member" and isinstance(exc, FinLabPanelMappingError):
            # The published values do not fit the dictionary: only this table fails.
            return ProviderFailure(FailureKind.MEMBER, code="finlab_panel_" + exc.code)
        if phase == "member" and isinstance(exc, FinLabTargetNotReadyError):
            return ProviderFailure(
                FailureKind.ROUND_RETRY,
                wait="publication",
                code="finlab_target_not_ready",
            )
        if (
            phase == "member"
            and isinstance(exc, FinLabIntradaySymbolError)
            and exc.code in FINLAB_INTRADAY_MEMBER_CODES
        ):
            # Only this symbol's request failed: it is charged, the others go on.
            return ProviderFailure(FailureKind.ROUND_RETRY, code="finlab_" + exc.code)
        if phase == "member" and isinstance(exc, (FinLabSdkError, FinLabConfigError)):
            # The shared daily table fetch, or an intraday failure of the provider or
            # account (network, timeout, quota, process): never this member's own.
            code = (
                exc.code
                if isinstance(exc, FinLabOperationalError)
                else "config"
                if isinstance(exc, FinLabConfigError)
                else "table_invalid"
            )
            if isinstance(exc, FinLabConfigError) or code in _FINLAB_PERMANENT:
                return ProviderFailure(FailureKind.WORK_FAILED, code="finlab_" + code)
            return ProviderFailure(
                FailureKind.ROUND_RETRY,
                wait="outage",
                code="finlab_" + code,
                retry_after=(
                    FINLAB_QUOTA_DELAY_SECONDS if code == "quota" else FINLAB_OUTAGE_DELAY_SECONDS
                ),
            )
        if phase == "maintenance":
            if isinstance(exc, FinLabOperationalError):
                if exc.code in _FINLAB_PERMANENT:
                    return ProviderFailure(
                        FailureKind.WORK_FAILED, code=_FINLAB_PERMANENT[exc.code]
                    )
                return ProviderFailure(
                    FailureKind.ROUND_RETRY, code="MAINTENANCE_FINLAB_OPERATIONAL"
                )
            if isinstance(exc, FinLabConfigError):
                return ProviderFailure(FailureKind.WORK_FAILED, code="MAINTENANCE_FINLAB_CONFIG")
        return PASSTHROUGH

    def pending_shared_fetch(self, dataset_key: str, trade_date: date) -> bool:
        if dataset_key in INTRADAY_DATASETS or self.panel_tables(dataset_key):
            return False
        return (dataset_key, trade_date) not in self.bundles

    def member_outcome(self, exc: BaseException) -> tuple[str, str | None] | None:
        # One symbol's values failing the mapper never reject the shared tables.
        if isinstance(exc, FinLabPanelMappingError):
            return ("invalid", "row_structure_invalid")
        if isinstance(exc, FinLabPayloadError) and not isinstance(exc, FinLabTargetNotReadyError):
            return ("invalid", "row_structure_invalid")
        return super().member_outcome(exc)

    def member_retry(self, exc: BaseException) -> bool:
        # One symbol's SDK error, malformed reply, local OS error, or a partition the
        # manifest lists but has not built: the same answers Full daily retries per
        # member (see ``classify``). FinLab not having verified the date stays date-wide.
        return self._member_own(exc)

    def diagnostic(self, exc: BaseException) -> dict[str, Any] | None:
        if isinstance(exc, FinLabValueError):
            return {"category": f"finlab_value:{exc.code}"}
        if isinstance(exc, FinLabOperationalError):
            return {"category": f"finlab_sdk:{exc.code}"}
        return None


def _persist_all(
    context: AcquisitionContext, provider_symbol: str, objects: Sequence[tuple[bytes, str]]
) -> list[RawObject]:
    """Store ``(bytes, payload format)`` raw objects at once; results keep their order.

    Each object is its own content-addressed upload, so their order never matters to
    R2; any failure is raised after the others have finished.
    """
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    def persist(raw: bytes, payload_format: str) -> RawObject:
        if payload_format == "json":
            return context.persist(raw, provider_symbol)
        return context.persist(raw, provider_symbol, payload_format=payload_format)

    with rpc_timing.timed("step month_persist"):
        with ThreadPoolExecutor(max_workers=FINLAB_MONTH_PERSIST_PARALLEL) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, persist, raw, payload_format)
                for raw, payload_format in objects
            ]
        return [future.result() for future in futures]
