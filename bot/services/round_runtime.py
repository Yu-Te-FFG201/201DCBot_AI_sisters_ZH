"""Request-local work reuse and metadata-only latency instrumentation."""
from __future__ import annotations
from contextlib import contextmanager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic, time
import asyncio
import heapq
import itertools
import json
import logging
import weakref

LOGGER=logging.getLogger(__name__)
_WORK=ContextVar('chat_round_work',default=None)

@dataclass
class RoundWork:
    identity: str
    source_id: int
    channel_id: int
    member: object = None
    started: float = field(default_factory=monotonic)
    histories: list = field(default_factory=list)
    queries: dict = field(default_factory=dict)
    stages: dict = field(default_factory=dict)
    hits: dict = field(default_factory=dict)
    active: bool = True

@contextmanager
def round_work(identity, source_id, channel_id, member=None, received_at=None):
    work=RoundWork(identity,source_id,channel_id,member)
    if isinstance(received_at,(int,float)):
        work.stages["initial_source_age_ms"]=round(max(0,time()-received_at)*1000,3)
    token=_WORK.set(work)
    try:
        yield work
    finally:
        work.active=False
        LOGGER.info('chat_latency %s',json.dumps(dict(identity=identity,source_id=source_id,channel_id=channel_id,
            total_ms=round((monotonic()-work.started)*1000),stages_ms=work.stages,cache_hits=work.hits),separators=(',',':')))
        work.histories.clear();work.queries.clear()
        _WORK.reset(token)

def current_work():
    work=_WORK.get()
    return work if work is not None and work.active else None

@contextmanager
def stage(name):
    work=current_work();started=monotonic()
    try:yield
    finally:
        if work:
            work.stages[name]=work.stages.get(name,0)+round((monotonic()-started)*1000,3)

def query_cached(model_id, query, encode):
    work=current_work();key=(model_id,query)
    if work and key in work.queries:
        work.hits['query']=work.hits.get('query',0)+1
        return work.queries[key].copy()
    with stage('query_embedding'):
        value=encode()
    if work and len(work.queries)<32:work.queries[key]=value.copy()
    return value

async def round_history(channel, **kwargs):
    """Reuse raw history only within one caller; consumers still filter/authorize."""
    work=current_work()
    if work:
        guild=getattr(channel,'guild',None) or getattr(work.member,'guild',None)
        if guild is not None and work.member is not None:
            from bot.services.source_visibility import can_use_sources
            if not can_use_sources(guild,{channel.id},destination=channel,member=work.member):
                return
            permissions=getattr(channel,'permissions_for',None)
            if callable(permissions) and any(not getattr(permissions(viewer),'read_message_history',True)
                                             for viewer in (guild.me,work.member)):
                return
    limit=kwargs.get('limit',100)
    before=getattr(kwargs.get('before'),'id',None)
    reusable=(work is not None and isinstance(limit,int) and limit>0 and before is not None
              and not kwargs.get('oldest_first') and not kwargs.get('after') and not kwargs.get('around'))
    if reusable:
        for ident,anchor,records,complete in work.histories:
            if ident==channel.id and anchor>=before:
                selected=[r for r in records if r.id<before]
                if len(selected)>=limit or complete:
                    work.hits['history']=work.hits.get('history',0)+1
                    for record in selected[:limit]:yield record
                    return
    records=[]
    with stage('discord_history'):
        async for record in channel.history(**kwargs):
            records.append(record)
            yield record
    if reusable and len(work.histories)<8:
        work.histories.append((channel.id,before,tuple(records),len(records)<limit))

class LocalInferenceScheduler:
    """One physical CPU slot, bounded priority queue, cancellation-safe handoff."""
    def __init__(self):
        self.busy=False;self.waiters=[];self.sequence=itertools.count()

    def _release(self):
        while self.waiters:
            _,_,future=heapq.heappop(self.waiters)
            if not future.done():
                future.set_result(True)
                return
        self.busy=False

    @asynccontextmanager
    async def slot(self, *, priority=1, wait_seconds=2):
        future=None;acquired=False
        try:
            with stage('local_queue'):
                if not self.busy:
                    self.busy=True;acquired=True
                else:
                    if sum(not f.done() for _,_,f in self.waiters)>=8:
                        raise TimeoutError('Local inference queue full')
                    future=asyncio.get_running_loop().create_future()
                    heapq.heappush(self.waiters,(priority,next(self.sequence),future))
                    await asyncio.wait_for(asyncio.shield(future),wait_seconds)
                    acquired=True
            yield
        finally:
            if acquired:
                self._release()
            elif future is not None:
                handed_off=future.done() and not future.cancelled() and future.exception() is None
                future.cancel()
                self.waiters=[entry for entry in self.waiters if entry[2] is not future]
                heapq.heapify(self.waiters)
                if handed_off:self._release()

_SCHEDULERS=weakref.WeakKeyDictionary()
def local_scheduler():
    loop=asyncio.get_running_loop()
    if loop not in _SCHEDULERS:_SCHEDULERS[loop]=LocalInferenceScheduler()
    return _SCHEDULERS[loop]

async def local_post(client,url, *, priority=1, can_run=None, **kwargs):
    async with local_scheduler().slot(priority=priority,wait_seconds=4 if priority==0 else 2):
        if can_run is not None and not can_run():raise PermissionError('Local source permissions changed')
        with stage('local_inference'):
            return await client.post(url,**kwargs)

async def timed_post(client,url, *, timing_stage='cloud_http', **kwargs):
    work=current_work()
    if work:work.stages.setdefault('first_cloud_start_after_ms',round((monotonic()-work.started)*1000,3))
    with stage(timing_stage):
        return await client.post(url,**kwargs)

async def timed_call(name, func, *args, **kwargs):
    with stage(name):return await func(*args,**kwargs)

async def timed_send(func, *args, **kwargs):
    with stage('discord_send'):result=await func(*args,**kwargs)
    work=current_work()
    if work:work.stages.setdefault('first_delivery_after_ms',round((monotonic()-work.started)*1000,3))
    return result
