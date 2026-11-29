"""Standalone process ownership and cooperative Linux service shutdown."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import signal


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def instance_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+') as handle:
        if os.name == 'nt':
            import msvcrt
            if path.stat().st_size == 0:
                handle.write(' ')
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise AlreadyRunning('DCBOT 已在執行，請勿重複啟動。') from None
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AlreadyRunning('DCBOT 已在執行，請勿重複啟動。') from None
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid())+'\n')
            handle.flush()
            yield
        finally:
            # Never unlink the file: another process may already have it open.
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


async def with_shutdown_signals(serve):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def request_stop():
        if not task.cancelling():
            task.cancel()

    installed = False
    try:
        loop.add_signal_handler(signal.SIGTERM, request_stop)
        installed = True
    except (NotImplementedError, RuntimeError):
        pass
    try:
        return await serve()
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGTERM)
