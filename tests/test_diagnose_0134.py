"""Regression (0.1.34): Diagnose-Download verrät den geschwärzten Host nicht über Fehlertexte."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from custom_components.lzs.diagnostics import async_get_config_entry_diagnostics

from test_integration import DATEN, FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)


async def test_host_nicht_in_fehlertexten(hass: HomeAssistant, db: FalscheDB) -> None:
    db.verschluesselt = True   # Attrappe kennt das Attribut nicht
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    host = DATEN["host"] + "-server.lan"
    entry_data = {**entry.data, "host": host}
    entry.runtime_data.daten_stand = entry_data      # sonst lädt sich der Eintrag mit der neuen Verbindung neu (0.1.62)
    hass.config_entries.async_update_entry(entry, data=entry_data)
    s._fehler(f"Connect call failed ('{host}', 5432)")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag, default=str)
    assert host not in text
    assert "**REDACTED**" in diag["letzte_fehler"][-1]
    # Warteschlange ist in der Diagnose sichtbar
    assert diag["warteschlange"]["pakete"] == 0
