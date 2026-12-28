"""Ende-zu-Ende gegen die echte Datenbank (0.1.61): langer Ausfall, die Warteschlange läuft über.

Drei Stunden ohne db-server, 150 Sensoren im Minutentakt, Warteschlange nur 1 MB: Die ältesten Momentanwerte werden
verworfen. Geprüft wird, was werte() danach zeigt:
  - die verworfene Zeit ist eine Lücke, keine gerade Linie;
  - ein Sensor, der sich nur in der verworfenen Zeit änderte, steht danach auf dem neuen Stand;
  - ebenso einer, der sich dort und später noch einmal änderte (dazwischen gilt der verworfene Stand);
  - Zählerstände sind vollständig, nichts steht doppelt in der Datenbank.
"""

from __future__ import annotations

from datetime import timedelta

import asyncpg
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

import e2e_hilfe as h

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
DBN, SCH = "lzs_test_lang", "lzs_lang"
MESS = {"state_class": "measurement", "unit_of_measurement": "W"}
AUFRUFE = ("liefern", "entitaeten_registrieren", "attribute_registrieren", "lebenszeichen", "letzte_werte_laden")


@pytest.fixture
def schema():
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)


async def _an(hass: HomeAssistant, **opt):
    e = MockConfigEntry(domain=DOMAIN, data={**h.daten(DBN, SCH), "ssl": "aus"},
                        options={**DEFAULT_OPTIONS, "startsperre": 0, "logbuch_aktiv": False, "exc_domains": ["zone"],
                                 **opt})
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    return e, e.runtime_data.schreiber


async def test_uebergelaufene_warteschlange_zeigt_die_luecke(hass: HomeAssistant, freezer, schema) -> None:
    t0 = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
    freezer.move_to(t0)
    _entry, s = await _an(hass, warteschlange_mb=1)

    def minute(m: int) -> None:
        for i in range(150):
            hass.states.async_set(f"sensor.m_{i}", str(1000 + m), MESS)
        hass.states.async_set("sensor.zaehler", str(m), {"state_class": "total_increasing", "unit_of_measurement": "kWh"})
        if m in (0, 10):
            hass.states.async_set("sensor.selten", "55" if m == 0 else "77", MESS)
        if m in (0, 12, 150):
            hass.states.async_set("sensor.zweimal", {0: "10", 12: "20", 150: "30"}[m], MESS)

    minute(0)
    await hass.async_block_till_done()
    await s.leeren()
    assert s.puffer_laenge == 0

    async def weg(*_a, **_k):
        raise ConnectionError("db-server weg")

    echt = {n: getattr(s.db, n) for n in AUFRUFE}
    for n in AUFRUFE:
        setattr(s.db, n, weg)
    for m in range(1, 181):
        freezer.move_to(t0 + timedelta(minutes=m))
        minute(m)
        await hass.async_block_till_done()
        s._naechster_versuch = None
        await s.leeren()
    verloren = s.stats["verworfen_warteschlange"]
    assert verloren > 5000 and s.warteschlange.groesse <= 1024 * 1024
    (von, bis), = s._verworfen_zeiten
    assert von < t0 + timedelta(minutes=5) and t0 + timedelta(minutes=30) < bis < t0 + timedelta(minutes=140)

    for n in AUFRUFE:
        setattr(s.db, n, echt[n])
    for m in range(181, 200):
        freezer.move_to(t0 + timedelta(minutes=m))
        minute(m)
        await hass.async_block_till_done()
        s._naechster_versuch = None
        for _ in range(8):
            await s.leeren()
    assert s.puffer_laenge == 0

    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        await con.execute(f'SET search_path = "{SCH}", public')

        async def verlauf(eid: str) -> dict:
            z = await con.fetch("SELECT * FROM werte($1, $2, $3, '15')", eid, t0, t0 + timedelta(minutes=195))
            return {round((r["zeit"] - t0).total_seconds() / 60): (r["wert"], r["status"]) for r in z}

        erster = 15 * (int((von - t0).total_seconds() // 900) + 1)      # erstes ganz verworfenes 15-min-Fenster
        letzter = 15 * int((bis - t0).total_seconds() // 900)           # Fenster, in dem die Lücke endet
        assert letzter - erster >= 30, "sonst prüft der Test nichts"

        m0 = await verlauf("sensor.m_0")
        ganz_weg = [m0[k] for k in range(erster, letzter, 15)]
        assert all(w == (None, "keine_daten") for w in ganz_weg), m0
        assert all(m0[k][1] == "wert" for k in range(letzter + 15, 195, 15)), m0

        selten = await verlauf("sensor.selten")
        assert selten[0] == (77.0, "wert") or selten[0][1] == "wert", selten        # Wechsel um Minute 10
        assert all(selten[k] == (None, "keine_daten") for k in range(erster, letzter, 15)), selten
        assert all(selten[k] == (77.0, "unveraendert") for k in range(letzter + 15, 195, 15)), selten

        zweimal = await verlauf("sensor.zweimal")
        assert all(zweimal[k] == (20.0, "unveraendert") for k in range(letzter + 15, 150, 15)), zweimal
        assert zweimal[150] == (30.0, "wert") and zweimal[165] == (30.0, "unveraendert"), zweimal

        zaehler = await verlauf("sensor.zaehler")
        assert all(w[1] == "wert" for w in zaehler.values()), zaehler
        n = await con.fetchval("SELECT count(*) FROM messung m JOIN entitaet e ON e.id = m.entitaet_id "
                               "WHERE e.entity_id = 'sensor.zaehler'")
        assert n == 200, "jeder Zählerstand genau einmal"
        gesamt, eindeutig = await con.fetchrow("SELECT count(*), count(DISTINCT (zeit, entitaet_id)) FROM messung")
        assert gesamt == eindeutig
        assert gesamt + verloren == 200 * 151 + 2 + 3, "geschrieben + verloren = erfasst"
        # das Lebenszeichen lässt genau die Lücke aus
        lz = await con.fetch("SELECT von, bis FROM lieferung WHERE zeilen_soll = 0 ORDER BY von")
        assert not [r for r in lz if r["von"] < bis and r["bis"] > von]
        assert any(r["von"] == bis for r in lz)
    finally:
        await con.close()
