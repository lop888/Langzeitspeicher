"""Export: Solltests zu den Befunden der Fremdprüfung (21.12.2026).

Jeder Test hält das gewünschte Ergebnis fest. Echter Recorder (SQLite), nachgebildeter db-server.
Nummern wie im Prüfbericht: 01–13, dazu die beiden „Grenzen“ (Ortszeit ohne Offset, Muster bei art_unbekannt).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import random

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder import get_instance, statistics
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.lzs import ausgeben as a
from custom_components.lzs import ausgeben_logik as lg
from custom_components.lzs.logbuch import Logbuch
from test_ausgeben_gegen_ha import _ha_rechnet
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    H,
    KWH,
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
from test_einlesen_ha import _setze
from test_pruefung_0124 import DATEN_LB


def _kw(eid: str, t: datetime, n: int, **mehr) -> dict:
    return dict(zeitraum="von_bis", von=t, bis=t + n * H, filter="nur_auswahl", auswahl=[eid], **mehr)


async def _einrichten(hass, db: ExportDB, eid: str, werte: list, sc: str = "measurement", einheit: str = "W",
                      t: datetime | None = None, device_class: str | None = None):
    """Entität nur in lzs (HA kennt sie nicht), Art und Einheit aus dem Logbuch."""
    t = t or _basis(2000)
    db.register[eid] = (801, "mittel" if sc == "measurement" else "letzter", einheit)
    entry = await _start(hass, db)
    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "probe", lambda: {})
    lb._bereit = True
    lb._stand = {eid: {"state_class": sc, "einheit": einheit, "device_class": device_class}}
    entry.runtime_data.schreiber.logbuch = lb
    db.stunden(eid, t, werte)
    return entry, entry.runtime_data.ausgeber, t


async def _zeilen(hass, eid: str, t: datetime, n: int) -> dict:
    inst = get_instance(hass)
    m = (await inst.async_add_executor_job(a._rec_meta, hass, [eid])).get(eid)
    if m is None:
        return {}
    return (await inst.async_add_executor_job(a._rec_zeilen, hass, m[0], t, t + n * H))[0]


# ------------------------------------------------------------------ P1

async def test_01_fremd_angelegte_stunde_bleibt(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    """Zwischen Planen und Schreiben legt ein anderer Schreiber Stunde 1 an: „nur fehlende“ lässt sie stehen."""
    eid = "sensor.parallel"
    entry, aus, t = await _einrichten(hass, db, eid, [12.0, 14.0])
    alt_stunden = aus._stunden

    async def anderer_schreiber(*args):
        r = await alt_stunden(*args)
        if not (await _zeilen(hass, eid, t, 2)):
            await _ha_schreiben(hass, eid, "W", False, [{"start": t, "mean": 77.0, "min": 77.0, "max": 77.0}])
        return r

    monkeypatch.setattr(aus, "_stunden", anderer_schreiber)
    await _export(hass, entry, **_kw(eid, t, 2))
    r = await _zeilen(hass, eid, t, 2)
    assert (r[t].mean, r[t].min, r[t].max) == (77.0, 77.0, 77.0), "fremde Stunde unverändert"
    assert r[t + H].mean == 14.0, "nur die fehlende Stunde kam dazu"
    stand = aus.stand
    assert stand["zustand"] == "fertig" and stand["konflikte"] == 0
    assert (stand["stunden_geschrieben"], stand["schon_da"]) == (1, 1)


async def test_01_dauernd_wechselnde_statistik_wird_konflikt(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                            monkeypatch) -> None:
    eid = "sensor.unruhig"
    entry, aus, t = await _einrichten(hass, db, eid, [1.0, 2.0])
    await _ha_schreiben(hass, eid, "W", False, [{"start": t - 5 * H, "mean": 9.0}])

    async def immer_anders(inst, eid_, m, teil, vorhanden, erster):
        raise a.NeuPlanen("Stunde geändert")

    monkeypatch.setattr(aus, "_vorab_pruefen", immer_anders)
    await _export(hass, entry, **_kw(eid, t, 2))
    stand = aus.stand
    assert stand["zustand"] == "konflikte" and stand["konflikte"] == 1
    assert [p["art"] for p in stand["protokoll"]] == ["konflikt"] and "anderes" in stand["protokoll"][0]["text"]
    assert not await _zeilen(hass, eid, t, 2)


async def test_02_fremder_wert_nach_dem_schreiben_ist_konflikt(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                              monkeypatch) -> None:
    """Steht nach dem Schreiben ein anderer Wert da, wird das nicht durch Neuplanen zu „fertig“."""
    eid = "sensor.ergebnis"
    entry, aus, t = await _einrichten(hass, db, eid, [7.0])
    alt_nach = aus._nachpruefen

    async def fremd(inst, eid_, zeilen):
        await _ha_schreiben(hass, eid, "W", False, [{"start": t, "mean": 55.0}])
        await alt_nach(inst, eid_, zeilen)

    monkeypatch.setattr(aus, "_nachpruefen", fremd)
    await _export(hass, entry, **_kw(eid, t, 1))
    stand = aus.stand
    assert stand["zustand"] == "konflikte" and stand["konflikte"] == 1 and stand["schon_da"] == 0
    k = [p for p in stand["protokoll"] if p["art"] == "konflikt"]
    assert len(k) == 1 and "55.0 statt 7.0" in k[0]["text"] and k[0]["stunden"] == 1
    assert (await _zeilen(hass, eid, t, 1))[t].mean == 55.0, "nicht blind zurückgeschrieben"


async def test_02_verfaelschter_auftrag_ist_konflikt(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                   monkeypatch) -> None:
    eid = "sensor.verfaelscht"
    entry, aus, t = await _einrichten(hass, db, eid, [5.0, 8.0])
    echt = statistics.async_import_statistics

    def falsch(hass_, meta, zeilen):
        zeilen = [dict(z) for z in zeilen]
        zeilen[0]["mean"] = 99.0
        echt(hass_, meta, zeilen)

    monkeypatch.setattr(statistics, "async_import_statistics", falsch)
    await _export(hass, entry, **_kw(eid, t, 2))
    stand = aus.stand
    assert stand["zustand"] == "konflikte" and stand["konflikte"] == 1 and stand["schon_da"] == 0
    assert stand["stunden_ungeprueft"] == 2, "geschrieben, aber nicht bestätigt"


async def test_03_sicherung_nach_neustart_vollstaendig(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                       monkeypatch, tmp_path) -> None:
    eid = "sensor.sicherung"
    entry, aus, t = await _einrichten(hass, db, eid, [1.0, 2.0])
    await _ha_schreiben(hass, eid, "W", False, [{"start": t, "mean": 7.0}])
    monkeypatch.setattr(a, "EXPORT_SICHERUNG_ORDNER", str(tmp_path))
    getroffen = asyncio.Event()
    echt = statistics.async_import_statistics

    def anhalten(*args):
        getroffen.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(statistics, "async_import_statistics", anhalten)
    await aus.starten(a.angaben_pruefen(_kw(eid, t, 2, modus="ueberschreiben")))
    await asyncio.wait_for(getroffen.wait(), 5)
    await aus.stoppen()
    monkeypatch.setattr(statistics, "async_import_statistics", echt)
    await _ha_schreiben(hass, eid, "W", False, [{"start": t + H, "mean": 88.0}])       # in der Pause dazugekommen
    neu = a.Ausgeber(hass, aus.s, aus.entry_id)
    await neu.fortsetzen()
    await neu._task
    r = await _zeilen(hass, eid, t, 2)
    assert (r[t].mean, r[t + H].mean) == (1.0, 2.0)
    zeilen = [json.loads(z) for z in Path(neu.plan["sicherung"]).read_text(encoding="utf-8").splitlines()]
    erste: dict = {}
    for z in zeilen:
        erste.setdefault(z["start"], z["mean"])
    assert erste == {t.isoformat(): 7.0, (t + H).isoformat(): 88.0}, "beide alten Werte wiederherstellbar"


async def test_04_widerspruechliches_logbuch_entscheidet_nicht(recorder_mock, hass: HomeAssistant,
                                                             db: ExportDB) -> None:
    eid = "sensor.alt_total"
    entry, aus, t = await _einrichten(hass, db, eid, [100.0, 80.0, 85.0], sc="total", einheit="kWh")
    await _export(hass, entry, **_kw(eid, t, 3))
    r = await _zeilen(hass, eid, t, 3)
    assert [r[h].sum for h in sorted(r)] == [0.0, -20.0, -15.0]
    aus.s.logbuch._stand[eid].update(state_class="total_increasing", einheit="Wh")    # veraltet/falsch
    await _export(hass, entry, **_kw(eid, t, 3, modus="ueberschreiben"))
    r = await _zeilen(hass, eid, t, 3)
    assert [r[h].sum for h in sorted(r)] == [0.0, -20.0, -15.0], "nicht aus −20 ein +80 gemacht"
    assert aus.stand["entitaeten_uebersprungen"] == 1
    assert any("widersprüchlich" in g for g in aus.stand["uebersprungen_gruende"])
    # passt die Einheit, gilt das Logbuch (hier: total -> darf fallen)
    aus.s.logbuch._stand[eid].update(state_class="total", einheit="kWh")
    await _export(hass, entry, **_kw(eid, t, 3, modus="ueberschreiben"))
    assert aus.stand["entitaeten_uebersprungen"] == 0 and aus.stand["gleich"] == 3


def test_04_logik() -> None:
    m = {"summe": True, "mittel": False, "kreis": False, "einheit": "kWh"}
    k = dict(meta=m, state_class=None, einheit_zustand=None, entitaet_vorhanden=False, lzs_art="letzter",
             lzs_einheit="kWh", neu_anlegen=True)
    e = lg.einordnen(**k, gemerkt={"state_class": "total_increasing", "einheit": "Wh"})
    assert e.art is None and "widersprüchlich" in e.grund
    e = lg.einordnen(**k, gemerkt={"state_class": "measurement", "einheit": "kWh"})
    assert e.art is None and "widersprüchlich" in e.grund
    e = lg.einordnen(**k, gemerkt={"state_class": "measurement", "einheit": "kWh"}, art_unbekannt="zaehler")
    assert e.art == lg.ART_SUMME and e.steigend and "Vorgabe" in e.hinweis
    assert lg.einordnen(**k).art == lg.ART_SUMME, "ohne Logbuch wie bisher (mit Hinweis)"


async def test_05_ruecksprung_in_der_stunde_aus_rohdaten(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """HA sieht 100 → 0 → 30 → 60 → 105: +105. Aus den Stundenständen allein wären es +5."""
    assert await async_setup_component(hass, "sensor", {})
    t = _basis(10)
    punkte = [(t + timedelta(minutes=2), 100.0), (t + H, 0.0), (t + H + timedelta(minutes=12), 30.0),
              (t + H + timedelta(minutes=23), 60.0), (t + H + timedelta(minutes=54), 105.0),
              (t + 2 * H + timedelta(minutes=13), 110.0)]
    for z, w in punkte:
        _setze(hass, "sensor.vergleich", str(w), z, KWH)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t, t + 3 * H)
    ha = await _zeilen(hass, "sensor.vergleich", t, 3)

    eid = "sensor.nachbau"
    entry, aus, t = await _einrichten(hass, db, eid, [100.0, 105.0, 110.0], sc="total_increasing", einheit="kWh",
                                      t=t)
    db.roh[eid] = [(z, w, None, "wert") for z, w in punkte]
    db.geloescht = t - 2 * H
    await _export(hass, entry, **_kw(eid, t, 3))
    r = await _zeilen(hass, eid, t, 3)
    assert [r[h].sum - r[t].sum for h in sorted(r)] == [ha[h].sum - ha[t].sum for h in sorted(ha)] == [0, 105, 110]
    # ohne Rohdaten (älter als die Rohgrenze): wie bisher aus den Stundenständen
    db.geloescht = t + 3 * H
    await _export(hass, entry, **_kw(eid, t, 3, modus="ueberschreiben"))
    r = await _zeilen(hass, eid, t, 3)
    assert [r[h].sum - r[t].sum for h in sorted(r)] == [0, 5, 10]


def test_05_rohzuwachs_und_ruecksprunge() -> None:
    t = datetime(2026, 12, 20, 10, tzinfo=UTC)
    lauf = lg.RohZuwachs(steigend=True)
    punkte = [(t - timedelta(minutes=5), 100.0, None, "wert"), (t + timedelta(minutes=10), 0.0, None, "wert"),
              (t + timedelta(minutes=50), 95.0, None, "wert"), (t + H + timedelta(minutes=5), 96.0, None, "wert"),
              (t + 2 * H + timedelta(minutes=5), None, None, "ausfall"), (t + 3 * H + timedelta(minutes=1), 97.0,
                                                                            None, "wert")]
    z = lauf.stunden(punkte, t - H, t + 4 * H)
    assert z[t] == (100.0, 95.0, 95.0)                 # Rücksprung erkannt: 0 + 95
    assert z[t + H] == (95.0, 96.0, 1.0)
    assert t + 2 * H not in z and t + 3 * H not in z   # Lücke: Zuwachs unbekannt
    # Stundenstände 100, 95, 96: mit Zuwachs kein Rücksprung, keine Unsicherheit
    stunden = [lg.Stunde(t - H, 100.0, "wert"), lg.Stunde(t, 95.0, "wert"), lg.Stunde(t + H, 96.0, "wert")]
    plan = lg.plan_summe(stunden, {}, "fehlende", zuwachs=z)
    assert [r["sum"] for r in plan.zeilen] == [0.0, 95.0, 96.0] and plan.ruecksprunge == 0
    plan = lg.plan_summe(stunden, {}, "fehlende")
    assert [r["sum"] for r in plan.zeilen] == [0.0, -5.0, -4.0] and plan.ruecksprunge == 1
    # ein Zuwachs, der nicht an die Stände anschließt, wird nicht verwendet
    falsch = {t: (99.0, 95.0, 95.0)}
    assert [r["sum"] for r in lg.plan_summe(stunden, {}, "fehlende", zuwachs=falsch).zeilen] == [0.0, -5.0, -4.0]


def test_05_viele_ruecksprunge_mit_rohdaten_sicher() -> None:
    """Ein stündlicher Zähler springt jede Stunde zurück: ohne Rohdaten unsicher, mit Rohdaten exakt."""
    t = datetime(2026, 12, 1, tzinfo=UTC)
    rng = random.Random(7)
    punkte, stunden, wahr = [], [], []
    summe = 0.0
    letzter = 0.0
    punkte.append((t - timedelta(minutes=1), 0.0, None, "wert"))
    for i in range(48):
        h = t + i * H
        w = 0.0
        punkte.append((h + timedelta(seconds=1), 0.0, None, "wert"))
        summe += 0.0
        for k in range(1, 4):
            w += rng.uniform(0.1, 1.0)
            punkte.append((h + timedelta(minutes=15 * k), round(w, 3), None, "wert"))
        summe += round(w, 3)
        letzter = round(w, 3)
        stunden.append(lg.Stunde(h, letzter, "wert"))
        wahr.append(summe)
    z = lg.RohZuwachs(True).stunden(punkte, t - H, t + 48 * H)
    ohne = lg.plan_summe(stunden, {}, "fehlende")
    assert ohne.unsicher and not ohne.zeilen
    mit = lg.plan_summe(stunden, {}, "fehlende", zuwachs=z)
    assert not mit.unsicher and len(mit.zeilen) == 48
    for r, w in zip(mit.zeilen, wahr):
        assert r["sum"] - mit.zeilen[0]["sum"] == pytest.approx(w - wahr[0], abs=1e-9)


def test_tageszaehler_mit_wenigen_wertstunden_ist_sicher() -> None:
    """PV-Tageszähler im Winter – neue Werte nur 8 Stunden am Tag, Rücksprung um Mitternacht.
    Einmal je 24 Stunden ist nicht „oft“; die Rücksprünge erkennt der Export (Stand unter 90 %)."""
    t = datetime(2026, 11, 21, tzinfo=UTC)
    stunden, wahr, summe, vorher = [], [], 0.0, None
    rng = random.Random(11)
    for tag in range(30):
        stand = 0.0
        for h in range(8, 16):
            stand = round(stand + rng.uniform(0.05, 0.6), 3)
            z = t + timedelta(days=tag, hours=h)
            summe += stand if vorher is None or stand < 0.9 * vorher else stand - vorher
            if vorher is None:
                summe = 0.0
            vorher = stand
            stunden.append(lg.Stunde(z, stand, "wert"))
            wahr.append(summe)
    plan = lg.plan_summe(stunden, {}, "fehlende")
    assert plan.ruecksprunge == 29 and not plan.unsicher
    assert [r["sum"] for r in plan.zeilen] == pytest.approx(wahr, abs=1e-9)
    # ein stündlicher Zähler bleibt unsicher (siehe test_05_viele_ruecksprunge_mit_rohdaten_sicher)


# ------------------------------------------------------------------ P2

async def test_06_einheitenklasse_wie_ha(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    assert await async_setup_component(hass, "sensor", {})
    t = _basis(9)
    _setze(hass, "sensor.ref_co", "22", t, {"unit_of_measurement": "ppm", "device_class": "carbon_monoxide",
                                           "state_class": "measurement"})
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t, t + H)
    eid = "sensor.kopie_co"
    entry, aus, t = await _einrichten(hass, db, eid, [22.0], einheit="ppm", t=t, device_class="carbon_monoxide")
    await _export(hass, entry, **_kw(eid, t, 1))
    meta = await get_instance(hass).async_add_executor_job(
        lambda: statistics.get_metadata(hass, statistic_ids={"sensor.ref_co", eid}))
    assert meta[eid][1]["unit_class"] == meta["sensor.ref_co"][1]["unit_class"] == "carbon_monoxide"


def test_06_meta_wie_ha_fuer_alle_einheiten() -> None:
    from homeassistant.components.sensor import recorder as sr

    for dc, konv in sr.UNIT_CONVERTERS.items():
        for einheit in konv.VALID_UNITS:
            assert a._meta_neu("sensor.x", lg.ART_MITTEL, einheit, str(dc))["unit_class"] == \
                sr._get_unit_class(dc, einheit), (dc, einheit)


async def test_07_abbruch_zeigt_teilweise_geschriebenes(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                        monkeypatch) -> None:
    eid = "sensor.abbruch"
    entry, aus, t = await _einrichten(hass, db, eid, [float(i) for i in range(1002)])
    alt, getroffen = aus._recorder_abwarten, asyncio.Event()

    async def haengt(inst):
        await alt(inst)
        getroffen.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(aus, "_recorder_abwarten", haengt)
    await aus.starten(a.angaben_pruefen(_kw(eid, t, 1002)))
    await asyncio.wait_for(getroffen.wait(), 20)
    assert await aus.abbrechen()
    assert len(await _zeilen(hass, eid, t, 1002)) == 1000
    s = aus.stand
    assert (s["zustand"], s["stunden_geschrieben"], s["stunden_ungeprueft"], s["statistik_neu"]) == (
        "abgebrochen", 0, 1000, 1)
    assert [p["art"] for p in s["protokoll"]] == ["ungeprueft"]


async def test_07_neustart_zaehlt_teil_einmal(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    eid = "sensor.teil"
    entry, aus, t = await _einrichten(hass, db, eid, [float(i) for i in range(1002)])
    alt, getroffen = aus._recorder_abwarten, asyncio.Event()

    async def haengt(inst):
        await alt(inst)
        getroffen.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(aus, "_recorder_abwarten", haengt)
    await aus.starten(a.angaben_pruefen(_kw(eid, t, 1002)))
    await asyncio.wait_for(getroffen.wait(), 20)
    await aus.stoppen()
    neu = a.Ausgeber(hass, aus.s, aus.entry_id)
    await neu.fortsetzen()
    await neu._task
    s = neu.stand
    assert len(await _zeilen(hass, eid, t, 1002)) == 1002
    assert (s["zustand"], s["stunden_geschrieben"], s["stunden_ungeprueft"], s["schon_da"], s["statistik_neu"]) == (
        "fertig", 2, 1000, 1000, 1)


async def test_09_spaet_geladenes_logbuch_wird_abgewartet(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                         monkeypatch) -> None:
    monkeypatch.setattr(a, "EXPORT_LOGBUCH_TAKT_S", 0.01)
    monkeypatch.setattr(a, "EXPORT_LOGBUCH_WARTEN_S", 10)
    db.register["sensor.z"] = (802, "mittel", "W")
    eid = "sensor.a"
    entry, aus, t = await _einrichten(hass, db, eid, [7.0])
    db.stunden("sensor.z", t, [9.0])
    lb = aus.s.logbuch
    stand = dict(lb._stand)
    lb._bereit, lb._stand = False, {}

    async def laden():
        await asyncio.sleep(0.2)
        lb._stand = {**stand, "sensor.z": {"state_class": "measurement", "einheit": "W"}}
        lb._bereit = True

    lade = asyncio.create_task(laden())
    await _export(hass, entry, **_kw("sensor.*", t, 1))
    await lade
    assert len(await _zeilen(hass, eid, t, 1)) == len(await _zeilen(hass, "sensor.z", t, 1)) == 1
    assert aus.stand["entitaeten_uebersprungen"] == 0 and aus.stand["zustand"] == "fertig"


async def test_09_dauerhaft_fehlendes_logbuch_blockiert_nicht(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                             monkeypatch) -> None:
    monkeypatch.setattr(a, "EXPORT_LOGBUCH_TAKT_S", 0.01)
    monkeypatch.setattr(a, "EXPORT_LOGBUCH_WARTEN_S", 0.1)
    eid = "sensor.ohne_lb"
    entry, aus, t = await _einrichten(hass, db, eid, [7.0])
    lb = aus.s.logbuch
    lb._bereit, lb._stand = False, {}
    await _export(hass, entry, **_kw(eid, t, 1))
    assert aus.stand["zustand"] == "fertig" and aus.stand["entitaeten_uebersprungen"] == 1
    assert any("nicht geladen" in h for h in aus.stand["hinweise"])



async def test_09_keine_wartezeit_fuer_bekannte_entitaeten(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                          monkeypatch) -> None:
    """Braucht keine Entität das Logbuch (HA kennt alle), wird nicht gewartet – auch wenn es fehlt."""
    monkeypatch.setattr(a, "EXPORT_LOGBUCH_WARTEN_S", 3600)
    eid = "sensor.bekannt"
    _setze(hass, eid, "5", _basis(2000), {"unit_of_measurement": "W", "state_class": "measurement"})
    entry, aus, t = await _einrichten(hass, db, eid, [7.0])
    aus.s.logbuch._bereit, aus.s.logbuch._stand = False, {}
    await asyncio.wait_for(_export(hass, entry, **_kw(eid, t, 1)), 20)
    assert aus.stand["zustand"] == "fertig" and aus.stand["stunden_geschrieben"] == 1


async def test_10_leer_geschriebene_grenzen_werden_geprueft(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    eid = "sensor.grenzen"
    entry, aus, t = await _einrichten(hass, db, eid, [10.0])
    await _ha_schreiben(hass, eid, "W", False, [{"start": t, "mean": 10.0, "min": 0.0, "max": 20.0}])
    with pytest.raises(a.Konflikt):
        await aus._nachpruefen(get_instance(hass), eid, [{"start": t, "mean": 10.0, "min": None, "max": None}])
    await aus._nachpruefen(get_instance(hass), eid, [{"start": t, "mean": 10.0, "min": 0.0, "max": 20.0}])


# ------------------------------------------------------------------ P3

async def test_11_nicht_sensoren_gleich_gezaehlt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    db.register.update({"switch.x": (811, "letzter", None), "binary_sensor.y": (812, "letzter", None)})
    eid = "sensor.a"
    entry, aus, t = await _einrichten(hass, db, eid, [1.0])
    for neu in (True, False):
        v = await _vorschau(hass, zeitraum="von_bis", von=t, bis=t + H, filter="alle", neu_anlegen=neu)
        assert v["nicht_statistikfaehig"] == 2, neu
        assert not {e for e in v["uebersprungen_liste"] if not e.startswith("sensor.")}, neu


async def test_12_ohne_daten_mit_zaehlern_und_ohne_angelegt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    eid = "sensor.leer"
    entry, aus, t = await _einrichten(hass, db, eid, [(4.0, "unveraendert"), None, None], sc="total_increasing",
                                      einheit="kWh")
    await _export(hass, entry, **_kw(eid, t, 3))
    s = aus.stand
    assert (s["entitaeten_ohne_daten"], s["unveraendert_ausgelassen"], s["luecken"], s["statistik_neu"]) == (1, 1, 2, 0)
    assert s["protokoll"] == [], "kein „angelegt“ ohne geschriebene Stunde"


async def test_13_fortschritt_ohne_ganze_liste(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    eid = "sensor.s0"
    entry, aus, t = await _einrichten(hass, db, eid, [2.0])
    aus.s._register.update({f"switch.q{i}": (1000 + i, "letzter", None) for i in range(800)})
    plan_saves, stand_saves = [], []

    async def plan_s(obj):
        plan_saves.append(len(obj["entitaeten"]))

    async def stand_s(obj):
        assert "entitaeten" not in obj
        stand_saves.append(obj)

    monkeypatch.setattr(aus._store, "async_save", plan_s)
    monkeypatch.setattr(aus._store_stand, "async_save", stand_s)
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + H, filter="alle")
    assert plan_saves == [801], "Plan mit Entitätenliste einmal je Lauf"
    # nach jeder gelesenen Entität und am Ende, nicht mehr nach jeder übersprungenen (siehe
    # test_absturz_beim_ueberspringen in test_ausgeben_0159.py)
    assert any(x["stand"]["entitaet"] == 1 and x["zaehler"]["entitaeten_fertig"] == 1 for x in stand_saves)
    assert stand_saves[-1]["stand"]["entitaet"] == 801 and stand_saves[-1]["zustand"] == "fertig"
    assert len(stand_saves) < 50


async def test_13_plan_alter_form_wird_fortgesetzt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Ein Plan aus einer älteren Fassung (Fortschritt im Plan selbst, kein eigener Fortschritts-Store) läuft weiter."""
    eid = "sensor.alt_plan"
    entry, aus, t = await _einrichten(hass, db, eid, [3.0, 4.0])
    plan = await aus.planen(a.angaben_pruefen(_kw(eid, t, 2)))
    del plan["angaben"]["art_unbekannt"]
    alt_zaehler = [k for k in a.ZAEHLER if k not in ("konflikte", "stunden_ungeprueft")]
    plan.update(stand={"entitaet": 0, "gesichert": -1}, zaehler=dict.fromkeys(alt_zaehler, 0), protokoll=[],
                zustand="laeuft")
    await aus._store.async_save(plan)
    neu = a.Ausgeber(hass, aus.s, aus.entry_id)
    await neu.fortsetzen()
    await neu._task
    assert neu.stand["zustand"] == "fertig" and neu.stand["stunden_geschrieben"] == 2


# ------------------------------------------------------------------ Grenzen

async def test_ortszeit_an_der_umstellung_braucht_offset(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    for zeit in ("2026-03-29T02:30:00", "2026-10-25T02:00:00"):
        with pytest.raises(ValueError, match="mit Zeitzone"):
            a.angaben_pruefen({"von": zeit})
    assert a.angaben_pruefen({"von": "2026-10-25T02:00:00+01:00"})["von"].isoformat() == "2026-10-25T01:00:00+00:00"
    assert a.angaben_pruefen({"von": "2026-03-29T03:00:00"})["von"].isoformat() == "2026-03-29T01:00:00+00:00"
    assert a.angaben_pruefen({"von": "2026-12-20T00:00:00"})["von"].isoformat() == "2026-12-19T23:00:00+00:00"


async def test_art_unbekannt_ohne_muster(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    eid = "sensor.a"
    entry, aus, t = await _einrichten(hass, db, eid, [1.0])
    with pytest.raises(ServiceValidationError):
        await _vorschau(hass, **_kw("*", t, 1, art_unbekannt="messwert"))
    with pytest.raises(ServiceValidationError):
        await _vorschau(hass, **_kw("sensor.*", t, 1, art_unbekannt="messwert"))
    v = await _vorschau(hass, **_kw(eid, t, 1, art_unbekannt="messwert"))
    assert v["geeignet"] == 1
