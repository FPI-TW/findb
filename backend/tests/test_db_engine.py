"""Every long-running backend process must notice a database peer that went away."""

import asyncio
import socket

import pytest
import uvloop
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_engine import (
    _TCP_KEEPIDLE,
    KEEPALIVE_IDLE_SECONDS,
    KEEPALIVE_INTERVAL_SECONDS,
    KEEPALIVE_PROBES,
    create_app_engine,
    deadline_session,
)
from tests.silent_proxy import silent_proxy


async def _connection_facts(url: str) -> dict[str, object]:
    engine = create_app_engine(
        url, application_name="findb-engine-test", statement_timeout_seconds=1.5
    )
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            sock = raw.driver_connection._transport.get_extra_info("socket")
            row = (
                await connection.execute(
                    text(
                        "SELECT current_setting('application_name'), "
                        "current_setting('statement_timeout')"
                    )
                )
            ).one()
            return {
                "keepalive": bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)),
                "idle": sock.getsockopt(socket.IPPROTO_TCP, _TCP_KEEPIDLE),
                "interval": sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL),
                "probes": sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT),
                "application_name": row[0],
                "statement_timeout": row[1],
            }
    finally:
        await engine.dispose()


EXPECTED = {
    "keepalive": True,
    "idle": KEEPALIVE_IDLE_SECONDS,
    "interval": KEEPALIVE_INTERVAL_SECONDS,
    "probes": KEEPALIVE_PROBES,
    "application_name": "findb-engine-test",
    "statement_timeout": "1500ms",
}


@pytest.mark.asyncio
async def test_connections_use_tcp_keepalive_and_name_their_process(test_engine):
    url = test_engine.url.render_as_string(hide_password=False)
    assert await _connection_facts(url) == EXPECTED


@pytest.mark.asyncio
async def test_connections_use_tcp_keepalive_under_uvloop(test_engine):
    """Serve and ingest run on uvloop, whose transports wrap the socket differently."""
    url = test_engine.url.render_as_string(hide_password=False)
    # uvloop.run owns the event loop of the thread it runs on.
    assert await asyncio.to_thread(uvloop.run, _connection_facts(url)) == EXPECTED


@pytest.mark.asyncio
async def test_statement_timeout_is_optional(test_engine):
    engine = create_app_engine(
        test_engine.url.render_as_string(hide_password=False), application_name="findb-test"
    )
    try:
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT current_setting('statement_timeout')")) == "0"
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_server_cancels_a_statement_past_its_timeout(test_engine):
    engine = create_app_engine(
        test_engine.url.render_as_string(hide_password=False),
        application_name="findb-test",
        statement_timeout_seconds=0.2,
    )
    try:
        async with engine.connect() as connection:
            with pytest.raises(Exception, match="statement timeout"):
                await connection.execute(text("SELECT pg_sleep(5)"))
    finally:
        await engine.dispose()


def _factory(url: str, **engine_options) -> async_sessionmaker[AsyncSession]:
    engine = create_app_engine(url, application_name="findb-deadline-test", **engine_options)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _works(session_factory: async_sessionmaker[AsyncSession]) -> bool:
    async with session_factory() as session:
        return await asyncio.wait_for(session.scalar(text("SELECT 1")), timeout=5) == 1


@pytest.mark.asyncio
async def test_deadline_session_ends_a_statement_on_a_half_open_connection(test_engine):
    """With asyncio.timeout alone this statement never returns to its caller (#898)."""
    url = test_engine.url
    async with silent_proxy(url.host, url.port) as proxy:
        session_factory = _factory(
            url.set(host="127.0.0.1", port=proxy.port).render_as_string(hide_password=False)
        )
        try:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(5):
                    async with deadline_session(session_factory, 0.3) as session:
                        await session.execute(text("SELECT 1"))
                        proxy.silence()
                        await session.execute(text("SELECT 1"))
            assert await _works(session_factory)
        finally:
            await session_factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_deadline_session_ends_a_slow_statement_on_a_live_connection(test_engine):
    session_factory = _factory(test_engine.url.render_as_string(hide_password=False))
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(TimeoutError):
            async with deadline_session(session_factory, 0.3) as session:
                await session.execute(text("SELECT pg_sleep(30)"))
        assert asyncio.get_running_loop().time() - started < 5
        assert await _works(session_factory)
    finally:
        await session_factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_deadline_session_ends_a_wait_that_is_not_a_statement(test_engine):
    session_factory = _factory(test_engine.url.render_as_string(hide_password=False))
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(5):
                async with deadline_session(session_factory, 0.3) as session:
                    await session.execute(text("SELECT 1"))
                    await asyncio.Event().wait()
        assert await _works(session_factory)
    finally:
        await session_factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_deadline_session_leaves_a_connection_that_finished_in_time(test_engine):
    session_factory = _factory(
        test_engine.url.render_as_string(hide_password=False), pool_size=1, max_overflow=0
    )
    try:
        async with deadline_session(session_factory, 0.3) as session:
            backend = await session.scalar(text("SELECT pg_backend_pid()"))
            await session.commit()
        # Past the deadline the same pooled connection is still open.
        await asyncio.sleep(0.5)
        async with session_factory() as session:
            assert await session.scalar(text("SELECT pg_backend_pid()")) == backend
    finally:
        await session_factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_deadline_session_never_aborts_a_connection_another_task_checked_out(test_engine):
    """A commit must not hand the connection the deadline will abort to someone else."""
    session_factory = _factory(
        test_engine.url.render_as_string(hide_password=False), pool_size=2, max_overflow=0
    )
    committed = asyncio.Event()

    async def other_task() -> int:
        await committed.wait()
        async with session_factory() as session:
            # Still running when the deadline passes.
            await session.execute(text("SELECT pg_sleep(0.8)"))
            return await session.scalar(text("SELECT 1"))

    other = asyncio.create_task(other_task())
    try:
        with pytest.raises(TimeoutError):
            async with deadline_session(session_factory, 0.3) as session:
                before = await session.scalar(text("SELECT pg_backend_pid()"))
                await session.commit()
                assert await session.scalar(text("SELECT pg_backend_pid()")) == before
                await session.commit()
                committed.set()
                await asyncio.Event().wait()
        assert await asyncio.wait_for(other, timeout=5) == 1
    finally:
        other.cancel()
        await session_factory.kw["bind"].dispose()
