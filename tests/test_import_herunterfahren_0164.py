"""0.1.64: Der Import behandelt das Herunterfahren früherer HA-Läufe wie der laufende Betrieb – kein Ausfall."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.lzs.logik import fehler_entitaet
from test_einlesen_ha import ImportDB, _basis, _import, _setze, auto_enable_custom_integrations, db  # noqa: F401
from test_integration import _einrichten
from test_profile_0129 import P

H = timedelta(hours=1)
S = timedelta(seconds=1)
M = timedelta(minutes=1)


async def _laeufe(hass, *laeufe) -> None:
    """HA-Läufe in den Recorder schreiben: (Start, "gestartet" oder None, "heruntergefahren" oder None)."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.db_schema import Events, EventTypes, RecorderRuns
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import select

    def eintragen() -> None:
        with session_scope(hass=hass) as s:
            typ = {}
            for name in ("homeassistant_started", "homeassistant_stop"):
                nr = s.execute(select(EventTypes.event_type_id).where(EventTypes.event_type == name)).scalar()
                if nr is None:
                    t = EventTypes(event_type=name)
                    s.add(t)
                    s.flush()
                    nr = t.event_type_id
                typ[name] = nr
            for start, gestartet, stopp in laeufe:
                s.add(RecorderRuns(start=start, end=stopp, created=start))
                for name, wann in (("homeassistant_started", gestartet), ("homeassistant_stop", stopp)):
                    if wann is not None:
                        s.add(Events(event_type_id=typ[name], time_fired_ts=wann.timestamp()))

    await get_instance(hass).async_add_executor_job(eintragen)


def _codes(db, eid):  # noqa: F811
    name = fehler_entitaet(eid)
    return [(t, n) for t, n, _x in db.zeilen(name)] if name in db.register else []


async def _lauf(hass, db, t0, ende, *eids, **opt) -> None:  # noqa: F811
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, fehler_entitaeten=True, startsperre=60, ungueltig_modus="null", **opt)
    await _import(hass, entry, zeitraum="von_bis", von=t0, bis=ende, filter="nur_auswahl", auswahl=list(eids))


@pytest.mark.parametrize("erster_lauf_vor", [2 * H, 60 * H])        # auch lange vor dem Zeitraum begonnen
async def test_herunterfahren_ist_kein_ausfall(recorder_mock, hass: HomeAssistant, db: ImportDB, erster_lauf_vor) -> None:  # noqa: F811
    t0 = _basis()
    stopp = t0 + 2 * H
    start = stopp + 30 * S
    await _laeufe(hass, (t0 - erster_lauf_vor, t0 - erster_lauf_vor + 20 * S, stopp), (start, start + 20 * S, None))
    _setze(hass, "sensor.a", "1", t0)
    _setze(hass, "sensor.a", "unavailable", stopp + 3 * S)
    _setze(hass, "sensor.a", "2", start + 25 * S)
    # bleibt nach dem Start weg: Ausfall ab dem Ende der Startsperre
    _setze(hass, "sensor.b", "1", t0)
    _setze(hass, "sensor.b", "unavailable", stopp + 3 * S)
    _setze(hass, "sensor.b", "2", start + H)
    # fiel schon vorher aus: Der Ausfall läuft durch
    _setze(hass, "sensor.c", "1", t0)
    _setze(hass, "sensor.c", "unavailable", stopp - 10 * M)
    _setze(hass, "sensor.c", "unknown", stopp + 3 * S)
    _setze(hass, "sensor.c", "2", start + 25 * S)
    await _lauf(hass, db, t0, t0 + 5 * H, "sensor.a", "sensor.b", "sensor.c")
    assert _codes(db, "sensor.a") == []
    assert [(t, n) for t, n, _x in db.zeilen("sensor.a") if t < t0 + 5 * H] == [(t0, 1.0), (start + 25 * S, 2.0)]
    assert _codes(db, "sensor.b") == [(start + 80 * S, 2.0), (start + H, 0.0)]
    assert _codes(db, "sensor.c") == [(stopp - 10 * M, 2.0), (start + 25 * S, 0.0)]


async def test_nach_einem_absturz_zaehlt_der_ausfall_davor(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:  # noqa: F811
    """Der mittlere Lauf endete mit einem Absturz. Das Herunterfahren des ersten Laufs gilt nicht für ihn."""
    t0 = _basis()
    a, b, c = t0 - 30 * H, t0 - 26 * H, t0 + 3 * H
    await _laeufe(hass, (a, a + 20 * S, b - 30 * S), (b, b + 20 * S, None), (c, c + 20 * S, None))
    _setze(hass, "sensor.a", "1", t0)
    _setze(hass, "sensor.a", "unavailable", t0 + H)
    _setze(hass, "sensor.a", "2", t0 + 2 * H)
    await _lauf(hass, db, t0, t0 + 5 * H, "sensor.a")
    assert _codes(db, "sensor.a") == [(t0 + H, 2.0), (t0 + 2 * H, 0.0)]


async def test_zwei_neustarts_kurz_nacheinander(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:  # noqa: F811
    """Beim ersten Start noch nicht verbunden, dann gleich noch einmal neu gestartet."""
    t0 = _basis()
    s1, e1 = t0 + 2 * H, t0 + 2 * H + 55 * S                # heruntergefahren, bevor die Startsperre vorbei war
    s2 = e1 + 40 * S
    await _laeufe(hass, (t0 - H, t0 - H + 20 * S, s1 - 30 * S), (s1, s1 + 20 * S, e1), (s2, s2 + 20 * S, None))
    _setze(hass, "sensor.a", "1", t0)
    _setze(hass, "sensor.a", "unavailable", s1 + 2 * S)
    _setze(hass, "sensor.a", "2", s2 + 30 * S)
    await _lauf(hass, db, t0, t0 + 5 * H, "sensor.a")
    assert _codes(db, "sensor.a") == []
    assert [n for t, n, _x in db.zeilen("sensor.a") if t < t0 + 5 * H] == [1.0, 2.0]


async def test_zeitraum_endet_im_neustart(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:  # noqa: F811
    t0 = _basis()
    stopp = t0 + 2 * H
    start = stopp + 40 * S
    await _laeufe(hass, (t0 - H, t0 - H + 20 * S, stopp), (start, start + 20 * S, None))
    _setze(hass, "sensor.a", "1", t0)
    _setze(hass, "sensor.a", "unavailable", stopp + 3 * S)
    _setze(hass, "sensor.a", "2", start + 25 * S)
    await _lauf(hass, db, t0, stopp + 10 * S, "sensor.a")
    assert _codes(db, "sensor.a") == []


@pytest.mark.parametrize("was", ["entitaet", "fehler"])
async def test_fenster_endet_im_neustart(recorder_mock, hass: HomeAssistant, db: ImportDB, was) -> None:  # noqa: F811
    """Das Sperrfenster endet, während HA neu startet: Der Neustart ist trotzdem kein Ausfall (Zufallstest, Saat 23)."""
    t0 = _basis()
    ende = t0 + 2 * H                                   # Ende des Fensters, 15 s nach dem Herunterfahren
    stopp, start = ende - 15 * S, ende + 15 * S
    await _laeufe(hass, (t0 - H, t0 - H + 20 * S, stopp), (start, start + 20 * S, None))
    for e in ("sensor.a", "sensor.b", "sensor.c"):
        _setze(hass, e, "1", t0)
    _setze(hass, "sensor.a", "unavailable", stopp + 3 * S)
    _setze(hass, "sensor.a", "2", start + 25 * S)
    _setze(hass, "sensor.b", "unavailable", stopp + 3 * S)      # kommt erst eine Stunde später wieder
    _setze(hass, "sensor.b", "2", start + H)
    _setze(hass, "sensor.c", "unavailable", t0 + H)             # fiel schon im Fenster aus
    _setze(hass, "sensor.c", "2", start + H)
    fenster = {"typ": "fenster", **{k: {"bezug": "uhr", "zeit": f"{dt_util.as_local(z):%H:%M}"}
                                    for k, z in (("beginn", t0 - H), ("ende", ende))}}
    await _lauf(hass, db, t0, t0 + 5 * H, "sensor.a", "sensor.b", "sensor.c",
                profile=[P(was=was, wann=fenster, ziele=["sensor.*"])])
    assert _codes(db, "sensor.a") == []
    assert _codes(db, "sensor.b") == _codes(db, "sensor.c") == [(start + 80 * S, 2.0), (start + H, 0.0)]


async def test_fenster_beginnt_im_neustart(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:  # noqa: F811
    """Fehlt der Sensor danach noch, zählt sein Ausfall ab dem Ende des Fensters. Vorher fehlte er ganz."""
    t0 = _basis()
    beginn, ende = t0 + 2 * H, t0 + 3 * H
    stopp, start = beginn - 15 * S, beginn + 15 * S
    await _laeufe(hass, (t0 - H, t0 - H + 20 * S, stopp), (start, start + 20 * S, None))
    _setze(hass, "sensor.a", "1", t0)
    _setze(hass, "sensor.a", "unavailable", stopp + 3 * S)
    _setze(hass, "sensor.a", "2", t0 + 4 * H)
    fenster = {"typ": "fenster", **{k: {"bezug": "uhr", "zeit": f"{dt_util.as_local(z):%H:%M}"}
                                    for k, z in (("beginn", beginn), ("ende", ende))}}
    await _lauf(hass, db, t0, t0 + 5 * H, "sensor.a", profile=[P(was="entitaet", wann=fenster, ziele=["sensor.*"])])
    assert _codes(db, "sensor.a") == [(ende, 2.0), (t0 + 4 * H, 0.0)]
    assert [(t, n) for t, n, _x in db.zeilen("sensor.a") if t < t0 + 5 * H] == [(t0, 1.0), (ende, None), (t0 + 4 * H, 2.0)]
