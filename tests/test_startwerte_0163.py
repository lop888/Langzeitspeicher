"""0.1.63: Der erste Wert nach dem HA-Start geht nicht verloren, wenn der db-server später kommt.

Nach einem Stromausfall ist HA oft vor dem db-server da. Der Startbestand (Vergleich mit der Datenbank) lief dann erst nach
dessen Rückkehr und sah nur den Zustand von diesem Moment: Hatte sich ein Sensor inzwischen weitergedreht, fehlte sein
Wert vom Start.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from test_integration import ALLE_ATTRIBUTE, FalscheDB, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_offline_0133 import _offline_einrichten

KWH = {"unit_of_measurement": "kWh", "state_class": "total_increasing"}


def _in_db(db: FalscheDB, eid: str, *werte: tuple, art: str = "letzter") -> None:
    """Zeilen, die schon vor diesem Start in der Datenbank standen: (Zeit, Zahl)."""
    nr = len(db.register) + 1
    db.register[eid] = (nr, art, "kWh")
    for zeit, zahl in werte:
        db.messung.append((zeit, nr, zahl, None, None))
    db.letzte[eid] = (werte[-1][0], werte[-1][1], None, None)


async def test_wert_vom_start_kommt_nach(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    _in_db(db, "sensor.gas", (dt_util.utcnow() - timedelta(hours=3), 100.0))
    hass.states.async_set("sensor.gas", "100.5", KWH)            # hat sich während des Stromausfalls geändert
    start = hass.states.get("sensor.gas").last_updated
    freezer.tick(timedelta(seconds=30))
    entry, weg = await _offline_einrichten(hass, db)
    freezer.tick(timedelta(minutes=50))
    hass.states.async_set("sensor.gas", "101", KWH)
    dann = hass.states.get("sensor.gas").last_updated
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=10))
    weg.an = True
    for _ in range(3):
        await _liefern(hass, entry)
    nr = db.nr("sensor.gas")
    assert sorted((r[0], r[2]) for r in db.messung if r[1] == nr)[1:] == [(start, 100.5), (dann, 101.0)]
    assert db.letzte["sensor.gas"][1] == 101.0
    assert entry.runtime_data.schreiber.stats["startbestand"] == 1
    assert entry.runtime_data.schreiber._start_staende == {}     # hält keine Zustände fest


async def test_unveraendert_wird_nicht_noch_einmal_geschrieben(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    _in_db(db, "sensor.gas", (dt_util.utcnow() - timedelta(hours=3), 100.0))
    hass.states.async_set("sensor.gas", "100", KWH)
    entry, weg = await _offline_einrichten(hass, db)
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.gas", "101", KWH)
    await hass.async_block_till_done()
    weg.an = True
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.werte("sensor.gas") == [(100.0, None), (101.0, None)]


async def test_schon_aufgezeichnetes_nicht_doppelt(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Integration bei laufendem HA neu geladen, während der db-server weg ist: Der Wert steht schon in der Datenbank."""
    hass.states.async_set("sensor.gas", "100.5", KWH)
    schon = hass.states.get("sensor.gas").last_updated
    _in_db(db, "sensor.gas", (schon - timedelta(hours=1), 100.0), (schon, 100.5))
    freezer.tick(timedelta(minutes=5))
    entry, weg = await _offline_einrichten(hass, db)
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.gas", "101", KWH)
    await hass.async_block_till_done()
    weg.an = True
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.werte("sensor.gas") == [(100.0, None), (100.5, None), (101.0, None)]


async def test_noch_im_puffer_nicht_doppelt(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Der erste Zugriff nach dem Start scheitert, und der Wert vom Start kam selbst als Ereignis: steht im Puffer."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    s._startbestand_ansetzen()                                    # der Stand mit sensor.a = 1
    freezer.tick(timedelta(seconds=20))
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    assert len(s.puffer) == 2
    assert await s._startwerte_nachtragen({}) == 0
    s.offen, s.puffer = None, s.puffer
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


async def test_mehrere_versuche_ein_wert(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Scheitert das Nachsehen mehrmals, zählt weiter der Stand vom Start – und er kommt genau einmal."""
    hass.states.async_set("sensor.a", "1")
    db.ausfall = True
    entry = await _einrichten(hass, db)
    for w in ("2", "3"):
        freezer.tick(timedelta(seconds=30))
        hass.states.async_set("sensor.a", w)
        await hass.async_block_till_done()
        await _liefern(hass, entry)
    db.ausfall = False
    for _ in range(4):
        await _liefern(hass, entry)
    nr = db.nr("sensor.a")
    assert [r[2] for r in sorted(r for r in db.messung if r[1] == nr)] == [1.0, 2.0, 3.0]


async def test_ungueltig_und_nicht_gespeichert_bleiben_aussen_vor(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    hass.states.async_set("sensor.a", "unavailable")
    hass.states.async_set("sensor.b", "1")
    db.ausfall = True
    entry = await _einrichten(hass, db, exc_entities=["sensor.b"])
    freezer.tick(timedelta(seconds=30))
    for eid in ("sensor.a", "sensor.b"):
        hass.states.async_set(eid, "5")
    await hass.async_block_till_done()
    db.ausfall = False
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(5.0, None)] and "sensor.b" not in db.register


async def test_nur_attribute_geaendert_ein_wert(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    hass.states.async_set("sensor.a", "1", {"x": 1})
    start = hass.states.get("sensor.a").last_updated
    db.ausfall = True
    entry = await _einrichten(hass, db)
    freezer.tick(timedelta(seconds=30))
    hass.states.async_set("sensor.a", "1", {"x": 2})
    await hass.async_block_till_done()
    db.ausfall = False
    for _ in range(3):
        await _liefern(hass, entry)
    assert [(r[0], r[2]) for r in db.messung] == [(start, 1.0)]


async def test_attribute_gehen_mit(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    hass.states.async_set("sensor.a", "1", {"x": 1})
    db.ausfall = True
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    freezer.tick(timedelta(seconds=30))
    hass.states.async_set("sensor.a", "2", {"x": 1})
    await hass.async_block_till_done()
    db.ausfall = False
    for _ in range(3):
        await _liefern(hass, entry)
    zeilen = sorted(db.messung)
    assert [r[2] for r in zeilen] == [1.0, 2.0] and zeilen[0][4] is not None


async def test_beim_start_ausgeschlossen_bleibt_aussen_vor(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """0.1.64: Wird die Entität wieder aufgenommen, bevor der db-server da ist, kommt ihr Wert aus der Zeit davor nicht nach."""
    _in_db(db, "sensor.gas", (dt_util.utcnow() - timedelta(hours=3), 100.0))
    hass.states.async_set("sensor.gas", "100.5", KWH)
    entry, weg = await _offline_einrichten(hass, db, exc_entities=["sensor.gas"])
    freezer.tick(timedelta(minutes=5))
    hass.config_entries.async_update_entry(entry, options={**entry.options, "exc_entities": []})
    await hass.async_block_till_done()
    hass.states.async_set("sensor.gas", "101", KWH)
    await hass.async_block_till_done()
    weg.an = True
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.werte("sensor.gas") == [(100.0, None), (101.0, None)]
