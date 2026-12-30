"""Dispatcher maintenance failure-isolation tests."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_engine import create_app_engine
from scripts import dispatch_outbox
from tests.silent_proxy import silent_proxy


@pytest.mark.asyncio
async def test_stale_attempt_reconciliation_failure_does_not_escape(
    test_engine,
    monkeypatch,
    caplog,
):
    session_factory = async_sessionmaker(
        test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async def fail_after_query(session):
        await session.execute(text("SELECT 1"))
        raise RuntimeError("maintenance failed")

    monkeypatch.setattr(
        dispatch_outbox,
        "reconcile_stale_ingestion_attempts",
        fail_after_query,
    )

    with caplog.at_level(logging.ERROR):
        result = await dispatch_outbox.reconcile_stale_attempts_safely(session_factory)

    assert result == 0
    assert "Failed to reconcile stale ingestion attempts" in caplog.text
    async with session_factory() as session:
        assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
async def test_delivery_monitor_failure_does_not_escape_and_rolls_back(
    test_engine, monkeypatch, caplog
):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def fail_after_query(session, **kwargs):
        await session.execute(text("SELECT 1"))
        raise RuntimeError("monitor failed")

    monkeypatch.setattr(dispatch_outbox, "scan_missing_deliveries", fail_after_query)
    with caplog.at_level(logging.ERROR):
        await dispatch_outbox.scan_missing_deliveries_safely(session_factory)
    assert "Failed to scan missing dataset deliveries" in caplog.text
    async with session_factory() as session:
        assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
async def test_delivery_monitor_timeout_rolls_back_and_is_isolated(
    test_engine, monkeypatch, caplog
):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def block_after_query(session, **kwargs):
        await session.execute(text("SELECT 1"))
        await asyncio.Event().wait()

    monkeypatch.setattr(dispatch_outbox, "scan_missing_deliveries", block_after_query)
    monkeypatch.setattr(dispatch_outbox.settings, "DELIVERY_MONITOR_TIMEOUT_SECONDS", 0.01)
    with caplog.at_level(logging.ERROR):
        await dispatch_outbox.scan_missing_deliveries_safely(session_factory)
    assert "scan timed out" in caplog.text
    async with session_factory() as session:
        assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
async def test_complement_queueing_failure_does_not_escape(test_engine, monkeypatch, caplog):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def fail_after_query(session, **kwargs):
        await session.execute(text("SELECT 1"))
        raise RuntimeError("queueing failed")

    monkeypatch.setattr(dispatch_outbox, "schedule_due_complement_backfills", fail_after_query)
    with caplog.at_level(logging.ERROR):
        await dispatch_outbox.queue_complement_backfills_safely(session_factory)
    assert "Failed to queue complement backfills" in caplog.text
    async with session_factory() as session:
        assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
async def test_each_monitor_round_queues_due_complements_before_scanning(monkeypatch):
    calls: list[str] = []

    class StopLoopError(RuntimeError):
        pass

    async def queue(session_factory):
        calls.append("queue")

    async def scan(session_factory):
        calls.append("scan")

    async def stop(seconds):
        raise StopLoopError

    async def hk_t3(session_factory):
        calls.append("hk_t3")

    monkeypatch.setattr(dispatch_outbox, "queue_complement_backfills_safely", queue)
    monkeypatch.setattr(dispatch_outbox, "queue_hk_t3_safely", hk_t3)
    monkeypatch.setattr(dispatch_outbox, "scan_missing_deliveries_safely", scan)
    monkeypatch.setattr(dispatch_outbox.asyncio, "sleep", stop)
    with pytest.raises(StopLoopError):
        await dispatch_outbox.delivery_monitor_loop(None)
    assert calls == ["queue", "hk_t3", "scan"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_loop",
    ["stale_delivery_repair_loop", "delivery_monitor_loop", "summary_backfill_loop"],
)
async def test_blocked_background_maintenance_does_not_block_outbox_publish(
    monkeypatch, blocked_loop
) -> None:
    maintenance_started = asyncio.Event()
    maintenance_stopped = asyncio.Event()
    published = asyncio.Event()
    claimed = 0

    class StopDispatcherError(RuntimeError):
        pass

    async def blocked(*args):
        maintenance_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            maintenance_stopped.set()

    async def idle_loop(*args):
        await asyncio.Event().wait()

    async def claim(session):
        nonlocal claimed
        claimed += 1
        if claimed == 1:
            await asyncio.wait_for(maintenance_started.wait(), timeout=1)
            return [SimpleNamespace(outbox_id="outbox-1")]
        raise StopDispatcherError

    async def mark_published(session, outbox_id):
        published.set()

    monkeypatch.setattr(dispatch_outbox, "declare_topology", lambda: None)
    monkeypatch.setattr(dispatch_outbox, "stale_delivery_repair_loop", idle_loop)
    monkeypatch.setattr(dispatch_outbox, "delivery_monitor_loop", idle_loop)
    monkeypatch.setattr(dispatch_outbox, "summary_backfill_loop", idle_loop)
    monkeypatch.setattr(dispatch_outbox, blocked_loop, blocked)
    monkeypatch.setattr(dispatch_outbox, "claim_outbox_batch", claim)
    monkeypatch.setattr(dispatch_outbox, "publish_outbox_event", lambda row: None)
    monkeypatch.setattr(dispatch_outbox, "mark_outbox_published", mark_published)

    with pytest.raises(StopDispatcherError):
        await asyncio.wait_for(dispatch_outbox.run_dispatcher(), timeout=2)
    assert published.is_set()
    assert maintenance_stopped.is_set()


@pytest.mark.asyncio
async def test_repair_loop_runs_at_startup_and_continues_after_a_failed_round(
    monkeypatch, caplog
) -> None:
    rounds = 0
    two_rounds = asyncio.Event()

    async def repair(session):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            raise RuntimeError("statement failed")
        two_rounds.set()
        return 3

    async def no_attempts(session_factory):
        return 0

    monkeypatch.setattr(dispatch_outbox, "declare_topology", lambda: None)
    monkeypatch.setattr(dispatch_outbox, "reconcile_stale_jobs", repair)
    monkeypatch.setattr(dispatch_outbox, "reconcile_stale_attempts_safely", no_attempts)
    monkeypatch.setattr(dispatch_outbox.settings, "OUTBOX_RECONCILE_SECONDS", 0.01)

    with caplog.at_level(logging.WARNING):
        task = asyncio.create_task(
            dispatch_outbox.stale_delivery_repair_loop(lambda: _NoSession(), asyncio.Event())
        )
        try:
            await asyncio.wait_for(two_rounds.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert "Failed to repair stale normalization deliveries" in caplog.text
    assert "Repaired 3 stale normalization deliveries" in caplog.text


class _NoSession:
    """Stands in for a session whose repair function is replaced."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


@pytest.mark.asyncio
async def test_repair_skips_while_the_broker_is_down_and_reports_recovery(
    monkeypatch, caplog
) -> None:
    broker_up = False
    repaired_rounds = 0

    def probe():
        if not broker_up:
            raise ConnectionError("broker down")

    async def repair(session):
        nonlocal repaired_rounds
        repaired_rounds += 1
        return 0

    monkeypatch.setattr(dispatch_outbox, "declare_topology", probe)
    monkeypatch.setattr(dispatch_outbox, "reconcile_stale_jobs", repair)
    broker_unavailable = asyncio.Event()

    with caplog.at_level(logging.WARNING):
        await dispatch_outbox.repair_stale_deliveries_safely(
            lambda: _NoSession(), broker_unavailable
        )
        assert broker_unavailable.is_set()
        assert repaired_rounds == 0
        assert "RabbitMQ topology probe failed" in caplog.text

        broker_up = True
        await dispatch_outbox.repair_stale_deliveries_safely(
            lambda: _NoSession(), broker_unavailable
        )
    assert not broker_unavailable.is_set()
    assert repaired_rounds == 1
    assert "RabbitMQ recovered; repaired 0 stale deliveries" in caplog.text


@pytest.mark.asyncio
async def test_repair_on_a_half_open_connection_is_isolated_and_ends_with_the_connection(
    test_engine, monkeypatch, caplog
) -> None:
    """The #894 stall: the server's answer to the repair statement never arrives."""
    url = test_engine.url
    async with silent_proxy(url.host, url.port) as proxy:
        engine = create_app_engine(
            url.set(host="127.0.0.1", port=proxy.port).render_as_string(hide_password=False),
            application_name="findb-dispatcher-test",
        )
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        waiting = asyncio.Event()

        async def repair_whose_answer_never_arrives(session):
            await session.execute(text("SELECT 1"))
            proxy.silence()
            waiting.set()
            await session.execute(text("SELECT 1"))
            return 0

        monkeypatch.setattr(dispatch_outbox, "declare_topology", lambda: None)
        monkeypatch.setattr(
            dispatch_outbox, "reconcile_stale_jobs", repair_whose_answer_never_arrives
        )
        try:
            with caplog.at_level(logging.ERROR):
                repair = asyncio.create_task(
                    dispatch_outbox.repair_stale_deliveries_safely(session_factory, asyncio.Event())
                )
                await asyncio.wait_for(waiting.wait(), timeout=5)
                # Publishing claims rows on its own connection while repair waits.
                async with session_factory() as session:
                    assert await asyncio.wait_for(session.scalar(text("SELECT 1")), timeout=5) == 1
                assert not repair.done()

                # TCP keepalive ends the wait: the kernel resets a connection whose
                # probes go unanswered, and the round fails instead of waiting on.
                proxy.reset_silent()
                await asyncio.wait_for(repair, timeout=5)
            assert "Failed to repair stale normalization deliveries" in caplog.text
            async with session_factory() as session:
                assert await asyncio.wait_for(session.scalar(text("SELECT 1")), timeout=5) == 1
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_monitor_scan_on_a_half_open_connection_times_out_instead_of_stopping(
    test_engine, monkeypatch, caplog
) -> None:
    """Under asyncio.timeout the cancelled scan never returned and the monitor stopped (#898)."""
    url = test_engine.url
    async with silent_proxy(url.host, url.port) as proxy:
        engine = create_app_engine(
            url.set(host="127.0.0.1", port=proxy.port).render_as_string(hide_password=False),
            application_name="findb-dispatcher-test",
        )
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def scan_whose_answer_never_arrives(session, **kwargs):
            await session.execute(text("SELECT 1"))
            await session.commit()
            proxy.silence()
            await session.execute(text("SELECT 1"))

        monkeypatch.setattr(
            dispatch_outbox, "scan_missing_deliveries", scan_whose_answer_never_arrives
        )
        monkeypatch.setattr(dispatch_outbox.settings, "DELIVERY_MONITOR_TIMEOUT_SECONDS", 0.3)
        try:
            with caplog.at_level(logging.ERROR):
                await asyncio.wait_for(
                    dispatch_outbox.scan_missing_deliveries_safely(session_factory), timeout=5
                )
            assert "scan timed out" in caplog.text
            # The next scan gets a working connection.
            async with session_factory() as session:
                assert await asyncio.wait_for(session.scalar(text("SELECT 1")), timeout=5) == 1
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_summary_backfill_round_on_a_half_open_connection_ends(
    test_engine, monkeypatch, caplog
) -> None:
    url = test_engine.url
    async with silent_proxy(url.host, url.port) as proxy:
        engine = create_app_engine(
            url.set(host="127.0.0.1", port=proxy.port).render_as_string(hide_password=False),
            application_name="findb-dispatcher-test",
        )
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def backfill_whose_answer_never_arrives(session):
            await session.execute(text("SELECT 1"))
            proxy.silence()
            await session.execute(text("SELECT 1"))

        monkeypatch.setattr(
            dispatch_outbox, "backfill_missing_summaries", backfill_whose_answer_never_arrives
        )
        monkeypatch.setattr(dispatch_outbox, "SUMMARY_BACKFILL_TIMEOUT_SECONDS", 0.3)
        with caplog.at_level(logging.ERROR):
            task = asyncio.create_task(dispatch_outbox.summary_backfill_loop(session_factory))
            try:
                # The round ends and the loop reaches its wait before the next one.
                async with asyncio.timeout(5):
                    while "Failed to initialize delivery plan summaries" not in caplog.text:
                        await asyncio.sleep(0.01)
                async with session_factory() as session:
                    assert await asyncio.wait_for(session.scalar(text("SELECT 1")), timeout=5) == 1
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await engine.dispose()


@pytest.mark.asyncio
async def test_publish_loop_reports_progress_and_marks_a_failed_publish(monkeypatch) -> None:
    beats = 0
    failures: list[str] = []
    claimed = 0

    class StopLoopError(RuntimeError):
        pass

    class Watchdog:
        def beat(self) -> None:
            nonlocal beats
            beats += 1

    async def claim(session):
        nonlocal claimed
        claimed += 1
        if claimed == 1:
            return []
        if claimed == 2:
            return [SimpleNamespace(outbox_id="outbox-1")]
        raise StopLoopError

    def publish_times_out(row):
        raise TimeoutError("confirm not received")

    async def mark_failure(session, outbox_id, exc):
        failures.append(f"{outbox_id}: {type(exc).__name__}")

    monkeypatch.setattr(dispatch_outbox, "claim_outbox_batch", claim)
    monkeypatch.setattr(dispatch_outbox, "publish_outbox_event", publish_times_out)
    monkeypatch.setattr(dispatch_outbox, "mark_outbox_publish_failure", mark_failure)
    monkeypatch.setattr(dispatch_outbox.settings, "OUTBOX_POLL_SECONDS", 0.01)
    broker_unavailable = asyncio.Event()

    with pytest.raises(StopLoopError):
        await asyncio.wait_for(
            dispatch_outbox.publish_outbox_loop(
                lambda: _NoSession(), broker_unavailable, Watchdog()
            ),
            timeout=2,
        )
    assert failures == ["outbox-1: TimeoutError"]
    assert broker_unavailable.is_set()
    # Once per claim and once per row.
    assert beats == 4


@pytest.mark.asyncio
async def test_summary_backfill_failure_closes_transaction_and_waits_before_retry(
    test_engine, monkeypatch, caplog
):
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    failed = asyncio.Event()
    attempted = 0

    async def fail_after_query(session):
        nonlocal attempted
        attempted += 1
        await session.execute(text("SELECT pg_advisory_xact_lock(942713)"))
        failed.set()
        raise RuntimeError("summary initialization failed")

    monkeypatch.setattr(dispatch_outbox, "backfill_missing_summaries", fail_after_query)
    with caplog.at_level(logging.ERROR):
        task = asyncio.create_task(dispatch_outbox.summary_backfill_loop(session_factory))
        try:
            await asyncio.wait_for(failed.wait(), timeout=1)
            # The next checkout must be able to acquire the transaction-scoped lock.
            async with session_factory() as session:
                async with asyncio.timeout(1):
                    await session.execute(text("SELECT pg_advisory_xact_lock(942713)"))
            # The loop logs only after its session finishes closing, which can be just
            # after the lock is released; cancelling earlier would skip the log (#510).
            async with asyncio.timeout(1):
                while "Failed to initialize delivery plan summaries" not in caplog.text:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert attempted == 1
    assert "Failed to initialize delivery plan summaries" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("audited, logged", [(0, False), (10, True)])
async def test_audit_only_scan_logs_its_duration(test_engine, monkeypatch, caplog, audited, logged):
    from app.services.delivery_monitor import DeliveryMonitorResult

    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def audit_only(session, **kwargs):
        return DeliveryMonitorResult(audited=audited)

    monkeypatch.setattr(dispatch_outbox, "scan_missing_deliveries", audit_only)
    with caplog.at_level(logging.INFO):
        await dispatch_outbox.scan_missing_deliveries_safely(session_factory)
    # No alert changed: only the audit makes the scan worth a line.
    assert ("audited=10 elapsed=" in caplog.text) is logged
    assert "scan took" not in caplog.text


@pytest.mark.asyncio
async def test_scan_past_half_its_limit_warns(test_engine, monkeypatch, caplog):
    from app.services.delivery_monitor import DeliveryMonitorResult

    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def slow(session, **kwargs):
        # Past half of the one-second limit, well before the limit itself.
        await asyncio.sleep(0.6)
        return DeliveryMonitorResult(audited=10)

    monkeypatch.setattr(dispatch_outbox, "scan_missing_deliveries", slow)
    monkeypatch.setattr(dispatch_outbox.settings, "DELIVERY_MONITOR_TIMEOUT_SECONDS", 1.0)
    with caplog.at_level(logging.WARNING):
        await dispatch_outbox.scan_missing_deliveries_safely(session_factory)
    assert "Delivery monitor scan took" in caplog.text and "of 1.0 seconds" in caplog.text
    assert "timed out" not in caplog.text
