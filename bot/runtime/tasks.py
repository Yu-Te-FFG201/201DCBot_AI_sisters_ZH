"""Explicit task ownership without coupling independent background failures."""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine
import logging
from typing import Any, TypeVar


LOGGER = logging.getLogger(__name__)
T = TypeVar("T")


class BackgroundTasks:
    def __init__(self, name: str) -> None:
        self.name = name
        self.tasks: set[asyncio.Task[Any]] = set()
        self.closing = False
        self._shutdown: asyncio.Task[None] | None = None

    def create(
        self, coroutine: Coroutine[Any, Any, T], *, name: str, report_errors: bool = True,
    ) -> asyncio.Task[T]:
        if self.closing:
            coroutine.close()
            raise RuntimeError("Background task owner is shutting down")
        task = asyncio.create_task(coroutine, name=f"{self.name}:{name}")
        self.tasks.add(task)
        task.add_done_callback(lambda finished: self._finished(finished, report_errors))
        return task

    def _finished(self, task: asyncio.Task[Any], report_errors: bool) -> None:
        self.tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and report_errors:
            LOGGER.error("Background task failed: %s", task.get_name(),
                         exc_info=(type(error), error, error.__traceback__))

    def cancel(self) -> None:
        for task in tuple(self.tasks):
            if not task.done() and not task.cancelling():
                task.cancel()

    async def _drain(self, tasks: tuple[asyncio.Task[Any], ...]) -> None:
        self.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        if asyncio.current_task() in self.tasks:
            raise RuntimeError("A background task cannot close its own owner")
        if self._shutdown is None:
            self.closing = True
            self._shutdown = asyncio.create_task(
                self._drain(tuple(self.tasks)), name=f"{self.name}:shutdown",
            )
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            # Do not let the caller close dependencies while finalizers still run.
            await asyncio.shield(self._shutdown)
            raise
