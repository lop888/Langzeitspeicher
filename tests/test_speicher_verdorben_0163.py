"""0.1.63: Eine Speicherdatei mit gültigem JSON, aber falschem Inhalt, darf den Start nicht verhindern.

HA legt eine Datei, die kein JSON mehr ist, selbst beiseite. Stimmt nur der Inhalt nicht (von Hand geändert, aus einer Sicherung
gemischt, von einer anderen Version), scheiterte der Start der Integration bisher bei jedem Versuch: Es wurde gar nichts
mehr aufgezeichnet, bis jemand die Datei fand und löschte. Hier wird jede einzelne Stelle echter Speicherdateien verdorben.
"""

from __future__ import annotations

import copy
from datetime import timedelta
import itertools
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_integration import ALLE_ATTRIBUTE, DATEN, FalscheDB
from test_integration import db  # noqa: F401  (Fixture)

MUELL = [None, "", "x", -1, 0, 3.5, True, [], {}, [None], {"a": 1}]


async def _laden(hass: HomeAssistant, db: FalscheDB, eid: str) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, entry_id=eid, unique_id=eid,
                            options={**DEFAULT_OPTIONS, "startsperre": 0, "attribute_muster": ALLE_ATTRIBUTE})
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def _echte_datei(hass: HomeAssistant, db: FalscheDB, hass_storage: dict) -> dict:
    """Beendet, während der db-server weg ist: offene Lieferung, Nachlieferung, Quarantäne und Puffer."""
    entry = await _laden(hass, db, "vorlage")
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.b", "Text")
    await hass.async_block_till_done()
    await s.leeren()
    db.datenfehler = True
    hass.states.async_set("sensor.a", "2", {"unit_of_measurement": "W", "x": 1})
    await hass.async_block_till_done()
    for _ in range(6):
        s._naechster_versuch = None
        await s.leeren()
    db.datenfehler, db.ausfall = False, True
    assert s.quarantaene
    hass.states.async_set("sensor.a", "3", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    s._naechster_versuch = None
    await s.leeren()
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=61)
    await s.leeren()
    hass.states.async_set("sensor.a", "4", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.b", "mehr Text", {"y": [1, 2]})
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    db.ausfall = False
    return copy.deepcopy(hass_storage[f"{DOMAIN}_vorlage_quarantaene"])


def _stellen(d, pfad=()):
    """Jede Stelle einer Datei: (Pfad). Listen nur an den ersten zwei Einträgen."""
    if pfad:
        yield pfad
    if isinstance(d, dict):
        for k in d:
            yield from _stellen(d[k], (*pfad, k))
    elif isinstance(d, list):
        for i in range(min(2, len(d))):
            yield from _stellen(d[i], (*pfad, i))


def _verderben(d: dict, pfad: tuple, was) -> dict:
    d = copy.deepcopy(d)
    x = d
    for k in pfad[:-1]:
        x = x[k]
    if was == "FEHLT":
        del x[pfad[-1]]
    else:
        x[pfad[-1]] = was
    return d


async def test_jede_verdorbene_stelle_startet_trotzdem(hass: HomeAssistant, db: FalscheDB, hass_storage: dict) -> None:
    vorlage = await _echte_datei(hass, db, hass_storage)
    stellen = [p for p in _stellen(vorlage["data"])]
    assert {p[0] for p in stellen} >= {"lieferungen", "nachliefern", "puffer"}, stellen
    schlecht, n = [], itertools.count()
    for pfad in stellen:
        for was in [*MUELL, "FEHLT"]:
            i = next(n)
            eid = f"v{i}"
            daten = copy.deepcopy(vorlage)
            daten["key"] = f"{DOMAIN}_{eid}_quarantaene"
            daten["data"] = _verderben(vorlage["data"], pfad, was)
            hass_storage[daten["key"]] = daten
            neu = FalscheDB()
            entry = await _laden(hass, neu, eid)
            grund = None
            if entry.state is not ConfigEntryState.LOADED:
                grund = f"lädt nicht ({entry.state.value}: {entry.reason})"
            else:
                s = entry.runtime_data.schreiber
                hass.states.async_set("sensor.neu", str(i))
                await hass.async_block_till_done()
                for _ in range(8):
                    s._naechster_versuch = None
                    await s.leeren()
                if "sensor.neu" not in neu.register or neu.werte("sensor.neu")[-1][0] != float(i):
                    grund = f"liefert nicht mehr: {s.stats['letzter_fehler']}"
                await hass.config_entries.async_unload(entry.entry_id)
            await hass.config_entries.async_remove(entry.entry_id)
            await hass.async_block_till_done()
            if grund:
                schlecht.append(f"{'/'.join(map(str, pfad))} = {was!r}: {grund[:150]}")
    assert not schlecht, f"{len(schlecht)} von {next(n)}:\n" + "\n".join(schlecht[:60])


async def test_unlesbares_liegt_beiseite_der_rest_kommt_an(hass: HomeAssistant, db: FalscheDB, hass_storage: dict, caplog) -> None:
    vorlage = await _echte_datei(hass, db, hass_storage)
    d = vorlage["data"]
    gute = [z for l in d["nachliefern"] for z in l["datensaetze"]]
    kaputt = {"id": "x", "datensaetze": [["gestern", 1, 2.0, None, None]]}
    schlechte_zeile = ["2026-12-01T00:00:00+00:00", "sensor.a", [1], None, None, None, "mittel", "W", False]
    d["nachliefern"] = [kaputt, *d["nachliefern"]]
    d["puffer"] = [schlechte_zeile, *d["puffer"]]
    vorlage["key"] = f"{DOMAIN}_teils_quarantaene"
    hass_storage[vorlage["key"]] = vorlage
    neu = FalscheDB()
    entry = await _laden(hass, neu, "teils")
    s = entry.runtime_data.schreiber
    for _ in range(6):
        s._naechster_versuch = None
        await s.leeren()
    assert len(neu.messung) >= len(gute) + len(d["puffer"]) - 1
    ablage = hass_storage[f"{DOMAIN}_teils_unlesbar"]["data"]
    assert [(x["teil"], x["inhalt"]) for x in ablage] == [("nachliefern", kaputt), ("puffer", schlechte_zeile)]
    assert "beiseitegelegt" in caplog.text
    # Die eigentliche Datei ist danach sauber: beim nächsten Start keine zweite Meldung, nichts doppelt abgelegt
    assert kaputt not in hass_storage[vorlage["key"]]["data"]["nachliefern"]
    caplog.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.lzs.Datenbank", return_value=neu):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert "beiseitegelegt" not in caplog.text and len(hass_storage[f"{DOMAIN}_teils_unlesbar"]["data"]) == 2


async def test_unbrauchbare_nummern_halten_nichts_auf(hass: HomeAssistant, db: FalscheDB) -> None:
    """Scheitert schon das Prüfen der Nummern an der Lieferung selbst, kommt sie in die Quarantäne – ungeteilt und ungesendet."""
    entry = await _laden(hass, db, "nummern")
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    echt = s._ziel_pruefen
    schlecht: list = []

    async def pruefen(lief):
        if not schlecht:
            schlecht.append(lief)
        if lief is schlecht[0]:
            raise ValueError("DB gewechselt, Nummern nicht prüfbar")
        await echt(lief)

    s._ziel_pruefen = pruefen
    for i in range(6):
        hass.states.async_set("sensor.b", str(i))
        await hass.async_block_till_done()
        s._naechster_versuch = None
        await s.leeren()
    assert [q.id for q in s.quarantaene] == [schlecht[0].id] and schlecht[0].id not in db.lieferungen
    # der heutige Stand kommt trotzdem an: Er wird danach mit der DB abgeglichen wie beim Start
    assert db.werte("sensor.a") == [(1.0, None)]
    assert [w for w, _t in db.werte("sensor.b")][-1] == 5.0
