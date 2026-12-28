"""Eine einzelne Entität exportieren und importieren, auch unter anderem Namen (0.1.62) – mit echtem Recorder.

Die Gegenprobe rechnet Home Assistant selbst: Es führt denselben Zähler einmal durchgehend. Nach dem Export muss der
Verbrauch jeder Stunde des neuen Namens damit übereinstimmen – auch über den Wechsel hinweg.
Den Import gegen die echte Datenbank prüft test_paar_echt_pg.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import random

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from test_ausgeben_gegen_ha import _ha_rechnet
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    KWH,
    W,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_lesen,
    _ha_schreiben,
    _start,
    _vorschau,
    auto_enable_custom_integrations,
    db,
)
from test_ausgeben_unbekannt import Gedaechtnis
from test_einlesen_ha import _import, _setze

H = timedelta(hours=1)
M = timedelta(minutes=1)


def _register(db: ExportDB, entry, eid: str, einheit: str | None, art: str) -> None:
    """Entität, die nur lzs kennt (in HA gibt es sie nicht mehr)."""
    db.register[eid] = (len(db.register) + 1, art, einheit)
    entry.runtime_data.schreiber._register[eid] = db.register[eid]


# ------------------------------------------------------------------ Export

async def test_messwert_unter_anderem_namen(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Fehlende Stunden kommen aus der Quelle, eigene Stunden des Ziels bleiben."""
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "5", t0 + 8 * H, W)
    await _ha_schreiben(hass, "sensor.neu", "W", False, [{"start": t0 + i * H, "mean": 100.0 + i, "min": 1.0, "max": 200.0}
                                                         for i in (2, 6, 7)])
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "W", "mittel")
    db.stunden("sensor.alt", t0, [1.0, 2.0, 3.0, (None, "ausfall"), 5.0, (5.0, "unveraendert"), 7.0, 8.0])
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    v = await _vorschau(hass, **kw)
    assert (v["quelle_entitaet"], v["ziel_entitaet"], v["entitaeten"], v["mittel"]) == ("sensor.alt", "sensor.neu", 1, 1)
    assert v["gerechnet"]["stunden_schreiben"] == 3 and v["gerechnet"]["schon_da"] == 3 and v["uebergang"] == []
    a = await _export(hass, entry, **kw)
    assert a["stunden_schreiben"] == 3
    da = await _ha_lesen(hass, "sensor.neu", t0, t0 + 10 * H)
    assert {round((t - t0) / H): r["mean"] for t, r in da.items()} == {0: 1.0, 1: 2.0, 2: 102.0, 4: 5.0, 6: 106.0, 7: 107.0}
    assert await _ha_lesen(hass, "sensor.alt", t0, t0 + 10 * H) == {}, "unter dem alten Namen wird nichts angelegt"
    st = entry.runtime_data.ausgeber.stand
    assert st["zustand"] == "fertig" and st["quelle_entitaet"] == "sensor.alt" and st["stunden_geschrieben"] == 3
    herkunft = [p for p in st["protokoll"] if p["art"] == "herkunft"]
    assert len(herkunft) == 1 and herkunft[0]["quelle"] == "sensor.alt" and "3 Stunden aus sensor.alt" in herkunft[0]["text"]


async def test_messwert_ueberschreiben_mit_sicherung(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    import json

    t0 = _basis(12)
    _setze(hass, "sensor.neu", "5", t0 + 8 * H, W)
    await _ha_schreiben(hass, "sensor.neu", "W", False, [{"start": t0 + i * H, "mean": 100.0 + i, "min": 1.0, "max": 200.0}
                                                         for i in range(6)])
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "W", "mittel")
    db.stunden("sensor.alt", t0, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    a = await _export(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", modus="ueberschreiben",
                      zeitraum="von_bis", von=t0 + H, bis=t0 + 3 * H)
    da = await _ha_lesen(hass, "sensor.neu", t0, t0 + 6 * H)
    assert [da[t0 + i * H]["mean"] for i in range(6)] == [100.0, 2.0, 3.0, 103.0, 104.0, 105.0]
    zeilen = [json.loads(z) for z in await hass.async_add_executor_job(lambda: open(a["sicherung"], encoding="utf-8").readlines())]
    assert [(z["statistic_id"], z["mean"]) for z in zeilen] == [("sensor.neu", 101.0), ("sensor.neu", 102.0)]
    # Das alte Minimum/Maximum stammt vom Ziel. Neben dem Mittel eines anderen Sensors hat es nichts zu suchen,
    # auch wenn es zufällig passt (1 <= 2 <= 200)
    assert [(da[t0 + i * H]["min"], da[t0 + i * H]["max"]) for i in range(6)] == [
        (1.0, 200.0), (None, None), (None, None), (1.0, 200.0), (1.0, 200.0), (1.0, 200.0)]
    # noch einmal, jetzt mit der Stunde davor: Was schon aus der Quelle stammt, ist gleich und bleibt
    await _export(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", modus="ueberschreiben",
                  zeitraum="von_bis", von=t0, bis=t0 + 3 * H)
    st = entry.runtime_data.ausgeber.stand
    assert (st["gleich"], st["stunden_ueberschrieben"], st["stunden_geschrieben"]) == (2, 1, 0)


async def test_ueberschreiben_behaelt_minimum_aus_derselben_quelle(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Minimum und Maximum aus einem früheren Export derselben Quelle bleiben, auch wenn die Rohdaten inzwischen gelöscht sind."""
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "5", t0 + 8 * H, W)
    await _ha_schreiben(hass, "sensor.neu", "W", False, [{"start": t0, "mean": 2.0, "min": 1.0, "max": 3.0},
                                                         {"start": t0 + H, "mean": 2.5, "min": 1.0, "max": 3.0}])
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "W", "mittel")
    db.stunden("sensor.alt", t0, [2.0, 2.0])
    await _export(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", modus="ueberschreiben",
                  zeitraum="von_bis", von=t0, bis=t0 + 2 * H)
    da = await _ha_lesen(hass, "sensor.neu", t0, t0 + 2 * H)
    assert [(r["mean"], r["min"], r["max"]) for _t, r in sorted(da.items())] == [(2.0, 1.0, 3.0), (2.0, None, None)]


async def test_einzelne_entitaet_eins_zu_eins(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Nur quelle_entitaet: dieselbe Entität, sonst nichts – wie filter nur_auswahl."""
    t0 = _basis(12)
    for e in ("sensor.p", "sensor.q"):
        _setze(hass, e, "5", t0 + 8 * H, W)
    entry = await _start(hass, db)
    for e in ("sensor.p", "sensor.q"):
        db.stunden(e, t0, [1.0, 2.0, 3.0])
    v = await _vorschau(hass, quelle_entitaet="sensor.p", zeitraum="seit", von=t0)
    assert v["entitaeten"] == 1 and v["gerechnet"]["stunden_schreiben"] == 3 and "uebergang" not in v
    a = await _export(hass, entry, quelle_entitaet="sensor.p", ziel_entitaet="sensor.p", zeitraum="seit", von=t0)
    assert a["stunden_schreiben"] == 3 and a["entitaeten"] == 1
    assert len(await _ha_lesen(hass, "sensor.p", t0, t0 + 8 * H)) == 3
    assert await _ha_lesen(hass, "sensor.q", t0, t0 + 8 * H) == {}


@pytest.mark.parametrize(("angaben", "meldung"), [
    ({"quelle_entitaet": "sensor.altt", "ziel_entitaet": "sensor.neu"}, "sensor.altt gibt es in lzs nicht.*sensor.alt"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.nue"}, "sensor.nue gibt es in Home Assistant nicht.*sensor.neu"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.kwh"}, "Einheit in lzs .W. weicht von der HA-Statistik ab .kWh."),
    ({"quelle_entitaet": "sensor.zaehler", "ziel_entitaet": "sensor.akku"}, "nur der letzte Wert"),
    ({"quelle_entitaet": "sensor.akku", "ziel_entitaet": "sensor.kwh"}, "als Mittelwert geführt"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.leer"}, "state_class fehlt"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.neu", "auswahl": ["sensor.x"]}, "weglassen"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.neu", "bis_leer": True}, "keine Stunde mit einem Wert"),
    ({"quelle_entitaet": "sensor.leer"}, "state_class fehlt"),
])
async def test_start_lehnt_mit_grund_ab(recorder_mock, hass: HomeAssistant, db: ExportDB, angaben: dict, meldung: str) -> None:
    """Geht es nicht, steht der Grund sofort in der Antwort – und geschrieben wird nichts."""
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "5", t0 + 8 * H, W)
    _setze(hass, "sensor.kwh", "5", t0 + 8 * H, KWH)
    _setze(hass, "sensor.akku", "5", t0 + 8 * H, {"unit_of_measurement": "kWh", "state_class": "measurement"})
    _setze(hass, "sensor.leer", "5", t0 + 8 * H, {"unit_of_measurement": "W"})
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "W", "mittel")
    _register(db, entry, "sensor.zaehler", "kWh", "letzter")
    for e in ("sensor.alt", "sensor.zaehler", "sensor.akku", "sensor.leer"):
        db.stunden(e, t0, [1.0, 2.0, 3.0])
    kw = {k: v for k, v in angaben.items() if k != "bis_leer"} | {"zeitraum": "seit", "von": t0}
    if "bis_leer" in angaben:
        kw["von"] = t0 + 5 * H
    with pytest.raises(ServiceValidationError, match=meldung):
        await _export(hass, entry, **kw)
    assert entry.runtime_data.ausgeber.stand["zustand"] == "bereit" and not entry.runtime_data.ausgeber.laeuft
    for e in ("sensor.neu", "sensor.kwh", "sensor.akku", "sensor.leer"):
        assert await _ha_lesen(hass, e, t0 - 10 * H, t0 + 12 * H) == {}


async def test_zaehler_ohne_eigene_zeile_wird_zurueckgestellt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """HA hat für den neuen Zähler noch keine Statistik: Erst wenn sie da ist, passt die Summe."""
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "105", t0 + 8 * H, KWH)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    db.stunden("sensor.alt", t0, [101.0, 102.0, 103.0])
    with pytest.raises(ServiceValidationError, match="zurückgestellt"):
        await _export(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)


async def test_anderer_zaehler_braucht_eine_angabe(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "8001", t0 + 8 * H, KWH)
    await _ha_schreiben(hass, "sensor.neu", "kWh", True, [{"start": t0 + 6 * H, "state": 8000.0, "sum": 0.5},
                                                          {"start": t0 + 7 * H, "state": 8001.0, "sum": 1.5}])
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    db.stunden("sensor.alt", t0, [101.0, 102.0, 103.0, 104.0])
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    v = await _vorschau(hass, **kw)
    assert v["gerechnet"]["stunden_schreiben"] == 0 and v["uebergang"][0]["art"] == "unklar"
    assert v["uebergang"][0]["quelle_stand"] == 104.0 and v["uebergang"][0]["ziel_stand"] == 8000.0
    assert any("Übergang unklar" in h and "neuer_zaehler" in h for h in v["hinweise"])
    with pytest.raises(ServiceValidationError, match="Übergang unklar.*104 kWh.*8000 kWh"):
        await _export(hass, entry, **kw)
    assert len(await _ha_lesen(hass, "sensor.neu", t0, t0 + 12 * H)) == 2
    await _export(hass, entry, uebergang="neuer_zaehler", **kw)
    da = await _ha_lesen(hass, "sensor.neu", t0, t0 + 12 * H)
    summen = [r["sum"] for _t, r in sorted(da.items())]
    assert [round(b - a, 6) for a, b in zip(summen, summen[1:])] == [1.0, 1.0, 1.0, 0.5, 1.0]
    assert [r["state"] for _t, r in sorted(da.items())] == [101.0, 102.0, 103.0, 104.0, 8000.0, 8001.0]


async def test_neustart_mitten_im_lauf_behaelt_das_ziel(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                        monkeypatch) -> None:
    """Der Plan auf der Platte kennt Quelle und Ziel: Nach einem Neustart geht es genauso weiter."""
    from unittest.mock import patch

    t0 = _basis(12)
    _setze(hass, "sensor.neu", "5", t0 + 8 * H, W)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "W", "mittel")
    db.stunden("sensor.alt", t0, [1.0, 2.0, 3.0])
    aus = entry.runtime_data.ausgeber
    echt = aus._entitaet

    async def haengt(*_a):
        import asyncio
        await asyncio.sleep(3600)

    monkeypatch.setattr(aus, "_entitaet", haengt)
    await hass.services.async_call(DOMAIN, "export_starten", dict(
        quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0), blocking=True, return_response=True)
    assert aus.laeuft and echt is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await entry.runtime_data.ausgeber._task
    assert [r["mean"] for _t, r in sorted((await _ha_lesen(hass, "sensor.neu", t0, t0 + 9 * H)).items())] == [1.0, 2.0, 3.0]
    assert entry.runtime_data.ausgeber.stand["quelle_entitaet"] == "sensor.alt"


# Der Störfall-Test (test_paar_stoerung_pg.py) setzt das: Was ein unterbrochener Versuch schrieb, zählt der nächste nicht mit
GESTOERT = False


AB = int(os.environ.get("PAAR_SAAT_AB", "0"))


@pytest.mark.parametrize("saat", range(AB, AB + int(os.environ.get("PAAR_SAATEN", "24"))))
async def test_wechsel_wie_ein_durchgehender_zaehler(recorder_mock, hass: HomeAssistant, db: ExportDB, saat: int) -> None:
    """Home Assistant führt denselben Zähler zweimal: durchgehend (sensor.wahr) und unter dem neuen Namen erst ab dem
    Wechsel (sensor.neu). Die Zeit davor kommt per Export aus sensor.alt. Danach muss jede Stunde von sensor.neu
    denselben Verbrauch zeigen wie der durchgehende Zähler – auch die Stunden am Wechsel.

    Zufällig: Pause am Wechsel oder beide Namen eine Zeit lang nebeneinander, Rücksprung zur vollen Stunde, anderer
    Zählerstand beim neuen Namen, Rohdaten noch da oder schon weg.
    """
    z = random.Random(saat)
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    n = 12
    t0 = (jetzt - timedelta(hours=n + 3)).replace(minute=0, second=0, microsecond=0)
    punkte, t, w = [], t0 + 3 * M, 700.0
    reset = ruecksprung = t0 + z.randint(1, 4) * H if z.random() < 0.4 else None
    while t < t0 + (n + 1) * H:
        if reset is not None and t >= reset:
            punkte.append((reset, 0.0))
            if t == reset:              # zwei Stände zur selben Mikrosekunde: Deren Reihenfolge kennt auch Home Assistant nicht
                t += timedelta(seconds=1)
            w, reset = 0.0, None
        w = round(w + z.uniform(0.05, 0.6), 3)
        punkte.append((t, w))
        t += timedelta(seconds=z.randint(100, 1500))
    wechsel = t0 + z.uniform(5, 8) * H                          # ab hier der neue Name
    ende_alt = wechsel + z.choice((0, 0, z.uniform(-2.5, -0.1), z.uniform(0.5, 4))) * H
    versatz = z.choice((0.0, 0.0, 5000.0, 37.0))                # anderer Zähler: Stand hat nichts mit dem alten zu tun
    neu = [(t, round(w + versatz, 3)) for t, w in punkte if t >= wechsel]
    alt = [(t, w) for t, w in punkte if t < ende_alt]
    for t, eid, w in sorted([(t, "sensor.wahr", w) for t, w in punkte] + [(t, "sensor.neu", w) for t, w in neu]):
        _setze(hass, eid, str(w), t, KWH)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0, t0 + n * H)
    ende = t0 + n * H
    wahr = await _ha_lesen(hass, "sensor.wahr", t0, ende)
    vorher = await _ha_lesen(hass, "sensor.neu", t0, ende)

    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    for i in range(n):
        h = t0 + i * H
        bisher = [w for t, w in alt if t < h + H]
        in_h = [w for t, w in alt if h <= t < h + H]
        if bisher:
            db.h.setdefault("sensor.alt", {})[h] = (bisher[-1], "wert" if in_h else "unveraendert")
    db.roh["sensor.alt"] = [(t, w, None, "wert") for t, w in alt]
    db.geloescht = t0 - 2 * H if z.random() < 0.6 else jetzt - 2 * M
    # Gab die Quelle nach der ersten Stunde des neuen Namens noch einen Wert, liefen beide nebeneinander
    letzte_alt = max(h for h, (_w, s) in db.h["sensor.alt"].items() if s == "wert")
    ueberlappt = letzte_alt > min(vorher)
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum=z.choice(("seit", "alles")))
    if kw["zeitraum"] == "seit":
        kw["von"] = t0
    if versatz:
        # Zwei Zähler: Ohne Angabe wird nichts geschrieben, was wie ein Sprung aussähe. Liefen sie nebeneinander, zeigt
        # schon ihr Stand in derselben Stunde, dass es zwei sind
        v = await _vorschau(hass, **kw)
        if v["uebergang"][0]["art"] != "unklar":
            assert not ueberlappt and abs(v["uebergang"][0]["zuwachs"]) < 40, "höchstens, was der Zähler sonst auch verbraucht"
        kw["uebergang"] = "neuer_zaehler"
    else:
        v = await _vorschau(hass, **kw)
        n_ = v["uebergang"][0]
        if ueberlappt:
            assert n_["art"] == "gleichzeitig", n_
        elif n_["art"] == "unklar":
            # Lief der Zähler in der Pause viel schneller als je zuvor (hier hat er nur Stunden an Verlauf), wird lieber gefragt
            je_h = [w for _h, (w, s) in sorted(db.h["sensor.alt"].items()) if s == "wert"]
            assert n_["zuwachs"] > 2 * max([y - x if y >= x else y for x, y in zip(je_h, je_h[1:])], default=0.0), n_
            kw["uebergang"] = "fortlaufend"
    await _export(hass, entry, **kw)
    st = entry.runtime_data.ausgeber.stand
    assert st["zustand"] == "fertig" and (st["stunden_geschrieben"] > 0 or GESTOERT), st
    da = await _ha_lesen(hass, "sensor.neu", t0, ende)
    for h, r in vorher.items():
        assert da[h] == r, "eigene Stunden bleiben, wie sie waren"
    erste = min(vorher)

    def zuwachs(r: dict, a, b) -> float:
        return r[b]["sum"] - r[a]["sum"]

    def verbrauch_alt(a, b) -> float:
        werte = [[w for t, w in alt if t < a][-1], *(w for t, w in alt if a <= t < b)]
        return sum(y - x if y >= x else y for x, y in zip(werte, werte[1:]))

    # Endete die Quelle mitten in einer Stunde, steht der Rest dieser Stunde erst am Übergang: zusammen betrachten
    stunden = [h for h in sorted(da) if not (h == letzte_alt < erste)]
    for a, b in zip(stunden, stunden[1:]):
        soll = zuwachs(wahr, a, b)
        ist = zuwachs(da, a, b)
        if b == erste and versatz and not ueberlappt:
            # Was zwischen den beiden Zählern verbraucht wurde, weiß keiner. Es zählt, was jeder selbst gesehen hat.
            soll = verbrauch_alt(a + H, ende_alt) + vorher[erste]["sum"]
        elif b == erste and ruecksprung is not None and ende_alt <= ruecksprung < neu[0][0]:
            # Sprang der Zähler in der Pause zwischen beiden Namen zurück, kennt niemand seinen höchsten Stand davor
            soll -= [w for t, w in punkte if t < ruecksprung][-1] - alt[-1][1]
        assert ist == pytest.approx(soll, abs=1e-6), (a, b, erste, letzte_alt)


@pytest.mark.parametrize("versatz", [0, 290])
async def test_kurz_nach_dem_einrichten(recorder_mock, hass: HomeAssistant, db: ExportDB, versatz: int) -> None:
    """Der neue Name ist erst Minuten alt: Es gibt nur 5-Minuten-Zeilen. Lief der alte weiter, passt es trotzdem genau."""
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=6)).replace(minute=0, second=0, microsecond=0)
    start_neu = jetzt.replace(minute=jetzt.minute // 5 * 5, second=0, microsecond=0) - 10 * M
    punkte = [(t0 + i * 2 * M, round(300 + i * 0.05, 3)) for i in range(int((jetzt - t0) / (2 * M)) + 1)]
    for t, w in punkte:
        if t >= start_neu:
            _setze(hass, "sensor.neu", str(round(w - versatz, 3)), t, KWH)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, start_neu, start_neu + 5 * M)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    h = t0
    while h < jetzt:
        db.h.setdefault("sensor.alt", {})[h] = ([w for t, w in punkte if t < h + H][-1], "wert")
        h += H
    db.roh["sensor.alt"] = [(t, w, None, "wert") for t, w in punkte]
    db.geloescht = t0 - H
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    v = await _vorschau(hass, **kw)
    assert [u["art"] for u in v["uebergang"]] == ["unklar" if versatz else "gleichzeitig"], v["hinweise"]
    # Der Stand gilt am Ende der 5-Minuten-Zeile. Zuerst nannte die Meldung eine Zeit in der Zukunft
    assert {v["uebergang"][0][k] for k in ("quelle_zeit", "ziel_zeit")} == {(start_neu + 5 * M).isoformat()}
    if versatz:
        with pytest.raises(ServiceValidationError, match="zur selben Zeit.*zwei verschiedene Zähler.*neuer_zaehler"):
            await _export(hass, entry, **kw)
        kw["uebergang"] = "neuer_zaehler"
    await _export(hass, entry, **kw)
    da = await _ha_lesen(hass, "sensor.neu", t0, jetzt)
    summen = [r["sum"] for _t, r in sorted(da.items())]
    assert [b - a for a, b in zip(summen, summen[1:])] == pytest.approx([1.5] * (len(summen) - 1), abs=1e-6)
    # Die letzte exportierte Stunde schließt an HAs erste Kurzzeit-Zeile an: Zuwachs des alten Zählers bis dorthin
    letzte = max(da)
    if letzte + H <= start_neu:
        bis_dahin = [w for t, w in punkte if t < start_neu + 5 * M][-1] - [w for t, w in punkte if t < letzte + H][-1]
        erste_summe = ([w for t, w in punkte if t < start_neu + 5 * M][-1] - [w for t, w in punkte if t >= start_neu][0])
        assert erste_summe - da[letzte]["sum"] == pytest.approx(bis_dahin, abs=1e-6)


@pytest.mark.parametrize("versatz", [0, 290])
async def test_alter_endet_in_der_stunde_des_neuen(recorder_mock, hass: HomeAssistant, db: ExportDB, versatz: int) -> None:
    """Getauscht wird mitten in der Stunde – der alte Name endet, Minuten später beginnt der neue. In der
    Oberfläche aufgefallen: Laut Vorschau galt der Stand des alten erst am Ende der laufenden Stunde."""
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=6)).replace(minute=0, second=0, microsecond=0)
    start_neu = jetzt.replace(minute=jetzt.minute // 5 * 5, second=0, microsecond=0) - 10 * M
    punkte = [(t0 + i * 2 * M, round(300 + i * 0.05, 3)) for i in range(int((jetzt - t0) / (2 * M)) + 1)]
    for t, w in punkte:
        if t >= start_neu:
            _setze(hass, "sensor.neu", str(round(w - versatz, 3)), t, KWH)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, start_neu, start_neu + 5 * M)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    alt = [(t, w) for t, w in punkte if t < start_neu - 3 * M]
    h = t0
    while h <= alt[-1][0]:
        db.h.setdefault("sensor.alt", {})[h] = ([w for t, w in alt if t < h + H][-1], "wert")
        h += H
    db.roh["sensor.alt"] = [(t, w, None, "wert") for t, w in alt]
    db.geloescht = t0 - H
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    v = await _vorschau(hass, **kw)
    assert [u["art"] for u in v["uebergang"]] == ["unklar" if versatz else "fortlaufend"], v["hinweise"]
    zeiten = [datetime.fromisoformat(v["uebergang"][0][k]) for k in ("quelle_zeit", "ziel_zeit")]
    assert zeiten[0] <= zeiten[1] == start_neu + 5 * M, v["uebergang"]
    if versatz:
        with pytest.raises(ServiceValidationError, match="Übergang unklar: sensor.alt steht .*, sensor.neu .*neuer_zaehler"):
            await _export(hass, entry, **kw)
        return
    await _export(hass, entry, **kw)
    da = await _ha_lesen(hass, "sensor.neu", t0, jetzt)
    letzte = max(da)
    if letzte + H <= start_neu:
        neu = [w for t, w in punkte if start_neu <= t < start_neu + 5 * M]
        bis_dahin = neu[-1] - [w for t, w in punkte if t < letzte + H][-1]
        assert neu[-1] - neu[0] - da[letzte]["sum"] == pytest.approx(bis_dahin, abs=1e-6)


@pytest.mark.parametrize(("angaben", "passt"), [
    ({"von": -9}, "seit"),
    ({"zeitraum": "alles", "von": -9}, "seit"),
    ({"zeitraum": "alles", "bis": -3}, "bis"),
    ({"zeitraum": "alles", "von": -9, "bis": -3}, "von_bis"),
    ({"zeitraum": "seit", "von": -9, "bis": -3}, "von_bis"),
    ({"zeitraum": "bis", "von": -9, "bis": -3}, "von_bis"),
])
async def test_datum_das_nicht_gilt_wird_abgelehnt(recorder_mock, hass: HomeAssistant, db: ExportDB, angaben: dict,
                                                   passt: str) -> None:
    """0.1.62: In der Oberfläche ist „alles“ schon angehakt. Wer nur „Von“ ausfüllte, exportierte ohne Hinweis den ganzen
    Bestand – mit „überschreiben“ jede Stunde, die es je gab. Das gilt für alle vier Aktionen, auch ohne einzelne Entität."""
    t0 = _basis(12)
    _setze(hass, "sensor.p", "5", t0 + 8 * H, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0])
    kw = {k: t0 + (12 + v) * H if k in ("von", "bis") else v for k, v in angaben.items()}
    for auswahl in ({"quelle_entitaet": "sensor.p"}, {"filter": "nur_auswahl", "auswahl": ["sensor.p"]}):
        for dienst in ("export_vorschau", "export_starten", "import_vorschau", "import_starten"):
            with pytest.raises(ServiceValidationError, match=f"nicht – dafür zeitraum {passt} wählen"):
                await hass.services.async_call(DOMAIN, dienst, auswahl | kw, blocking=True, return_response=True)
    assert entry.runtime_data.ausgeber.stand["zustand"] == "bereit" and not entry.runtime_data.ausgeber.laeuft
    assert await _ha_lesen(hass, "sensor.p", t0 - 10 * H, t0 + 12 * H) == {}


# ------------------------------------------------------------------ Import: Anmeldung und 1:1

async def test_import_einzelne_entitaet_eins_zu_eins(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(20)
    for i in range(5):
        _setze(hass, "sensor.a", str(i), t0 + i * H, W)
        _setze(hass, "sensor.b", str(10 + i), t0 + i * H, W)
    await async_wait_recording_done(hass)
    entry = await _start(hass, db)
    v = await hass.services.async_call(DOMAIN, "import_vorschau", {"quelle_entitaet": "sensor.a", "zeitraum": "seit",
                                                                   "von": t0}, blocking=True, return_response=True)
    assert v["entitaeten_liste"] == ["sensor.a"] and "ziel_frei" not in v
    await _import(hass, entry, quelle_entitaet="sensor.a", zeitraum="seit", von=t0)
    assert [w for _t, w, _x in db.zeilen("sensor.a")] == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert [w for _t, w, _x in db.zeilen("sensor.b")] == [14.0], "nur der Startbestand aus dem Betrieb"


async def test_import_eins_zu_eins_nur_gesperrte_zeit(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Nimmt lzs in dem Zeitraum nichts an, steht das in der Antwort. Vorher lief der Import an und war gleich „fertig“."""
    jetzt = dt_util.utcnow()
    db.start_neu = (jetzt - timedelta(days=30)).replace(minute=0, second=0, microsecond=0)
    for tage in (20, 15, 1):
        _setze(hass, "sensor.a", str(tage), jetzt - timedelta(days=tage), W)
    await async_wait_recording_done(hass)
    entry = await _start(hass, db)
    with pytest.raises(ServiceValidationError, match="sensor.a: In diesem Zeitraum nimmt lzs nichts an – älter als 7 Tage"):
        await _import(hass, entry, quelle_entitaet="sensor.a", zeitraum="von_bis", von=jetzt - timedelta(days=21),
                      bis=jetzt - timedelta(days=14))
    assert entry.runtime_data.einleser.stand["zustand"] == "bereit"
    # reicht der Zeitraum bis in die letzten sieben Tage, geht es mit dem Teil, der geht
    await _import(hass, entry, quelle_entitaet="sensor.a", zeitraum="seit", von=jetzt - timedelta(days=21))
    assert entry.runtime_data.einleser.stand["zustand"] == "fertig"
    assert [w for _t, w, _x in db.zeilen("sensor.a")] == [1.0]


# ------------------------------------------------------------------ lzs-Logbuch: warten nur, wo es gebraucht wird

@pytest.fixture
def logbuch_fehlt(monkeypatch):
    """Eingeschaltet, aber (noch) nicht geladen. Wer wartet, fällt mit der Uhr auf."""
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_LOGBUCH_WARTEN_S", 0.3)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_LOGBUCH_TAKT_S", 0.01)

    def an(entry) -> list[str]:
        entry.runtime_data.schreiber.logbuch = Gedaechtnis({}, geladen=False)
        gruende: list[str] = []
        aus = entry.runtime_data.ausgeber
        setzen = aus._stand_setzen

        def stand_setzen(zustand, **k):
            gruende.append(k.get("grund") or "")
            return setzen(zustand, **k)

        monkeypatch.setattr(aus, "_stand_setzen", stand_setzen)
        return gruende

    return an


async def test_messwert_wartet_nicht_auf_das_logbuch_der_quelle(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                                logbuch_fehlt) -> None:
    """Die Quelle gibt es in HA nicht mehr. Bei einem Messwert ist ihre Art ohne Bedeutung – vorher wartete der Export
    trotzdem 180 s und meldete, unbekannte Entitäten seien übersprungen worden."""
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "5", t0 + 8 * H, W)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "W", "mittel")
    db.stunden("sensor.alt", t0, [1.0, 2.0])
    gruende = logbuch_fehlt(entry)
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="von_bis", von=t0, bis=t0 + 2 * H)
    v = await _vorschau(hass, **kw)
    assert not [h for h in v["hinweise"] if "Logbuch" in h] and v["hinweise_entitaeten"] == {}
    await _export(hass, entry, **kw)
    st = entry.runtime_data.ausgeber.stand
    assert st["zustand"] == "fertig" and st["stunden_geschrieben"] == 2 and st["entitaeten_uebersprungen"] == 0
    assert not [g for g in gruende if "Logbuch" in g] and not [h for h in st["hinweise"] if "Logbuch" in h]


async def test_zaehler_wartet_auf_das_logbuch_der_quelle(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                         logbuch_fehlt) -> None:
    """Bei Zählern zählt, ob die Quelle rückwärts laufen darf. Kommt das Logbuch nicht, wird wie beim Ziel gerechnet – und
    genau das steht im Protokoll, nicht „übersprungen“."""
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "14", t0 + 8 * H, KWH)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    db.stunden("sensor.alt", t0, [10.0, 11.0, 12.0])
    await _ha_schreiben(hass, "sensor.neu", "kWh", True, [{"start": t0 + 8 * H, "state": 14.0, "sum": 0.0}])
    gruende = logbuch_fehlt(entry)
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="von_bis", von=t0, bis=t0 + 3 * H,
              uebergang="neuer_zaehler")
    v = await _vorschau(hass, **kw)
    assert "gerechnet wird wie beim Ziel" in v["hinweise_entitaeten"]["sensor.neu"]
    await _export(hass, entry, **kw)
    st = entry.runtime_data.ausgeber.stand
    assert st["zustand"] == "fertig" and st["stunden_geschrieben"] == 3 and st["entitaeten_uebersprungen"] == 0
    assert [g for g in gruende if "Logbuch" in g], "gewartet hat er"
    assert not [h for h in st["hinweise"] if "übersprungen" in h]
    assert [p for p in st["protokoll"] if p["art"] == "hinweis" and "gerechnet wird wie beim Ziel" in p["text"]]


async def test_zaehler_mit_logbuch_ohne_hinweis(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(12)
    _setze(hass, "sensor.neu", "14", t0 + 8 * H, KWH)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh", "letzter")
    db.stunden("sensor.alt", t0, [10.0, 11.0, 12.0])
    entry.runtime_data.schreiber.logbuch = Gedaechtnis({"sensor.alt": {"state_class": "total_increasing", "einheit": "kWh"}})
    v = await _vorschau(hass, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="von_bis", von=t0,
                        bis=t0 + 3 * H, uebergang="neuer_zaehler")
    assert v["hinweise_entitaeten"] == {} and v["summe"] == 1
