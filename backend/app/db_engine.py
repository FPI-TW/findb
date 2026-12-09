"""Database engine construction shared by the long-running backend processes."""

import logging
import socket
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

logger = logging.getLogger(__name__)

# A peer that stops answering is detected after idle + interval * probes seconds.
KEEPALIVE_IDLE_SECONDS = 60
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3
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
