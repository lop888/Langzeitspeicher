"""0.1.63: Der db-server nimmt Verbindungen an, antwortet aber nicht mehr (eingefroren, Netz weg ohne Abbau der Verbindung).

Ein Aufruf hängt dann – und lässt sich auch nicht sofort abbrechen: asyncpg wartet dabei noch einmal bis zu einer Minute.
Vorher dauerte das Einrichten so bis zu drei Minuten, und beim Beenden von Home Assistant blieb keine Zeit mehr zum Sichern.
Dieselben Fälle mit echter Datenbank: tests_extern/e2e/test_e2e_start_stoerung.py.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant

import custom_components.lzs as lzs_modul
from custom_components.lzs import logbuch as logbuch_modul, schreiber as schreiber_modul
from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import hoechstens, loslassen

from test_integration import DATEN, FalscheDB
from test_integration import db  # noqa: F401  (Fixture)

ZAEH = 1.5        # so lange lässt sich ein hängender Aufruf nicht abbrechen (echt: bis zu 60 s)


class Schweigen:
    """Hängende Aufrufe, die auch den Abbruch erst nach ZAEH Sekunden annehmen – wie asyncpg."""

    def __init__(self) -> None:
        self.frei = asyncio.Event()
        self.aufrufe: list[str] = []

    def haengt(self, name: str, echt=None):
        async def ruf(*a, **k):
            self.aufrufe.append(name)
            try:
                await self.frei.wait()
            except asyncio.CancelledError:
                try:
                    await asyncio.wait_for(self.frei.wait(), ZAEH)
                except TimeoutError:
                    pass
                raise
            return await echt(*a, **k) if echt is not None else None
        return ruf


@pytest.fixture
async def schweigen():
    s = Schweigen()
    yield s
    s.frei.set()
    await asyncio.sleep(0.02)


def _eintrag(hass: HomeAssistant, **opt) -> MockConfigEntry:
    e = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0, **opt})
    e.add_to_hass(hass)
    return e


def _hoerer(hass: HomeAssistant) -> int:
    return hass.bus.async_listeners().get(EVENT_STATE_CHANGED, 0)


@pytest.mark.parametrize("stelle", ["verbinden", "schema_pruefen", "register_laden", "art_fest_laden", "alias_laden"])
async def test_einrichten_gibt_auf_und_puffert(hass: HomeAssistant, db: FalscheDB, schweigen, monkeypatch, stelle) -> None:
    monkeypatch.setattr(lzs_modul, "START_ZEITLIMIT_S", 0.2)
    zweite = FalscheDB()                      # nach dem Aufgeben wird mit einer neuen Verbindung weitergemacht
    monkeypatch.setattr(db, stelle, schweigen.haengt(stelle))
    vorher = _hoerer(hass)
    e = _eintrag(hass)
    t0 = time.monotonic()
    with patch("custom_components.lzs.Datenbank", side_effect=[db, zweite]):
        assert await hass.config_entries.async_setup(e.entry_id)
    assert time.monotonic() - t0 < 1.0 and schweigen.aufrufe == [stelle]
    s = e.runtime_data.schreiber
    assert e.state is ConfigEntryState.LOADED and s.offline and s.db is zweite and e.runtime_data.db is zweite
    assert "antwortet nicht" in s.stats["letzter_fehler"]
    assert _hoerer(hass) == vorher + 1        # nur der neue Schreiber hört mit
    hass.states.async_set("sensor.a", "5")
    await hass.async_block_till_done()
    schweigen.frei.set()                      # der alte Versuch endet, ohne etwas anzurichten
    await asyncio.sleep(0.05)
    s._naechster_versuch = None
    await s.leeren()
    await s.leeren()
    assert zweite.werte("sensor.a") == [(5.0, None)] and db.messung == []
    assert _hoerer(hass) == vorher + 1


async def test_anzeigewerte_halten_das_einrichten_nicht_auf(hass: HomeAssistant, db: FalscheDB, schweigen, monkeypatch) -> None:
    monkeypatch.setattr(lzs_modul, "START_ZUSTAND_S", 0.1)
    monkeypatch.setattr(db, "zustand", schweigen.haengt("zustand"), raising=False)
    e = _eintrag(hass)
    t0 = time.monotonic()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(e.entry_id)
    assert time.monotonic() - t0 < 1.0 and schweigen.aufrufe and not e.runtime_data.schreiber.offline
    hass.states.async_set("sensor.a", "5")
    await hass.async_block_till_done()
    await e.runtime_data.schreiber.leeren()
    assert db.werte("sensor.a") == [(5.0, None)]


@pytest.mark.parametrize("stelle", ["verbinden", "schema_pruefen", "register_laden", "alias_laden", "zustand", "plattform"])
async def test_abgebrochenes_einrichten_hinterlaesst_nichts(hass: HomeAssistant, db: FalscheDB, monkeypatch, stelle) -> None:
    """Home Assistant bricht das Einrichten nach 300 s ab. Vorher hörte der Schreiber danach weiter mit und schrieb nach dem
    nächsten Laden neben dem neuen her."""
    geschlossen = []

    async def schliessen():
        geschlossen.append(1)
    monkeypatch.setattr(db, "schliessen", schliessen)
    hier = asyncio.Event()

    async def bleibt(*a, **k):
        hier.set()
        await asyncio.sleep(3600)
    if stelle == "plattform":
        ziel = patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=bleibt)
    else:
        ziel = patch.object(db, stelle, side_effect=bleibt, create=True)
    vorher = _hoerer(hass)
    e = _eintrag(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        with ziel:
            task = asyncio.create_task(hass.config_entries.async_setup(e.entry_id))
            await asyncio.wait_for(hier.wait(), 5)
            if stelle == "plattform":
                hass.states.async_set("sensor.a", "1")            # schon gehört, darf nicht verloren gehen
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)
        assert e.state is ConfigEntryState.SETUP_ERROR and _hoerer(hass) == vorher and geschlossen
        assert await hass.config_entries.async_reload(e.entry_id)     # danach geht es ganz normal
        await hass.async_block_till_done()
    assert _hoerer(hass) == vorher + 1
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await e.runtime_data.schreiber.leeren()
    assert db.werte("sensor.a") == ([(1.0, None), (2.0, None)] if stelle == "plattform" else [(2.0, None)])


@pytest.mark.parametrize("weg", ["entladen", "ha_ende"])
@pytest.mark.parametrize("stelle", ["liefern", "entitaeten_registrieren"])
async def test_beenden_sichert_trotzdem_sofort(hass: HomeAssistant, db: FalscheDB, schweigen, hass_storage, monkeypatch, weg, stelle) -> None:
    monkeypatch.setattr(schreiber_modul, "LETZTER_VERSUCH_SEKUNDEN", 0.2)
    e = _eintrag(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(e.entry_id)
        await hass.async_block_till_done()
    for i in range(3):
        hass.states.async_set("sensor.a", str(i))
    await hass.async_block_till_done()
    echt = getattr(db, stelle)
    monkeypatch.setattr(db, stelle, schweigen.haengt(stelle, echt))
    t0 = time.monotonic()
    if weg == "entladen":
        assert await hass.config_entries.async_unload(e.entry_id)
    else:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
    assert time.monotonic() - t0 < 1.2 and schweigen.aufrufe == [stelle]
    gesichert = hass_storage[f"{DOMAIN}_{e.entry_id}_quarantaene"]["data"]
    n = len(gesichert["puffer"]) + (len(gesichert["offen"]["datensaetze"]) if gesichert["offen"] else 0)
    assert n == 3
    monkeypatch.setattr(db, stelle, echt)
    if weg == "entladen":                      # kommt nach dem nächsten Laden genau einmal
        with patch("custom_components.lzs.Datenbank", return_value=db):
            assert await hass.config_entries.async_setup(e.entry_id)
            await hass.async_block_till_done()
        await e.runtime_data.schreiber.leeren()
        assert db.werte("sensor.a") == [(0.0, None), (1.0, None), (2.0, None)]


async def test_logbuch_beenden_wartet_nicht(hass: HomeAssistant, schweigen, hass_storage, monkeypatch) -> None:
    from test_logbuch_ablauf_0163 import LogDB, Server
    server = Server()
    monkeypatch.setattr(LogDB, "server", server, raising=False)
    monkeypatch.setattr(logbuch_modul, "Datenbank", LogDB)
    monkeypatch.setattr(logbuch_modul, "ABSCHLUSS_S", 0.2)
    from test_pruefung_0124 import DATEN_LB
    lb = logbuch_modul.Logbuch(hass, DATEN_LB, "lzs_logbuch", "e1", dict)
    await lb.starten()
    await lb._start_task
    lb.art("sensor.a", "mittel", "letzter")
    monkeypatch.setattr(lb._db.pool, "fetchrow", schweigen.haengt("zaehlen"))
    t0 = time.monotonic()
    await lb.stoppen()
    assert time.monotonic() - t0 < 1.0 and server.verbindungen == 0 and len(server.log) == 1
    assert hass_storage[f"{DOMAIN}_e1_logbuch"]["data"]["offen"] == []


async def test_hoechstens() -> None:
    async def gut():
        return 7

    async def schlecht():
        raise ValueError("x")
    assert await hoechstens(asyncio.create_task(gut()), 1) == 7
    with pytest.raises(ValueError, match="x"):
        await hoechstens(asyncio.create_task(schlecht()), 1)
    s = Schweigen()
    t = asyncio.create_task(s.haengt("a")())
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="nach 0.1 s aufgegeben"):
        await hoechstens(t, 0.1)
    assert time.monotonic() - t0 < 0.5 and not t.done() and t.cancelling()
    aussen = asyncio.create_task(hoechstens(t2 := asyncio.create_task(s.haengt("b")()), 60))      # von außen abgebrochen
    await asyncio.sleep(0.01)
    aussen.cancel()
    with pytest.raises(asyncio.CancelledError):
        await aussen
    assert t2.cancelling()
    loslassen(t2)
    s.frei.set()
    await asyncio.wait({t, t2}, timeout=1)
    assert t.done() and t2.done()
    loslassen(t)                               # schon fertig: nichts zu tun
