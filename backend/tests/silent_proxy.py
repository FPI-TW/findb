"""A TCP proxy whose open connections can go silent without closing.

A half-open connection is one where the peer is gone but this side was never
told: nothing arrives, not even a close. The proxy reproduces that for the
connections open when ``silence`` is called; connections opened afterwards work.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class _Link:
    def __init__(self, client_writer: asyncio.StreamWriter) -> None:
        self.client_writer = client_writer
        self.flowing = asyncio.Event()
        self.flowing.set()


class SilentProxy:
    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self._upstream = (upstream_host, upstream_port)
        self._links: list[_Link] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self.port = 0

    async def _pump(
        self, link: _Link, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while data := await reader.read(65536):
                await link.flowing.wait()
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        # A silent link also swallows the other side's close.
        await link.flowing.wait()
        writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        link = _Link(writer)
        self._links.append(link)
        upstream_reader, upstream_writer = await asyncio.open_connection(*self._upstream)
        for pump in (
            self._pump(link, reader, upstream_writer),
            self._pump(link, upstream_reader, writer),
        ):
            task = asyncio.create_task(pump)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def silence(self) -> None:
        """Stop passing bytes and closes, in both directions, on every open connection."""
        for link in self._links:
            link.flowing.clear()

    def reset_silent(self) -> None:
        """Reset the silent connections, as the kernel does when keepalive probes go unanswered."""
        for link in self._links:
            if not link.flowing.is_set():
                link.client_writer.transport.abort()


@asynccontextmanager
async def silent_proxy(upstream_host: str, upstream_port: int) -> AsyncIterator[SilentProxy]:
    proxy = SilentProxy(upstream_host, upstream_port)
    server = await asyncio.start_server(proxy._serve, "127.0.0.1", 0)
    proxy.port = server.sockets[0].getsockname()[1]
    try:
        yield proxy
    finally:
        server.close()
        for task in list(proxy._tasks):
            task.cancel()
        await asyncio.gather(*proxy._tasks, return_exceptions=True)
        for link in proxy._links:
            link.client_writer.transport.abort()
