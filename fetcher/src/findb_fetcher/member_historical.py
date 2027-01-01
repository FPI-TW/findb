"""Historical dates of a frozen Full release cohort, acquired member by member.

Twelve Data and FinLab historical items whose request froze each date's Full
release use the same provider adapters as Full daily: the same provider
symbols, instrument types, identity checks, one five-table download per date
for FinLab and, for Twelve Data, one comma-separated request for up to 50
members still to acquire. A deterministic one-member failure becomes that member's
evidence; a failure that is one member's own and transient (a FinLab intraday
symbol's SDK error) retries that member after the others, and only shared or
transient failures retry the date. Each member's
prepared body, receipt and outcome are journaled under the fenced owner, so a
reclaimed date replays them without acquiring or delivering again.

A member the provider serves no row for may still be proven no-data by an official
feed the adapter names, such as Nasdaq's trade halts for US equities (#593): the
feed is read once per date and cited from Raw R2, as in Full daily.

A delivered member's run is read back only after the next members are delivered,
so normalization overlaps acquisition instead of holding each member. The backlog
of unread runs is bounded, which keeps a deferred date cheap to resume.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

import httpx

from findb_fetcher import rpc_timing
from findb_fetcher.client import (
    SourceAPIClient,
    SourceAPIResponseError,
    SourceAPITransportError,
)
from findb_fetcher.config import FetcherConfig
from findb_fetcher.contracts import ContractRegistry
from findb_fetcher.execution_metadata import historical_feed
from findb_fetcher.factset_eod import completion_status
from findb_fetcher.failure_diagnostic import failure_diagnostic
from findb_fetcher.full_market_errors import ReadinessBlockedError
from findb_fetcher.full_market_state import FULL_WORK_FAILURE_BREAKER, QuotaBlockedError
from findb_fetcher.full_market_universe import (
    MAX_SNAPSHOT_BYTES,
    NASDAQ_HALTS_URL,
    TWELVE_DATA_NASDAQ_LISTINGS_URL,
    canonical_bytes,
    checksum,
)
from findb_fetcher.historical_backfill import (
    HistoricalRunResult,
    HistoricalWorkDeferredError,
    HistoricalWorkItem,
)
from findb_fetcher.provider_adapters import AcquisitionContext, ProviderAdapter, adapter_for
from findb_fetcher.provider_work import (
    ProviderWorkAcquisitionStopped,
    ProviderWorkSourceUnavailableError,
    active,
)
from findb_fetcher.raw_storage import (
    R2RawPayloadStore,
    RawObject,
    RawPayloadFormat,
    RawPayloadStore,
    RawStorageConfig,
    attach_raw_object,
)
from findb_fetcher.run_confirmation import UNCONFIRMED_WINDOW, terminal_run

FULL_RELEASE_COHORT = "full_release"
# One release, current when the request was made, frozen for every date of it.
CURRENT_RELEASE_COHORT = "current_hkex"
# Native acquisitions per member, and per shared date table, before giving up.
MEMBER_ATTEMPTS = 5
# The pause before members whose own failure left attempts are asked again.
MEMBER_RETRY_DELAY_SECONDS = 10
# One timing line per interval during a long date, in the Full daily format.
TIMING_INTERVAL_SECONDS = 60
_JOURNAL = "member-historical:"
# A month backfill (#731) delivers each member's month at once: ``intraday_partition.v2``.
MONTH_GRANULARITY = "month"
MONTH_CONTRACT_VERSION = 2
# The account's daily usage a month backfill leaves for daily delivery and both
# environments (the Owner's choice, #731); it stops above the rest until the reset.
MONTH_QUOTA_RESERVE_MB = 1000
# Members acquired between two reads of the account's usage.
MONTH_QUOTA_CHECK_MEMBERS = 25
# Members acquired before a month yields its lane, so daily work queued meanwhile
# runs first; the month resumes from its journal right after.
MONTH_YIELD_MEMBERS = 200
MONTH_YIELD_DELAY_SECONDS = 5
# Official feeds a historical date may read, only as a member's no-data evidence (#593).
# Twelve Data's Nasdaq directory names the listing of a symbol it lists twice.
EVIDENCE_SNAPSHOT_URLS = frozenset({NASDAQ_HALTS_URL, TWELVE_DATA_NASDAQ_LISTINGS_URL})


def _require_open_round(owner) -> None:
    """A recovered closed round only drains its prepared members; new I/O waits.

    The round closed before its settlement became durable (a stop or crash after the
    close commit). Source refuses acquisition on it, so a member still to be fetched
    retries in the next attempt instead of failing the round's recovery.
    """
    if owner.work.get("state") in {"closed", "draining"}:
        raise HistoricalWorkDeferredError(
            "closed historical round resumes in a new attempt", reason="round_closed"
        )


class _MemberRetryError(Exception):
    """One member's own transient failure; it keeps its attempts while the others go on."""

    def __init__(self, diagnostic: dict[str, Any]) -> None:
        super().__init__("historical member retry")
        self.diagnostic = diagnostic


@dataclass(frozen=True, slots=True)
class _Accepted:
    """A delivered member whose run has not been read back yet."""

    prepared: Any
    run_id: UUID


def full_release_cohort(item: HistoricalWorkItem) -> bool:
    """The item froze its date's Full release; otherwise the legacy executor runs."""
    snapshot = item.universe_snapshot
    return isinstance(snapshot, dict) and snapshot.get("cohort") == FULL_RELEASE_COHORT


def month_item(item: HistoricalWorkItem) -> bool:
    """One calendar month of an intraday feed, delivered a member's month at a time."""
    snapshot = item.universe_snapshot
    return (
        isinstance(snapshot, dict)
        and snapshot.get("granularity") == MONTH_GRANULARITY
        and isinstance(snapshot.get("month"), dict)
    )


def current_release_cohort(item: HistoricalWorkItem) -> bool:
    """The request froze the release current at its creation for all its dates."""
    snapshot = item.universe_snapshot
    return isinstance(snapshot, dict) and snapshot.get("cohort") == CURRENT_RELEASE_COHORT


# A row Backend's split checks rejected settles with that check's reason (#606);
# every other rejected row is one whose structure Backend could not accept.
_INVALID_REASONS = {
    "SPLIT_UNVERIFIED": "split_unverified",
    "PRICE_JUMP_WITHOUT_SPLIT": "price_jump",
}


def _invalid_reason(terminal: Any) -> str:
    reasons = {
        _INVALID_REASONS[name]
        for name in getattr(terminal, "dq_error_types", ())
        if name in _INVALID_REASONS
    }
    return reasons.pop() if len(reasons) == 1 else "row_structure_invalid"


class MemberHistoricalRunner:
    def __init__(
        self,
        provider: str,
        *,
        delivery: Any,
        raw_store: RawPayloadStore,
        http: httpx.Client | None = None,
        adapter: ProviderAdapter | None = None,
        limits: dict[str, Any] | None = None,
    ) -> None:
        from findb_fetcher.platform_limits import limits as platform_limits

        self.provider = provider
        self.delivery, self.raw_store = delivery, raw_store
        self.http = http or httpx.Client(timeout=30)
        self.owns_http = http is None
        self.adapter = adapter or adapter_for(provider)
        self.limits = limits or platform_limits(provider)
        self._shared_raw: RawObject | None = None
        # Provider symbol -> the shared batch response it was served from (Twelve Data).
        self._batch_raw: dict[str, RawObject] = {}
        self._batch_symbols: tuple[str, ...] = ()
        # Official evidence feeds read for the owned date: url -> (body, raw object).
        self._evidence: dict[str, tuple[bytes, RawObject]] = {}
        self._timing: dict[str, Any] = {"item_id": None, "since": 0.0, "members": 0}

    @classmethod
    def from_env(cls, provider: str) -> MemberHistoricalRunner:
        config = FetcherConfig.from_env()
        return cls(
            provider,
            delivery=SourceAPIClient(config, ContractRegistry(config.contracts_dir)),
            raw_store=R2RawPayloadStore(RawStorageConfig.from_env()),
        )

    def close(self) -> None:
        self.adapter.close()
        if self.owns_http:
            self.http.close()
        close = getattr(self.delivery, "close", None)
        if callable(close):
            close()

    def run(self, item: HistoricalWorkItem) -> HistoricalRunResult:
        owner = active()
        snapshot = item.universe_snapshot
        if (
            owner is None
            or item.provider != self.provider
            or owner.work["stable_key"] != f"historical:{item.item_id}"
            or not isinstance(snapshot, dict)
            or not (
                full_release_cohort(item)
                and snapshot.get("trade_date") == item.trade_date.isoformat()
                or current_release_cohort(item)
            )
            or not snapshot.get("members")
        ):
            raise ValueError("historical Full release cohort or owner is unavailable")
        feed = historical_feed(item.provider, item.dataset_key)
        contract = feed["contract"]
        month = month_item(item)
        if month:
            feed = {**feed, "contract": {**contract, "current_version": MONTH_CONTRACT_VERSION}}
            contract = feed["contract"]
        members = sorted(snapshot["members"], key=lambda member: member["member_key"])
        # Later lists' members the date's list lacks: requested, never expected.
        supplementary = sorted(
            snapshot.get("supplementary") or [], key=lambda member: member["member_key"]
        )
        owner.freeze(
            {
                "mode": "canonical",
                "contract": {
                    "schema_id": contract["schema_id"],
                    "schema_version": contract["current_version"],
                },
                "universe_release_id": snapshot["release_id"],
                "members": [
                    {
                        "key": member["member_key"],
                        "source_symbol": member["provider_symbol"],
                        "mapping_status": member["mapping_status"],
                    }
                    for member in members
                ],
                **(
                    {
                        "supplementary": [
                            {
                                "key": member["member_key"],
                                "source_symbol": member["provider_symbol"],
                            }
                            for member in supplementary
                        ]
                    }
                    if supplementary
                    else {}
                ),
            }
        )
        if month:
            return self._run_month(owner, item, feed, members)
        self._official = (
            owner.request("official-status")["statuses"]
            if item.dataset_key == "hk_equity_fmp_eod"
            else {}
        )
        cohort = [*members, *supplementary]
        # The shared native observation (FinLab bundle) a member failure may cite.
        self._shared_raw = None
        self._batch_raw, self._batch_symbols = {}, ()
        self._evidence = {}
        self._timing = {"item_id": str(item.item_id), "since": time.monotonic(), "members": 0}
        rpc_timing.drain()
        outcomes: dict[str, dict[str, Any]] = {}
        accepted: dict[str, _Accepted] = {}
        dispatch_before = owner.dispatch_observations
        try:
            try:
                expected = {member["member_key"] for member in members}
                pending = cohort
                while pending:
                    retry: list[dict] = []
                    # Members in a row failing for a reason claimed as their own.
                    streak = 0
                    for member in pending:
                        try:
                            step = self._member(owner, item, feed, member, cohort)
                        except _MemberRetryError as exc:
                            # Its attempt is spent; it is asked again after the others,
                            # until its attempts run out and it is missing. A run of
                            # them points at the provider and retries the date instead.
                            retry.append(member)
                            streak += 1
                            if streak >= FULL_WORK_FAILURE_BREAKER:
                                raise HistoricalWorkDeferredError(
                                    "historical provider retry",
                                    reason="provider_retry",
                                    diagnostic=exc.diagnostic,
                                ) from None
                            continue
                        except SourceAPIResponseError as exc:
                            # Source refuses a requested supplement row; members never
                            # wait on it.
                            if member["member_key"] in expected or not _refusal(exc):
                                raise
                            step = {"member_key": member["member_key"], "outcome": "refused"}
                            owner.journal.response(
                                _JOURNAL + "outcome:" + member["member_key"],
                                canonical_bytes(step),
                            )
                        streak = 0
                        if isinstance(step, _Accepted):
                            accepted[member["member_key"]] = step
                        else:
                            outcomes[member["member_key"]] = step
                        while len(accepted) > UNCONFIRMED_WINDOW:
                            oldest = next(iter(accepted))
                            outcomes[oldest] = self._confirm(owner, oldest, accepted.pop(oldest))
                        self._timing["members"] += 1
                        self._log_timing()
                    pending = retry
                    if pending:
                        time.sleep(MEMBER_RETRY_DELAY_SECONDS)
                # Served symbols outside every frozen list, once the cohort is done. A
                # date that fetches only its gaps or chosen symbols (#827) narrowed
                # its list to them, so every other served symbol would look unlisted
                # and be written again; such a date delivers its selection only.
                if snapshot.get("selection") is None:
                    accepted.update(self._unlisted(owner, item, feed, cohort))
            finally:
                # Native tables never outlive the owned date.
                self.adapter.reset()
            for key, run in accepted.items():
                outcomes[key] = self._confirm(owner, key, run)
        finally:
            self._log_timing(final=True)
            if owner.dispatch_observations != dispatch_before:
                # Paths that fetch no table read the account's usage once per date,
                # as Full daily does once per round (FinLab intraday, #601).
                self.adapter.round_finished(item.dataset_key)
        evidence = {
            "version": 2,
            "schema_id": contract["schema_id"],
            "schema_version": contract["current_version"],
            "trade_date": item.trade_date.isoformat(),
            "item_id": str(item.item_id),
            "request_id": str(item.request_id),
            "members": [outcomes[member["member_key"]] for member in members],
        }
        return HistoricalRunResult(None, evidence, completion_status(evidence))

    def _run_month(
        self, owner, item: HistoricalWorkItem, feed: dict, members: list[dict]
    ) -> HistoricalRunResult:
        """Deliver each member's month at once, then report every member's outcome.

        A member's frozen days it already has are skipped; FinLab's answers about
        the rest decide it (the Owner's choice for history, #731). The month reads
        the account's usage as it goes and stops while it is above the reserve, and
        yields its lane after a run of members so daily work queued meanwhile runs.
        """
        snapshot = item.universe_snapshot
        assert isinstance(snapshot, dict)
        month = snapshot["month"]
        days = [date.fromisoformat(day) for day in month["days"]]
        window = (date.fromisoformat(month["start"]), date.fromisoformat(month["end"]))
        stored = month.get("stored") or {}
        self._evidence = {}
        self._timing = {"item_id": str(item.item_id), "since": time.monotonic(), "members": 0}
        rpc_timing.drain()
        outcomes: dict[str, dict[str, Any]] = {}
        accepted: dict[str, _Accepted] = {}
        acquired = 0
        checked: int | None = None
        dispatch_before = owner.dispatch_observations
        try:
            try:
                pending = members
                while pending:
                    retry: list[dict] = []
                    streak = 0
                    for member in pending:
                        key = member["member_key"]
                        due = self._month_member_due(owner, key)
                        if due and acquired >= MONTH_YIELD_MEMBERS:
                            self._settle_accepted(owner, accepted, outcomes)
                            raise HistoricalWorkDeferredError(
                                "historical month yields its lane",
                                reason="month_yield",
                                retry_after=MONTH_YIELD_DELAY_SECONDS,
                            )
                        if due and (
                            checked is None or acquired - checked >= MONTH_QUOTA_CHECK_MEMBERS
                        ):
                            self._month_quota(owner, item, accepted, outcomes)
                            checked = acquired
                        try:
                            step, fetched = self._month_member(
                                owner, item, feed, member, members, days, window, stored
                            )
                        except _MemberRetryError as exc:
                            acquired += 1
                            retry.append(member)
                            streak += 1
                            if streak >= FULL_WORK_FAILURE_BREAKER:
                                raise HistoricalWorkDeferredError(
                                    "historical provider retry",
                                    reason="provider_retry",
                                    diagnostic=exc.diagnostic,
                                ) from None
                            continue
                        streak = 0
                        acquired += fetched
                        if isinstance(step, _Accepted):
                            accepted[key] = step
                        else:
                            outcomes[key] = step
                        while len(accepted) > UNCONFIRMED_WINDOW:
                            oldest = next(iter(accepted))
                            outcomes[oldest] = self._confirm(owner, oldest, accepted.pop(oldest))
                        self._timing["members"] += 1
                        self._log_timing()
                    pending = retry
                    if pending:
                        time.sleep(MEMBER_RETRY_DELAY_SECONDS)
            finally:
                self.adapter.reset()
            self._settle_accepted(owner, accepted, outcomes)
        finally:
            self._log_timing(final=True)
            if owner.dispatch_observations != dispatch_before:
                self.adapter.round_finished(item.dataset_key)
        contract = feed["contract"]
        evidence = {
            "version": 2,
            "schema_id": contract["schema_id"],
            "schema_version": contract["current_version"],
            "trade_date": item.trade_date.isoformat(),
            "item_id": str(item.item_id),
            "request_id": str(item.request_id),
            "members": [outcomes[member["member_key"]] for member in members],
        }
        return HistoricalRunResult(None, evidence, completion_status(evidence))

    def _settle_accepted(
        self, owner, accepted: dict[str, _Accepted], outcomes: dict[str, dict[str, Any]]
    ) -> None:
        """Read back every delivered member's run, so each outcome is journaled."""
        for key in list(accepted):
            outcomes[key] = self._confirm(owner, key, accepted.pop(key))

    @staticmethod
    def _month_member_due(owner, key: str) -> bool:
        """Whether the member still has provider work to do in this month."""
        return (
            owner.journal.response(_JOURNAL + "outcome:" + key) is None
            and owner.journal.response(_JOURNAL + "receipt:" + key) is None
        )

    def _month_quota(
        self,
        owner,
        item: HistoricalWorkItem,
        accepted: dict[str, _Accepted],
        outcomes: dict[str, dict[str, Any]],
    ) -> None:
        """Stop the month while the account's usage is above the reserve (#731)."""
        read = getattr(self.adapter, "account_usage", None)
        usage = read(item.dataset_key) if callable(read) else None
        if usage is None or usage["used_mb"] < usage["limit_mb"] - MONTH_QUOTA_RESERVE_MB:
            return
        self._settle_accepted(owner, accepted, outcomes)
        raise HistoricalWorkDeferredError(
            "historical month waits for the account's quota reset",
            reason="provider_quota_reserve",
            retry_after=max(60, int(usage["resets_in_seconds"])),
        )

    def _month_member(
        self,
        owner,
        item: HistoricalWorkItem,
        feed: dict,
        member: dict,
        cohort: list[dict],
        days: list[date],
        window: tuple[date, date],
        stored: dict[str, list[str]],
    ) -> tuple[dict[str, Any] | _Accepted, bool]:
        """One member's month: its journaled outcome, its delivery, or a new acquisition.

        The flag says whether the provider was asked this time.
        """
        key = member["member_key"]
        saved = owner.journal.response(_JOURNAL + "outcome:" + key)
        if saved is not None:
            return json.loads(saved), False
        job_key = "historical-member:" + key
        restored = owner.restore(job_key=job_key)
        if len(restored) > 1:
            raise ValueError("historical prepared member identity is ambiguous")
        if restored:
            return self._deliver(owner, key, job_key, json.loads(restored[0])), False
        have = set(stored.get(key, []))
        todo = [day for day in days if day.isoformat() not in have]
        step: dict[str, Any] | _Accepted
        if member.get("mapping_status", "mapped") != "mapped":
            step = {"member_key": key, "outcome": "mapping_gap"}
        elif not todo:
            # Every day of the month to fetch is already stored.
            step = {"member_key": key, "outcome": "data"}
        else:
            step = self._acquire_month(owner, item, feed, member, cohort, todo, window, bool(have))
            if isinstance(step, _Accepted):
                return step, True
            owner.journal.response(_JOURNAL + "outcome:" + key, canonical_bytes(step))
            return step, True
        owner.journal.response(_JOURNAL + "outcome:" + key, canonical_bytes(step))
        return step, False

    def _acquire_month(
        self,
        owner,
        item: HistoricalWorkItem,
        feed: dict,
        member: dict,
        cohort: list[dict],
        days: list[date],
        window: tuple[date, date],
        has_stored: bool,
    ) -> dict[str, Any] | _Accepted:
        _require_open_round(owner)
        key = member["member_key"]
        operation = _JOURNAL + "member:" + key
        try:
            owner.journal.reserve_attempt(operation, MEMBER_ATTEMPTS)
        except ValueError:
            # Its own failures are exhausted; the month continues without it.
            return {"member_key": key, "outcome": "missing"}
        dispatch_before = owner.dispatch_observations
        acquire = getattr(self.adapter, "acquire_month", None)
        if not callable(acquire):
            raise ReadinessBlockedError("provider has no month backfill")
        try:
            with rpc_timing.timed("step provider_acquire"):
                result = acquire(member, self._context(item, feed, cohort, []), days, window)
        except (ProviderWorkAcquisitionStopped, ProviderWorkSourceUnavailableError):
            if owner.dispatch_observations == dispatch_before:
                owner.journal.release_wait_attempt(operation)
            raise
        except QuotaBlockedError as exc:
            if exc.quota_wait and not exc.dispatched:
                if owner.dispatch_observations == dispatch_before:
                    owner.journal.release_wait_attempt(operation)
            raise HistoricalWorkDeferredError(
                "historical provider quota wait",
                reason="provider_quota_wait",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        except Exception as exc:
            if self.adapter.member_retry(exc):
                raise _MemberRetryError(failure_diagnostic(self.adapter, exc)) from None
            raise HistoricalWorkDeferredError(
                "historical provider retry",
                reason="provider_retry",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        if result.request is None:
            # FinLab holds no partition for any day asked; days already stored still
            # make the member's month data.
            if has_stored:
                return {"member_key": key, "outcome": "data"}
            return {
                "member_key": key,
                "outcome": "no_data",
                "raw": {"ref": result.evidence.ref, "sha256": result.evidence.sha256},
            }
        request = result.request
        identity = checksum(
            canonical_bytes(
                {"item": str(item.item_id), "member": key, "rows": request["payload"]["data"]}
            )
        )
        request["request_key"] = f"historical:{identity}"
        request["idempotency_key"] = f"historical:{identity}"
        if len(canonical_bytes(request)) >= 1024 * 1024:
            raise ReadinessBlockedError("prepared Source body exceeds byte bound")
        return self._deliver(owner, key, "historical-member:" + key, request)

    def _unlisted(
        self, owner, item: HistoricalWorkItem, feed: dict, cohort: list[dict]
    ) -> dict[str, _Accepted]:
        """Deliver the date's served rows outside its lists; never member evidence."""
        done = _JOURNAL + "unlisted:done"
        if owner.journal.response(done) is not None:
            return {}
        _require_open_round(owner)
        try:
            owner.journal.reserve_attempt(_JOURNAL + "unlisted", MEMBER_ATTEMPTS)
        except ValueError:
            # Transient failures are exhausted; the members never wait on unlisted rows.
            owner.journal.response(done, b"{}")
            return {}
        dispatch_before = owner.dispatch_observations
        try:
            with rpc_timing.timed("step unlisted_acquire"):
                results = self.adapter.unlisted_requests(self._context(item, feed, cohort, []))
        except (ProviderWorkAcquisitionStopped, ProviderWorkSourceUnavailableError):
            if owner.dispatch_observations == dispatch_before:
                owner.journal.release_wait_attempt(_JOURNAL + "unlisted")
            raise
        except QuotaBlockedError as exc:
            if exc.quota_wait and not exc.dispatched:
                if owner.dispatch_observations == dispatch_before:
                    owner.journal.release_wait_attempt(_JOURNAL + "unlisted")
            raise HistoricalWorkDeferredError(
                "historical provider quota wait",
                reason="provider_quota_wait",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        except Exception as exc:
            raise HistoricalWorkDeferredError(
                "historical provider retry",
                reason="provider_retry",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        accepted: dict[str, _Accepted] = {}
        day = item.trade_date.isoformat()
        for symbol, result in results:
            key = "unlisted:" + symbol
            if owner.journal.response(_JOURNAL + "outcome:" + key) is not None:
                continue
            request, stored = result.request, result.raw_object
            assert request is not None and stored is not None
            request["payload"]["batch"].update(
                data_date=day,
                delivery_mode="backfill",
                coverage_start_date=day,
                coverage_end_date=day,
            )
            identity = checksum(
                canonical_bytes(
                    {
                        "item": str(item.item_id),
                        "unlisted": symbol,
                        "rows": request["payload"]["data"],
                    }
                )
            )
            request["request_key"] = f"historical:{identity}"
            request["idempotency_key"] = f"historical:{identity}"
            attach_raw_object(request, stored)
            try:
                accepted[key] = self._deliver(owner, key, "historical-unlisted:" + symbol, request)
            except SourceAPIResponseError as exc:
                if not _refusal(exc):
                    raise
                # The refusal is this symbol's outcome; the other unlisted rows continue.
                owner.journal.response(
                    _JOURNAL + "outcome:" + key, canonical_bytes({"refused": exc.status_code})
                )
        owner.journal.response(_JOURNAL + "unlisted:done", b"{}")
        return accepted

    def _log_timing(self, *, final: bool = False) -> None:
        """Log ``{route template or step: [count, total_ms]}`` once a minute and at the end.

        Diagnostics only, in the Full daily ``delivery_timing`` shape; ``members`` counts
        the members acquired or delivered in the interval.
        """
        elapsed = time.monotonic() - self._timing["since"]
        if not final and elapsed < TIMING_INTERVAL_SECONDS:
            return
        print(
            json.dumps(
                {
                    "delivery_timing": {
                        "item_id": self._timing["item_id"],
                        "members": self._timing["members"],
                        "seconds": round(elapsed, 3),
                        "final": final,
                        "timing": rpc_timing.drain(),
                    }
                },
                separators=(",", ":"),
            ),
            flush=True,
        )
        self._timing.update(since=time.monotonic(), members=0)

    def _context(
        self,
        item: HistoricalWorkItem,
        feed: dict,
        cohort: list[dict],
        persisted: list[RawObject],
    ) -> AcquisitionContext:
        now = datetime.now(timezone.utc)
        bound = int(self.limits["max_response_bytes"])

        def observe(size: int, *, declared: int = 0) -> None:
            # Account usage is recorded by the acquisition boundary; enforce the bound.
            if max(size, declared) > bound:
                raise ReadinessBlockedError("provider response exceeds transport size bound")

        def snapshot(url: str, *, provider_response: bool = False) -> bytes:
            if url not in EVIDENCE_SNAPSHOT_URLS:
                raise ReadinessBlockedError("historical acquisition reads no official snapshot")
            return self._evidence_snapshot(url, item.dataset_key, bound)

        return AcquisitionContext(
            dataset_key=item.dataset_key,
            trade_date=item.trade_date,
            fetched_at=now,
            feed=feed,
            delivery={
                "slot_id": feed["delivery"]["slot_id"],
                "scheduled_for": now.isoformat(),
                "target_data_date": item.trade_date.isoformat(),
                "work_item_id": f"historical:{item.item_id}",
            },
            contract=feed["contract"],
            limits=self.limits,
            http=self.http,
            persist=lambda raw, symbol, **kwargs: self._recorded_batch(
                symbol, _recorded(persisted, self._persist(raw, item.dataset_key, symbol, **kwargs))
            ),
            observe_response=observe,
            rate_limited=lambda: None,
            snapshot=snapshot,
            cohort=cohort,
            max_object_bytes=getattr(self.raw_store, "max_object_bytes", None),
        )

    def _evidence_snapshot(self, url: str, dataset: str, bound: int) -> bytes:
        """One governed read of an official evidence feed per owned date, kept in Raw R2."""
        from findb_fetcher.acquisition import http_acquisition
        from findb_fetcher.http_response import read_identity_response

        cached = self._evidence.get(url)
        if cached is not None:
            return cached[0]
        with (
            http_acquisition(self.provider, self.http, url=url) as (operation, extensions),
            self.http.stream(
                "GET", url, headers={"Accept-Encoding": "identity"}, extensions=extensions
            ) as response,
        ):
            if response.status_code == 429:
                operation.rate_limited(response.headers.get("Retry-After"))
            if response.status_code != 200:
                raise ReadinessBlockedError(
                    f"official evidence feed unavailable: HTTP {response.status_code}"
                )
            body = read_identity_response(response, bound=min(bound, MAX_SNAPSHOT_BYTES))
        stored = self._persist(body, dataset, "official_universe")
        self._evidence[url] = (body, stored)
        return body

    def _official_no_data(
        self,
        item: HistoricalWorkItem,
        feed: dict,
        member: dict,
        cohort: list[dict],
    ) -> dict[str, Any] | None:
        """The member's no-data outcome when an official feed proves it, else None.

        As in Full daily, a feed that cannot be read or parsed proves nothing and the
        member stays a gap; only a stop or a quota wait leaves the date for later.
        """
        context = self._context(item, feed, cohort, [])
        try:
            evidence = self.adapter.no_data_evidence(member, context)
        except (ProviderWorkAcquisitionStopped, ProviderWorkSourceUnavailableError):
            raise
        except QuotaBlockedError as exc:
            raise HistoricalWorkDeferredError(
                "historical evidence quota wait",
                reason="evidence_quota_wait",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        except Exception:
            return None
        if evidence is None:
            return None
        _, stored = self._evidence[evidence["url"]]
        return {
            "member_key": member["member_key"],
            "outcome": "no_data",
            "raw": {"ref": stored.ref, "sha256": stored.sha256},
        }

    def _recorded_batch(self, symbol: str, stored: RawObject) -> RawObject:
        # A shared batch response is the lineage of every symbol it was requested for.
        if symbol == "batch":
            self._batch_raw.update(dict.fromkeys(self._batch_symbols, stored))
        return stored

    def _batch_candidates(
        self, owner, member: dict, cohort: list[dict], dataset_key: str
    ) -> Callable[[], tuple[str, ...]] | None:
        """Later cohort members this date still acquires, for one shared provider request.

        Mirrors Full daily: only members without a journaled outcome or receipt qualify,
        so a replayed date never fetches a delivered member again.
        """
        from findb_fetcher.full_market_runtime import _batch_limit

        limit = _batch_limit(self.adapter, dataset_key)
        if limit < 2:
            return None

        def candidates() -> tuple[str, ...]:
            keys = [row["member_key"] for row in cohort]
            symbols = [member["provider_symbol"]]
            for other in cohort[keys.index(member["member_key"]) + 1 :]:
                key = other["member_key"]
                if (
                    other.get("mapping_status", "mapped") != "mapped"
                    or owner.journal.response(_JOURNAL + "outcome:" + key) is not None
                    or owner.journal.response(_JOURNAL + "receipt:" + key) is not None
                ):
                    continue
                symbols.append(other["provider_symbol"])
                if len(symbols) == limit:
                    break
            self._batch_symbols = tuple(dict.fromkeys(symbols))
            return self._batch_symbols

        return candidates

    def _persist(
        self, raw: bytes, dataset: str, symbol: str, *, payload_format: RawPayloadFormat = "json"
    ) -> RawObject:
        stored = self.raw_store.persist(
            raw,
            dataset_key=dataset,
            source_symbol=symbol.replace("|", ":"),
            provider=self.provider,
            payload_format=payload_format,
        )
        if stored.sha256 != checksum(raw) or stored.size_bytes != len(raw):
            raise ReadinessBlockedError("R2 raw persistence identity differs from acquired bytes")
        return stored

    def _member(
        self,
        owner,
        item: HistoricalWorkItem,
        feed: dict,
        member: dict,
        cohort: list[dict],
    ) -> dict[str, Any] | _Accepted:
        key = member["member_key"]
        hk_gap = (
            item.dataset_key == "hk_equity_fmp_eod"
            and current_release_cohort(item)
            and member["mapping_status"] == "gap"
        )
        saved = owner.journal.response(_JOURNAL + "outcome:" + key)
        if saved is not None:
            outcome = json.loads(saved)
            # Older HK workers checked trading status and ticker syntax before
            # mapping. Replay only their two pre-dispatch results from the frozen
            # mapping, without replacing the journal or a delivered row's DQ.
            if (
                hk_gap
                and outcome
                in (
                    {"member_key": key, "outcome": "missing"},
                    {"member_key": key, "outcome": "invalid", "reason": "row_structure_invalid"},
                )
                and owner.journal.response(_JOURNAL + "receipt:" + key) is None
            ):
                return {"member_key": key, "outcome": "mapping_gap"}
            return outcome
        job_key = "historical-member:" + key
        restored = owner.restore(job_key=job_key)
        if len(restored) > 1:
            raise ValueError("historical prepared member identity is ambiguous")
        if restored:
            return self._deliver(owner, key, job_key, json.loads(restored[0]))
        if hk_gap:
            step: dict[str, Any] | _Accepted = {"member_key": key, "outcome": "mapping_gap"}
        else:
            step = self._acquire(owner, item, feed, member, cohort, key, job_key)
        if not isinstance(step, _Accepted):
            owner.journal.response(_JOURNAL + "outcome:" + key, canonical_bytes(step))
        return step

    def _acquire(
        self,
        owner,
        item: HistoricalWorkItem,
        feed: dict,
        member: dict,
        cohort: list[dict],
        key: str,
        job_key: str,
    ) -> dict[str, Any] | _Accepted:
        _require_open_round(owner)
        if item.dataset_key == "hk_equity_fmp_eod" and self._official.get(key) not in {
            "traded",
            "historical_unverified",
        }:
            # Backend resolves quiet members from its own evidence; pending quotes remain gaps.
            return {"member_key": key, "outcome": "missing"}
        # A shared native table spends one date budget, never one per member.
        shared = self.adapter.pending_shared_fetch(item.dataset_key, item.trade_date)
        operation = (
            _JOURNAL + "shared:" + item.trade_date.isoformat()
            if shared
            else _JOURNAL + "member:" + key
        )
        try:
            owner.journal.reserve_attempt(operation, MEMBER_ATTEMPTS)
        except ValueError:
            if operation.startswith(_JOURNAL + "shared:"):
                raise
            # Transient member failures are exhausted; the date continues without it.
            return {"member_key": key, "outcome": "missing"}
        dispatch_before = owner.dispatch_observations
        persisted: list[RawObject] = []
        try:
            try:
                context = self._context(item, feed, cohort, persisted)
                candidates = self._batch_candidates(owner, member, cohort, item.dataset_key)
                if candidates is not None:
                    context = replace(context, batch_candidates=candidates)
                with rpc_timing.timed("step provider_acquire"):
                    result = self.adapter.acquire(member, context)
            finally:
                if shared and persisted:
                    self._shared_raw = persisted[0]
        except (ProviderWorkAcquisitionStopped, ProviderWorkSourceUnavailableError):
            if owner.dispatch_observations == dispatch_before:
                owner.journal.release_wait_attempt(operation)
            raise
        except QuotaBlockedError as exc:
            if exc.quota_wait and not exc.dispatched:
                if owner.dispatch_observations == dispatch_before:
                    owner.journal.release_wait_attempt(operation)
            raise HistoricalWorkDeferredError(
                "historical provider quota wait",
                reason="provider_quota_wait",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        except Exception as exc:
            deterministic = self.adapter.member_outcome(exc)
            if deterministic is not None:
                outcome, reason = deterministic
                if (outcome, reason) == ("missing", "no_source_row"):
                    proven = self._official_no_data(item, feed, member, cohort)
                    if proven is not None:
                        return proven
                # Cite the member's own raw response, else the shared batch or table
                # it was read from.
                raw = (
                    persisted[-1]
                    if persisted
                    else self._batch_raw.get(member["provider_symbol"], self._shared_raw)
                )
                return {
                    "member_key": key,
                    "outcome": outcome,
                    "reason": reason,
                    **({"raw": {"ref": raw.ref, "sha256": raw.sha256}} if raw else {}),
                }
            if self.adapter.member_retry(exc):
                raise _MemberRetryError(failure_diagnostic(self.adapter, exc)) from None
            # Rate limits, outages, an unpublished date or an SDK failure retry the
            # date later; the reserved attempt bounds how often this operation runs.
            raise HistoricalWorkDeferredError(
                "historical provider retry",
                reason="provider_retry",
                diagnostic=failure_diagnostic(self.adapter, exc),
            ) from None
        if result.no_trade is not None:
            if result.raw_object is None:
                raise ReadinessBlockedError("no-trade evidence lacks its raw observation")
            if result.unconfirmed is not None:
                # A claim only Source can corroborate (FinLab held no partition): it is
                # missing with its observation, and Source accepts it as no trade when
                # the same day's daily bar explains it.
                return {
                    "member_key": key,
                    "outcome": "missing",
                    "reason": "no_source_row",
                    "raw": {"ref": result.raw_object.ref, "sha256": result.raw_object.sha256},
                }
            return {
                "member_key": key,
                "outcome": "no_data",
                "raw": {"ref": result.raw_object.ref, "sha256": result.raw_object.sha256},
            }
        request, stored = result.request, result.raw_object
        if request is None or stored is None:
            raise ReadinessBlockedError("provider acquisition produced no request")
        day = item.trade_date.isoformat()
        request["payload"]["batch"].update(
            data_date=day,
            delivery_mode="backfill",
            coverage_start_date=day,
            coverage_end_date=day,
        )
        identity = checksum(
            canonical_bytes(
                {"item": str(item.item_id), "member": key, "rows": request["payload"]["data"]}
            )
        )
        request["request_key"] = f"historical:{identity}"
        request["idempotency_key"] = f"historical:{identity}"
        attach_raw_object(request, stored)
        if len(canonical_bytes(request)) >= 1024 * 1024:
            raise ReadinessBlockedError("prepared Source body exceeds byte bound")
        return self._deliver(owner, key, job_key, request)

    def _deliver(self, owner, key: str, job_key: str, request: dict) -> _Accepted:
        try:
            prepared = self.delivery.prepare(request, job_key=job_key)
        except ProviderWorkAcquisitionStopped:
            raise HistoricalWorkDeferredError(
                "historical acquisition is suspended", reason="acquisition_suspended"
            ) from None
        receipt = _saved(
            owner,
            "receipt:" + key,
            lambda: {"run_id": str(self.delivery.deliver(prepared).run_id)},
        )
        return _Accepted(prepared, UUID(receipt["run_id"]))

    def _confirm(self, owner, key: str, accepted: _Accepted) -> dict[str, Any]:
        """Read one accepted run's row outcome, waiting only while it is still queued."""
        terminal = terminal_run(
            self.delivery, accepted.run_id, accepted.prepared, failed=owner.failed
        )
        if terminal.total_records != 1:
            raise ValueError("historical member terminal row count differs")
        if (
            terminal.status == "completed"
            and terminal.success_records == 1
            and terminal.failed_records == 0
        ):
            outcome = {"member_key": key, "outcome": "data"}
        elif terminal.failed_records == 1 and terminal.success_records == 0:
            outcome = {"member_key": key, "outcome": "invalid", "reason": _invalid_reason(terminal)}
        elif (
            terminal.status == "completed"
            and terminal.success_records == terminal.failed_records == 0
            and terminal.dataset_key == "hk_equity_fmp_eod"
            and terminal.precedence_rejected
        ):
            # No write by this work. Only Backend can credit a retained bar
            # against the gap using independent canonical evidence.
            outcome = {"member_key": key, "outcome": "missing"}
        else:
            raise ValueError("historical member normalization did not produce a row outcome")
        owner.journal.response(_JOURNAL + "outcome:" + key, canonical_bytes(outcome))
        return outcome


def _refusal(exc: SourceAPIResponseError) -> bool:
    """A definite Source refusal of one body, never an owner fence or a transient answer."""
    return (
        exc.code != "PROVIDER_WORK_FENCE"
        and exc.status_code < 500
        and exc.status_code not in {408, 429}
    )


def _recorded(persisted: list[RawObject], stored: RawObject) -> RawObject:
    persisted.append(stored)
    return stored


def _saved(owner, key: str, action: Callable[[], dict]) -> dict:
    """A successful Source side effect is replayed; a failed one keeps its budget."""
    key = _JOURNAL + key
    saved = owner.journal.response(key)
    if saved is not None:
        return json.loads(saved)
    owner.journal.reserve_attempt(key, 3)
    dispatched_before = owner.dispatch_observations
    try:
        result = action()
    except ProviderWorkSourceUnavailableError:
        if owner.dispatch_observations == dispatched_before:
            owner.journal.release_wait_attempt(key)
        raise
    except (SourceAPITransportError, httpx.TransportError) as exc:
        raise HistoricalWorkDeferredError(
            "Source delivery unavailable",
            reason="source_unavailable",
            diagnostic=failure_diagnostic(None, exc),
        ) from None
    except SourceAPIResponseError as exc:
        if exc.status_code >= 500 or exc.status_code in {408, 429}:
            raise HistoricalWorkDeferredError(
                "Source delivery unavailable",
                reason="source_unavailable",
                diagnostic=failure_diagnostic(None, exc),
            ) from None
        raise
    saved = owner.journal.response(key, canonical_bytes(result))
    assert saved is not None
    return json.loads(saved)
