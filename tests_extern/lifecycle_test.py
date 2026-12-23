"""Abnahmetest für das optionale LZS-Index-Logbuch; Aufruf und Orakel: README.md."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
from datetime import timedelta
from hashlib import sha256
from importlib.metadata import version
import json
import logging
from pathlib import Path
import platform
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import patch

from db_attrappe import ALT, NEU, SPAET, LogDB, initialisieren, lesen, mess_db

HERE = Path(__file__).resolve().parent
ENTRY = "01J00000000000000000000001"
STOP = "shutdown"
UNLOAD = "unload"
TICK = "takt"
CASES = (
    (STOP, True, "rename"), (STOP, False, "rename"),
    (UNLOAD, True, "rename"), (UNLOAD, False, "rename"),
    (TICK, True, "rename"), (TICK, False, "rename"),
    (STOP, True, "leer"), (STOP, False, "leer"),
    (STOP, True, "spaet"), (TICK, False, "checkpoint"),
)


def store_lesen(root):
    key = f"lzs_{ENTRY}_logbuch"
    path = root / ".storage" / key
    if not path.is_file():
        return None
    envelope = json.loads(path.read_text(encoding="utf-8"))
    assert envelope["key"] == key and envelope["version"] == 1
    return envelope["data"]


def id_sicht(rows):
    """Signaturen der markierten Ereignisse; der vorab gesetzte Basisdatensatz entfällt."""
    return [(r["art"], r["entity_id"], r["alt"], r["neu"]) for r in rows if r["art"] != "basis"]


def ha_sicht(hass):
    from homeassistant.helpers import entity_registry as er

    eid = er.async_get(hass).async_get_entity_id("sensor", "lzs", f"{ENTRY}_index_aenderung")
    state = hass.states.get(eid)
    assert state is not None
    a = state.attributes
    return {"entity": eid, "zustand": state.state, "offen": a["offen"],
            "gesamt": a["eintraege_gesamt"], "eintraege": list(a["eintraege"])}


def snapshot(root, hass=None, lb=None):
    out = {"store": store_lesen(root), "db": lesen(root / "test.sqlite")}
    if lb is not None:
        # Nur beobachten; keine internen Queues oder Statusflags setzen.
        out["ram"] = {"offen": list(lb._offen), "stand_offen": dict(lb._stand_offen),
                      "letzte": list(lb.letzte), "gestoppt": lb._gestoppt}
    if hass is not None:
        out["sensor"] = ha_sicht(hass)
    return out


async def takt(hass):
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    # HA-Testhelfer lässt den tatsächlich registrierten 60-s-Timer feuern. Kein _takt()-Direktaufruf.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=65))
    await hass.async_block_till_done(wait_background_tasks=True)


async def takt_zur_zeit(hass, modul, zeit):
    """Nur die Logbuch-Wanduhr vorziehen; fällige Arbeit läuft über den echten Timer."""
    from homeassistant.util import dt as dt_util

    with patch.object(modul, "dt_util", wraps=dt_util) as uhr:
        uhr.utcnow.return_value = zeit
        await takt(hass)


async def lauf(root, pfad, online, reiz, *, neustart):
    from homeassistant import bootstrap, config_entries, loader
    from homeassistant.const import (EVENT_HOMEASSISTANT_CLOSE, EVENT_HOMEASSISTANT_FINAL_WRITE,
                                     EVENT_HOMEASSISTANT_STOP)
    from homeassistant.core import CoreState, HomeAssistant, callback
    from homeassistant.helpers import entity_registry as er
    from homeassistant.util import dt as dt_util
    from custom_components.lzs import const as c, logbuch as lbmod

    dbfile = root / "test.sqlite"
    netz = {"online": online if not neustart else False, "versuche": 0}
    dbs = []
    def connect(*_args, **_kw):
        dbs.append(LogDB(dbfile, netz))
        return dbs[-1]

    hass = HomeAssistant(str(root))
    hass.config.skip_pip = True
    hass.config.skip_pip_packages = []
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    assert (await bootstrap.async_load_base_functionality(hass)) is not False
    phasen = []
    @callback
    def merke(event):
        phasen.append([str(event.event_type), hass.state.value])
    for event in (EVENT_HOMEASSISTANT_STOP, EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_HOMEASSISTANT_CLOSE):
        hass.bus.async_listen_once(event, merke)

    out = {}
    with ExitStack() as stack:
        stack.enter_context(patch("custom_components.lzs.Datenbank", return_value=mess_db(dbfile)))
        stack.enter_context(patch.object(lbmod, "Datenbank", side_effect=connect))
        # Keine Änderung an Store, Event-Bus, Registries, Entry-Lifecycle oder Schreiber/Logbuch.
        try:
            if neustart:
                # Kein MockConfigEntry: dieselbe ID und Option aus HAs persistierter Konfiguration laden.
                entry = hass.config_entries.async_get_known_entry(ENTRY)
                assert entry.options[c.OPT_LOGBUCH]
                assert await hass.config_entries.async_setup(ENTRY)
            else:
                entry = config_entries.ConfigEntry(
                    domain=c.DOMAIN, entry_id=ENTRY, source="user", unique_id="qa-lzs",
                    title="QA LZS", version=1, minor_version=1, discovery_keys=MappingProxyType({}),
                    subentries_data=(), data={"host": "db.invalid", "port": 5432, "database": "qa_main",
                    "schema": "lzs", "username": "test", "password": ""}, options={
                        c.OPT_LOGBUCH: True, c.OPT_LOGBUCH_DB: "qa_log", c.OPT_STARTSPERRE: 0,
                        c.OPT_DEFAULT: "nichts", c.OPT_INC_ENTITIES: [SPAET], c.OPT_INTERVAL: 3600,
                    },
                )
                await hass.config_entries.async_add(entry)
            assert entry.state is config_entries.ConfigEntryState.LOADED, entry.state
            lb = entry.runtime_data.logbuch
            assert lb is not None
            await lb._start_task  # Barriere; startet keinen zusätzlichen Takt.
            await hass.async_start()
            await hass.async_block_till_done()
            assert hass.is_running and netz["versuche"] == 1
            reg = er.async_get(hass)
            if neustart:
                out["geladen"] = snapshot(root, hass, lb)
                out["registry_neu"] = reg.async_get(NEU) is not None
                # Erst offline laden und *beobachten*. Danach getrennt: DB online + Retry fällig.
                netz["online"] = True
                weit = dt_util.utcnow() + timedelta(seconds=lbmod.NEU_VERBINDEN_S + 2)
                await takt_zur_zeit(hass, lbmod, weit)
                assert netz["versuche"] == 2 and lb._db is not None
                out["wieder_online"] = snapshot(root, hass, lb)

                # Aktueller Sensorzustand wieder verfügbar. Nicht vor Ablauf der normalen
                # Einschwing- und Stabilitätsfristen auf "nicht wiederherstellbar" schließen.
                ziel = NEU if out["registry_neu"] else SPAET if reiz == "spaet" else None
                if ziel:
                    hass.states.async_set(ziel, "42", {"unit_of_measurement": "W"})
                    await hass.async_block_till_done()
                eingeschwungen = weit + timedelta(seconds=lbmod.EINSCHWING_S + 1)
                await takt_zur_zeit(hass, lbmod, eingeschwungen)
                await takt_zur_zeit(hass, lbmod, eingeschwungen + timedelta(seconds=lbmod.STABIL_S + 1))
                assert lb._bereit and not lb._kandidaten and lb.status == "ok"
                out["nach_abgleich"] = snapshot(root, hass, lb)
            else:
                if reiz in ("rename", "checkpoint"):
                    old = reg.async_get_or_create("sensor", "qa", "zaehler", suggested_object_id="qa_alt")
                    assert old.entity_id == ALT and ALT in entry.runtime_data.schreiber.index_entitaeten()
                    reg.async_update_entity(ALT, new_entity_id=NEU)
                elif reiz == "spaet":
                    # Erst die finale Messlieferung legt diese Entität im Index an.
                    hass.states.async_set(SPAET, "42", {"unit_of_measurement": "W"})
                await hass.async_block_till_done()
                out["vorher"] = snapshot(root, hass, lb)
                if pfad == UNLOAD:
                    assert await hass.config_entries.async_unload(ENTRY)
                    await hass.async_block_till_done()
                elif pfad == TICK:
                    if reiz == "checkpoint":
                        weit = dt_util.utcnow() + timedelta(seconds=lbmod.NEU_VERBINDEN_S + 2)
                        await takt_zur_zeit(hass, lbmod, weit)
                        assert netz["versuche"] == 2
                    else:
                        await takt(hass)
                if pfad != STOP:
                    out["nach_kontrolle"] = snapshot(root, None if pfad == UNLOAD else hass, lb)
            await hass.async_stop()  # kein force=True; kein manuelles FINAL_WRITE, kein impliziter Unload
            assert hass.state is CoreState.stopped
            assert [p[1] for p in phasen] == ["STOPPING", "FINAL_WRITE", "NOT_RUNNING"], phasen
            out["phasen"] = phasen
            out["entry_nach_stop"] = entry.state.name.upper()
            out["nachher"] = snapshot(root, lb=lb)
            out["schreiber_store"] = (root / ".storage" / f"lzs_{ENTRY}_quarantaene").is_file()
        finally:
            if hass.is_running:
                await hass.async_stop()
            for db in dbs:
                db.aufraeumen()  # nur SQLite-Handle schließen, kein Logbuch-Flush
    return out


def db_ereignisse(rows):
    return [{k: v for k, v in r.items() if k != "quelle"} for r in rows if r["art"] != "basis"]


def ohne_id(eintraege):
    """LZS 0.1.40 speichert je Eintrag eine Ereignis-ID; die Attrappe hat dafür keine Spalte."""
    return [{k: v for k, v in e.items() if k != "id"} for e in eintraege]


def pruefen(pfad, online, reiz, a, b):
    """Erst Vorbedingungen/Positivkontrollen, dann das fachliche Erhaltungs-Orakel."""
    rename = ("umbenannt", NEU, ALT, NEU)
    spaet = ("neu", SPAET, None, "W")
    erwartet = [rename] if reiz in ("rename", "checkpoint") else ([spaet] if reiz == "spaet" else [])
    vorher, ende = a["vorher"], a["nachher"]
    initial = [] if reiz == "spaet" else erwartet
    assert id_sicht(vorher["ram"]["offen"]) == id_sicht(vorher["sensor"]["eintraege"]) == initial
    assert vorher["sensor"]["offen"] == len(initial) and id_sicht(vorher["db"]["journal"]) == []
    assert vorher["store"] is None and a["schreiber_store"]
    if initial:
        assert vorher["ram"]["stand_offen"].get(ALT, "fehlt") is None
        assert vorher["sensor"]["zustand"] != "unknown"
    if reiz == "spaet":
        assert SPAET not in [r["entity_id"] for r in vorher["db"]["messindex"]]
        assert SPAET in [r["entity_id"] for r in ende["db"]["messindex"]]
    assert a["entry_nach_stop"] == ("NOT_LOADED" if pfad == UNLOAD else "LOADED")
    if pfad == UNLOAD:
        assert a["nach_kontrolle"]["ram"]["gestoppt"]
        assert a["nach_kontrolle"]["store"] == ende["store"]
        assert a["nach_kontrolle"]["db"] == ende["db"]

    db_vor_boot = id_sicht(ende["db"]["journal"])
    disk = (ende["store"] or {"offen": [], "stand_offen": {}})
    # HA-Store muss vor Onlinegang tatsächlich in ein neues Logbuch geladen sein.
    assert b["geladen"]["ram"]["offen"] == disk["offen"]
    assert b["geladen"]["ram"]["stand_offen"] == disk["stand_offen"]
    assert b["geladen"]["db"] == ende["db"]
    assert b["geladen"]["sensor"]["offen"] == len(disk["offen"])
    if initial:
        assert b["registry_neu"], "Sogar der Registry-Name muss den Neustart überleben"
    final = b["wieder_online"]
    erhalten = id_sicht(final["db"]["journal"])
    abgeglichen = b["nach_abgleich"]["db"]
    assert abgeglichen["journal"] == final["db"]["journal"] == b["nachher"]["db"]["journal"]
    if reiz == "spaet":
        assert any(r["entity_id"] == SPAET and r["einheit"] == "W" for r in abgeglichen["stand"])
    assert final["ram"]["offen"] == [] and not final["ram"]["stand_offen"]
    assert len(erhalten) <= 1 and len(db_vor_boot) <= 1  # keine Doppelbuchung
    assert final["sensor"]["gesamt"] == 1 + len(erhalten)  # eine alte Basis vorab
    soll = ohne_id(vorher["ram"]["offen"] if initial else ende["ram"]["offen"])
    if erhalten:
        if reiz == "spaet" and not soll:
            # 0.1.40: der späte Eintrag ist beim Stopp schon geschrieben, das alte RAM also leer
            assert [(r["art"], r["entity_id"], r["notiz"]) for r in db_ereignisse(final["db"]["journal"])] == [("neu", SPAET, "in den Index aufgenommen")]
        else:
            assert db_ereignisse(final["db"]["journal"]) == soll  # inkl. Originalzeit und Notiz
        assert (final["store"] or {}).get("offen") == []
    if disk["offen"]:
        assert ohne_id(disk["offen"]) == soll
    assert (final["sensor"]["zustand"] != "unknown")  # Kopf aus DB, kein Ersatz für Ereignisnachweis
    if pfad == UNLOAD or (pfad == TICK and (online or reiz == "checkpoint")):
        assert erhalten == erwartet, "Positivkontrolle: Ereignis nicht genau einmal angekommen"
        if online:
            assert db_vor_boot == erwartet
            assert NEU in [r["entity_id"] for r in final["db"]["stand"]]
        else:
            assert id_sicht(disk["offen"]) == erwartet and not db_vor_boot
            assert disk["stand_offen"] == vorher["ram"]["stand_offen"]
        assert ALT not in [r["entity_id"] for r in final["db"]["stand"]]
    if reiz == "leer":
        assert erhalten == [] and id_sicht(ende["ram"]["offen"]) == []
    if pfad == TICK and not online and reiz == "rename":
        assert id_sicht(a["nach_kontrolle"]["ram"]["offen"]) == erwartet
    if erwartet and not erhalten:
        assert id_sicht(ende["ram"]["offen"]) == erwartet  # alter Python-Verweis ≠ Wiederherstellung
        assert db_vor_boot == id_sicht(disk["offen"]) == []
        assert [r["entity_id"] for r in final["db"]["stand"]] == [ALT]
    return "VERLUST" if erhalten != erwartet else ("KONTROLLE_LEER" if not erwartet else "ERHALTEN")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--release", required=True, type=Path, help="Release-Ordner mit custom_components und tests")
    ap.add_argument("--fall", choices=[f"{p}-{'on' if o else 'off'}-{r}" for p, o, r in CASES])
    ap.add_argument("--json", type=Path, help="Messprotokoll (optional, neuer Dateiname)")
    ap.add_argument("--strict", action="store_true", help="Exit 1 bei fachlichem Verlust, nicht nur bei QA-Fehler")
    args = ap.parse_args()
    if not __debug__:
        ap.error("Assertions benötigt: nicht mit -O ausführen")
    sys.dont_write_bytecode = True
    root = args.release.resolve(strict=True)
    comp = root / "custom_components" / "lzs"
    assert json.loads((comp / "manifest.json").read_text(encoding="utf-8"))["version"].startswith("0.1.")
    sys.path[:0] = [str(root), str(root / "tests")]
    import homeassistant  # vor pytest-HA-Helpern laden (Voluptuous-Kompatibilität)
    import custom_components.lzs as lzs
    assert Path(lzs.__file__).resolve() == (comp / "__init__.py").resolve()
    logging.basicConfig(level=logging.ERROR)
    record = {"release": "lzs 0.1.39, stable", "ha": version("homeassistant"),
              "python": platform.python_version(), "pytest_ha": version("pytest-homeassistant-custom-component"),
              "sqlite": sqlite3.sqlite_version, "sha256": {p: sha256((comp / p).read_bytes()).hexdigest()
              for p in ("__init__.py", "logbuch.py", *sorted(x.name for x in comp.glob("schreiber*.py")), "sensor.py")}, "faelle": {}}
    for pfad, online, reiz in CASES:
        key = f"{pfad}-{'on' if online else 'off'}-{reiz}"
        if args.fall and key != args.fall:
            continue
        with TemporaryDirectory(prefix="lauf-", dir=HERE) as tmp:
            tmp = Path(tmp)
            initialisieren(tmp / "test.sqlite")
            a = asyncio.run(lauf(tmp, pfad, online, reiz, neustart=False))
            b = asyncio.run(lauf(tmp, pfad, online, reiz, neustart=True))
            status = pruefen(pfad, online, reiz, a, b)
            record["faelle"][key] = {"ergebnis": status, "erster_lauf": a, "frischer_lauf": b}
            print(f"{key:30} {status}", flush=True)
    if args.json:
        with args.json.open("x", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
            f.write(chr(10))
    return int(args.strict and any(f["ergebnis"] == "VERLUST" for f in record["faelle"].values()))


if __name__ == "__main__":
    sys.exit(main())
