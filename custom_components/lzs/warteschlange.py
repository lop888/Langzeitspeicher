"""Warteschlange auf der HA-Platte (ab 0.1.31, Punkt 4).

Ist der db-server nicht erreichbar, wird der Puffer etwa jede Minute zu einem Paket
versiegelt und als eigene Datei abgelegt. Jedes Paket hat ab dem Versiegeln eine feste
UUID; geliefert wird es genau unter dieser UUID (db.Lieferung.id). Ein Paket, das schon
angekommen ist, dessen Datei aber wegen Absturz/Stromausfall noch liegt, erkennt die DB
an der UUID im Lieferprotokoll ("schon_erhalten") – es gibt also keine Doppelten.

Gespeichert werden die Zeilen noch mit entity_id und Attributsatz (nicht mit DB-Nummern):
Neue Entitäten und Attributsätze lassen sich während des Ausfalls nicht registrieren.

Eine Datei je Paket: Das Ablegen schreibt nur das neue Paket (nicht jedes Mal die ganze
Warteschlange), geliefert wird die Datei gelöscht. Schreiben atomar (tmp + fsync + replace).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
import uuid

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

ENDUNG = ".json"


@dataclass
class Paket:
    """Versiegelte Zeilen mit fester Lieferungs-ID."""

    zeilen: list
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    erstellt: datetime = field(default_factory=dt_util.utcnow)
    groesse: int = 0   # Bytes der Datei

    @property
    def dateiname(self) -> str:
        # Zeit vorne: Sortieren nach Name = nach Alter
        return f"{self.erstellt:%Y%m%dT%H%M%S%f}_{self.id}{ENDUNG}"

    @property
    def zaehler(self) -> int:
        return sum(1 for z in self.zeilen if z.wichtig)

    def als_json(self) -> dict:
        return {"id": str(self.id), "erstellt": self.erstellt.isoformat(),
                "zeilen": [z.als_json() for z in self.zeilen]}


def _schreiben(pfad: str, text: str) -> int:
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    tmp = pfad + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, pfad)
    return os.path.getsize(pfad)


def _loeschen(pfad: str) -> None:
    try:
        os.remove(pfad)
    except FileNotFoundError:
        pass


def _alle_lesen(ordner: str) -> list[tuple[str, str, int]]:
    if not os.path.isdir(ordner):
        return []
    aus = []
    for name in sorted(os.listdir(ordner)):
        pfad = os.path.join(ordner, name)
        if name.endswith(".tmp"):
            os.remove(pfad)   # abgebrochenes Schreiben: das Original (falls da) ist unverändert
            continue
        if not name.endswith(ENDUNG):
            continue
        with open(pfad, encoding="utf-8") as f:
            aus.append((name, f.read(), os.path.getsize(pfad)))
    return aus


class Warteschlange:
    """Pakete auf der Platte, älteste zuerst."""

    def __init__(self, hass: HomeAssistant, ordner: str, zeile_aus_json) -> None:
        self.hass = hass
        self.ordner = ordner
        self._zeile_aus_json = zeile_aus_json
        self.pakete: list[Paket] = []
        self.unlesbar: list[str] = []

    def _pfad(self, p: Paket) -> str:
        return os.path.join(self.ordner, p.dateiname)

    async def laden(self) -> int:
        """Pakete vom letzten Lauf einlesen. Unlesbare Dateien bleiben liegen (nichts löschen)."""
        self.pakete = []
        self.unlesbar = []
        for name, text, groesse in await self.hass.async_add_executor_job(_alle_lesen, self.ordner):
            try:
                d = json.loads(text)
                p = Paket(zeilen=[self._zeile_aus_json(z) for z in d["zeilen"]], id=uuid.UUID(d["id"]),
                          erstellt=datetime.fromisoformat(d["erstellt"]), groesse=groesse)
            except Exception as err:  # noqa: BLE001
                self.unlesbar.append(name)
                _LOGGER.error("Warteschlange: Datei %s unlesbar, bleibt liegen: %s", name, err)
                continue
            self.pakete.append(p)
        return sum(len(p.zeilen) for p in self.pakete)

    async def ablegen(self, zeilen: list) -> Paket:
        """Neues Paket versiegeln und sicher speichern. Fehler gehen an den Aufrufer."""
        p = Paket(zeilen=zeilen)
        p.groesse = await self.hass.async_add_executor_job(
            _schreiben, self._pfad(p), json.dumps(p.als_json(), separators=(",", ":")))
        self.pakete.append(p)
        return p

    async def ersetzen(self, p: Paket, zeilen: list) -> None:
        """Paket nach dem Kürzen neu schreiben (gleiche UUID). Leer -> Datei weg."""
        if not zeilen:
            await self.entfernen(p)
            return
        p.zeilen = zeilen
        p.groesse = await self.hass.async_add_executor_job(
            _schreiben, self._pfad(p), json.dumps(p.als_json(), separators=(",", ":")))

    async def entfernen(self, p: Paket) -> None:
        await self.hass.async_add_executor_job(_loeschen, self._pfad(p))
        self.pakete = [q for q in self.pakete if q is not p]

    @property
    def zeilen(self) -> int:
        return sum(len(p.zeilen) for p in self.pakete)

    @property
    def groesse(self) -> int:
        return sum(p.groesse for p in self.pakete)

    @property
    def zaehler(self) -> int:
        return sum(p.zaehler for p in self.pakete)

    @property
    def aeltester(self) -> datetime | None:
        return min((z.zeit for p in self.pakete for z in p.zeilen), default=None)
