"""Process lifetime, delivery isolation and PostgreSQL session locks."""

import asyncio
import os
from contextvars import ContextVar

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import MarketDataEOD
from app.models.registry import NormalizationJob
from app.services import normalization_queue as queue
from app.utils import uuid7
from app.workers import tasks
from tests.test_canonical_ingest_api import _canonical_request, _seed_dataset


def test_child_reuses_loop_but_not_task_context_or_parent_pool(monkeypatch):
    marker = ContextVar("delivery", default=None)
    calls = []

    async def observe(run_id, delivery_id, *, engine=None):
        assert marker.get() is None
        marker.set(run_id)
        calls.append((asyncio.get_running_loop(), engine))

    monkeypatch.setattr(tasks, "execute_normalization", observe)
    tasks.start_worker_process()
    try:
        assert tasks._runtime is None
        for _ in range(2):
            tasks.normalize_run.run(str(uuid7()), str(uuid7()))
        assert calls[0] == calls[1] and calls[0][1] is not None
        with monkeypatch.context() as patch:
            patch.setattr(tasks, "_child_pid", os.getpid() + 1)
            tasks.normalize_run.run(str(uuid7()), str(uuid7()))
        assert calls[2][1] is None
        assert calls[2][0].is_closed()
    finally:
        tasks.stop_worker_process()
    assert calls[0][0].is_closed()
    assert tasks._runtime is None


def test_interrupted_loop_drains_pending_delivery_before_next_task(monkeypatch):
    events = []

    async def interrupt(run_id, delivery_id, *, engine):
        if not events:
            events.append(engine)
            asyncio.get_running_loop().stop()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("cancelled")
        else:
            events.append(engine)

    monkeypatch.setattr(tasks, "execute_normalization", interrupt)
    tasks.start_worker_process()
    try:
        with pytest.raises(RuntimeError, match="Event loop stopped"):
            tasks._run_delivery(uuid7(), uuid7())
        assert events[1] == "cancelled"
        tasks._run_delivery(uuid7(), uuid7())
        assert events[0] is not events[2]
    finally:
        tasks.stop_worker_process()


@pytest.mark.asyncio
async def test_child_replay_reuses_connection_and_recovers_disconnect(
    test_engine, test_session, owned_client, source_headers, monkeypatch
):
    await _seed_dataset(test_session)
    response = await owned_client.post(
        "/api/v1/source/ingest", headers=source_headers, json=_canonical_request()
    )
    assert response.status_code == 202
    job = (await test_session.scalars(select(NormalizationJob))).one()
    args = str(job.run_id), str(job.delivery_id)
    url = test_engine.url.render_as_string(hide_password=False)
    connections = []

    def make_engine():
        engine = queue.create_worker_engine(url)

        @event.listens_for(engine.sync_engine, "checkout")
        def on_checkout(conn, *_):
            connections.append(conn.driver_connection)

        return engine

    monkeypatch.setattr(tasks, "create_worker_engine", make_engine)

    def run_child():
        tasks.start_worker_process()
        try:
            tasks.normalize_run.run(*args)
            tasks.normalize_run.run(*args)
            assert connections[0] is connections[1]
            connections[1].terminate()
            tasks.normalize_run.run(*args)
            assert connections[2] is not connections[1]
        finally:
            tasks.stop_worker_process()

    await asyncio.to_thread(run_child)
    assert all(conn.is_closed() for conn in connections)
    await test_session.refresh(job)
    assert (job.status, job.attempt_count) == ("completed", 1)
    assert await test_session.scalar(select(func.count()).select_from(MarketDataEOD)) == 1


@pytest.mark.asyncio
async def test_cancel_after_acquisition_discards_session_lock(test_engine):
    engine = queue.create_worker_engine(test_engine.url.render_as_string(hide_password=False))
    try:
        with pytest.raises(asyncio.CancelledError):
            async with queue._worker_connection(engine) as conn, AsyncSession(conn) as session:
                pid = await session.scalar(text("SELECT pg_backend_pid()"))
                assert await queue._acquire_dataset_lock(session, "cancelled-delivery")
                raise asyncio.CancelledError
        async with engine.connect() as replacement:
            assert await replacement.scalar(text("SELECT pg_backend_pid()")) != pid
            assert await replacement.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtext('cancelled-delivery'))")
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unconfirmed_unlock_discards_connection_and_replay_is_idempotent(
    test_engine, test_session, owned_client, source_headers, monkeypatch
):
    await _seed_dataset(test_session)
    response = await owned_client.post(
        "/api/v1/source/ingest", headers=source_headers, json=_canonical_request()
    )
    assert response.status_code == 202
    job = (await test_session.scalars(select(NormalizationJob))).one()
    engine = queue.create_worker_engine(test_engine.url.render_as_string(hide_password=False))
    acquire = queue._acquire_dataset_lock
    old_pid = None

    async def lose_lock(session, key):
        nonlocal old_pid
        assert await acquire(session, key)
        old_pid = await session.scalar(text("SELECT pg_backend_pid()"))
        await session.execute(text("SELECT pg_advisory_unlock_all()"))
        return True

    try:
        with monkeypatch.context() as patch:
            patch.setattr(queue, "_acquire_dataset_lock", lose_lock)
            with pytest.raises(RuntimeError, match="lost its dataset advisory lock"):
                await queue.execute_normalization(job.run_id, job.delivery_id, engine=engine)
        async with engine.connect() as replacement:
            assert await replacement.scalar(text("SELECT pg_backend_pid()")) != old_pid
        await queue.execute_normalization(job.run_id, job.delivery_id, engine=engine)
        await test_session.refresh(job)
        assert (job.status, job.attempt_count) == ("completed", 1)
        assert await test_session.scalar(select(func.count()).select_from(MarketDataEOD)) == 1
    finally:
        await engine.dispose()
