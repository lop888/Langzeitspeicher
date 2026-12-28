"""Abnahme gegen die echte Datenbank (0.1.66, Prüfbericht zu 0.1.65, W01 und W02): dieselbe Lieferung bekommt nie eine zweite UUID.

Der db-server ist weg (der Port ist zu), HA legt jede Minute ein Paket auf seine Platte. Dabei scheitert ein Schritt: vor, bei oder nach
dem Umbenennen der Datei. Danach läuft HA weiter, stürzt ab oder wird beendet, der db-server kommt zurück, alles wird nachgeliefert.
Gezählt wird in den Tabellen selbst:
  - messung: jeder Wert, den HA hatte, genau einmal, mit seiner Zeit. Nach einem Absturz darf fehlen, was nie auf der Platte stand;
  - lieferung: jede UUID, die je in einer Datei stand, genau einmal, mit ihrer Zeilenzahl, und zusammen genau so viele Zeilen wie messung.
Die letzten Tests brauchen root: HA schreibt auf ein eigenes ext4-Abbild, und mitten im Schreiben hält das Dateisystem wirklich an
(wie bei einem Stromausfall). Alles danach scheitert mit einem echten EIO, und nach dem Einhängen ist nur noch da, was auf der Platte stand.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=5440 python3 -m pytest -q tests_extern/e2e/test_e2e_paket_identitaet.py

E2E_NUR_TABELLEN=1: nicht schon anhalten, wenn dieselbe Zeile in zwei Dateien steht, sondern erst an den Tabellen (Gegenprobe mit 0.1.65).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import time
from unittest.mock import patch

import asyncpg
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

import e2e_hilfe as h
from platte_fehler import DABEI, DANACH, GROESSE_DANACH, VORHER, platte
from proxy import Proxy

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
DBN, SCH = "lzs_test_paket", "lzs_paket"
MIN = timedelta(minutes=1)
ALLE = [*VORHER, *DABEI, GROESSE_DANACH, *DANACH]
NUR_TABELLEN = bool(os.environ.get("E2E_NUR_TABELLEN"))
ECHTE_DATEI = storage._FileStoreIO          # bevor die Testumgebung den Speicher von HA durch ein Wörterbuch ersetzt


@pytest.fixture
def echte_ablage(hass: HomeAssistant, monkeypatch) -> None:
    """Auch die Sicherung von lzs (.storage) geht wirklich auf die Platte."""
    monkeypatch.setattr(storage, "_FileStoreIO", ECHTE_DATEI)


@pytest.fixture(scope="module")
def schema():
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)


@pytest.fixture
async def leitung(hass: HomeAssistant, echte_ablage):
    h.stoerungen_dulden(hass)
    p = Proxy(h.HOST, h.PORT)
    await p.start()
    yield p
    await p.stop()


class Haus:
    """HA mit drei Sensoren und einem eigenen Ordner; jede Minute neue Werte."""

    nr = 0

    def __init__(self, hass: HomeAssistant, freezer, leitung: Proxy, ordner) -> None:
        Haus.nr += 1
        self.hass, self.freezer, self.leitung, self.ordner = hass, freezer, leitung, str(ordner)
        self.t0 = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
        self.minute = 0
        self.namen = [f"sensor.f{Haus.nr}_{x}" for x in ("leistung", "zaehler", "selten")]
        self.gesetzt: dict[tuple[str, datetime], float] = {}
        self.uuids: dict[str, int] = {}
        hass.config.config_dir = self.ordner
        freezer.move_to(self.t0)
        self.eintrag = MockConfigEntry(domain=DOMAIN, data={**h.daten(DBN, SCH), "port": leitung.port, "ssl": "aus"},
                                       options={**DEFAULT_OPTIONS, "startsperre": 0, "logbuch_aktiv": False, "exc_domains": ["zone"]})
        self.eintrag.add_to_hass(hass)

    @property
    def s(self):
        return self.eintrag.runtime_data.schreiber

    async def starten(self) -> None:
        assert await self.hass.config_entries.async_setup(self.eintrag.entry_id)
        await self.hass.async_block_till_done()

    async def beenden(self, absturz: bool = False) -> None:
        if absturz:
            with patch.object(self.s, "_letzter_versuch"):
                assert await self.hass.config_entries.async_unload(self.eintrag.entry_id)
        else:
            assert await self.hass.config_entries.async_unload(self.eintrag.entry_id)
            assert list(Path(self.ordner, ".storage").glob(f"{DOMAIN}_*_quarantaene")), "die Sicherung ist eine echte Datei"
        await self.hass.async_block_till_done()
        for eid in self.namen:
            self.hass.states.async_remove(eid)
        self.dateien()

    async def laufen(self, minuten: int) -> None:
        for _ in range(minuten):
            self.minute += 1
            jetzt = self.t0 + self.minute * MIN
            self.freezer.move_to(jetzt)
            for i, eid in enumerate(self.namen):
                if i == 2 and self.minute % 4 != 1:
                    continue
                wert = float(1000 * (i + 1) + self.minute)
                self.gesetzt[eid, jetzt] = wert
                self.hass.states.async_set(eid, str(wert), {"state_class": "total_increasing" if i == 1 else "measurement",
                                                            "unit_of_measurement": "kWh" if i == 1 else "W"})
            await self.hass.async_block_till_done()
            for _ in range(3):
                self.s._naechster_versuch = None
                await self.s.leeren()
            self.dateien()

    def dateien(self) -> set[tuple[str, datetime]]:
        """Alle Pakete auf der Platte: keine Zeile darf in zweien stehen. Merkt sich jede UUID, die es je gab."""
        zeilen: list[tuple[str, datetime]] = []
        for ordner in Path(self.ordner, ".storage").glob(f"{DOMAIN}_*_warteschlange"):
            for f in ordner.glob("*.json"):
                d = json.loads(f.read_text(encoding="utf-8"))
                self.uuids[d["id"]] = len(d["zeilen"])
                zeilen += [(z[1], datetime.fromisoformat(z[0])) for z in d["zeilen"]]
        assert len(zeilen) == len(set(zeilen)) or NUR_TABELLEN, "dieselbe Zeile in zwei Dateien"
        return set(zeilen)

    async def pruefen(self, erlaubt_ab: datetime | None = None, erlaubt_bis: datetime | None = None) -> None:
        """Der Bestand der Tabellen. erlaubt: Aus dieser Zeit darf nach einem Absturz etwas fehlen, aber nichts doppelt sein."""
        assert self.s.puffer_laenge == 0 and self.s._fehler_in_folge == 0 and self.dateien() == set()
        con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
        try:
            await con.execute(f'SET search_path = "{SCH}", public')
            da = [((r["entity_id"], r["zeit"]), r["wert_num"]) for r in await con.fetch(
                "SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id "
                "WHERE e.entity_id = ANY($1) AND m.wert_num IS NOT NULL ORDER BY 1, 2", self.namen)]
            doppelt = await con.fetch("SELECT e.entity_id, m.zeit, count(*) FROM messung m JOIN entitaet e ON e.id = m.entitaet_id "
                                      "WHERE e.entity_id = ANY($1) GROUP BY 1, 2 HAVING count(*) > 1", self.namen)
            lief = {str(r["id"]): (r["zeilen_soll"], r["zeilen_ist"]) for r in await con.fetch("SELECT * FROM lieferung")}
            gesamt = await con.fetchval("SELECT count(*) FROM messung")
        finally:
            await con.close()
        fehlt = {k: v for k, v in self.gesetzt.items() if k not in dict(da)}
        assert not doppelt, f"doppelt in der Tabelle messung: {[(r[0], f'{r[1]:%H:%M}', r[2]) for r in doppelt][:6]}"
        assert len(da) == len(dict(da)) and all(self.gesetzt[k] == v for k, v in da), "falscher Wert"
        if erlaubt_ab is None:
            assert not fehlt, sorted(fehlt.items(), key=str)[:5]
        else:
            assert all(erlaubt_ab < z <= erlaubt_bis for _e, z in fehlt), sorted(fehlt.items(), key=str)[:5]
        assert all(soll == ist for soll, ist in lief.values()) and sum(ist for _s, ist in lief.values()) == gesamt
        assert {u: lief.get(u, (None, None))[1] for u in self.uuids} == self.uuids, "jede Datei kam genau unter ihrer UUID an"


def _melden(schritt, danach, haus) -> None:
    h.ergebnis(f"{schritt:28} {danach:10} {len(haus.gesetzt)} Werte, {len(haus.uuids)} Pakete: jeder genau einmal")


@pytest.mark.parametrize("danach", ["weiter", "absturz", "beenden"])
@pytest.mark.parametrize("mal", [1, 3])
@pytest.mark.parametrize("schritt", ALLE)
async def test_fehler_beim_schreiben_eines_pakets(hass: HomeAssistant, freezer, schema, leitung, tmp_path, schritt, mal, danach) -> None:
    a = Haus(hass, freezer, leitung, tmp_path)
    await a.starten()
    await a.laufen(2)
    await leitung.stoeren("abweisen")
    await a.laufen(3)
    with platte(schritt, mal=mal) as zahl:
        await a.laufen(5)
    assert zahl == [mal] or schritt == GROESSE_DANACH
    ab = bis = None
    if danach != "weiter":
        auf_platte = a.dateien()
        im_speicher = [k for k in a.gesetzt if k not in auf_platte and k[1] > a.t0 + 2 * MIN]
        if danach == "absturz" and im_speicher:
            ab, bis = a.t0 + (a.minute - 1) * MIN, a.t0 + a.minute * MIN       # höchstens die letzte Minute
        await a.beenden(absturz=danach == "absturz")
        await leitung.oeffnen()
        await a.starten()
    await leitung.oeffnen()
    await a.laufen(4)
    await a.pruefen(ab, bis)
    assert not getattr(a.s.warteschlange, "ungesichert", [])
    await a.beenden()
    _melden(schritt, danach, a)


@pytest.mark.parametrize("danach", ["weiter", "absturz", "beenden"])
@pytest.mark.parametrize("mal", [1, None])
@pytest.mark.parametrize("schritt", ALLE)
async def test_fehler_bei_geretteten_zeilen(hass: HomeAssistant, freezer, schema, leitung, tmp_path, schritt, mal, danach) -> None:
    """HA wurde kurz nach dem Beginn des Ausfalls beendet: Seine letzten Werte stehen in der Sicherung und werden beim nächsten Start
    versiegelt. Das scheitert, und eine Minute später kommen neue Werte dazu."""
    a = Haus(hass, freezer, leitung, tmp_path)
    await a.starten()
    await a.laufen(1)
    await leitung.stoeren("abweisen")
    await a.laufen(1)
    await a.beenden()
    a.minute += 2
    with platte(schritt, mal=mal):
        freezer.move_to(a.t0 + a.minute * MIN)
        await a.starten()
        assert a.s.offline and a.s.puffer_laenge >= 2
        await a.laufen(1)
    await a.laufen(2)
    ab = bis = None
    if danach != "weiter":
        if danach == "absturz" and any(k not in a.dateien() for k in a.gesetzt if k[1] > a.t0 + MIN):
            ab, bis = a.t0 + (a.minute - 1) * MIN, a.t0 + a.minute * MIN
        await a.beenden(absturz=danach == "absturz")
        await leitung.oeffnen()
        await a.starten()
    await leitung.oeffnen()
    await a.laufen(4)
    await a.pruefen(ab, bis)
    await a.beenden()
    _melden(f"Rest: {schritt}", danach, a)


async def test_bis_zuletzt_keine_datei(hass: HomeAssistant, freezer, schema, leitung, tmp_path) -> None:
    """Das Umbenennen geht bis zum Beenden von HA nicht. Dann steht das Paket mit seiner UUID in der Sicherung und kommt von dort an."""
    a = Haus(hass, freezer, leitung, tmp_path)
    await a.starten()
    await a.laufen(2)
    await leitung.stoeren("abweisen")
    await a.laufen(2)
    with platte("umbenennen"):
        await a.laufen(4)
        kennung = str(a.s.warteschlange.pakete[-1].id)
        await a.beenden()
    d = json.loads(next(Path(a.ordner, ".storage").glob(f"{DOMAIN}_*_quarantaene")).read_text(encoding="utf-8"))["data"]
    assert [p["id"] for p in d["pakete"]] == [kennung] and d["puffer"] and kennung not in a.uuids
    await leitung.oeffnen()
    await a.starten()
    await a.laufen(3)
    await a.pruefen()
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        assert await con.fetchval(f'SELECT zeilen_ist FROM "{SCH}".lieferung WHERE id = $1::uuid', kennung) == len(d["pakete"][0]["zeilen"])
    finally:
        await con.close()
    await a.beenden()
    d = json.loads(next(Path(a.ordner, ".storage").glob(f"{DOMAIN}_*_quarantaene")).read_text(encoding="utf-8"))["data"]
    assert "pakete" not in d
    _melden("bis zuletzt keine Datei", "beenden", a)


# ------------------------------------------------------------------ Echte Platte

class Ext4:
    """Eigenes ext4-Abbild, eingehängt wie bei Home Assistant OS (commit=30)."""

    def __init__(self, ordner: Path) -> None:
        self.bild, self.ort = ordner / "ha.img", ordner / "platte"
        self.ort.mkdir()
        with open(self.bild, "wb") as f:
            f.truncate(48 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", str(self.bild)], check=True)
        self.einhaengen()

    def einhaengen(self) -> None:
        subprocess.run(["mount", "-o", "loop,commit=30", str(self.bild), str(self.ort)], check=True)

    def strom_weg(self) -> None:
        """Das Dateisystem hält sofort an. Was nicht auf der Platte steht, ist weg, und alles danach meldet EIO (wie strom_weg.py)."""
        fd = os.open(self.ort, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.ioctl(fd, 0x8004587D, struct.pack("I", 2))
        os.close(fd)

    def aushaengen(self) -> None:
        for _ in range(50):
            if subprocess.run(["umount", str(self.ort)], capture_output=True).returncode == 0:
                return
            time.sleep(0.1)
        raise RuntimeError("Abbild lässt sich nicht aushängen")

    def neustart(self) -> None:
        self.aushaengen()
        self.einhaengen()


@pytest.fixture
def ext4(tmp_path):
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("mkfs.ext4"):
        pytest.skip("braucht root und mkfs.ext4")
    try:
        x = Ext4(tmp_path)
    except subprocess.CalledProcessError as err:
        pytest.skip(f"Abbild lässt sich nicht einhängen: {err}")
    yield x
    x.aushaengen()


@pytest.mark.parametrize("danach", ["strom", "platte_tot"])
@pytest.mark.parametrize("paket", [1, 3])
@pytest.mark.parametrize("stelle", ["schreiben", "datei_fsync", "groesse", "umbenennen", "umbenannt_mit_fehler", "ordner_oeffnen", "ordner_fsync", "ordner_zu"])
async def test_strom_weg_mitten_im_schreiben(hass: HomeAssistant, freezer, schema, leitung, ext4, stelle, paket, danach) -> None:
    """strom: HA und seine Platte sind genau an dieser Stelle weg. platte_tot: HA läuft mit der toten Platte weiter, bis der db-server
    zurück ist, liefert aus dem Speicher und startet erst danach mit dem neu, was auf der Platte überlebt hat."""
    a = Haus(hass, freezer, leitung, ext4.ort)
    await a.starten()
    await a.laufen(2)
    await a.s._sichern(mit_puffer=False)
    await leitung.stoeren("abweisen")
    await a.laufen(paket)
    # Die Uhr des Tests steht, die echte Platte schreibt Älteres nach 30 Sekunden von selbst fest: hier gleich
    os.sync()
    tot = [False]

    def strom_weg() -> None:
        tot[0] = True
        ext4.strom_weg()

    with platte(stelle, mal=1, davor=strom_weg):
        a.dateien = lambda: set()                    # die Platte ist gleich weg
        await a.laufen(2)
    assert tot[0]
    ende = a.t0 + a.minute * MIN
    if danach == "platte_tot":
        assert a.s.puffer_laenge > 0
        await leitung.oeffnen()
        await a.laufen(2)
        assert a.s.puffer_laenge == 0, "geliefert wird trotzdem"
        ende = a.t0 + a.minute * MIN
    await a.beenden(absturz=True)
    del a.dateien
    ext4.neustart()
    vorher = a.dateien()
    await leitung.oeffnen()
    a.minute += 1
    freezer.move_to(a.t0 + a.minute * MIN)
    await a.starten()
    await a.laufen(4)
    if danach == "platte_tot":
        await a.pruefen()                            # alles kam an, und was auf der Platte überlebte, zählt nicht noch einmal
    else:
        await a.pruefen(ende - 3 * MIN, ende)        # Takt + Ablegen + der Rest der Minute, nichts Älteres
        assert vorher or paket == 1
    await a.beenden()
    _melden(f"ext4: {stelle}", danach, a)


async def test_volle_platte(hass: HomeAssistant, freezer, schema, leitung, ext4) -> None:
    """Die echte Platte läuft im Ausfall voll (ENOSPC vom Kernel) und wird wieder frei, mehrmals. Danach stimmt der Bestand."""
    a = Haus(hass, freezer, leitung, ext4.ort)
    await a.starten()
    await a.laufen(2)
    await leitung.stoeren("abweisen")
    await a.laufen(2)
    fuell = ext4.ort / "voll"
    for runde in range(3):
        with open(fuell, "wb", buffering=0) as f:
            for stueck in (65536, 4096, 1):                  # bis aufs letzte Byte
                try:
                    while f.write(b"x" * stueck):
                        pass
                except OSError as err:
                    assert err.errno == errno.ENOSPC
        await a.laufen(3)
        assert a.s.warteschlange.pakete and a.s.puffer, "voll: Das Neue wartet im Speicher"
        fuell.unlink()
        await a.laufen(2)
        assert not a.s.puffer
        if runde == 1:
            await a.beenden()
            await a.starten()
    await leitung.oeffnen()
    await a.laufen(4)
    await a.pruefen()
    await a.beenden()
    _melden("ext4: Platte voll", "weiter", a)


async def test_zum_schluss_die_ganze_datenbank(schema) -> None:
    """Alle Abläufe von oben haben in dieselbe Datenbank geschrieben: Auch zusammen steht nichts doppelt darin."""
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        await con.execute(f'SET search_path = "{SCH}", public')
        zeilen, verschieden = await con.fetchrow("SELECT count(*), count(DISTINCT (entitaet_id, zeit)) FROM messung")
        lieferungen, gemeldet = await con.fetchrow("SELECT count(*), sum(zeilen_ist) FROM lieferung")
    finally:
        await con.close()
    h.ergebnis(f"Datenbank: {zeilen} Zeilen in messung, {verschieden} verschiedene, {lieferungen} Lieferungen mit zusammen {gemeldet} Zeilen")
    assert zeilen == verschieden == (gemeldet or 0)
