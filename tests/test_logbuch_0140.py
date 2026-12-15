"""0.1.40 (Nachprüfung 14.12.2026): Index-Logbuch – Überlauf während des Schreibens, Fehler bei der
Rückgabe der Verbindung nach dem Commit, Wiederholung aus einer älteren Sicherung, veraltete Gesamtzahl.

Gegen 0.1.39 schlagen alle vier fehl. Die Pool-Attrappe hält sich an ON CONFLICT (ereignis) wie
PostgreSQL mit logbuch_002. Echter PostgreSQL + echter HA-Stopp: siehe tests_extern/.
"""

from __future__ import annotations

import asyncio

from homeassistant.core import HomeAssistant

from custom_components.lzs import logbuch as lbmod
from custom_components.lzs.const import LOGBUCH_MAX_OFFEN
from custom_components.lzs.logbuch import Logbuch

from test_pruefung_0124 import DATEN_LB


class _Pool:
    def __init__(self) -> None:
        self.zeilen: list = []
        self.waehrend = None          # einmal während executemany aufrufen
        self.rueckgabe_fehler = 0     # so oft scheitert die Rückgabe der Verbindung nach dem Commit
        self.zaehl_fehler = 0

    def acquire(self):
        pool = self

        class _Con:
            def transaction(self):
                class _T:
                    async def __aenter__(self_t):
                        self_t.puffer = []
                        pool._t = self_t
                        return self_t

                    async def __aexit__(self_t, typ, *a):
                        if typ is None:
                            pool.zeilen.extend(self_t.puffer)
                        return False
                return _T()

            async def executemany(self, sql, daten):
                if "index_logbuch" in sql:
                    for d in daten:
                        if "ON CONFLICT (ereignis)" in sql and any(len(z) > 7 and z[7] == d[7] for z in pool.zeilen):
                            continue
                        pool._t.puffer.append(d)
                    if pool.waehrend:
                        f, pool.waehrend = pool.waehrend, None
                        f()

            async def execute(self, *a):
                return None

        class _Ctx:
            async def __aenter__(self_c):
                return _Con()

            async def __aexit__(self_c, typ, *a):
                if typ is None and pool.rueckgabe_fehler:
                    pool.rueckgabe_fehler -= 1
                    raise TimeoutError("Rückgabe der Verbindung nach dem Commit")
                return False
        return _Ctx()

    async def fetchrow(self, sql):
        if self.zaehl_fehler:
            self.zaehl_fehler -= 1
            raise ConnectionError("count weg")
        return {"n": len(self.zeilen)}


class _DB:
    def __init__(self, pool) -> None:
        self.pool = pool

    async def schliessen(self):
        return None


def _lb(hass, pool) -> Logbuch:
    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e40", lambda: set())
    lb._db = _DB(pool)
    lb._mit_ereignis = True
    lb._bereit = True
    return lb


async def test_ueberlauf_waehrend_schreiben_verliert_neuen_eintrag_nicht(hass: HomeAssistant) -> None:
    pool = _Pool()
    lb = _lb(hass, pool)
    for i in range(LOGBUCH_MAX_OFFEN):
        lb.art(f"sensor.alt_{i}", "mittel", "letzter")
    pool.waehrend = lambda: lb.art("sensor.neu", "mittel", "letzter")
    await lb._schreiben()
    assert [e["entity_id"] for e in lb._offen] == ["sensor.neu"] and lb.verworfen == 0
    await lb._schreiben()
    assert len(pool.zeilen) == LOGBUCH_MAX_OFFEN + 1 and lb._offen == []


async def test_rueckgabefehler_nach_commit_schreibt_nicht_doppelt(hass: HomeAssistant) -> None:
    pool = _Pool()
    pool.rueckgabe_fehler = 1
    lb = _lb(hass, pool)
    lb.art("sensor.a", "mittel", "letzter")
    await lb._schreiben()
    assert lb._offen == [] and len(pool.zeilen) == 1
    lb._db = _DB(pool)
    lb.art("sensor.b", "mittel", "letzter")
    await lb._schreiben()
    assert [z[1] for z in pool.zeilen] == ["sensor.a", "sensor.b"]


async def test_wiederholung_aus_alter_sicherung_ist_doppelsicher(hass: HomeAssistant, hass_storage) -> None:
    pool = _Pool()
    lb = _lb(hass, pool)
    lb.art("sensor.a", "mittel", "letzter")
    await lb._sichern()                       # Sicherung mit offenem Eintrag
    alt = dict(hass_storage[f"lzs_e40_logbuch"])
    await lb._schreiben()                     # in der DB, danach "Absturz" vor neuer Sicherung:
    hass_storage[f"lzs_e40_logbuch"] = alt    # alte Datei liegt noch da
    neu = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e40", lambda: set())
    gespeichert = await neu._store.async_load()
    neu._offen = [lbmod._mit_id(e) for e in gespeichert["offen"]]
    neu._db = _DB(pool)
    neu._mit_ereignis = True
    await neu._schreiben()
    assert len(pool.zeilen) == 1 and neu._offen == []


async def test_alte_sicherung_ohne_id_bekommt_feste_id() -> None:
    e = {"zeit": "2026-12-14T10:00:00+00:00", "entity_id": "sensor.a", "art": "neu", "alt": None, "neu": "W", "notiz": None}
    assert lbmod._mit_id(dict(e))["id"] == lbmod._mit_id(dict(e))["id"]


async def test_gesamtzahl_nach_zaehlfehler_im_leerlauf_erneuert(hass: HomeAssistant) -> None:
    pool = _Pool()
    pool.zaehl_fehler = 1
    lb = _lb(hass, pool)
    lb.art("sensor.a", "mittel", "letzter")
    await lb._schreiben()
    assert lb.gesamt_veraltet
    lb._naechster_versuch = None
    await lb._takt()
    assert lb.gesamt == 1 and not lb.gesamt_veraltet
