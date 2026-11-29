"""Run related long-lived services and stop all siblings before unwinding."""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


async def run_services(**services: Coroutine[Any, Any, None]) -> None:
    tasks = [asyncio.create_task(service, name=name) for name, service in services.items()]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
