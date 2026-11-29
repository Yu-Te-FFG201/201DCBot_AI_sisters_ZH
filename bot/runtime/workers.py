"""Bounded blocking work, with ownership lasting until the OS thread finishes."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
import logging
from typing import Any, TypeVar


LOGGER = logging.getLogger(__name__)
T = TypeVar('T')


class WorkerBusyError(RuntimeError):
    pass


class WorkerClosedError(RuntimeError):
    pass


@dataclass(eq=False)
class _Job:
    future: asyncio.Future | None = None
    abandoned: bool = False
    disposed: bool = False
    cleanup: Callable[[Any], None] | None = None


class BoundedWorkerPool:
    def __init__(self, name: str, *, workers: int, pending: int, queue_timeout: float = 30):
        if workers < 1 or pending < 0 or queue_timeout <= 0:
            raise ValueError('Invalid worker pool limits')
        self.name = name
        self._loop = asyncio.get_running_loop()
        self.workers = workers
        self.pending_limit = pending
        self.queue_timeout = queue_timeout
        self.closing = False
        self.running = 0
        self.accepted = self.completed = self.rejected = self.abandoned = 0
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='sounder-'+name)
        self._slots = asyncio.Semaphore(workers)
        self._jobs: set[_Job] = set()
        self._empty = asyncio.Event()
        self._empty.set()
        self._shutdown: asyncio.Task | None = None

    def snapshot(self) -> dict:
        return dict(name=self.name, workers=self.workers, pending_limit=self.pending_limit,
                    running=self.running, queued=len(self._jobs)-self.running,
                    accepted=self.accepted, completed=self.completed, rejected=self.rejected,
                    abandoned=self.abandoned, closing=self.closing)

    def _forget(self, job: _Job) -> None:
        self._jobs.discard(job)
        if not self._jobs:
            self._empty.set()

    def _dispose(self, job: _Job) -> None:
        if job.disposed or not job.abandoned or job.future is None or not job.future.done():
            return
        job.disposed = True
        try:
            result = job.future.result()
        except BaseException:
            return
        if job.cleanup is not None:
            try:
                job.cleanup(result)
            except Exception:
                LOGGER.exception('Abandoned worker result cleanup failed: %s', self.name)

    def _finished(self, job: _Job, future: asyncio.Future) -> None:
        # Retrieve exceptions even when the requesting coroutine has disappeared.
        if not future.cancelled():
            future.exception()
        self._dispose(job)
        self.running -= 1
        self.completed += 1
        self._slots.release()
        self._forget(job)

    async def run(
        self, function: Callable[..., T], *args,
        on_abandoned: Callable[[T], None] | None = None, **kwargs,
    ) -> T:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError('Worker pools belong to one event loop')
        if self.closing:
            raise WorkerClosedError('服務正在關閉，請稍後再試。')
        if len(self._jobs) >= self.workers+self.pending_limit:
            self.rejected += 1
            LOGGER.warning('Worker queue full: %s', self.name)
            raise WorkerBusyError('服務忙碌，等待佇列已滿，請稍後再試。')
        job = _Job(cleanup=on_abandoned)
        self._jobs.add(job)
        self._empty.clear()
        self.accepted += 1
        try:
            async with asyncio.timeout(self.queue_timeout):
                await self._slots.acquire()
        except TimeoutError:
            self._forget(job)
            self.rejected += 1
            raise WorkerBusyError('服務忙碌，等待工作逾時，請稍後再試。') from None
        except BaseException:
            self._forget(job)
            raise
        if self.closing:
            self._slots.release()
            self._forget(job)
            raise WorkerClosedError('服務正在關閉，請稍後再試。')
        self.running += 1
        try:
            context = copy_context()
            job.future = asyncio.get_running_loop().run_in_executor(
                self._executor, context.run, partial(function, *args, **kwargs),
            )
        except BaseException:
            self.running -= 1
            self._slots.release()
            self._forget(job)
            raise
        job.future.add_done_callback(partial(self._finished, job))
        try:
            return await asyncio.shield(job.future)
        except asyncio.CancelledError:
            job.abandoned = True
            self.abandoned += 1
            self._dispose(job)
            raise

    async def _close(self) -> None:
        while not self._empty.is_set():
            try:
                await asyncio.wait_for(self._empty.wait(), 5)
            except TimeoutError:
                LOGGER.warning('Waiting for physical workers to stop: %s', self.snapshot())
        # All submitted futures have finished; joining idle threads is now safe.
        self._executor.shutdown(wait=True, cancel_futures=True)
        LOGGER.info('Worker pool stopped: %s', self.snapshot())

    async def close(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError('Worker pools belong to one event loop')
        if self._shutdown is None:
            self.closing = True
            self._shutdown = asyncio.create_task(self._close(), name='workers-'+self.name+'-shutdown')
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            await asyncio.shield(self._shutdown)
            raise


POOL_LIMITS = {
    'media': (2, 8),
    'tts': (1, 8),
    'translation': (1, 8),
    'semantic': (1, 8),
    'inspection': (1, 8),
    'voice': (1, 4),
}


class WorkerPools:
    def __init__(self):
        self.pools: dict[str, BoundedWorkerPool] = {}
        self.closing = False

    def get(self, name: str) -> BoundedWorkerPool:
        if self.closing:
            raise WorkerClosedError('服務正在關閉，請稍後再試。')
        if name not in POOL_LIMITS:
            raise ValueError('Unknown worker pool: '+name)
        if name not in self.pools:
            workers, pending = POOL_LIMITS[name]
            self.pools[name] = BoundedWorkerPool(name, workers=workers, pending=pending)
            LOGGER.info('Worker pool ready: %s', self.pools[name].snapshot())
        return self.pools[name]

    async def close(self):
        self.closing = True
        await asyncio.gather(*(pool.close() for pool in self.pools.values()))


def worker_pools() -> WorkerPools:
    # Loop ownership avoids sharing semaphores across loops or retaining closed
    # test loops in a global registry. Each application closes its pools explicitly.
    loop = asyncio.get_running_loop()
    pools = getattr(loop, '_sounder_worker_pools', None)
    if pools is None:
        pools = WorkerPools()
        loop._sounder_worker_pools = pools
    return pools


async def run_blocking(name: str, function: Callable[..., T], *args, **kwargs) -> T:
    return await worker_pools().get(name).run(function, *args, **kwargs)


async def close_worker_pools() -> None:
    await worker_pools().close()
