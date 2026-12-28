"""Ende-zu-Ende gegen die echte Datenbank (0.1.63): HA startet neu, während der db-server weg ist.

Jeder Wert liegt solange auf der HA-Platte und kommt später an. werte() zeigte die Zeit vom Beginn des Ausfalls bis zum
Neustart trotzdem als Lücke. Geprüft wird hier, was werte() danach zeigt:
  - keine Lücke, wenn HA nur kurz neu startete (sauber beendet oder abgestürzt, vor oder nach der Rückkehr des db-servers);
  - war HA länger aus, genau diese Zeit und keine Minute mehr;
  - der nächtliche Job, der Lücken für immer festhält (_luecken_festschreiben), findet zu keinem Zeitpunkt eine falsche.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import asyncpg
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import Datenbank

import e2e_hilfe as h

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
DBN, SCH = "lzs_test_nia", "lzs_nia"
MESS = {"state_class": "measurement", "unit_of_measurement": "W"}
MIN = timedelta(minutes=1)


@pytest.fixture
def schema():
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)


class Ablauf:
    """HA mit einem Wert je Minute; ab() und an() schalten den db-server, neustart() HA."""

    def __init__(self, hass: HomeAssistant, freezer) -> None:
        self.hass, self.freezer = hass, freezer
        self.t0 = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=7)
        self.minute = 0
        self.weg = None
        freezer.move_to(self.t0)
        self.eintrag = MockConfigEntry(domain=DOMAIN, data={**h.daten(DBN, SCH), "ssl": "aus"},
                                       options={**DEFAULT_OPTIONS, "startsperre": 0, "logbuch_aktiv": False, "exc_domains": ["zone"]})
        self.eintrag.add_to_hass(hass)

    async def starten(self) -> None:
        assert await self.hass.config_entries.async_setup(self.eintrag.entry_id)
        await self.hass.async_block_till_done()

    async def beenden(self, absturz: bool = False) -> None:
        if absturz:
            with patch.object(self.s, "_letzter_versuch"):
                assert await self.hass.config_entries.async_unload(self.eintrag.entry_id)
        else:
            assert await self.hass.config_entries.async_unload(self.eintrag.entry_id)
        await self.hass.async_block_till_done()

    @property
    def s(self):
        return self.eintrag.runtime_data.schreiber

    @contextmanager
    def ohne_db(self):
        async def weg(*_a, **_k):
            raise ConnectionRefusedError("db-server weg")

        namen = ("verbinden", "liefern", "entitaeten_registrieren", "attribute_registrieren", "lebenszeichen", "register_laden",
                 "letzte_werte_laden", "zustand_laden")
        with patch.multiple(Datenbank, **{n: weg for n in namen if hasattr(Datenbank, n)}):
            yield

    async def laufen(self, minuten: int) -> None:
        for _ in range(minuten):
            self.minute += 1
            self.freezer.move_to(self.t0 + self.minute * MIN)
            self.hass.states.async_set("sensor.oft", str(1000 + self.minute), MESS)
            await self.hass.async_block_till_done()
            self.s._naechster_versuch = None
            for _ in range(3):
                await self.s.leeren()

    async def festschreiben(self) -> list:
        """Der nächtliche Job: Was findet er jetzt?"""
        con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
        try:
            await con.execute(f'SET search_path = "{SCH}", public')
            await con.execute("SELECT _luecken_festschreiben()")
            return [(self._min(r["beginn"]), self._min(r["ende"])) for r in await con.fetch("SELECT beginn, ende FROM luecke ORDER BY 1")]
        finally:
            await con.close()

    def _min(self, t) -> float:
        return round((t - self.t0) / MIN, 2)

    async def werte(self, eid: str, bis: int, raster: int = 15) -> dict:
        con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
        try:
            await con.execute(f'SET search_path = "{SCH}", public')
            z = await con.fetch("SELECT * FROM werte($1, $2, $3, $4)", eid, self.t0, self.t0 + bis * MIN, str(raster))
            return {int(self._min(r["zeit"])): (r["wert"], r["status"]) for r in z}
        finally:
            await con.close()


@pytest.mark.parametrize("absturz", [False, True])
@pytest.mark.parametrize("db_zuerst", [False, True])
async def test_kurzer_neustart_ist_keine_luecke(hass: HomeAssistant, freezer, schema, absturz, db_zuerst) -> None:
    a = Ablauf(hass, freezer)
    await a.starten()
    hass.states.async_set("sensor.selten", "55", MESS)
    await a.laufen(30)
    with a.ohne_db():
        await a.laufen(30)
        hass.states.async_set("sensor.selten", "77", MESS)
        await a.laufen(30)
        if not db_zuerst:
            await a.beenden(absturz)
            await a.starten()
            assert a.s.offline
            await a.laufen(30)
    if db_zuerst:
        await a.beenden(absturz)
        assert await a.festschreiben() == []
        a.freezer.move_to(a.t0 + (a.minute + 1) * MIN)
        await a.starten()
        assert await a.festschreiben() == [], "auch direkt nach dem Start nicht"
    for _ in range(4):
        await a.laufen(5)
        assert await a.festschreiben() == []
    ende = a.minute // 15 * 15
    oft = await a.werte("sensor.oft", ende)
    assert len(oft) == ende // 15 and all(st == "wert" for _w, st in oft.values()), oft
    selten = await a.werte("sensor.selten", ende)
    assert all(w == (55.0 if k < 60 else 77.0) and st in ("wert", "unveraendert") for k, (w, st) in selten.items()), selten


@pytest.mark.parametrize("absturz", [False, True])
async def test_war_ha_laenger_aus_ist_genau_das_die_luecke(hass: HomeAssistant, freezer, schema, absturz) -> None:
    a = Ablauf(hass, freezer)
    await a.starten()
    hass.states.async_set("sensor.selten", "55", MESS)
    await a.laufen(30)
    with a.ohne_db():
        await a.laufen(59)
        await a.beenden(absturz)
        a.minute = 135                                    # HA ist von Minute 89 bis 135 aus
        a.freezer.move_to(a.t0 + a.minute * MIN)
        await a.starten()
        await a.laufen(30)
    await a.laufen(20)
    (von, bis), = await a.festschreiben()
    assert 87 <= von <= 90 and 135 <= bis <= 136, (von, bis)
    for eid in ("sensor.oft", "sensor.selten"):
        w = await a.werte(eid, 180)
        assert {k for k, (_w, st) in w.items() if st == "keine_daten"} == {90, 105, 120}, (eid, w)
