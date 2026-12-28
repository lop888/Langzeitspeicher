"""Ende-zu-Ende gegen die echte Datenbank (0.1.65): Zieht der feine Verlauf eine gerade Linie über eine Zeit, in der HA aus war?

Grafana verbindet zwei Werte, wenn keine Zeile ohne Wert dazwischen steht. werte(…, 'roh') gibt eine aus, wo eine Lücke beginnt. Sie begann
beim letzten Lebenszeichen, und das ist bei einem Absturz bis zu einer Minute alt: Die Werte dieser Minute lagen dahinter. Von jedem
Sensor, der sich darin noch gemeldet hatte, ging eine gerade Linie über die ganze Zeit ohne HA (seit es Lücken gibt, gefunden 26.12.2026).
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
DBN, SCH = "lzs_test_linie", "lzs_linie"
MESS = {"state_class": "measurement", "unit_of_measurement": "W"}
SEK = timedelta(seconds=1)
SPERRE = 60


@pytest.fixture
def schema():
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)


class Ablauf:
    """HA mit einem Takt alle 5 s. sensor.oft meldet sich jedes Mal, sensor.mal alle 25 s, sensor.selten alle drei Minuten."""

    def __init__(self, hass: HomeAssistant, freezer) -> None:
        self.hass, self.freezer, self.n = hass, freezer, 0
        self.t0 = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=7)
        self.jetzt = self.t0
        freezer.move_to(self.t0)
        self.eintrag = MockConfigEntry(domain=DOMAIN, data={**h.daten(DBN, SCH), "ssl": "aus"},
                                       options={**DEFAULT_OPTIONS, "startsperre": SPERRE, "logbuch_aktiv": False, "exc_domains": ["zone"]})
        self.eintrag.add_to_hass(hass)
        self.zeiten_ohne: list[tuple] = []

    @property
    def s(self):
        return self.eintrag.runtime_data.schreiber

    @contextmanager
    def ohne_db(self):
        async def weg(*_a, **_k):
            raise ConnectionRefusedError("db-server weg")

        namen = ("verbinden", "liefern", "entitaeten_registrieren", "attribute_registrieren", "lebenszeichen", "register_laden",
                 "letzte_werte_laden", "nach_dem_lebenszeichen")
        with patch.multiple(Datenbank, **{n: weg for n in namen if hasattr(Datenbank, n)}):
            yield

    async def starten(self) -> None:
        assert await self.hass.config_entries.async_setup(self.eintrag.entry_id)
        await self.hass.async_block_till_done()

    async def laufen(self, sekunden: int) -> None:
        for _ in range(sekunden // 5):
            self.jetzt += 5 * SEK
            self.freezer.move_to(self.jetzt - 2 * SEK)               # die Werte kommen zwischen zwei Takten
            self.n += 1
            for eid, alle in (("sensor.oft", 1), ("sensor.mal", 5), ("sensor.selten", 36)):
                if self.n % alle == 0:
                    self.hass.states.async_set(eid, str(self.n), MESS)
            await self.hass.async_block_till_done()
            self.freezer.move_to(self.jetzt)
            if self.s._sperre_ende is not None and self.jetzt >= self.s._start_bis:
                self.s._sperre_ende()
                self.s._startsperre_ende(self.jetzt)
            self.s._naechster_versuch = None
            async with self.s._lock:          # die Prüfung alle zehn Minuten läuft nebenher und braucht hier echte Zeit
                pass
            await self.s._takt(self.jetzt)

    async def aus(self, sekunden: int, absturz: bool = False) -> None:
        ab = self.jetzt
        if absturz:
            with patch.object(self.s, "_letzter_versuch"):
                assert await self.hass.config_entries.async_unload(self.eintrag.entry_id)
        else:
            assert await self.hass.config_entries.async_unload(self.eintrag.entry_id)
        for eid in self.hass.states.async_entity_ids("sensor"):
            self.hass.states.async_remove(eid)
        await self.hass.async_block_till_done()
        self.jetzt += sekunden * SEK
        self.freezer.move_to(self.jetzt)
        self.zeiten_ohne.append((ab, self.jetzt))

    def still(self, sekunden: int) -> None:
        self.zeiten_ohne.append((self.jetzt, self.jetzt + sekunden * SEK))
        self.jetzt += sekunden * SEK

    async def linien(self) -> list[str]:
        """Zwei Werte hintereinander, dazwischen war HA mehr als fünf Minuten weg."""
        con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
        try:
            await con.execute(f'SET search_path = "{SCH}", public')
            aus = []
            for eid in ("sensor.oft", "sensor.mal", "sensor.selten"):
                z = await con.fetch("SELECT * FROM werte($1, $2, $3, 'roh')", eid, self.t0, self.jetzt)
                assert sum(r["status"] == "wert" for r in z) > 3, eid
                for a, b in zip(z, z[1:]):
                    for ab, bis in self.zeiten_ohne:
                        if a["wert"] is not None and b["wert"] is not None and min(bis, b["zeit"]) - max(ab, a["zeit"]) > 330 * SEK:
                            aus.append(f"{eid}: {a['zeit']:%H:%M:%S} bis {b['zeit']:%H:%M:%S}, HA weg {ab:%H:%M:%S} bis {bis:%H:%M:%S}")
            return aus
        finally:
            await con.close()


FAELLE = ("absturz", "beendet", "still", "still_dann_absturz", "still_dann_still", "db_eben_weg_dann_beendet", "db_eben_weg_dann_absturz",
          "db_lange_weg_dann_absturz", "db_weg_still_dann_absturz", "beide_stromlos_ha_zuerst")


@pytest.mark.parametrize("nach", [5, 25, 40, 55, 60])
@pytest.mark.parametrize("fall", FAELLE)
async def test_keine_gerade_linie(hass: HomeAssistant, freezer, schema, fall: str, nach: int) -> None:
    a = Ablauf(hass, freezer)
    await a.starten()
    await a.laufen(SPERRE + 300 + nach)            # nach: so lange nach einem Lebenszeichen passiert es
    if fall == "absturz":
        await a.aus(1800, absturz=True)
    elif fall == "beendet":
        await a.aus(1800)
    elif fall.startswith("still"):
        a.still(1800)
        await a.laufen(20)
        if fall == "still_dann_absturz":
            await a.aus(1800, absturz=True)
        elif fall == "still_dann_still":
            a.still(1200)
            await a.laufen(20)
    elif fall.startswith("db_eben_weg"):
        with a.ohne_db():
            await a.laufen(nach)
            await a.aus(1800, absturz=fall.endswith("absturz"))
    elif fall == "beide_stromlos_ha_zuerst":
        await a.aus(1800, absturz=True)
        with a.ohne_db():
            await a.starten()
            await a.laufen(SPERRE + 200)
    else:
        with a.ohne_db():
            await a.laufen(400 + nach)
            if fall == "db_weg_still_dann_absturz":
                a.still(1800)
                await a.laufen(300)
            await a.aus(1800, absturz=True)
    if fall not in ("still", "still_dann_still", "beide_stromlos_ha_zuerst"):
        await a.starten()
    await a.laufen(SPERRE + 400)
    assert a.s.puffer_laenge == 0 and not a.s._lebend_frueher, list(a.s.fehler_log)[-4:]
    assert await a.linien() == []
    await a.s._beim_beenden(None)
