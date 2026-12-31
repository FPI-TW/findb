"""Celery task wrappers."""

import asyncio
import os
from contextvars import copy_context
from uuid import UUID

from celery.exceptions import Reject
from celery.signals import worker_process_init, worker_process_shutdown

from app.config import get_settings
from app.services.normalization_queue import create_worker_engine, execute_normalization
from app.task_queue import celery_app

settings = get_settings()


class _WorkerRuntime:
    """One event loop and asyncpg pool per serial prefork child."""

    def __init__(self) -> None:
        self.runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
        self.engine = create_worker_engine()

    def close(self) -> None:
        # A Celery soft limit can interrupt run_until_complete outside the
        # coroutine. Drain its cancellation before disposing the pool.
        try:
            pending = asyncio.all_tasks(self.runner.get_loop())
            for task in pending:
                task.cancel()
            self.runner.run(self._dispose(pending))
        finally:
            self.runner.close()

    async def _dispose(self, pending: set[asyncio.Task]) -> None:
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.engine.dispose()


_child_pid: int | None = None
_runtime: _WorkerRuntime | None = None


@worker_process_init.connect
def start_worker_process(**_: object) -> None:
    global _child_pid, _runtime
    # Never touch a pool inherited from another PID.
    _child_pid = os.getpid()
    _runtime = None


def _drop_runtime() -> None:
    global _runtime
    runtime, _runtime = _runtime, None
    if runtime is not None:
        runtime.close()


@worker_process_shutdown.connect
def stop_worker_process(**_: object) -> None:
    global _child_pid
    if _child_pid == os.getpid():
        _child_pid = None
        _drop_runtime()


def _run_delivery(run_id: UUID, delivery_id: UUID) -> None:
    global _runtime
    if _child_pid != os.getpid():
        # Direct calls and non-prefork callers have no child lifecycle.
        asyncio.run(execute_normalization(run_id, delivery_id))
        return
    if _runtime is None:
        _runtime = _WorkerRuntime()
    try:
        _runtime.runner.run(
            execute_normalization(run_id, delivery_id, engine=_runtime.engine),
            context=copy_context(),
        )
    except BaseException:
        _drop_runtime()
        raise


@celery_app.task(
    bind=True,
    name="app.workers.tasks.normalize_run",
    acks_late=True,
    reject_on_worker_lost=True,
)
def normalize_run(self, run_id: str, delivery_id: str) -> None:
    """Normalize one delivery in the worker child."""
    try:
        parsed_run_id = UUID(run_id)
        parsed_delivery_id = UUID(delivery_id)
    except (ValueError, TypeError) as exc:
        raise Reject(str(exc), requeue=False) from exc

    try:
        _run_delivery(parsed_run_id, parsed_delivery_id)
    except Exception as exc:
        # A DB outage can prevent the worker from persisting its normal retry
        # decision. Use Celery's delayed, bounded retry instead of an immediate
        # broker requeue loop that can monopolize every worker slot.
        retries = int(self.request.retries or 0)
        if retries >= settings.NORMALIZATION_MAX_ATTEMPTS:
            raise Reject(str(exc), requeue=False) from exc
        countdown = min(
            settings.NORMALIZATION_RETRY_BASE_SECONDS * (2**retries),
            settings.NORMALIZATION_RETRY_MAX_SECONDS,
        )
        raise self.retry(
            exc=exc,
            countdown=countdown,
            max_retries=settings.NORMALIZATION_MAX_ATTEMPTS,
        ) from exc
