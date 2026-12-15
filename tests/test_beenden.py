"""Audit Runde 5, Befund 2: Beenden über FINAL_WRITE, während der Takt weiterläuft.

Bei HA-Stopp wird der Eintrag nicht entladen: _beim_beenden ruft nur
_letzter_versuch, Timer und Event-Listener bleiben aktiv. Ein Takt, der in
dieser Zeit am Lock wartet, läuft weiter, sobald das Zeitlimit greift.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import HomeAssistant

from test_integration import FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)


async def _neu_starten(hass, entry, db):
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_final_write_mit_wartendem_takt_verliert_nichts(hass: HomeAssistant, db: FalscheDB) -> None:
    """Registrierung hängt (db-server antwortet nicht). Ein Takt wartet am Lock.

    Erwartung: Nach dem Beenden steht jede Zeile im Speicher (Puffer oder offen).
    """
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()

    async def haengt(neue):
        await asyncio.sleep(3600)

    with patch.object(db, "entitaeten_registrieren", side_effect=haengt), \
         patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        letzter = hass.async_create_task(s._beim_beenden(None))
        await asyncio.sleep(0.05)            # letzter Versuch hält den Lock
        takt = hass.async_create_task(s._takt(None))   # wie async_track_time_interval
        await letzter
        gespeichert = await s._store.async_load()
        takt.cancel()

    im_speicher = len(gespeichert.get("puffer") or []) + (
        len(gespeichert["offen"]["datensaetze"]) if gespeichert.get("offen") else 0)
    assert im_speicher == 2, f"gesichert: {im_speicher} von 2 Zeilen"


async def test_final_write_danach_geliefert_nicht_doppelt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Letzter Versuch läuft ins Zeitlimit, danach antwortet die DB wieder und der
    weiterlaufende Takt liefert den Puffer. Nach dem Neustart darf nichts doppelt sein.
    """
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)              # sensor.a registriert, Wert 1 geliefert
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()

    original = db.liefern
    zustand = {"modus": "weg"}

    async def gestoert(lief):
        if zustand["modus"] == "weg":
            raise ConnectionError("weg")
        if zustand["modus"] == "langsam":
            await asyncio.sleep(3600)
        return await original(lief)

    with patch.object(db, "liefern", side_effect=gestoert), \
         patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        await _liefern(hass, entry)          # Wert 2 wird offene Lieferung, Senden scheitert
        hass.states.async_set("sensor.a", "3")   # Wert 3 im Puffer
        await hass.async_block_till_done()
        zustand["modus"] = "langsam"
        await s._beim_beenden(None)          # Zeitlimit: offen (2) + Puffer (3) gesichert
        zustand["modus"] = "ok"
        await s._takt(None)                  # Takt läuft weiter, DB antwortet wieder
    await _neu_starten(hass, entry, db)
    await _liefern(hass, entry)
    werte = [w for w, _ in db.werte("sensor.a")]
    assert sorted(werte) == sorted(set(werte)), f"doppelt in der DB: {werte}"


async def test_final_write_takt_ueberschreibt_sicherung(hass: HomeAssistant, db: FalscheDB) -> None:
    """Beim Beenden stehen Nachlieferung N und Puffer P im Speicher. Danach liefert der
    weiterlaufende Takt N und sichert dabei ohne Puffer; P hängt und HA ist beendet.
    Nach dem Neustart muss P trotzdem ankommen.
    """
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    original = db.liefern
    zustand = {"modus": "weg", "n": 0}

    async def gestoert(lief):
        if zustand["modus"] == "weg":
            raise ConnectionError("weg")
        if zustand["modus"] == "langsam":
            await asyncio.sleep(3600)
        if zustand["modus"] == "einer":
            zustand["n"] += 1
            if zustand["n"] > 1:
                await asyncio.sleep(3600)
        return await original(lief)

    with patch.object(db, "liefern", side_effect=gestoert), \
         patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        await _liefern(hass, entry)              # Wert 1 offen, scheitert
        await _neu_starten(hass, entry, db)      # Wert 1 wird Nachlieferung N
        s = entry.runtime_data.schreiber
        assert s.nachliefern
        hass.states.async_set("sensor.a", "2")   # Puffer P (zwei Werte: der
        hass.states.async_set("sensor.a", "3")   # Startbestand rettet nur den letzten)
        await hass.async_block_till_done()
        zustand["modus"] = "langsam"
        await s._beim_beenden(None)              # N + P gesichert
        zustand["modus"] = "einer"
        takt = hass.async_create_task(s._takt(None))  # liefert N, P hängt
        await asyncio.sleep(0.1)
        takt.cancel()                            # HA-Prozess endet
    # Prozessende: kein weiterer Sicherungsversuch
    with patch.object(s, "_letzter_versuch", new=AsyncMock(return_value=None)):   # 0.1.36: echte Coroutine-Attrappe, keine Warnung
        await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    werte = [w for w, _ in db.werte("sensor.a")]
    assert 2.0 in werte, f"Wert 2 verloren: {werte}"


@pytest.mark.parametrize("danach", ["haengt", "ok"])
async def test_final_write_waehrend_takt_den_lock_haelt(hass: HomeAssistant, db: FalscheDB, danach: str) -> None:
    """Rückfrage ChatGPT: Ein Takt hält den Lock und wartet auf die DB, als FINAL_WRITE
    kommt. Nach dem Zeitlimit antwortet die DB; der Takt bestätigt eine Nachlieferung
    und liefert weiter. Nach dem Neustart: nichts verloren, nichts doppelt.
    """
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    original = db.liefern
    freigabe = asyncio.Event()
    zustand = {"modus": "weg"}

    async def gestoert(lief):
        if zustand["modus"] == "weg":
            raise ConnectionError("weg")
        if zustand["modus"] == "warten":
            await freigabe.wait()
            zustand["modus"] = danach            # haengt: nur diese Antwort kommt an; ok: DB wieder da
            return await original(lief)
        if zustand["modus"] == "haengt":
            await asyncio.sleep(3600)
        return await original(lief)

    with patch.object(db, "liefern", side_effect=gestoert), \
         patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        await _liefern(hass, entry)              # Wert 1 offen, scheitert
        await _neu_starten(hass, entry, db)      # Wert 1 wird Nachlieferung N
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.a", "2")   # Puffer P mit zwei Werten
        hass.states.async_set("sensor.a", "3")
        await hass.async_block_till_done()
        zustand["modus"] = "warten"
        s._naechster_versuch = None
        takt = hass.async_create_task(s._takt(None))   # hält den Lock, wartet auf DB
        await asyncio.sleep(0.05)
        assert s._lock.locked()
        await s._beim_beenden(None)              # Zeitlimit, sichert N + P
        freigabe.set()                           # DB antwortet: N bestätigt
        await asyncio.sleep(0.1)
        takt.cancel()                            # HA-Prozess endet
    with patch.object(s, "_letzter_versuch", new=AsyncMock(return_value=None)):   # 0.1.36: echte Coroutine-Attrappe, keine Warnung
        await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    werte = [w for w, _ in db.werte("sensor.a")]
    assert 2.0 in werte, f"Wert 2 verloren: {werte}"
    assert sorted(werte) == sorted(set(werte)), f"doppelt in der DB: {werte}"


async def test_final_write_stoppt_takt_und_listener(hass: HomeAssistant, db: FalscheDB) -> None:
    """Nach FINAL_WRITE laufen weder Timer noch Event-Listener weiter."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await s._beim_beenden(None)
    assert s._timer is None and not s._abmelden
    hass.states.async_set("sensor.nach_dem_beenden", "1")
    await hass.async_block_till_done()
    assert s.puffer == []
