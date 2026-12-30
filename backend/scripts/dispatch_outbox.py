"""Continuously publish durable normalization outbox rows to RabbitMQ."""

import asyncio
import logging
import time

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db_engine import create_app_engine, deadline_session
from app.services.complement_backfill import schedule_due_complement_backfills
from app.services.delivery_monitor import scan_missing_deliveries
from app.services.delivery_plan_summary import backfill_missing_summaries
from app.services.hk_t3 import schedule_due_hk_t3
from app.services.ingestion_attempts import reconcile_stale_ingestion_attempts
from app.services.normalization_queue import (
    claim_outbox_batch,
    mark_outbox_publish_failure,
    mark_outbox_published,
    publish_outbox_event,
    reconcile_stale_jobs,
)
from app.stall_watchdog import StallWatchdog
from app.task_queue import declare_topology

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
settings = get_settings()
SUMMARY_BACKFILL_TIMEOUT_SECONDS = 30


async def reconcile_stale_attempts_safely(
    session_factory: async_sessionmaker[AsyncSession],
) -> int:
    """Isolate attempt-audit maintenance failures from outbox dispatch."""
    try:
        async with session_factory() as session:
            try:
                aborted = await reconcile_stale_ingestion_attempts(session)
            except Exception:
                await session.rollback()
                raise
    except Exception:
        logger.exception("Failed to reconcile stale ingestion attempts")
        return 0
    if aborted:
        logger.warning("Marked %s stale ingestion attempts aborted", aborted)
    return aborted


async def scan_missing_deliveries_safely(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Keep delivery-monitor failures isolated from durable outbox dispatch."""
    started = time.monotonic()
    try:
        async with deadline_session(
            session_factory, settings.DELIVERY_MONITOR_TIMEOUT_SECONDS
        ) as session:
            result = await scan_missing_deliveries(session)
    except TimeoutError:
        logger.error(
            "Missing dataset delivery scan timed out after %s seconds",
            settings.DELIVERY_MONITOR_TIMEOUT_SECONDS,
        )
        return
    except Exception:
        logger.exception("Failed to scan missing dataset deliveries")
        return
    elapsed = time.monotonic() - started
    if result.skipped_locked:
        logger.info("Delivery monitor scan skipped because another replica owns the lock")
    elif result.created_or_refreshed or result.resolved or result.diagnostics or result.audited:
        # The audit runs on every scan with overdue plans, so an idle environment
        # (every control stopped) still records how long a scan takes.
        logger.info(
            "Delivery monitor refreshed=%s resolved=%s diagnostics=%s audited=%s elapsed=%.1fs",
            result.created_or_refreshed,
            result.resolved,
            len(result.diagnostics),
            result.audited,
            elapsed,
        )
    if elapsed > settings.DELIVERY_MONITOR_TIMEOUT_SECONDS / 2:
        # Past half the limit a growing scan is about to time out again.
        logger.warning(
            "Delivery monitor scan took %.1f of %s seconds",
            elapsed,
            settings.DELIVERY_MONITOR_TIMEOUT_SECONDS,
        )


async def queue_complement_backfills_safely(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Queue the complement backfills now due (#852); a failure waits for the next round."""
    try:
        async with deadline_session(
            session_factory, settings.DELIVERY_MONITOR_TIMEOUT_SECONDS
        ) as session:
            await schedule_due_complement_backfills(session)
    except TimeoutError:
        logger.error(
            "Complement backfill queueing timed out after %s seconds",
            settings.DELIVERY_MONITOR_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.exception("Failed to queue complement backfills")


async def queue_hk_t3_safely(session_factory: async_sessionmaker[AsyncSession]) -> None:
    try:
        async with deadline_session(
            session_factory, settings.DELIVERY_MONITOR_TIMEOUT_SECONDS
        ) as session:
            request = await schedule_due_hk_t3(session)
            if request is not None:
                logger.info(
                    "hk_t3 trade_date=%s request=%s status=%s",
                    request.start_date,
                    request.request_id,
                    request.status,
                )
    except Exception as exc:
        logger.warning("HK T+3 scheduling failed: %s", type(exc).__name__)


async def delivery_monitor_loop(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Run monitor scans independently and serially with one immediate startup scan.

    Queue complement and HK T+3 backfills before evaluating delivery alerts.
    """
    while True:
        await queue_complement_backfills_safely(session_factory)
        await queue_hk_t3_safely(session_factory)
        await scan_missing_deliveries_safely(session_factory)
        await asyncio.sleep(settings.DELIVERY_MONITOR_SECONDS)


async def repair_stale_deliveries_safely(
    session_factory: async_sessionmaker[AsyncSession],
    broker_unavailable: asyncio.Event,
) -> None:
    """Probe the broker, then queue again the deliveries it lost; never raises."""
    try:
        await asyncio.to_thread(declare_topology)
    except Exception:
        broker_unavailable.set()
        logger.exception("RabbitMQ topology probe failed")
        return
    recovered = broker_unavailable.is_set()
    broker_unavailable.clear()
    try:
        async with session_factory() as session:
            repaired = await reconcile_stale_jobs(session)
    except Exception:
        logger.exception("Failed to repair stale normalization deliveries")
        return
    if recovered:
        logger.warning("RabbitMQ recovered; repaired %s stale deliveries", repaired)
    elif repaired:
        logger.warning("Repaired %s stale normalization deliveries", repaired)


async def stale_delivery_repair_loop(
    session_factory: async_sessionmaker[AsyncSession],
    broker_unavailable: asyncio.Event,
) -> None:
    """Run repair apart from publishing, with one immediate startup round.

    Repair used to run inside the publish loop. When its statement never returned,
    nothing was published for 10.5 hours (#894). Here a slow or failed round costs
    only that round. The connection's TCP keepalive and the server-side statement
    timeout end a statement that does not return.
    """
    while True:
        await repair_stale_deliveries_safely(session_factory, broker_unavailable)
        await reconcile_stale_attempts_safely(session_factory)
        await asyncio.sleep(settings.OUTBOX_RECONCILE_SECONDS)


async def publish_outbox_loop(
    session_factory: async_sessionmaker[AsyncSession],
    broker_unavailable: asyncio.Event,
    watchdog: StallWatchdog,
) -> None:
    """Claim and publish outbox rows; every wait in here is bounded.

    A database error ends the process and the supervisor restarts it.
    """
    while True:
        watchdog.beat()
        async with session_factory() as session:
            rows = await claim_outbox_batch(session)
        if not rows:
            await asyncio.sleep(settings.OUTBOX_POLL_SECONDS)
            continue
        for row in rows:
            watchdog.beat()
            try:
                await asyncio.to_thread(publish_outbox_event, row)
            except Exception as exc:
                broker_unavailable.set()
                logger.exception("Outbox publish failed (outbox_id=%s)", row.outbox_id)
                async with session_factory() as session:
                    await mark_outbox_publish_failure(session, row.outbox_id, exc)
            else:
                async with session_factory() as session:
                    await mark_outbox_published(session, row.outbox_id)


async def run_dispatcher() -> None:
    watchdog = StallWatchdog(
        "Outbox dispatcher",
        settings.DISPATCHER_STALL_EXIT_SECONDS,
        loop=asyncio.get_running_loop(),
    )
    watchdog.start()
    try:
        await _dispatch(watchdog)
    finally:
        # Reached once shutdown has finished. A shutdown that hangs, for example on
        # cancelling a statement on a dead connection, is still ended by the watchdog.
        watchdog.stop()


async def _dispatch(watchdog: StallWatchdog) -> None:
    engine = create_app_engine(
        settings.DATABASE_URL,
        application_name="findb-dispatcher",
        statement_timeout_seconds=settings.DISPATCHER_STATEMENT_TIMEOUT_SECONDS,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    broker_unavailable = asyncio.Event()
    background: list[asyncio.Task[None]] = []
    try:
        await asyncio.to_thread(declare_topology)
        background = [
            asyncio.create_task(
                stale_delivery_repair_loop(session_factory, broker_unavailable),
                name="stale-delivery-repair",
            ),
            asyncio.create_task(delivery_monitor_loop(session_factory), name="delivery-monitor"),
            asyncio.create_task(
                summary_backfill_loop(session_factory), name="delivery-summary-backfill"
            ),
        ]
        logger.info("Outbox dispatcher started")
        await publish_outbox_loop(session_factory, broker_unavailable, watchdog)
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await engine.dispose()


async def summary_backfill_loop(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Initialize legacy summaries without doing work on the GET path."""
    while True:
        count = 0
        try:
            async with deadline_session(
                session_factory, SUMMARY_BACKFILL_TIMEOUT_SECONDS
            ) as session:
                count = await backfill_missing_summaries(session)
            if count:
                logger.info("Initialized %s delivery plan summaries", count)
        except Exception:
            logger.exception("Failed to initialize delivery plan summaries")
        await asyncio.sleep(1 if count else 60)


if __name__ == "__main__":
    asyncio.run(run_dispatcher())
