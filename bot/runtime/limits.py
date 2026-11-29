"""Bound admission before awaiting existing asynchronous API/lock work."""
from __future__ import annotations

import asyncio

from bot.runtime.workers import WorkerBusyError, WorkerClosedError


class BoundedAsyncGate:
    def __init__(self, name: str, *, active: int = 1, pending: int = 8, queue_timeout: float = 30):
        if active < 1 or pending < 0 or queue_timeout <= 0:
            raise ValueError('Invalid async admission limits')
        self.name = name
        self.active_limit = active
        self.pending_limit = pending
        self.queue_timeout = queue_timeout
        self.in_use = self.admitted = 0
        self.closing = False
        self._slots = asyncio.Semaphore(active)
        self._empty = asyncio.Event()
        self._empty.set()
        self._shutdown: asyncio.Task | None = None

    def _leave(self):
        self.admitted -= 1
        if not self.admitted:
            self._empty.set()

    async def __aenter__(self):
        if self.closing:
            raise WorkerClosedError('服務正在關閉，請稍後再試。')
        if self.admitted >= self.active_limit+self.pending_limit:
            raise WorkerBusyError('服務忙碌，等待佇列已滿，請稍後再試。')
        self.admitted += 1
        self._empty.clear()
        try:
            async with asyncio.timeout(self.queue_timeout):
                await self._slots.acquire()
        except TimeoutError:
            self._leave()
            raise WorkerBusyError('服務忙碌，等待工作逾時，請稍後再試。') from None
        except BaseException:
            self._leave()
            raise
        if self.closing:
            self._slots.release()
            self._leave()
            raise WorkerClosedError('服務正在關閉，請稍後再試。')
        self.in_use += 1
        return self

    async def __aexit__(self, *exc):
        self.in_use -= 1
        self._slots.release()
        self._leave()

    async def close(self):
        if self._shutdown is None:
            self.closing = True
            self._shutdown = asyncio.create_task(self._empty.wait(), name=self.name+'-drain')
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            await asyncio.shield(self._shutdown)
            raise
