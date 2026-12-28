"""Der Start selbst wird gestört: Der db-server bleibt mitten im Einrichten stehen, oder Home Assistant bricht das Einrichten
ab (Prüfung 25.12.2026, 0.1.63).

Home Assistant gibt allen Integrationen zusammen 300 s zum Einrichten und bricht dann alles ab, was noch läuft. Bleibt der
db-server genau beim Start stehen (Verbindung steht, es kommt keine Antwort mehr), muss lzs deutlich früher aufgeben und
ohne ihn weitermachen – sonst zeichnet es bis zum nächsten Neustart nichts auf. Wird das Einrichten doch abgebrochen, darf
nichts davon weiterlaufen: Ein Schreiber, der angemeldet bliebe, schriebe nach dem nächsten Laden neben dem neuen her.

Alle Zeitgrenzen sind durch ZEITRAFFER geteilt, die Uhr läuft echt.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=5432 python3 -m pytest tests_extern/e2e/test_e2e_start_stoerung.py -q -p no:logging
"""
from __future__ import annotations

import asyncio
import os
import time

import asyncpg
from asyncpg.connection import Connection
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED

import custom_components.lzs as lzs_modul
from custom_components.lzs import db as db_modul, logbuch as logbuch_modul, schreiber as schreiber_modul
from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

import e2e_hilfe as h
from proxy import Proxy

DBN, SCH = os.environ.get("E2E_DB", "lzs_test_e2e_start"), os.environ.get("E2E_SCHEMA", "lzs_e2est")
LOGDB = DBN + "_log"
ZEITRAFFER = 20
AUFRUFE = int(os.environ.get("START_AUFRUFE", "45"))

pytestmark = [
    pytest.mark.skipif(not os.environ.get("LZS_PG_HOST"), reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]


class Ausloeser:
    """Zählt die Aufrufe an die Datenbank und ruft beim n-ten `tun` auf."""

    def __init__(self, mp) -> None:
        self.n, self.ziel, self.tun, self.getroffen, self.an = 0, None, None, "", False
        for name in ("execute", "_execute", "_executemany", "_copy_in"):
            mp.setattr(Connection, name, self._huelle(getattr(Connection, name), name))
        echt_neu = asyncpg.pool.Pool._get_new_connection

        async def neu(pool):
            if self.an:
                await self._zaehlen("Verbindungsaufbau")
            return await echt_neu(pool)
        mp.setattr(asyncpg.pool.Pool, "_get_new_connection", neu)

    def _huelle(self, echt, name):
        async def ruf(con, *a, **k):
            if self.an and not (name == "execute" and len(a) > 1):
                await self._zaehlen(f"{name} {str(a[0])[:60]!r}")
            return await echt(con, *a, **k)
        return ruf

    async def _zaehlen(self, was: str) -> None:
        self.n += 1
        if self.n - 1 == self.ziel:
            self.getroffen = was
            r = self.tun()
            if r is not None:
                await r


@pytest.fixture(scope="module")
def datenbank():
    h.psql("postgres", f"DROP DATABASE IF EXISTS {LOGDB} WITH (FORCE);")
    h.schema_neu(DBN, SCH)
    h.psql(DBN, datei=h.SQL / "842_fehler_ausnahmen.sql", schema=SCH)
    h.psql(DBN, datei=h.SQL / "843_fehler_ausnahmen_ha.sql", schema=SCH)
    h.psql(DBN, datei=h.SQL / "880_notfall_api.sql", schema=SCH)
    h.psql("postgres", f"CREATE DATABASE {LOGDB};")
    for n in ("logbuch_001_einrichten", "logbuch_002_ereignis_id"):
        h.psql(LOGDB, datei=h.SQL / f"{n}.sql", schema=SCH, nutzer=f"{SCH}_writer")
    yield
    h.psql("postgres", f"DROP DATABASE IF EXISTS {DBN} WITH (FORCE);")
    h.psql("postgres", f"DROP DATABASE IF EXISTS {LOGDB} WITH (FORCE);")


@pytest.fixture
async def netz():
    p = Proxy(h.HOST, h.PORT)
    await p.start()
    yield p
    await p.oeffnen()
    await p.stop()


@pytest.fixture
def raffer(monkeypatch):
    echt = asyncpg.create_pool
    grenzen = {}

    async def pool(*a, **k):
        for n in ("timeout", "command_timeout"):
            grenzen[n] = k[n]
            k[n] = k[n] / ZEITRAFFER
        return await echt(*a, **k)
    monkeypatch.setattr(db_modul.asyncpg, "create_pool", pool)
    monkeypatch.setattr(db_modul, "DB_ZEITLIMIT_S", db_modul.DB_ZEITLIMIT_S / ZEITRAFFER)
    for n in ("START_ZEITLIMIT_S", "START_ZUSTAND_S"):
        monkeypatch.setattr(lzs_modul, n, getattr(lzs_modul, n) / ZEITRAFFER)
    return grenzen


def _eintrag(hass, port: int, nr: str) -> MockConfigEntry:
    e = MockConfigEntry(domain=DOMAIN, unique_id=f"start_{nr}", data={**h.daten(DBN, SCH), "host": "127.0.0.1", "port": port},
                        options={**DEFAULT_OPTIONS, "startsperre": 0, "fehler_entitaeten": True, "logbuch_aktiv": True,
                                 "logbuch_db": LOGDB})
    e.add_to_hass(hass)
    return e


def _hoerer(hass) -> int:
    return hass.bus.async_listeners().get(EVENT_STATE_CHANGED, 0)


async def _zeilen(eid: str) -> list:
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        return [r[0] for r in await con.fetch(
            f"SELECT wert_num FROM {SCH}.messung m JOIN {SCH}.entitaet e ON e.id = m.entitaet_id WHERE entity_id = $1 ORDER BY zeit", eid)]
    finally:
        await con.close()


async def _verbindungen() -> int:
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database="postgres")
    try:
        return await con.fetchval("SELECT count(*) FROM pg_stat_activity WHERE usename = $1", f"{SCH}_writer")
    finally:
        await con.close()


async def _bis(frage, s: float = 20.0) -> bool:
    ende = time.monotonic() + s
    while time.monotonic() < ende:
        r = frage()
        if asyncio.iscoroutine(r):
            r = await r
        if r:
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.parametrize("ziel", range(AUFRUFE))
async def test_db_server_bleibt_beim_start_stehen(hass, monkeypatch, datenbank, netz, raffer, ziel) -> None:
    h.stoerungen_dulden(hass)
    a = Ausloeser(monkeypatch)
    e = _eintrag(hass, netz.port, f"h{ziel}")
    eid = f"sensor.start_h{ziel}"
    hass.states.async_set(eid, "1", {"unit_of_measurement": "W"})
    a.ziel, a.tun, a.an = ziel, lambda: netz.stoeren("haengen"), True
    t0 = time.monotonic()
    assert await hass.config_entries.async_setup(e.entry_id)
    dauer = time.monotonic() - t0
    h.ergebnis(f"haengt an Aufruf {ziel}: Einrichten {dauer * ZEITRAFFER:5.0f} s, offline {e.runtime_data.schreiber.offline} ({a.getroffen or 'nicht erreicht'})")
    assert e.state is ConfigEntryState.LOADED
    a.an = False
    hass.states.async_set(eid, "2", {"unit_of_measurement": "W"})       # noch während der db-server steht
    await asyncio.sleep(0.2)
    await netz.oeffnen()
    s = e.runtime_data.schreiber

    async def geliefert():
        s._naechster_versuch = None
        await s.leeren()
        return await _zeilen(eid) == [1.0, 2.0]
    assert await _bis(geliefert), (await _zeilen(eid), s.offline, s.stats.get("letzter_fehler"))
    assert await hass.config_entries.async_unload(e.entry_id)
    assert await _bis(lambda: _null(_verbindungen())), "Verbindungen bleiben offen"
    assert dauer * ZEITRAFFER < 60, f"Einrichten dauerte {dauer * ZEITRAFFER:.0f} s"


async def _null(c) -> bool:
    return await c == 0


@pytest.mark.parametrize("ziel", range(AUFRUFE))
async def test_einrichten_wird_abgebrochen(hass, monkeypatch, datenbank, netz, raffer, ziel) -> None:
    """Wie Home Assistant nach 300 s: Der Task wird abgebrochen, während lzs auf die Datenbank wartet."""
    h.stoerungen_dulden(hass)
    a = Ausloeser(monkeypatch)
    e = _eintrag(hass, netz.port, f"a{ziel}")
    eid = f"sensor.start_a{ziel}"
    hass.states.async_set(eid, "1", {"unit_of_measurement": "W"})
    vorher = _hoerer(hass)
    task = None

    def abbrechen():
        if not task.done():
            task.cancel()
    a.ziel, a.tun, a.an = ziel, abbrechen, True
    task = hass.async_create_task(hass.config_entries.async_setup(e.entry_id), eager_start=False)
    try:
        await task
    except asyncio.CancelledError:
        pass
    a.an = False
    h.ergebnis(f"abgebrochen an Aufruf {ziel}: {e.state} ({a.getroffen or 'nicht erreicht'})")
    if e.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(e.entry_id)
    assert _hoerer(hass) == vorher, "der Schreiber hört nach dem Abbruch weiter mit"
    assert await _bis(lambda: _null(_verbindungen()), 5), "Verbindungen bleiben offen"
    # danach lässt sich der Eintrag ganz normal laden, und jeder Wert kommt genau einmal
    assert await hass.config_entries.async_reload(e.entry_id)
    hass.states.async_set(eid, "2", {"unit_of_measurement": "W"})

    async def geliefert():
        await e.runtime_data.schreiber.leeren()
        return await _zeilen(eid) == [1.0, 2.0]
    assert await _bis(geliefert), await _zeilen(eid)
    assert await hass.config_entries.async_unload(e.entry_id)


@pytest.mark.parametrize("ziel", range(int(os.environ.get("ENDE_AUFRUFE", "24"))))
async def test_db_server_bleibt_beim_beenden_stehen(hass, monkeypatch, datenbank, netz, raffer, ziel) -> None:
    """Entladen (Neu laden, HA beenden): Der db-server antwortet mitten im letzten Lieferversuch nicht mehr."""
    h.stoerungen_dulden(hass)
    for modul, n in ((schreiber_modul, "LETZTER_VERSUCH_SEKUNDEN"), (db_modul, "SCHLIESSEN_S"), (logbuch_modul, "ABSCHLUSS_S")):
        monkeypatch.setattr(modul, n, getattr(modul, n) / ZEITRAFFER)
    a = Ausloeser(monkeypatch)
    e = _eintrag(hass, netz.port, f"e{ziel}")
    eid = f"sensor.start_e{ziel}"
    assert await hass.config_entries.async_setup(e.entry_id)
    s = e.runtime_data.schreiber
    hass.states.async_set(eid, "1", {"unit_of_measurement": "W"})
    await s.leeren()
    hass.states.async_set(eid, "2", {"unit_of_measurement": "W"})
    hass.states.async_set(eid + "_neu", "7", {"unit_of_measurement": "W"})
    a.ziel, a.tun, a.an = ziel, lambda: netz.stoeren("haengen"), True
    t0 = time.monotonic()
    assert await hass.config_entries.async_unload(e.entry_id)
    dauer = time.monotonic() - t0
    a.an = False
    h.ergebnis(f"haengt beim Beenden an Aufruf {ziel}: {dauer * ZEITRAFFER:5.0f} s ({a.getroffen or 'nicht erreicht'})")
    await netz.oeffnen()
    assert await _bis(lambda: _null(_verbindungen())), "Verbindungen bleiben offen"
    assert await hass.config_entries.async_setup(e.entry_id)

    async def geliefert():
        await e.runtime_data.schreiber.leeren()
        return await _zeilen(eid) == [1.0, 2.0] and await _zeilen(eid + "_neu") == [7.0]
    assert await _bis(geliefert), (await _zeilen(eid), await _zeilen(eid + "_neu"))
    assert await hass.config_entries.async_unload(e.entry_id)
    assert dauer * ZEITRAFFER < 50, f"Beenden dauerte {dauer * ZEITRAFFER:.0f} s"
