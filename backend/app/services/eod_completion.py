"""Validate per-member EOD completion using this work's permanent member evidence.

Every work freezes its feed's current per-member EOD contract: a provider's
``market_eod`` or an exchange's ``exchange_daily_quote``. Historical cohorts
(dated or current release) may additionally prove a no-trade member by its raw
observation, or report a member whose provider returned no series, or that every
attempt failed to fetch, as missing; such a date settles partial. Members the
provider cannot supply are unavailable and never make a date partial: a mapping
gap, and in a current-release cohort a member no release in effect on the date
listed yet (#593). A missing member the exchange's own feed recorded halted for
the date is no-data, not a gap either. A historical intraday date freezes
``intraday_partition``: a member the provider served no partition for is no-data
when the same provider's daily bar shows it traded no board lot (#731). A
historical date's missing member the complement feed wrote is not a gap (#852).
"""

from collections.abc import Collection
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.provider_work import ProviderWork
from app.models.registry import (
    DailyDeliveryMember,
    DeliveryMemberEvidence,
    DQIssue,
    IngestionRun,
    UniverseMember,
    UniverseRelease,
)
from app.schemas.eod_completion import EODCompletionEvidence

# Contracts whose rows are one member's day each, settled member by member. An
# exchange's institutional table is its board's one member of the day; a corporate
# action calendar table (splits, dividends) its own one member of the day.
MEMBER_EOD_SCHEMAS = frozenset(
    {
        "market_eod",
        "exchange_daily_quote",
        "institutional_flow_summary",
        "institutional_flow_stock",
        "corporate_action_calendar",
    }
)
# Contracts a historical date settles member by member: the EOD ones, and an intraday
# partition, one member's day of bars or ticks (#731).
MEMBER_COMPLETION_SCHEMAS = MEMBER_EOD_SCHEMAS | {"intraday_partition"}
# Row-level DQ errors: the member's row was unusable, the delivery itself sound.
ROW_DQ_ERRORS = frozenset(
    {
        "OHLC_HIGH_CHECK",
        "OHLC_LOW_CHECK",
        "DUPLICATE_KEY",
        "DELISTED_NO_TRADE_DATE",
        "DELISTED_NO_DATE",
        "DELISTED_AFTER_DATE",
        "HK_IDENTITY_MISMATCH",
        "HK_PRICE_INVALID",
        "HKEX_NOT_TRADING",
        "HKEX_PENDING",
        "HK_OPEN_SCALE",
        "HK_T3_UNVERIFIED",
        "HK_HISTORY_INVALID",
        "HK_HISTORY_PRICE_JUMP",
        "QUOTE_HIGH_BELOW_LOW",
        "QUOTE_TURNOVER_WITHOUT_VOLUME",
        # The whole table broke a printed relation: its board member is invalid.
        "INSTITUTIONAL_TABLE_REJECTED",
        # A corporate action table broke a rule: its member is invalid (#606).
        "CORPORATE_ACTION_TABLE_REJECTED",
        # One member's day of intraday rows broke a contract rule.
        "INTRADAY_PARTITION_REJECTED",
        # A US equity bar a later split may have adjusted, not verified (#606).
        "SPLIT_UNVERIFIED",
        # A US equity jump no split explains, in an operator's backfill (#606).
        "PRICE_JUMP_WITHOUT_SPLIT",
    }
)
# The reason an invalid member may report, and the error that must stand behind it.
INVALID_REASON_ISSUES = {
    "split_unverified": "SPLIT_UNVERIFIED",
    "price_jump": "PRICE_JUMP_WITHOUT_SPLIT",
}


def month_work(work: ProviderWork) -> bool:
    """A month backfill's work: one calendar month of an intraday feed (#731)."""
    return work.kind == "historical" and (work.scope or {}).get("granularity") == "month"


def _work_dates(work: ProviderWork) -> tuple[date | None, date | None]:
    """The dates a work's runs and rows may hold: its date, or its whole month."""
    if month_work(work) and work.trade_date is not None:
        from app.schemas.ingress import month_end

        first = work.trade_date.replace(day=1)
        return first, month_end(first)
    return work.trade_date, work.trade_date


def eod_contract(work: ProviderWork) -> dict | None:
    """The feed's current per-member contract as frozen; None for other feeds."""
    from app.services.provider_metadata import catalog_feed

    feed = catalog_feed(work.provider, work.dataset_key)
    if feed is None or feed.contract.schema_id not in MEMBER_COMPLETION_SCHEMAS:
        return None
    if month_work(work):
        # A month backfill delivers whole months of an intraday feed (#731).
        return {"schema_id": feed.contract.schema_id, "schema_version": 2}
    return {"schema_id": feed.contract.schema_id, "schema_version": feed.contract.current_version}


def _historical_cohort(work: ProviderWork) -> str | None:
    from app.services.provider_metadata import historical_cohort

    return historical_cohort(work.provider, work.dataset_key) if work.kind == "historical" else None


def _scoped_raw(work: ProviderWork, member) -> bool:
    return member.raw is not None and f"/{work.provider}/{work.dataset_key}/" in member.raw.ref


async def not_yet_listed(
    db: AsyncSession, *, provider: str, dataset_key: str, trade_date, keys: set[str]
) -> set[str]:
    """Members that no release published on or before the date listed, when one applies.

    A current-release cohort can hold a listing that started after the date. Before
    the feed's first release nothing is known about the date, so nothing is excluded.
    """
    if not keys:
        return set()
    dated = (
        UniverseRelease.dataset_key == dataset_key,
        UniverseRelease.provider == provider,
        UniverseRelease.status == "published",
        UniverseRelease.effective_date <= trade_date,
    )
    if await db.scalar(select(UniverseRelease.release_id).where(*dated).limit(1)) is None:
        return set()
    listed = set(
        await db.scalars(
            select(UniverseMember.member_key)
            .join(UniverseRelease, UniverseRelease.release_id == UniverseMember.release_id)
            .where(*dated, UniverseMember.member_key.in_(sorted(keys)))
            .distinct()
        )
    )
    return keys - listed


async def unavailable_members(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    evidence: EODCompletionEvidence,
    current_release: bool,
) -> dict[str, str]:
    """Members the provider cannot supply for the date, with the reason."""
    from app.services.official_halts import rmb_counter_gaps

    unavailable = {
        row.member_key: "mapping_gap" for row in evidence.members if row.outcome == "mapping_gap"
    }
    unavailable.update(
        await rmb_counter_gaps(
            db,
            provider=provider,
            dataset_key=dataset_key,
            trade_date=evidence.trade_date,
            absent={
                row.member_key
                for row in evidence.members
                if row.outcome == "missing"
                and row.reason == "no_source_row"
                and row.raw is not None
                and f"/{provider}/{dataset_key}/" in row.raw.ref
            },
        )
    )
    if current_release:
        missing = {row.member_key for row in evidence.members if row.outcome == "missing"}
        for key in await not_yet_listed(
            db,
            provider=provider,
            dataset_key=dataset_key,
            trade_date=evidence.trade_date,
            keys=missing,
        ):
            unavailable[key] = "not_yet_trading"
    return unavailable


async def halted_members(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    evidence: EODCompletionEvidence,
    exclude: set[str],
) -> dict[str, str]:
    """Missing members the exchange's own feed recorded not trading, and its reason.

    The reason is ``halted`` (#593) or ``no_trade``, a code neither report lists (#812).
    An intraday member the provider served no partition for is ``no_trade`` when the
    same provider's daily bar shows no board lot that day (#731).
    """
    from app.services.official_halts import official_halts

    missing = {row.member_key for row in evidence.members if row.outcome == "missing"} - exclude
    if evidence.schema_id == "intraday_partition":
        return await _corroborated_no_record(
            db, provider=provider, dataset_key=dataset_key, evidence=evidence, keys=missing
        )
    found = await official_halts(
        db,
        provider=provider,
        dataset_key=dataset_key,
        trade_date=evidence.trade_date,
        keys=missing,
    )
    return {key: record["source_status"] for key, record in found.items()}


async def complemented_members(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    evidence: EODCompletionEvidence,
    exclude: Collection[str],
) -> set[str]:
    """Members without data of their own that the complement feed wrote for the date (#852)."""
    from app.services.complement_feeds import complement_written

    keys = {
        row.member_key for row in evidence.members if row.outcome not in {"data", "no_data"}
    } - set(exclude)
    return await complement_written(
        db, provider=provider, dataset_key=dataset_key, trade_date=evidence.trade_date, keys=keys
    )


async def _corroborated_no_record(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    evidence: EODCompletionEvidence,
    keys: set[str],
) -> dict[str, str]:
    """Missing intraday members whose provider observation the daily bar explains.

    Only a member the provider answered without a partition, citing that answer, is
    considered; one never answered stays a gap. A member key is its symbol.
    """
    from app.services.no_record_corroboration import corroborate_no_record_on

    found: dict[str, str] = {}
    for row in evidence.members:
        if (
            row.member_key in keys
            and row.reason == "no_source_row"
            and row.raw is not None
            and f"/{provider}/{dataset_key}/" in row.raw.ref
            and await corroborate_no_record_on(
                db,
                provider=provider,
                dataset_key=dataset_key,
                trade_date=evidence.trade_date,
                symbol=row.member_key,
            )
            is not None
        ):
            found[row.member_key] = "no_trade"
    return found


def official_no_data_proof(halted: dict[str, str]) -> dict[str, list[str]]:
    """Settlement proof keys for members cited from the exchange's own feed."""
    return {
        reason: sorted(key for key, status in halted.items() if status == reason)
        for reason in ("halted", "no_trade")
        if reason in halted.values()
    }


async def _outside_runs(
    db: AsyncSession, work: ProviderWork, runs: list[IngestionRun], expected: set[str]
) -> set[UUID]:
    """Runs whose prepared body names no frozen member: unlisted or supplement rows."""
    from app.models.provider_work import ProviderWorkReceipt
    from app.services.provider_work import prepared_descriptors

    if not runs:
        return set()
    rows = await db.execute(
        select(ProviderWorkReceipt.run_id, ProviderWorkReceipt.member_key).where(
            ProviderWorkReceipt.work_id == work.work_id,
            ProviderWorkReceipt.run_id.in_([run.run_id for run in runs]),
        )
    )
    keys: dict[UUID, str] = {run_id: key for run_id, key in rows}
    descriptors = await prepared_descriptors(db, work.work_id)
    return {
        run_id
        for run_id, key in keys.items()
        if (descriptor := descriptors.get(key)) is not None
        and descriptor.get("canonical_members")
        and not set(descriptor["canonical_members"]) & expected
    }


async def validate_eod_completion(
    db: AsyncSession,
    work: ProviderWork,
    runs: list[IngestionRun],
    evidence: EODCompletionEvidence,
    *,
    outcome: str,
) -> dict:
    """No run counts, pre-existing canonical prices, or caller data claims prove writes."""
    manifest = work.manifest or {}
    contract = eod_contract(work)
    # A historical release cohort (dated or current) may prove no-trade by its scoped
    # raw, and may leave a member it could not fetch as a gap: its date then settles
    # partial instead of holding every later request of the provider.
    cohort = _historical_cohort(work) in {"dated_release", "current_release"}
    if (
        work.kind not in {"daily", "historical"}
        or contract is None
        or manifest.get("contract") != contract
        or evidence.schema_id != contract["schema_id"]
        or evidence.schema_version != contract["schema_version"]
        or evidence.trade_date != work.trade_date
        or any(
            run.source != work.provider
            or run.dataset_key != work.dataset_key
            or (
                (run.coverage_start_date, run.coverage_end_date) != _work_dates(work)
                if month_work(work)
                else run.batch_data_date != work.trade_date
            )
            or run.schema_id != contract["schema_id"]
            or run.schema_version != contract["schema_version"]
            for run in runs
        )
    ):
        raise ValueError(
            "partial completion is restricted to terminal EOD v2 daily/historical work"
        )
    expected = {row["key"]: row for row in manifest.get("members", [])}
    # A run carrying only unlisted or supplement rows never decides the members:
    # it may fail or raise any DQ error, and its writes are still recorded.
    outside = await _outside_runs(db, work, runs, set(expected))
    member_runs = [run for run in runs if run.run_id not in outside]
    if any(run.status not in {"completed", "completed_with_errors"} for run in member_runs):
        raise ValueError(
            "partial completion is restricted to terminal EOD v2 daily/historical work"
        )
    if not expected or {row.member_key for row in evidence.members} != set(expected):
        raise ValueError("EOD completion must account for every frozen member exactly once")
    written = set(
        await db.scalars(
            select(DeliveryMemberEvidence.member_key).where(
                DeliveryMemberEvidence.run_id.in_([run.run_id for run in runs])
            )
        )
    )
    unlisted = written - set(expected)
    if unlisted:
        from app.services.provider_metadata import delivers_unlisted
        from app.services.provider_work import supplementary_keys

        # Admission already bound each served symbol as unlisted or as a requested
        # later-release member; a list published since then must not strand them.
        if not (
            unlisted <= supplementary_keys(work)
            or delivers_unlisted(work.provider, work.dataset_key)
        ):
            raise ValueError("EOD write evidence exceeds the frozen scope")
    written -= unlisted
    # A month backfill skips the days a member already has (#731): its month is data
    # when the index holds its days, even if this work wrote none of them.
    stored: set[str] = set()
    if month_work(work):
        from app.models.canonical import IntradayPartition

        start, end = _work_dates(work)
        stored = set(
            await db.scalars(
                select(IntradayPartition.symbol)
                .where(
                    IntradayPartition.dataset_key == work.dataset_key,
                    IntradayPartition.trade_date.between(start, end),
                    IntradayPartition.symbol.in_(sorted(set(expected) - written)),
                )
                .distinct()
            )
        )
    issues = list(
        await db.scalars(
            select(DQIssue).where(
                DQIssue.run_id.in_([run.run_id for run in member_runs]),
                DQIssue.severity == "error",
            )
        )
    )
    if any(issue.issue_type not in ROW_DQ_ERRORS for issue in issues):
        raise ValueError("non-data normalization failures cannot settle partial")
    first, last = _work_dates(work)
    invalid_issues: dict[str, set[str]] = {}
    for issue in issues:
        if (
            issue.trade_date
            and first is not None
            and last is not None
            and first <= issue.trade_date.date() <= last
        ):
            symbol = str((issue.raw_data or {}).get("symbol", "")).strip().upper()
            invalid_issues.setdefault(symbol, set()).add(issue.issue_type)
    invalid = set(invalid_issues)
    no_data: set[str] = set()
    if work.kind == "daily" and manifest.get("plan_id"):
        no_data = set(
            await db.scalars(
                select(DailyDeliveryMember.member_key).where(
                    DailyDeliveryMember.plan_id == UUID(manifest["plan_id"]),
                    DailyDeliveryMember.outcome == "no_data",
                    DailyDeliveryMember.outcome_evidence.is_not(None),
                )
            )
        )
    gaps: set[str] = set()
    unavailable = await unavailable_members(
        db,
        provider=work.provider,
        dataset_key=work.dataset_key,
        evidence=evidence,
        current_release=_historical_cohort(work) == "current_release",
    )
    for member in evidence.members:
        key = member.member_key
        if key in written:
            if member.outcome != "data":
                raise ValueError("actual EOD writes must be reported as data")
        elif member.outcome == "data":
            if key not in stored:
                raise ValueError("EOD data claim lacks this work's actual-write evidence")
        elif member.outcome == "no_data":
            if key not in no_data and not (cohort and _scoped_raw(work, member)):
                raise ValueError("EOD no-data claim lacks durable scoped evidence")
            no_data.add(key)
        elif member.outcome == "mapping_gap":
            if expected[key].get("mapping_status") != "gap":
                raise ValueError("EOD mapping gap differs from frozen universe")
        # Issues name a symbol in capitals; a table member (``dividends``) is lower case.
        elif member.outcome == "invalid" and key.upper() in invalid:
            if (
                member.reason in INVALID_REASON_ISSUES
                and INVALID_REASON_ISSUES[member.reason] not in invalid_issues[key.upper()]
            ):
                raise ValueError("EOD invalid reason differs from the member's DQ error")
            gaps.add(key)
        elif cohort and member.outcome == "missing" and member.raw is None:
            # No series was served, or every attempt failed; the member stays a gap.
            gaps.add(key)
        elif _scoped_raw(work, member) and (
            member.outcome == "invalid"
            and member.reason == "row_structure_invalid"
            or member.outcome == "missing"
            and member.reason == "no_source_row"
        ):
            gaps.add(key)
        else:
            raise ValueError("EOD gap claim lacks matching raw or normalization evidence")
    gaps -= set(unavailable)
    # A month takes FinLab's manifest as the answer for a day without a partition
    # (the Owner's choice for history, #731); no daily bar is asked.
    halted = (
        {}
        if month_work(work)
        else await halted_members(
            db,
            provider=work.provider,
            dataset_key=work.dataset_key,
            evidence=evidence,
            exclude=set(unavailable),
        )
    )
    gaps -= halted.keys()
    # A historical date completes once the complement feed wrote every member still
    # missing (#852); ``complete_item`` decides its outcome by the same rule.
    complemented = (
        await complemented_members(
            db,
            provider=work.provider,
            dataset_key=work.dataset_key,
            evidence=evidence,
            exclude=unavailable.keys() | halted.keys(),
        )
        if work.kind == "historical"
        else set()
    )
    gaps -= complemented
    # A Fetcher cannot tell a not-yet-listed member or the exchange's halt record,
    # and one released before mapping gaps became unavailable counts them: any of
    # them may still report such a date partial.
    if (
        outcome == "completed"
        and gaps
        or outcome == "partial"
        and not (gaps or unavailable or halted or complemented)
    ):
        raise ValueError("partial requires gaps; completed requires full coverage")
    return {
        "eod": evidence.model_dump(mode="json"),
        "data": sorted(written),
        "no_data": sorted(no_data - written),
        "gaps": sorted(gaps),
        "unavailable": dict(sorted(unavailable.items())),
        # Missing here, recorded halted by the exchange's own feed for the date, or
        # listed by neither of its reports (no_trade, #812).
        "halted": [],
        **official_no_data_proof(halted),
        # Served symbols written outside the frozen list; never part of expected.
        "unlisted": sorted(unlisted),
    }
