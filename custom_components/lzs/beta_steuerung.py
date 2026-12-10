"""Hilfen für die Beta-Steuerentitäten (switch, select, number).

Die Entitäten schreiben direkt in die Optionen des Config Entries. Der
Update-Listener übernimmt die Änderung sofort, und sie bleibt über Neustarts
erhalten. Die stabile Version hat diese Entitäten bewusst nicht.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DEFAULT_OPTIONS


def option(entry: ConfigEntry, key: str):
    return {**DEFAULT_OPTIONS, **entry.options}.get(key)


def option_setzen(hass: HomeAssistant, entry: ConfigEntry, key: str, wert) -> None:
    neu = {**DEFAULT_OPTIONS, **entry.options, key: wert}
    hass.config_entries.async_update_entry(entry, options=neu)
