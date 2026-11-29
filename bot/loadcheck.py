"""Synthetic bounded-admission load check; no APIs, audio or model loading."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import threading
import time

from bot.runtime.limits import BoundedAsyncGate
from bot.runtime.workers import BoundedWorkerPool, WorkerBusyError


async def wait_for(predicate, *, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.001)


async def check_load(requests=64) -> dict:
    if not 16 <= requests <= 256:
        raise ValueError('Requests must be between 16 and 256')
    pool = BoundedWorkerPool('loadcheck', workers=2, pending=8, queue_timeout=5)
    sibling = BoundedWorkerPool('loadcheck-sibling', workers=1, pending=0, queue_timeout=5)
    release = threading.Event()
    gate_release = asyncio.Event()
    gate = BoundedAsyncGate('loadcheck-api', active=1, pending=8, queue_timeout=5)
    tasks, gate_tasks = [], []
    rejected = gate_rejected = 0

    def work():
        if not release.wait(5):
            raise TimeoutError('Synthetic workload was not released')
        return 'completed'

    async def submit():
        nonlocal rejected
        try:
            return await pool.run(work)
        except WorkerBusyError:
            rejected += 1
            return 'rejected'

    async def submit_gate():
        nonlocal gate_rejected
        try:
            async with gate:
                await gate_release.wait()
                return 'completed'
        except WorkerBusyError:
            gate_rejected += 1
            return 'rejected'

    try:
        tasks = [asyncio.create_task(submit()) for _ in range(requests)]
        await wait_for(lambda: pool.running == 2 and rejected == requests-10)
        peak = pool.snapshot()
        heartbeat = []
        for _ in range(10):
            start = time.perf_counter()
            await asyncio.sleep(.005)
            heartbeat.append((time.perf_counter()-start)*1000)
        sibling_start = time.perf_counter()
        isolated = await asyncio.wait_for(sibling.run(lambda: 'unblocked'), 2)
        sibling_ms = (time.perf_counter()-sibling_start)*1000
        release.set()
        results = await asyncio.gather(*tasks)
        await pool.close()
        gate_tasks = [asyncio.create_task(submit_gate()) for _ in range(requests)]
        await wait_for(lambda: gate.in_use == 1 and gate_rejected == requests-9)
        gate_peak = dict(running=gate.in_use, queued=gate.admitted-gate.in_use)
        gate_release.set()
        gate_results = await asyncio.gather(*gate_tasks)
        await gate.close()
        await sibling.close()
        report = dict(workload='synthetic-no-network', requests=requests,
                      workers=dict(peak_running=peak['running'], peak_queued=peak['queued'],
                                   completed=results.count('completed'), rejected=results.count('rejected'),
                                   after_close=pool.snapshot()),
                      api_gate=dict(peak_running=gate_peak['running'], peak_queued=gate_peak['queued'],
                                    completed=gate_results.count('completed'),
                                    rejected=gate_results.count('rejected'),
                                    remaining=gate.admitted),
                      sibling_completed=isolated == 'unblocked', sibling_ms=round(sibling_ms, 3),
                      heartbeat_max_ms=round(max(heartbeat), 3),
                      threads_remaining=sum(t.name.startswith('sounder-loadcheck') for t in threading.enumerate()))
        assert report['workers']['completed'] == 10
        assert report['workers']['rejected'] == requests-10
        assert report['api_gate']['completed'] == 9
        assert report['api_gate']['rejected'] == requests-9
        assert report['workers']['after_close']['running'] == report['workers']['after_close']['queued'] == 0
        assert report['sibling_completed'] and report['threads_remaining'] == report['api_gate']['remaining'] == 0
        return report
    finally:
        release.set()
        gate_release.set()
        for task in tasks+gate_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, *gate_tasks, return_exceptions=True)
        await asyncio.gather(pool.close(), sibling.close(), gate.close())


def main(argv=None):
    parser = argparse.ArgumentParser(description='有界工作池／API 等待佇列合成負載檢查，不呼叫正式服務。')
    parser.add_argument('--requests', type=int, default=64, choices=range(16, 257),
                        metavar='16-256', help='同時送出的合成請求數，預設 64。')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR)
    print(json.dumps(asyncio.run(check_load(args.requests)), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
