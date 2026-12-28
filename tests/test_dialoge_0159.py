"""0.1.59: Geleerte Felder in den Dialogen.

HA schickt ein geleertes Textfeld (ha-form-string) und eine geleerte Label-Liste (ha-selector-label) gar nicht mit. Stand
im Formular der bisherige Wert als Vorgabe, setzte ihn die Prüfung dafür still wieder ein: Die CA-Datei ließ sich nicht
entfernen, das letzte Label einer Liste nicht herausnehmen und nicht in eine andere Liste verschieben.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

DATEN = {"host": "db", "port": 5432, "database": "homeassistant", "schema": "lzs", "username": "u", "password": "p",
         "ssl": "pruefen_ca", "ssl_ca": "/config/ca.pem"}


@pytest.fixture(autouse=True)
def _an(enable_custom_integrations):
    yield


def _gezeigt(r) -> dict:
    """Was der Dialog anzeigt: Vorschlag, sonst Vorgabe (wie compute-initial-ha-form-data der Oberfläche)."""
    aus = {}
    for k in r["data_schema"].schema:
        wert = (k.description or {}).get("suggested_value")
        if wert is None and k.default is not vol.UNDEFINED:
            wert = k.default()
        aus[str(k)] = wert
    return aus


async def _aendern(hass: HomeAssistant, **mehr):
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.config_flow._pruefen", return_value=None), \
         patch("custom_components.lzs.async_setup_entry", return_value=True):
        r = await entry.start_reconfigure_flow(hass)
        assert _gezeigt(r)["ssl_ca"] == DATEN["ssl_ca"], "der Dialog zeigt den bisherigen Pfad"
        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"host": "db", "port": 5432, "username": "u", "password": "p", "ssl": "pruefen_ca", **mehr})
        await hass.async_block_till_done()
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    return entry


async def test_geleertes_ca_feld_entfernt_die_datei(hass: HomeAssistant) -> None:
    assert "ssl_ca" not in (await _aendern(hass)).data       # HA schickt ein leeres Textfeld nicht mit


async def test_ca_feld_unveraendert_bleibt(hass: HomeAssistant) -> None:
    # 0.1.66: ganzer Pfad, wie ihn HA auf diesem Betriebssystem schreibt (unter Windows mit Laufwerk davor)
    soll = hass.config.path(DATEN["ssl_ca"])
    assert (await _aendern(hass, ssl_ca=DATEN["ssl_ca"])).data["ssl_ca"] == soll and Path(soll).name == "ca.pem"


# ------------------------------------------------------------------ Optionen

async def _optionen(hass: HomeAssistant, schritt: str, eingabe: dict, **vorher):
    """Optionsdialog wie die Oberfläche: zeigt den bisherigen Stand, schickt geleerte Label-Listen nicht mit."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, **vorher})
    entry.add_to_hass(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": schritt})
    gezeigt = _gezeigt(r)
    for k, w in vorher.items():
        if k in gezeigt:
            assert gezeigt[k] == w, "der Dialog zeigt den bisherigen Stand"
    # was HA unverändert mitschickt: alles Angezeigte, das nicht leer ist
    voll = {k: w for k, w in gezeigt.items() if w not in (None, [], "")}
    voll.update({k: w for k, w in eingabe.items() if w is not None})
    for k, w in eingabe.items():
        if w is None:
            voll.pop(k, None)
    return entry, await hass.config_entries.options.async_configure(r["flow_id"], voll)


@pytest.mark.parametrize(("schritt", "feld"), [
    ("einschliessen", "inc_labels"), ("ausschliessen", "exc_labels"), ("ungueltig", "markieren_labels"),
    ("ungueltig", "null_labels"), ("ungueltig", "verwerfen_labels"), ("allgemein", "attribute_labels")])
async def test_letztes_label_laesst_sich_entfernen(hass: HomeAssistant, schritt: str, feld: str) -> None:
    nachbar = {"einschliessen": "inc_globs", "ausschliessen": "exc_globs", "ungueltig": "ungueltige_werte",
               "allgemein": "attribute_muster"}[schritt]
    entry, r = await _optionen(hass, schritt, {feld: None}, **{feld: ["alt"], nachbar: ["sensor.x"]})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[feld] == [] and entry.options[nachbar] == ["sensor.x"]


async def test_label_in_andere_liste_verschieben(hass: HomeAssistant) -> None:
    entry, r = await _optionen(hass, "ungueltig", {"markieren_labels": None, "null_labels": ["x"]},
                               markieren_labels=["x"])
    assert r["type"] is FlowResultType.CREATE_ENTRY, r.get("errors")
    assert (entry.options["markieren_labels"], entry.options["null_labels"]) == ([], ["x"])


async def test_nach_einem_fehler_bleibt_geleertes_leer(hass: HomeAssistant) -> None:
    """Der Dialog kommt wegen einer Doppelnennung zurück: Er zeigt die Eingaben, nicht den alten Stand."""
    _entry, r = await _optionen(hass, "ungueltig", {"markieren_labels": None, "null_entitaeten": ["sensor.a"],
                                                   "verwerfen_entitaeten": ["sensor.a"]}, markieren_labels=["x"])
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "ungueltig_doppelt"}
    gezeigt = _gezeigt(r)
    assert gezeigt["markieren_labels"] == [] and gezeigt["null_entitaeten"] == ["sensor.a"]


async def test_unveraendert_speichern_aendert_nichts(hass: HomeAssistant) -> None:
    listen = {"inc_entities": ["sensor.a"], "inc_labels": ["l"], "inc_devices": ["d"], "inc_areas": ["b"],
              "inc_domains": ["sensor"], "inc_globs": ["sensor.x*"]}
    entry, r = await _optionen(hass, "einschliessen", {}, **listen)
    assert r["type"] is FlowResultType.CREATE_ENTRY and {k: entry.options[k] for k in listen} == listen
