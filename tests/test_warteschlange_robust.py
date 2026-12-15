"""Regression (0.1.34): Warteschlange robust gegen kaputte Dateien und volle Platte.

- Eine nicht lesbare Datei (kein UTF-8) darf das Laden nicht abbrechen: Vorher warf
  _alle_lesen im Executor, laden() und damit starten() scheiterten -> Integration lief
  gar nicht, auch nicht offline (ConfigEntryNotReady in Schleife).
- Scheitert das Schreiben (Platte voll), bleibt keine halbe .tmp-Datei liegen.
- Nach einem Schreibfehler wird nicht bei jedem Takt erneut versiegelt (Log-Flut,
  JSON-Serialisierung des ganzen Puffers in der Hauptschleife alle 5 s).
"""

from __future__ import annotations

from datetime import timedelta
import errno
import os
from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.lzs import warteschlange as ws_mod
from custom_components.lzs.const import VERSIEGELN_ZEILEN
from custom_components.lzs.schreiber import Zeile
from custom_components.lzs.warteschlange import Warteschlange

from test_integration import FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)
from test_warteschlange_0131 import _z


async def test_unlesbare_datei_bricht_laden_nicht_ab(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    gut = await ws.ablegen([_z("sensor.a", 0)])
    (tmp_path / "20000101T000000000000_kaputt.json").write_bytes(b"\xff\xfe\x00kaputt")
    ws2 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    assert await ws2.laden() == 1
    assert [p.id for p in ws2.pakete] == [gut.id]
    assert ws2.unlesbar == ["20000101T000000000000_kaputt.json"]
    # nichts gelöscht
    assert (tmp_path / "20000101T000000000000_kaputt.json").exists()


def test_schreibfehler_hinterlaesst_kein_tmp(tmp_path) -> None:
    pfad = str(tmp_path / "x.json")
    echt = os.fsync

    def voll(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(ws_mod.os, "fsync", side_effect=voll):
        try:
            ws_mod._schreiben(pfad, "{}")
        except OSError:
            pass
        else:
            raise AssertionError("Fehler hätte durchgereicht werden müssen")
    assert os.fsync is echt
    assert sorted(os.listdir(tmp_path)) == []


async def test_versiegeln_nach_schreibfehler_mit_pause(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)                 # erster Fehler: Uhr startet
    # großer Puffer: würde ohne Pause bei jedem Takt versiegeln
    s.puffer.extend(_z("sensor.m", i % 3600) for i in range(VERSIEGELN_ZEILEN))
    aufrufe = 0

    async def voll(_zeilen):
        nonlocal aufrufe
        aufrufe += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(s.warteschlange, "ablegen", side_effect=voll):
        for _ in range(5):
            await _liefern(hass, entry)
    assert aufrufe == 1, aufrufe
    assert s.puffer, "Werte bleiben im Speicher"
    # nach der Pause neuer Versuch
    s._versiegeln_pause_bis -= timedelta(seconds=61)
    with patch.object(s.warteschlange, "ablegen", side_effect=voll):
        await _liefern(hass, entry)
    assert aufrufe == 2
