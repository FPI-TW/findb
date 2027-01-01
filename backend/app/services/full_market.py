"""Governed, frozen full-market membership and daily delivery reconciliation."""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.execution_profiles import ExecutionProfile, execution_profile, scheduler_key
from app.models.canonical import (
    ExchangeDailyQuote,
    FuturesContract,
    FuturesContractEOD,
    Instrument,
    MarketDataEOD,
    MarketDataMinute,
    PanelPartition,
)
from app.models.provider_work import ProviderWork
from app.models.registry import (
    AdminAuditEvent,
    DailyDeliveryMember,
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DailyExecutionDecision,
    DatasetRegistry,
    DeliveryMemberEvidence,
    IngestionRun,
    UniverseMember,
    UniverseMemberListing,
    UniverseMemberName,
    UniverseRelease,
)
from app.schemas.full_market import (
    CalendarSkipResponse,
    DeliveryOutcomeRequest,
    DeliveryPartResponse,
    DeliveryPlanCreateRequest,
    DeliveryPlanResponse,
    DeliverySummaryResponse,
    UniverseListResponse,
    UniverseMemberInput,
    UniversePublishRequest,
    UniverseReleaseDetailResponse,
    UniverseReleaseResponse,
    UniverseSubmitRequest,
)
from app.schemas.ingress import (
    INDEX_REFERENCE_REQUESTS,
    INSTITUTIONAL_FLOW_REQUESTS,
    CorporateActionCalendarIngressRequest,
    ExchangeDailyQuoteIngressRequest,
    ExchangeDailyQuoteRow,
    FuturesEODIngressRequest,
    FuturesEODRow,
    IndexChangesIngressRequest,
    IndexConstituentsIngressRequest,
    IngressRequest,
    InstitutionalFlowStockRow,
    InstitutionalFlowSummaryRow,
    IntradayMonthIngressRequest,
    IntradayPartitionIngressRequest,
    IntradayPartitionRow,
    MarketEODIngressRequest,
    MarketEODIngressRequestV2,
    MarketEODRow,
    MarketMinuteRow,
    PanelTableRow,
    index_reference_member,
)
from app.services.effective_calendar import (
    effective_days,
    execution_policy,
    execution_snapshot,
    market_timezone,
)
from app.services.eod_completion import MEMBER_COMPLETION_SCHEMAS
from app.services.gap_tolerance import within_gap_tolerance
from app.services.ingress_contracts import parse_dataset_contract_declaration
from app.services.no_record_corroboration import NO_RECORD, corroborate_no_record
from app.services.provider_metadata import (
    calendar_required,
    catalog_feed,
    dataset_calendar_market,
    delivers_unlisted,
    universe_mode,
)
from app.services.sequenced_snapshots import list_sequenced_snapshot_groups
from app.utils import utc_now, uuid7

# Relative so large official lists can absorb routine listing churn between publications.
UNIVERSE_AUTO_PUBLISH_MAX_CHANGE_RATIO = Decimal("0.02")
# Plan conflict a Fetcher answers by submitting the date's dated universe. The
# value predates provider-neutral naming and stays for deployed Fetchers.
DATED_UNIVERSE_REQUIRED = "taifex_dated_universe_required"
# Plan conflict a Fetcher waits out: the feed's date has no published exchange calendar.
CALENDAR_UNPUBLISHED = "CALENDAR_UNPUBLISHED"


class FullMarketError(ValueError):
    def __init__(self, message: str, status_code: int = 409, *, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _digest(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_date
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _json_date(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def _member_columns(member: UniverseMember, listed: dict[UUID, date]) -> dict:
    """Stored member identity as submitted; an absent listing date stays absent.

    Members recorded without a listing date hash exactly as before, so frozen
    release digests and auto-publish comparisons are unchanged.
    """
    values = {
        column.name: getattr(member, column.name)
        for column in UniverseMember.__table__.columns
        if column.name not in {"member_id", "release_id"}
    }
    if member.member_id in listed:
        values["listed_date"] = listed[member.member_id]
    return values


async def _listing_dates(db: AsyncSession, release_id: UUID) -> dict[UUID, date]:
    rows = await db.execute(
        select(UniverseMemberListing.member_id, UniverseMemberListing.listed_date)
        .join(UniverseMember, UniverseMember.member_id == UniverseMemberListing.member_id)
        .where(UniverseMember.release_id == release_id)
    )
    return {member_id: listed_date for member_id, listed_date in rows}


def _member_changed(previous: dict | None, current: dict | None) -> bool:
    if previous is None or current is None:
        return True
    if "listed_date" not in previous:
        # Learning a listing date the prior release lacked is not a membership change.
        current = {key: value for key, value in current.items() if key != "listed_date"}
    return previous != current


def _semantic_members(members: list[dict]) -> list[dict]:
    """Return membership identity without per-observation evidence references."""
    return [
        {key: value for key, value in member.items() if key != "raw_evidence_ref"}
        for member in sorted(members, key=lambda value: value["member_key"])
    ]


def _by_member_key(member: dict) -> str:
    return member["member_key"]


def _semantic_member_digest(members: list[dict]) -> str:
    return _digest(_semantic_members(members))


def _contract_identity(member: dict) -> tuple[str, str, str] | None:
    product = member.get("product_code")
    month = member.get("contract_month")
    session = member.get("session")
    if (
        product not in {"TX", "MTX", "TMF", "TE", "TF"}
        or not isinstance(month, str)
        or not re.fullmatch(r"[0-9]{6}([WF][1-5])?", month)
        or session not in {"regular", "after_hours"}
    ):
        return None
    if any(
        (
            member.get("symbol") != product,
            member.get("provider_symbol") != f"{product}:{month}",
            member.get("contract_code") != f"{product}:{month}",
            member.get("exchange", "").upper() not in {"TAIFEX", "XTAF"},
            member.get("currency") != "TWD",
            member.get("asset_class") != "future",
            member.get("mapping_status") != "mapped",
            member.get("classification")
            != ("weekly" if re.search(r"[WF][1-5]$", month) else "monthly"),
        )
    ):
        return None
    return product, month, session


def _taifex_dated_roll_is_safe(
    previous_members: dict[str, dict],
    current_members: dict[str, dict],
    *,
    effective_date: date,
) -> bool:
    """Allow bounded, forward-only official contract lifecycle changes.

    The generic 2% universe threshold is appropriate for equity catalogues but
    ordinary futures expiry replaces several session members at once.  This
    policy remains fail-closed for missing products, identity drift, backwards
    months, or more than one monthly/weekly contract roll per product.
    """
    if not previous_members or not current_members:
        return False
    previous: dict[str, dict[str, set[str]]] = {}
    current: dict[str, dict[str, set[str]]] = {}
    for target, members in ((previous, previous_members), (current, current_members)):
        for member in members.values():
            identity = _contract_identity(member)
            if identity is None:
                return False
            product, month, session = identity
            target.setdefault(product, {}).setdefault(month, set()).add(session)
    if set(previous) != set(current):
        return False
    effective_month = effective_date.strftime("%Y%m")
    for product in sorted(current):
        if any(month[:6] < effective_month for month in current[product]):
            return False
        previous_monthly = {month for month in previous[product] if len(month) == 6}
        current_monthly = {month for month in current[product] if len(month) == 6}
        previous_weekly = set(previous[product]) - previous_monthly
        current_weekly = set(current[product]) - current_monthly
        if any(
            not previous[product][month] <= current[product][month]
            for month in set(previous[product]) & set(current[product])
        ):
            return False
        added_monthly = current_monthly - previous_monthly
        removed_monthly = previous_monthly - current_monthly
        added_weekly = current_weekly - previous_weekly
        removed_weekly = previous_weekly - current_weekly
        if (
            len(added_monthly) > 1
            or len(removed_monthly) > 1
            or len(added_weekly) > 1
            or len(removed_weekly) > 1
        ):
            return False
        if added_monthly and removed_monthly and min(added_monthly) <= max(removed_monthly):
            return False
        if added_weekly and removed_weekly and min(added_weekly) <= max(removed_weekly):
            return False
    return True


def _member_key(member: UniverseMemberInput, session: str | None = None) -> str:
    if member.asset_class == "future":
        assert member.product_code and member.contract_code and session
        return f"{member.product_code}|{member.contract_code}|{session}"
    return member.symbol


async def _record_candidates(db: AsyncSession, release: UniverseRelease) -> None:
    """Offer the Owner the symbol changes a newly published release suggests (#919)."""
    from app.services.symbol_change_candidates import record_release_candidates

    await record_release_candidates(db, release)


def _member_names(body: UniverseSubmitRequest) -> dict[str, str]:
    """Each named member's security name by symbol."""
    return {member.symbol: member.name for member in body.members if member.name}


def _expanded_members(body: UniverseSubmitRequest) -> list[dict]:
    members: list[dict] = []
    for member in body.members:
        sessions: list[str | None] = list(member.sessions) if member.sessions else [None]
        for session in sessions:
            values = member.model_dump(exclude={"sessions"})
            if values["listed_date"] is None:
                values.pop("listed_date")
            # A name never enters the digest or the change count; it is stored apart.
            values.pop("name")
            values["session"] = session
            values["member_key"] = _member_key(member, session)
            members.append(values)
    members.sort(key=lambda value: value["member_key"])
    if len(members) > 30000 or len({member["member_key"] for member in members}) != len(members):
        raise FullMarketError("universe members are duplicated or exceed the limit", 422)
    return members


async def _scope(
    db: AsyncSession,
    *,
    dataset_key: str,
    provider: str,
    allowed_datasets: list[str] | None,
    lock: bool = False,
) -> DatasetRegistry:
    if (
        not isinstance(allowed_datasets, list)
        or not allowed_datasets
        or any(not isinstance(key, str) or not key.strip() for key in allowed_datasets)
        or dataset_key not in allowed_datasets
    ):
        raise FullMarketError("Source dataset scope denied", 403)
    stmt = select(DatasetRegistry).where(DatasetRegistry.dataset_key == dataset_key)
    if lock:
        stmt = stmt.with_for_update()
    dataset = (await db.execute(stmt)).scalar_one_or_none()
    if dataset is None:
        raise FullMarketError("Dataset not found", 404)
    declaration = parse_dataset_contract_declaration(dataset.config)
    if declaration is None or provider not in declaration.provider_scope():
        raise FullMarketError("Provider scope denied", 403)
    if not isinstance((dataset.config or {}).get("full_market"), dict):
        raise FullMarketError("Full-market governance is not configured", 409)
    return dataset


def _release_response(release: UniverseRelease) -> UniverseReleaseResponse:
    return UniverseReleaseResponse(
        release_id=release.release_id,
        dataset_key=release.dataset_key,
        provider=release.provider,
        effective_date=release.effective_date,
        status=cast(Literal["candidate", "published"], release.status),
        member_count=release.member_count,
        member_sha256=release.member_sha256,
        change_count=release.change_count,
        change_ratio=float(release.change_ratio),
    )


async def submit_universe(
    db: AsyncSession,
    body: UniverseSubmitRequest,
    *,
    allowed_datasets: list[str] | None,
    manual_refresh: ProviderWork | None = None,
) -> UniverseReleaseResponse:
    """Store one release; ``manual_refresh`` is the Owner-requested work submitting it."""
    dataset = await _scope(
        db,
        dataset_key=body.dataset_key,
        provider=body.provider,
        allowed_datasets=allowed_datasets,
        lock=True,
    )
    members = _expanded_members(body)
    if any(member["asset_class"] != dataset.asset_class for member in members):
        raise FullMarketError("Universe asset class differs from dataset", 422)
    # Listed securities name their exchange; an index is not listed, and keeps the
    # venue its provider names (FMP lists the Hang Seng indices under ``HKSE``).
    if (
        dataset.market == "HK"
        and dataset.asset_class != "index"
        and any(member["exchange"].upper() not in {"HKEX", "SEHK", "XHKG"} for member in members)
    ):
        raise FullMarketError("HK members require HKEX/SEHK/XHKG exchange", 422)
    if dataset.dataset_key == "tw_futures_eod" and any(
        member["exchange"].upper() not in {"TAIFEX", "XTAF"} for member in members
    ):
        raise FullMarketError("Futures members require TAIFEX/XTAF exchange", 422)
    from app.services.universe_supplement import UniverseSupplementError, store_supplement

    try:
        # A catalogue change alone never creates a release; it is its own observation.
        await store_supplement(db, body, dataset)
    except UniverseSupplementError as exc:
        raise FullMarketError(str(exc), 422) from exc
    digest = _digest(members)
    semantic_digest = _semantic_member_digest(members)
    existing = (
        (
            await db.execute(
                select(UniverseRelease)
                .where(
                    UniverseRelease.dataset_key == body.dataset_key,
                    UniverseRelease.provider == body.provider,
                    UniverseRelease.effective_date == body.effective_date,
                    UniverseRelease.semantic_member_sha256 == semantic_digest,
                )
                .order_by(UniverseRelease.status.desc(), UniverseRelease.created_at.desc())
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        # The same list may already wait as a candidate from an earlier refresh.
        if existing.status == "candidate" and manual_refresh is not None:
            await _approve_manual_refresh(db, existing, manual_refresh)
        await db.commit()
        return _release_response(existing)
    prior = (
        await db.execute(
            select(UniverseRelease)
            .where(
                UniverseRelease.dataset_key == body.dataset_key,
                UniverseRelease.provider == body.provider,
                UniverseRelease.status == "published",
            )
            # A late date is judged against the newest release on or before it;
            # only a date preceding every release falls back to the newest one.
            .order_by(
                (UniverseRelease.effective_date > body.effective_date).asc(),
                UniverseRelease.effective_date.desc(),
                UniverseRelease.created_at.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    previous_members: dict[str, dict] = {}
    if prior is not None:
        prior_members = (
            await db.scalars(
                select(UniverseMember).where(UniverseMember.release_id == prior.release_id)
            )
        ).all()
        prior_listed = await _listing_dates(db, prior.release_id)
        previous_members = {
            member.member_key: {
                key: value
                for key, value in _member_columns(member, prior_listed).items()
                # Daily evidence references change even when the member does not.
                # All identity, mapping and classification fields remain material.
                if key != "raw_evidence_ref"
            }
            for member in prior_members
        }
    current_members = {
        member["member_key"]: {
            key: value for key, value in member.items() if key != "raw_evidence_ref"
        }
        for member in members
    }
    change_count = sum(
        _member_changed(previous_members.get(key), current_members.get(key))
        for key in previous_members.keys() | current_members.keys()
    )
    ratio = Decimal(change_count) / Decimal(
        len(previous_members) if previous_members else len(current_members)
    )
    # A dated futures list replaces expiring contracts every roll; a bounded,
    # forward-only roll publishes even above the generic change threshold.
    dated_roll = bool(
        prior is not None
        and universe_mode(body.provider, dataset.dataset_key) == "dated"
        and _taifex_dated_roll_is_safe(
            previous_members,
            current_members,
            effective_date=body.effective_date,
        )
    )
    status = (
        "published"
        if prior is not None and (dated_roll or ratio <= UNIVERSE_AUTO_PUBLISH_MAX_CHANGE_RATIO)
        else "candidate"
    )
    now = utc_now()
    release = UniverseRelease(
        release_id=uuid7(),
        dataset_key=body.dataset_key,
        provider=body.provider,
        effective_date=body.effective_date,
        observed_at=body.observed_at,
        source_timezone=body.source_timezone,
        evidence=[reference.model_dump(mode="json") for reference in body.evidence],
        member_sha256=digest,
        semantic_member_sha256=semantic_digest,
        member_count=len(members),
        change_count=change_count,
        change_ratio=ratio,
        status=status,
        published_at=now if status == "published" else None,
        published_by=(
            "policy:taifex_dated_roll"
            if dated_roll
            else "policy"
            if status == "published"
            else None
        ),
        approval_note=(
            "Validated bounded forward-only TAIFEX dated contract rollover." if dated_roll else None
        ),
        created_at=now,
    )
    db.add(release)
    await db.flush()
    names = _member_names(body)
    for member in members:
        values = dict(member)
        listed_date = values.pop("listed_date", None)
        member_id = uuid7()
        db.add(UniverseMember(member_id=member_id, release_id=release.release_id, **values))
        if listed_date is not None:
            db.add(UniverseMemberListing(member_id=member_id, listed_date=listed_date))
        if (name := names.get(member["symbol"])) is not None:
            db.add(UniverseMemberName(member_id=member_id, name=name))
    if status == "candidate" and manual_refresh is not None:
        await db.flush()
        await _approve_manual_refresh(db, release, manual_refresh)
    elif status == "published":
        await db.flush()
        await _record_candidates(db, release)
    await db.commit()
    return _release_response(release)


async def _approve_manual_refresh(
    db: AsyncSession, release: UniverseRelease, work: ProviderWork
) -> None:
    """Publish a candidate submitted by an Owner-requested refresh; the request is the approval."""
    from app.services.universe_refresh import MANUAL_REFRESH

    request = work.scope[MANUAL_REFRESH]
    first_baseline = (
        await db.scalar(
            select(UniverseRelease.release_id)
            .where(
                UniverseRelease.dataset_key == release.dataset_key,
                UniverseRelease.provider == release.provider,
                UniverseRelease.status == "published",
            )
            .limit(1)
        )
    ) is None
    await publish_universe(
        db,
        release.release_id,
        UniversePublishRequest(
            evidence_note=(
                f"Manual universe refresh {work.work_id} requested by "
                f"{request['display_name']}: {request['note']}"
            )[:2000],
            first_baseline_approved=first_baseline,
            threshold_exception_approved=True,
        ),
        actor=request["requested_by"],
    )
    db.add(
        AdminAuditEvent(
            event_id=uuid7(),
            actor_type=request["actor_type"],
            actor_id=request["actor_id"],
            actor_display_name=request["display_name"],
            action="publish",
            resource_type="universe_release",
            resource_id=str(release.release_id),
            details={
                "manual_refresh_work_id": str(work.work_id),
                "first_baseline_approved": first_baseline,
                "threshold_exception_approved": True,
                "evidence_note": request["note"],
            },
            created_at=utc_now(),
        )
    )


async def list_universes(
    db: AsyncSession,
    *,
    dataset_key: str,
    provider: str,
    allowed_datasets: list[str] | None,
    as_of: date | None = None,
    profile: ExecutionProfile = "full_market",
) -> UniverseListResponse:
    await _scope(db, dataset_key=dataset_key, provider=provider, allowed_datasets=allowed_datasets)
    filters = [UniverseRelease.dataset_key == dataset_key, UniverseRelease.provider == provider]
    if as_of is not None:
        filters.append(UniverseRelease.effective_date <= as_of)
    order = (UniverseRelease.effective_date.desc(), UniverseRelease.created_at.desc())
    releases = (
        await db.scalars(select(UniverseRelease).where(*filters).order_by(*order).limit(50))
    ).all()
    published = await db.scalar(
        select(UniverseRelease.release_id)
        .where(*filters, UniverseRelease.status == "published")
        .order_by(*order)
        .limit(1)
    )
    from app.services.full_market_admission import admission_projection

    projection = await admission_projection(db, provider, source=True, profile=profile)
    return UniverseListResponse(
        data=[_release_response(release) for release in releases],
        published_release_id=published,
        activation={
            "enabled": projection["acquisition_allowed"]
            and dataset_key in projection["admitted_dataset_keys"],
            "activation_date": projection["first_start_dates"].get(dataset_key),
            **projection,
            "execution_policy": execution_policy(provider),
        },
    )


async def get_universe(
    db: AsyncSession,
    release_id: UUID,
    *,
    provider: str,
    allowed_datasets: list[str] | None,
) -> UniverseReleaseDetailResponse:
    release = await db.get(UniverseRelease, release_id)
    if release is None:
        raise FullMarketError("Universe release not found", 404)
    await _scope(
        db, dataset_key=release.dataset_key, provider=provider, allowed_datasets=allowed_datasets
    )
    if release.provider != provider:
        raise FullMarketError("Provider scope denied", 403)
    members = (
        await db.scalars(
            select(UniverseMember)
            .where(UniverseMember.release_id == release_id)
            .order_by(UniverseMember.member_key)
        )
    ).all()
    listing = await _listing_dates(db, release_id)
    return UniverseReleaseDetailResponse(
        **_release_response(release).model_dump(),
        members=[_member_columns(member, listing) for member in members],
        evidence=release.evidence,
    )


def _calendar_market(dataset: DatasetRegistry) -> str:
    return dataset_calendar_market(dataset.dataset_key, dataset.market)


def _exchange_timezone(dataset: DatasetRegistry) -> ZoneInfo:
    try:
        return market_timezone(_calendar_market(dataset))
    except ValueError:
        raise FullMarketError("Full-market exchange timezone is not configured", 409) from None


async def _require_closed_acceptance_day(
    db: AsyncSession,
    dataset: DatasetRegistry,
    trade_date: date,
    *,
    provider: str,
    now: datetime,
    session: Literal["regular", "after_hours"] = "regular",
    snapshot: dict | None = None,
) -> None:
    from app.services.feed_schedule import data_ready_at, waits_for_session_close

    zone = ZoneInfo(snapshot["timezone"]) if snapshot else _exchange_timezone(dataset)
    local_now = now.astimezone(zone)
    if trade_date > local_now.date():
        raise FullMarketError("Acceptance requires actual elapsed exchange trading days", 409)
    calendar = (
        snapshot or (await effective_days(db, _calendar_market(dataset), trade_date, trade_date))[0]
    )
    if not waits_for_session_close(provider, dataset.dataset_key):
        # A pre-session feed (the corporate action calendar) describes the date
        # before it trades: it is due at its scheduled start, not at the close.
        if now < data_ready_at(provider, dataset.dataset_key, trade_date, calendar):
            raise FullMarketError("Acceptance precedes the feed's scheduled start", 409)
        return
    close_time = time.fromisoformat(
        calendar["after_hours_close"]
        if session == "after_hours" and calendar["after_hours_close"]
        else calendar["regular_close"]
    )
    closed_at = datetime.combine(trade_date, close_time, zone)
    if local_now < closed_at:
        raise FullMarketError("Acceptance exchange session has not closed", 409)


async def _require_elapsed_delivery(
    db: AsyncSession,
    dataset: DatasetRegistry,
    trade_date: date,
    *,
    observed_at: datetime,
    sessions: set[Literal["regular", "after_hours"]],
    action: str,
    timestamp_field: str,
    plan_id: UUID,
) -> None:
    """Final data and no-data claims require elapsed server and source clocks."""
    decision = await db.scalar(
        select(DailyExecutionDecision).where(DailyExecutionDecision.plan_id == plan_id)
    )
    if decision is None:
        raise FullMarketError("Frozen execution decision is missing", 409)
    now = utc_now()
    if trade_date > now.astimezone(_exchange_timezone(dataset)).date():
        raise FullMarketError(f"{action} cannot target a future exchange trading date", 409)
    if observed_at > now + timedelta(minutes=5):
        raise FullMarketError(f"{action} {timestamp_field} exceeds allowed clock skew", 409)
    for session in sessions:
        for clock in (now, observed_at):
            await _require_closed_acceptance_day(
                db,
                dataset,
                trade_date,
                provider=decision.provider,
                now=clock,
                session=session,
                snapshot=decision.snapshot,
            )


def _deadline(dataset: DatasetRegistry, trade_date: date) -> datetime:
    from app.services.feed_schedule import completion_deadline_at

    return completion_deadline_at(dataset.dataset_key, trade_date)


async def create_plan(
    db: AsyncSession,
    body: DeliveryPlanCreateRequest,
    *,
    allowed_datasets: list[str] | None,
) -> DeliveryPlanResponse | CalendarSkipResponse:
    from app.services.full_market_admission import lock_calendars, lock_environment

    await lock_environment(db)
    from app.models.registry import SchedulerControl, SourceClient
    from app.services.full_market_admission import admission_projection
    from app.services.scheduler_start import scheduler_start_datasets

    datasets = await scheduler_start_datasets(
        db, scheduler_key(body.provider, body.execution_profile), lock=True
    )
    dataset = await _scope(
        db,
        dataset_key=body.dataset_key,
        provider=body.provider,
        allowed_datasets=allowed_datasets,
        lock=False,
    )
    decision = await db.get(
        DailyExecutionDecision,
        {
            "dataset_key": body.dataset_key,
            "provider": body.provider,
            "trade_date": body.trade_date,
            "execution_profile": body.execution_profile,
        },
    )
    if decision is not None:
        if decision.kind == "skipped_calendar":
            return _skip_response(decision)
        plan = await db.get(DailyDeliveryPlan, decision.plan_id)
        if plan is None or plan.release_id != body.release_id:
            raise FullMarketError("Daily plan is frozen to another release", 409)
        return await get_plan(
            db, plan.plan_id, provider=body.provider, allowed_datasets=allowed_datasets
        )
    await lock_calendars(db, datasets)
    if db.info.get("source_client_id"):
        await db.get(
            SourceClient, db.info["source_client_id"], with_for_update=True, populate_existing=True
        )
    await db.get(
        SchedulerControl,
        scheduler_key(body.provider, body.execution_profile),
        with_for_update=True,
        populate_existing=True,
    )
    projection = await admission_projection(
        db, body.provider, source=True, profile=body.execution_profile
    )
    activation_value = projection["first_start_dates"].get(body.dataset_key)
    # Existing frozen plans can always be read and completed through their scoped endpoints.
    if (
        not projection["acquisition_allowed"]
        or body.dataset_key not in projection["admitted_dataset_keys"]
        or not activation_value
    ):
        raise FullMarketError("Full-market acquisition is not admitted", 409)
    activation_date = date.fromisoformat(activation_value)
    if body.trade_date < activation_date:
        raise FullMarketError("Pre-first-start delivery plans are forbidden", 409)
    existing = (
        await db.scalars(
            select(DailyDeliveryPlan).where(
                DailyDeliveryPlan.dataset_key == body.dataset_key,
                DailyDeliveryPlan.provider == body.provider,
                DailyDeliveryPlan.trade_date == body.trade_date,
                DailyDeliveryPlan.execution_profile == body.execution_profile,
            )
        )
    ).one_or_none()
    if existing is not None:
        if existing.release_id != body.release_id:
            raise FullMarketError("Daily plan is frozen to another release", 409)
        return await get_plan(
            db, existing.plan_id, provider=body.provider, allowed_datasets=allowed_datasets
        )
    snapshot = await execution_snapshot(
        db, _calendar_market(dataset), body.trade_date, body.provider
    )
    # Before any decision is frozen: a weekday default must not become a permanent skip.
    if (
        calendar_required(body.provider, body.dataset_key)
        and snapshot["calendar_source"] != "published"
    ):
        raise FullMarketError(
            "The feed requires a published exchange calendar for the date",
            code=CALENDAR_UNPUBLISHED,
        )
    await _require_closed_acceptance_day(
        db, dataset, body.trade_date, provider=body.provider, now=utc_now(), snapshot=snapshot
    )
    release = await db.get(UniverseRelease, body.release_id)
    if (
        release is None
        or release.dataset_key != body.dataset_key
        or release.provider != body.provider
    ):
        raise FullMarketError("Universe release scope mismatch", 409)
    if release.status != "published" or release.effective_date > body.trade_date:
        raise FullMarketError("Plan requires an applicable published universe", 409)
    latest = (
        await db.scalars(
            select(UniverseRelease)
            .where(
                UniverseRelease.dataset_key == body.dataset_key,
                UniverseRelease.provider == body.provider,
                UniverseRelease.status == "published",
                UniverseRelease.effective_date <= body.trade_date,
            )
            .order_by(UniverseRelease.effective_date.desc(), UniverseRelease.created_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if latest is None or latest.release_id != release.release_id:
        raise FullMarketError("Plan must use latest published release for the date", 409)
    decision = DailyExecutionDecision(
        dataset_key=body.dataset_key,
        provider=body.provider,
        trade_date=body.trade_date,
        execution_profile=body.execution_profile,
        snapshot=snapshot,
        created_at=utc_now(),
        kind="skipped_calendar"
        if snapshot["policy"]["skip_non_trading_days"] and not snapshot["is_open"]
        else "planned",
    )
    if decision.kind == "skipped_calendar":
        db.add(decision)
        await db.commit()
        return _skip_response(decision)
    if (
        universe_mode(body.provider, body.dataset_key) == "dated"
        and release.effective_date != body.trade_date
    ):
        raise FullMarketError(
            "A dated-universe plan requires a universe for the exact trade date",
            code=DATED_UNIVERSE_REQUIRED,
        )
    members = list(
        (
            await db.scalars(
                select(UniverseMember)
                .where(UniverseMember.release_id == release.release_id)
                .order_by(UniverseMember.member_key)
            )
        ).all()
    )
    if not members:
        raise FullMarketError("Published universe has no plan members", 409)
    # A release outlives its effective date, so listing is judged per trade date:
    # a member listed later is not expected yet, and one listed on the day is.
    listing = await _listing_dates(db, release.release_id)
    listed = [
        member
        for member in members
        if member.member_id not in listing or listing[member.member_id] <= body.trade_date
    ]
    if not listed:
        raise FullMarketError("No universe member is listed on the trade date", 409)
    member_sha256 = (
        release.member_sha256
        if len(listed) == len(members)
        else _digest(
            sorted((_member_columns(member, listing) for member in listed), key=_by_member_key)
        )
    )
    members = listed
    from app.services.universe_supplement import latest_supplement

    supplement = await latest_supplement(
        db, dataset_key=body.dataset_key, provider=body.provider, day=body.trade_date
    )
    plan = DailyDeliveryPlan(
        plan_id=uuid7(),
        dataset_key=body.dataset_key,
        provider=body.provider,
        trade_date=body.trade_date,
        release_id=release.release_id,
        supplement_id=supplement.supplement_id if supplement else None,
        execution_profile=body.execution_profile,
        activation_cutoff=activation_date,
        deadline_at=_deadline(dataset, body.trade_date),
        member_sha256=member_sha256,
        expected_count=len(members),
        created_at=utc_now(),
    )
    db.add(plan)
    await db.flush()
    decision.plan_id = plan.plan_id
    db.add(decision)
    for start in range(0, len(members), 50):
        chunk = members[start : start + 50]
        part_id = uuid7()
        part = DailyDeliveryPart(
            part_id=part_id,
            plan_id=plan.plan_id,
            part_number=start // 50 + 1,
            work_item_id=f"fp1:{part_id.hex}",
            member_sha256=_digest([member.member_key for member in chunk]),
            expected_count=len(chunk),
        )
        db.add(part)
        for member in chunk:
            db.add(
                DailyDeliveryMember(
                    member_id=uuid7(),
                    plan_id=plan.plan_id,
                    part_id=part_id,
                    member_key=member.member_key,
                    symbol=member.symbol,
                    provider_symbol=member.provider_symbol,
                    product_code=member.product_code,
                    contract_code=member.contract_code,
                    session=member.session,
                    mapping_status=member.mapping_status,
                )
            )
    from app.services.complement_backfill import schedule_complement_backfills
    from app.services.delivery_plan_summary import refresh_plan_summary
    from app.services.previous_day_refetch import schedule_previous_day_refetch
    from app.services.same_day_overwrite import schedule_same_day_overwrite

    states = await refresh_plan_summary(db, plan.plan_id)
    await db.commit()
    # The new plan's states were just classified for its summary; reuse them.
    created = await _plan_scope(
        db, plan.plan_id, provider=body.provider, allowed_datasets=allowed_datasets
    )
    response = await plan_response(db, created, states=states)
    provider, dataset_key = plan.provider, plan.dataset_key
    profile, trade_date = plan.execution_profile, plan.trade_date
    # After the plan is durable, in its own transaction: it never fails the plan. The
    # response is built first because a refused backfill rolls back and expires the rows.
    await schedule_previous_day_refetch(db, plan)
    # The delivery monitor queues each due date's complement (#852); a plan that
    # restarts a stopped feed also catches up the dates due meanwhile.
    await schedule_complement_backfills(
        db, provider=provider, dataset_key=dataset_key, profile=profile, before=trade_date
    )
    # A feed that fetches before its provider's values settle fetches the date again.
    await schedule_same_day_overwrite(
        db, provider=provider, dataset_key=dataset_key, profile=profile, trade_date=trade_date
    )
    return response


def _skip_response(row: DailyExecutionDecision) -> CalendarSkipResponse:
    return CalendarSkipResponse(
        execution_profile=execution_profile(row.execution_profile),
        dataset_key=row.dataset_key,
        provider=row.provider,
        trade_date=row.trade_date,
        snapshot=row.snapshot,
        created_at=row.created_at,
    )


async def _plan_scope(
    db: AsyncSession,
    plan_id: UUID,
    *,
    provider: str,
    allowed_datasets: list[str] | None,
) -> DailyDeliveryPlan:
    plan = await db.get(DailyDeliveryPlan, plan_id)
    if plan is None:
        raise FullMarketError("Delivery plan not found", 404)
    await _scope(
        db, dataset_key=plan.dataset_key, provider=provider, allowed_datasets=allowed_datasets
    )
    if plan.provider != provider:
        raise FullMarketError("Provider scope denied", 403)
    return plan


SEQUENCED_DATASETS = frozenset({"tw_equity_minute", "tw_etf_minute"})


@dataclass(frozen=True)
class MemberState:
    member: DailyDeliveryMember
    state: Literal["data", "no_data", "missing", "blocked", "unavailable"]
    reason: str | None


def plan_complete(summary: DeliverySummaryResponse) -> bool:
    """Every frozen member has data, durable no_data, or is a known unavailable case."""
    return summary.data + summary.no_data + summary.unavailable == summary.expected


async def classify_plan(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    members: list[DailyDeliveryMember] | None = None,
) -> list[MemberState]:
    """Classify the whole frozen cohort, or only the given members of the plan.

    A member's state depends only on its own canonical rows, evidence, outcome and
    mapping, on the feed's other plans and rows of that member (earlier ones for a
    new listing, the latest later one for a delisting), on the exchange feed's halt
    record of that member, on a symbol change of that member with the new
    symbol's row of the date, and on the stored date of a panel table, so a subset classifies exactly as it would inside the
    whole plan.
    """
    scoped = members is not None
    if members is None:
        members = list(
            (
                await db.scalars(
                    select(DailyDeliveryMember)
                    .where(DailyDeliveryMember.plan_id == plan.plan_id)
                    .order_by(DailyDeliveryMember.member_key)
                )
            ).all()
        )
    # Any part of the plan may have written a member's canonical row.
    part_ids = set(
        await db.scalars(
            select(DailyDeliveryPart.part_id).where(DailyDeliveryPart.plan_id == plan.plan_id)
        )
    )
    member_keys = {member.member_key for member in members}
    canonical_keys: set[str] = set()
    complete_groups: set[tuple[UUID, str, str]] = set()
    if plan.dataset_key == "tw_futures_eod":
        futures_rows = (
            await db.execute(
                select(
                    Instrument.symbol,
                    FuturesContract.contract_code,
                    FuturesContractEOD.session,
                    IngestionRun.delivery_part_id,
                )
                .join(FuturesContract, FuturesContract.instrument_id == Instrument.instrument_id)
                .join(
                    FuturesContractEOD,
                    FuturesContractEOD.contract_id == FuturesContract.contract_id,
                )
                .join(IngestionRun, IngestionRun.run_id == FuturesContractEOD.run_id)
                .where(
                    FuturesContractEOD.trade_date == plan.trade_date,
                    IngestionRun.delivery_part_id.in_(part_ids),
                    IngestionRun.status.in_(("completed", "completed_with_errors")),
                )
            )
        ).all()
        canonical_keys = {
            f"{symbol}|{contract}|{session}" for symbol, contract, session, _ in futures_rows
        }
    elif plan.dataset_key in SEQUENCED_DATASETS:
        complete_groups = set()
        for part_id in part_ids:
            groups = await list_sequenced_snapshot_groups(
                db,
                dataset_key=plan.dataset_key,
                source=plan.provider,
                schema_id="market_minute",
                schema_version=1,
                data_date=plan.trade_date,
                delivery_part_id=part_id,
            )
            complete_groups.update(
                (part_id, group.snapshot_id, group.daily_update_id)
                for group in groups
                if group.complete
            )
        minute_rows = (
            await db.execute(
                select(
                    Instrument.symbol,
                    IngestionRun.delivery_part_id,
                    IngestionRun.snapshot_id,
                    IngestionRun.daily_update_id,
                )
                .join(MarketDataMinute, MarketDataMinute.instrument_id == Instrument.instrument_id)
                .join(IngestionRun, IngestionRun.run_id == MarketDataMinute.run_id)
                .where(
                    MarketDataMinute.trade_date == plan.trade_date,
                    IngestionRun.delivery_part_id.in_(part_ids),
                    IngestionRun.status.in_(("completed", "completed_with_errors")),
                )
                .distinct()
            )
        ).all()
        canonical_keys = {
            symbol
            for symbol, part_id, snapshot_id, daily_update_id in minute_rows
            if (part_id, snapshot_id, daily_update_id) in complete_groups
        }
    else:
        # An exchange's quotes live in their own table; provider EOD in market_data_eod.
        table: type[MarketDataEOD] | type[ExchangeDailyQuote] = (
            ExchangeDailyQuote
            if (feed := catalog_feed(plan.provider, plan.dataset_key)) is not None
            and feed.contract.schema_id == "exchange_daily_quote"
            else MarketDataEOD
        )
        eod = (
            select(
                Instrument.symbol,
                IngestionRun.delivery_part_id,
            )
            .join(table, table.instrument_id == Instrument.instrument_id)
            .join(IngestionRun, IngestionRun.run_id == table.run_id)
            .where(
                table.trade_date == plan.trade_date,
                IngestionRun.delivery_part_id.in_(part_ids),
                IngestionRun.status.in_(("completed", "completed_with_errors")),
            )
        )
        if scoped:
            eod = eod.where(Instrument.symbol.in_(member_keys))
        canonical_keys = {symbol for symbol, _ in (await db.execute(eod)).all()}
    # Every terminal run classifies its part, so these lookups must cost what the
    # part costs, not what the plan or the date's whole history of runs does.
    evidence_parts, evidence_keys = part_ids, member_keys
    if scoped and plan.dataset_key not in SEQUENCED_DATASETS:
        # A member whose canonical row already counts needs no further proof.
        evidence_keys = member_keys - canonical_keys
        if plan.supplement_id is None and not delivers_unlisted(plan.provider, plan.dataset_key):
            # A run records evidence only for the members of its own part
            # (``record_delivery_evidence``); only a supplement or a feed that
            # delivers unlisted rows lets another part's run name a member.
            evidence_parts = {member.part_id for member in members}
    evidence_query = (
        select(
            DeliveryMemberEvidence.member_key,
            IngestionRun.delivery_part_id,
            IngestionRun.snapshot_id,
            IngestionRun.daily_update_id,
        )
        .join(IngestionRun, IngestionRun.run_id == DeliveryMemberEvidence.run_id)
        .where(
            IngestionRun.delivery_part_id.in_(evidence_parts),
            IngestionRun.status.in_(("completed", "completed_with_errors")),
        )
    )
    if scoped:
        evidence_query = evidence_query.where(DeliveryMemberEvidence.member_key.in_(evidence_keys))
    for member_key, part_id, snapshot_id, daily_update_id in (
        await db.execute(evidence_query) if evidence_keys else ()
    ):
        if (
            plan.dataset_key not in SEQUENCED_DATASETS
            or (part_id, snapshot_id, daily_update_id) in complete_groups
        ):
            canonical_keys.add(member_key)
    if (unproven_tables := member_keys - canonical_keys) and is_panel_plan(plan):
        canonical_keys.update(await _stored_panel_tables(db, plan, unproven_tables))
    proven_no_data: set[str] = set()
    if plan.dataset_key == "tw_futures_eod":
        repaired, proven_no_data = await _historical_futures(db, plan, members)
        canonical_keys.update(repaired)
    elif plan.dataset_key not in SEQUENCED_DATASETS:
        # Historical writes and no-data proof only decide a member nothing above
        # proved written; the lookups scan the date's historical runs and items.
        unproven = [member for member in members if member.member_key not in canonical_keys]
        if unproven and await _has_historical_items(db, plan):
            canonical_keys.update(await _historical_repairs(db, plan, unproven, scoped=scoped))
            proven_no_data = await _historical_no_data(db, plan, unproven)
        proven_no_data |= await _corroborated_empty_responses(db, plan, members, canonical_keys)
    from app.services.complement_feeds import HK_REPAIRS, complement_of, complement_written

    complement = complement_of(plan.provider, plan.dataset_key)
    # Members the complement feed may have been asked for: it fetches a date's gaps.
    unresolved = (
        {
            member.member_key: complement.symbol(member.symbol)
            for member in members
            if member.outcome != "no_data"
            and member.member_key not in canonical_keys
            and member.member_key not in proven_no_data
        }
        if complement is not None
        else {}
    )
    if complement is not None and unresolved:
        # The complement's own no-data proof: the second provider found the listing
        # not trading either. It cites its raw observation like any historical proof.
        proven_no_data |= await historical_no_data(
            db,
            provider=complement.provider,
            dataset_key=complement.dataset_key,
            trade_date=plan.trade_date,
            expected=unresolved,
        )
    from app.services.official_halts import official_halts, rmb_counter_gaps

    # A member with no row and no outcome of its own that the exchange's own feed
    # recorded halted or not trading for the date (#593, #812); its outcome stays
    # unrecorded.
    halted = await official_halts(
        db,
        provider=plan.provider,
        dataset_key=plan.dataset_key,
        trade_date=plan.trade_date,
        keys={
            member.member_key
            for member in members
            if (
                member.outcome is None
                or (
                    plan.dataset_key == "hk_equity_fmp_eod"
                    and member.outcome_reason in {"hkex_pending", "no_source_row"}
                )
            )
            and member.mapping_status == "mapped"
            and member.member_key not in canonical_keys
            and member.member_key not in proven_no_data
        },
    )
    # A member left without a result of its own that the complement feed wrote for the
    # date counts as data (#852), mapping gaps included; its outcome stays recorded.
    complemented = await complement_written(
        db,
        provider=plan.provider,
        dataset_key=plan.dataset_key,
        trade_date=plan.trade_date,
        keys={
            member.member_key
            for member in members
            if member.outcome != "no_data"
            and member.member_key not in canonical_keys
            and member.member_key not in proven_no_data
            and member.member_key not in halted
        },
    )
    rmb_gaps = await rmb_counter_gaps(
        db,
        provider=plan.provider,
        dataset_key=plan.dataset_key,
        trade_date=plan.trade_date,
        absent={
            member.member_key
            for member in members
            if member.mapping_status == "mapped"
            and member.outcome == "blocked"
            and member.outcome_reason == "no_source_row"
        },
    )
    states: list[MemberState] = []
    for member in members:
        mapping_gap = member.mapping_status == "gap"
        state: Literal["data", "no_data", "missing", "blocked", "unavailable"]
        reason = member.outcome_reason or ("mapping_gap" if mapping_gap else None)
        if member.member_key in canonical_keys:
            state = "data"
        elif member.outcome == "no_data" or member.member_key in proven_no_data:
            # Historical or corroborated no-data proof outranks the daily's own
            # blocked outcome; its settlement and member outcome stay as recorded.
            state = "no_data"
        elif member.member_key in halted:
            state, reason = "no_data", halted[member.member_key]["source_status"]
        elif member.member_key in complemented:
            state = "data"
            reason = (
                complement.reason
                if complement
                else HK_REPAIRS[(plan.provider, plan.dataset_key)][0] + "_complement"
            )
        elif mapping_gap or (member.outcome == "blocked" and reason == "mapping_gap"):
            # The provider cannot serve a member it has no symbol for: a known case,
            # counted apart from blocked members and not holding the plan open.
            state = "unavailable"
        elif member.member_key in rmb_gaps:
            state, reason = "unavailable", rmb_gaps[member.member_key]
        elif member.outcome == "blocked":
            state = "blocked"
        else:
            state = "missing"
        states.append(MemberState(member, state, reason))
    if plan.dataset_key != "tw_futures_eod" and plan.dataset_key not in SEQUENCED_DATASETS:
        exhausted = [
            item.member
            for item in states
            if item.state == "blocked" and item.reason == "no_data_exhausted"
        ]
        if exhausted:
            listing = await _not_yet_trading(db, plan, exhausted)
            states = [
                MemberState(item.member, "unavailable", "not_yet_trading")
                if item.member.member_key in listing
                else item
                for item in states
            ]
        gaps = [item.member for item in states if item.state in {"missing", "blocked"}]
        if gaps:
            renamed = await _renamed(db, plan, gaps)
            states = [
                MemberState(item.member, "data", SYMBOL_CHANGED_REASON)
                if item.member.member_key in renamed
                else item
                for item in states
            ]
            gaps = [item.member for item in states if item.state in {"missing", "blocked"}]
        if gaps:
            delisted = await _delisted(db, plan, gaps)
            states = [
                MemberState(item.member, "unavailable", DELISTED_REASON)
                if item.member.member_key in delisted
                else item
                for item in states
            ]
    return states


# The state reason of a member that left the market after its plan froze.
DELISTED_REASON = "delisted"
# The state reason of a member whose row is under the symbol it changed to (#919).
SYMBOL_CHANGED_REASON = "symbol_changed"
# Feeds whose members are listings with one daily row each, in these canonical tables.
LISTING_SCHEMAS = frozenset({"market_eod", "exchange_daily_quote"})


def _listing_table(schema_id: str) -> type[MarketDataEOD] | type[ExchangeDailyQuote]:
    return ExchangeDailyQuote if schema_id == "exchange_daily_quote" else MarketDataEOD


async def _renamed(
    db: AsyncSession, plan: DailyDeliveryPlan, members: list[DailyDeliveryMember]
) -> set[str]:
    """Gap members that traded under another symbol on the trade date (#919).

    A plan keeps the symbols its release froze. When an Owner record says a member
    had changed its symbol by the trade date and the market holds the date's row under
    the new symbol, from whichever feed, the member has its data.
    """
    from app.services.symbol_changes import renamed_with_rows

    feed = catalog_feed(plan.provider, plan.dataset_key)
    if feed is None or feed.contract.schema_id not in LISTING_SCHEMAS:
        return set()
    return set(
        await renamed_with_rows(
            db,
            market=feed.market,
            asset_class=feed.asset_class,
            table=_listing_table(feed.contract.schema_id),
            symbols=[member.member_key for member in members],
            on=plan.trade_date,
        )
    )


async def _delisted(
    db: AsyncSession, plan: DailyDeliveryPlan, members: list[DailyDeliveryMember]
) -> set[str]:
    """Gap members that left the market after the plan froze its universe.

    A plan keeps the release it froze, so a listing removed afterwards stays a member
    no provider will ever serve. A member is delisted when the feed's latest plan after
    this trade date no longer has it, and its market holds no row of it, from any
    source, on or after the date. A later plan or a later row can still change the
    day; the rotating summary audit corrects the stored counts.
    """
    feed = catalog_feed(plan.provider, plan.dataset_key)
    if feed is None or feed.contract.schema_id not in LISTING_SCHEMAS:
        return set()
    latest = await db.scalar(
        select(DailyDeliveryPlan.plan_id)
        .where(
            DailyDeliveryPlan.dataset_key == plan.dataset_key,
            DailyDeliveryPlan.provider == plan.provider,
            DailyDeliveryPlan.execution_profile == plan.execution_profile,
            DailyDeliveryPlan.trade_date > plan.trade_date,
        )
        .order_by(DailyDeliveryPlan.trade_date.desc())
        .limit(1)
    )
    if latest is None:
        return set()
    keys = [member.member_key for member in members]
    later = await db.scalars(
        select(DailyDeliveryMember.member_key).where(
            DailyDeliveryMember.plan_id == latest,
            DailyDeliveryMember.member_key.in_(keys),
        )
    )
    removed = set(keys) - set(later)
    if not removed:
        return set()
    table = _listing_table(feed.contract.schema_id)
    traded = set(
        await db.scalars(
            select(Instrument.symbol)
            .join(table, table.instrument_id == Instrument.instrument_id)
            .where(
                Instrument.symbol.in_(sorted(removed)),
                Instrument.market == feed.market,
                Instrument.asset_class == feed.asset_class,
                table.trade_date >= plan.trade_date,
            )
            .distinct()
        )
    )
    return removed - traded


# A listing is new for its first trading days in the plan (#593).
NOT_YET_TRADING_PLAN_DAYS = 5


async def _not_yet_trading(
    db: AsyncSession, plan: DailyDeliveryPlan, members: list[DailyDeliveryMember]
) -> set[str]:
    """Members that used every no-data retry while still a listing that never traded.

    A member is new while it appears in at most ``NOT_YET_TRADING_PLAN_DAYS`` of
    the feed's plans up to this trade date, and it has not traded while its market
    holds no canonical row of it on or before this date. A later row never changes
    the day: only rows up to the trade date count.
    """
    keys = [member.member_key for member in members]
    appearances = await db.execute(
        select(DailyDeliveryMember.member_key, func.count())
        .join(DailyDeliveryPlan, DailyDeliveryPlan.plan_id == DailyDeliveryMember.plan_id)
        .where(
            DailyDeliveryPlan.dataset_key == plan.dataset_key,
            DailyDeliveryPlan.provider == plan.provider,
            DailyDeliveryPlan.execution_profile == plan.execution_profile,
            DailyDeliveryPlan.trade_date <= plan.trade_date,
            DailyDeliveryMember.member_key.in_(keys),
        )
        .group_by(DailyDeliveryMember.member_key)
    )
    new = {key for key, count in appearances if count <= NOT_YET_TRADING_PLAN_DAYS}
    if not new:
        return set()
    table: type[MarketDataEOD] | type[ExchangeDailyQuote] = (
        ExchangeDailyQuote
        if (feed := catalog_feed(plan.provider, plan.dataset_key)) is not None
        and feed.contract.schema_id == "exchange_daily_quote"
        else MarketDataEOD
    )
    traded = set(
        await db.scalars(
            select(Instrument.symbol)
            .join(table, table.instrument_id == Instrument.instrument_id)
            .where(
                Instrument.symbol.in_(new),
                Instrument.market
                == select(DatasetRegistry.market)
                .where(DatasetRegistry.dataset_key == plan.dataset_key)
                .scalar_subquery(),
                table.trade_date <= plan.trade_date,
            )
            .distinct()
        )
    )
    return new - traded


def summarize_states(
    plan: DailyDeliveryPlan,
    states: list[MemberState],
    *,
    unlisted: list[str] | None = None,
    now: datetime | None = None,
    gap_limit: int | None = 1000,
) -> DeliverySummaryResponse:
    counts = {"data": 0, "no_data": 0, "missing": 0, "blocked": 0, "unavailable": 0}
    unmapped = 0
    gaps: list[dict] = []
    for item in states:
        counts[item.state] += 1
        if item.state == "unavailable" and item.reason == "mapping_gap":
            unmapped += 1
        if item.state in {"missing", "blocked", "unavailable"} and (
            gap_limit is None or len(gaps) < gap_limit
        ):
            gaps.append(
                {
                    "member_key": item.member.member_key,
                    "status": item.state,
                    "reason": item.reason,
                }
            )
    return summary_response(
        plan,
        expected=len(states),
        **counts,
        mapping_gap=unmapped,
        now=now,
        gaps=gaps,
        unlisted_data=len(unlisted or []),
        unlisted=(unlisted or [])[:gap_limit] if gap_limit is not None else unlisted or [],
    )


def summary_response(
    plan: DailyDeliveryPlan,
    *,
    expected: int,
    data: int,
    no_data: int,
    missing: int,
    blocked: int,
    unavailable: int,
    mapping_gap: int,
    now: datetime | None = None,
    gaps: list[dict],
    unlisted_data: int = 0,
    unlisted: list[str] | None = None,
) -> DeliverySummaryResponse:
    evaluated_at = now or utc_now()
    tolerated = within_gap_tolerance(
        plan.provider, plan.dataset_key, expected=expected, gaps=missing + blocked
    )
    return DeliverySummaryResponse(
        execution_profile=execution_profile(plan.execution_profile),
        expected=expected,
        data=data,
        no_data=no_data,
        missing=missing,
        blocked=blocked,
        unavailable=unavailable,
        mapping_gap=mapping_gap,
        deadline_at=plan.deadline_at,
        # Lateness tracks acquisition progress; an unavailable member cannot be fetched.
        # Gaps within the feed's accepted share are reported, not late.
        is_late=evaluated_at > plan.deadline_at and missing + blocked > 0 and not tolerated,
        gap_tolerated=tolerated,
        gaps=gaps,
        unlisted_data=unlisted_data,
        unlisted=unlisted or [],
    )


async def reconcile_plan(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    *,
    now: datetime | None = None,
    gap_limit: int | None = 1000,
) -> DeliverySummaryResponse:
    from app.services.unlisted_symbols import plan_unlisted

    return summarize_states(
        plan,
        await classify_plan(db, plan),
        unlisted=await plan_unlisted(db, plan),
        now=now,
        gap_limit=gap_limit,
    )


def is_panel_plan(plan: DailyDeliveryPlan) -> bool:
    """Whether the plan's members are panel tables (``panel_table`` contract)."""
    feed = catalog_feed(plan.provider, plan.dataset_key)
    return feed is not None and feed.contract.schema_id == "panel_table"


async def _stored_panel_tables(
    db: AsyncSession, plan: DailyDeliveryPlan, tables: set[str]
) -> set[str]:
    """Tables whose date a later delivery of the feed stored (#904).

    Every panel delivery carries a window of recent dates and stores each date
    not already held, so a date whose own delivery failed is written by the next
    one that covers it. The index row of the date names the run that stored it;
    like a historical write, it resolves monitoring and never settles a work.
    """
    return set(
        await db.scalars(
            select(PanelPartition.table_name)
            .join(IngestionRun, IngestionRun.run_id == PanelPartition.run_id)
            .where(
                PanelPartition.dataset_key == plan.dataset_key,
                PanelPartition.data_date == plan.trade_date,
                PanelPartition.table_name.in_(sorted(tables)),
                IngestionRun.source == plan.provider,
                IngestionRun.dataset_key == plan.dataset_key,
                IngestionRun.status.in_(("completed", "completed_with_errors")),
            )
        )
    )


async def _has_historical_items(db: AsyncSession, plan: DailyDeliveryPlan) -> bool:
    """Whether any historical backfill item targets the plan's feed and date.

    Every historical work, write and no-data proof belongs to such an item, so
    without one the historical lookups have nothing to find. Most plans have
    none, and every run, outcome and monitor scan classifies its plan.
    """
    from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest

    return bool(
        await db.scalar(
            select(
                select(HistoricalBackfillItem.item_id)
                .join(HistoricalBackfillRequest)
                .where(
                    HistoricalBackfillRequest.provider == plan.provider,
                    HistoricalBackfillRequest.dataset_key == plan.dataset_key,
                    HistoricalBackfillItem.trade_date == plan.trade_date,
                )
                .exists()
            )
        )
    )


async def _historical_member_runs(
    db: AsyncSession, plan: DailyDeliveryPlan, member_keys: list[str]
) -> set[UUID]:
    """Runs of the date's historical works that recorded evidence for these members.

    Every run of a backfill asks this for its part. Starting from the date's runs
    read each wide ``ingestion_run`` row, thousands of disk pages, usually to find
    nothing; the works' receipts are narrow, and evidence is keyed by run.
    """
    from app.config import get_settings
    from app.models.provider_work import ProviderWork, ProviderWorkReceipt

    works = select(ProviderWork.work_id).where(
        ProviderWork.kind == "historical",
        ProviderWork.environment == get_settings().APP_ENVIRONMENT,
        ProviderWork.provider == plan.provider,
        ProviderWork.dataset_key == plan.dataset_key,
        ProviderWork.trade_date == plan.trade_date,
    )
    # OFFSET 0 keeps the lookup per run: joined freely, a low row estimate or a large
    # work lets the planner read the whole evidence table instead.
    written = (
        select(DeliveryMemberEvidence.member_key)
        .where(
            DeliveryMemberEvidence.run_id == ProviderWorkReceipt.run_id,
            DeliveryMemberEvidence.member_key.in_(member_keys),
        )
        .correlate(ProviderWorkReceipt)
        .offset(0)
        .lateral()
    )
    return set(
        await db.scalars(
            select(ProviderWorkReceipt.run_id)
            .join(written, true())
            .where(ProviderWorkReceipt.work_id.in_(works))
        )
    )


async def _historical_repairs(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    members: list[DailyDeliveryMember],
    *,
    scoped: bool = False,
) -> set[str]:
    """Historical actual writes may resolve monitoring, never settle another work.

    A member counts only when the historical work froze it mapped under the
    contract its run actually wrote, with the same provider symbol as the plan.
    A member the plan froze as a mapping gap has no symbol of its own to compare:
    once a later list maps it (7869 on 2026-11-26, #731), the symbol the
    historical work froze is its mapping, and the write counts.
    """
    from app.config import get_settings
    from app.models.provider_work import ProviderWork, ProviderWorkReceipt

    query = (
        select(
            DeliveryMemberEvidence.member_key,
            ProviderWork.work_id,
            IngestionRun.schema_id,
            IngestionRun.schema_version,
        )
        .join(IngestionRun, IngestionRun.run_id == DeliveryMemberEvidence.run_id)
        .join(ProviderWorkReceipt, ProviderWorkReceipt.run_id == IngestionRun.run_id)
        .join(ProviderWork, ProviderWork.work_id == ProviderWorkReceipt.work_id)
        .where(
            IngestionRun.source == plan.provider,
            IngestionRun.dataset_key == plan.dataset_key,
            IngestionRun.batch_data_date == plan.trade_date,
            IngestionRun.schema_id.in_(MEMBER_COMPLETION_SCHEMAS),
            IngestionRun.status.in_(("completed", "completed_with_errors")),
            ProviderWork.kind == "historical",
            ProviderWork.environment == get_settings().APP_ENVIRONMENT,
            ProviderWork.provider == plan.provider,
            ProviderWork.dataset_key == plan.dataset_key,
            ProviderWork.trade_date == plan.trade_date,
        )
    )
    if scoped:
        keys = [member.member_key for member in members]
        runs = await _historical_member_runs(db, plan, keys)
        if not runs:
            return set()
        query = query.where(
            IngestionRun.run_id.in_(runs), DeliveryMemberEvidence.member_key.in_(keys)
        )
    evidence = (await db.execute(query)).all()
    # None: a mapping gap, which accepts whatever mapped symbol the work froze.
    expected: dict[str, str | None] = {
        member.member_key: member.provider_symbol if member.mapping_status == "mapped" else None
        for member in members
    }
    manifests: dict[UUID, tuple[dict | None, dict[str, str]]] = {}
    repaired = set()
    for key, work_id, schema_id, schema_version in evidence:
        if key not in expected:
            continue
        if work_id not in manifests:
            work = await db.get(ProviderWork, work_id)
            manifest = work.manifest if work else None
            manifests[work_id] = (
                (
                    manifest.get("contract"),
                    {
                        row["key"]: row["source_symbol"]
                        for row in manifest["members"]
                        if row.get("mapping_status") == "mapped"
                    },
                )
                if manifest and manifest.get("contract")
                else (None, {})
            )
        contract, frozen = manifests[work_id]
        if (
            contract == {"schema_id": schema_id, "schema_version": schema_version}
            and key in frozen
            and expected[key] in (None, frozen[key])
        ):
            repaired.add(key)
    return repaired


async def _historical_no_data(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    members: list[DailyDeliveryMember],
) -> set[str]:
    """Historical no-data proof may complete monitoring, never settle another work.

    A member counts when a completed or partial historical item of the same
    provider, dataset and date proved it no-data with its raw observation, and
    that item's work froze it with the same provider symbol under the contract
    the evidence names. A mapping gap stays blocked.
    """
    expected = {
        member.member_key: member.provider_symbol
        for member in members
        if member.mapping_status == "mapped" and member.outcome_reason != "mapping_gap"
    }
    if not expected:
        return set()
    return await historical_no_data(
        db,
        provider=plan.provider,
        dataset_key=plan.dataset_key,
        trade_date=plan.trade_date,
        expected=expected,
    )


async def historical_no_data(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    trade_date: date,
    expected: dict[str, str] | None = None,
) -> set[str]:
    """Members completed or partial historical items of the date proved no-data.

    A no-data member cites its raw observation. An intraday member reported
    without a partition counts once its settlement found the daily bar showing
    no trade (#731); its reported outcome stays as the Fetcher sent it. With
    ``expected``, only those members frozen with the same provider symbol count.
    """
    from app.config import get_settings
    from app.models.provider_work import ProviderWorkAttempt
    from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest
    from app.schemas.eod_completion import EODCompletionEvidence

    items = (
        await db.execute(
            select(HistoricalBackfillItem.item_id, HistoricalBackfillItem.result_evidence)
            .join(HistoricalBackfillRequest)
            .where(
                HistoricalBackfillRequest.provider == provider,
                HistoricalBackfillRequest.dataset_key == dataset_key,
                HistoricalBackfillItem.trade_date == trade_date,
                HistoricalBackfillItem.status.in_(("completed", "partial")),
                HistoricalBackfillItem.result_evidence.is_not(None),
            )
        )
    ).all()
    # Per item: the evidence contract, its no-data members, and members without a
    # partition whose settlement may have found them untraded.
    proven: dict[UUID, tuple[dict, set[str], set[str]]] = {}
    for item_id, raw_evidence in items:
        try:
            evidence = EODCompletionEvidence.model_validate(raw_evidence)
        except ValueError:
            continue
        if evidence.trade_date != trade_date:
            continue
        cited = [
            row
            for row in evidence.members
            if row.raw is not None and (expected is None or row.member_key in expected)
        ]
        keys = {row.member_key for row in cited if row.outcome == "no_data"}
        unpartitioned = (
            {
                row.member_key
                for row in cited
                if row.outcome == "missing" and row.reason == "no_source_row"
            }
            if evidence.schema_id == "intraday_partition"
            else set()
        )
        if keys or unpartitioned:
            contract = {"schema_id": evidence.schema_id, "schema_version": evidence.schema_version}
            proven[item_id] = (contract, keys, unpartitioned)
    if not proven:
        return set()
    works = await db.scalars(
        select(ProviderWork).where(
            ProviderWork.environment == get_settings().APP_ENVIRONMENT,
            ProviderWork.provider == provider,
            ProviderWork.kind == "historical",
            ProviderWork.dataset_key == dataset_key,
            ProviderWork.trade_date == trade_date,
            ProviderWork.stable_key.in_([f"historical:{item_id}" for item_id in proven]),
        )
    )
    no_data: set[str] = set()
    for work in works:
        manifest = work.manifest or {}
        contract, keys, unpartitioned = proven[UUID(work.stable_key.removeprefix("historical:"))]
        if manifest.get("contract") != contract:
            continue
        if unpartitioned:
            # Source's own finding at settlement: the daily bar showed no trade.
            proof = await db.scalar(
                select(ProviderWorkAttempt.proof)
                .where(
                    ProviderWorkAttempt.work_id == work.work_id,
                    ProviderWorkAttempt.state == "settled",
                )
                .order_by(ProviderWorkAttempt.attempt_number.desc())
                .limit(1)
            )
            keys = keys | (unpartitioned & set((proof or {}).get("no_trade", [])))
        frozen = {
            row["key"]: row["source_symbol"]
            for row in manifest.get("members", [])
            if row.get("mapping_status") == "mapped"
        }
        no_data.update(
            key
            for key in keys
            if key in frozen and (expected is None or frozen[key] == expected[key])
        )
    return no_data


async def _corroborated_empty_responses(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    members: list[DailyDeliveryMember],
    written: set[str],
) -> set[str]:
    """Intraday members left blocked for an empty answer that the daily bar shows untraded.

    Before #612 (production 2026-11-20) the daily bar corroborated a missing partition
    only below one board lot of volume, so odd-lot-only days stayed blocked. The same
    corroboration that now accepts a no-record answer reclassifies them; the member's
    recorded outcome and the daily work's settlement stay as they are.
    """
    candidates = [
        member
        for member in members
        if member.outcome == "blocked"
        and member.outcome_reason == "empty_response"
        and member.mapping_status == "mapped"
        and member.member_key not in written
    ]
    if not candidates:
        return set()
    feed = catalog_feed(plan.provider, plan.dataset_key)
    if feed is None or feed.contract.schema_id != "intraday_partition":
        return set()
    dataset = await db.get(DatasetRegistry, plan.dataset_key)
    if dataset is None:
        return set()
    return {
        member.member_key
        for member in candidates
        if await corroborate_no_record(db, plan, member, dataset) is not None
    }


async def _historical_futures(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    members: list[DailyDeliveryMember],
) -> tuple[set[str], set[str]]:
    """A completed TAIFEX historical date's writes and official no-trade rows.

    The completion proof was validated against the official reports and its
    run's member evidence, and a member key names the product, contract and
    session itself. Data needs the run's write evidence; a no-trade row counts
    only without it, and so does a member whose contract the reports do not list.
    None of them settles the daily work.
    """
    from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest
    from app.schemas.historical_backfill import HistoricalResultEvidence

    expected = {
        member.member_key
        for member in members
        if member.mapping_status == "mapped" and member.outcome_reason != "mapping_gap"
    }
    if not expected:
        return set(), set()
    items = (
        await db.execute(
            select(HistoricalBackfillItem.run_id, HistoricalBackfillItem.result_evidence)
            .join(HistoricalBackfillRequest)
            .where(
                HistoricalBackfillRequest.provider == plan.provider,
                HistoricalBackfillRequest.dataset_key == plan.dataset_key,
                HistoricalBackfillItem.trade_date == plan.trade_date,
                HistoricalBackfillItem.status == "completed",
                HistoricalBackfillItem.result_evidence.is_not(None),
            )
        )
    ).all()
    run_ids: set[UUID] = set()
    quiet: set[str] = set()
    # Contracts each whole-day proof lists; one listing it proves it was listed.
    listed: list[set[str]] = []
    for run_id, raw_evidence in items:
        try:
            evidence = HistoricalResultEvidence.model_validate(raw_evidence)
        except ValueError:
            continue
        if evidence.trade_date != plan.trade_date:
            continue
        if run_id is not None:
            run_ids.add(run_id)
        quiet.update(
            f"{row.product_code}|{row.contract_code}|{row.session}"
            for row in evidence.rows
            if row.no_trade
        )
        listed.append({row.contract_code for row in evidence.rows})
    # The five product reports list every listed contract, untraded ones included.
    # A frozen member whose contract none of them lists was no longer listed that
    # day, e.g. a contract past its last trading day in an older frozen universe.
    contracts = {
        member.member_key: member.contract_code
        for member in members
        if member.member_key in expected
    }
    unlisted = (
        {
            key
            for key, contract in contracts.items()
            if contract and all(contract not in day for day in listed)
        }
        if listed
        else set()
    )
    written: set[str] = set()
    if run_ids:
        written = set(
            await db.scalars(
                select(DeliveryMemberEvidence.member_key)
                .join(IngestionRun, IngestionRun.run_id == DeliveryMemberEvidence.run_id)
                .where(
                    DeliveryMemberEvidence.run_id.in_(run_ids),
                    IngestionRun.source == plan.provider,
                    IngestionRun.dataset_key == plan.dataset_key,
                    IngestionRun.schema_id == "futures_eod",
                    IngestionRun.batch_data_date == plan.trade_date,
                    IngestionRun.status.in_(("completed", "completed_with_errors")),
                )
            )
        )
    repaired = written & expected
    return repaired, ((quiet | unlisted) & expected) - repaired


async def get_plan(
    db: AsyncSession,
    plan_id: UUID,
    *,
    provider: str,
    allowed_datasets: list[str] | None,
) -> DeliveryPlanResponse:
    plan = await _plan_scope(db, plan_id, provider=provider, allowed_datasets=allowed_datasets)
    return await plan_response(db, plan)


async def plan_summary_response(db: AsyncSession, plan: DailyDeliveryPlan) -> DeliveryPlanResponse:
    """A plan's stored counts for a list: no member keys and no gap details.

    Classifying a plan reads every member and its write evidence; a list of
    plans would repeat that per row on every refresh. The per-plan summary
    read still classifies and lists the gaps.
    """
    from app.services.delivery_plan_summary import stored_summary_response

    parts = list(
        (
            await db.scalars(
                select(DailyDeliveryPart)
                .where(DailyDeliveryPart.plan_id == plan.plan_id)
                .order_by(DailyDeliveryPart.part_number)
            )
        ).all()
    )
    summary = await stored_summary_response(db, plan)
    return DeliveryPlanResponse(
        plan_id=plan.plan_id,
        execution_profile=execution_profile(plan.execution_profile),
        dataset_key=plan.dataset_key,
        provider=plan.provider,
        trade_date=plan.trade_date,
        release_id=plan.release_id,
        deadline_at=plan.deadline_at,
        status="complete" if plan_complete(summary) else "incomplete",
        parts=[
            DeliveryPartResponse(
                part_id=part.part_id,
                work_item_id=part.work_item_id,
                member_keys=[],
                member_sha256=part.member_sha256,
            )
            for part in parts
        ],
        summary=summary,
    )


async def plan_response(
    db: AsyncSession, plan: DailyDeliveryPlan, *, states: list[MemberState] | None = None
) -> DeliveryPlanResponse:
    """Shape a stored plan without Source scope; retired providers stay readable.

    ``states`` are the plan's member states when the caller has just classified
    them in this transaction; otherwise the plan is classified here.
    """
    plan_id = plan.plan_id
    parts = list(
        (
            await db.scalars(
                select(DailyDeliveryPart)
                .where(DailyDeliveryPart.plan_id == plan_id)
                .order_by(DailyDeliveryPart.part_number)
            )
        ).all()
    )
    members = list(
        (
            await db.scalars(
                select(DailyDeliveryMember)
                .where(DailyDeliveryMember.plan_id == plan_id)
                .order_by(DailyDeliveryMember.member_key)
            )
        ).all()
    )
    by_part: dict[UUID, list[str]] = {part.part_id: [] for part in parts}
    for member in members:
        by_part[member.part_id].append(member.member_key)
    if states is None:
        summary = await reconcile_plan(db, plan)
    else:
        from app.services.unlisted_symbols import plan_unlisted

        summary = summarize_states(plan, states, unlisted=await plan_unlisted(db, plan))
    from app.services.universe_supplement import plan_supplement

    supplementary = [row for _, row in sorted((await plan_supplement(db, plan)).items())]
    return DeliveryPlanResponse(
        plan_id=plan.plan_id,
        execution_profile=execution_profile(plan.execution_profile),
        dataset_key=plan.dataset_key,
        provider=plan.provider,
        trade_date=plan.trade_date,
        release_id=plan.release_id,
        deadline_at=plan.deadline_at,
        status="complete" if plan_complete(summary) else "incomplete",
        parts=[
            DeliveryPartResponse(
                part_id=part.part_id,
                work_item_id=part.work_item_id,
                member_keys=by_part[part.part_id],
                member_sha256=part.member_sha256,
            )
            for part in parts
        ],
        summary=summary,
        supplementary=supplementary,
    )


async def record_outcome(
    db: AsyncSession,
    plan_id: UUID,
    body: DeliveryOutcomeRequest,
    *,
    provider: str,
    allowed_datasets: list[str] | None,
) -> DeliverySummaryResponse:
    plan = await _plan_scope(db, plan_id, provider=provider, allowed_datasets=allowed_datasets)
    member = (
        await db.scalars(
            select(DailyDeliveryMember)
            .join(DailyDeliveryPart, DailyDeliveryPart.part_id == DailyDeliveryMember.part_id)
            .where(
                DailyDeliveryMember.plan_id == plan_id,
                DailyDeliveryMember.member_key == body.member_key,
                DailyDeliveryPart.work_item_id == body.work_item_id,
            )
            # Lock only the member: a summary writer holds the plan lock while it
            # updates part counts, so locking the joined part too would invert the
            # plan -> part order and deadlock with it.
            .with_for_update(of=DailyDeliveryMember)
        )
    ).one_or_none()
    if member is None:
        raise FullMarketError("Outcome member is outside the frozen plan part", 409)
    from app.services.delivery_plan_summary import refresh_part_summary, stored_summary_response

    if body.outcome == "no_data" and member.mapping_status != "mapped":
        raise FullMarketError("Mapping gaps cannot be classified as no_data", 422)
    corroboration = None
    if body.outcome == "no_data" and body.evidence is not None:
        if (
            body.evidence.source_symbol != member.provider_symbol
            or body.evidence.trade_date != plan.trade_date
            or body.evidence.session != member.session
        ):
            raise FullMarketError(
                "No-data evidence does not match provider symbol/date/session", 422
            )
        dataset = await db.get(DatasetRegistry, plan.dataset_key)
        assert dataset is not None  # Dataset existence was checked by _plan_scope.
        await _require_elapsed_delivery(
            db,
            dataset,
            plan.trade_date,
            observed_at=body.evidence.observed_at,
            sessions={cast(Literal["regular", "after_hours"], member.session or "regular")},
            action="No-data evidence",
            timestamp_field="observed_at",
            plan_id=plan.plan_id,
        )
        if body.evidence.source_status == NO_RECORD:
            corroboration = await corroborate_no_record(db, plan, member, dataset)
            if corroboration is None:
                # Left as reported before, the member keeps its retries until the daily
                # bar settles or the provider publishes the record after all.
                raise FullMarketError(
                    "No-record evidence is not corroborated by the same day's daily bar",
                    409,
                    code="no_data_not_corroborated",
                )
    evidence = body.evidence.model_dump(mode="json") if body.evidence else None
    if (
        member.outcome,
        member.outcome_reason,
        member.outcome_evidence,
    ) == (body.outcome, body.reason, evidence):
        return await stored_summary_response(db, plan)
    if member.outcome == "no_data":
        raise FullMarketError("No-data evidence is immutable; resolve through canonical data", 409)
    member.outcome_history = [
        *(member.outcome_history or []),
        {
            "outcome": body.outcome,
            "reason": body.reason,
            "evidence": evidence,
            **({"corroboration": corroboration} if corroboration is not None else {}),
            "recorded_at": utc_now().isoformat(),
        },
    ]
    member.outcome = body.outcome
    member.outcome_reason = body.reason
    member.outcome_evidence = evidence
    member.outcome_at = utc_now()
    # An outcome reclassifies only its member's part; the response reuses the
    # stored counts instead of classifying the cohort again.
    await refresh_part_summary(db, plan.plan_id, member.part_id)
    from app.services.official_halts import OFFICIAL_NO_DATA_REASONS, citing_feeds

    if body.outcome == "no_data" and body.reason in OFFICIAL_NO_DATA_REASONS:
        from app.services.delivery_plan_summary import refresh_summaries_for_historical_members

        # A provider feed of the same market that cites this record reclassifies too.
        for cited_provider, cited_dataset in citing_feeds(plan.provider, plan.dataset_key):
            await refresh_summaries_for_historical_members(
                db,
                provider=cited_provider,
                dataset_key=cited_dataset,
                trade_date=plan.trade_date,
                member_keys={member.member_key},
            )
        from app.services.historical_backfill import recheck_citing_dates

        # A citing feed's backfilled date of the same day may now complete as well.
        await recheck_citing_dates(
            db, provider=plan.provider, dataset_key=plan.dataset_key, trade_date=plan.trade_date
        )
    await db.commit()
    return await stored_summary_response(db, plan)


def _validate_reference_member(
    request: IndexConstituentsIngressRequest | IndexChangesIngressRequest,
    trade_date: date,
    expected: set[str],
    universe: Mapping[str, UniverseMember],
) -> None:
    """A reference document part is one frozen member, whatever constituents it lists.

    Its rows are the document's constituents, not plan members, so neither the
    unlisted rules nor the per-row currency checks apply.  A constituent report
    speaks for the plan's own trading day; a change workbook for its latest
    effective date, which its contract already keeps on or before the plan's.
    """
    payload = request.payload
    key = index_reference_member(request.schema_id, payload.model_dump(mode="json"))
    frozen = universe.get(key)
    if key not in expected or frozen is None:
        raise FullMarketError("Payload contains members outside the declared plan part", 409)
    if frozen.mapping_status != "mapped":
        raise FullMarketError("Mapping-gap members cannot be submitted as data", 409)
    document = payload.batch.document
    provider_symbol: str
    if isinstance(request, IndexConstituentsIngressRequest):
        provider_symbol = document.series
        if document.document_date != trade_date:
            raise FullMarketError("Payload row trade date differs from frozen plan", 409)
    else:
        provider_symbol = request.payload.batch.index.code
    if provider_symbol != frozen.provider_symbol:
        raise FullMarketError("Payload provider symbol differs from frozen universe", 409)


async def validate_ingest_part(
    db: AsyncSession, request: IngressRequest, dataset: DatasetRegistry
) -> UUID | None:
    """Bind a full-market request to one frozen part before raw persistence."""
    governance = (dataset.config or {}).get("full_market") or {}
    delivery = getattr(request, "delivery", None)
    work_item_id = getattr(delivery, "work_item_id", None)
    if isinstance(request, IntradayMonthIngressRequest) and not (
        isinstance(work_item_id, str) and work_item_id.startswith("historical:")
    ):
        # A month of history belongs to no daily part, only to a month backfill (#731).
        raise FullMarketError("Intraday month history is not a daily delivery", 409)
    from app.services.historical_backfill import member_evidence_feed

    if (
        isinstance(work_item_id, str)
        and work_item_id.startswith("historical:")
        and isinstance(
            request,
            (
                MarketEODIngressRequest,
                MarketEODIngressRequestV2,
                ExchangeDailyQuoteIngressRequest,
                IntradayPartitionIngressRequest,
                IntradayMonthIngressRequest,
                *INSTITUTIONAL_FLOW_REQUESTS,
                CorporateActionCalendarIngressRequest,
            ),
        )
        and member_evidence_feed(request.source, dataset.dataset_key)
    ):
        from app.services.historical_backfill import (
            HistoricalBackfillError,
            validate_eod_historical_delivery,
        )

        try:
            await validate_eod_historical_delivery(db, request)
        except HistoricalBackfillError as exc:
            raise FullMarketError(str(exc), 409) from exc
        return None
    if isinstance(request, IntradayMonthIngressRequest):
        raise FullMarketError("Intraday month history is not a daily delivery", 409)
    if (
        isinstance(request, FuturesEODIngressRequest)
        and isinstance(work_item_id, str)
        and work_item_id.startswith("historical:")
    ):
        from app.services.historical_backfill import (
            HistoricalBackfillError,
            validate_futures_historical_delivery,
        )

        try:
            await validate_futures_historical_delivery(db, request)
        except HistoricalBackfillError as exc:
            raise FullMarketError(str(exc), 409) from exc
        return None
    if not isinstance(work_item_id, str) or not work_item_id.startswith("fp1:"):
        if governance.get("required"):
            raise FullMarketError("This feed requires a frozen full-market work item", 409)
        return None
    part = (
        await db.scalars(
            select(DailyDeliveryPart).where(DailyDeliveryPart.work_item_id == work_item_id)
        )
    ).one_or_none()
    if part is None:
        raise FullMarketError("Unknown full-market work item", 409)
    plan = await db.get(DailyDeliveryPlan, part.plan_id)
    if plan is None or plan.dataset_key != request.dataset_key or plan.provider != request.source:
        raise FullMarketError("Work item scope mismatch", 409)
    sessions: set[Literal["regular", "after_hours"]] = (
        {row.session for row in request.payload.data}
        if isinstance(request, FuturesEODIngressRequest)
        else {"regular"}
    )
    await _require_elapsed_delivery(
        db,
        dataset,
        plan.trade_date,
        observed_at=request.fetched_at,
        sessions=sessions,
        action="Actual ingress",
        timestamp_field="fetched_at",
        plan_id=plan.plan_id,
    )
    if (
        delivery is None
        or request.payload.batch.data_date != plan.trade_date
        or delivery.target_data_date != plan.trade_date
    ):
        raise FullMarketError("Work item trade date mismatch", 409)
    frozen_members = (
        await db.scalars(
            select(DailyDeliveryMember).where(DailyDeliveryMember.part_id == part.part_id)
        )
    ).all()
    expected = {member.member_key for member in frozen_members}
    universe = {
        member.member_key: member
        for member in (
            await db.scalars(
                select(UniverseMember).where(
                    UniverseMember.release_id == plan.release_id,
                    UniverseMember.member_key.in_(expected),
                )
            )
        ).all()
    }
    if isinstance(request, INDEX_REFERENCE_REQUESTS):
        _validate_reference_member(request, plan.trade_date, expected, universe)
        return part.part_id
    if isinstance(request, FuturesEODIngressRequest):
        actual = {
            f"{row.product_code}|{row.contract_code}|{row.session}" for row in request.payload.data
        }
    else:
        actual = {row.symbol for row in request.payload.data}
    unlisted = actual - expected
    from app.services.universe_supplement import plan_supplement

    supplement: dict[str, dict] = {}
    if unlisted:
        # Another part's member stays bound to its own part, even when a stale
        # supplement also names it.
        if await db.scalar(
            select(DailyDeliveryMember.member_key)
            .where(
                DailyDeliveryMember.plan_id == plan.plan_id,
                DailyDeliveryMember.member_key.in_(sorted(unlisted)),
            )
            .limit(1)
        ):
            raise FullMarketError("Payload contains members outside the declared plan part", 409)
        supplement = await plan_supplement(db, plan)
    if unlisted - set(supplement):
        unlisted = unlisted - set(supplement)
        from app.services.unlisted_symbols import unlisted_allowed

        # Served rows outside the list are written, never counted toward expected.
        if not await unlisted_allowed(
            db, provider=plan.provider, dataset_key=plan.dataset_key, symbols=unlisted
        ):
            raise FullMarketError("Payload contains members outside the declared plan part", 409)
    declaration = parse_dataset_contract_declaration(dataset.config)
    assert declaration is not None
    for row in request.payload.data:
        key = (
            f"{row.product_code}|{row.contract_code}|{row.session}"
            if isinstance(row, FuturesEODRow)
            else row.symbol
        )
        frozen = universe.get(key)
        if frozen is None and key in supplement:
            # A requested catalogue symbol keeps the identity its supplement froze.
            row_symbol = getattr(row, "source_symbol", None)
            if (
                not isinstance(row, MarketEODRow)
                or (row.currency or declaration.defaults.currency) != supplement[key]["currency"]
                or row_symbol is not None
                and row_symbol != supplement[key]["provider_symbol"]
            ):
                raise FullMarketError("Payload differs from the frozen supplement", 409)
            continue
        if frozen is None:
            # Unlisted rows carry the dataset's own currency; no list states another.
            if (
                isinstance(row, MarketEODRow)
                and (row.currency or declaration.defaults.currency) != declaration.defaults.currency
            ):
                raise FullMarketError("Unlisted payload currency differs from the dataset", 409)
            continue
        # A whole-market provider's served row proves the gap member has data.
        if frozen.mapping_status != "mapped" and not delivers_unlisted(
            plan.provider, plan.dataset_key
        ):
            raise FullMarketError("Mapping-gap members cannot be submitted as data", 409)
        if isinstance(
            row,
            (
                MarketEODRow,
                MarketMinuteRow,
                IntradayPartitionRow,
                InstitutionalFlowSummaryRow,
                InstitutionalFlowStockRow,
                PanelTableRow,
            ),
        ):
            effective_currency = (
                row.currency if isinstance(row, MarketEODRow) else None
            ) or declaration.defaults.currency
            if effective_currency != frozen.currency:
                raise FullMarketError("Payload currency differs from frozen universe", 409)
            source_symbol = row.source_symbol
            if isinstance(row, PanelTableRow) and source_symbol is None:
                source_symbol = row.symbol
            if source_symbol is not None and source_symbol != frozen.provider_symbol:
                raise FullMarketError("Payload provider symbol differs from frozen universe", 409)
        if isinstance(row, ExchangeDailyQuoteRow) and row.currency != frozen.currency:
            # The exchange's listed code is the member; its counter is the currency.
            raise FullMarketError("Payload currency differs from frozen universe", 409)
    if any(row.trade_date != plan.trade_date for row in request.payload.data):
        raise FullMarketError("Payload row trade date differs from frozen plan", 409)
    return part.part_id


async def publish_universe(
    db: AsyncSession,
    release_id: UUID,
    body: UniversePublishRequest,
    *,
    actor: str,
) -> UniverseReleaseResponse:
    identity = await db.get(UniverseRelease, release_id)
    if identity is None:
        raise FullMarketError("Universe release not found", 404)
    await db.execute(
        select(DatasetRegistry)
        .where(DatasetRegistry.dataset_key == identity.dataset_key)
        .with_for_update()
    )
    release = (
        await db.scalars(
            select(UniverseRelease)
            .where(UniverseRelease.release_id == release_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    ).one_or_none()
    if release is None:
        raise FullMarketError("Universe release not found", 404)
    if release.status == "published":
        return _release_response(release)
    await db.execute(
        select(DatasetRegistry)
        .where(DatasetRegistry.dataset_key == release.dataset_key)
        .with_for_update()
    )
    prior = (
        await db.scalars(
            select(UniverseRelease)
            .where(
                UniverseRelease.dataset_key == release.dataset_key,
                UniverseRelease.provider == release.provider,
                UniverseRelease.status == "published",
            )
            .order_by(UniverseRelease.effective_date.desc())
            .limit(1)
        )
    ).one_or_none()
    if prior is None and not body.first_baseline_approved:
        raise FullMarketError("First full-market baseline requires explicit audited approval", 409)
    if prior is not None and body.first_baseline_approved:
        raise FullMarketError("First baseline approval is invalid after publication", 409)
    if prior is not None and release.change_ratio > UNIVERSE_AUTO_PUBLISH_MAX_CHANGE_RATIO:
        if not body.threshold_exception_approved:
            raise FullMarketError(
                "Candidate exceeds change limit and requires explicit exception", 409
            )
    members = list(
        (
            await db.scalars(
                select(UniverseMember)
                .where(UniverseMember.release_id == release_id)
                .order_by(UniverseMember.member_key)
            )
        ).all()
    )
    listing = await _listing_dates(db, release_id)
    canonical = [_member_columns(member, listing) for member in members]
    # Submission uses Python string ordering; database collation can differ for
    # punctuation, case and futures session names.
    canonical.sort(key=lambda member: member["member_key"])
    if _digest(canonical) != release.member_sha256:
        raise FullMarketError("Universe membership digest mismatch", 409)
    release.status = "published"
    release.published_at = utc_now()
    release.published_by = actor
    release.approval_note = body.evidence_note
    await db.flush()
    await _record_candidates(db, release)
    return _release_response(release)


async def _release_member_values(db: AsyncSession, release_id: UUID) -> list[dict]:
    members = list(
        (
            await db.scalars(
                select(UniverseMember)
                .where(UniverseMember.release_id == release_id)
                .order_by(UniverseMember.member_key)
            )
        ).all()
    )
    listing = await _listing_dates(db, release_id)
    values = [_member_columns(member, listing) for member in members]
    # Submission uses Python string ordering; database collation can differ for
    # punctuation, case and futures session names.
    values.sort(key=lambda member: member["member_key"])
    return values


async def reconcile_taifex_rollover_candidates(
    db: AsyncSession,
    *,
    apply: bool,
    actor: str = "repair:taifex_dated_roll",
) -> list[dict]:
    """Preview or publish one latest safe TAIFEX candidate per date.

    Existing duplicate candidates remain immutable audit records.  This repair
    only promotes the newest structurally safe candidate when no exact-date
    release is already published, and is therefore idempotent.
    """
    dataset = (
        await db.scalars(
            select(DatasetRegistry)
            .where(DatasetRegistry.dataset_key == "tw_futures_eod")
            .with_for_update()
        )
    ).one_or_none()
    if dataset is None:
        return []
    candidates = list(
        (
            await db.scalars(
                select(UniverseRelease)
                .where(
                    UniverseRelease.dataset_key == "tw_futures_eod",
                    UniverseRelease.provider == "taifex",
                    UniverseRelease.status == "candidate",
                )
                .order_by(UniverseRelease.effective_date, UniverseRelease.created_at)
                .with_for_update()
            )
        ).all()
    )
    latest_by_date: dict[date, UniverseRelease] = {}
    candidate_counts: dict[date, int] = {}
    for candidate in candidates:
        latest_by_date[candidate.effective_date] = candidate
        candidate_counts[candidate.effective_date] = (
            candidate_counts.get(candidate.effective_date, 0) + 1
        )

    results: list[dict] = []
    for effective_date in sorted(latest_by_date):
        candidate = latest_by_date[effective_date]
        exact_published = await db.scalar(
            select(UniverseRelease.release_id).where(
                UniverseRelease.dataset_key == "tw_futures_eod",
                UniverseRelease.provider == "taifex",
                UniverseRelease.effective_date == effective_date,
                UniverseRelease.status == "published",
            )
        )
        if exact_published is not None:
            results.append(
                {
                    "effective_date": effective_date.isoformat(),
                    "release_id": str(candidate.release_id),
                    "candidate_count": candidate_counts[effective_date],
                    "action": "already_published",
                }
            )
            continue
        prior = (
            await db.scalars(
                select(UniverseRelease)
                .where(
                    UniverseRelease.dataset_key == "tw_futures_eod",
                    UniverseRelease.provider == "taifex",
                    UniverseRelease.status == "published",
                    UniverseRelease.effective_date < effective_date,
                )
                .order_by(
                    UniverseRelease.effective_date.desc(),
                    UniverseRelease.created_at.desc(),
                )
                .limit(1)
            )
        ).one_or_none()
        candidate_values = await _release_member_values(db, candidate.release_id)
        full_digest_valid = _digest(candidate_values) == candidate.member_sha256
        semantic_digest_valid = (
            _semantic_member_digest(candidate_values) == candidate.semantic_member_sha256
        )
        prior_values = await _release_member_values(db, prior.release_id) if prior else []
        safe = bool(
            prior
            and full_digest_valid
            and semantic_digest_valid
            and _taifex_dated_roll_is_safe(
                {row["member_key"]: row for row in _semantic_members(prior_values)},
                {row["member_key"]: row for row in _semantic_members(candidate_values)},
                effective_date=effective_date,
            )
        )
        action = "would_publish" if safe else "manual_review"
        if safe and apply:
            candidate.status = "published"
            candidate.published_at = utc_now()
            candidate.published_by = actor
            candidate.approval_note = (
                "Reconciled bounded forward-only TAIFEX dated contract rollover."
            )
            await db.flush()
            action = "published"
        results.append(
            {
                "effective_date": effective_date.isoformat(),
                "release_id": str(candidate.release_id),
                "candidate_count": candidate_counts[effective_date],
                "action": action,
                "full_digest_valid": full_digest_valid,
                "semantic_digest_valid": semantic_digest_valid,
            }
        )
    if apply:
        await db.commit()
    else:
        await db.rollback()
    return results
