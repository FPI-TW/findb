"""Database engine construction shared by the long-running backend processes."""

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger(__name__)

# A peer that stops answering is detected after idle + interval * probes seconds.
KEEPALIVE_IDLE_SECONDS = 60
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3
# How long after the connection is aborted the work itself is cancelled.
_ABORT_BEFORE_CANCEL_SECONDS = 0.05
# Linux names the idle option TCP_KEEPIDLE, macOS TCP_KEEPALIVE.
_TCP_KEEPIDLE = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)


def _enable_tcp_keepalive(dbapi_connection: Any, _connection_record: Any) -> None:
    """Let the kernel fail a connection whose peer silently went away.

    asyncpg only sets TCP_NODELAY. Without keepalive a statement waiting on a
    half-open connection never fails and never returns (#894).
    """
    # asyncpg exposes no socket option API; it reads the socket the same way.
    transport = getattr(dbapi_connection.driver_connection, "_transport", None)
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None:
        logger.warning("Database connection exposes no socket; TCP keepalive is not enabled")
        return
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if _TCP_KEEPIDLE is not None:
        sock.setsockopt(socket.IPPROTO_TCP, _TCP_KEEPIDLE, KEEPALIVE_IDLE_SECONDS)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE_INTERVAL_SECONDS)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, KEEPALIVE_PROBES)


def create_app_engine(
    url: str,
    *,
    application_name: str,
    statement_timeout_seconds: float | None = None,
    **kwargs: Any,
) -> AsyncEngine:
    """Create an engine whose connections use TCP keepalive and name their process.

    ``statement_timeout_seconds`` is enforced by PostgreSQL, so a statement the
    client stopped waiting for does not keep running on the server.
    """
    server_settings = {"application_name": application_name}
    if statement_timeout_seconds is not None:
        server_settings["statement_timeout"] = str(round(statement_timeout_seconds * 1000))
    engine = create_async_engine(url, connect_args={"server_settings": server_settings}, **kwargs)
    event.listen(engine.sync_engine, "connect", _enable_tcp_keepalive)
    return engine


@asynccontextmanager
async def deadline_session(
    session_factory: async_sessionmaker[AsyncSession], seconds: float
) -> AsyncIterator[AsyncSession]:
    """Yield a session whose work ends with ``TimeoutError`` after ``seconds``.

    ``asyncio.timeout`` around a statement is not a limit when the connection is
    dead: cancelling makes SQLAlchemy close the connection gracefully, and asyncpg
    then waits without end for the server to answer the cancelled statement (#898).
    So the connection is aborted first. A pending statement fails at once, and the
    cancellation that follows finds nothing left to wait for.

    The session keeps one connection for its whole life, commits included, so the
    abort can never reach a connection another task has since checked out. The
    server is not told to stop: it runs an abandoned statement until its own
    ``statement_timeout``.
    """
    engine: AsyncEngine = session_factory.kw["bind"]
    async with engine.connect() as connection:
        driver_connection = (await connection.get_raw_connection()).driver_connection
        if driver_connection is None:
            raise RuntimeError("the checked-out connection has no driver connection to abort")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        expired = False

        def abort_connection() -> None:
            nonlocal expired
            expired = True
            driver_connection.terminate()

        abort_handle = loop.call_at(deadline, abort_connection)
        session = session_factory(bind=connection)
        try:
            async with asyncio.timeout_at(deadline + _ABORT_BEFORE_CANCEL_SECONDS):
                yield session
        except BaseException as exc:
            if expired:
                # Nothing to roll back on an aborted connection; discard it.
                await connection.invalidate()
                if isinstance(exc, Exception) and not isinstance(exc, TimeoutError):
                    raise TimeoutError from exc
            raise
        finally:
            abort_handle.cancel()
            await session.close()
