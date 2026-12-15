"""Functional LZS 0.1.39 logbook invariants. Use run-qapg.ps1; failures are not xfailed.
All SQL goes to a new, checked loopback cluster. No network/transport faults are generated.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
from custom_components.lzs import logbuch as impl
from custom_components.lzs.const import LOGBUCH_MAX_OFFEN as LIMIT
from custom_components.lzs.db import Verbindungsdaten

HOST, PORT, DB, SCHEMA, WRITER = '127.0.0.1', 57493, 'lzs_test_qalog', 'qa_log', 'qa_log_writer'


def observe(case, **values):
    with Path(os.environ['QAPG_EVIDENCE']).open('a',encoding='utf-8') as f:
        f.write(json.dumps(dict(case=case,**values),ensure_ascii=False)+chr(10))


def kwargs(user):
    return dict(host=HOST,port=PORT,database=DB,user=user,ssl=False,command_timeout=12,
                server_settings={'search_path': SCHEMA,'TimeZone':'UTC'})


class LocalStore:
    """File-backed analogue of HA Store; separation of persistence from database commit."""
    def __init__(self, path): self.path=path; self.fail_once=False; self.failed_writes=0
    async def async_load(self): return json.loads(self.path.read_text('utf-8')) if self.path.exists() else None
    async def async_save(self,payload):
        if self.fail_once:
            self.fail_once=False; self.failed_writes+=1; raise OSError('QA transient store write failure')
        new=self.path.with_suffix('.part');new.write_text(json.dumps(payload),'utf-8');new.replace(self.path)


@dataclass
class Lab:
    admin: object
    pool: object
    store: LocalStore

    def book(self,pool=None):
        hass=SimpleNamespace(bus=SimpleNamespace(async_listen=lambda *_:lambda:None),is_running=False)
        # No real HA dispatcher / timers. Replayed store is loaded by the product's starten().
        def skip_bg(coro, name): coro.close(); return None
        hass.async_create_background_task=skip_bg
        lb=impl.Logbuch(hass,Verbindungsdaten(HOST,PORT,DB,WRITER,'',SCHEMA,ssl='aus'),DB,'qa139',lambda:set())
        lb._bereit=True; lb.gesamt=0;lb._melden=lambda:None
        lb._mit_ereignis=True  # 0.1.40: sonst von _verbinden() gesetzt (Spalte aus logbuch_002 vorhanden)
        self.attach(lb,pool);return lb

    def attach(self,lb,pool=None):
        lb._db=SimpleNamespace(pool=self.pool if pool is None else pool,schliessen=AsyncMock())

    async def n(self,eid=None):
        if eid is None: return await self.admin.fetchval('SELECT count(*) FROM index_logbuch')
        return await self.admin.fetchval('SELECT count(*) FROM index_logbuch WHERE entity_id=$1',eid)

    async def stand(self):
        return {r[0]:r[1] for r in await self.admin.fetch('SELECT entity_id,einheit FROM index_stand')}


@pytest.fixture
async def lab(socket_enabled,monkeypatch,tmp_path):
    assert os.environ.get('LZS_PG_HOST')==HOST and os.environ.get('LZS_PG_PORT')==str(PORT)
    qa=Path(os.environ['QAPG_ROOT']).resolve()
    assert qa==Path.cwd().resolve() and qa.name=='qapg' and Path(impl.__file__).resolve().is_relative_to(qa)
    d=Path(os.environ['QAPG_DATA']).resolve()
    assert d.name=='data' and d.parent.name.startswith('lzs0139-qapg-') and (d/'postmaster.pid').is_file()
    con=await asyncpg.connect(**kwargs('postgres'))
    try:
        state=await con.fetchrow("SELECT current_setting('data_directory'),current_setting('listen_addresses'),inet_server_port(),current_database(),current_schema()")
        assert (Path(state[0]).resolve(),*state[1:])==(d,HOST,PORT,DB,SCHEMA)
        await con.execute('TRUNCATE index_logbuch, index_stand RESTART IDENTITY')
        async with asyncpg.create_pool(**kwargs(WRITER),min_size=1,max_size=2) as pool:
            store=LocalStore(tmp_path/'open-logbook.json');monkeypatch.setattr(impl,'Store',lambda *a:store)
            monkeypatch.setattr(impl,'async_track_time_interval',lambda *a:lambda:None)
            monkeypatch.setattr(impl._LOGGER,'level',logging.WARNING)
            yield Lab(con,pool,store)
    finally: await con.close()


class Hook:
    """Forward calls to real asyncpg. Optional one-shot hook just after the real statement."""
    def __init__(self,pool,after=None,match='index_logbuch',before_count=None):
        self.pool=pool;self.after=after;self.match=match;self.before_count=before_count;self.count_reads=0
    @asynccontextmanager
    async def acquire(self):
        async with self.pool.acquire() as con:
            hook=self
            class Proxy:
                transaction=con.transaction
                execute=con.execute
                async def executemany(self,sql,values):
                    result=await con.executemany(sql,values)
                    if hook.after is not None and hook.match in sql:
                        fn,hook.after=hook.after,None; await fn()
                    return result
            yield Proxy()
    async def fetchrow(self,sql):
        assert 'count(*)' in sql;self.count_reads+=1
        if self.before_count:
            fn,self.before_count=self.before_count,None;await fn()
        return await self.pool.fetchrow(sql)


def event(lb,eid):lb.art(eid,'mittel','letzter')
def pending(lb):return [e['entity_id'] for e in lb._offen]
def unit(text): return dict(einheit=text,device_class=None,state_class=None)
def fail_count():
    async def error(): raise TimeoutError('QA only: read count after successful commit')
    return error

def gate():
    entered,release=asyncio.Event(),asyncio.Event()
    async def pause(): entered.set();await asyncio.wait_for(release.wait(),10)
    return pause,entered,release


async def test_count_failure_keeps_only_new_event(lab):
    lb=lab.book()
    async def during_count():event(lb,'sensor.second');raise TimeoutError('QA failing display read')
    hook=Hook(lab.pool,before_count=during_count);lab.attach(lb,hook)
    event(lb,'sensor.first');await lb._schreiben()
    n=await lab.n(); p=pending(lb); saved=[e['entity_id'] for e in (await lab.store.async_load())['offen']]
    await lb._schreiben();await lb._schreiben(); rows=await lab.admin.fetch('SELECT entity_id FROM index_logbuch ORDER BY id')
    ids=[r[0] for r in rows];observe('count_failure_and_new_event',rows_after_count_error=n,pending=p,saved=saved,rows_after_retry=ids,total=lb.gesamt)
    assert (n,p,saved,ids,lb.gesamt,lb.offen)==(1,['sensor.second'],['sensor.second'],['sensor.first','sensor.second'],2,0)


async def test_confirmed_single_event_count_error_empty_retry(lab):
    lb=lab.book(Hook(lab.pool,before_count=fail_count()));event(lb,'sensor.only');await lb._schreiben()
    before=await lab.n();left=lb.offen;lab.attach(lb);await lb._schreiben();after=await lab.n()
    distinct=await lab.admin.fetchval('SELECT count(DISTINCT (zeit,entity_id,art)) FROM index_logbuch')
    observe('count_failure_original_scenario',rows_after_first=before,pending_after_first=left,rows_after_retry=after,pending_after_retry=lb.offen,distinct=distinct)
    assert (before,left,after,lb.offen,distinct)==(1,0,1,0,1)


async def test_count_display_recovers_on_idle_tick(lab):
    lb=lab.book();hook=Hook(lab.pool,before_count=fail_count());lab.attach(lb,hook);event(lb,'sensor.first')
    await lb._schreiben(); after=(await lab.n(),lb.offen,lb.gesamt)
    for _ in range(3):await lb._takt()
    after_idle=(lb.gesamt,hook.count_reads,lb.status,await lab.n());event(lb,'sensor.second');await lb._takt()
    observe('count_idle',initial_after_error=after,after_3_idle_ticks=after_idle,after_new_event=lb.gesamt)
    assert after[:2]==(1,0) and lb.gesamt==2
    assert after_idle[0]==1, 'count stale despite 3 healthy idle ticks; refresh occurs only at next write/reconnect'


@pytest.mark.parametrize('n,k',[(LIMIT-1,1),(LIMIT,1),(LIMIT-2,5)],ids=['just-fits','at-capacity','cross-by-three'])
async def test_arrivals_survive_confirmed_batch(lab,n,k):
    lb=lab.book(); pause,entered,release=gate(); hook=Hook(lab.pool,after=pause);lab.attach(lb,hook)
    for i in range(n):event(lb,f'sensor.base_{i}')
    writer=asyncio.create_task(lb._schreiben())
    try:
        await asyncio.wait_for(entered.wait(),12)
        for i in range(k):event(lb,f'sensor.new_{i}')
    finally:release.set();await writer
    buf=pending(lb); await lb._schreiben();
    news=[r[0] for r in await lab.admin.fetch("SELECT entity_id FROM index_logbuch WHERE left(entity_id,11)='sensor.new_' ORDER BY id")]; rows=await lab.n()
    observe('arrivals',batch=n,arrived=k,pending_after_first_commit=buf,new_rows_after_retry=news,rows=rows,dropped=lb.verworfen)
    assert rows==n+k and len(news)==k and lb.verworfen==0, 'confirmed old events consumed new arrivals that were never in the committed batch'


async def test_inflight_rollback_retains_newest_at_limit(lab):
    lb=lab.book()
    async def roll():event(lb,'sensor.new');raise RuntimeError('QA fail inside transaction')
    lab.attach(lb,Hook(lab.pool,after=roll));
    for i in range(LIMIT):event(lb,f'sensor.base_{i}')
    await lb._schreiben();left=lb.offen;old_after=await lab.n();lab.attach(lb);await lb._schreiben()
    got_old=await lab.n('sensor.base_0');got_new=await lab.n('sensor.new');total=await lab.n()
    observe('rollback_at_limit',after_rollback=old_after,pending=left,oldest=got_old,newest=got_new,dropped=lb.verworfen,rows=total)
    assert (old_after,left,got_old,got_new,total,lb.verworfen)==(0,LIMIT,0,1,LIMIT,1)


async def test_rollback_event_and_stand_retry_atomically(lab):
    lb=lab.book()
    async def fail():raise RuntimeError('QA inner transaction; abort both operations')
    lab.attach(lb,Hook(lab.pool,match='index_stand',after=fail));event(lb,'sensor.rollback');lb._stand_offen={'sensor.rollback':unit('W')}
    await lb._schreiben(); snap=(await lab.n(),await lab.stand(),lb.offen,sorted(lb._stand_offen));lab.attach(lb);await lb._schreiben()
    observe('rollback_atomic',after_error=snap,final_rows=await lab.n(),final_state=await lab.stand())
    assert snap==(0,{},1,['sensor.rollback']) and (await lab.n(),await lab.stand(),lb.offen)==(1,{'sensor.rollback':'W'},0)


async def test_state_update_delete_and_readd_during_flush(lab):
    await lab.admin.execute("INSERT INTO index_stand(entity_id,einheit) VALUES ('sensor.a','W'),('sensor.b','A')")
    lb=lab.book();lb._stand_offen={'sensor.a':unit('kW'),'sensor.b':None};pause,entered,release=gate();lab.attach(lb,Hook(lab.pool,after=pause,match='index_stand'))
    writer=asyncio.create_task(lb._schreiben())
    try:
        await asyncio.wait_for(entered.wait(),12)
        lb._stand_offen.update({'sensor.a':None,'sensor.b':unit('V')})
    finally:release.set();await writer
    first=await lab.stand(); queued=deepcopy(lb._stand_offen);await lb._schreiben();second=await lab.stand()
    observe('state_only_reversal',first_state=first,pending=queued,second_state=second,journal_rows=await lab.n());assert first=={'sensor.a':'kW'} and queued=={'sensor.a':None,'sensor.b':unit('V')} and second=={'sensor.b':'V'} and not lb._stand_offen and await lab.n()==0


async def test_parallel_flush_waits_for_first_count(lab):
    lb=lab.book(); pause,entered,release=gate();lab.attach(lb,Hook(lab.pool,before_count=pause));event(lb,'sensor.first')
    one=asyncio.create_task(lb._schreiben());two=None
    try:
        await asyncio.wait_for(entered.wait(),12);event(lb,'sensor.second');two=asyncio.create_task(lb._schreiben());await asyncio.sleep(0);waiting=not two.done()
    finally:
        release.set();await one
        if two is not None: await two
    observe('parallel_flush',waiting=waiting,rows=await lab.n(),pending=lb.offen,count=lb.gesamt);assert waiting and (await lab.n(),await lab.n('sensor.second'),lb.offen,lb.gesamt)==(2,1,0,2)


async def test_pool_release_after_confirmed_commit(lab):
    # reset is the public asyncpg pool hook, called when returning a connection, outside the committed transaction.
    resets=0
    async def cleanup(con):
        nonlocal resets
        resets+=1
        if resets==1:raise TimeoutError('QA reset after commit')
    async with asyncpg.create_pool(**kwargs(WRITER),min_size=1,max_size=1,reset=cleanup) as failing:
        lb=lab.book(failing);event(lb,'sensor.release');await lb._schreiben()
        before=await lab.n();remain=lb.offen;detached=lb._db is None
    lab.attach(lb);await lb._schreiben();final=await lab.n();distinct=await lab.admin.fetchval('SELECT count(DISTINCT (zeit,entity_id,art,alt,neu,quelle)) FROM index_logbuch')
    observe('release_failure',release_hook_calls=resets,rows_after_first=before,pending_after_first=remain,detached=detached,after_retry=final,distinct_events=distinct)
    assert before==1 and final==distinct==1, 'pool release raised after commit; the already stored occurrence was replayed'


@pytest.mark.parametrize('interruption',['stop_while_counting','save_error','normal_restart'])
async def test_saved_batch_replay(lab,interruption):
    lb=lab.book();event(lb,'sensor.saved');await lb._sichern();marker=(await lab.store.async_load())['offen'][0]['zeit']
    if interruption=='stop_while_counting':
        pause,entered,release=gate();lab.attach(lb,Hook(lab.pool,before_count=pause));worker=asyncio.create_task(lb._schreiben())
        try:
            await asyncio.wait_for(entered.wait(),12); assert await lab.n()==1
        finally:
            worker.cancel();release.set()
            with pytest.raises(asyncio.CancelledError):await worker
    else:
        lab.store.fail_once=interruption=='save_error';await lb._schreiben()
        if lab.store.failed_writes:await lb._takt()
    file_count=len((await lab.store.async_load())['offen']); pre=(await lab.n(),lb.offen); restarted=lab.book();await restarted.starten();after_load=restarted.offen;await restarted._schreiben()
    n=await lab.n();distinct=await lab.admin.fetchval('SELECT count(DISTINCT (zeit,entity_id,art,alt,neu,quelle)) FROM index_logbuch');observe('restart',mode=interruption,original_marker=marker,after_commit=pre,file_pending=file_count,reloaded=after_load,after_replay=n,distinct=distinct,failed_store_writes=lab.store.failed_writes)
    assert pre==(1,0) and n==distinct==1, 'already committed occurrence survives in the previous on-disk snapshot'
