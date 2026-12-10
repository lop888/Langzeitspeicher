"""Beta: Modus nur Label / Zeitfenster / durchgehend (nur im Beta-Build geladen)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .beta_steuerung import option as lese_option, option_setzen
from .const import BETA_MODES, OPT_BETA_MODE
from .entity import LzsEntitaet


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([BetaModus(entry)])


class BetaModus(LzsEntitaet, SelectEntity):
    _attr_icon = "mdi:tune-variant"
    _attr_translation_key = "beta_modus"
    _attr_options = list(BETA_MODES)

    def __init__(self, entry) -> None:
        super().__init__(entry, "beta_modus", "Beta Modus")

    @property
    def current_option(self) -> str | None:
        return lese_option(self.entry, OPT_BETA_MODE)

    async def async_select_option(self, option: str) -> None:
        option_setzen(self.hass, self.entry, OPT_BETA_MODE, option)
        self.async_write_ha_state()
