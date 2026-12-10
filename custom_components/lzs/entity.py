"""Gemeinsame Basis der Entitäten."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import CONF_SCHEMA, DOMAIN, NAME, SIGNAL_STATS


class LzsEntitaet(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, schluessel: str, name: str) -> None:
        self.entry = entry
        self.schreiber = entry.runtime_data.schreiber
        self._attr_unique_id = f"{entry.entry_id}_{schluessel}"
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"{NAME} ({entry.data[CONF_SCHEMA]})",
            manufacturer="Eigenbau",
            model="TimescaleDB-Speicher",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_STATS.format(self.entry.entry_id), self.async_write_ha_state
            )
        )
