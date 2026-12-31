"""Durable job, outbox dispatch, reconciliation, and worker orchestration."""

import logging
import os
import random
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db_engine import create_app_engine
from app.models.provider_work import ProviderWork, ProviderWorkReceipt
from app.models.raw import RawMarketPayload
from app.models.registry import (
    DatasetRegistry,
    IngestionRun,
    MissingDeliveryAlert,
    NormalizationJob,
    NormalizationOutbox,
    NormalizationWorkerHeartbeat,
)
from app.schemas.source import RunFailureCode
from app.services.delivery_monitor import settle_run_summaries
from app.services.delivery_plan_summary import refresh_summaries_for_run
from app.services.ingestion import _select_normalizer_for_payload
from app.services.ingress_contracts import (
    parse_dataset_contract_declaration,
    validate_dataset_contract_scope,
)
from app.services.normalize.base import EODPartitionUnavailableError
from app.task_queue import celery_app
from app.utils import utc_now, uuid7

settings = get_settings()
logger = logging.getLogger(__name__)
TERMINAL_STATUSES = {"completed", "completed_with_errors", "failed"}
LOCK_NOT_AVAILABLE = "55P03"


class PermanentNormalizationError(RuntimeError):
    """A run-level error that retrying cannot repair."""

    def __init__(self, failure_code: RunFailureCode):
        super().__init__(failure_code)
        self.failure_code = failure_code


def _bounded_error(exc: BaseException, limit: int = 2_000) -> str:
    value = f"{type(exc).__name__}: {exc}".strip()
    return value if len(value) <= limit else f"{value[: limit - 3]}..."


async def reconcile_nonterminal_jobs(session: AsyncSession) -> int:
    """Requeue expired processing jobs and replay all non-terminal jobs."""
    now = utc_now()
    result = await session.execute(
        select(NormalizationJob)
        .where(
            NormalizationJob.status.not_in(TERMINAL_STATUSES),
            or_(
                NormalizationJob.status != "processing",
                NormalizationJob.lease_expires_at.is_(None),
                NormalizationJob.lease_expires_at < now,
            ),
        )
        .with_for_update(skip_locked=True)
    )
    jobs = list(result.scalars().all())
    created = 0
    for job in jobs:
        if job.status == "processing":
            job.status = "queued"
            job.lease_expires_at = None
        active_result = await session.execute(
            select(NormalizationOutbox).where(
                NormalizationOutbox.job_id == job.job_id,
                NormalizationOutbox.status.in_(("pending", "publishing")),
            )
        )
        active_deliveries = list(active_result.scalars().all())
        if active_deliveries:
            # Active outbox rows are immutable delivery generations. A
            # mismatched generation is allowed to finish publishing; stale
            # reconciliation can repair the job after that row is terminal.
            job.updated_at = now
            continue
        job.delivery_id = uuid7()
        session.add(
            NormalizationOutbox(
                outbox_id=uuid7(),
                job_id=job.job_id,
                run_id=job.run_id,
                delivery_id=job.delivery_id,
                event_type="normalize_run",
                status="pending",
                available_at=max(job.available_at, now),
                publish_attempts=0,
                created_at=now,
                updated_at=now,
            )
        )
        job.updated_at = now
        created += 1
    await session.commit()
    return created


async def reconcile_stale_jobs(session: AsyncSession) -> int:
    """Repair expired execution leases and deliveries missing from the broker."""
    now = utc_now()
    stale_before = now - timedelta(seconds=settings.NORMALIZATION_LEASE_SECONDS)
    latest_published_at = (
        select(func.max(NormalizationOutbox.published_at))
        .where(
            NormalizationOutbox.job_id == NormalizationJob.job_id,
            NormalizationOutbox.delivery_id == NormalizationJob.delivery_id,
        )
        .correlate(NormalizationJob)
        .scalar_subquery()
    )
    active_outbox = (
        select(NormalizationOutbox.outbox_id)
        .where(
            NormalizationOutbox.job_id == NormalizationJob.job_id,
            NormalizationOutbox.status.in_(("pending", "publishing")),
        )
        .exists()
    )
    result = await session.execute(
        select(NormalizationJob)
        .where(
            NormalizationJob.status.not_in(TERMINAL_STATUSES),
            ~active_outbox,
            or_(
                (
                    (NormalizationJob.status == "processing")
                    & or_(
                        NormalizationJob.lease_expires_at.is_(None),
                        NormalizationJob.lease_expires_at < now,
                    )
                ),
                (
                    NormalizationJob.status.in_(("queued", "retrying"))
                    & (NormalizationJob.available_at <= now)
                    & or_(
                        latest_published_at.is_(None),
                        latest_published_at < stale_before,
                    )
                ),
            ),
        )
        .with_for_update(skip_locked=True)
    )
    jobs = list(result.scalars().all())
    for job in jobs:
        delivery_id = uuid7()
        job.status = "queued"
        job.delivery_id = delivery_id
        job.available_at = now
        job.lease_expires_at = None
        job.updated_at = now
        session.add(
            NormalizationOutbox(
                outbox_id=uuid7(),
                job_id=job.job_id,
                run_id=job.run_id,
                delivery_id=delivery_id,
                event_type="normalize_run",
                status="pending",
                available_at=now,
                publish_attempts=0,
                created_at=now,
                updated_at=now,
            )
        )
    await session.commit()
    return len(jobs)


async def claim_outbox_batch(session: AsyncSession) -> list[NormalizationOutbox]:
    now = utc_now()
    result = await session.execute(
        select(NormalizationOutbox)
        .where(
            NormalizationOutbox.available_at <= now,
            or_(
                NormalizationOutbox.status == "pending",
                (
                    (NormalizationOutbox.status == "publishing")
                    & (NormalizationOutbox.claim_until < now)
                ),
            ),
        )
        .order_by(NormalizationOutbox.available_at, NormalizationOutbox.created_at)
        .limit(settings.OUTBOX_BATCH_SIZE)
        .with_for_update(skip_locked=True)
    )
    rows = list(result.scalars().all())
    claim_until = now + timedelta(seconds=settings.OUTBOX_CLAIM_SECONDS)
    for row in rows:
        row.status = "publishing"
        row.claim_until = claim_until
        row.publish_attempts += 1
        row.updated_at = now
    await session.commit()
    return rows


def publish_outbox_event(row: NormalizationOutbox) -> None:
    """Publish a persistent, confirmed Celery task containing identifiers only.

    Sending and the wait for the confirm are both limited. A broker that keeps the
    connection open but stops answering, as RabbitMQ does to publishers during a
    resource alarm, would otherwise hold the dispatcher without end.
    """
    celery_app.send_task(
        "app.workers.tasks.normalize_run",
        args=[str(row.run_id), str(row.delivery_id)],
        task_id=str(row.delivery_id),
        queue=settings.NORMALIZATION_QUEUE,
        routing_key="normalize",
        delivery_mode=2,
        mandatory=True,
        timeout=settings.OUTBOX_PUBLISH_TIMEOUT_SECONDS,
        confirm_timeout=settings.OUTBOX_PUBLISH_TIMEOUT_SECONDS,
    )


async def mark_outbox_published(session: AsyncSession, outbox_id: UUID) -> None:
    row = await session.get(NormalizationOutbox, outbox_id)
    if row is None:
        return
    now = utc_now()
    row.status = "published"
    row.published_at = now
    row.claim_until = None
    row.last_error = None
    row.updated_at = now
    await session.commit()


async def mark_outbox_publish_failure(
    session: AsyncSession, outbox_id: UUID, exc: BaseException
) -> None:
    row = await session.get(NormalizationOutbox, outbox_id)
    if row is None:
        return
    delay = min(2 ** min(row.publish_attempts, 6), 60)
    now = utc_now()
    row.status = "pending"
    row.available_at = now + timedelta(seconds=delay)
    row.claim_until = None
    row.last_error = _bounded_error(exc)
    row.updated_at = now
    await session.commit()


async def _heartbeat(session: AsyncSession, worker_id: str, run_id: UUID | None) -> None:
    stmt = insert(NormalizationWorkerHeartbeat).values(
        worker_id=worker_id,
        current_run_id=run_id,
        last_seen_at=utc_now(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["worker_id"],
        set_={"current_run_id": run_id, "last_seen_at": utc_now()},
    )
    await session.execute(stmt)
    await session.commit()


async def _schedule_retry(
    session: AsyncSession,
    job_id: UUID,
    run_id: UUID,
    exc: BaseException,
) -> None:
    job = await session.get(NormalizationJob, job_id, with_for_update=True)
    run = await session.get(IngestionRun, run_id, with_for_update=True)
    if job is None or run is None:
        return
    now = utc_now()
    message = _bounded_error(exc)
    if job.attempt_count >= job.max_attempts:
        job.status = "failed"
        job.last_error = message
        job.lease_expires_at = None
        job.completed_at = now
        job.updated_at = now
        run.status = "failed"
        run.failure_code = RunFailureCode.RETRY_EXHAUSTED
        run.error_message = message
        run.completed_at = now
        run.next_retry_at = None
        await refresh_summaries_for_run(session, run)
        await session.commit()
        return

    exponent = max(0, job.attempt_count - 1)
    base = min(
        settings.NORMALIZATION_RETRY_BASE_SECONDS * (2**exponent),
        settings.NORMALIZATION_RETRY_MAX_SECONDS,
    )
    delay = base + random.uniform(0, base * 0.25)
    available_at = now + timedelta(seconds=delay)
    delivery_id = uuid7()
    job.status = "retrying"
    job.delivery_id = delivery_id
    job.available_at = available_at
    job.lease_expires_at = None
    job.last_error = message
    job.updated_at = now
    run.status = "retrying"
    run.attempt_count = job.attempt_count
    run.next_retry_at = available_at
    run.error_message = message
    session.add(
        NormalizationOutbox(
            outbox_id=uuid7(),
            job_id=job.job_id,
            run_id=run.run_id,
            delivery_id=delivery_id,
            event_type="normalize_run",
            status="pending",
            available_at=available_at,
            publish_attempts=0,
            created_at=now,
            updated_at=now,
        )
    )
    await refresh_summaries_for_run(session, run)
    await session.commit()


async def _mark_permanent_failure(
    session: AsyncSession,
    job_id: UUID,
    run_id: UUID,
    exc: PermanentNormalizationError,
) -> None:
    job = await session.get(NormalizationJob, job_id, with_for_update=True)
    run = await session.get(IngestionRun, run_id, with_for_update=True)
    if job is None or run is None:
        return
    now = utc_now()
    message = _bounded_error(exc)
    job.status = "failed"
    job.last_error = message
    job.lease_expires_at = None
    job.completed_at = now
    job.updated_at = now
    run.status = "failed"
    run.failure_code = exc.failure_code
    run.error_message = message
    run.completed_at = now
    run.next_retry_at = None
    await refresh_summaries_for_run(session, run)
    await session.commit()


async def _defer_for_lock_contention(
    session: AsyncSession,
    *,
    job_id: UUID,
    run_id: UUID,
    delivery_id: UUID,
) -> bool:
    """Create at most one delayed delivery generation after lock contention."""
    job = (
        await session.execute(
            select(NormalizationJob)
            .where(NormalizationJob.job_id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if (
        job is None
        or job.status in TERMINAL_STATUSES
        or job.status == "processing"
        or job.delivery_id != delivery_id
    ):
        return False

    active_delivery = await session.scalar(
        select(NormalizationOutbox.outbox_id).where(
            NormalizationOutbox.job_id == job_id,
            NormalizationOutbox.status.in_(("pending", "publishing")),
        )
    )
    if active_delivery is not None:
        return False

    now = utc_now()
    available_at = now + timedelta(seconds=random.uniform(5, 15))
    next_delivery_id = uuid7()
    job.status = "queued"
    job.delivery_id = next_delivery_id
    job.available_at = available_at
    job.lease_expires_at = None
    job.updated_at = now
    session.add(
        NormalizationOutbox(
            outbox_id=uuid7(),
            job_id=job_id,
            run_id=run_id,
            delivery_id=next_delivery_id,
            event_type="normalize_run",
            status="pending",
            available_at=available_at,
            publish_attempts=0,
            created_at=now,
            updated_at=now,
        )
    )
    await session.commit()
    return True


async def _acquire_dataset_lock(session: AsyncSession, dataset_key: str) -> bool:
    """Queue briefly for the dataset lock; defer only when its holder outlasts the wait.

    PostgreSQL grants advisory lock waiters in order, so this replaces racing
    randomized redeliveries that let a job lose repeatedly. The lock stays
    session-level and survives the commit that ends the bounded lock_timeout.
    """
    wait_ms = settings.NORMALIZATION_LOCK_WAIT_MS
    if wait_ms <= 0:
        return bool(
            await session.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:dataset_key))"),
                {"dataset_key": dataset_key},
            )
        )
    await session.execute(
        text("SELECT set_config('lock_timeout', :timeout, true)"),
        {"timeout": f"{wait_ms}ms"},
    )
    try:
        await session.execute(
            text("SELECT pg_advisory_lock(hashtext(:dataset_key))"),
            {"dataset_key": dataset_key},
        )
    except DBAPIError as exc:
        await session.rollback()
        if getattr(exc.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE:
            return False
        raise
    await session.commit()
    return True


async def _current_delivery(
    session: AsyncSession, run_id: UUID, delivery_id: UUID, *, include_kind: bool = False
) -> tuple[NormalizationJob, IngestionRun, str | None] | None:
    """Return the job and run only while this delivery still owns unfinished work."""
    # Read the immutable receipt by primary key only on entry. No extra round
    # trip and no receipt lookup during the recheck under the dataset lock.
    work_kind = (
        (
            select(ProviderWork.kind)
            .join(ProviderWorkReceipt, ProviderWorkReceipt.work_id == ProviderWork.work_id)
            .where(ProviderWorkReceipt.run_id == run_id)
            .scalar_subquery()
        )
        if include_kind
        else literal(None)
    )
    row = (
        await session.execute(
            select(NormalizationJob, work_kind)
            .where(NormalizationJob.run_id == run_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    run = await session.get(IngestionRun, run_id, populate_existing=True)
    if row is None or run is None:
        logger.warning("Ignoring normalization message for missing run %s", run_id)
        return None
    job, kind = row
    if run.status in TERMINAL_STATUSES or job.status in TERMINAL_STATUSES:
        if job.status not in TERMINAL_STATUSES:
            job.status = run.status
            job.completed_at = run.completed_at or utc_now()
            job.updated_at = utc_now()
            await session.commit()
        return None
    if job.delivery_id != delivery_id:
        logger.info("Ignoring stale delivery %s for run %s", delivery_id, run_id)
        return None
    return job, run, kind


def create_worker_engine(database_url: str | None = None) -> AsyncEngine:
    return create_app_engine(
        database_url or settings.DATABASE_URL,
        application_name="findb-worker",
        statement_timeout_seconds=settings.NORMALIZATION_TASK_SOFT_TIME_LIMIT,
        pool_size=1,
        max_overflow=0,
        pool_pre_ping=True,
    )


@asynccontextmanager
async def _worker_connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    async with engine.connect() as connection:
        try:
            yield connection
        except BaseException:
            # Rollback alone cannot release a session advisory lock. Even an
            # interrupted acquisition may have succeeded on the server.
            await connection.invalidate()
            raise


async def execute_normalization(
    run_id: UUID,
    delivery_id: UUID,
    *,
    database_url: str | None = None,
    engine: AsyncEngine | None = None,
) -> None:
    """Use the child pool, or own a one-shot engine for standalone deliveries."""
    if engine is not None and database_url is not None:
        raise ValueError("Pass either engine or database_url")
    entered_at = utc_now()
    entered = time.perf_counter()
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    owned = engine is None
    if engine is None:
        engine = create_worker_engine(database_url)
    try:
        async with _worker_connection(engine) as connection:
            connected = time.perf_counter()
            session_factory = async_sessionmaker(
                bind=connection,
                class_=AsyncSession,
                expire_on_commit=False,
            )
            async with session_factory() as session:
                await _heartbeat(session, worker_id, run_id)
                current = await _current_delivery(session, run_id, delivery_id, include_kind=True)
                if current is None:
                    await _heartbeat(session, worker_id, None)
                    return
                job, run, kind = current
                job_id = job.job_id
                dataset_key = job.dataset_key

                lock_started = time.perf_counter()
                acquired = await _acquire_dataset_lock(session, dataset_key)
                lock_finished = time.perf_counter()
                lock_ms = (lock_finished - lock_started) * 1000
                if not acquired:
                    deferred = await _defer_for_lock_contention(
                        session,
                        job_id=job_id,
                        run_id=run_id,
                        delivery_id=delivery_id,
                    )
                    logger.info(
                        "%s normalization delivery %s after dataset lock contention "
                        "run_id=%s dataset=%s lock_ms=%.1f",
                        "Deferred" if deferred else "Ignored duplicate or stale",
                        delivery_id,
                        run_id,
                        dataset_key,
                        lock_ms,
                    )
                    await _heartbeat(session, worker_id, None)
                    return

                try:
                    # The previous holder may have settled a duplicate of this delivery.
                    current = await _current_delivery(session, run_id, delivery_id)
                    if current is None:
                        return
                    job, run, _ = current
                    if job.status != "processing":
                        job.attempt_count += 1
                    attempt_count = job.attempt_count
                    now = utc_now()
                    job.status = "processing"
                    job.lease_expires_at = now + timedelta(
                        seconds=settings.NORMALIZATION_LEASE_SECONDS
                    )
                    job.updated_at = now
                    run.status = "processing"
                    run.attempt_count = attempt_count
                    run.next_retry_at = None
                    first_start = run.started_at is None
                    if run.started_at is None:
                        run.started_at = now
                    await session.commit()
                    # Log after the generation recheck and commit, including runs that
                    # subsequently fail. Replays must not re-sample the first wait.
                    logger.info(
                        "Normalization started: first=%d queue_wait_ms=%.1f connect_ms=%.1f "
                        "lock_ms=%.1f kind=%s entered_at=%s before_lock_ms=%.1f "
                        "run_id=%s delivery_id=%s dataset=%s attempt=%s",
                        first_start,
                        max(0.0, (run.started_at - job.created_at).total_seconds() * 1000),
                        (connected - entered) * 1000,
                        lock_ms,
                        kind or "unknown",
                        entered_at.isoformat(),
                        (lock_started - entered) * 1000,
                        run_id,
                        delivery_id,
                        dataset_key,
                        attempt_count,
                    )

                    raw = None
                    if run.raw_payload_id:
                        raw = await session.get(RawMarketPayload, run.raw_payload_id)
                    if raw is None:
                        raw_result = await session.execute(
                            select(RawMarketPayload).where(RawMarketPayload.run_id == run_id)
                        )
                        raw = raw_result.scalar_one_or_none()
                    if raw is None:
                        raise PermanentNormalizationError(RunFailureCode.RAW_PAYLOAD_MISSING)
                    dataset = await session.get(DatasetRegistry, run.dataset_key)
                    if dataset is None:
                        raise PermanentNormalizationError(RunFailureCode.DATASET_NOT_FOUND)
                    if not dataset.is_active:
                        raise PermanentNormalizationError(RunFailureCode.DATASET_INACTIVE)
                    normalizer_cls = _select_normalizer_for_payload(
                        run.dataset_key,
                        raw.payload,
                        schema_id=raw.schema_id,
                        schema_version=raw.schema_version,
                    )
                    if normalizer_cls is None:
                        raise PermanentNormalizationError(RunFailureCode.NORMALIZER_NOT_CONFIGURED)

                    normalizer_config = dict(dataset.config or {})
                    if raw.schema_id is not None:
                        try:
                            declaration = parse_dataset_contract_declaration(dataset.config)
                            if declaration is None:
                                raise ValueError("missing contract declaration")
                            validate_dataset_contract_scope(
                                declaration,
                                market=dataset.market,
                                asset_class=dataset.asset_class,
                            )
                        except ValueError as exc:
                            logger.error(
                                "Invalid dataset contract configuration for %s: %s",
                                dataset.dataset_key,
                                exc,
                            )
                            raise PermanentNormalizationError(
                                RunFailureCode.DATASET_CONTRACT_INVALID
                            ) from exc
                        normalizer_config["defaults"] = declaration.defaults.model_dump()
                    normalizer_config["_ingest_fetched_at"] = raw.fetched_at
                    normalizer_config["_ingest_source"] = raw.source
                    # The terminal commit below publishes the summary exactly once.
                    normalizer_config["_defer_summary_refresh"] = True
                    normalizer = normalizer_cls(session, normalizer_config)
                    normalize_started = time.perf_counter()
                    result = await normalizer.process(raw.payload, run_id, commit=False)
                    normalized = time.perf_counter()
                    now = utc_now()
                    job.status = (
                        "completed" if result.failed_records == 0 else "completed_with_errors"
                    )
                    job.lease_expires_at = None
                    job.last_error = result.error_message
                    job.completed_at = now
                    job.updated_at = now
                    run.attempt_count = attempt_count
                    run.failure_code = None
                    run.next_retry_at = None
                    summary_started = time.perf_counter()
                    await settle_run_summaries(session, run)
                    commit_started = time.perf_counter()
                    await session.commit()
                    committed = time.perf_counter()
                    # Object cleanup that is only safe once the index change is committed.
                    # The run is settled; a failed cleanup leaves only harmless leftovers.
                    after_commit = getattr(normalizer, "after_commit", None)
                    if after_commit is not None:
                        try:
                            await after_commit()
                        except Exception:
                            logger.warning(
                                "Post-commit cleanup failed (run_id=%s)", run_id, exc_info=True
                            )
                    logger.info(
                        "Normalization settled: run_id=%s dataset=%s status=%s attempt=%s "
                        "queue_wait_ms=%.0f normalize_ms=%.1f settle_ms=%.1f "
                        "cleanup_ms=%.1f delivery_id=%s "
                        "settle_prepare_ms=%.1f summary_ms=%.1f commit_ms=%.1f",
                        run_id,
                        dataset_key,
                        job.status,
                        attempt_count,
                        (run.started_at - job.created_at).total_seconds() * 1000,
                        (normalized - normalize_started) * 1000,
                        (committed - normalized) * 1000,
                        (time.perf_counter() - committed) * 1000,
                        delivery_id,
                        (summary_started - normalized) * 1000,
                        (commit_started - summary_started) * 1000,
                        (committed - commit_started) * 1000,
                    )
                except EODPartitionUnavailableError as exc:
                    await session.rollback()
                    failure = PermanentNormalizationError(RunFailureCode.EOD_PARTITION_UNAVAILABLE)
                    logger.warning(
                        "Normalization permanently failed (run_id=%s, code=%s): %s",
                        run_id,
                        failure.failure_code,
                        exc,
                    )
                    await _mark_permanent_failure(session, job_id, run_id, failure)
                except PermanentNormalizationError as exc:
                    await session.rollback()
                    logger.warning(
                        "Normalization permanently failed (run_id=%s, code=%s)",
                        run_id,
                        exc.failure_code,
                    )
                    await _mark_permanent_failure(session, job_id, run_id, exc)
                except Exception as exc:
                    await session.rollback()
                    logger.exception(
                        "Normalization attempt failed and will be retried (run_id=%s)",
                        run_id,
                    )
                    await _schedule_retry(session, job_id, run_id, exc)
                finally:
                    released = await session.scalar(
                        text("SELECT pg_advisory_unlock(hashtext(:dataset_key))"),
                        {"dataset_key": dataset_key},
                    )
                    if not released:
                        raise RuntimeError("Worker lost its dataset advisory lock")
                    await session.commit()
                    await _heartbeat(session, worker_id, None)
    finally:
        if owned:
            await engine.dispose()


# Job states the health view counts; completed history is never counted.
QUEUE_HEALTH_STATUSES = ("queued", "retrying", "processing", "failed")
# The outbox only moves pending -> publishing -> published.
UNPUBLISHED_OUTBOX_STATUSES = ("pending", "publishing")


async def queue_health(session: AsyncSession) -> dict:
    """Return DB-authoritative queue health for the Admin API.

    Polled every minute, so every statement reads an index range bounded by
    pending or failed work, never the whole history of completed jobs, runs or
    published outbox rows.
    """
    now = utc_now()
    counts_result = await session.execute(
        select(NormalizationJob.status, func.count())
        .where(NormalizationJob.status.in_(QUEUE_HEALTH_STATUSES))
        .group_by(NormalizationJob.status)
        .order_by(NormalizationJob.status)
    )
    counts = {status: count for status, count in counts_result.all()}
    oldest_queued_at = await session.scalar(
        select(func.min(NormalizationJob.created_at)).where(
            NormalizationJob.status.in_(("queued", "retrying"))
        )
    )
    unpublished = await session.scalar(
        select(func.count())
        .select_from(NormalizationOutbox)
        .where(NormalizationOutbox.status.in_(UNPUBLISHED_OUTBOX_STATUSES))
    )
    oldest_outbox_at = await session.scalar(
        select(func.min(NormalizationOutbox.created_at)).where(
            NormalizationOutbox.status.in_(UNPUBLISHED_OUTBOX_STATUSES)
        )
    )
    heartbeat = await session.scalar(select(func.max(NormalizationWorkerHeartbeat.last_seen_at)))
    expired_leases = await session.scalar(
        select(func.count())
        .select_from(NormalizationJob)
        .where(
            NormalizationJob.status == "processing",
            NormalizationJob.lease_expires_at < utc_now(),
        )
    )
    retry_exhausted = await session.scalar(
        select(func.count())
        .select_from(IngestionRun)
        .where(IngestionRun.failure_code == "RETRY_EXHAUSTED")
    )
    missing_deliveries = await session.scalar(
        select(func.count())
        .select_from(MissingDeliveryAlert)
        .where(MissingDeliveryAlert.status == "open")
    )
    oldest_missing_delivery_at = await session.scalar(
        select(func.min(MissingDeliveryAlert.first_detected_at)).where(
            MissingDeliveryAlert.status == "open"
        )
    )
    return {
        "counts": counts,
        "oldest_queued_at": oldest_queued_at,
        "oldest_queued_age_seconds": (
            max(0.0, (now - oldest_queued_at).total_seconds()) if oldest_queued_at else None
        ),
        "unpublished_outbox": int(unpublished or 0),
        "oldest_unpublished_outbox_at": oldest_outbox_at,
        "oldest_unpublished_outbox_age_seconds": (
            max(0.0, (now - oldest_outbox_at).total_seconds()) if oldest_outbox_at else None
        ),
        "last_worker_heartbeat_at": heartbeat,
        "worker_heartbeat_age_seconds": (
            max(0.0, (now - heartbeat).total_seconds()) if heartbeat else None
        ),
        "expired_leases": int(expired_leases or 0),
        "retry_exhausted": int(retry_exhausted or 0),
        "missing_deliveries": int(missing_deliveries or 0),
        "oldest_missing_delivery_at": oldest_missing_delivery_at,
        "oldest_missing_delivery_age_seconds": (
            max(0.0, (now - oldest_missing_delivery_at).total_seconds())
            if oldest_missing_delivery_at
            else None
        ),
    }
