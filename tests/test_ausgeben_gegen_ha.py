"""Export – Gegenprobe gegen Home Assistant selbst.

HA rechnet aus aufgezeichneten Zuständen seine eigene Langzeitstatistik (echter Recorder, echte
Statistik-Rechnung des Sensor-Bausteins). Dann werden Stunden daraus gelöscht, lzs bekommt die
Stundenwerte derselben Zustände (hier im Test unabhängig nachgerechnet: letzter Stand je Stunde,
Zeitmittel, Rohzeilen), und der Export muss die gelöschten Stunden so wiederherstellen, wie HA sie
geschrieben hatte: Stand und Summe exakt, Mittel bis auf Rundung, Minimum/Maximum exakt.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from homeassistant.components.recorder import get_instance, statistics
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    KWH,
    W,
    ExportDB,
    _export,
    _export_an,
    _ha_lesen,
    _start,
    auto_enable_custom_integrations,
    db,
)
from test_einlesen_ha import _setze

H = timedelta(hours=1)
STUNDEN = 10


def _loeschen(hass: HomeAssistant, eid: str, stunden: list[datetime]) -> None:
    from homeassistant.components.recorder.db_schema import Statistics, StatisticsMeta
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import delete, select

    with session_scope(session=get_instance(hass).get_session()) as s:
        nr = s.execute(select(StatisticsMeta.id).where(StatisticsMeta.statistic_id == eid)).scalar()
        s.execute(delete(Statistics).where(Statistics.metadata_id == nr,
                                           Statistics.start_ts.in_([t.timestamp() for t in stunden])))


def _zeitmittel(punkte: list[tuple[datetime, float]], a: datetime, b: datetime) -> float | None:
    """Zeitgewichtetes Mittel in [a, b): der Wert gilt, bis der nächste kommt."""
    davor = [w for z, w in punkte if z < a]
    wert = davor[-1] if davor else None
    t, integral, dauer = a, 0.0, 0.0
    for z, w in [p for p in punkte if a <= p[0] < b] + [(b, None)]:
        if wert is not None:
            integral += wert * (z - t).total_seconds()
            dauer += (z - t).total_seconds()
        t, wert = z, (w if w is not None else wert)
    return integral / dauer if dauer else None


async def _ha_rechnet(hass: HomeAssistant, von: datetime, bis: datetime) -> None:
    """HA seine Statistik für jede 5-Minuten-Periode in [von, bis) rechnen lassen."""
    t = von
    n = 0
    while t < bis:
        do_adhoc_statistics(hass, start=t)
        t += timedelta(minutes=5)
        n += 1
        if n % 12 == 0:
            await async_wait_recording_done(hass)
    await async_wait_recording_done(hass)


@pytest.mark.parametrize("saat", [1, 2, 3, 4, 5, 6, 7, 8])
async def test_export_stellt_ha_statistik_wieder_her(recorder_mock, hass: HomeAssistant, db: ExportDB, saat: int) -> None:
    zufall = random.Random(saat)
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=STUNDEN + 3)).replace(minute=0, second=0, microsecond=0)
    ende = t0 + STUNDEN * H

    # Zustände: Leistung (Messwert) und Zähler (mit Reset und kleinem Rückgang), unregelmäßig
    p_punkte: list[tuple[datetime, float]] = []
    e_punkte: list[tuple[datetime, float]] = []
    t = t0 - timedelta(minutes=40)
    e = 500.0
    ruhe = (t0 + 4 * H, t0 + 5 * H + timedelta(minutes=20))        # hier ändert sich die Leistung nicht
    # Der Zähler springt nur genau zur vollen Stunde zurück (z. B. Tageszähler um Mitternacht): Dann
    # ist die Summe aus Stundenständen exakt dieselbe wie die von HA. Ein Rücksprung mitten in der
    # Stunde ist aus Stundenständen nicht exakt nachzurechnen – siehe den Test darunter.
    # (einer je Lauf: nach zweien kurz hintereinander könnte der Zähler in derselben Stunde wieder über
    # 90 % des vorigen Stands steigen – das ist in Stundenständen nicht zu sehen)
    resets = set(zufall.sample([t0 + i * H for i in range(1, STUNDEN)], 1))
    rueckgang_in: set[datetime] = set()
    while t < ende + timedelta(minutes=30):
        if not (ruhe[0] <= t < ruhe[1]):
            p_punkte.append((t, round(zufall.uniform(0, 3000), 1)))
        stunde = t.replace(minute=0, second=0, microsecond=0)
        if zufall.random() < 0.05 and len(rueckgang_in) < 2 and stunde not in rueckgang_in:
            rueckgang_in.add(stunde)
            e = round(e * 0.999, 3)                                 # kleiner Rückgang (wie ein Messfehler)
        else:
            e = round(e + zufall.uniform(0.5, 2), 3)
        e_punkte.append((t, e))
        naechster = t + timedelta(seconds=zufall.randint(120, 1500))
        grenze = stunde + H
        if naechster >= grenze and grenze in resets:
            e = round(zufall.uniform(0, 5), 3)                      # Rücksprung genau zur vollen Stunde
            e_punkte.append((grenze, e))
            if naechster == grenze:
                naechster += timedelta(seconds=60)
        t = naechster
    ereignisse = sorted([(z, "sensor.p", w, W) for z, w in p_punkte] + [(z, "sensor.e", w, KWH) for z, w in e_punkte],
                        key=lambda x: (x[0], x[1]))
    for z, eid, w, attrs in ereignisse:
        _setze(hass, eid, str(w), z, attrs)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0 - H, ende + H)

    wahr_p = await _ha_lesen(hass, "sensor.p", t0, ende)
    wahr_e = await _ha_lesen(hass, "sensor.e", t0, ende)
    stunden = [t0 + i * H for i in range(STUNDEN)]
    assert sorted(wahr_p) == stunden and sorted(wahr_e) == stunden, "HA hat jede Stunde gerechnet"

    # lzs: Stundenwerte aus denselben Zuständen (unabhängig gerechnet)
    for h in stunden:
        in_h = [w for z, w in p_punkte if h <= z < h + H]
        db.h.setdefault("sensor.p", {})[h] = (_zeitmittel(p_punkte, h, h + H), "wert" if in_h else "unveraendert")
        letzter = [w for z, w in e_punkte if z < h + H][-1]
        in_h = [w for z, w in e_punkte if h <= z < h + H]
        db.h.setdefault("sensor.e", {})[h] = (letzter, "wert" if in_h else "unveraendert")
    db.roh["sensor.p"] = [(z, w, None, "wert") for z, w in p_punkte]
    db.geloescht = t0 - 2 * H

    # Stunden aus der HA-Statistik löschen: eine Lücke in der Mitte, der Anfang, einzelne
    weg = sorted({stunden[0], stunden[1], *zufall.sample(stunden[2:-1], 4)})
    inst = get_instance(hass)
    for eid in ("sensor.p", "sensor.e"):
        await inst.async_add_executor_job(_loeschen, hass, eid, weg)
    assert sorted(await _ha_lesen(hass, "sensor.e", t0, ende)) == [h for h in stunden if h not in weg]

    entry = await _start(hass, db)
    kw = dict(zeitraum="von_bis", von=t0, bis=ende, filter="nur_auswahl", auswahl=["sensor.p", "sensor.e"])
    # Vorgabe: Stunden ohne neuen Wert bleiben aus – alles Geschriebene stimmt trotzdem schon mit HA überein
    await _export(hass, entry, **kw)
    erst = entry.runtime_data.ausgeber.stand
    assert erst["zustand"] == "fertig" and (erst["abweichungen"], erst["unsichere_zaehler"]) == (0, 0), erst
    ruhig = {eid: {h for h in weg if db.h[eid][h][1] == "unveraendert"} for eid in ("sensor.p", "sensor.e")}
    assert erst["unveraendert_ausgelassen"] == sum(
        1 for eid in ruhig for h in stunden if db.h[eid][h][1] == "unveraendert")
    for eid, wahr in (("sensor.e", wahr_e), ("sensor.p", wahr_p)):
        zwischen = await _ha_lesen(hass, eid, t0, ende)
        assert sorted(zwischen) == [h for h in stunden if h not in ruhig[eid]]
        for h, r in zwischen.items():
            if eid == "sensor.e":
                assert r["state"] == wahr[h]["state"] and r["sum"] == pytest.approx(wahr[h]["sum"], abs=1e-9), h
            else:
                assert r["mean"] == pytest.approx(wahr[h]["mean"], rel=1e-9, abs=1e-9), h
    # mit unveraendert: true wird die HA-Statistik vollständig wiederhergestellt
    await _export(hass, entry, unveraendert=True, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig", stand
    assert (stand["abweichungen"], stand["unsichere_zaehler"]) == (0, 0), stand["protokoll"]
    assert erst["stunden_geschrieben"] + stand["stunden_geschrieben"] == 2 * len(weg), (erst, stand)

    neu_e = await _ha_lesen(hass, "sensor.e", t0, ende)
    neu_p = await _ha_lesen(hass, "sensor.p", t0, ende)
    assert sorted(neu_e) == stunden and sorted(neu_p) == stunden
    for h in stunden:
        assert neu_e[h]["state"] == wahr_e[h]["state"], (h, "Stand")
        assert neu_e[h]["sum"] == pytest.approx(wahr_e[h]["sum"], abs=1e-9), (h, "Summe")
        assert neu_p[h]["mean"] == pytest.approx(wahr_p[h]["mean"], rel=1e-9, abs=1e-9), (h, "Mittel")
        if h == stunden[0] and h in weg and neu_p[h]["min"] is None:
            continue    # erste Stunde: Wert zu Stundenbeginn stammt von vor dem Rohdaten-Vorlauf
        assert neu_p[h]["min"] == wahr_p[h]["min"], (h, "Minimum")
        assert neu_p[h]["max"] == wahr_p[h]["max"], (h, "Maximum")
    # der Zuwachs je Stunde, wie ihn das Energie-Dashboard zeigt, ist wieder derselbe
    for a, b in zip(stunden, stunden[1:]):
        assert neu_e[b]["sum"] - neu_e[a]["sum"] == pytest.approx(wahr_e[b]["sum"] - wahr_e[a]["sum"], abs=1e-9)


async def test_ruecksprung_mitten_in_der_luecke_wird_gemeldet(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Springt der Zähler mitten in einer Stunde zurück, kennt HA den Zuwachs davor, die Stundenstände
    nicht: Der Export schreibt dann nichts Falsches, sondern meldet die Lücke als Abweichung."""
    assert await async_setup_component(hass, "sensor", {})
    t0 = (dt_util.utcnow() - timedelta(hours=8)).replace(minute=0, second=0, microsecond=0)
    punkte = [(t0 - timedelta(minutes=10), 100.0), (t0 + timedelta(minutes=30), 101.0),
              (t0 + H + timedelta(minutes=10), 103.0), (t0 + H + timedelta(minutes=20), 106.0),   # +5 vor dem Sprung
              (t0 + H + timedelta(minutes=40), 1.0), (t0 + H + timedelta(minutes=50), 2.0),
              (t0 + 2 * H + timedelta(minutes=30), 4.0), (t0 + 3 * H + timedelta(minutes=30), 7.0),
              (t0 + 4 * H + timedelta(minutes=30), 9.0)]
    for z, w in punkte:
        _setze(hass, "sensor.e", str(w), z, KWH)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0 - H, t0 + 5 * H)
    wahr = await _ha_lesen(hass, "sensor.e", t0, t0 + 5 * H)
    assert [wahr[t0 + i * H]["sum"] for i in range(5)] == [1.0, 8.0, 10.0, 13.0, 15.0]
    for i in range(5):
        db.h.setdefault("sensor.e", {})[t0 + i * H] = ([w for z, w in punkte if z < t0 + (i + 1) * H][-1], "wert")
    await get_instance(hass).async_add_executor_job(_loeschen, hass, "sensor.e", [t0 + H, t0 + 2 * H])
    entry = await _start(hass, db)
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 5 * H, filter="nur_auswahl", auswahl=["sensor.e"])
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["abweichungen"], stand["nicht_geschrieben"], stand["stunden_geschrieben"]) == (1, 2, 0)
    assert stand["protokoll"][0]["differenz"] == -5.0, "genau der Zuwachs vor dem Rücksprung fehlt"
    assert sorted(await _ha_lesen(hass, "sensor.e", t0, t0 + 5 * H)) == [t0, t0 + 3 * H, t0 + 4 * H]


async def test_export_dann_rechnet_ha_weiter(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Neue HA-Datenbank: HA hat gerade erst begonnen, selbst zu rechnen. Der Export hängt die Historie
    rückwärts an HAs erste eigene Zeile, und HA rechnet danach ohne Sprung an der Nahtstelle weiter."""
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=8)).replace(minute=0, second=0, microsecond=0)
    staende = [100.0, 102.0, 105.0, 105.0, 109.0, 114.0, 120.0]     # Stand am Ende jeder Stunde
    for i, w in enumerate(staende):
        _setze(hass, "sensor.e", str(w), t0 + i * H + timedelta(minutes=30), KWH)
    await async_wait_recording_done(hass)
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, staende[:4])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 4 * H, filter="nur_auswahl", auswahl=["sensor.e"])

    # HA hat noch keine eigene Zeile: nichts schreiben (HA begänne sonst bei 0 und die Summe spränge)
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_geschrieben"], stand["ohne_anschluss"]) == (0, 4)
    assert not await _ha_lesen(hass, "sensor.e", t0, t0 + 7 * H)

    # HA rechnet seine ersten 5 Minuten (Stunde 4, nur Kurzzeit-Statistik): daran hängt der Export
    do_adhoc_statistics(hass, start=t0 + 4 * H + timedelta(minutes=30))
    await async_wait_recording_done(hass)
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_geschrieben"], stand["ohne_anschluss"], stand["abweichungen"]) == (4, 0, 0)

    # HA rechnet die folgenden Stunden selbst weiter
    t = t0 + 4 * H + timedelta(minutes=35)
    while t < t0 + 7 * H:
        do_adhoc_statistics(hass, start=t)
        t += timedelta(minutes=5)
    await async_wait_recording_done(hass)
    da = await _ha_lesen(hass, "sensor.e", t0, t0 + 7 * H)
    assert [da[t0 + i * H]["state"] for i in range(7)] == staende
    summen = [da[t0 + i * H]["sum"] for i in range(7)]
    # Zuwachs je Stunde über die Nahtstelle hinweg = Zuwachs des Zählers
    assert [b - a for a, b in zip(summen, summen[1:])] == [2.0, 3.0, 0.0, 4.0, 5.0, 6.0]
