"""0.1.63: HA startet neu, während der db-server weg ist. Alle Werte kommen später an – aber werte() zeigte die ganze Zeit vom
Beginn des Ausfalls bis zum Neustart als Lücke: Dass HA lief und nichts verpasst hat, wusste nur der alte Lauf. Jetzt belegen es die
Pakete auf der Platte. Dass werte() dann stimmt, prüft tests_extern/e2e/test_e2e_neustart_im_ausfall.py mit echter Datenbank.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import LUECKE_ABSTAND_S
from custom_components.lzs.schreiber import Zeile

from test_integration import FalscheDB, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_lebenszeichen_0135 import _mit_lebenszeichen
from test_warteschlange_0131 import _dateien

MIN, SEK = timedelta(minutes=1), timedelta(seconds=1)


@pytest.fixture(autouse=True)
def _uhr(freezer):
    freezer.move_to(datetime(2026, 12, 25, 3, 0, tzinfo=dt_util.UTC))


async def _minuten(hass, entry, freezer, n: int, wichtig: bool = False, still: range = range(0)) -> None:
    """n Minuten vergehen, jede mit Werten und einem Takt alle 5 s."""
    s = entry.runtime_data.schreiber
    for m in range(n):
        for k in range(12):
            freezer.tick(timedelta(seconds=5))
            if m not in still:
                jetzt = dt_util.utcnow()
                s.puffer.append(Zeile(jetzt, "sensor.zaehler" if wichtig else "sensor.leistung", float(m * 12 + k), None, None, None,
                                      "letzter" if wichtig else "mittel", "W", wichtig))
            s._naechster_versuch = None
            await _liefern(hass, entry)


async def _neustart(hass, entry, db, absturz: bool = False) -> None:
    if absturz:
        s = entry.runtime_data.schreiber
        with patch.object(s, "_letzter_versuch"):              # HA ist weg, bevor es noch etwas tun konnte
            assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        assert await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


def _luecken(lz: list, von: datetime, bis: datetime) -> list[tuple[datetime, datetime]]:
    """Wie _luecken in SQL 018: mehr als fünf Minuten ohne Lebenszeichen."""
    aus, ende = [], von
    for a, b in sorted(lz):
        if a > ende + timedelta(seconds=LUECKE_ABSTAND_S):
            aus.append((ende, a))
        ende = max(ende, b)
    if bis > ende + timedelta(seconds=LUECKE_ABSTAND_S):
        aus.append((ende, bis))
    return aus


@pytest.mark.parametrize("absturz", [False, True])
@pytest.mark.parametrize("db_zuerst", [False, True])
async def test_kurzer_neustart_im_ausfall_ist_keine_luecke(hass: HomeAssistant, db: FalscheDB, freezer, absturz, db_zuerst) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    beginn = dt_util.utcnow()
    await _minuten(hass, entry, freezer, 3)
    db.ausfall = True
    await _minuten(hass, entry, freezer, 40)
    assert len(_dateien(entry.runtime_data.schreiber)) >= 38
    if db_zuerst:                                       # der db-server ist wieder da, bevor HA neu startet
        db.ausfall = False
    await _neustart(hass, entry, db, absturz)
    freezer.tick(MIN)
    await _minuten(hass, entry, freezer, 3)
    db.ausfall = False
    await _minuten(hass, entry, freezer, 5)
    s = entry.runtime_data.schreiber
    assert s.puffer_laenge == 0 and s._lebend_frueher == [] and _dateien(s) == []
    assert _luecken(lz, beginn, dt_util.utcnow()) == []
    n = 3 * 12 + 40 * 12 + 3 * 12 + 5 * 12
    assert n - (13 if absturz else 0) <= len(db.werte("sensor.leistung")) <= n        # Absturz: höchstens die letzte Minute


async def test_war_ha_laenger_aus_bleibt_genau_das_die_luecke(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    beginn = dt_util.utcnow()
    db.ausfall = True
    await _minuten(hass, entry, freezer, 20)
    aus = dt_util.utcnow()
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(30 * MIN)
    an = dt_util.utcnow()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _minuten(hass, entry, freezer, 20)
    db.ausfall = False
    await _minuten(hass, entry, freezer, 2)
    (von, bis), = _luecken(lz, beginn, dt_util.utcnow())
    assert abs((von - aus).total_seconds()) <= 61 and abs((bis - an).total_seconds()) <= 61


async def test_was_nicht_belegt_ist_bleibt_luecke(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Absturz: Zehn Minuten ohne eine einzige Meldung (HA stand still) und gekürzte Pakete (nur noch Zählerstände)."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    beginn = dt_util.utcnow()
    db.ausfall = True
    await _minuten(hass, entry, freezer, 10)
    a1 = dt_util.utcnow()
    await _minuten(hass, entry, freezer, 10, still=range(10))
    a2 = dt_util.utcnow()
    await _minuten(hass, entry, freezer, 10)
    a3 = dt_util.utcnow()
    await _minuten(hass, entry, freezer, 15, wichtig=True)
    a4 = dt_util.utcnow()
    await _minuten(hass, entry, freezer, 5)
    await _neustart(hass, entry, db, absturz=True)
    db.ausfall = False
    await _minuten(hass, entry, freezer, 3)
    l1, l2 = _luecken(lz, beginn, dt_util.utcnow())
    assert all(abs((x - y).total_seconds()) <= 61 for x, y in zip((*l1, *l2), (a1, a2, a3, a4)))


async def test_verworfenes_wird_gestrichen_auch_auf_der_platte(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    """Der Ausfall dauert nach dem Neustart an, die Warteschlange läuft über, dann stürzt HA ab."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    db.ausfall = True
    await _minuten(hass, entry, freezer, 30)
    await _neustart(hass, entry, db)
    s = entry.runtime_data.schreiber
    (von, bis), = s._lebend_frueher
    s._verwerfen([Zeile(von + k * MIN, "sensor.leistung", 1.0, None, None, None, "mittel", "W", False) for k in (5, 10, 15)])
    s._verworfen_stand = {}
    soll = [(von, von + 5 * MIN), (von + 15 * MIN, bis)]
    assert s._lebend_frueher == soll
    await s._sichern(mit_puffer=False)
    ablage = hass_storage[f"lzs_{entry.entry_id}_quarantaene"]["data"]["lebend"]
    assert [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in ablage] == soll
    db.ausfall = False
    await _minuten(hass, entry, freezer, 1)
    assert s._lebend_frueher == [] and all(x in lz for x in soll)
    assert not any(a < von + 15 * MIN and b > von + 5 * MIN for a, b in lz)
    assert "lebend" not in hass_storage[f"lzs_{entry.entry_id}_quarantaene"]["data"], "ein Absturz jetzt meldet sie nicht noch einmal"


@pytest.mark.parametrize("fehler", [ConnectionError("weg"), ValueError("nimmt der db-server nie")])
async def test_erst_die_fruehere_zeit_dann_das_neue_lebenszeichen(hass: HomeAssistant, db: FalscheDB, freezer, fehler) -> None:
    """Sonst stünde kurz eine Lücke da, und der nächtliche Job auf dem db-server hält Lücken für immer fest."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    db.ausfall = True
    await _minuten(hass, entry, freezer, 30)
    await _neustart(hass, entry, db)
    s = entry.runtime_data.schreiber
    (von, bis), = s._lebend_frueher
    gut, n, vorher = db.lebenszeichen, 0, len(lz)

    async def scheitert_dreimal(a, b):
        nonlocal n
        n += a < bis                                     # nur die frühere Zeit scheitert, das neue Lebenszeichen ginge
        if a < bis and n <= 3:
            raise fehler
        await gut(a, b)

    db.lebenszeichen = scheitert_dreimal
    db.ausfall = False
    await _minuten(hass, entry, freezer, 2)
    neu = lz[vorher:]
    assert s._lebend_frueher == [] and neu[-1][1] > bis
    if isinstance(fehler, ConnectionError):
        assert neu[0] == (von, bis) and all(a >= bis for a, _b in neu[1:]) and len(neu) >= 2
    else:
        assert all(a >= bis for a, _b in neu), "ein nie angenommener Eintrag hält nicht alle späteren auf"


async def test_gerettete_zeilen_belegen_nichts_nach_dem_beenden(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Der Rest beim Beenden wird erst vom nächsten Start versiegelt. Er belegt nur seine eigene Zeit, nicht die bis dahin."""
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    db.ausfall = True
    await _minuten(hass, entry, freezer, 2)
    ende = dt_util.utcnow()
    assert await hass.config_entries.async_unload(entry.entry_id)
    for _ in range(2):                                   # zweimal starten: beim zweiten liegt der Rest als Paket auf der Platte
        freezer.tick(60 * MIN)
        with patch("custom_components.lzs.Datenbank", return_value=db):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        assert all(bis <= ende + MIN for _von, bis in s._lebend_frueher)
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert s._lebend_frueher


async def test_uhr_ging_vor_genau_was_aufgezeichnet_wurde(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """0.1.65: auch was jetzt in der Zukunft liegt. Ging die Uhr nur nach diesem Start nach, fehlte sonst die ganze Zeit des Ausfalls."""
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    beginn = dt_util.utcnow()
    db.ausfall = True
    await _minuten(hass, entry, freezer, 10)
    vor = dt_util.utcnow()
    freezer.tick(120 * MIN)                               # Uhr springt vor, HA läuft weiter, wird beendet, Uhr wird berichtigt
    await _minuten(hass, entry, freezer, 10)
    ende = dt_util.utcnow()
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(-110 * MIN)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    (a, b), (c, d) = entry.runtime_data.schreiber._lebend_frueher
    ms = timedelta(milliseconds=1)
    assert (a, b, c, d) == (beginn, vor + ms, vor + 120 * MIN + 5 * SEK, ende), "je bis zum letzten Wert und ab dem ersten"


async def test_andere_datenbank_bekommt_keine_alten_zeiten(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    with patch("custom_components.lzs.schreiber.Schreiber._ziel", "alt:5432/a/lzs"):
        db.ausfall = True
        await _minuten(hass, entry, freezer, 10)
        assert await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.lzs.schreiber.Schreiber._ziel", "neu:5432/b/lzs"), patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.schreiber._lebend_frueher == []


async def test_gesicherte_zeiten_werden_geprueft(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    await _minuten(hass, entry, freezer, 10)
    s._verworfen_zeiten = [(dt_util.utcnow() - 7 * MIN, dt_util.utcnow() - 4 * MIN)]
    assert await hass.config_entries.async_unload(entry.entry_id)
    ablage = hass_storage[f"lzs_{entry.entry_id}_quarantaene"]["data"]
    a, b = ablage["lebend"]
    assert datetime.fromisoformat(b[0]) - datetime.fromisoformat(a[1]) == 3 * MIN
    ablage["lebend"] = [a, ["x", "y"], [a[1], a[0]], [a[0][:19], a[1][:19]], 7, None, a + b]
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert s._lebend_frueher and s._lebend_frueher[0][0] == datetime.fromisoformat(a[0])


async def test_im_normalen_betrieb_steht_nichts_davon_in_der_sicherung(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    await _minuten(hass, entry, freezer, 5)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "lebend" not in hass_storage[f"lzs_{entry.entry_id}_quarantaene"]["data"]


async def test_ohne_aufzeichnung_keine_meldung(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    db.ausfall = True
    await _minuten(hass, entry, freezer, 5)
    await _neustart(hass, entry, db)
    s = entry.runtime_data.schreiber
    n = len(lz)
    with patch.object(type(s), "passiv", True):
        await s._fruehere_zeiten_melden()
    db.ausfall = False
    assert len(lz) == n and s._lebend_frueher
