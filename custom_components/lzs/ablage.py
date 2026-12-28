"""Sicherung in .storage, die einen Schreibfehler auch meldet (0.1.63) und einen Stromausfall übersteht (0.1.65)."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import SICHERN_WIEDER_MAX_S, SICHERN_WIEDER_S


class Ablage(Store[Any]):
    """Wie Store von Home Assistant, nur gibt async_save einen Schreibfehler weiter (OSError).

    HA fängt ihn selbst ab und schreibt ihn nur ins Log. Für die Integration galt deshalb jede Sicherung als gelungen, auch bei
    voller oder nur noch lesbarer Platte: Sie löschte danach Paketdateien, deren Rest nur noch im Speicher stand, und meldete beim
    Beenden „gesichert für den nächsten Start“, obwohl die Zeilen verloren waren.

    0.1.65: atomic_writes schreibt mit fsync. Sonst liegt die Datei nach dem Speichern noch bis zu 30 Sekunden nur im
    Arbeitsspeicher, und je nach Dateisystem ist sie nach einem Stromausfall leer – samt allem, was vorher darin stand.
    """

    def __init__(self, hass: HomeAssistant, version: int, key: str) -> None:
        super().__init__(hass, version, key, atomic_writes=True)

    _schreibfehler: Exception | None = None
    _gescheitert = 0
    _wieder_ab = 0.0

    async def _async_write_data(self, *args: Any, **kwargs: Any) -> None:
        # *args: Ältere HA-Versionen übergeben zusätzlich den Pfad. Heißt die Methode einmal anders, bleibt es beim Verhalten von HA.
        self._schreibfehler = None
        try:
            await super()._async_write_data(*args, **kwargs)
        except Exception as err:
            self._schreibfehler = err
            raise

    async def async_save(self, data: Any) -> None:
        self._schreibfehler = None
        await super().async_save(data)
        if self._schreibfehler is None:
            self._gescheitert = 0
            return
        self._gescheitert += 1
        warte = 0 if self._gescheitert == 1 else min(SICHERN_WIEDER_S * 2 ** min(self._gescheitert - 2, 10), SICHERN_WIEDER_MAX_S)
        self._wieder_ab = time.monotonic() + warte
        raise OSError(f"{self.key}: {self._schreibfehler}") from self._schreibfehler

    @property
    def gestoert(self) -> bool:
        """Ist die letzte Sicherung gescheitert, die Platte also voll oder nur noch lesbar?"""
        return self._gescheitert > 0

    @property
    def darf_wieder(self) -> bool:
        """Eine gescheiterte Sicherung jetzt wiederholen? Zuerst sofort, dann mit wachsendem Abstand: HA schreibt zu jedem Versuch
        einen langen Fehler ins Log, und das liegt meist auf derselben vollen Platte."""
        return not self._gescheitert or time.monotonic() >= self._wieder_ab
