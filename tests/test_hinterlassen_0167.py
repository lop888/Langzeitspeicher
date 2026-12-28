"""0.1.67: Eintrag gelöscht, während Werte warten – und Einstellungen, die während des Ladens gespeichert werden."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import os
from unittest.mock import patch

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs import hinterlassen
from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from test_integration import DATEN, FalscheDB, _einrichten, _liefern

ZIEL = "db:5432/homeassistant/lzs"


async def _im_ausfall_geloescht(hass, db, pakete=2, je=10):
    """Eintrag mit Werten in Paketdateien und im Puffer löschen. Rückgabe: Eintrag und die wartenden Werte."""
    e = await _einrichten(hass, db)
    s = e.runtime_data.schreiber
    hass.states.async_set("sensor.a", "0")
    await hass.async_block_till_done()
    await _liefern(hass, e)
    db.ausfall = True
    n = 0
    for _ in range(pakete):
        for _ in range(je):
            n += 1
            hass.states.async_set("sensor.a", str(n))
        await hass.async_block_till_done()
        await _liefern(hass, e)
        s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=125)
        s._versiegeln_pause_bis = None
        await s._versiegeln(dt_util.utcnow())
    for _ in range(je):
        n += 1
        hass.states.async_set("sensor.a", str(n))
    await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_remove(e.entry_id)
        await hass.async_block_till_done()
    return e, [float(i) for i in range(n + 1)]


def _reste(hass, hass_storage, eid):
    ordner = hass.config.path(".storage", f"{DOMAIN}_{eid}_warteschlange")
    return [k for k in hass_storage if eid in k], os.listdir(ordner) if os.path.isdir(ordner) else []


def _eintrag(hass, ziel=ZIEL, **optionen):
    e = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0, **optionen}, unique_id=ziel)
    e.add_to_hass(hass)
    return e


async def test_neu_angelegt_liefert_alles_nach(hass, hass_storage) -> None:
    db = FalscheDB()
    alt, soll = await _im_ausfall_geloescht(hass, db)
    stores, dateien = _reste(hass, hass_storage, alt.entry_id)
    assert stores and dateien         # das erste Paket war schon unterwegs und steht als Nachlieferung in der Sicherung
    meldung = persistent_notification._async_get_or_create_notifications(hass)[f"{DOMAIN}_hinterlassen_{alt.entry_id}"]
    assert "30 Werte" in meldung["message"]
    db.ausfall = False
    neu = await _einrichten(hass, db)
    for _ in range(4):
        await _liefern(hass, neu)
    werte = [w for w, _ in db.werte("sensor.a")]
    assert sorted(werte[:len(soll)]) == soll and set(werte[len(soll):]) <= {soll[-1]}     # der Startbestand darf den letzten noch einmal nennen
    assert _reste(hass, hass_storage, alt.entry_id) == ([], []) and hinterlassen.VERZEICHNIS not in hass_storage
    assert not persistent_notification._async_get_or_create_notifications(hass)


async def test_db_noch_weg_beim_neuanlegen(hass) -> None:
    """Auch ein Start ohne db-server übernimmt, und noch einmal löschen verliert nichts."""
    db = FalscheDB()
    _, soll = await _im_ausfall_geloescht(hass, db)
    with patch.object(db, "verbinden", side_effect=OSError("weg")):
        zwei = await _einrichten(hass, db)
        assert zwei.runtime_data.schreiber.offline
        with patch("custom_components.lzs.Datenbank", return_value=db):
            await hass.config_entries.async_remove(zwei.entry_id)
    db.ausfall = False
    drei = await _einrichten(hass, db)
    for _ in range(4):
        await _liefern(hass, drei)
    werte = [w for w, _ in db.werte("sensor.a")]
    assert set(werte) == set(soll) and len(werte) <= len(soll) + 2


async def test_andere_datenbank_bekommt_nichts(hass, hass_storage) -> None:
    db = FalscheDB()
    alt, _ = await _im_ausfall_geloescht(hass, db)
    vorher = _reste(hass, hass_storage, alt.entry_id)
    andere = FalscheDB()
    e = _eintrag(hass, "db2:5432/homeassistant/lzs")
    with patch("custom_components.lzs.Datenbank", return_value=andere):
        assert await hass.config_entries.async_setup(e.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, e)
    assert len(andere.werte("sensor.a")) == 1 and _reste(hass, hass_storage, alt.entry_id) == vorher
    assert alt.entry_id in hass_storage[hinterlassen.VERZEICHNIS]["data"]


async def test_abbruch_beim_uebernehmen_geht_spaeter_weiter(hass, hass_storage) -> None:
    db = FalscheDB()
    alt, soll = await _im_ausfall_geloescht(hass, db, pakete=3)
    echt, rufe = os.replace, []

    def einmal(von, nach):
        if alt.entry_id in str(von) and str(von).endswith(".json"):
            rufe.append(von)
            if len(rufe) == 2:
                raise OSError("Platte klemmt")
        return echt(von, nach)

    db.ausfall = False
    with patch("custom_components.lzs.hinterlassen.os.replace", side_effect=einmal):
        neu = await _einrichten(hass, db)
    assert neu.state is ConfigEntryState.LOADED and len(_reste(hass, hass_storage, alt.entry_id)[1]) == 1
    for _ in range(2):
        await _liefern(hass, neu)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_reload(neu.entry_id)
        await hass.async_block_till_done()
    for _ in range(4):
        await _liefern(hass, neu)
    assert set(w for w, _ in db.werte("sensor.a")) == set(soll)
    assert _reste(hass, hass_storage, alt.entry_id) == ([], [])


async def test_eigene_sicherung_wird_nie_ueberschrieben(hass, hass_storage) -> None:
    db = FalscheDB()
    alt, _ = await _im_ausfall_geloescht(hass, db, pakete=0)
    e = _eintrag(hass)
    schluessel = f"{DOMAIN}_{e.entry_id}_quarantaene"
    hass_storage[schluessel] = {"version": 1, "minor_version": 1, "key": schluessel, "data": {"lieferungen": [], "nachliefern": [], "ziel": "eigen"}}
    await hinterlassen.uebernehmen(hass, e)
    assert hass_storage[schluessel]["data"]["ziel"] == "eigen" and f"{DOMAIN}_{alt.entry_id}_quarantaene" in hass_storage
    assert alt.entry_id in hass_storage[hinterlassen.VERZEICHNIS]["data"]


@pytest.mark.parametrize("kaputt", [[1, 2], "x", {"puffer": 7, "lieferungen": ["x"], "pakete": {"a": 1}, "offen": 3}])
async def test_unlesbares_bleibt_beim_loeschen(hass, hass_storage, kaputt) -> None:
    """Was lzs nicht versteht, löscht es nicht. Und das Löschen des Eintrags gelingt trotzdem."""
    e = await _einrichten(hass, FalscheDB())
    assert await hass.config_entries.async_unload(e.entry_id)
    schluessel = f"{DOMAIN}_{e.entry_id}_quarantaene"
    hass_storage[schluessel]["data"] = kaputt
    await hass.config_entries.async_remove(e.entry_id)
    assert schluessel in hass_storage and not hass.config_entries.async_entries(DOMAIN)


async def test_platte_streikt_beim_loeschen(hass) -> None:
    e = await _einrichten(hass, FalscheDB())
    with patch("custom_components.lzs.hinterlassen._pakete_zaehlen", side_effect=OSError("Platte weg")):
        await hass.config_entries.async_remove(e.entry_id)
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.parametrize("offline", [False, True])
async def test_einstellung_waehrend_des_startens(hass, offline) -> None:
    """Der db-server antwortet erst spät (oder gar nicht), und der Nutzer schließt inzwischen einen Sensor aus."""
    tor = asyncio.Event()

    class Lahm(FalscheDB):
        async def verbinden(self):
            await tor.wait()
            if offline:
                raise OSError("weg")

    db, e = Lahm(), _eintrag(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        start = hass.async_create_task(hass.config_entries.async_setup(e.entry_id))
        await asyncio.sleep(0.05)
        assert e.state is ConfigEntryState.SETUP_IN_PROGRESS
        hass.config_entries.async_update_entry(e, options={**e.options, "exc_entities": ["sensor.b"]})
        tor.set()
        assert await start
        await hass.async_block_till_done()
    s = e.runtime_data.schreiber
    assert not s.wird_geschrieben("sensor.b") and s.wird_geschrieben("sensor.a")
    assert e.runtime_data.optionen_stand == dict(e.options)


async def test_verbindung_waehrend_des_startens_geaendert(hass) -> None:
    tor, ziele = asyncio.Event(), []

    class Lahm(FalscheDB):
        async def verbinden(self):
            await tor.wait()

    e = _eintrag(hass)
    with patch("custom_components.lzs.Datenbank", side_effect=lambda v, **_: (ziele.append(v.host), Lahm())[1]):
        start = hass.async_create_task(hass.config_entries.async_setup(e.entry_id))
        await asyncio.sleep(0.05)
        hass.config_entries.async_update_entry(e, data={**e.data, "host": "db-neu"})
        tor.set()
        await start
        await hass.async_block_till_done()
    assert ziele[0] == "db" and ziele[-1] == "db-neu" and e.state is ConfigEntryState.LOADED


async def test_zwei_erste_ausnahmen_zugleich(hass) -> None:
    class Lahm(FalscheDB):
        async def fehler_ausnahmen_lesen(self):
            await asyncio.sleep(0.05)
            return ["sensor.alt_*"]

    e = await _einrichten(hass, Lahm())
    await asyncio.gather(*(hass.services.async_call(DOMAIN, "regel_aendern", {
        "liste": "fehler_ausnahmen", "aktion": "hinzufuegen", "werte": [w]}, blocking=True) for w in ("sensor.b", "sensor.c")))
    assert sorted(e.options["fehler_ausnahmen"]) == ["sensor.alt_*", "sensor.b", "sensor.c"]
