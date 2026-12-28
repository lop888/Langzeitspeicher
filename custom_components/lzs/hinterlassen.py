"""Eintrag gelöscht (0.1.67): aufräumen, aber nichts wegwerfen, was noch nicht beim db-server ist.

Wartet nichts mehr, verschwinden alle Dateien des Eintrags. Warten noch Werte (der db-server war weg), bleiben sie liegen, und der Nutzer
erfährt es. Wird der Eintrag mit derselben Datenbank neu angelegt, übernimmt er sie: für ihn dasselbe wie ein Neustart. Jede Lieferung
behält dabei ihre UUID, doppelt kann nichts ankommen.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .ablage import Ablage
from .const import DOMAIN, NAME

_LOGGER = logging.getLogger(__name__)

BLEIBT = ("quarantaene", "unlesbar", "logbuch")       # kann Ungeliefertes enthalten
WEG = ("import", "export", "export_stand")            # Pläne laufender Übertragungen, gelten nur für diesen Eintrag
VERZEICHNIS = f"{DOMAIN}_hinterlassen"


def _ordner(hass: HomeAssistant, eid: str) -> str:
    return hass.config.path(".storage", f"{DOMAIN}_{eid}_warteschlange")


def _ablage(hass: HomeAssistant, eid: str, teil: str) -> Ablage:
    return Ablage(hass, 1, f"{DOMAIN}_{eid}_{teil}")


def _laenge(x: Any) -> int:
    return len(x) if isinstance(x, (list, dict)) else 0


def _zeilen_in_sicherung(daten: Any, schon: set[str]) -> int:
    """Wie viele Werte stecken in der Sicherung? schon: UUIDs, die als Datei gezählt sind. Unlesbares zählt als eins, damit es bleibt."""
    if not daten:
        return 0
    if not isinstance(daten, dict):
        return 1
    n = _laenge(daten.get("puffer"))
    for teil, feld in (("lieferungen", "datensaetze"), ("nachliefern", "datensaetze"), ("pakete", "zeilen"), ("offen", "datensaetze")):
        inhalt = daten.get(teil)
        for d in inhalt if isinstance(inhalt, list) else [inhalt] if inhalt else []:
            if not isinstance(d, dict):
                n += 1
            elif str(d.get("id")) not in schon:
                n += _laenge(d.get(feld))
    return n


def _pakete_zaehlen(ordner: str) -> tuple[int, set[str]]:
    """Im Executor: Werte in den Paketdateien und die UUIDs der Pakete. Eine unlesbare Datei zählt als eins."""
    n, ids = 0, set()
    if not os.path.isdir(ordner):
        return 0, ids
    for name in os.listdir(ordner):
        if name.endswith(".tmp"):
            continue
        try:
            with open(os.path.join(ordner, name), encoding="utf-8") as f:
                d = json.load(f)
            n += len(d["zeilen"])
            ids.add(str(d["id"]))
        except (OSError, ValueError, TypeError, KeyError):
            n += 1
    return n, ids


async def entfernt(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Nach dem Löschen des Eintrags. Wirft nie: Das Löschen selbst soll immer gelingen."""
    try:
        await _entfernt(hass, entry)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Dateien des gelöschten Eintrags „%s“ (%s) nicht aufgeräumt, sie bleiben in .storage liegen", entry.title, entry.entry_id)


async def _entfernt(hass: HomeAssistant, entry: ConfigEntry) -> None:
    eid, ordner = entry.entry_id, _ordner(hass, entry.entry_id)
    for teil in WEG:
        await _ablage(hass, eid, teil).async_remove()
    n, ids = await hass.async_add_executor_job(_pakete_zaehlen, ordner)
    n += _zeilen_in_sicherung(await _ablage(hass, eid, "quarantaene").async_load(), ids)
    n += _laenge(await _ablage(hass, eid, "unlesbar").async_load())
    lb = await _ablage(hass, eid, "logbuch").async_load()
    n += _laenge(lb.get("offen")) if isinstance(lb, dict) else 0
    if not n:
        for teil in BLEIBT:
            await _ablage(hass, eid, teil).async_remove()
        await hass.async_add_executor_job(lambda: shutil.rmtree(ordner, ignore_errors=True))
        return
    verzeichnis: Store[Any] = Ablage(hass, 1, VERZEICHNIS)
    alle = await verzeichnis.async_load()
    alle = alle if isinstance(alle, dict) else {}
    alle[eid] = {"ziel": entry.unique_id, "eintraege": n, "geloescht": dt_util.utcnow().isoformat()}
    await verzeichnis.async_save(alle)
    zahl = f"{n:,}".replace(",", ".")
    _LOGGER.warning("Eintrag „%s“ gelöscht, %s Werte waren noch nicht beim db-server. Sie bleiben in .storage (%s_%s_*). Wird der Eintrag mit "
                    "derselben Datenbank neu angelegt, liefert er sie nach", entry.title, zahl, DOMAIN, eid)
    persistent_notification.async_create(
        hass,
        f"Der Eintrag „{entry.title}“ ist gelöscht, aber {zahl} Werte waren noch nicht beim db-server.\n\n"
        "**Du willst sie behalten:** Lege den Eintrag mit derselben Datenbank neu an, dann werden sie nachgeliefert.\n\n"
        f"**Du brauchst sie nicht:** Lösche im Ordner `.storage` alles, was mit `{DOMAIN}_{eid}` beginnt.",
        title=f"{NAME}: Werte warten noch", notification_id=f"{DOMAIN}_hinterlassen_{eid}")


def _verschieben(alt: str, neu: str) -> None:
    """Im Executor: Datei für Datei. Bricht es ab, geht es beim nächsten Start weiter."""
    if not os.path.isdir(alt):
        return
    os.makedirs(neu, exist_ok=True)
    for name in sorted(os.listdir(alt)):
        os.replace(os.path.join(alt, name), os.path.join(neu, name))
    os.rmdir(alt)


async def uebernehmen(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Vor dem Start des Schreibers: Hat ein gelöschter Eintrag für dieselbe Datenbank etwas hinterlassen? Wirft nie."""
    try:
        await _uebernehmen(hass, entry)
    except Exception:  # noqa: BLE001 – die Aufzeichnung geht vor
        _LOGGER.exception("Werte eines gelöschten Eintrags nicht übernommen, sie bleiben in .storage. Neuer Versuch beim nächsten Start")


async def _uebernehmen(hass: HomeAssistant, entry: ConfigEntry) -> None:
    verzeichnis: Store[Any] = Ablage(hass, 1, VERZEICHNIS)
    alle = await verzeichnis.async_load()
    if not isinstance(alle, dict) or not entry.unique_id:
        return
    for alt, angaben in list(alle.items()):
        if alt == entry.entry_id or not isinstance(angaben, dict) or angaben.get("ziel") != entry.unique_id:
            continue
        # Erst sichern, dann löschen. Nie über eine eigene Sicherung schreiben: Darin kann Ungeliefertes stehen
        rest = False
        for teil in BLEIBT:
            von, nach = _ablage(hass, alt, teil), _ablage(hass, entry.entry_id, teil)
            daten = await von.async_load()
            if daten is not None:
                eigen = await nach.async_load()
                if eigen is None:
                    await nach.async_save(daten)
                elif eigen != daten:
                    rest = True
                    _LOGGER.warning("Sicherung %s des gelöschten Eintrags nicht übernommen: Der neue Eintrag hat schon eine eigene", von.key)
                    continue
            await von.async_remove()
        await hass.async_add_executor_job(_verschieben, _ordner(hass, alt), _ordner(hass, entry.entry_id))
        if rest:
            continue
        alle.pop(alt)
        if alle:
            await verzeichnis.async_save(alle)
        else:
            await verzeichnis.async_remove()
        persistent_notification.async_dismiss(hass, f"{DOMAIN}_hinterlassen_{alt}")
        _LOGGER.warning("%s Werte des gelöschten Eintrags für dieselbe Datenbank übernommen, sie werden nachgeliefert", angaben.get("eintraege"))
