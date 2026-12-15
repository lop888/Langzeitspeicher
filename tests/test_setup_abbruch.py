"""Regression: Abbruch des Einrichtens NACH erfolgreichem Schreiber.starten().

Vor dem Fix rief der Fehlerpfad in async_setup_entry nur abmelden() + db.schliessen():
Werte, die zwischen starten() und dem Fehler gemeldet wurden, lagen nur im Speicher
und waren danach weg (kein letzter Lieferversuch, keine Sicherung).
"""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_integration import DATEN, FalscheDB
from test_integration import db  # noqa: F401  (Fixture)


def _eintrag(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    return entry


async def _abbruch_mit_wert(hass: HomeAssistant, db: FalscheDB, entry: MockConfigEntry, ausfall: bool):
    """Plattform-Setup scheitert, nachdem ein Wert schon im Puffer liegt."""
    echt = hass.config_entries.async_forward_entry_setups

    async def scheitert(e, plattformen):
        hass.states.async_set("sensor.gas", "1234.5")
        await hass.async_block_till_done()
        assert e.runtime_data.schreiber.puffer, "Wert sollte im Puffer liegen"
        db.ausfall = ausfall
        raise RuntimeError("Plattform kaputt")

    with patch("custom_components.lzs.Datenbank", return_value=db), \
            patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=scheitert):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    return echt


async def test_abbruch_nach_starten_liefert_puffer(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = _eintrag(hass)
    await _abbruch_mit_wert(hass, db, entry, ausfall=False)
    # Letzter Lieferversuch im Fehlerpfad: der Wert ist in der DB
    assert db.werte("sensor.gas") == [(1234.5, None)]
    # Listener sind gelöst: spätere Änderungen landen nirgends
    hass.states.async_set("sensor.gas", "1240")
    await hass.async_block_till_done()
    assert db.werte("sensor.gas") == [(1234.5, None)]


async def test_abbruch_nach_starten_sichert_puffer_bei_ausfall(
        hass: HomeAssistant, db: FalscheDB, hass_storage) -> None:
    entry = _eintrag(hass)
    await _abbruch_mit_wert(hass, db, entry, ausfall=True)
    assert "sensor.gas" not in db.register or db.werte("sensor.gas") == []
    gesichert = hass_storage[f"{DOMAIN}_{entry.entry_id}_quarantaene"]["data"]
    ids = [z[1] for z in gesichert.get("puffer") or []]
    # Wert liegt in der Sicherung und kommt beim nächsten Start wieder
    assert "sensor.gas" in ids, gesichert
