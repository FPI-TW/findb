"""Persist affected-plan summaries on writes, with a bounded legacy backfill."""

import logging
import time
from collections import Counter
from datetime import date, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import case, exists, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import PanelPartition
from app.models.raw import RawMarketPayload
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    DeliveryMemberEvidence,
    IngestionRun,
)
from app.schemas.full_market import DeliverySummaryResponse
from app.services.eod_completion import MEMBER_COMPLETION_SCHEMAS
from app.utils import utc_now

if TYPE_CHECKING:
    from app.services.full_market import MemberState

logger = logging.getLogger(__name__)

TERMINAL_RUN_STATUSES = frozenset({"completed", "completed_with_errors", "failed"})
# Fields describing the newest run in the plan scope; a writer that observed an
# older run must never overwrite a newer one recorded without the plan lock.
LATEST_RUN_FIELDS = (
    "latest_run_id",
    "latest_run_created_at",
    "last_fetched_at",
    "last_failure_code",
    "policy_outcome",
)
COUNT_FIELDS = (
    "data_count",
    "no_data_count",
    "missing_count",
    "blocked_count",
    "unavailable_count",
)
PART_COUNT_FIELDS = (*COUNT_FIELDS, "mapping_gap_count")


def _part_counts(states) -> dict[UUID, dict[str, int]]:
    """Group classified members into each part's share of the plan summary."""
    tallies: dict[UUID, Counter] = {}
    for item in states:
        tally = tallies.setdefault(item.member.part_id, Counter())
        tally[f"{item.state}_count"] += 1
        if item.state == "unavailable" and item.reason == "mapping_gap":
            tally["mapping_gap_count"] += 1
    return {
        part_id: {key: tally[key] for key in PART_COUNT_FIELDS}
        for part_id, tally in tallies.items()
    }


def _not_older(created_at, run_id):
    summary = DailyDeliveryPlanSummary
    return or_(
        summary.latest_run_created_at.is_(None),
        tuple_(created_at, run_id) >= tuple_(summary.latest_run_created_at, summary.latest_run_id),
    )


async def refresh_plan_summary(db: AsyncSession, plan_id: UUID) -> list["MemberState"] | None:
    """Serialize refreshes for a plan, and publish within the writer's transaction.

    Flush before locking so the current run/evidence/outcome participates. The
    plan lock serializes competing writers; READ COMMITTED queries after acquiring
    it observe the previous holder's committed changes as well as our own.
    Returns the member states it classified, or None without a plan.
    """
    from app.services.full_market import classify_plan

    await db.flush()
    started = time.perf_counter()
    plan = await db.scalar(
        select(DailyDeliveryPlan).where(DailyDeliveryPlan.plan_id == plan_id).with_for_update()
    )
    if plan is None:
        return None
    locked = time.perf_counter()
    states = await classify_plan(db, plan)
    reconciled = time.perf_counter()
    parts = _part_counts(states)
    if parts:
        await db.execute(
            update(DailyDeliveryPart),
            [{"part_id": part_id, **counts} for part_id, counts in sorted(parts.items())],
        )
    totals = {key: sum(counts[key] for counts in parts.values()) for key in COUNT_FIELDS}
    scope = (
        select(IngestionRun)
        .join(DailyDeliveryPart, DailyDeliveryPart.part_id == IngestionRun.delivery_part_id)
        .where(DailyDeliveryPart.plan_id == plan_id)
    )
    latest = await db.scalar(
        scope.order_by(IngestionRun.created_at.desc(), IngestionRun.run_id.desc()).limit(1)
    )
    fetched = (
        await db.scalar(
            select(RawMarketPayload.fetched_at).where(
                RawMarketPayload.raw_payload_id == latest.raw_payload_id
            )
        )
        if latest and latest.raw_payload_id
        else None
    )
    completed = await db.scalar(
        select(func.max(IngestionRun.completed_at))
        .join(DailyDeliveryPart, DailyDeliveryPart.part_id == IngestionRun.delivery_part_id)
        .where(
            DailyDeliveryPart.plan_id == plan_id,
            IngestionRun.status.in_(("completed", "completed_with_errors")),
            select(DeliveryMemberEvidence.run_id)
            .where(DeliveryMemberEvidence.run_id == IngestionRun.run_id)
            .exists(),
        )
    )
    from app.services.unlisted_symbols import plan_unlisted

    now = utc_now()
    values = {
        "plan_id": plan_id,
        "expected_count": len(states),
        **totals,
        "unlisted_data_count": len(await plan_unlisted(db, plan)),
        "latest_run_id": latest.run_id if latest else None,
        "latest_run_created_at": latest.created_at if latest else None,
        "last_fetched_at": fetched,
        "last_completed_at": completed,
        "last_failure_code": latest.failure_code if latest else None,
        "policy_outcome": latest.policy_outcome if latest else None,
        "updated_at": now,
        "parts_synced_at": now,
    }
    stmt = insert(DailyDeliveryPlanSummary).values(**values)
    newer = _not_older(stmt.excluded.latest_run_created_at, stmt.excluded.latest_run_id)
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[DailyDeliveryPlanSummary.plan_id],
            set_={
                key: case((newer, stmt.excluded[key]), else_=getattr(DailyDeliveryPlanSummary, key))
                if key in LATEST_RUN_FIELDS
                else stmt.excluded[key]
                for key in values
                if key != "plan_id"
            },
        )
    )
    finished = time.perf_counter()
    logger.info(
        "Plan summary refreshed: plan_id=%s scope=plan members=%s lock_wait_ms=%.1f "
        "reconcile_ms=%.1f total_ms=%.1f",
        plan_id,
        len(states),
        (locked - started) * 1000,
        (reconciled - locked) * 1000,
        (finished - started) * 1000,
    )
    return states


async def _parts_synced(db: AsyncSession, plan_id: UUID, part_id: UUID):
    """Read the summary and one part together, or None when counts are not trusted."""
    row = (
        await db.execute(
            select(DailyDeliveryPlanSummary, DailyDeliveryPart)
            .join(DailyDeliveryPart, DailyDeliveryPart.plan_id == DailyDeliveryPlanSummary.plan_id)
            .where(
                DailyDeliveryPlanSummary.plan_id == plan_id,
                DailyDeliveryPart.part_id == part_id,
            )
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return None
    stored, part = row
    if stored.parts_synced_at is None or stored.parts_synced_at != stored.updated_at:
        return None
    if part.data_count is None:
        return None
    return stored, part


async def _classify_part(db: AsyncSession, plan: DailyDeliveryPlan, part_id: UUID):
    from app.services.full_market import classify_plan

    members = list(
        await db.scalars(
            select(DailyDeliveryMember)
            .where(DailyDeliveryMember.part_id == part_id)
            .order_by(DailyDeliveryMember.member_key)
        )
    )
    states = await classify_plan(db, plan, members)
    return _part_counts(states).get(part_id, dict.fromkeys(PART_COUNT_FIELDS, 0)), len(states)


async def refresh_part_summary(
    db: AsyncSession, plan_id: UUID, part_id: UUID, run: IngestionRun | None = None
) -> None:
    """Reclassify one part under the plan lock and apply its difference.

    Falls back to a full refresh whenever the stored part counts cannot be
    trusted: never initialized, written by another release, or sequenced data
    whose group completeness spans runs.
    """
    from app.services.full_market import SEQUENCED_DATASETS

    await db.flush()
    started = time.perf_counter()
    plan = await db.scalar(
        select(DailyDeliveryPlan).where(DailyDeliveryPlan.plan_id == plan_id).with_for_update()
    )
    if plan is None:
        return
    synced = (
        None
        if plan.dataset_key in SEQUENCED_DATASETS
        else await _parts_synced(db, plan_id, part_id)
    )
    if synced is None:
        await refresh_plan_summary(db, plan_id)
        return
    _, part = synced
    locked = time.perf_counter()
    counts, members = await _classify_part(db, plan, part_id)
    reconciled = time.perf_counter()
    delta = {key: counts[key] - getattr(part, key) for key in COUNT_FIELDS}
    await db.execute(
        update(DailyDeliveryPart).where(DailyDeliveryPart.part_id == part_id).values(**counts)
    )
    from app.services.provider_metadata import delivers_unlisted
    from app.services.unlisted_symbols import plan_unlisted

    # Unlisted writes are not members of any part; recount them for the whole plan,
    # but only when this part's run wrote one. Outcomes and historical repairs never do.
    unlisted = (
        {"unlisted_data_count": len(await plan_unlisted(db, plan))}
        if (plan.supplement_id is not None or delivers_unlisted(plan.provider, plan.dataset_key))
        and run is not None
        and await _wrote_unlisted(db, plan_id, run.run_id)
        else {}
    )
    now = utc_now()
    await db.execute(
        update(DailyDeliveryPlanSummary)
        .where(DailyDeliveryPlanSummary.plan_id == plan_id)
        .values(
            **{
                key: getattr(DailyDeliveryPlanSummary, key) + value
                for key, value in delta.items()
                if value
            },
            **unlisted,
            updated_at=now,
            parts_synced_at=now,
        )
    )
    if run is not None:
        await _advance_latest_run(db, plan_id, run)
        if (
            run.status in ("completed", "completed_with_errors")
            and run.completed_at is not None
            and await db.scalar(select(exists().where(DeliveryMemberEvidence.run_id == run.run_id)))
        ):
            await db.execute(
                update(DailyDeliveryPlanSummary)
                .where(DailyDeliveryPlanSummary.plan_id == plan_id)
                .values(
                    last_completed_at=func.greatest(
                        DailyDeliveryPlanSummary.last_completed_at, run.completed_at
                    )
                )
            )
    finished = time.perf_counter()
    logger.info(
        "Plan summary refreshed: plan_id=%s scope=part members=%s lock_wait_ms=%.1f "
        "reconcile_ms=%.1f total_ms=%.1f",
        plan_id,
        members,
        (locked - started) * 1000,
        (reconciled - locked) * 1000,
        (finished - started) * 1000,
    )


async def _wrote_unlisted(db: AsyncSession, plan_id: UUID, run_id: UUID) -> bool:
    """Whether the run's write evidence names a symbol outside the plan's members."""
    return bool(
        await db.scalar(
            select(
                exists().where(
                    DeliveryMemberEvidence.run_id == run_id,
                    ~exists().where(
                        DailyDeliveryMember.plan_id == plan_id,
                        DailyDeliveryMember.member_key == DeliveryMemberEvidence.member_key,
                    ),
                )
            )
        )
    )


async def stored_summary_response(
    db: AsyncSession, plan: DailyDeliveryPlan, *, now: datetime | None = None
) -> DeliverySummaryResponse:
    """Shape the stored counts; gaps stay with reads that classify the cohort."""
    from app.services.full_market import reconcile_plan, summary_response

    stored = await db.scalar(
        select(DailyDeliveryPlanSummary)
        .where(DailyDeliveryPlanSummary.plan_id == plan.plan_id)
        .execution_options(populate_existing=True)
    )
    mapping_gap = await db.scalar(
        select(func.sum(DailyDeliveryPart.mapping_gap_count)).where(
            DailyDeliveryPart.plan_id == plan.plan_id
        )
    )
    if (
        stored is None
        or stored.parts_synced_at != stored.updated_at
        or mapping_gap is None
        or await db.scalar(
            select(
                exists().where(
                    DailyDeliveryPart.plan_id == plan.plan_id,
                    DailyDeliveryPart.data_count.is_(None),
                )
            )
        )
    ):
        return await reconcile_plan(db, plan, now=now, gap_limit=0)
    return summary_response(
        plan,
        expected=stored.expected_count,
        data=stored.data_count,
        no_data=stored.no_data_count,
        missing=stored.missing_count,
        blocked=stored.blocked_count,
        unavailable=stored.unavailable_count,
        mapping_gap=mapping_gap,
        now=now,
        gaps=[],
        unlisted_data=stored.unlisted_data_count,
    )


async def plan_complete_with_part(db: AsyncSession, plan: DailyDeliveryPlan, part_id: UUID) -> bool:
    """Whether the plan is complete once this part's pending writes count.

    Reads the committed summary and part together and reclassifies only the
    part; untrusted counts fall back to classifying the whole cohort.
    """
    from app.services.full_market import SEQUENCED_DATASETS, plan_complete, reconcile_plan

    await db.flush()
    synced = (
        None
        if plan.dataset_key in SEQUENCED_DATASETS
        else await _parts_synced(db, plan.plan_id, part_id)
    )
    if synced is None:
        return plan_complete(await reconcile_plan(db, plan, gap_limit=0))
    stored, part = synced
    counts, _ = await _classify_part(db, plan, part_id)
    settled = sum(
        getattr(stored, key) - getattr(part, key) + counts[key]
        for key in ("data_count", "no_data_count", "unavailable_count")
    )
    return settled == stored.expected_count


async def stored_plan_complete(db: AsyncSession, plan_id: UUID) -> bool:
    """Whether the plan's stored summary shows it complete.

    Only for a caller that refreshed the summary in this transaction, under the
    plan lock it still holds: the counts then include its own writes.
    """
    summary = DailyDeliveryPlanSummary
    row = (
        await db.execute(
            select(
                summary.expected_count,
                summary.data_count + summary.no_data_count + summary.unavailable_count,
            ).where(summary.plan_id == plan_id)
        )
    ).one_or_none()
    return row is not None and row[0] == row[1]


async def stored_counts(db: AsyncSession, plan_id: UUID) -> tuple | None:
    """The summary counts with their write stamp, for drift checks."""
    summary = DailyDeliveryPlanSummary
    row = (
        await db.execute(
            select(
                summary.updated_at,
                summary.expected_count,
                *(getattr(summary, key) for key in COUNT_FIELDS),
            ).where(summary.plan_id == plan_id)
        )
    ).one_or_none()
    return tuple(row) if row else None


async def correct_summary_drift(
    db: AsyncSession,
    plan_id: UUID,
    before: tuple | None,
    summary: DeliverySummaryResponse,
) -> bool:
    """Compare a periodic full classification with the stored counts.

    ``before`` is read ahead of the classification; a summary written meanwhile
    is not comparable and waits for the next scan. Only true drift refreshes.
    """
    if before is None or await stored_counts(db, plan_id) != before:
        return False
    reconciled = (
        summary.expected,
        summary.data,
        summary.no_data,
        summary.missing,
        summary.blocked,
        summary.unavailable,
    )
    if before[1:] == reconciled:
        return False
    logger.warning(
        "Plan summary drift corrected: plan_id=%s stored=%s reconciled=%s",
        plan_id,
        before[1:],
        reconciled,
    )
    await refresh_plan_summary(db, plan_id)
    return True


async def _advance_latest_run(db: AsyncSession, plan_id: UUID, run: IngestionRun) -> bool:
    """Monotonically publish a run's metadata; False when no summary row exists."""
    fetched = (
        await db.scalar(
            select(RawMarketPayload.fetched_at).where(
                RawMarketPayload.raw_payload_id == run.raw_payload_id
            )
        )
        if run.raw_payload_id
        else None
    )
    now = utc_now()
    updated = await db.execute(
        update(DailyDeliveryPlanSummary)
        .where(
            DailyDeliveryPlanSummary.plan_id == plan_id,
            _not_older(run.created_at, run.run_id),
        )
        .values(
            latest_run_id=run.run_id,
            latest_run_created_at=run.created_at,
            last_fetched_at=fetched,
            last_failure_code=run.failure_code,
            policy_outcome=run.policy_outcome,
            # Metadata leaves the part counts as they were, so they stay in sync.
            updated_at=now,
            parts_synced_at=case(
                (
                    DailyDeliveryPlanSummary.parts_synced_at == DailyDeliveryPlanSummary.updated_at,
                    now,
                ),
                else_=DailyDeliveryPlanSummary.parts_synced_at,
            ),
        )
        .returning(DailyDeliveryPlanSummary.plan_id)
    )
    return updated.scalar_one_or_none() is not None or bool(
        await db.scalar(select(exists().where(DailyDeliveryPlanSummary.plan_id == plan_id)))
    )


async def record_run_created(db: AsyncSession, run: IngestionRun) -> None:
    """Publish a new run; only terminal or sequenced runs can move completeness.

    A non-terminal run adds no canonical or member evidence, so the bound plan
    only advances its latest-run metadata, without the plan lock or a reconcile.
    A sequenced retry immediately invalidates its group and still reconciles.
    """
    if run.status in TERMINAL_RUN_STATUSES or run.delivery_mode == "sequenced_snapshot":
        await refresh_summaries_for_run(db, run)
        return
    if run.delivery_part_id is None:
        return
    await db.flush()
    plan_id = await db.scalar(
        select(DailyDeliveryPart.plan_id).where(DailyDeliveryPart.part_id == run.delivery_part_id)
    )
    if plan_id is None:
        return
    if not await _advance_latest_run(db, plan_id, run):
        # Counts cannot be invented; an uninitialized plan takes the full path.
        await refresh_plan_summary(db, plan_id)


async def refresh_summaries_for_run(db: AsyncSession, run: IngestionRun) -> None:
    """Update only the parts a run can have changed.

    A daily run changes its bound part, and a panel delivery also the earlier
    dates of its window it stored; a sequenced retry invalidates a group
    across runs, so its plan refreshes in full. A historical run repairs only the
    members it actually wrote, in that date's plans for its provider.
    """
    if run.delivery_part_id is not None:
        plan_id = await db.scalar(
            select(DailyDeliveryPart.plan_id).where(
                DailyDeliveryPart.part_id == run.delivery_part_id
            )
        )
        if plan_id is None:
            return
        if run.delivery_mode == "sequenced_snapshot":
            await refresh_plan_summary(db, plan_id)
        else:
            await refresh_part_summary(db, plan_id, run.delivery_part_id, run)
        if run.schema_id == "panel_table" and run.status in ("completed", "completed_with_errors"):
            await _refresh_panel_window(db, run)
        return
    if (
        run.batch_data_date is None
        or run.schema_id not in MEMBER_COMPLETION_SCHEMAS
        or run.status not in ("completed", "completed_with_errors")
        # A month of history (#731) covers only days without a daily plan.
        or (run.schema_id, run.schema_version) == ("intraday_partition", 2)
    ):
        return
    await db.flush()
    from app.services.complement_feeds import complemented_feed

    # A complement feed's write also counts in its primary feed's plans (#852).
    feeds = [(run.source, run.dataset_key)]
    if (primary := complemented_feed(run.source or "", run.dataset_key)) is not None:
        feeds.append(primary)
    for provider, dataset_key in feeds:
        parts = (
            await db.execute(
                select(DailyDeliveryMember.plan_id, DailyDeliveryMember.part_id)
                .join(DailyDeliveryPlan, DailyDeliveryPlan.plan_id == DailyDeliveryMember.plan_id)
                .where(
                    DailyDeliveryPlan.provider == provider,
                    DailyDeliveryPlan.dataset_key == dataset_key,
                    DailyDeliveryPlan.trade_date == run.batch_data_date,
                    DailyDeliveryMember.member_key.in_(
                        select(DeliveryMemberEvidence.member_key).where(
                            DeliveryMemberEvidence.run_id == run.run_id
                        )
                    ),
                )
                .distinct()
            )
        ).all()
        for plan_id, part_id in sorted(parts):
            await refresh_part_summary(db, plan_id, part_id)


async def _refresh_panel_window(db: AsyncSession, run: IngestionRun) -> None:
    """Reclassify the earlier dates a panel delivery stored in those dates' plans (#904).

    A delivery carries a window of dates; one it wrote names this run, and the
    table counts in that date's plan even when the date's own delivery failed.
    Later dates first, the order every panel run takes its own plan's lock in,
    so two deliveries of the feed never wait on each other's plans.
    """
    if run.batch_data_date is None:
        return
    await db.flush()
    parts = (
        await db.execute(
            select(
                DailyDeliveryPlan.trade_date,
                DailyDeliveryMember.plan_id,
                DailyDeliveryMember.part_id,
            )
            .join(DailyDeliveryPlan, DailyDeliveryPlan.plan_id == DailyDeliveryMember.plan_id)
            .join(
                PanelPartition,
                (PanelPartition.dataset_key == DailyDeliveryPlan.dataset_key)
                & (PanelPartition.table_name == DailyDeliveryMember.member_key)
                & (PanelPartition.data_date == DailyDeliveryPlan.trade_date),
            )
            .where(
                PanelPartition.dataset_key == run.dataset_key,
                PanelPartition.run_id == run.run_id,
                PanelPartition.data_date < run.batch_data_date,
                DailyDeliveryPlan.provider == run.source,
                DailyDeliveryPlan.dataset_key == run.dataset_key,
            )
            .distinct()
        )
    ).all()
    for _, plan_id, part_id in sorted(parts, reverse=True):
        await refresh_part_summary(db, plan_id, part_id)


async def refresh_summaries_for_historical_members(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    trade_date: date,
    member_keys: set[str],
) -> None:
    """Reclassify the parts of members a completed historical item newly proves.

    No-data proof has no run, and a futures run's write only counts once its
    item completes, so neither refreshes with the run itself.
    """
    if not member_keys:
        return
    await db.flush()
    parts = (
        await db.execute(
            select(DailyDeliveryMember.plan_id, DailyDeliveryMember.part_id)
            .join(DailyDeliveryPlan, DailyDeliveryPlan.plan_id == DailyDeliveryMember.plan_id)
            .where(
                DailyDeliveryPlan.provider == provider,
                DailyDeliveryPlan.dataset_key == dataset_key,
                DailyDeliveryPlan.trade_date == trade_date,
                DailyDeliveryMember.member_key.in_(sorted(member_keys)),
            )
            .distinct()
        )
    ).all()
    for plan_id, part_id in sorted(parts):
        await refresh_part_summary(db, plan_id, part_id)


async def backfill_missing_summaries(db: AsyncSession, *, limit: int = 5) -> int:
    """Initialize a bounded batch; concurrent writers/backfill replicas skip locks."""
    plans = list(
        await db.scalars(
            select(DailyDeliveryPlan)
            .where(
                ~select(DailyDeliveryPlanSummary.plan_id)
                .where(DailyDeliveryPlanSummary.plan_id == DailyDeliveryPlan.plan_id)
                .exists()
            )
            .order_by(DailyDeliveryPlan.plan_id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for plan in plans:
        await refresh_plan_summary(db, plan.plan_id)
    await db.commit()
    return len(plans)
