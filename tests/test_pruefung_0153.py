"""0.1.53: Befunde F01–F07 einer Fremdprüfung von 0.1.52 (19.12.2026), jeder hier nachgestellt.

Gegenprobe: Jede Korrektur einzeln zurücknehmen – der zugehörige Test schlägt fehl (siehe Prüfbericht 0.1.53).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import ART_LETZTER, DOMAIN
from custom_components.lzs.einlesen import ZAEHLER
from custom_components.lzs.einlesen_logik import schluessel, schon_da
from custom_components.lzs.logik import fehler_entitaet
from custom_components.lzs.schreiber import Zeile
from test_einlesen_ha import H, ImportDB, _basis, _import, _setze
from test_integration import _einrichten, _liefern
from test_profile_0129 import P

S = timedelta(seconds=1)


@pytest.fixture
def db():
    return ImportDB()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield


def _zeile(eid: str, zeit, wert: float) -> Zeile:
    return Zeile(zeit=zeit, entity_id=eid, wert_num=wert, wert_text=None, attr_hash=None, attr_json=None,
                 art=ART_LETZTER, einheit=None)


def _plan(ein) -> None:
    ein.plan = {"id": "probe", "zaehler": dict.fromkeys(ZAEHLER, 0), "hinweise": []}


# ------------------------------------------------------------------ F01 / F06

async def test_f01_zwei_datenfehler_in_grosser_lieferung(hass: HomeAssistant, db: ImportDB) -> None:
    """5.000 Zeilen, zwei davon lehnt die DB ab (Position 0 und 2500). Vorher reichte das Aufruflimit (32)
    nicht, um beide einzukreisen: 2.501 Zeilen galten als Datenfehler, 2.499 gültige fehlten."""
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    _plan(ein)
    t0 = _basis()
    zeilen = [_zeile("sensor.gross", t0 + i * S, 10_000.0 + i) for i in range(5000)]
    db.fehler_werte = {10_000.0, 12_500.0}
    vorher = db.liefer_aufrufe
    await ein._roh_liefern(zeilen, ["sensor.gross"], t0)
    z = ein.plan["zaehler"]
    assert len(db.zeilen("sensor.gross")) == 4998
    assert (z["roh_zeilen"], z["verworfen_datenfehler"]) == (4998, 2)
    assert db.liefer_aufrufe - vorher < 100
    assert not [h for h in ein.plan["hinweise"] if "ungeprüft" in h]


async def test_f01_alles_abgelehnt_bleibt_begrenzt(hass: HomeAssistant, db: ImportDB) -> None:
    """Lehnt die DB alles ab, zerfällt die Lieferung nicht in 5.000 Einzelaufrufe: Nach dem Limit ist Schluss,
    und der Stand sagt, dass der Rest ungeprüft ist (kein stilles „Datenfehler“)."""
    from custom_components.lzs.const import IMPORT_HALBIEREN_MAX_AUFRUFE

    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    _plan(ein)
    t0 = _basis()
    zeilen = [_zeile("sensor.kaputt", t0 + i * S, 20_000.0 + i) for i in range(5000)]
    db.fehler_werte = {20_000.0 + i for i in range(5000)}
    vorher = db.liefer_aufrufe
    await ein._roh_liefern(zeilen, ["sensor.kaputt"], t0)
    z = ein.plan["zaehler"]
    assert db.liefer_aufrufe - vorher <= IMPORT_HALBIEREN_MAX_AUFRUFE
    assert z["verworfen_datenfehler"] == 5000 and z["roh_zeilen"] == 0
    assert len([h for h in ein.plan["hinweise"] if "ungeprüft" in h]) == 1


async def test_f06_zaehler_nach_tatsaechlicher_art(hass: HomeAssistant, db: ImportDB) -> None:
    """90 Messwerte und 10 Zeilen einer Fehler-Entität, 5 der Fehlerzeilen lehnt die DB ab.
    Vorher: 85 Messwerte / 10 Fehlerzeilen gezählt; richtig: 90 / 5."""
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    ein = entry.runtime_data.einleser
    _plan(ein)
    t0 = _basis()
    fe = fehler_entitaet("sensor.m")
    zeilen = [_zeile("sensor.m", t0 + i * S, float(i)) for i in range(90)]
    zeilen += [_zeile(fe, t0 + (100 + i) * S, 777.0 + i if i < 5 else 2.0) for i in range(10)]
    db.fehler_werte = {777.0 + i for i in range(5)}
    await ein._roh_liefern(zeilen, ["sensor.m"], t0)
    z = ein.plan["zaehler"]
    assert (z["roh_zeilen"], z["fehler_zeilen"], z["verworfen_datenfehler"]) == (90, 5, 5)


# ------------------------------------------------------------------ F02

async def test_f02_zwei_starts_gleichzeitig(hass: HomeAssistant, db: ImportDB) -> None:
    """Zwei Start-Aufrufe zur selben Zeit: genau einer läuft an, der andere wird abgelehnt. Vorher kamen
    beide durch, der zweite ersetzte den Plan des ersten und es liefen zwei Läufe über denselben Plan."""
    t0 = _basis()
    for i in range(4):
        _setze(hass, "sensor.p", str(i), t0 + i * 10 * timedelta(minutes=1))
        _setze(hass, "sensor.q", str(i), t0 + i * 10 * timedelta(minutes=1))
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    gestartet = []
    echt = ein._starten_task

    def _zaehlen():
        gestartet.append(ein.plan["id"])
        echt()

    ein._starten_task = _zaehlen

    def aufruf(eid):
        return hass.services.async_call(
            DOMAIN, "import_starten", {"zeitraum": "seit", "von": t0 - H, "filter": "nur_auswahl", "auswahl": [eid]},
            blocking=True, return_response=True)

    r = await asyncio.gather(aufruf("sensor.p"), aufruf("sensor.q"), return_exceptions=True)
    gut = [x for x in r if not isinstance(x, Exception)]
    abgelehnt = [x for x in r if isinstance(x, HomeAssistantError)]
    assert len(gut) == 1 and len(abgelehnt) == 1, r
    assert "läuft schon" in str(abgelehnt[0])
    assert gestartet == [gut[0]["id"]]
    await ein._task
    assert ein.plan["id"] == gut[0]["id"] and ein.stand["zustand"] == "fertig"
    # danach geht ein neuer Start wieder
    await _import(hass, entry, zeitraum="seit", von=t0 - H, filter="nur_auswahl", auswahl=["sensor.q"])
    assert ein.stand["zustand"] == "fertig"


# ------------------------------------------------------------------ F03

async def test_f03_ausfallbeginn_vor_dem_fenster_nicht_doppelt(hass: HomeAssistant, db: ImportDB) -> None:
    """Ausfall beginnt 30 s vor einer Fenstergrenze, endet 45 s danach, Mindestdauer 60 s: Der Beginn wird
    erst im zweiten Fenster nachgetragen, mit seinem Zeitpunkt aus dem ersten. Der Abgleich sah nur ins
    zweite Fenster – ein zweiter Import schrieb den Beginn noch einmal."""
    t0 = _basis(stunden_zurueck=10)
    grenze = t0 + 2 * H                     # Rohzone: Fenster von 2 Stunden ab „von“
    _setze(hass, "sensor.a", "1", t0)       # ältester Zustand im Recorder: dort beginnt das erste Fenster
    _setze(hass, "sensor.a", "unavailable", grenze - 30 * S)
    _setze(hass, "sensor.a", "2", grenze + 45 * S)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, fehler_entitaeten=True,
                              profile=[P(id="kurz", name="Kurz", mindestdauer=60, ziele=["sensor.a"])])
    fe = fehler_entitaet("sensor.a")
    for _lauf in range(2):
        await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 4 * H, filter="nur_auswahl",
                      auswahl=["sensor.a"])
        f = [(t, n) for t, n, _x in db.zeilen(fe) if t < t0 + 4 * H]
        assert f == [(grenze - 30 * S, 2.0), (grenze + 45 * S, 0.0)], (_lauf, f)


# ------------------------------------------------------------------ F04

@pytest.mark.parametrize(("vorbei", "erwartet"), [(False, []), (True, [2.0, 0.0])])
async def test_f04_mindestdauer_erreicht_vor_dem_takt(hass: HomeAssistant, db: ImportDB, vorbei, erwartet) -> None:
    """Der Takt (alle 5 s) schreibt wartende Ausfälle. Kam der Sensor nach Ablauf der Mindestdauer, aber vor
    dem nächsten Takt zurück, fiel der Ausfall als „zu kurz“ weg. Jetzt wird er mit seinem Beginn geschrieben
    und geschlossen; wirklich kürzere fallen weiter weg."""
    db.mit_fehler = True
    entry = await _einrichten(hass, db, fehler_entitaeten=True,
                              profile=[P(id="kurz", name="Kurz", mindestdauer=10, ziele=["sensor.a"])])
    s = entry.runtime_data.schreiber
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    beginn = s._fehler_wartet["sensor.a"][1]
    if vorbei:
        s._fehler_wartet["sensor.a"][2] = dt_util.utcnow() - S    # Mindestdauer ist abgelaufen, kein Takt lief
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    assert "sensor.a" not in s._fehler_wartet
    await _liefern(hass, entry)
    fe = fehler_entitaet("sensor.a")
    f = db.zeilen(fe) if fe in db.register else []
    assert [n for _t, n, _x in f] == erwartet
    assert s.stats["fehler_kurz_verworfen"] == (0 if vorbei else 1)
    if vorbei:
        assert f[0][0] == beginn and s.stats["fehler_verzoegert"] == 1


async def test_f04_in_der_pause_faellt_er_weiter_weg(hass: HomeAssistant, db: ImportDB) -> None:
    """Abgrenzung: Endet der Ausfall, während die Entität nicht geschrieben wird (hier „Nie senden“), wird
    nichts nachgetragen – auch wenn die Mindestdauer inzwischen erreicht ist (wie seit 0.1.47)."""
    from custom_components.lzs.const import DEFAULT_OPTIONS

    db.mit_fehler = True
    entry = await _einrichten(hass, db, fehler_entitaeten=True,
                              profile=[P(id="kurz", name="Kurz", mindestdauer=10, ziele=["sensor.a"])])
    s = entry.runtime_data.schreiber
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    s._fehler_wartet["sensor.a"][2] = dt_util.utcnow() - S
    s.optionen_setzen({**DEFAULT_OPTIONS, **entry.options, "nie_senden": ["sensor.a"]})
    hass.states.async_set("sensor.a", "3")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    fe = fehler_entitaet("sensor.a")
    assert fe not in db.register or db.zeilen(fe) == []


# ------------------------------------------------------------------ F05

async def test_f05_vorgeschichte_ueberlebt_zweites_beenden(hass: HomeAssistant, db: ImportDB) -> None:
    """Nach dem Laden steht die Vorgeschichte nur im Plan, bis der Lauf sie übernimmt (er wartet davor auf HA
    und den Recorder). Wurde in dieser Zeit noch einmal beendet, schrieb die Sicherung eine leere."""
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    strom = {"sensor.a": ["5", True, None, 2, [2, "2026-12-19T10:00:00+00:00", 60], False, None, None, None]}
    ein.plan = {"id": "probe", "zustand": "laeuft", "zaehler": dict.fromkeys(ZAEHLER, 0),
                "stand": {"zone": 0, "teil": 1, "ab": None, "gruppe": 2, "strom": strom}}
    ein._strom = {}                                   # wie nach fortsetzen(), der Lauf hat noch nicht begonnen
    snap = ein._schnappschuss()
    assert snap["stand"]["strom"] == strom and snap["stand"]["gruppe"] == 2
    snap["stand"]["strom"]["sensor.a"][0] = "x"       # eigenständige Kopie
    assert ein.plan["stand"]["strom"]["sensor.a"][0] == "5"
    # hat der Lauf sie übernommen (er nimmt sie aus dem Plan), gilt wieder der Arbeitsstand
    from custom_components.lzs.einlesen import _strom_aus, _strom_json
    ein._strom = {e: _strom_aus(v) for e, v in ein.plan["stand"].pop("strom").items()}
    ein._strom["sensor.a"].zustand = "6"
    assert ein._schnappschuss()["stand"]["strom"]["sensor.a"] == _strom_json(ein._strom["sensor.a"])
    ein.plan = None


# ------------------------------------------------------------------ F07

@pytest.mark.parametrize(("abstand_us", "treffer"), [(0, True), (999, True), (1000, True), (1001, False),
                                                    (1999, False), (-1000, True), (-1001, False)])
def test_f07_toleranz_genau_eine_millisekunde(abstand_us: int, treffer: bool) -> None:
    """Vorher verglich der Abgleich nur Millisekunden-Fächer und ihre Nachbarn: 1.000.000 und 1.001.999 µs
    galten als derselbe Zeitpunkt (1,999 ms Abstand). Jetzt zählt der tatsächliche Abstand, höchstens 1 ms."""
    da = 1_000_000
    vorhanden: dict = {}
    vorhanden.setdefault(schluessel(da), []).append(da)
    assert schon_da(da + abstand_us, vorhanden) is treffer
