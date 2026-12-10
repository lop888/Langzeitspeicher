"""Beta: Schreiben an/aus (nur im Beta-Build geladen)."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .beta_steuerung import option, option_setzen
from .const import OPT_BETA_ACTIVE
from .entity import LzsEntitaet


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([BetaAktiv(entry)])


class BetaAktiv(LzsEntitaet, SwitchEntity):
    _attr_icon = "mdi:database-arrow-up"

    def __init__(self, entry) -> None:
        super().__init__(entry, "beta_aktiv", "Beta aktiv")

    @property
    def is_on(self) -> bool:
        return bool(option(self.entry, OPT_BETA_ACTIVE))

    async def async_turn_on(self, **kwargs) -> None:
        option_setzen(self.hass, self.entry, OPT_BETA_ACTIVE, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        option_setzen(self.hass, self.entry, OPT_BETA_ACTIVE, False)
        self.async_write_ha_state()
