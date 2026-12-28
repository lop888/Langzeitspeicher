"""0.1.63: HA stand still oder die Uhr wurde verstellt.

Vorher deckte das Lebenszeichen auch die Zeit ab, in der HA gar nicht lief (virtuelle Maschine angehalten, Rechner im
Ruhezustand): werte() zeigte dort den letzten Wert als gerade Linie statt einer Lücke. Und ging die Uhr beim Start vor,
wartete lzs nach dem Berichtigen, bis sie wieder so weit war.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs import const
from custom_components.lzs.const import LUECKE_ABSTAND_S

from test_integration import FalscheDB, _einrichten
from test_integration import db  # noqa: F401  (Fixture)
from test_lebenszeichen_0135 import _mit_lebenszeichen

MIN = timedelta(minutes=1)


async def _takt(hass: HomeAssistant, freezer, s, dauer: timedelta) -> None:
    """Eine Zeitspanne mit einem Takt alle 5 s (wie im Betrieb)."""
    for _ in range(int(dauer.total_seconds() // 5)):
        freezer.tick(timedelta(seconds=5))
        await s._takt(dt_util.utcnow())
    await hass.async_block_till_done()


def _luecken(lz: list[tuple]) -> list[tuple]:
    """Wie _luecken() auf dem Server: mehr als 5 Minuten zwischen dem bisherigen Ende und dem nächsten Beginn."""
    aus, ende = [], None
    for von, bis in sorted(lz):
        if ende is not None and von > ende + timedelta(seconds=LUECKE_ABSTAND_S):
            aus.append((ende, von))
        ende = bis if ende is None else max(ende, bis)
    return aus


async def test_angehaltener_rechner_ist_eine_luecke(hass: HomeAssistant, db: FalscheDB, freezer, caplog) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _takt(hass, freezer, s, 3 * MIN)
    vor = dt_util.utcnow()
    freezer.tick(30 * MIN)                       # niemand läuft: kein Takt, keine Werte
    nach = dt_util.utcnow()
    await s._takt(nach)
    await _takt(hass, freezer, s, 3 * MIN)
    assert _luecken(lz) == [(vor, nach)]
    assert "stand von" in caplog.text and s._stillstand == []
    await _takt(hass, freezer, s, 10 * MIN)
    assert _luecken(lz) == [(vor, nach)]          # danach wieder lückenlos, und nur einmal gemeldet
    assert caplog.text.count("stand von") == 1


async def test_kurzer_haenger_ist_keine(hass: HomeAssistant, db: FalscheDB, freezer, caplog) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _takt(hass, freezer, s, 2 * MIN)
    freezer.tick(4 * MIN)
    await s._takt(dt_util.utcnow())
    await _takt(hass, freezer, s, 2 * MIN)
    assert _luecken(lz) == [] and "stand von" not in caplog.text


async def test_stillstand_mitten_im_ausfall(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Der Ausfall des db-servers selbst ist keine Lücke (alles kommt nach), der Stillstand darin schon."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _takt(hass, freezer, s, 2 * MIN)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await _takt(hass, freezer, s, 20 * MIN)
    vor = dt_util.utcnow()
    freezer.tick(45 * MIN)
    nach = dt_util.utcnow()
    hass.states.async_set("sensor.a", "2")
    await s._takt(nach)
    await _takt(hass, freezer, s, 10 * MIN)
    db.ausfall = False
    await _takt(hass, freezer, s, 8 * MIN)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]
    assert _luecken(lz) == [(vor, nach)]


async def test_ohne_aufzeichnung_keine_meldung(hass: HomeAssistant, db: FalscheDB, freezer, monkeypatch, caplog) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _takt(hass, freezer, s, MIN)
    monkeypatch.setattr(type(s), "passiv", property(lambda _s: True))
    n = len(lz)
    freezer.tick(60 * MIN)
    await s._takt(dt_util.utcnow())
    assert len(lz) == n and "stand von" not in caplog.text


@pytest.mark.parametrize("zurueck", [timedelta(minutes=20), timedelta(hours=2), timedelta(days=30)])
async def test_uhr_zurueckgestellt_liefert_gleich_weiter(hass: HomeAssistant, db: FalscheDB, freezer, zurueck, caplog) -> None:
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _takt(hass, freezer, s, MIN)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await _takt(hass, freezer, s, 3 * MIN)
    assert s._naechster_versuch is not None
    freezer.tick(-zurueck)                       # die Uhr ging vor und wird berichtigt
    db.ausfall = False
    hass.states.async_set("sensor.a", "2")
    await _takt(hass, freezer, s, 6 * MIN)       # höchstens die normale Wartezeit (5 min)
    assert [w for w, _t in db.werte("sensor.a")] == [1.0, 2.0]
    assert "zurückgestellt" in caplog.text


async def test_uhr_zurueckgestellt_versiegelt_weiter(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Während eines Ausfalls zurückgestellt: Werte müssen trotzdem jede Minute auf die Platte."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _takt(hass, freezer, s, MIN)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await _takt(hass, freezer, s, 2 * MIN)
    freezer.tick(-timedelta(hours=3))
    await s._takt(dt_util.utcnow())
    for i in range(3):
        hass.states.async_set("sensor.a", str(10 + i))
        await _takt(hass, freezer, s, MIN + timedelta(seconds=10))
        assert not s.puffer, "nach einer Minute auf der Platte"
    assert s.warteschlange.zeilen + sum(l.zeilen for l in s.nachliefern) == 4


async def test_startsperre_endet_trotz_verstellter_uhr(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    db.mit_fehler, db.version = True, 13
    entry = await _einrichten(hass, db, startsperre=120, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    await s._takt(dt_util.utcnow())
    assert s._in_startsperre()
    freezer.tick(-timedelta(hours=2))
    await _takt(hass, freezer, s, 2 * MIN + timedelta(seconds=10))
    assert not s._in_startsperre()


def test_alle_termine_wandern_mit() -> None:
    """Kommt im Schreiber ein neuer Termin dazu, muss er in _TERMINE stehen (oder hier als Zeitpunkt von Daten)."""
    import inspect
    import re

    from custom_components.lzs.schreiber import Schreiber
    from custom_components.lzs.schreiber_lieferung import _TERMINE

    felder = set(re.findall(r"self\.(_\w+): datetime \| None = None", inspect.getsource(Schreiber.__init__)))
    daten = {"_lebend_bis", "_geliefert_bis", "_takt_zuletzt"}   # gehören zu den Werten bzw. merken den letzten Takt
    assert felder - daten == set(_TERMINE)
    assert const.UHR_SPRUNG_S < 60


async def test_logbuch_wartet_nicht_auf_die_alte_uhrzeit(hass: HomeAssistant, freezer) -> None:
    from custom_components.lzs.logbuch import NEU_VERBINDEN_S, Logbuch
    from custom_components.lzs.db import Verbindungsdaten

    lb = Logbuch(hass, Verbindungsdaten("h", 5432, "d", "u", "p", "lzs"), "lzs_logbuch", "e", lambda: {})
    versuche = []

    async def verbinden():
        versuche.append(dt_util.utcnow())
        lb._naechster_versuch = dt_util.utcnow() + timedelta(seconds=NEU_VERBINDEN_S)

    lb._verbinden = verbinden
    lb._kandidaten["sensor.a"] = {"m": {}, "seit": dt_util.utcnow(), "notiz": None}
    await lb._takt()
    freezer.tick(-timedelta(hours=5))
    seit = dt_util.utcnow()
    await lb._takt()
    assert abs((lb._kandidaten["sensor.a"]["seit"] - seit).total_seconds()) < 1
    freezer.tick(timedelta(seconds=NEU_VERBINDEN_S + 5))
    await lb._takt()
    assert len(versuche) == 2
