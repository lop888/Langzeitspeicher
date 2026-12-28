"""Export: Stundenmittel aus den Rohdaten, wie HA sie rechnet.

Befund aus dem Import-Test auf der Test-HA (22.12.2026): Kommt ein Sensor nach einem Ausfall mitten in der Stunde
wieder, führte das Stundenmittel aus lzs den alten Wert durch den Ausfall weiter. Gewächshaus 04:00: 6,20 statt 6,12 °C.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder import get_instance
from homeassistant.components.sensor import recorder as sensor_recorder
from homeassistant.core import HomeAssistant, State
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.lzs import ausgeben_logik as lg
from test_ausgeben_gegen_ha import _ha_rechnet, _loeschen, _zeitmittel
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    W,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_lesen,
    _start,
    auto_enable_custom_integrations,
    db,
)
from test_einlesen_ha import _setze

H = timedelta(hours=1)
M = timedelta(minutes=1)
T = datetime(2026, 12, 22, 2, tzinfo=UTC)


def _lauf(punkte, von, bis):
    lauf = lg.RohLauf()
    return lauf.stunden([(t, w, None, "wert" if w is not None else "ausfall") for t, w in punkte], von, bis), lauf.mittel


def _z(uhr: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-22T{uhr}+01:00").astimezone(UTC)


GEWAECHSHAUS = [
    (_z("03:00:00"), 6.51), (_z("03:19:35.510185"), None), (_z("04:13:20.082784"), 6.14),
    (_z("04:13:59.636756"), 6.16), (_z("04:31:53.353793"), 6.1), (_z("04:46:49.316413"), 6.07),
    (_z("05:01:44.813433"), 5.98), (_z("05:16:40.441997"), 5.89), (_z("05:24:49.684430"), 5.8),
    (_z("05:39:45.233431"), 5.64), (_z("05:54:40.700769"), 5.47),
]


def test_gewaechshaus_wie_in_ha() -> None:
    """Die echten Werte der Nacht: HA schrieb für 04:00 das Mittel 6,118 (6,07 bis 6,16), der Export 6,203."""
    mm, mittel = _lauf(GEWAECHSHAUS, _z("03:00"), _z("06:00"))
    h = _z("04:00")
    assert mm[h] == (6.07, 6.16)
    assert mittel[h] == pytest.approx(6.118, abs=5e-4)
    p = lg.plan_mittel([lg.Stunde(h, 6.202866281925, "wert")], {}, "fehlende", mm, mittel)
    assert p.zeilen == [{"start": h, "mean": mittel[h], "min": 6.07, "max": 6.16}]


def test_ohne_ausfall_wie_das_zeitgewichtete_mittel() -> None:
    """Ohne Ausfall ist das Mittel der zwölf Abschnitte genau das zeitgewichtete Mittel der Stunde."""
    zufall = random.Random(3)
    punkte = sorted((T + zufall.uniform(-1, 6) * H, zufall.uniform(-20, 40)) for _ in range(80))
    punkte.insert(0, (T - H, 1.0))
    _mm, mittel = _lauf(punkte, T - H, T + 6 * H)
    assert len(mittel) >= 6
    for h, w in mittel.items():
        assert w == pytest.approx(_zeitmittel(punkte, h, h + H), rel=1e-12, abs=1e-12)


def _ha_mittel(punkte, h):
    """Stundenmittel mit HAs eigenen Funktionen: je 5 Minuten Startzustand und Änderungen, dann das Mittel daraus."""
    aus = []
    for n in range(12):
        a, b = h + n * 5 * M, h + (n + 1) * 5 * M
        davor = [p for p in punkte if p[0] < a]
        verlauf = ([davor[-1]] if davor else []) + [p for p in punkte if a <= p[0] < b]
        zustaende = [State("sensor.p", "unavailable" if w is None else str(w), {}, last_changed=z, last_updated=z)
                     for z, w in verlauf]
        zahlen = sensor_recorder._entity_history_to_float_and_state(zustaende)
        if zahlen:
            aus.append(sensor_recorder._time_weighted_arithmetic_mean(zahlen, a, b))
    return sum(aus) / len(aus) if aus else None


@pytest.mark.parametrize("saat", range(12))
def test_zufall_gegen_die_rechnung_von_ha(saat: int) -> None:
    zufall = random.Random(saat)
    n = zufall.choice([15, 40, 200, 900])
    punkte = sorted(((T + zufall.uniform(-1, 8) * H, zufall.choice([None, round(zufall.uniform(-5, 50), 2),
                                                                   round(zufall.uniform(-5, 50), 2)]))
                     for _ in range(n)), key=lambda p: p[0])
    punkte.insert(0, (T - H, 7.0))
    mm, mittel = _lauf(punkte, T - H, T + 8 * H)
    assert set(mm) == set(mittel)
    geprueft = 0
    for i in range(8):
        h = T + i * H
        if not any(h <= z < h + H and w is not None for z, w in punkte):
            assert h not in mittel
            continue
        assert mittel[h] == pytest.approx(_ha_mittel(punkte, h), rel=1e-12, abs=1e-9), h
        assert mm[h][0] <= mittel[h] <= mm[h][1]
        geprueft += 1
    assert geprueft >= 3


def test_ueber_fenstergrenzen_wie_in_einem_stueck() -> None:
    zufall = random.Random(5)
    punkte = sorted(((T + zufall.uniform(0, 40) * H, zufall.choice([None, *range(20)])) for _ in range(400)),
                    key=lambda p: p[0])
    _mm, ganz = _lauf(punkte, T, T + 40 * H)
    lauf = lg.RohLauf()
    for a in range(0, 40, 7):
        von, bis = T + a * H, T + min(a + 7, 40) * H
        lauf.stunden([(z, w, None, "x") for z, w in punkte if von <= z < bis], von, bis)
    assert lauf.mittel == ganz and len(ganz) > 25


def test_ohne_mittel_aus_rohdaten_bleibt_das_aus_lzs() -> None:
    p = lg.plan_mittel([lg.Stunde(T, 5.0, "wert"), lg.Stunde(T + H, 6.0, "unveraendert")], {}, "fehlende", {},
                       {T + H: 99.0})
    assert [z["mean"] for z in p.zeilen] == [5.0, 6.0], "eine Stunde ohne neuen Wert behält ihren Wert"


# ------------------------------------------------------------------ mit HA

@pytest.mark.parametrize("saat", range(1, 13))
async def test_export_mit_ausfaellen_stellt_ha_statistik_wieder_her(
        recorder_mock, hass: HomeAssistant, db: ExportDB, saat: int) -> None:
    """HA rechnet selbst (echter Recorder), mit Ausfällen mitten in der Stunde; der Export muss dasselbe schreiben."""
    zufall = random.Random(800 + saat)
    assert await async_setup_component(hass, "sensor", {})
    n = 9
    t0 = _basis(n + 2)
    ende = t0 + n * H
    punkte: list[tuple[datetime, float | None]] = []
    t, aus = t0 - 40 * M, False
    while t < ende:
        aus = not aus and bool(punkte) and zufall.random() < 0.25
        punkte.append((t, None if aus else round(zufall.uniform(0, 3000), 1)))
        t += timedelta(seconds=zufall.randint(20, 900) if not aus else zufall.randint(20, 4000))
    punkte.append((max(ende, punkte[-1][0] + M), 100.0))      # am Ende verfügbar: lzs kennt nur solche Entitäten
    for z, w in punkte:
        _setze(hass, "sensor.p", "unavailable" if w is None else str(w), z, W)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0 - H, ende)
    wahr = await _ha_lesen(hass, "sensor.p", t0, ende)

    # lzs: das Stundenmittel führt den letzten Wert durch den Ausfall weiter, die Rohdaten kennen den Ausfall
    ohne = [(z, w) for z, w in punkte if w is not None]
    mit_wert = []
    for h in [t0 + i * H for i in range(n)]:
        if any(h <= z < h + H for z, _w in ohne):
            db.h.setdefault("sensor.p", {})[h] = (_zeitmittel(ohne, h, h + H), "wert")
            mit_wert.append(h)
    db.roh["sensor.p"] = [(z, w, None, "wert" if w is not None else "ausfall") for z, w in punkte]
    db.geloescht = t0 - 2 * H
    anders = [h for h in mit_wert if abs(db.h["sensor.p"][h][0] - wahr[h]["mean"]) > 1e-3]
    assert anders, "sonst prüft der Test nichts"
    await get_instance(hass).async_add_executor_job(_loeschen, hass, "sensor.p", [t0 + i * H for i in range(n)])

    entry = await _start(hass, db)
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=ende, filter="nur_auswahl", auswahl=["sensor.p"])
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig" and stand["stunden_geschrieben"] == len(mit_wert), stand
    neu = await _ha_lesen(hass, "sensor.p", t0, ende)
    assert sorted(neu) == mit_wert
    for h in mit_wert:
        assert neu[h]["mean"] == pytest.approx(wahr[h]["mean"], rel=1e-9), h
        assert (neu[h]["min"], neu[h]["max"]) == (wahr[h]["min"], wahr[h]["max"]), h


async def test_sensor_vor_der_ersten_stunde_lange_still(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Der Wert zu Stundenbeginn kam sechs Stunden vorher: Er wird gesucht. Vorher fehlten Minimum und Maximum."""
    t0 = _basis(10)
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.geloescht = t0 - 2 * H
    db.stunden("sensor.p", t0, [4.0, *[(4.0, "unveraendert")] * 5, 99.0])
    db.roh["sensor.p"] = [(t0 + 10 * M, 4.0, None, "wert"), (t0 + 6 * H + 30 * M, 8.0, None, "wert")]
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 7 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    # die erste Stunde hat keinen bekannten Startwert: Mittel aus lzs; sie steht jetzt, die letzte wird neu gerechnet
    await get_instance(hass).async_add_executor_job(_loeschen, hass, "sensor.p", [t0 + 6 * H])
    db.aufrufe.clear()
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 7 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0, t0 + 7 * H)
    assert sorted(da) == [t0, t0 + 6 * H]
    assert (da[t0]["mean"], da[t0]["min"]) == (4.0, None)
    assert da[t0 + 6 * H]["mean"] == pytest.approx(6.0)
    assert (da[t0 + 6 * H]["min"], da[t0 + 6 * H]["max"]) == (4.0, 8.0)
    assert min(a[1] for a in db.aufrufe if a[3] == "roh") == t0


async def test_vorlauf_nie_vor_der_rohgrenze(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(10)
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.geloescht = t0 + 2 * H
    db.stunden("sensor.p", t0, [4.0, *[(4.0, "unveraendert")] * 5, 7.0])
    db.roh["sensor.p"] = [(t0 + 10 * M, 4.0, None, "wert"), (t0 + 6 * H + 30 * M, 8.0, None, "wert")]
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 7 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0, t0 + 7 * H)
    assert (da[t0 + 6 * H]["mean"], da[t0 + 6 * H]["min"]) == (7.0, None), "Startwert unbekannt: Mittel aus lzs"
    assert all(a[1] >= t0 + 2 * H for a in db.aufrufe if a[3] == "roh")
