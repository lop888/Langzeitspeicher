"""0.1.63: Jede Stelle, an der lzs die Platte oder den db-server anfasst, scheitert einmal – oder HA stürzt genau dort ab.

Ein fester Ablauf mit allem, was Dateien schreibt: Ausfall des db-servers, volle Warteschlange, ein unbrauchbarer Wert, Neustart
mitten im Ausfall. Er läuft so oft, wie es Stellen gibt, und jedes Mal passiert es an der nächsten:
  fehler   die Handlung scheitert (Platte voll bzw. Verbindung weg), alles danach geht wieder
  doch     sie geschieht, und gemeldet wird trotzdem ein Fehler (0.1.66: Netzlaufwerk oder db-server, die Antwort ging verloren)
  vor      HA stürzt ab, bevor sie geschieht
  nach     HA stürzt ab, nachdem sie geschehen ist, aber bevor lzs davon weiß
  halb     HA stürzt mitten im Schreiben einer Datei ab
  voll     von dieser Stelle an ist die Platte voll (Löschen und Lesen gehen), 40 Handlungen später stürzt HA ab
Danach startet HA und läuft normal weiter. Erwartet wird immer dasselbe: nichts doppelt, verloren höchstens die letzte Minute vor
einem Absturz, keine liegen gebliebene Datei, und das Lebenszeichen behauptet nie „lückenlos“, wo etwas fehlt.
Alle Stellen: STELLEN_ALLE=1 (rund 5 Minuten), sonst jede neunte.

0.1.66: Auch jede Größenabfrage und das Öffnen und Schließen des Ordners sind jetzt Stellen. Daran fehlte es: Nach dem Umbenennen
fragte lzs noch die Größe der Datei ab, und scheiterte das, kam dasselbe Paket ein zweites Mal unter neuer UUID (Prüfbericht W01).
"""

from __future__ import annotations

import builtins
from datetime import datetime, timedelta
import errno
import logging
import os
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.lzs import warteschlange as ws_modul
from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_integration import DATEN, FalscheDB

SCHRITT = 1 if os.environ.get("STELLEN_ALLE") else 9
VERLUST_S = 95           # Absturz: alle 60 s auf die Platte, dazu ein Takt und der Beginn des Ausfalls
KEIN_FD = 1_000_000
FAKTOR = 700             # ein Byte zählt wie so viele: Die Warteschlange (1 MB) ist damit schon nach ein paar Paketen voll


class Absturz(BaseException):
    """HA ist weg: Kein except der Integration darf das aufhalten."""


class Stellen:
    """Zählt die Handlungen und lässt es an der gewünschten passieren."""

    verlust_mehr = 0          # 0.1.66: Sekunden, um die sich das Ablegen durch den Zwischenfall verschiebt

    def __init__(self, ziel: int | None = None, art: str = "") -> None:
        self.n, self.ziel, self.art, self.tot, self.wo = 0, ziel, art, False, ""
        self.voll_seit: datetime | None = None

    def _hier(self, name: str) -> bool:
        if self.tot:
            raise Absturz("HA läuft nicht mehr")
        self.n += 1
        if self.art == "voll" and self.ziel is not None:
            if self.n == self.ziel:
                self.voll_seit, self.wo = dt_util.utcnow(), name
            elif self.n == self.ziel + 40:
                self._sterben()
            return False
        if self.n != self.ziel:
            return False
        self.wo = name
        return True

    def _platte(self, name: str, fehler: Exception) -> None:
        if self.voll_seit is not None and not self.tot and self.ziel is not None and name in ("write", "fsync", "replace", "sichern"):
            raise fehler

    def _sterben(self) -> None:
        self.tot = True
        raise Absturz(self.wo)

    def tun(self, name: str, was, fehler: Exception, halb=None):
        hier = self._hier(name)
        self._platte(name, fehler)
        if hier and self.art == "fehler":
            raise fehler
        if hier and self.art == "halb" and halb is not None:
            halb()
        if hier and self.art in ("vor", "halb"):
            self._sterben()
        erg = was()
        if hier and self.art == "doch":
            raise fehler
        if hier:
            self._sterben()
        return erg

    async def atun(self, name: str, was, fehler: Exception):
        hier = self._hier(name)
        self._platte(name, fehler)
        if hier and self.art == "fehler":
            raise fehler
        if hier and self.art in ("vor", "halb"):
            self._sterben()
        erg = await was()
        if hier and self.art == "doch":
            raise fehler
        if hier:
            self._sterben()
        return erg


def _voll() -> OSError:
    return OSError(errno.ENOSPC, "No space left on device")


class OsErsatz:
    """Das os-Modul, wie es warteschlange.py sieht."""

    def __init__(self, st: Stellen) -> None:
        self._st = st

        class Pfad:
            def __getattr__(_s, name):
                return getattr(os.path, name)

            def getsize(_s, p):
                return st.tun("getsize", lambda: os.path.getsize(p) * FAKTOR, OSError(errno.EIO, "Input/output error"))

        self.path = Pfad()

    def __getattr__(self, name):
        return getattr(os, name)

    def fstat(self, fd):
        groesse = self._st.tun("fstat", lambda: os.fstat(fd).st_size * FAKTOR, OSError(errno.EIO, "Input/output error"))
        return SimpleNamespace(st_size=groesse)

    def open(self, p, *a):
        """Der Ordner, um ihn festzuschreiben. Windows kann keinen öffnen, dort steht eine Nummer dafür, die es nicht gibt."""
        return self._st.tun("open", lambda: KEIN_FD if os.name == "nt" else os.open(p, *a), OSError(errno.EIO, "Input/output error"))

    def close(self, fd):
        """close() gibt den Deskriptor auch dann frei, wenn es einen Fehler meldet."""
        if fd != KEIN_FD:
            os.close(fd)
        self._st.tun("close", lambda: None, OSError(errno.EIO, "Input/output error"))

    def replace(self, a, b):
        return self._st.tun("replace", lambda: os.replace(a, b), _voll())

    def remove(self, p):
        return self._st.tun("remove", lambda: os.remove(p), OSError(errno.EROFS, "Read-only file system"))

    def fsync(self, fd):
        return self._st.tun("fsync", lambda: None, OSError(errno.EIO, "Input/output error"))

    def listdir(self, p):
        return self._st.tun("listdir", lambda: os.listdir(p), OSError(errno.EIO, "Input/output error"))


def _oeffnen(st: Stellen):
    def oeffnen(pfad, modus="r", **k):
        f = builtins.open(pfad, modus, **k)
        if "w" not in modus:
            return f
        echt = f.write

        class Schreiber:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                f.close()

            def __getattr__(self, name):
                return getattr(f, name)

            def write(self, text):
                def halb():
                    echt(text[:len(text) // 2])
                    f.flush()
                return st.tun("write", lambda: echt(text), _voll(), halb)

        return Schreiber()
    return oeffnen


class Zugang:
    """Die Datenbank, wie sie ein bestimmter Lauf von HA sieht."""

    SCHREIBT = {"liefern", "entitaeten_registrieren", "attribute_registrieren", "lebenszeichen", "register_laden", "letzte_werte_laden",
                "zeilen_bis", "fehlende_datensaetze"}

    def __init__(self, db: FalscheDB, st: Stellen) -> None:
        self._db, self._st = db, st

    def __getattr__(self, name):
        x = getattr(self._db, name)
        if name not in self.SCHREIBT:
            return x

        async def handlung(*a, **k):
            return await self._st.atun(name, lambda: x(*a, **k), ConnectionError("Verbindung weg"))
        return handlung


class Ablauf:
    def __init__(self, hass, hass_storage, ordner, freezer, st: Stellen, nr: int) -> None:
        self.hass, self.speicher, self.freezer, self.st = hass, hass_storage, freezer, st
        self.db = FalscheDB()
        self.db.fehler_werte = {666.0}
        self.db.lz = []

        async def lebenszeichen(von, bis):
            self.db._pruefen()
            self.db.lz.append((von, bis))

        self.db.lebenszeichen = lebenszeichen
        self.ordner = ordner
        self.entry = MockConfigEntry(domain=DOMAIN, data=DATEN, unique_id=f"db/{nr}",
                                     options={**DEFAULT_OPTIONS, "startsperre": 0, "warteschlange_mb": 1, "logbuch_aktiv": False,
                                              "exc_domains": ["zone"]})
        self.entry.add_to_hass(hass)
        self.zahl = 1000
        self.gesetzt: dict[float, datetime] = {}
        self.absturz_um: datetime | None = None
        self.geladen = False

    @property
    def s(self):
        return self.entry.runtime_data.schreiber

    async def starten(self) -> None:
        for _ in range(6):
            with patch("custom_components.lzs.Datenbank", side_effect=lambda *_a, **_k: Zugang(self.db, self.st)):
                ok = await self.hass.config_entries.async_setup(self.entry.entry_id)
            await self.hass.async_block_till_done()
            if ok:
                self.geladen = True
                return
            assert self.entry.state in (ConfigEntryState.SETUP_RETRY, ConfigEntryState.SETUP_ERROR), self.entry.state
            assert self.entry.state is ConfigEntryState.SETUP_RETRY, f"HA versucht es nicht noch einmal ({self.st.wo})"
            await self.hass.config_entries.async_unload(self.entry.entry_id)
            self.freezer.tick(30)
        raise AssertionError("startet nicht")

    async def beenden(self) -> None:
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        self.geladen = False
        self._zustaende_weg()

    def _zustaende_weg(self) -> None:
        for eid in ("sensor.m", "sensor.zaehler", "sensor.selten"):
            self.hass.states.async_remove(eid)

    async def setzen(self, faul: bool = False) -> None:
        self.freezer.tick(15)
        for eid, attr in (("sensor.m", {"unit_of_measurement": "W", "state_class": "measurement"}),
                          ("sensor.zaehler", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})):
            self.zahl += 1
            wert = 666.0 if faul and eid == "sensor.m" else float(self.zahl)
            if wert != 666.0:
                self.gesetzt[wert] = dt_util.utcnow()
            self.hass.states.async_set(eid, str(wert), attr)
        await self.hass.async_block_till_done()

    async def takte(self, n: int, faul: bool = False) -> None:
        for i in range(n):
            await self.setzen(faul and i == 0)
            self.s._naechster_versuch = None
            await self.s.leeren()
            await self.hass.async_block_till_done()

    async def alles(self) -> None:
        await self.starten()
        await self.takte(5)
        self.db.ausfall = True
        await self.takte(10)
        await self.takte(1, faul=True)
        await self.takte(20)
        await self.beenden()
        self.freezer.tick(20)
        await self.starten()
        await self.takte(9)
        self.db.ausfall = False
        await self.takte(10)
        await self.beenden()
        self.freezer.tick(20)
        await self.starten()
        await self.takte(5)

    async def rueckstand(self) -> None:
        """0.1.65: HA wird beendet, bevor der Rückstand eines Ausfalls angekommen ist. Der letzte Lieferversuch schickt alles auf einmal."""
        await self.starten()
        await self.takte(3)
        await self.takte(1, faul=True)
        await self.takte(4)
        # Ausfall unter einer Minute (nur im Speicher); mit Paketen auf der Platte; nur eine Lieferung, danach lange kein neuer Wert:
        # Dann schafft der letzte Versuch nach dieser auch noch den Puffer
        for takte, leere in ((3, 0), (9, 0), (1, 5)):
            self.db.ausfall = True
            await self.takte(takte)
            for _ in range(leere):
                self.freezer.tick(15)
                self.s._naechster_versuch = None
                await self.s.leeren()
            self.db.ausfall = False
            await self.setzen()                             # noch in keinem Takt
            await self.beenden()
            self.freezer.tick(20)
            await self.starten()
            await self.takte(2)

    async def abgestuerzt(self) -> None:
        """Den toten Lauf wegräumen: Nichts davon kommt noch an die Platte oder an den db-server."""
        self.absturz_um = dt_util.utcnow()
        assert self.st.tot
        d = getattr(self.entry, "runtime_data", None)
        if self.entry.state is ConfigEntryState.LOADED:
            d.schreiber.abmelden()
            nichts = [patch.object(x, "stoppen", AsyncMock()) for x in (d.schreiber, d.einleser, d.ausgeber) if x is not None]
            for n in nichts:
                n.start()
            assert await self.hass.config_entries.async_unload(self.entry.entry_id)      # nur die Sensoren verschwinden
            for n in nichts:
                n.stop()
        elif d is not None:
            d.schreiber.abmelden()
        await self.hass.async_block_till_done()
        self.entry.mock_state(self.hass, ConfigEntryState.NOT_LOADED)
        self.entry._async_cancel_retry_setup = None
        self.st.tot = False
        self._zustaende_weg()
        self.freezer.tick(600)                              # HA braucht zehn Minuten

    async def nachher(self) -> None:
        """Nach dem Zwischenfall: normaler Betrieb, einmal sauber neu starten, alles muss angekommen sein."""
        self.db.ausfall = False
        if not self.geladen or self.absturz_um is not None:
            await self.starten()
        await self.takte(12)
        await self.beenden()
        self.freezer.tick(20)
        await self.starten()
        await self.takte(12)


def _pruefen(a: Ablauf, caplog, ziel: int | None) -> str:
    s, db = a.s, a.db
    wo = f"{a.st.art} an Stelle {ziel} ({a.st.wo})"
    nr = {eid: n for eid, (n, _art, _e) in db.register.items()}
    zeilen = [(r[2], r[0]) for r in db.messung if r[1] in (nr["sensor.m"], nr["sensor.zaehler"]) and r[2] is not None]
    werte = [w for w, _z in zeilen]
    doppelt = {w for w in werte if werte.count(w) > 1}
    assert not doppelt, f"{wo}: doppelt {sorted(doppelt)[:5]}"
    for w, z in zeilen:
        assert a.gesetzt[w] == z, f"{wo}: Wert {w} mit falscher Zeit"
    fehlt = {w: z for w, z in a.gesetzt.items() if w not in set(werte)}
    verworfen = sum(1 for r in caplog.records if "Momentanwerte verworfen" in r.getMessage())
    zaehler = {w for w in fehlt if int(w) % 2 == 0}         # Zähler haben die geraden Nummern: nie verworfen
    # Ausdünnen (erste Stufe bei voller Warteschlange) ist kein Verlust: ein späterer Wert derselben Minute ist da. Bricht HA mittendrin
    # ab, steht davon auch noch nichts im Log
    minuten = {z.replace(second=0): max(y for v, y in zeilen if int(v) % 2 and y.replace(second=0) == z.replace(second=0))
               for w, z in zeilen if int(w) % 2}

    def ausgeduennt(w: float, z: datetime) -> bool:
        return bool(int(w) % 2) and minuten.get(z.replace(second=0), z) > z
    if a.absturz_um is not None:
        ab = (a.st.voll_seit or a.absturz_um) - timedelta(seconds=VERLUST_S + a.st.verlust_mehr)      # bei voller Platte steht seitdem alles nur im Speicher
        zu_alt = {w: z for w, z in fehlt.items() if (z < ab or z > a.absturz_um) and not ausgeduennt(w, z)}
        assert not (set(zu_alt) & zaehler), f"{wo}: verloren {sorted(set(zu_alt) & zaehler)[:5]}, Absturz {a.absturz_um}"
        assert not zu_alt or verworfen, f"{wo}: verloren {sorted(zu_alt.items())[:3]}, Absturz {a.absturz_um}"
    elif not any("gehen verloren" in r.getMessage() for r in caplog.records):
        assert not zaehler, f"{wo}: Zählerstände fehlen {sorted(zaehler)[:5]}"
        assert not fehlt or verworfen, f"{wo}: verloren {sorted(fehlt)[:5]}"
    if a.absturz_um is not None or verworfen:
        falsch = [(w, z) for w, z in fehlt.items() if any(von < z < bis for von, bis in db.lz) and not ausgeduennt(w, z)]
        assert not falsch, f"{wo}: gilt als lückenlos, fehlt aber: {falsch[:3]}"
    assert s.puffer_laenge == 0 and s._fehler_in_folge == 0 and s._lebend_frueher == [] and not s._sicherung_offen, wo
    reste = [f for f in os.listdir(a.ordner)] if os.path.isdir(a.ordner) else []
    assert reste == [], f"{wo}: liegen geblieben {reste}"
    q = [r[2] for l in s.quarantaene for r in l.datensaetze]
    assert set(q) <= {666.0} and len(q) <= 1, f"{wo}: Quarantäne {q}"
    if not (a.absturz_um is not None or verworfen):
        assert q == [666.0], f"{wo}: der unbrauchbare Wert ist weg"
    return f"{len(werte)} Werte, {len(fehlt)} fehlen, {len(db.lz)} Lebenszeichen"


async def _lauf(hass, hass_storage, tmp_path, freezer, caplog, art: str, ziel: int | None, nr: int, ablauf: str = "alles") -> tuple[int, str, str]:
    freezer.move_to(datetime(2026, 12, 25, 1, 0, tzinfo=dt_util.UTC) + timedelta(hours=2 * nr))
    st = Stellen(ziel, art)
    ordner = str(tmp_path / f"ws{nr}")
    echt_schreiben, echt_laden = storage.Store._async_write_data, storage.Store.async_load
    caplog.clear()

    async def schreiben(self, *a, **k):
        if not self.key.startswith("lzs_"):
            return await echt_schreiben(self, *a, **k)
        return await st.atun("sichern", lambda: echt_schreiben(self, *a, **k), WriteError(_voll()))

    async def laden(self):
        if not self.key.startswith("lzs_"):
            return await echt_laden(self)
        return await st.atun("laden", lambda: echt_laden(self), OSError(errno.EIO, "Input/output error"))

    a = Ablauf(hass, hass_storage, ordner, freezer, st, nr)
    ws_init = ws_modul.Warteschlange.__init__

    def init(self, h, _ordner, lesen):
        ws_init(self, h, ordner, lesen)

    with (patch.object(ws_modul, "os", OsErsatz(st)), patch.object(ws_modul, "open", _oeffnen(st), create=True),
          patch.object(ws_modul.Warteschlange, "__init__", init),
          patch.object(storage.Store, "_async_write_data", schreiben), patch.object(storage.Store, "async_load", laden)):
        try:
            await getattr(a, ablauf)()
        except Absturz:
            pass
        if st.tot:
            await a.abgestuerzt()
        gesamt = st.n
        st.ziel = None                                       # danach geschieht nichts mehr
        await a.nachher()
        text = _pruefen(a, caplog, ziel)
        assert await hass.config_entries.async_unload(a.entry.entry_id)
        await hass.async_block_till_done()
    a._zustaende_weg()
    await hass.config_entries.async_remove(a.entry.entry_id)
    shutil.rmtree(ordner, ignore_errors=True)
    return gesamt, st.wo, text


async def test_ohne_zwischenfall(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog) -> None:
    n, _wo, text = await _lauf(hass, hass_storage, tmp_path, freezer, caplog, "", None, 0)
    print("STELLEN", n, text)
    assert n > 120 and any("Momentanwerte verworfen" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("teil", range(8))
@pytest.mark.parametrize("art", ["fehler", "doch", "vor", "nach", "halb", "voll"])
async def test_jede_stelle(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog, art, teil) -> None:
    caplog.set_level(logging.WARNING)
    alt = hass.loop.get_exception_handler()
    # Hintergrundaufgaben des toten Laufs scheitern an „HA läuft nicht mehr“ – das ist hier kein Fehler
    hass.loop.set_exception_handler(lambda loop, kontext: None if isinstance(kontext.get("exception"), Absturz) else alt(loop, kontext))
    for k, ziel in enumerate(range(1 + teil * SCHRITT, 700, 8 * SCHRITT)):
        gesamt, _wo, _t = await _lauf(hass, hass_storage, tmp_path, freezer, caplog, art, ziel, k)
        if gesamt < ziel:
            break
    else:
        pytest.fail(f"mehr Stellen als geprüft: {gesamt}")
    hass.loop.set_exception_handler(alt)


@pytest.mark.parametrize("teil", range(4))
@pytest.mark.parametrize("art", ["fehler", "doch", "vor", "nach", "halb", "voll"])
async def test_beenden_im_rueckstand(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog, art, teil) -> None:
    """0.1.65: dasselbe für das Beenden mit einem Rückstand. Vorher stand der Puffer danach doppelt in der Datenbank, wenn HA zwischen der
    letzten Lieferung und der letzten Sicherung abbrach, oder wenn genau da die Platte voll war."""
    caplog.set_level(logging.WARNING)
    alt = hass.loop.get_exception_handler()
    hass.loop.set_exception_handler(lambda loop, kontext: None if isinstance(kontext.get("exception"), Absturz) else alt(loop, kontext))
    gesamt = 0
    for k, ziel in enumerate(range(1 + teil, 700, 4)):
        gesamt, _wo, _t = await _lauf(hass, hass_storage, tmp_path, freezer, caplog, art, ziel, k, "rueckstand")
        if gesamt < ziel:
            break
    assert 100 < gesamt < 690, gesamt
    hass.loop.set_exception_handler(alt)
