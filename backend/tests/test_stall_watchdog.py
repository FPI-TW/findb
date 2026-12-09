"""The stall watchdog ends a real process, so each case runs in its own interpreter."""

import subprocess
import sys
import textwrap
from pathlib import Path

from tests.script_env import script_env

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=BACKEND_ROOT,
        env=script_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_stalled_loop_exits_nonzero_and_says_where_it_waits():
    result = _run(
        """
        import asyncio
        from app.stall_watchdog import StallWatchdog

        async def statement_that_never_returns():
            await asyncio.Event().wait()

        async def publish_loop():
            await statement_that_never_returns()

        async def main():
            StallWatchdog("Test loop", 0.3, loop=asyncio.get_running_loop()).start()
            await asyncio.create_task(publish_loop(), name="publish-loop")

        asyncio.run(main())
        """
    )
    assert result.returncode == 1
    assert "Test loop made no progress for" in result.stderr
    # The await chain reaches the coroutine that never returned, not only the task's own.
    assert "Task publish-loop waits at:" in result.stderr
    assert "in statement_that_never_returns" in result.stderr
    # faulthandler adds every thread, for waits outside the event loop.
    assert "most recent call first" in result.stderr


def test_blocked_event_loop_still_exits():
    result = _run(
        """
        import asyncio, time
        from app.stall_watchdog import StallWatchdog

        async def main():
            StallWatchdog("Test loop", 0.3, loop=asyncio.get_running_loop()).start()
            time.sleep(30)

        asyncio.run(main())
        """
    )
    assert result.returncode == 1
    assert "Test loop made no progress for" in result.stderr


def test_progress_keeps_the_process_alive():
    result = _run(
        """
        import asyncio
        from app.stall_watchdog import StallWatchdog

        async def main():
            # Runs for 2.5 times the limit; the limit is wide enough for a loaded machine.
            watchdog = StallWatchdog("Test loop", 1.0, loop=asyncio.get_running_loop())
            watchdog.start()
            for _ in range(50):
                watchdog.beat()
                await asyncio.sleep(0.05)
            print("finished")

        asyncio.run(main())
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "finished"


def test_stopped_watchdog_does_not_exit():
    result = _run(
        """
        import time
        from app.stall_watchdog import StallWatchdog

        watchdog = StallWatchdog("Test loop", 0.2)
        watchdog.start()
        watchdog.stop()
        time.sleep(1)
        print("finished")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "finished"
