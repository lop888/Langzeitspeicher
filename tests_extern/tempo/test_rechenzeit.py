"""Was kostet lzs in Home Assistant? (26.12.2026, 0.1.65) Kein Test im üblichen Sinn, sondern eine Messung.

    PYTHONPATH=.:tests pytest -p no:cacheprovider tests_extern/tempo/test_rechenzeit.py -s
    LZS_OPTIONEN=optionen.json …                    mit den eigenen Einstellungen (Diagnose herunterladen, Abschnitt options)

2.250 Entitäten wie im echten Haus, 60.000 Zustandsänderungen (ein Haus mit 1,65 Mio. Werten am Tag braucht dafür 50 Minuten). Gemessen wird die Zeit
in der Ereignisschleife: je Änderung und für einen Takt (Lieferung bilden und bestätigen), gerechnet in Prozessorzeit, damit andere Programme nicht stören.
"""

from __future__ import annotations

import json
import os
import statistics
import time

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest

from test_integration import _einrichten
from test_integration import db  # noqa: F401  (Fixture)

ANZAHL, AENDERUNGEN = 2250, 60_000


def _zustand(i: int, n: int) -> tuple[str, str, dict]:
    if i % 9 == 0:
        return f"binary_sensor.raum_{i:04d}_kontakt", ("on", "off")[n % 2], {"device_class": "door"}
    if i % 17 == 0:
        return f"sensor.geraet_{i:04d}_status", ("Bereit", "Läuft", "Pause")[n % 3], {"icon": "mdi:cog"}
    einheit = ("W", "°C", "kWh", "%")[i % 4]
    a = {"unit_of_measurement": einheit, "state_class": "total_increasing" if einheit == "kWh" else "measurement", "friendly_name": f"Sensor {i}"}
    return f"sensor.raum_{i:04d}_wert", f"{i + n * 0.37:.2f}", a


@pytest.fixture(autouse=True)
def eigene_integrationen(enable_custom_integrations):
    yield


@pytest.mark.parametrize("mit_lzs", [False, True])
async def test_rechenzeit(hass: HomeAssistant, db, mit_lzs: bool) -> None:  # noqa: F811
    optionen = json.load(open(os.environ["LZS_OPTIONEN"], encoding="utf-8")) if os.environ.get("LZS_OPTIONEN") else {"standard": "alles", "startsperre": 0}
    for i in range(ANZAHL):
        e, w, a = _zustand(i, 0)
        hass.states.async_set(e, w, a)
    s = None
    if mit_lzs:
        entry = await _einrichten(hass, db, **{**optionen, "startsperre": 0, "logbuch_aktiv": False})
        s = entry.runtime_data.schreiber
    await hass.async_block_till_done()
    zeiten, takte = [], []
    n = 0
    while n < AENDERUNGEN:
        t = time.process_time()
        for _ in range(500):
            n += 1
            i = (n * 7) % ANZAHL
            hass.states.async_set(*_zustand(i, n // ANZAHL + 1))
        zeiten.append((time.process_time() - t) / 500)
        if s is not None:
            t = time.process_time()
            await s._takt(dt_util.utcnow())
            takte.append(time.process_time() - t)
    print(f"\n{'mit' if mit_lzs else 'ohne'} lzs: je Änderung {statistics.median(zeiten) * 1e6:.1f} µs (beste 500: {min(zeiten) * 1e6:.1f})"
          + (f"; Takt mit rund 480 Zeilen {statistics.median(takte) * 1000:.1f} ms, längster {max(takte) * 1000:.1f} ms; geschrieben {s.stats['zeilen_gesamt']}" if s else ""))
