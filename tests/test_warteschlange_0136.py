"""Regression (0.1.36, Prüfrunde 5).

- ersetzen(): scheitert das Schreiben der gekürzten Datei (Platte voll), bleibt das Paket
  im Speicher unverändert. Vorher war p.zeilen schon gekürzt – ausgeliefert und gelöscht
  wurde später das gekürzte Paket, die Datei hatte aber noch alles, ungezählt.
- Unlesbare Dateien zählen zur Größe der Warteschlange (MB-Grenze, Diagnose).
"""

from __future__ import annotations

import errno
import json
import os
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.lzs import warteschlange as ws_mod
from custom_components.lzs.schreiber import Zeile
from custom_components.lzs.warteschlange import Warteschlange

from test_warteschlange_0131 import _z


async def test_ersetzen_schreibfehler_laesst_paket_unveraendert(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    p = await ws.ablegen([_z("sensor.a", i) for i in range(5)])
    groesse_vorher, zeilen_vorher = p.groesse, list(p.zeilen)

    def voll(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(ws_mod.os, "fsync", side_effect=voll), pytest.raises(OSError):
        await ws.ersetzen(p, zeilen_vorher[:2])
    assert p.zeilen == zeilen_vorher            # Speicher = Datei
    assert p.groesse == groesse_vorher
    datei = json.loads((tmp_path / p.dateiname).read_text())
    assert len(datei["zeilen"]) == 5
    # danach klappt es
    await ws.ersetzen(p, zeilen_vorher[:2])
    assert len(p.zeilen) == 2
    assert len(json.loads((tmp_path / p.dateiname).read_text())["zeilen"]) == 2


async def test_unlesbare_dateien_zaehlen_zur_groesse(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    gut = await ws.ablegen([_z("sensor.a", 0)])
    (tmp_path / "20000101T000000000000_kaputt.json").write_bytes(b"\xff\xfe" + b"x" * 5000)   # kein UTF-8
    (tmp_path / "20000101T000000000001_json.json").write_text("{kein json" + " " * 3000)      # lesbar, aber kaputt
    ws2 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    await ws2.laden()
    assert sorted(ws2.unlesbar) == ["20000101T000000000000_kaputt.json", "20000101T000000000001_json.json"]
    assert ws2.unlesbar_groesse == 5002 + os.path.getsize(tmp_path / "20000101T000000000001_json.json")
    assert ws2.groesse == gut.groesse + ws2.unlesbar_groesse
