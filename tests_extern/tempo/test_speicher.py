"""Wächst der Speicherbedarf von lzs im Lauf der Wochen? (26.12.2026, 0.1.65) Eine Messung mit Grenze.

    LZS_TAGE=12 PYTHONPATH=.:tests pytest -p no:cacheprovider tests_extern/tempo/test_speicher.py -s

Ein Haus mit 600 Entitäten im Zeitraffer, ein Takt je Minute. Jeden Tag kommt vor, was über Wochen Listen füllen könnte: ständig wechselnde
Attribute, Entitäten, die kommen, umbenannt werden und verschwinden, Ausfälle in allen Längen, eine Stunde ohne db-server, unbrauchbare
Zeilen in der Quarantäne, neu gesetzte Einstellungen. Gezählt wird, was in Dateien von lzs angelegt wurde und noch lebt (tracemalloc). Nach dem
Einschwingen darf es von Woche zu Woche nicht mehr werden.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import gc
import os
import random
import tracemalloc

import asyncpg
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest

from test_integration import FalscheDB, _einrichten

TAGE = int(os.environ.get("LZS_TAGE", "6"))
ENTITAETEN = 600


class DurchlaufDB(FalscheDB):
    """Nimmt alles an und merkt sich nichts, sonst wüchse der Speicher hier."""

    mit_fehler = True

    def __init__(self) -> None:
        super().__init__()
        self.n_attr, self.zeilen = 0, 0

    async def attribute_registrieren(self, neue):
        self._pruefen()
        aus = {}
        for h, _t in neue:
            self.n_attr += 1
            aus[h] = self.n_attr
        return aus

    async def liefern(self, lief):
        self._pruefen()
        if self.datenfehler and any(d[2] is not None and 50 < d[2] < 51 for d in lief.datensaetze):
            raise asyncpg.DataError("unbrauchbare Zeile")
        self.zeilen += lief.zeilen
        return "ok"

    async def lebenszeichen(self, von, bis):
        self._pruefen()


@pytest.fixture(autouse=True)
def eigene_integrationen(enable_custom_integrations):
    yield


@pytest.fixture
def db():
    return DurchlaufDB()


def _von_lzs(bild: tracemalloc.Snapshot) -> tuple[int, int, list]:
    st = bild.filter_traces([tracemalloc.Filter(True, "*/custom_components/lzs/*")]).statistics("lineno")
    return sum(x.size for x in st), sum(x.count for x in st), st[:12]


async def test_speicher_waechst_nicht(hass: HomeAssistant, db, freezer) -> None:
    z = random.Random(1)
    t = datetime(2026, 11, 2, 0, 0, tzinfo=dt_util.UTC)
    freezer.move_to(t)
    entry = await _einrichten(hass, db, startsperre=0, fehler_entitaeten=True, logbuch_aktiv=False, attribute_muster=["*"])
    reg, namen = er.async_get(hass), [f"sensor.g{i:04d}" for i in range(ENTITAETEN)]
    werte = []
    neu = 0
    tracemalloc.start(1)
    try:
        for tag in range(TAGE):
            for minute in range(1440):
                t += timedelta(minutes=1)
                freezer.move_to(t)
                s = entry.runtime_data.schreiber
                for _ in range(40):
                    e = z.choice(namen)
                    x = z.random()
                    hass.states.async_set(e, "unavailable" if x < 0.02 else "unknown" if x < 0.03 else f"{z.random() * 100:.2f}",
                                          {"unit_of_measurement": "W", "state_class": "measurement", **({"zeit": str(t), "n": z.random()} if x > 0.9 else {})})
                if minute % 97 == 0:          # Entitäten kommen und gehen, werden umbenannt
                    neu += 1
                    r = reg.async_get_or_create("sensor", "test", f"u{neu}", suggested_object_id=f"neu_{neu}")
                    hass.states.async_set(r.entity_id, "1")
                    if neu % 3 == 0:
                        reg.async_update_entity(r.entity_id, new_entity_id=f"sensor.umbenannt_{neu}")
                        hass.states.async_remove(r.entity_id)
                    if neu > 5:
                        alt = [x for x in reg.entities.values() if x.platform == "test"][0]
                        hass.states.async_remove(alt.entity_id)
                        reg.async_remove(alt.entity_id)
                db.ausfall = 600 <= minute < 660
                if minute in (300, 900):
                    db.datenfehler = True
                    await hass.async_block_till_done()
                    await s._takt(t)
                    await s._takt(t)
                    db.datenfehler = False
                if minute == 1000:
                    hass.config_entries.async_update_entry(entry, options={**entry.options, "nie_senden": [f"sensor.g{tag:04d}"]})
                if minute % 5 == 0:
                    await hass.async_block_till_done()
                s._naechster_versuch = None if not db.ausfall else s._naechster_versuch
                await s._takt(t)
            await hass.async_block_till_done()
            gc.collect()
            groesse, anzahl, st = _von_lzs(tracemalloc.take_snapshot())
            werte.append(groesse)
            print(f"\nTag {tag + 1}: lzs hält {groesse / 1e6:.2f} MB in {anzahl} Stücken; {db.zeilen} Zeilen geliefert; {s.cache_groessen()}; Quarantäne {len(s.quarantaene)}", end="")
        print("\n" + "\n".join(f"   {x.size / 1000:8.0f} kB {x.count:7d}  {x.traceback[0].filename.rsplit('/', 1)[-1]}:{x.traceback[0].lineno}" for x in st))
    finally:
        tracemalloc.stop()
    haelfte = len(werte) // 2
    assert max(werte[haelfte:]) < 1.15 * max(werte[1:haelfte + 1]) + 200_000, [f"{w / 1e6:.2f} MB" for w in werte]
