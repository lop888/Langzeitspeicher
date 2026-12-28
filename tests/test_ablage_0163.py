"""0.1.63: Volle oder nur noch lesbare Platte. HA verschweigt der Integration einen Schreibfehler beim Sichern (Store.async_save
fängt ihn ab und schreibt ihn nur ins Log). Alle Tests davor warfen den Fehler an einer Stelle, an der ihn HA nie wirft.
Hier scheitert das Schreiben dort, wo es wirklich scheitert: beim Schreiben der Datei.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import errno
import logging
import os
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.lzs import warteschlange as ws_modul
from custom_components.lzs.ablage import Ablage
from custom_components.lzs.const import DATENFEHLER_VERSUCHE, SICHERN_WIEDER_MAX_S, SICHERN_WIEDER_S
from custom_components.lzs.schreiber import Zeile

from test_integration import FalscheDB, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_warteschlange_0131 import _dateien

MIN = timedelta(minutes=1)
# Der echte Weg zur Datei, bevor die Testumgebung ihn ersetzt: bis HA 2026.10 zwei Methoden von Store, seither eine eigene Klasse
ECHT_SCHREIBEN, ECHT_LADEN = storage.Store._async_write_data, storage.Store._async_load
ECHTE_DATEI = getattr(storage, "_FileStoreIO", None)


@contextmanager
def platte_voll(zaehler: list | None = None):
    """Schreiben scheitert, Lesen und Löschen gehen. Der Fehler entsteht an derselben Stelle wie bei HA und in warteschlange.py."""
    echt = storage.Store._async_write_data

    async def schreiben(self, *a, **k):
        if not self.key.startswith("lzs_"):
            return await echt(self, *a, **k)
        if zaehler is not None:
            zaehler.append(self.key)
        raise WriteError(OSError(errno.ENOSPC, "No space left on device"))

    def paket(*_a):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(storage.Store, "_async_write_data", schreiben), patch.object(ws_modul, "_paket_schreiben", paket):
        yield


async def _neustart(hass, entry, db) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _starten(hass, entry, db)


async def _starten(hass, entry, db) -> None:
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _absturz(hass, entry) -> None:
    with patch.object(entry.runtime_data.schreiber, "_letzter_versuch"):
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_store_von_ha_verschweigt_den_fehler_ablage_nicht(hass: HomeAssistant, hass_storage) -> None:
    alt, neu = storage.Store(hass, 1, "lzs_probe_a"), Ablage(hass, 1, "lzs_probe_b")
    with platte_voll():
        await alt.async_save({"a": 1})                       # genau das war das Problem
        with pytest.raises(OSError, match="No space left"):
            await neu.async_save({"a": 1})
    assert "lzs_probe_b" not in hass_storage
    await neu.async_save({"a": 2})
    assert hass_storage["lzs_probe_b"]["data"] == {"a": 2} and neu.darf_wieder


async def test_echte_datei_nicht_schreibbar(hass: HomeAssistant, tmp_path) -> None:
    """Ohne den nachgebauten Speicher der Testumgebung: Am Platz der Datei liegt ein Ordner, HA kann sie nicht ersetzen."""
    hass.config.config_dir = str(tmp_path)
    ziel = tmp_path / ".storage" / "lzs_probe"
    ziel.mkdir(parents=True)
    with (patch.object(storage.Store, "_async_write_data", ECHT_SCHREIBEN), patch.object(storage.Store, "_async_load", ECHT_LADEN),
          patch.object(storage, "_FileStoreIO", ECHTE_DATEI, create=True)):
        await storage.Store(hass, 1, "lzs_probe").async_save({"a": 1})     # HA meldet nichts …
        assert ziel.is_dir()
        s = Ablage(hass, 1, "lzs_probe")
        with pytest.raises(OSError, match="lzs_probe"):                    # der Text dahinter kommt vom Betriebssystem
            await s.async_save({"a": 1})
        os.rmdir(ziel)
        await s.async_save({"a": 1})
        assert ziel.is_file() and s.darf_wieder
        assert await Ablage(hass, 1, "lzs_probe").async_load() == {"a": 1}


async def test_wiederholen_mit_wachsendem_abstand(hass: HomeAssistant, hass_storage, freezer) -> None:
    s = Ablage(hass, 1, "lzs_probe")
    assert s.darf_wieder
    abstaende = []
    with platte_voll():
        for _ in range(8):
            with pytest.raises(OSError):
                await s.async_save({})
            n = 0
            while not s.darf_wieder:
                freezer.tick(5)
                n += 5
            abstaende.append(n)
    assert abstaende == [0, *(min(SICHERN_WIEDER_S * 2 ** k, SICHERN_WIEDER_MAX_S) for k in range(7))]
    await s.async_save({})
    assert s.darf_wieder


async def test_beenden_bei_voller_platte_sagt_die_wahrheit(hass: HomeAssistant, db: FalscheDB, hass_storage, caplog) -> None:
    entry = await _einrichten(hass, db)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    caplog.clear()
    with platte_voll():
        assert await hass.config_entries.async_unload(entry.entry_id)
    texte = [r.getMessage() for r in caplog.records if r.name.startswith("custom_components.lzs")]
    assert any("gehen verloren" in t for t in texte) and not any("gesichert für den nächsten Start" in t for t in texte)


async def test_beenden_bei_voller_platte_ohne_ausstehendes(hass: HomeAssistant, db: FalscheDB, hass_storage, caplog) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    caplog.clear()
    with platte_voll():
        assert await hass.config_entries.async_unload(entry.entry_id)
    texte = [r.getMessage() for r in caplog.records if r.name.startswith("custom_components.lzs")]
    assert any("verloren geht nichts" in t for t in texte) and not any("gehen verloren" in t for t in texte)


async def _paket_mit_altem_teil(hass, entry, db, freezer) -> None:
    s = entry.runtime_data.schreiber
    db.ausfall = True
    s.puffer.append(Zeile(dt_util.utcnow(), "sensor.a", 1.0, None, None, None, "mittel", "W", False))
    await _liefern(hass, entry)
    freezer.tick(9 * 24 * 60 * MIN)                          # so lange war der db-server weg: das Erste ist zu alt …
    s.puffer.append(Zeile(dt_util.utcnow(), "sensor.a", 2.0, None, None, None, "mittel", "W", False))
    await _liefern(hass, entry)
    assert len(_dateien(s)) >= 1


async def test_zu_altes_bei_voller_platte_haelt_nichts_auf_und_geht_nicht_verloren(
        hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    freezer.move_to(datetime(2026, 12, 1, 12, 0, tzinfo=dt_util.UTC))
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _paket_mit_altem_teil(hass, entry, db, freezer)
    db.ausfall = False
    versuche: list = []
    with platte_voll(versuche):
        for k in range(24):                                  # zwei Minuten
            freezer.tick(5)
            s.puffer.append(Zeile(dt_util.utcnow(), "sensor.a", 10.0 + k, None, None, None, "mittel", "W", False))
            await _liefern(hass, entry)
        werte = [w[0] for w in db.werte("sensor.a")]
        assert werte == [2.0, *(10.0 + k for k in range(24))], "die neuen Werte kommen trotzdem an"
        assert sum(q.zeilen for q in s.quarantaene) == 1 and s._sicherung_offen
        assert len(_dateien(s)) >= 1, "die Datei mit dem zu alten Wert bleibt, bis die Quarantäne auf der Platte steht"
        assert len(versuche) <= 5, "HA schreibt zu jedem Versuch einen langen Fehler ins Log"
        await _absturz(hass, entry)
    await _starten(hass, entry, db)
    s = entry.runtime_data.schreiber
    for _ in range(3):
        freezer.tick(61)
        await _liefern(hass, entry)
    assert [q.datensaetze[0][2] for q in s.quarantaene] == [1.0], "nach dem Absturz wieder da"
    assert len({(r[0], r[1]) for r in db.messung}) == len(db.messung) and _dateien(s) == []


@pytest.mark.parametrize("absturz", [False, True])
async def test_geliefertes_macht_auf_der_vollen_platte_platz(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer, absturz) -> None:
    """Liegen gebliebene Dateien gelieferter Pakete hielten die Platte sonst selbst voll. Nur was gebraucht wird, bleibt."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    for k in range(4 * 13):
        freezer.tick(5)
        s.puffer.append(Zeile(dt_util.utcnow(), "sensor.a", 666.0 if k == 20 else float(k), None, None, None, "mittel", "W", False))
        await _liefern(hass, entry)
    assert len(_dateien(s)) == 4
    db.ausfall, db.fehler_werte = False, {666.0}
    with platte_voll():
        for _ in range(DATENFEHLER_VERSUCHE + 8):
            freezer.tick(5)
            await _liefern(hass, entry)
        assert len(db.werte("sensor.a")) >= 4 * 13 - 13
        assert s._sicherung_offen and len(_dateien(s)) == 1, "nur das Paket mit dem unbrauchbaren Wert"
        if absturz:
            await _absturz(hass, entry)
    if absturz:
        await _starten(hass, entry, db)
        s = entry.runtime_data.schreiber
    for _ in range(20):                                       # wieder Platz: spätestens nach 15 Minuten ist es nachgeholt
        freezer.tick(61)
        await _liefern(hass, entry)
    assert _dateien(s) == [] and not s._sicherung_offen
    if not absturz:
        assert await s.quarantaene_wiederholen()              # blieb ganz in der Quarantäne: der Dienst holt das Brauchbare nach
    werte = sorted(w[0] for w in db.werte("sensor.a"))
    assert werte == [float(k) for k in range(4 * 13) if k != 20]
    assert [r[2] for q in s.quarantaene for r in q.datensaetze] == [666.0]


async def test_datenfehler_bei_voller_platte_nichts_doppelt(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    """Ein Paket mit einem unbrauchbaren Wert. Stückweise senden darf es lzs erst, wenn das Paket nicht noch einmal kommen kann."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    s.puffer += [Zeile(dt_util.utcnow() + timedelta(seconds=k), "sensor.a", float(k), None, None, None, "mittel", "W", False) for k in range(8)]
    await _liefern(hass, entry)
    s._zuletzt_versiegelt -= 2 * MIN
    s.puffer.append(Zeile(dt_util.utcnow() + timedelta(seconds=9), "sensor.a", 9.0, None, None, None, "mittel", "W", False))
    await _liefern(hass, entry)
    db.ausfall = False
    db.fehler_werte = {3.0}
    with platte_voll():
        for _ in range(DATENFEHLER_VERSUCHE + 3):
            await _liefern(hass, entry)
        await _absturz(hass, entry)
    for _ in range(2):
        await _starten(hass, entry, db)
        s = entry.runtime_data.schreiber
        for _ in range(DATENFEHLER_VERSUCHE + 3):
            freezer.tick(61)
            await _liefern(hass, entry)
        werte = sorted(w[0] for w in db.werte("sensor.a"))
        assert werte == [0.0, 1.0, 2.0, 4.0, 5.0, 6.0, 7.0, 9.0], werte
        assert [r[2] for q in s.quarantaene for r in q.datensaetze] == [3.0]
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_logbuch_merkt_sich_das_ungesicherte(hass: HomeAssistant, hass_storage, caplog) -> None:
    from custom_components.lzs.logbuch import Logbuch
    lb = Logbuch.__new__(Logbuch)
    lb._store, lb._offen, lb._stand_offen, lb._ungesichert = Ablage(hass, 1, "lzs_x_logbuch"), [{"id": "1"}], {}, True
    lb._umbenannt = {}
    with platte_voll():
        await lb._sichern()
    assert lb._ungesichert and "nicht gesichert" in caplog.text
    await lb._sichern()
    assert not lb._ungesichert and hass_storage["lzs_x_logbuch"]["data"]["offen"] == [{"id": "1"}]
