"""Cleanup state shared by SDK tasks and their owning scheduler."""
import asyncio
from contextvars import ContextVar

DRAIN_TIMEOUT = 2
cleanup_failed = ContextVar("cleanup_failed", default=None)


def _consume(task):
    if not task.cancelled():
        task.exception()


async def cancel_tasks(*tasks):
    for task in tasks:
        task.add_done_callback(_consume)
        task.cancel()
    await asyncio.wait(tasks, timeout=DRAIN_TIMEOUT)
