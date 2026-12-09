"""Every long-running backend process must notice a database peer that went away."""

import asyncio
import socket

import pytest
import uvloop
from sqlalchemy import text

from app.db_engine import (
    _TCP_KEEPIDLE,
    KEEPALIVE_IDLE_SECONDS,
    KEEPALIVE_INTERVAL_SECONDS,
    KEEPALIVE_PROBES,
    create_app_engine,
)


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
