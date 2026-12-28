"""0.1.63: Dienste mit beliebigen Angaben. Erlaubt ist genau zweierlei: Es klappt, oder es kommt eine verständliche Absage
(ServiceValidationError, HomeAssistantError, vol.Invalid) – nie ein interner Fehler. Und was angenommen wurde, darf lzs danach
nicht stören: Neu laden geht, Werte kommen weiter an.

DIENSTE_LAEUFE (Standard 300) und DIENSTE_SAAT stellen den Umfang ein.
"""

from __future__ import annotations

import logging
import os
import random
from unittest.mock import patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN, LISTEN_EDITIERBAR, WERTE_SETZBAR

from test_ausgeben_ha import ExportDB, auto_enable_custom_integrations, db  # noqa: F401
from test_integration import DATEN

LAEUFE = int(os.environ.get("DIENSTE_LAEUFE", "300"))
SAAT = int(os.environ.get("DIENSTE_SAAT", "1"))
MUELL = [None, "", " ", "x", 0, -1, 1, 3.7, float("nan"), float("inf"), 10**30, True, False, [], {}, [None], [[]], {"a": 1}, "sensor.a", "*", "*.*",
         "sensor.*", "SENSOR.A", "sensor.ä", "sensor.a b", "a" * 5000, "'; DROP TABLE messung; --", "\x00", "2026-12-25", "25:61", ["sensor.a", 5], "🔥"]
ENT = ["sensor.a", "sensor.b", "binary_sensor.c", "sensor.d_1", "switch.e"]


def _oder(z: random.Random, gut, p: float = 0.2):
    return z.choice(MUELL) if z.random() < p else gut


def _punkt(z: random.Random):
    return _oder(z, {"bezug": _oder(z, z.choice(["uhr", "aufgang", "untergang"])), "zeit": _oder(z, f"{z.randrange(24):02d}:{z.randrange(60):02d}"),
                     "versatz": _oder(z, z.randrange(-600, 600))}, 0.1)


def _profil(z: random.Random) -> dict:
    p = {"name": _oder(z, f"Profil {z.randrange(5)}"), "prio": _oder(z, z.randrange(1, 12)), "art": _oder(z, z.choice(["sperre", "freigabe"])),
         "was": _oder(z, z.choice(["entitaet", "attribute", "fehler"])),
         "wann": _oder(z, z.choice([{"typ": "immer"}, {"typ": "fenster", "beginn": _punkt(z), "ende": _punkt(z)}])),
         "mindestdauer": _oder(z, z.choice([0, 0, 30, 600])), "ziele": _oder(z, z.sample([*ENT, "sensor.*", "binary_sensor.*"], z.randrange(4)))}
    for k in list(p):
        if z.random() < 0.1:
            del p[k]
    if z.random() < 0.2:
        p["id"] = _oder(z, f"profil_{z.randrange(5)}")
    if z.random() < 0.05:
        p[z.choice(["fremd", "", "id"])] = z.choice(MUELL)
    return p


def _aufruf(z: random.Random) -> tuple[str, dict]:
    von = z.choice(["2026-12-01 00:00:00", "2026-12-24T10:00:00+01:00"])
    einzel = {"zeitraum": _oder(z, z.choice(["alles", "seit", "bis", "von_bis", "tag"])), "von": _oder(z, von), "bis": _oder(z, "2026-12-25 00:00:00"),
              "filter": _oder(z, z.choice(["regeln", "alles", "nur_auswahl"])), "auswahl": _oder(z, z.sample(ENT, 2)), "ausschluss": _oder(z, []),
              "quelle_entitaet": _oder(z, z.choice(ENT), 0.4), "ziel_entitaet": _oder(z, z.choice(ENT), 0.4), "uebergang": _oder(z, "pruefen")}
    einzel = {k: v for k, v in einzel.items() if z.random() < 0.6}
    return z.choice([
        ("profil_setzen", {"profil": _oder(z, _profil(z), 0.05)}),
        ("profil_setzen", {"profil": _profil(z)}),
        ("profil_loeschen", {"id": _oder(z, f"profil_{z.randrange(5)}")}),
        ("profil_ziel", {"id": _oder(z, f"profil_{z.randrange(5)}"), "aktion": _oder(z, z.choice(["hinzufuegen", "entfernen"])), "werte": _oder(z, z.sample(ENT, 2))}),
        ("profil_pruefen", {"ziel": _oder(z, z.choice(ENT)), "profil_id": _oder(z, "profil_1"), "liste": _oder(z, z.choice(["immer", "nie"]))}),
        ("regel_aendern", {"liste": _oder(z, z.choice(LISTEN_EDITIERBAR), 0.05), "aktion": _oder(z, z.choice(["hinzufuegen", "entfernen"])), "werte": _oder(z, z.sample(ENT, 2))}),
        ("regel_setzen", {"feld": _oder(z, z.choice(list(WERTE_SETZBAR)), 0.05), "wert": _oder(z, z.choice(["alles", "nichts", True, "uebergang", "verwerfen"]))}),
        ("regel_erklaeren", {"entity_id": _oder(z, z.choice(ENT))}),
        ("import_vorschau", einzel), ("export_vorschau", einzel), ("import_starten", einzel), ("export_starten", einzel),
        ("import_abbrechen", {}), ("export_abbrechen", {}), ("quarantaene_wiederholen", {"auch_alte": _oder(z, True)}),
    ])


async def test_dienste_mit_beliebigen_angaben(recorder_mock, hass: HomeAssistant, db: ExportDB, caplog) -> None:  # noqa: F811
    caplog.set_level(logging.WARNING)
    z = random.Random(SAAT)
    for e in ENT:
        hass.states.async_set(e, "1" if e.startswith("sensor") else "on", {"unit_of_measurement": "W"} if e.startswith("sensor") else {})
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0})
    entry.add_to_hass(hass)
    schlecht: list[str] = []
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        angenommen = 0
        for i in range(LAEUFE):
            dienst, daten = _aufruf(z)
            antwort = hass.services.supports_response(DOMAIN, dienst) == "only"
            caplog.clear()
            try:
                await hass.services.async_call(DOMAIN, dienst, daten, blocking=True, return_response=antwort)
                angenommen += 1
            except (HomeAssistantError, vol.Invalid) as err:
                if "nicht möglich: " in str(err):      # ein interner Fehler, nur verpackt
                    schlecht.append(f"{dienst} {daten}: {err}"[:400])
            except Exception as err:  # noqa: BLE001
                schlecht.append(f"{dienst} {daten}: {type(err).__name__}: {err}"[:400])
            for e in ENT:
                hass.states.async_set(e, str(i % 7) if e.startswith("sensor") else ("on", "off")[i % 2], {"unit_of_measurement": "W"} if e.startswith("sensor") else {})
            await hass.async_block_till_done()
            s = entry.runtime_data.schreiber
            await s.leeren()
            if s._fehler_in_folge or s.quarantaene:
                schlecht.append(f"nach {dienst} {daten}: liefert nicht: {s.stats['letzter_fehler']}"[:400])
                break
            fehler = [r.getMessage()[:300] for r in caplog.records if r.levelno >= logging.ERROR and "lzs" in (r.name + r.getMessage())]
            if fehler:
                schlecht.append(f"nach {dienst} {daten}: Fehler im Log: {fehler}"[:600])
            if i % 25 == 24:
                await hass.config_entries.async_reload(entry.entry_id)
                await hass.async_block_till_done()
                if entry.state is not ConfigEntryState.LOADED:
                    schlecht.append(f"nach {dienst} {daten}: lädt nicht mehr: {entry.reason}")
                    break
        assert angenommen > LAEUFE // 10
        for x in ("import_abbrechen", "export_abbrechen"):
            await hass.services.async_call(DOMAIN, x, {}, blocking=True)
    assert not schlecht, f"{len(schlecht)} von {LAEUFE}:\n" + "\n".join(schlecht[:40])
