"""Ende-zu-Ende gegen die echte Datenbank (0.1.65): HA startet, während der Umstieg der stabilen Datenbank erst bei Stand n angekommen ist.

Jeder Stand von 4 bis 18 muss gehen. lzs schreibt sofort, lässt weg, was es dort noch nicht gibt, und nimmt es dazu, sobald der Rest
eingespielt ist – ohne Neustart, nur mit der Prüfung alle zehn Minuten.
"""

from __future__ import annotations

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

import e2e_hilfe as h
from test_e2e_zurueckgespielt import DBN, MESS, SCH, Ablauf, _lesen

from custom_components.lzs.logik import fehler_entitaet

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
EXTRA = ["842_fehler_ausnahmen", "843_fehler_ausnahmen_ha", "861_uhr_absichern", "862_lesen_schnell", "880_notfall_api"]


@pytest.mark.parametrize("modus", ["verwerfen", "null"])
@pytest.mark.parametrize("stand", range(4, 19))
async def test_start_bei_jedem_stand(hass: HomeAssistant, freezer, stand: int, modus: str) -> None:
    h.stoerungen_dulden(hass)
    h.schema_neu(DBN, SCH, bis=f"{stand:03d}")
    h.jobs_aus(DBN)
    a = Ablauf(hass, freezer, ungueltig_modus=modus)
    for n in range(4):
        a.setze(f"sensor.alt_{n}", n)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id), f"Stand {stand}: startet nicht"
    await hass.async_block_till_done()
    ab = dt_util.utcnow()

    async def betrieb(k: int) -> None:
        for i in range(5):
            a.setze("sensor.alt_0", 100 * k + i, raum=f"r{i}")
            a.setze(f"sensor.neu_{k}", 10 * k + i)
            if i == 2:
                hass.states.async_set("sensor.alt_1", "unavailable", MESS)
            if i == 4:
                a.setze("sensor.alt_1", 1000 * k)
            await a.takt(65)
        await a.nachliefern()

    await betrieb(1)
    assert a.s.db.version == stand and not a.s.quarantaene and not a.s.stats["schreibfehler"], (stand, list(a.s.fehler_log)[-3:])
    for name in [n for n in h.SKRIPTE if int(n[:3]) > stand] + EXTRA:
        h.psql(DBN, datei=h.SQL / f"{name}.sql", schema=SCH, writer_pw=h.WPW, reader_pw=h.RPW)
        a.setze("sensor.alt_2", int(name[:3]))            # HA schreibt dabei weiter
        await a.takt(5)
    h.jobs_aus(DBN)
    await a.nachliefern()
    assert await a.s.schema_nachpruefen() is None and a.s.db.version == 18
    await betrieb(2)
    await a.takt(65)
    assert not a.s.quarantaene and not a.s.stats["schreibfehler"] and a.s.schema_sperre is None, list(a.s.fehler_log)[-3:]
    ist: dict[str, list] = {}
    for r in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 "
                          "AND position('#' IN e.entity_id) = 0 AND m.wert_num IS NOT NULL ORDER BY 1, 2", ab):
        ist.setdefault(r["entity_id"], []).append((r["zeit"], r["wert_num"]))
    assert ist == {e: x for e, l in a.werte.items() if (x := [(z, float(w)) for z, w in l if z > ab])}
    codes = [int(r["wert_num"]) for r in await _lesen(
        "SELECT m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE e.entity_id = $1 ORDER BY m.zeit", fehler_entitaet("sensor.alt_1"))]
    assert codes == ([2, 0, 2, 0] if stand >= 13 else [2, 0]), "Ausfälle ab Stand 13"
