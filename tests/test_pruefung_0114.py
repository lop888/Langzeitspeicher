"""Zweite Code-Prüfung -> 0.1.14: Attributsatz täglich, alte Zeilen getrennt, Startbestand."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.logik import attribute_json
from custom_components.lzs.schreiber import Schreiber, Zeile
from tests.test_integration import FalscheDB, _einrichten, _liefern, db  # noqa: F401


def _satz(attrs: dict) -> int:
    return attribute_json(attrs)[1]


# ------------------------------------------- 1. Attributsatz einmal pro Tag erneut

async def test_1_satz_einmal_pro_tag(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.h"])
    freezer.move_to("2026-11-20 10:00:00+00:00")
    for tag in range(12):
        for stunde in range(3):  # drei Zeilen je Tag, Attribute unverändert
            hass.states.async_set("climate.h", str(tag * 10 + stunde), {"temperature": 13})
            await hass.async_block_till_done()
            freezer.tick(timedelta(hours=1))
        await _liefern(hass, entry)
        freezer.tick(timedelta(hours=21))
    nr = db.attribute[_satz({"temperature": 13})]
    assert db.attr_ids("climate.h") == [nr, None, None] * 12
    assert len(db.attribute) == 1  # immer derselbe Satz, nie doppelt angelegt


async def test_1_tageswechsel_nach_utc(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Grenze ist Mitternacht UTC (wie das Löschen der Rohdaten), nicht Berlin."""
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.h"])
    freezer.move_to("2026-11-26 23:30:00+01:00")  # 22:30 UTC
    hass.states.async_set("climate.h", "1", {"t": 1})
    freezer.move_to("2026-11-27 00:30:00+01:00")  # 23:30 UTC, gleicher UTC-Tag
    hass.states.async_set("climate.h", "2", {"t": 1})
    freezer.move_to("2026-11-27 01:30:00+01:00")  # 00:30 UTC, neuer Tag
    hass.states.async_set("climate.h", "3", {"t": 1})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    nr = db.attribute[_satz({"t": 1})]
    assert db.attr_ids("climate.h") == [nr, None, nr]


async def test_1_ohne_auswahl_nie(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    entry = await _einrichten(hass, db)
    for tag in range(3):
        hass.states.async_set("sensor.a", str(tag), {"x": 1})
        await hass.async_block_till_done()
        freezer.tick(timedelta(days=1))
    await _liefern(hass, entry)
    assert db.attr_ids("sensor.a") == [None, None, None]


# ------------------------------------------- 2a. Alte Zeilen getrennt

def _zeile(eid: str, zeit, wert: float) -> Zeile:
    return Zeile(zeit=zeit, entity_id=eid, wert_num=wert, wert_text=None, attr_hash=None,
                 attr_json=None, art="mittel", einheit=None)


async def test_2a_alte_zeile_reisst_frische_nicht_mit(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    s.puffer.append(_zeile("sensor.alt", dt_util.utcnow() - timedelta(days=9), 5.0))
    hass.states.async_set("sensor.frisch", "1")
    hass.states.async_set("sensor.frisch", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.frisch") == [(1.0, None), (2.0, None)]  # sofort geliefert
    assert db.werte("sensor.alt") == []
    assert [l.zeilen for l in s.quarantaene] == [1]  # nur die alte Zeile
    assert "getrennt" in s.quarantaene[0].letzter_fehler
    assert s.stats["zu_alt_abgetrennt"] == 1
    # jünger als die Rohdatengrenze: lässt sich bewusst nachliefern
    antwort = await s.quarantaene_wiederholen(auch_alte=True)
    assert antwort["geliefert"] == 1 and db.werte("sensor.alt") == [(5.0, None)]


async def test_2a_nur_alte_zeilen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    s.puffer.append(_zeile("sensor.alt", dt_util.utcnow() - timedelta(days=12), 5.0))
    await _liefern(hass, entry)
    assert s.offen is None and s.puffer == [] and [l.zeilen for l in s.quarantaene] == [1]
    # über der Rohdatengrenze: bleibt gesperrt, geht aber nicht verloren
    antwort = await s.quarantaene_wiederholen(auch_alte=True)
    assert antwort["gesperrt"] == 1 and len(s.quarantaene) == 1
    # weitere frische Daten laufen normal
    hass.states.async_set("sensor.b", "7")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.b") == [(7.0, None)]


async def test_2a_start_mit_nur_alten_geretteten_zeilen(hass: HomeAssistant, db: FalscheDB) -> None:
    """Gesicherter Puffer beim Start besteht nur aus alten Zeilen: Start klappt trotzdem."""
    alt = _zeile("sensor.alt", dt_util.utcnow() - timedelta(days=9), 5.0)
    gespeichert = {"lieferungen": [], "nachliefern": [], "offen": None, "puffer": [alt.als_json()]}
    with patch("custom_components.lzs.schreiber.Store.async_load", return_value=gespeichert):
        entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    assert s.nachliefern == [] and [l.zeilen for l in s.quarantaene] == [1]
    hass.states.async_set("sensor.b", "7")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.b") == [(7.0, None)]


# ------------------------------------------- 2b. Startbestand mit alten Zeitstempeln

async def test_2b_alter_startwert_mit_startzeit(hass: HomeAssistant, db: FalscheDB) -> None:
    """Integration neu geladen, Wert seit 9 Tagen unverändert und nicht in der DB."""
    alt = dt_util.utcnow() - timedelta(days=9)
    hass.states.async_set("input_number.selten", "5", timestamp=alt.timestamp())
    vorher = dt_util.utcnow()
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.frisch", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("input_number.selten") == [(5.0, None)]
    zeit = next(r[0] for r in db.messung if r[1] == db.nr("input_number.selten"))
    assert zeit >= vorher  # Beobachtungszeit, nicht der alte Zeitstempel
    assert db.werte("sensor.frisch") == [(1.0, None)]
    assert s.quarantaene == []
    assert s.stats["startbestand_beobachtet"] == 1


async def test_2b_juengerer_startwert_behaelt_echten_zeitstempel(hass: HomeAssistant, db: FalscheDB) -> None:
    alt = dt_util.utcnow() - timedelta(days=5)
    hass.states.async_set("input_number.mittel", "3", timestamp=alt.timestamp())
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    zeit = next(r[0] for r in db.messung if r[1] == db.nr("input_number.mittel"))
    assert abs((zeit - alt).total_seconds()) < 1
    assert entry.runtime_data.schreiber.stats["startbestand_beobachtet"] == 0


async def test_2b_gleicher_wert_in_db_wird_nicht_geschrieben(hass: HomeAssistant, db: FalscheDB) -> None:
    alt = dt_util.utcnow() - timedelta(days=9)
    hass.states.async_set("input_number.selten", "5", timestamp=alt.timestamp())
    db.register["input_number.selten"] = (1, "mittel", None)
    db.letzte["input_number.selten"] = (alt - timedelta(days=1), 5.0, None, None)
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.werte("input_number.selten") == []
    assert entry.runtime_data.schreiber.stats["startbestand_beobachtet"] == 0
