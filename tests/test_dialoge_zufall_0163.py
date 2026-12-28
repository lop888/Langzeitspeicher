"""0.1.63: Die Dialoge mit beliebigen Eingaben. Jede Eingabe wird gespeichert, mit einem Hinweis am Feld beantwortet oder vom
Formular abgelehnt (InvalidData) – nie ein interner Fehler. Und was gespeichert wurde, stört das Aufzeichnen nicht.

DIALOGE_LAEUFE (Standard 250) und DIALOGE_SAAT stellen den Umfang ein.
"""

from __future__ import annotations

import logging
import os
import random
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import selector

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_ausgeben_ha import ExportDB, auto_enable_custom_integrations, db  # noqa: F401
from test_integration import DATEN

LAEUFE = int(os.environ.get("DIALOGE_LAEUFE", "250"))
SAAT = int(os.environ.get("DIALOGE_SAAT", "1"))
ENT = ["sensor.a", "sensor.b", "binary_sensor.c", "sensor.d_1", "switch.e", "sensor.gibt_es_nicht"]
TEXTE = ["sensor", "sensor.*", "*", "*.*", "sensor.[ab", "sensor.[!a]*", "Sensor.A", " sensor.a ", "", " ", "sensor.ä*", "a.b.c", "**", "?", "\x00", "🔥", "x" * 3000, "-", "[", "]", "sensor.a\n",
         "unknown", "0", "1.5", "on"]
MUELL = [None, "", 0, -5, 10**12, 2.5, True, [], {}, [None], [1], "x", ["x"], {"a": 1}]


def _wert(z: random.Random, feld, sel):
    if z.random() < 0.06:
        return z.choice(MUELL)
    if isinstance(sel, selector.EntitySelector):
        return z.sample(ENT, z.randrange(4))
    if isinstance(sel, (selector.LabelSelector, selector.DeviceSelector, selector.AreaSelector)):
        return z.sample(["label_1", "label_2", "gibt_es_nicht"], z.randrange(3))
    if isinstance(sel, selector.SelectSelector):
        opt = [o if isinstance(o, str) else o["value"] for o in sel.config.get("options", [])]
        if sel.config.get("multiple"):
            return z.sample([*opt, *TEXTE], z.randrange(5)) if sel.config.get("custom_value") else z.sample(opt, min(len(opt), z.randrange(3)))
        return z.choice(opt) if opt else z.choice(TEXTE)
    if isinstance(sel, selector.NumberSelector):
        a, b = sel.config.get("min", 0), sel.config.get("max", 1000)
        return z.choice([a, b, z.uniform(a, b), int(z.uniform(a, b)), a - 1, b + 1])
    if isinstance(sel, (selector.BooleanSelector,)) or sel is bool:
        return z.random() < 0.5
    if isinstance(sel, selector.TimeSelector):
        return z.choice(["00:00:00", "23:59:59", "24:00:00", "7:5", "x"])
    return z.choice([*TEXTE, *MUELL, True, False, 5, 60])


async def test_dialoge_mit_beliebigen_eingaben(recorder_mock, hass: HomeAssistant, db: ExportDB, caplog) -> None:  # noqa: F811
    caplog.set_level(logging.WARNING)
    z = random.Random(SAAT)
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0})
    entry.add_to_hass(hass)
    schlecht: list[str] = []
    gespeichert = 0
    with patch("custom_components.lzs.Datenbank", return_value=db), patch("custom_components.lzs.config_flow.BETA", True):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        for i in range(LAEUFE):
            caplog.clear()
            r = await hass.config_entries.options.async_init(entry.entry_id)
            assert r["type"] is FlowResultType.MENU
            schritt = z.choice(r["menu_options"])
            daten: dict = {}
            try:
                r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": schritt})
                for _versuch in range(3):
                    if r["type"] is not FlowResultType.FORM:
                        break
                    daten = {str(k): _wert(z, str(k), v) for k, v in (r["data_schema"].schema if r["data_schema"] else {}).items() if z.random() < 0.85}
                    r = await hass.config_entries.options.async_configure(r["flow_id"], daten)
                gespeichert += r["type"] is FlowResultType.CREATE_ENTRY
            except InvalidData:
                pass
            except Exception as err:  # noqa: BLE001
                schlecht.append(f"{schritt} {daten}: {type(err).__name__}: {err}"[:500])
            if r["type"] in (FlowResultType.FORM, FlowResultType.MENU):
                try:
                    hass.config_entries.options.async_abort(r["flow_id"])
                except Exception:  # noqa: BLE001 – schon beendet
                    pass
            await hass.async_block_till_done()
            if entry.state is not ConfigEntryState.LOADED:
                schlecht.append(f"nach {schritt} {daten}: Eintrag {entry.state}: {entry.reason}"[:500])
                break
            for e in ENT[:5]:
                hass.states.async_set(e, str(i % 7) if e.startswith("sensor") else ("on", "off")[i % 2], {"unit_of_measurement": "W"} if e.startswith("sensor") else {})
            await hass.async_block_till_done()
            s = entry.runtime_data.schreiber
            await s.leeren()
            if s._fehler_in_folge or s.quarantaene:
                schlecht.append(f"nach {schritt} {daten}: liefert nicht: {s.stats['letzter_fehler']}"[:500])
                break
            fehler = [r_.getMessage()[:300] for r_ in caplog.records if r_.levelno >= logging.ERROR and "lzs" in (r_.name + r_.getMessage())]
            if fehler:
                schlecht.append(f"nach {schritt} {daten}: Fehler im Log: {fehler}"[:700])
            if i % 20 == 19:
                await hass.config_entries.async_reload(entry.entry_id)
                await hass.async_block_till_done()
                if entry.state is not ConfigEntryState.LOADED:
                    schlecht.append(f"nach {schritt} {daten}: lädt nicht mehr: {entry.reason}")
                    break
    assert gespeichert > LAEUFE // 20, gespeichert
    assert not schlecht, f"{len(schlecht)} von {LAEUFE}:\n" + "\n".join(schlecht[:40])
