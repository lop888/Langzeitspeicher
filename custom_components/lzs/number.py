"""Beta: Zeitfenster Start und Länge (nur im Beta-Build geladen)."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .beta_steuerung import option, option_setzen
from .const import OPT_BETA_WINDOW_LEN, OPT_BETA_WINDOW_START
from .entity import LzsEntitaet


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([
        BetaZahl(entry, OPT_BETA_WINDOW_START, "Beta Fenster Start", 0, 59),
        BetaZahl(entry, OPT_BETA_WINDOW_LEN, "Beta Fenster Länge", 1, 60),
    ])


class BetaZahl(LzsEntitaet, NumberEntity):
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "min"
    _attr_icon = "mdi:clock-outline"

    def __init__(self, entry, key: str, name: str, minimum: int, maximum: int) -> None:
        super().__init__(entry, key, name)
        self._key = key
        self._attr_native_min_value = minimum
        self._attr_native_max_value = maximum

    @property
    def native_value(self) -> float:
        return float(option(self.entry, self._key))

    async def async_set_native_value(self, value: float) -> None:
        option_setzen(self.hass, self.entry, self._key, int(value))
        self.async_write_ha_state()
