"""0.1.62: „Neu konfigurieren“ lädt den Eintrag genau einmal neu – so, wie Home Assistant es verlangt.

Befund aus der Umstiegs-Probe (24.12.2026, HA 2026.12.3): Beim Ändern der Verbindung stand im Log „Detected that custom integration
'lzs' has an update listener and should use it for scheduling a reload. Please create a bug report …“. Bei eingebauten Integrationen ist
das schon ein Fehler. Seitdem lädt der Zuhörer des Eintrags neu; der Dialog nur dort, wo es keinen gibt.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import DOMAIN
from custom_components.lzs.db import SchemaFehler
from test_integration import DATEN, FalscheDB, db  # noqa: F401 – Fixture

LOADED = config_entries.ConfigEntryState.LOADED


@pytest.fixture
def geladen(hass: HomeAssistant, db: FalscheDB):
    """Zählt, wie oft der Eintrag eingerichtet wird, und merkt sich die Verbindung."""
    verbindungen: list = []

    def datenbank(daten, **_k):
        verbindungen.append(daten)
        return db

    with patch("custom_components.lzs.Datenbank", side_effect=datenbank), \
         patch("custom_components.lzs.config_flow._pruefen", return_value=None):
        yield verbindungen


async def _neu_konfigurieren(hass: HomeAssistant, entry, **mehr) -> None:
    r = await entry.start_reconfigure_flow(hass)
    eingabe = {k: entry.data[k] for k in ("host", "port", "username", "password")} | {"ssl": entry.data.get("ssl", "bevorzugt")}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], eingabe | mehr)
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


async def _entry(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_neue_verbindung_laedt_einmal_neu(hass: HomeAssistant, geladen: list, caplog) -> None:
    entry = await _entry(hass)
    assert entry.state is LOADED and len(geladen) == 1
    await _neu_konfigurieren(hass, entry, password="neu", ssl="erzwungen")
    assert entry.state is LOADED and len(geladen) == 2, "genau einmal neu geladen"
    assert (geladen[-1].password, geladen[-1].ssl) == ("neu", "erzwungen")
    assert "update listener" not in caplog.text and "bug report" not in caplog.text


async def test_schon_entladen_bevor_der_dialog_weiterlaeuft(hass: HomeAssistant, geladen: list) -> None:
    """Der Zuhörer läuft noch innerhalb der Änderung los. Mal ist der Eintrag danach schon entladen, mal nicht (in etwa jedem
    sechsten Lauf) – geladen wird in beiden Fällen nur einmal neu."""
    entry = await _entry(hass)
    zuhoerer, geplant = list(entry.update_listeners), []

    def planen(entry_id: str) -> None:
        geplant.append(entry_id)
        entry.update_listeners.clear()      # so weit kommt das Entladen manchmal

    with patch.object(hass.config_entries, "async_schedule_reload", side_effect=planen):
        await _neu_konfigurieren(hass, entry, password="neu")
    entry.update_listeners[:] = zuhoerer
    assert geplant == [entry.entry_id]


async def test_nur_andere_schreibweise_der_kennung(hass: HomeAssistant, geladen: list) -> None:
    """Dieselbe Verbindung, nur die eindeutige Kennung war noch in alter Form gespeichert: Der Zuhörer sieht keine neue Verbindung,
    also lädt der Dialog neu."""
    entry = await _entry(hass)
    await _neu_konfigurieren(hass, entry)
    hass.config_entries.async_update_entry(entry, unique_id="DB:5432/homeassistant/lzs")
    await hass.async_block_till_done()
    vorher = len(geladen)
    await _neu_konfigurieren(hass, entry)
    assert entry.unique_id == "db:5432/homeassistant/lzs" and len(geladen) == vorher + 1


async def test_ohne_aenderung_laedt_trotzdem_neu(hass: HomeAssistant, geladen: list, caplog) -> None:
    """Wer den Dialog mit denselben Werten bestätigt, will neu verbinden."""
    entry = await _entry(hass)
    await _neu_konfigurieren(hass, entry)
    vorher = len(geladen)
    await _neu_konfigurieren(hass, entry)
    assert entry.state is LOADED and len(geladen) == vorher + 1
    assert "update listener" not in caplog.text


async def test_nicht_geladener_eintrag(hass: HomeAssistant, geladen: list, db: FalscheDB, caplog) -> None:
    """Falsches Passwort oder falsches Schema: Der Eintrag ist nicht geladen und hat keinen Zuhörer."""
    pruefen = db.schema_pruefen

    async def falsch():
        raise SchemaFehler("Version 3")

    db.schema_pruefen = falsch
    entry = await _entry(hass)
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR and len(geladen) == 1
    db.schema_pruefen = pruefen
    await _neu_konfigurieren(hass, entry, password="richtig")
    assert entry.state is LOADED and len(geladen) == 2 and geladen[-1].password == "richtig"


async def test_optionen_laden_nicht_neu(hass: HomeAssistant, geladen: list) -> None:
    """Optionen wirken wie bisher ohne Neuladen, also ohne Unterbrechung der Aufzeichnung."""
    entry = await _entry(hass)
    schreiber = entry.runtime_data.schreiber
    hass.config_entries.async_update_entry(entry, options={**entry.options, "exc_domains": ["update"]})
    await hass.async_block_till_done()
    assert len(geladen) == 1 and entry.runtime_data.schreiber is schreiber
    assert schreiber.opt["exc_domains"] == ["update"]
