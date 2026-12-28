"""0.1.65: Der Strom ist weg – an jeder Stelle, an der lzs die Platte anfasst, und nur was wirklich auf der Platte stand, ist noch da.

Bei einem Absturz von HA (test_platte_jede_stelle_0163) behält der Rechner alles, was schon geschrieben wurde. Bei einem Stromausfall
nicht: Das Betriebssystem hält Geschriebenes bis zu 30 Sekunden im Speicher. Nachgebaut werden zwei Platten:
  ext4    wie bei Home Assistant OS (commit=30): Anlegen, Umbenennen und Löschen gelten erst, wenn danach irgendetwas mit fsync
          festgeschrieben wurde oder 30 Sekunden vergangen sind – immer alles bis zu einem Zeitpunkt, nie durcheinander
  namen   die unfreundlichste: Umbenennen und Löschen gelten sofort, der Inhalt einer Datei aber erst nach fsync (sonst ist sie leer)
Geprüft wird dasselbe wie beim Absturz: nichts doppelt, verloren höchstens die letzte Minute, und nichts Fehlendes gilt als lückenlos.
Dazu: Was lzs für gesichert hält, steht wirklich auf der Platte.
0.1.66: Dasselbe, wenn die Platte kurz vor dem Stromausfall einmal einen Fehler meldet (Prüfbericht W01 und W02 zusammen).
Alle Stellen: STELLEN_ALLE=1.
"""

from __future__ import annotations

import builtins
import copy
from datetime import datetime, timedelta
import errno
import logging
import os
import shutil
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.lzs import warteschlange as ws_modul
from custom_components.lzs.const import VERSIEGELN_S

import test_platte_jede_stelle_0163 as absturztest
from test_platte_jede_stelle_0163 import SCHRITT, Ablauf, Absturz, OsErsatz, Stellen, _pruefen, _voll

VON_SELBST_S = 30
VERLUST_S = 80           # alle 60 s auf die Platte, dazu ein Takt (hier 15 s); bei voller Warteschlange wird zusätzlich ausgedünnt


class AblaufMitPausen(Ablauf):
    """Der Strom kann auch zwischen zwei Handlungen wegbleiben: Jeder Takt ist eine eigene Stelle."""

    async def takte(self, n: int, faul: bool = False) -> None:
        for i in range(n):
            self.st.tun("Pause", lambda: None, _voll())
            await super().takte(1, faul=faul and i == 0)


class ErstFehlerDannStrom(Stellen):
    """0.1.66: An einer Stelle meldet die Platte einen Fehler (doch: obwohl es geklappt hat), so viele Handlungen später ist der Strom weg."""

    def __init__(self, ziel: int, art: str, abstand: int) -> None:
        super().__init__(ziel, art)
        self.strom_weg = ziel + abstand

    def _hier(self, name: str) -> bool:
        if not self.tot and self.ziel is not None and self.n + 1 == self.strom_weg:
            self.n += 1
            self.wo += f", Strom weg vor {name}"
            self._sterben()
        if not super()._hier(name) or name == "Pause":
            return False
        if name in ("write", "fsync", "fstat", "replace"):
            self.verlust_mehr = VERSIEGELN_S + 15        # das Paket kommt erst eine Minute (und einen Takt) später auf die Platte
        return True


class Platte:
    """Merkt sich jede Handlung und sagt, was nach einem Stromausfall noch da ist."""

    def __init__(self, modell: str) -> None:
        self.modell, self.log = modell, []

    def merken(self, was: str, *mehr) -> None:
        self.log.append((dt_util.utcnow(), was, *mehr))

    def danach(self) -> tuple[dict[str, str], dict[str, dict]]:
        jetzt = dt_util.utcnow()
        alt = [i for i, h in enumerate(self.log) if (jetzt - h[0]).total_seconds() >= VON_SELBST_S]
        fest_bis = max([*alt, *(i for i, h in enumerate(self.log) if h[1] == "fsync")], default=-1)
        namen: dict[str, list] = {}         # Name -> [Inhalt im Speicher, Inhalt auf der Platte]
        ablage: dict[str, dict] = {}
        for i, h in enumerate(self.log):
            if self.modell == "ext4" and i > fest_bis:
                break
            von_selbst = (jetzt - h[0]).total_seconds() >= VON_SELBST_S
            if h[1] == "write":
                namen[h[2]] = [h[3], h[3] if von_selbst else ""]
            elif h[1] == "fsync" and h[2] in namen:
                namen[h[2]][1] = namen[h[2]][0]
            elif h[1] == "replace":
                namen[h[3]] = namen.pop(h[2])
            elif h[1] == "remove":
                namen.pop(h[2], None)
            elif h[1] == "sichern":
                _t, _w, key, daten, mit_fsync = h
                if self.modell == "ext4" or mit_fsync or von_selbst:
                    ablage[key] = daten
                else:
                    ablage.pop(key, None)   # leere Datei: Home Assistant legt sie als „corrupt“ beiseite und fängt neu an
        return {n: x[1] for n, x in namen.items()}, ablage

    def neu(self, namen: dict[str, str], ablage: dict[str, dict]) -> None:
        """Nach dem Stromausfall ist genau das die Platte, und alles davon steht fest."""
        lange_her = dt_util.utcnow() - timedelta(hours=1)
        self.log = [*((lange_her, "write", n, t) for n, t in namen.items()), *((lange_her, "sichern", k, d, True) for k, d in ablage.items())]


class OsMitPlatte(OsErsatz):
    def __init__(self, st: Stellen, platte: Platte) -> None:
        super().__init__(st)
        self._platte, self.offen = platte, {}

    def replace(self, a, b):
        try:
            super().replace(a, b)
        except OSError:
            if not os.path.exists(a):          # 0.1.66: Fehler gemeldet, obwohl es geklappt hat
                self._platte.merken("replace", os.path.basename(a), os.path.basename(b))
            raise
        self._platte.merken("replace", os.path.basename(a), os.path.basename(b))

    def remove(self, p):
        try:
            super().remove(p)
        except OSError:
            if not os.path.exists(p):
                self._platte.merken("remove", os.path.basename(p))
            raise
        self._platte.merken("remove", os.path.basename(p))

    def fsync(self, fd):
        super().fsync(fd)
        self._platte.merken("fsync", self.offen.get(fd, "(Ordner)"))


def _oeffnen(st: Stellen, os_neu: OsMitPlatte):
    def oeffnen(pfad, modus="r", **k):
        f = builtins.open(pfad, modus, **k)
        if "w" not in modus:
            return f
        name = os.path.basename(pfad)
        os_neu.offen[f.fileno()] = name

        class Schreiber:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                os_neu.offen.pop(f.fileno(), None)
                f.close()

            def __getattr__(self, n):
                return getattr(f, n)

            def write(self, text):
                def tun():
                    f.write(text)
                    os_neu._platte.merken("write", name, text)
                return st.tun("write", tun, _voll())

        return Schreiber()
    return oeffnen


async def _lauf(hass, hass_storage, tmp_path, freezer, caplog, modell: str, ziel: int | None, nr: int, st: Stellen | None = None) -> tuple[int, str]:
    freezer.move_to(datetime(2026, 12, 25, 1, 0, tzinfo=dt_util.UTC) + timedelta(hours=2 * nr))
    st, platte = st or Stellen(ziel, "vor"), Platte(modell)
    ordner = str(tmp_path / f"ws{nr}")
    echt_schreiben, echt_laden = storage.Store._async_write_data, storage.Store.async_load
    caplog.clear()

    async def schreiben(self, *a, **k):
        if not self.key.startswith("lzs_"):
            return await echt_schreiben(self, *a, **k)
        await st.atun("sichern", lambda: echt_schreiben(self, *a, **k), WriteError(_voll()))
        fest = getattr(self, "_atomic_writes", None)
        if fest is None:
            fest = getattr(getattr(self, "_io", None), "_atomic_writes", False)
        platte.merken("sichern", self.key, copy.deepcopy(hass_storage[self.key]), bool(fest))
        if fest:
            platte.merken("fsync", "(Ablage)")

    async def laden(self):
        if not self.key.startswith("lzs_"):
            return await echt_laden(self)
        return await st.atun("laden", lambda: echt_laden(self), OSError(errno.EIO, "Input/output error"))

    a = AblaufMitPausen(hass, hass_storage, ordner, freezer, st, nr)
    ws_init = ws_modul.Warteschlange.__init__

    def init(self, h, _ordner, lesen):
        ws_init(self, h, ordner, lesen)

    os_neu = OsMitPlatte(st, platte)
    with (patch.object(ws_modul, "os", os_neu), patch.object(ws_modul, "open", _oeffnen(st, os_neu), create=True),
          patch.object(ws_modul.Warteschlange, "__init__", init),
          patch.object(storage.Store, "_async_write_data", schreiben), patch.object(storage.Store, "async_load", laden),
          patch.object(absturztest, "VERLUST_S", VERLUST_S if absturztest.FAKTOR == 1 else absturztest.VERLUST_S)):
        try:
            await a.alles()
        except Absturz:
            pass
        gesamt = st.n
        if st.tot:
            namen, ablage = platte.danach()
            # 0.1.66: Was lzs selbst für noch nicht sicher hält (Paket.stand), darf fehlen
            sicher = {p.dateiname for p in a.s.warteschlange.pakete if getattr(p, "stand", 0) == 0} if a.geladen else set()
            nur_im_speicher = sicher - {n for n, t in namen.items() if t}
            await a.abgestuerzt()
            assert not nur_im_speicher, f"{modell} an Stelle {ziel} ({st.wo}): gilt als gesichert, stand aber nicht auf der Platte"
            shutil.rmtree(ordner, ignore_errors=True)
            if namen:
                os.makedirs(ordner)
            for n, text in namen.items():
                with open(os.path.join(ordner, n), "w", encoding="utf-8") as f:
                    f.write(text)
            for k in [k for k in hass_storage if k.startswith("lzs_")]:
                del hass_storage[k]
            hass_storage.update(copy.deepcopy(ablage))
            platte.neu(namen, ablage)
        st.ziel = None
        await a.nachher()
        text = _pruefen(a, caplog, ziel)
        assert await hass.config_entries.async_unload(a.entry.entry_id)
        await hass.async_block_till_done()
    a._zustaende_weg()
    await hass.config_entries.async_remove(a.entry.entry_id)
    shutil.rmtree(ordner, ignore_errors=True)
    return gesamt, text


async def _alle(hass, lauf, teil: int) -> None:
    """Jede Stelle einmal; gesammelt wird, was schiefgeht."""
    alt = hass.loop.get_exception_handler()
    hass.loop.set_exception_handler(lambda loop, kontext: None if isinstance(kontext.get("exception"), Absturz) else alt(loop, kontext))
    for k, ziel in enumerate(range(1 + teil * SCHRITT, 800, 8 * SCHRITT)):
        if await lauf(ziel, k) < ziel:
            break
    else:
        pytest.fail("mehr Stellen als geprüft")
    hass.loop.set_exception_handler(alt)


@pytest.mark.parametrize("teil", range(8))
@pytest.mark.parametrize("faktor", [700, 1], ids=["warteschlange_voll", "warteschlange_frei"])
@pytest.mark.parametrize("modell", ["ext4", "namen"])
async def test_strom_weg(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog, monkeypatch, modell, faktor, teil) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(absturztest, "FAKTOR", faktor)

    async def lauf(ziel, k):
        return (await _lauf(hass, hass_storage, tmp_path, freezer, caplog, modell, ziel, k))[0]
    await _alle(hass, lauf, teil)


@pytest.mark.parametrize("teil", range(8))
@pytest.mark.parametrize("abstand", [1, 2, 4, 9])
@pytest.mark.parametrize("art", ["fehler", "doch"])
@pytest.mark.parametrize("modell", ["ext4", "namen"])
async def test_erst_fehler_dann_strom_weg(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog, monkeypatch, modell, art, abstand, teil) -> None:
    """0.1.66: Ein Fehler der Platte darf dieselbe Lieferung nie zu einer zweiten machen, auch nicht, wenn gleich danach der Strom ausfällt."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(absturztest, "FAKTOR", 1)

    async def lauf(ziel, k):
        return (await _lauf(hass, hass_storage, tmp_path, freezer, caplog, modell, ziel, k, ErstFehlerDannStrom(ziel, art, abstand)))[0]
    await _alle(hass, lauf, teil)


@pytest.mark.parametrize("teil", range(8))
@pytest.mark.parametrize("art", ["fehler", "doch", "vor", "nach", "halb", "voll"])
async def test_absturz_warteschlange_frei(hass: HomeAssistant, hass_storage, tmp_path, freezer, caplog, monkeypatch, art, teil) -> None:
    """Der Absturztest von 0.1.63 mit einer Warteschlange, die nicht voll wird: Dann bleiben die Pakete ganz, auch das mit dem
    unbrauchbaren Wert."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(absturztest, "FAKTOR", 1)

    async def lauf(ziel, k):
        return (await absturztest._lauf(hass, hass_storage, tmp_path, freezer, caplog, art, ziel, k))[0]
    await _alle(hass, lauf, teil)
