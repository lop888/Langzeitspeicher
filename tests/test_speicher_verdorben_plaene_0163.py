"""0.1.63: Auch die gemerkten Pläne von Im- und Export dürfen verdorben sein: lzs lädt trotzdem, zeichnet auf, und ein neuer
Lauf geht. Verdorben wird jede einzelne Stelle einer echten, mitten im Lauf gesicherten Datei (rund 1.850 Fälle, 6 Minuten).
In der normalen Testreihe läuft jeder elfte Fall, mit PLAENE_ALLE=1 alle."""

from __future__ import annotations

import asyncio
import copy
import itertools
import os
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_ausgeben_ha import ExportDB, _basis, _export_an, _setze, auto_enable_custom_integrations, db  # noqa: F401
from test_ausgeben_ha import H, W
from test_integration import DATEN
from test_speicher_verdorben_0163 import MUELL, _stellen, _verderben


JEDER = 1 if os.environ.get("PLAENE_ALLE") else 11


async def _laden(hass: HomeAssistant, db: ExportDB, eid: str) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, entry_id=eid, unique_id=eid,
                            options={**DEFAULT_OPTIONS, "startsperre": 0})
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


@pytest.mark.parametrize("was", ["import", "export"])
async def test_verdorbener_plan(recorder_mock, hass: HomeAssistant, db: ExportDB, hass_storage: dict, was: str, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0)
    t0 = _basis(48)
    for i in range(6):
        _setze(hass, "sensor.f", str(i), t0 + i * H, W)
    _setze(hass, "sensor.p1", "5", t0, W)
    await async_wait_recording_done(hass)
    entry = await _laden(hass, db, "vorlage")
    await entry.runtime_data.schreiber.leeren()
    for e in ("sensor.f", "sensor.p1"):
        db.stunden(e, t0, [1.0, 2.0, 3.0])
    halt = asyncio.Event()
    lauf = entry.runtime_data.einleser if was == "import" else entry.runtime_data.ausgeber
    if was == "import":
        echt = lauf._roh_liefern

        async def haengt(*a, **k):
            await halt.wait()
            return await echt(*a, **k)

        lauf._roh_liefern = haengt
    else:
        async def haengt_db(*a, **k):
            await halt.wait()

        db.werte, echt_werte = haengt_db, db.werte
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 6 * H, filter="nur_auswahl", auswahl=["sensor.f", "sensor.p*"])
    await hass.services.async_call(DOMAIN, f"{was}_starten", kw, blocking=True, return_response=True)
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert lauf.laeuft
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    halt.set()
    if was == "export":
        db.werte = echt_werte
    namen = [k for k in hass_storage if k.startswith(f"{DOMAIN}_vorlage_{was}")]
    assert namen
    vorlagen = {k: copy.deepcopy(hass_storage[k]) for k in namen}
    await hass.config_entries.async_remove(entry.entry_id)
    schlecht, n = [], itertools.count()
    for name in namen:
        for pfad in _stellen(vorlagen[name]["data"]):
            for muell in [*MUELL, "FEHLT"]:
                i = next(n)
                if i % JEDER:
                    continue
                eid = f"v{i}"
                for k, v in vorlagen.items():
                    d = copy.deepcopy(v)
                    d["key"] = k.replace("vorlage", eid)
                    if k == name:
                        d["data"] = _verderben(v["data"], pfad, muell)
                    hass_storage[d["key"]] = d
                entry = await _laden(hass, db, eid)
                grund = None
                if entry.state is not ConfigEntryState.LOADED:
                    grund = f"lädt nicht ({entry.state.value}: {entry.reason})"
                else:
                    r = entry.runtime_data
                    lauf = r.einleser if was == "import" else r.ausgeber
                    try:
                        if lauf._task is not None:
                            await asyncio.wait_for(asyncio.shield(lauf._task), 5)
                        antwort = await hass.services.async_call(DOMAIN, f"{was}_starten", kw, blocking=True, return_response=True)
                        assert antwort
                        await asyncio.wait_for(asyncio.shield(lauf._task), 5)
                        if lauf.stand["zustand"] != "fertig":
                            grund = f"neuer Lauf: {lauf.stand['zustand']} {lauf.stand.get('fehler')}"
                        await r.schreiber.leeren()
                        if r.schreiber._fehler_in_folge:
                            grund = f"liefert nicht: {r.schreiber.stats['letzter_fehler']}"
                    except Exception as err:  # noqa: BLE001
                        grund = f"{type(err).__name__}: {err} (Stand {lauf.stand.get('zustand')})"
                await hass.config_entries.async_unload(entry.entry_id)
                await hass.config_entries.async_remove(entry.entry_id)
                await hass.async_block_till_done()
                if grund:
                    schlecht.append(f"{name[len(DOMAIN) + 9:]}: {'/'.join(map(str, pfad))} = {muell!r}: {grund[:170]}")
    assert not schlecht, f"{len(schlecht)} von {next(n)}:\n" + "\n".join(schlecht[:70])
