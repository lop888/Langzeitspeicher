"""0.1.41: Nachtest der Prüfung vom 14.12.2026 (qaqueue/test_queue_review116.py), übernommen. Angepasst:
der "neu"-Schreiber ist der aktuelle; die vier echten 0.1.38-Übergänge brauchen den 0.1.38-Code und werden
übersprungen, wenn er fehlt.

Functional writer/queue probes only. Run in the review copy with the HA pytest plugin.

Assertions express desired durability, not the historical defect. FalscheDB never makes
connections; Store is supplied by hass_storage, packages live under tmp_path. An abrupt
restart means new writer, same last saved snapshot + package directory + committed DB.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt
from custom_components.lzs.const import DEFAULT_OPTIONS
from custom_components.lzs.schreiber import Schreiber, Zeile
from test_integration import FalscheDB


def row(value, days=0, eid='sensor.queue', at=None):
    return Zeile((at or dt.utcnow()) - timedelta(days=days), eid, value, None,
                 None, None, 'mittel', None)


def nums(db):
    return [r[2] for r in db.messung]


def qvals(items):
    return [r[2] for item in items for r in item.datensaetze]


def diskq(data):
    return [r[2] for item in (data or {}).get('lieferungen', []) for r in item['datensaetze']]


def diskraw(data):
    return [r[2] for r in (data or {}).get('puffer', [])]


def obs(label, **values):
    print('QA|' + label + '|' + json.dumps(values, sort_keys=True, default=str))


@pytest.fixture
def factory(hass, hass_storage, tmp_path):
    db = FalscheDB()
    writers = []
    def make(entry='qa_writer', cls=Schreiber):
        s = cls(hass, db, dict(DEFAULT_OPTIONS), entry)
        s.warteschlange.ordner = str(tmp_path / entry)
        s._melden = lambda: None
        writers.append(s)
        return s
    yield make
    for s in writers:
        s.abmelden()


async def boot(s, offline=False):
    # No asynchronous background ticks: each transition is explicitly driven below.
    mod = sys.modules[type(s).__module__]
    with patch.object(mod, 'async_at_started', return_value=lambda: None):
        try:
            await s.starten(offline_grund='simulated unavailability' if offline else None)
        finally:
            s.abmelden()
    return s


async def tick(s, n=1):
    for _ in range(n):
        s._naechster_versuch = None
        await s.leeren()


async def seed(s, rows):
    s.puffer = list(rows)
    await s._sichern(True)
    return deepcopy(await s._store.async_load())


def old_runtime():
    # Namespace import of the actual isolated .38 source for an authentic upgrade.
    root = str(Path(__file__).resolve().parents[2]); sys.path.insert(0, root)
    try:
        if importlib.util.find_spec('alt') is None:
            pytest.skip('0.1.38-Code (alt/) nicht vorhanden')
        assert importlib.import_module('alt.custom_components.lzs.const').VERSION == '0.1.38'
        return importlib.import_module('alt.custom_components.lzs.schreiber').Schreiber
    finally:
        sys.path.remove(root)


async def test_historical_rest_same_measurement_once(factory):
    await seed(factory(), [row(17)])
    t = await boot(factory(), offline=True); await tick(t)
    intermediate = await t._store.async_load()
    u = await boot(factory()); await tick(u, 2)
    obs('historical-rest', db=nums(u.db), ids=len(u.db.lieferungen), stale=diskraw(intermediate))
    assert nums(u.db) == [17] and len(u.db.lieferungen) == 1


async def test_historical_empty_reconnect_unblocks_start_and_heartbeat(factory):
    s = await boot(factory(), offline=True)
    s._gestartet = True; s._startbestand_offen = True
    s._lebend_bis = dt.utcnow() - timedelta(minutes=10)
    s.startbestand = AsyncMock(); s.db.lebenszeichen = AsyncMock()
    await tick(s, 3)
    facts = (s.offline, s.schema_stand['status'], s._fehler_in_folge, s._startbestand_offen,
             s.startbestand.await_count, s.db.lebenszeichen.await_count)
    obs('empty-reconnect', after_three_ticks=facts)
    assert facts == (False, 'ok', 0, False, 1, 1)


async def test_historical_dirty_open_is_retried_even_without_new_rows(factory):
    s = factory(); s.puffer = [row(23)]; assert await s._lieferung_bilden()
    ident = s.offen.id; now = dt.utcnow(); s._zuletzt_versiegelt = now - timedelta(minutes=2)
    real = s._store.async_save; attempts = []
    async def save(data):
        attempts.append(deepcopy(data))
        if len(attempts) <= 2:
            raise OSError('temporary test write failure')
        await real(data)
    with patch.object(s._store, 'async_save', side_effect=save):
        for seconds in [0, 5, 61, 122, 183]:
            await s._versiegeln(now + timedelta(seconds=seconds))
    durable = await s._store.async_load() or {}; ids = [x['id'] for x in durable.get('nachliefern', [])]
    obs('dirty-open', attempts=len(attempts), durable=len(ids), in_memory=len(s.nachliefern))
    assert ids == [str(ident)] and len(s.nachliefern) == 1 and len(attempts) == 3


async def test_historical_mixed_raw_recovers_quarantine_after_two_failed_saves(factory):
    s = factory(); s.puffer = [row(31, 9), row(32)]
    real = s._store.async_save; calls = []
    async def save(data):
        calls.append(deepcopy(data))
        if len(calls) <= 2:
            raise OSError('temporary test write failure')
        await real(data)
    with patch.object(s._store, 'async_save', side_effect=save):
        for _ in range(4):
            try:
                await tick(s)
            except OSError:
                pass  # .38 propagates the first Store error; allow subsequent ticks.
    durable = diskq(await s._store.async_load()); t = await boot(factory()); await tick(t)
    obs('mixed-raw-retry', db=nums(t.db), ram_before=qvals(s.quarantaene), persisted=durable,
        recovered=qvals(t.quarantaene), attempts=len(calls))
    assert (nums(t.db), durable, qvals(t.quarantaene)) == ([32], [31], [31])


@pytest.mark.parametrize('mixed', [False, True], ids=['only-stale','mixed'])
async def test_packet_quarantine_must_be_durable_before_deletion(factory, mixed):
    s = factory(); await s.warteschlange.ablegen([row(41, 9)] + ([row(42)] if mixed else []))
    t = await boot(factory())
    with patch.object(t._store, 'async_save', side_effect=OSError('temporary test write failure')):
        try:
            await tick(t)
        except OSError:
            pass
    first_packets = len([f for f in os.listdir(t.warteschlange.ordner) if f.endswith('.json')])   # 0.1.63: die Datei zählt
    await tick(t, 2)  # disk healthy again; ordinary retry, no shutdown save
    durable = diskq(await t._store.async_load()); u = await boot(factory()); await tick(u)
    observed = (nums(u.db), qvals(t.quarantaene), durable, qvals(u.quarantaene), len(u.warteschlange.pakete))
    obs('packet-q-' + str(mixed), after_retry_and_restart=observed, first_packets=first_packets)
    assert first_packets == 1
    assert observed == ([42] if mixed else [], [41], [41], [41], 0)


async def test_initial_offline_packet_write_failure_then_reconnect(factory):
    await seed(factory(), [row(51)])
    t = factory()
    with patch.object(t.warteschlange, 'ablegen', side_effect=OSError('temporary package write failure')):
        await boot(t, offline=True)
    t.puffer.append(row(52)); await tick(t)
    checkpoint = await t._store.async_load(); u = await boot(factory()); await tick(u)
    obs('offline-packet-fallback', values=nums(u.db), stale_checkpoint=diskraw(checkpoint), ids=len(u.db.lieferungen))
    assert nums(u.db) == [51, 52]


async def test_initial_offline_packet_write_failure_with_previous_ack(factory):
    s = factory(); s.puffer = [row(61, eid='sensor.already_registered')]
    assert await s._lieferung_bilden()  # first delivery already sealed/open in the Store
    await seed(s, [row(62, eid='sensor.new')]); t = factory()
    with patch.object(t.warteschlange, 'ablegen', side_effect=OSError('temporary package write failure')):
        await boot(t, offline=True)
    t.db.register_ausfall = True  # previous ID delivers, lookup for 62 briefly fails
    await tick(t)
    left = [z.wert_num for z in t.puffer]; saved = diskraw(await t._store.async_load())
    t.db.register_ausfall = False
    u = await boot(factory()); await tick(u, 2)
    obs('previous-ack-fallback', ram=left, durable=saved, packages=len(u.warteschlange.pakete), db=nums(u.db))
    assert left == [62] and nums(u.db) == [61, 62]


async def test_online_mixed_rest_second_store_write_fails(factory):
    await seed(factory(), [row(71, 9), row(72)])
    t = factory(); real = t._store.async_save; saves = []
    async def save(data):
        saves.append(deepcopy(data))
        if len(saves) == 2:
            raise OSError('second checkpoint could not be written')
        await real(data)
    with patch.object(t._store, 'async_save', side_effect=save):
        try:
            await boot(t)
        except OSError:
            pass  # next writer starts from the successful first checkpoint
    stored = await t._store.async_load(); u = await boot(factory(), offline=True); await tick(u, 2)
    obs('online-mixed-checkpoint', attempts=len(saves), first_keys=sorted(saves[0]),
        persisted_q=diskq(stored), persisted_raw=diskraw(stored), db=nums(u.db), recovered_q=qvals(u.quarantaene))
    assert len(saves) == 2 and (nums(u.db), qvals(u.quarantaene)) == ([72], [71])


async def test_offline_start_can_capture_after_store_rewrite_fails(factory):
    await seed(factory(), [row(76)])
    s = factory(); error = None
    with patch.object(s._store, 'async_save', side_effect=OSError('Store rewrite failed')):
        try:
            await boot(s, offline=True)
        except OSError as exc:
            error = type(exc).__name__
    saved = diskraw(await s._store.async_load()); files = len(s.warteschlange.pakete)
    u = await boot(factory(), offline=True); await tick(u)
    obs('offline-setup-rewrite', first_start_error=error, first_offline=s.offline,
        first_packet_count=files, stale_or_original=saved, eventual_db=nums(u.db))
    assert (error, s.offline, nums(u.db)) == (None, True, [76])


@pytest.mark.parametrize('offline', [False, True], ids=['online-reader','offline-reader'])
@pytest.mark.parametrize('mixed', [False, True], ids=['fresh-only','mixed'])
async def test_same_fixed_package_and_stale_store_on_restart(factory, mixed, offline):
    s = factory(); rows = ([row(81, 9)] if mixed else []) + [row(82)]
    await seed(s, rows)
    # Exact .39 crash image: actual .39 offline writer seals the package, but Store
    # cleanup fails. Use this same writer-produced image for both readers, not a fake UUID.
    new = Schreiber
    sealing = factory(cls=new)
    with patch.object(sealing._store, 'async_save', side_effect=OSError('snapshot not replaced')):
        await boot(sealing, offline=True)   # 0.1.41: Start scheitert nicht mehr, Absturzbild bleibt dasselbe
    assert len(sealing.warteschlange.pakete) == 1
    assert diskraw(await sealing._store.async_load()) == [r.wert_num for r in rows]
    u = await boot(factory(), offline=offline); packets_before = len(u.warteschlange.pakete); await tick(u, 2)
    before = qvals(u.quarantaene); qids = len({q.id for q in u.quarantaene}); durable = diskq(await u._store.async_load())
    initial_db = list(nums(u.db)); retry = await u.quarantaene_wiederholen(auch_alte=True)
    obs('fixed-package-stale-raw-' + str(mixed) + '-' + str(offline), db_before=initial_db,
        packets_before=packets_before, q_before=before, qids=qids,
        durable_q=durable, after_manual_retry=nums(u.db), retry=retry)
    expected_q = [81] if mixed else []
    assert (packets_before, initial_db, before, durable, nums(u.db)) == (1, [82], expected_q, expected_q, [82] + expected_q)


@pytest.mark.parametrize('already_sent', [False, True], ids=['not-yet-sent','already-sent'])
async def test_actual_038_loose_snapshot_upgrade(factory, already_sent):
    cls = old_runtime(); await seed(factory(cls=cls), [row(91)])
    if already_sent:
        old = await boot(factory(cls=cls), offline=True); await tick(old)
        assert nums(old.db) == [91] and diskraw(await old._store.async_load()) == [91]
    u = await boot(factory()); await tick(u, 2)
    obs('upgrade-038-' + str(already_sent), db=nums(u.db), unique_deliveries=len(u.db.lieferungen))
    assert nums(u.db) == [91]


@pytest.mark.parametrize('offline', [False, True], ids=['online-reader','offline-reader'])
async def test_actual_038_unacknowledged_packet_overlaps_loose_store(factory, offline):
    # Authentic .38: old recovery buffer + one new live value sealed under a random
    # ID, old loose recovery buffer still in the last Store, neither row committed.
    cls = old_runtime(); await seed(factory(cls=cls), [row(151)])
    prior = await boot(factory(cls=cls), offline=True); prior.puffer.append(row(152))
    now = dt.utcnow(); prior._zuletzt_versiegelt = now - timedelta(seconds=65)
    await prior._versiegeln(now)
    assert nums(prior.db) == [] and diskraw(await prior._store.async_load()) == [151]
    assert [[z.wert_num for z in p.zeilen] for p in prior.warteschlange.pakete] == [[151, 152]]
    t = await boot(factory(), offline=offline); await tick(t, 3)
    obs('upgrade-038-overlap-' + str(offline), db=nums(t.db), ids=len(t.db.lieferungen),
        pending_packages=len(t.warteschlange.pakete))
    assert sorted(nums(t.db)) == [151, 152] and not t.warteschlange.pakete


@pytest.mark.parametrize('identical', [True, False], ids=['same-content','changed-content'])
async def test_independent_sources_one_shared_db(factory, identical):
    now = dt.utcnow()
    for source, value in [('independent_a', 101), ('independent_b', 101 if identical else 102)]:
        await seed(factory(source), [row(value, at=now)])
        s = await boot(factory(source)); await tick(s)
    obs('independent-' + str(identical), db=nums(s.db), ids=len(s.db.lieferungen))
    assert nums(s.db) == [101, 101 if identical else 102] and len(s.db.lieferungen) == 2


async def test_legacy_open_legacy_package_plus_fresh_rest_are_distinct(factory):
    cls = old_runtime(); s = factory(cls=cls)
    s.puffer = [row(111)]; assert await s._lieferung_bilden(); old_open = s.offen.id
    legacy_packet = await s.warteschlange.ablegen([row(112)])
    await seed(s, [row(113)]); t = await boot(factory(), offline=True); await tick(t, 3)
    u = await boot(factory()); await tick(u)
    obs('mixed-legacy', db=nums(u.db), ids=len(u.db.lieferungen), remained_packages=u.warteschlange.zeilen)
    assert set([old_open, legacy_packet.id]) <= u.db.lieferungen
    assert nums(u.db) == [111, 112, 113] and len(u.db.lieferungen) == 3 and u.warteschlange.zeilen == 0


async def test_repeated_snapshot_preserves_multiplicity_within_one_batch(factory):
    r = row(121); s = factory(); snapshot = await seed(s, [r, r]); t = await boot(factory(), offline=True); await tick(t)
    # Lost cleanup checkpoint: original JSON survived. Two equal source rows in ONE delivery.
    await t._store.async_save(deepcopy(snapshot)); u = await boot(factory()); await tick(u, 2)
    obs('multiplicity', db=nums(u.db), ids=len(u.db.lieferungen))
    assert nums(u.db) == [121, 121] and len(u.db.lieferungen) == 1


async def test_manual_quarantine_retry_resaves_after_store_failure(factory):
    s = factory(); s.puffer = [row(131, 90), row(132, 9)]
    assert await s._lieferung_bilden(); assert sorted(diskq(await s._store.async_load())) == [131, 132]
    with patch.object(s._store, 'async_save', side_effect=OSError('retry checkpoint failed')):
        try:
            await s.quarantaene_wiederholen(auch_alte=True)
        except OSError:
            pass
    await tick(s, 3)  # store healthy, idle automatic ticks
    disk = diskq(await s._store.async_load()); u = await boot(factory()); before = qvals(u.quarantaene)
    again = await u.quarantaene_wiederholen(auch_alte=True)
    obs('manual-save-retry', db=nums(u.db), ram_before_restart=qvals(s.quarantaene), disk=disk,
        restored=before, again=again, final_q=qvals(u.quarantaene))
    assert (nums(u.db), disk, before, qvals(u.quarantaene)) == ([132], [131], [131], [131])


async def test_same_expired_open_not_appended_multiple_times_on_io_retry(factory):
    s = factory(); s.puffer = [row(141)]
    assert await s._lieferung_bilden()
    # Delivery sealed when young; it is already nine days old upon recovery.
    z = s.offen.datensaetze[0]; s.offen.datensaetze = [(z[0]-timedelta(days=9), *z[1:])]
    await s._sichern(True); t = await boot(factory())
    with patch.object(t._store, 'async_save', side_effect=OSError('temporary quarantine write failure')):
        for _ in range(2):
            try:
                await tick(t)
            except OSError:
                pass
    await tick(t, 2)
    before = qvals(t.quarantaene); distinct = len({l.id for l in t.quarantaene}); disk = diskq(await t._store.async_load())
    again = await t.quarantaene_wiederholen(auch_alte=True)
    obs('expired-open-save-retry', ram=before, disk=disk, distinct_ids=distinct, db=nums(t.db), manual=again)
    assert (before, disk, distinct, nums(t.db)) == ([141], [141], 1, [141])
