"""0.1.63: Alles zugleich, in zufälliger Reihenfolge: db-server weg und wieder da, Platte voll und wieder frei, Abstürze an beliebiger
Stelle, Neustarts, angehaltener Rechner, tagelanger Ausfall, unbrauchbare Werte, volle Warteschlange.

Danach läuft alles eine Weile normal. Für jeden Wert, den HA je hatte, muss dann eines gelten: Er steht genau einmal in der Datenbank,
er liegt in der Quarantäne, oder es gibt einen Grund, warum er fehlt – und dann behauptet kein Lebenszeichen, dort sei alles da.
0.1.66: In jeder zweiten Folge meldet die Platte dazu immer wieder einzelne Fehler, die Hälfte davon, obwohl es geklappt hat.
ZUFALL_LAEUFE (Standard 12), ZUFALL_SAAT (Standard 0).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import errno
import json
import logging
import os
import random
import shutil
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.lzs import warteschlange as ws_modul
from custom_components.lzs.const import SICHERN_WIEDER_MAX_S

from test_platte_jede_stelle_0163 import VERLUST_S, Ablauf, Absturz, OsErsatz, Stellen, _oeffnen, _voll

LAEUFE, SAAT = int(os.environ.get("ZUFALL_LAEUFE", "12")), int(os.environ.get("ZUFALL_SAAT", "0"))
SCHLECHT = 666.0
NACHGEHOLT = timedelta(seconds=SICHERN_WIEDER_MAX_S + 100)


MACKEN = ("write", "fsync", "fstat", "replace", "remove", "getsize", "open", "close", "listdir", "sichern")


def _werfen(fehler: Exception):
    raise fehler


class Welt(Stellen):
    """Wie Stellen, dazu eine Platte, die unabhängig davon voll sein kann – und eine mit einzelnen Fehlern (0.1.66)."""

    platte_voll = False
    zicken: random.Random | None = None
    macken: list[tuple[datetime, str]]

    def __init__(self) -> None:
        super().__init__()
        self.macken = []

    def _macke(self, name: str) -> str:
        if self.zicken is None or self.tot or name not in MACKEN or self.zicken.random() > 0.03:
            return ""
        self.macken.append((dt_util.utcnow(), name))
        return self.zicken.choice(["davor", "danach"])

    def tun(self, name: str, was, fehler: Exception, halb=None):
        macke = self._macke(name)
        erg = super().tun(name, was if macke != "davor" else lambda: _werfen(fehler), fehler, halb)
        return _werfen(fehler) if macke else erg

    async def atun(self, name: str, was, fehler: Exception):
        macke = self._macke(name)

        async def davor():
            _werfen(fehler)
        erg = await super().atun(name, was if macke != "davor" else davor, fehler)
        return _werfen(fehler) if macke else erg

    def _platte(self, name: str, fehler: Exception) -> None:
        if self.platte_voll and not self.tot and name in ("write", "fsync", "replace", "sichern"):
            raise fehler


class Zufall(Ablauf):
    def __init__(self, *a, rnd: random.Random) -> None:
        super().__init__(*a)
        self.rnd, self.spur = rnd, []
        self.erlaubt: list[tuple[datetime, datetime, str]] = []       # Zeiten, aus denen Werte fehlen dürfen
        self.voll_von: datetime | None = None
        self.voll_bis: datetime | None = None
        self.spruenge: list[tuple[datetime, datetime]] = []           # Zeiten, in denen HA stillstand
        self.schlecht_n = 0
        self.gekuerzt: set[float] = set()                             # ausgedünnt, gemeldet hat es wegen eines Absturzes niemand

    def _merken(self, was: str) -> None:
        self.spur.append(f"{dt_util.utcnow():%d. %H:%M:%S} {was}")

    def _ab(self) -> datetime:
        """Seit wann steht womöglich etwas nur im Speicher? Eine gescheiterte Sicherung wird spätestens nach 15 Minuten nachgeholt."""
        jetzt = dt_util.utcnow()
        voll = self.voll_von if self.st.platte_voll or (self.voll_bis and jetzt - self.voll_bis < NACHGEHOLT) else None
        ab = voll or jetzt
        for wann, name in reversed(self.st.macken):       # ein Paket kommt eine Minute (und einen Takt) später auf die Platte
            if ab - wann < (NACHGEHOLT if name == "sichern" else timedelta(seconds=80)):
                ab = min(ab, wann)
        ab -= timedelta(seconds=VERLUST_S)
        for von, bis in reversed(self.spruenge):          # steht der Rechner still, zählt die Zeit nicht: was davor im Speicher lag, liegt noch dort
            if ab < bis:
                ab -= bis - von
        return ab

    async def voll(self, an: bool) -> None:
        if an and not self.st.platte_voll:
            if not (self.voll_bis and dt_util.utcnow() - self.voll_bis < NACHGEHOLT):
                self.voll_von = dt_util.utcnow()
        elif not an and self.st.platte_voll:
            self.voll_bis = dt_util.utcnow()
        self.st.platte_voll = an
        self._merken("Platte voll" if an else "Platte frei")

    async def neustart(self) -> None:
        ab, voll, bisher = self._ab(), self.st.platte_voll, len(self.st.macken)
        self._merken("beenden")
        await self.beenden()
        if voll or any(name == "sichern" for _w, name in self.st.macken[bisher:]):
            self.erlaubt.append((ab, dt_util.utcnow(), "beendet bei voller Platte"))
        self.freezer.tick(self.rnd.choice([20, 90, 900, 7200]) if not voll else self.rnd.choice([900, 7200]))
        self._merken("starten")
        await self.starten()

    async def absturz(self) -> None:
        self.st.art = self.rnd.choice(["vor", "nach", "halb"])
        self.st.ziel = self.st.n + self.rnd.randint(1, 30)
        ab = self._ab()
        try:
            if self.rnd.random() < 0.3:
                await self.neustart()
            await self.takte(self.rnd.randint(3, 25))
            if self.st.tot:                                  # geschah es im letzten Takt, den HA selbst auslöste, sagt es hier niemand
                raise Absturz(self.st.wo)
        except Absturz:
            ab = min(ab, self._ab())
            self._merken(f"Absturz {self.st.art} {self.st.wo}")
            self.gekuerzt |= self._gerade_gekuerzt()
            await self.abgestuerzt()
            self.erlaubt.append((ab, self.absturz_um, "Absturz"))
            self.geladen = False
            self.st.ziel = None
            self.freezer.tick(self.rnd.choice([0, 3000]))
            self._merken("starten")
            await self.starten()
        self.st.ziel = None

    def _gerade_gekuerzt(self) -> set[float]:
        """Die Warteschlange war voll, und HA stürzt ab, nachdem ein ausgedünntes Paket auf der Platte steht und bevor lzs es meldet: Was
        im Speicher noch da ist und in der Datei nicht mehr, wurde verworfen, ohne dass davon etwas im Log steht."""
        d, weg = getattr(self.entry, "runtime_data", None), set()
        for p in d.schreiber.warteschlange.pakete if d is not None else ():
            pfad = os.path.join(self.ordner, p.dateiname)
            if os.path.exists(pfad):
                with open(pfad, encoding="utf-8") as f:
                    da = {z[2] for z in json.load(f)["zeilen"]}
                weg |= {z.wert_num for z in p.zeilen if z.wert_num is not None} - da
        return weg

    async def stillstand(self) -> None:
        self._merken("Rechner steht still")
        self._springen(self.rnd.choice([200, 400, 1500, 20000]))

    async def viele_tage(self) -> None:
        if not self.db.ausfall:
            return
        self._merken("neun Tage")
        self._springen(9 * 86400)

    def _springen(self, sekunden: int) -> None:
        vor = dt_util.utcnow()
        self.freezer.tick(sekunden)
        self.spruenge.append((vor, dt_util.utcnow()))

    async def etwas(self) -> None:
        r = self.rnd.random()
        if r < 0.22:
            self.db.ausfall = not self.db.ausfall
            self._merken("db-server weg" if self.db.ausfall else "db-server da")
        elif r < 0.36:
            await self.voll(not self.st.platte_voll)
        elif r < 0.52:
            await self.absturz()
        elif r < 0.66:
            await self.neustart()
        elif r < 0.72:
            await self.stillstand()
        elif r < 0.735:
            await self.viele_tage()
        await self.takte(self.rnd.choice([1, 3, 6, 14, 30]), faul=self.rnd.random() < 0.12)

    async def ausklingen(self) -> None:
        self.db.ausfall = False
        self.st.zicken = None
        await self.voll(False)
        self._merken("ab hier ist alles in Ordnung")
        await self.takte(8)
        for _ in range(6):                                   # eine gescheiterte Sicherung wird spätestens nach 15 Minuten nachgeholt
            self.freezer.tick(200)
            await self.takte(2)
        await self.beenden()
        self.freezer.tick(20)
        await self.starten()
        await self.takte(12)


def _pruefen(a: Zufall, caplog, saat: int) -> tuple[int, int]:
    s, db = a.s, a.db
    wo = f"Saat {saat}"
    try:
        nr = {eid: n for eid, (n, _art, _e) in db.register.items()}
        zeilen = [(r[2], r[0]) for r in db.messung if r[1] in (nr["sensor.m"], nr["sensor.zaehler"]) and r[2] is not None]
        zahl: dict[float, int] = {}
        for w, z in zeilen:
            zahl[w] = zahl.get(w, 0) + 1
            assert a.gesetzt[w] == z, f"{wo}: Wert {w} mit falscher Zeit {z} statt {a.gesetzt[w]}"
        doppelt = sorted(w for w, n in zahl.items() if n > 1)
        assert not doppelt, f"{wo}: doppelt {[(w, a.gesetzt[w].isoformat()) for w in doppelt[:5]]}"
        quarantaene = {r[2] for q in s.quarantaene for r in q.datensaetze}
        # Stürzt HA beim stückweisen Senden ab, steht ein Teil in der Datenbank und noch in der Quarantäne (siehe _nachholen). Ebenso, wenn
        # die letzte Sicherung beim Beenden nicht ging: Die alte Datei nennt noch, was inzwischen ankam, und nach acht Tagen ist es zu alt
        assert a.erlaubt or not (quarantaene & set(zahl)), f"{wo}: in Datenbank und Quarantäne {sorted(quarantaene & set(zahl))[:5]}"
        fehlt = {w: z for w, z in a.gesetzt.items() if w not in zahl and w not in quarantaene}
        verworfen = any("Momentanwerte verworfen" in r.getMessage() for r in caplog.records)
        for w, z in sorted(fehlt.items()):
            if any(von <= z <= bis for von, bis, _g in a.erlaubt):
                continue
            was = "Wert" if int(w) % 2 else "Zählerstand"
            assert int(w) % 2 and (verworfen or w in a.gekuerzt), f"{wo}: {was} {w} von {z.isoformat()} fehlt ohne Grund"
        minuten: dict[datetime, datetime] = {}
        # der letzte Wert der Minute kann auch der unbrauchbare sein: Er liegt in der Quarantäne
        for w, z in (*zeilen, *((1.0, r[0]) for q in s.quarantaene for r in q.datensaetze if r[2] == SCHLECHT)):
            if int(w) % 2:
                m = z.replace(second=0)
                minuten[m] = max(minuten.get(m, z), z)
        def verdeckt(werte: dict[float, datetime]) -> list:
            """Fehlende Werte, über die ein Lebenszeichen hinweggeht. Ein einzelner Zeitpunkt hat keine Dauer und zählt nicht."""
            aus = []
            for von, bis in db.lz:
                drin = [(w, z.isoformat()) for w, z in werte.items() if von < z < bis]
                aus += drin if len({z for _w, z in drin}) > 1 else []
            return aus

        falsch = verdeckt({w: z for w, z in fehlt.items() if not (int(w) % 2 and minuten.get(z.replace(second=0), z) > z)})
        assert not falsch, f"{wo}: gilt als lückenlos, fehlt aber: {falsch[:3]}"
        # Was zu alt in der Quarantäne liegt, fehlt in der Datenbank: ebenfalls kein Lebenszeichen darüber
        alt = verdeckt({w: a.gesetzt[w] for w in quarantaene if w != SCHLECHT and w in a.gesetzt and w not in zahl
                        and dt_util.utcnow() - a.gesetzt[w] > timedelta(days=8)})
        assert not alt, f"{wo}: zu alt und nur in der Quarantäne, gilt aber als lückenlos: {alt[:3]}"
        assert s.puffer_laenge == 0 and s._fehler_in_folge == 0 and s._lebend_frueher == [] and not s._sicherung_offen, wo
        reste = os.listdir(a.ordner) if os.path.isdir(a.ordner) else []
        assert reste == [], f"{wo}: liegen geblieben {reste}"
    except AssertionError:
        print("\n".join(sorted([*a.spur, *(f"{w:%d. %H:%M:%S} Platte meldet Fehler bei {n}" for w, n in a.st.macken)], key=lambda x: x[:12])))
        print("Lebenszeichen", [(f"{x:%d. %H:%M:%S}", f"{y:%d. %H:%M:%S}") for x, y in db.lz])
        print("erlaubt", [(f"{x:%d. %H:%M:%S}", f"{y:%d. %H:%M:%S}", g) for x, y, g in a.erlaubt])
        raise
    return len(zahl), len(fehlt)


async def _nachholen(a: Zufall, saat: int) -> None:
    """Der Dienst holt danach alles Brauchbare aus der Quarantäne nach, ohne etwas doppelt zu schreiben."""
    for auch_alte in (False, True):
        vorher = None
        while vorher != (vorher := sum(q.zeilen for q in a.s.quarantaene)):        # ein Aufruf teilt nur begrenzt oft
            ergebnis = await a.s.quarantaene_wiederholen(auch_alte=auch_alte)
        werte = [(r[1], r[0], r[2]) for r in a.db.messung if r[2] is not None]
        assert len(werte) == len(set(werte)), f"Saat {saat}: nach dem Nachholen doppelt ({ergebnis})"
        grenze = dt_util.utcnow() - timedelta(days=7 if not auch_alte else 9)
        rest = [(r[2], r[0].isoformat()) for q in a.s.quarantaene for r in q.datensaetze if r[2] != SCHLECHT and r[0] > grenze]
        assert not rest, f"Saat {saat}: brauchbar, aber noch in der Quarantäne {rest[:3]} ({ergebnis})"


async def _lauf(hass, hass_storage, tmp_path, freezer, caplog, saat: int) -> tuple[int, int]:
    rnd = random.Random(saat)
    freezer.move_to(datetime(2026, 6, 1, 1, 0, 0, tzinfo=dt_util.UTC))
    st = Welt()
    ordner = str(tmp_path / f"ws{saat}")
    echt_schreiben = storage.Store._async_write_data
    caplog.clear()

    async def schreiben(self, *a, **k):
        if not self.key.startswith("lzs_"):
            return await echt_schreiben(self, *a, **k)
        return await st.atun("sichern", lambda: echt_schreiben(self, *a, **k), WriteError(_voll()))

    a = Zufall(hass, hass_storage, ordner, freezer, st, saat, rnd=rnd)
    ws_init = ws_modul.Warteschlange.__init__

    def init(self, h, _ordner, lesen):
        ws_init(self, h, ordner, lesen)

    with (patch.object(ws_modul, "os", OsErsatz(st)), patch.object(ws_modul, "open", _oeffnen(st), create=True),
          patch.object(ws_modul.Warteschlange, "__init__", init), patch.object(storage.Store, "_async_write_data", schreiben)):
        await a.starten()
        await a.takte(3)
        st.zicken = random.Random(f"macken {saat}") if saat // 4 % 2 else None
        for _ in range(rnd.randint(4, 14)):
            await a.etwas()
        await a.ausklingen()
        erg = _pruefen(a, caplog, saat)
        await _nachholen(a, saat)
        assert await hass.config_entries.async_unload(a.entry.entry_id)
        await hass.async_block_till_done()
    a._zustaende_weg()
    await hass.config_entries.async_remove(a.entry.entry_id)
    shutil.rmtree(ordner, ignore_errors=True)
    return erg


@pytest.mark.parametrize("block", range(4))
async def test_alles_zugleich(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog, block) -> None:
    caplog.set_level(logging.WARNING)
    alt = hass.loop.get_exception_handler()
    hass.loop.set_exception_handler(lambda loop, kontext: None if isinstance(kontext.get("exception"), Absturz) else alt(loop, kontext))
    da = weg = 0
    for saat in range(SAAT + block, SAAT + LAEUFE, 4):
        x, y = await _lauf(hass, hass_storage, tmp_path, freezer, caplog, saat)
        da, weg = da + x, weg + y
    print("SUMME", da, "da,", weg, "fehlen mit Grund")
    hass.loop.set_exception_handler(alt)
