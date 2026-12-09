"""End the process when a loop that must keep moving has stopped."""

import asyncio
import faulthandler
import logging
import os
import sys
import threading
import time
from collections.abc import Iterator

logger = logging.getLogger(__name__)


def _await_chain(task: "asyncio.Task[object]") -> Iterator[str]:
    """Yield where a suspended task waits, outermost coroutine first.

    ``Task.get_stack`` stops at the task's own coroutine; the statement that
    never returned is further down the chain of awaited coroutines.
    """
    awaited: object | None = task.get_coro()
    while awaited is not None:
        frame = getattr(awaited, "cr_frame", None) or getattr(awaited, "gi_frame", None)
        if frame is not None:
            yield f"{frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}"
        awaited = getattr(awaited, "cr_await", None) or getattr(awaited, "gi_yieldfrom", None)


class StallWatchdog:
    """Exit non-zero when ``beat`` has not been called for ``limit_seconds``.

    The check runs on its own thread, because a blocked event loop cannot report
    itself. It ends the process with ``os._exit``: a normal exit waits for worker
    threads and cancelled tasks, and those are what a stalled process is stuck on.
    """

    def __init__(
        self,
        name: str,
        limit_seconds: float,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._name = name
        self._limit = limit_seconds
        self._loop = loop
        self._last_beat = time.monotonic()
        self._stopped = threading.Event()

    def beat(self) -> None:
        self._last_beat = time.monotonic()

    def start(self) -> None:
        self.beat()
        threading.Thread(target=self._watch, name=f"{self._name}-watchdog", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def _watch(self) -> None:
        while not self._stopped.wait(min(self._limit / 4, 5.0)):
            stalled = time.monotonic() - self._last_beat
            if stalled >= self._limit:
                self._report(stalled)
                os._exit(1)

    def _report(self, stalled: float) -> None:
        """Say where every task and thread is waiting; never keep the exit from happening."""
        try:
            logger.critical(
                "%s made no progress for %.0f seconds (limit %.0f); exiting so the "
                "supervisor restarts it",
                self._name,
                stalled,
                self._limit,
            )
            if self._loop is not None:
                for task in asyncio.all_tasks(self._loop):
                    logger.critical(
                        "Task %s waits at:\n  %s",
                        task.get_name(),
                        "\n  ".join(_await_chain(task)) or "(not suspended in a coroutine)",
                    )
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            logging.shutdown()
        except Exception:
            pass
