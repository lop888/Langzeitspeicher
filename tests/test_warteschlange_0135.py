"""0.1.35: JSON der Warteschlange im Executor, nicht in der HA-Hauptschleife.

Vorher lief json.dumps(p.als_json()) vor async_add_executor_job (Argument wird im
Aufrufer ausgewertet) und json.loads beim Laden direkt in laden(). Bei Paketen bis
20.000 Zeilen blockierte das die Event-Loop. Dateiformat bleibt gleich.
"""

from __future__ import annotations

import json
import threading
from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.lzs import warteschlange as ws_mod
from custom_components.lzs.schreiber import Zeile
from custom_components.lzs.warteschlange import Warteschlange

from test_warteschlange_0131 import _z


def _mitschreiben(aufrufe: list, echt):
    def f(*a, **k):
        aufrufe.append(threading.current_thread() is threading.main_thread())
        return echt(*a, **k)
    return f


async def test_json_nicht_in_der_hauptschleife(hass: HomeAssistant, tmp_path) -> None:
    dumps, loads = [], []
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    zeilen = [_z("sensor.a", i) for i in range(50)]
    with patch.object(ws_mod.json, "dumps", _mitschreiben(dumps, json.dumps)):
        p = await ws.ablegen(zeilen)
        await ws.ersetzen(p, zeilen[:10])
    assert dumps == [False, False]            # beide im Executor-Thread
    ws2 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    with patch.object(ws_mod.json, "loads", _mitschreiben(loads, json.loads)):
        assert await ws2.laden() == 10
    assert loads == [False]


async def test_dateiformat_unveraendert(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    p = await ws.ablegen([_z("sensor.a", 0), _z("sensor.b", 1)])
    datei = tmp_path / p.dateiname
    assert datei.read_text(encoding="utf-8") == json.dumps(p.als_json(), separators=(",", ":"))
    assert p.groesse == datei.stat().st_size
