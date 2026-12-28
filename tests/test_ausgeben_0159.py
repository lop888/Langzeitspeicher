"""Export: Ein kaputter Sensor hält den Lauf nicht mehr an; weniger Abfragen am db-server; Vorschau begrenzt."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
import random
from types import SimpleNamespace

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs import ausgeben as a, ausgeben_logik as lg
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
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
from test_einlesen_ha import _setze

H = timedelta(hours=1)
M = timedelta(minutes=1)


async def _sensoren(hass, db, n, stunden=4):
    t = _basis(30)
    eids = [f"sensor.s{i}" for i in range(n)]
    for e in eids:
        _setze(hass, e, "5", t, W)
    entry = await _start(hass, db)
    for e in eids:
        db.stunden(e, t, [float(i) for i in range(stunden)])
    kw = dict(zeitraum="von_bis", von=t, bis=t + stunden * H, filter="nur_auswahl", auswahl=eids)
    return entry, eids, t, kw


def _kaputt(monkeypatch, db, eids, fehler=KeyError("Unsinn")):
    echt = db.werte

    async def werte(eid, *args):
        if eid in eids:
            raise fehler
        return await echt(eid, *args)

    monkeypatch.setattr(db, "werte", werte)


async def test_ein_kaputter_sensor_haelt_den_lauf_nicht_an(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                          monkeypatch) -> None:
    entry, eids, t, kw = await _sensoren(hass, db, 4)
    _kaputt(monkeypatch, db, {eids[1]})
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["zustand"], stand["entitaeten_fertig"], stand["entitaeten_fehler"]) == ("konflikte", 3, 1)
    assert "1 Entität" in stand["fehler"]
    assert [p for p in stand["protokoll"] if p["art"] == "fehler" and p["entity_id"] == eids[1] and "KeyError" in p["text"]]
    for i, e in enumerate(eids):
        assert len(await _ha_lesen(hass, e, t, t + 4 * H)) == (0 if i == 1 else 4)


async def test_mehrere_nacheinander_beenden_den_lauf(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    entry, eids, _t, kw = await _sensoren(hass, db, 6)
    _kaputt(monkeypatch, db, set(eids[1:]))
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fehler" and "KeyError" in stand["fehler"]
    assert stand["entitaeten_fertig"] == 1 and stand["entitaeten_fehler"] == 2


async def test_ungeeignete_dazwischen_verdecken_die_folge_nicht(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                               monkeypatch) -> None:
    """Trifft der Fehler alle, endet der Lauf auch dann bald, wenn zwischen den Sensoren Schalter liegen."""
    t = _basis(30)
    eids = []
    for i in range(6):
        eids += [f"sensor.s{i}", f"switch.s{i}"]
        _setze(hass, f"sensor.s{i}", "5", t, W)
        _setze(hass, f"switch.s{i}", "on", t, {})
    entry = await _start(hass, db)
    _kaputt(monkeypatch, db, set(eids))
    aus = entry.runtime_data.ausgeber
    gesehen = []
    echt = aus._rechnen

    async def rechnen(inst, eid, *args):
        gesehen.append(eid)
        return await echt(inst, eid, *args)

    monkeypatch.setattr(aus, "_rechnen", rechnen)
    # Reihenfolge abwechselnd (sonst stünden alle Sensoren vor den Schaltern)
    planen = aus.planen

    async def abwechselnd(p):
        plan = await planen(p)
        plan["entitaeten"] = sorted(plan["entitaeten"], key=lambda e: (e.split(".")[1], e))
        return plan

    monkeypatch.setattr(aus, "planen", abwechselnd)
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + 4 * H, filter="nur_auswahl", auswahl=eids)
    assert aus.stand["zustand"] == "fehler" and "KeyError" in aus.stand["fehler"]
    assert len(set(gesehen)) == 3 and aus.stand["nicht_statistikfaehig"] >= 2


async def test_ungeeignete_ohne_pause_und_speichern(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    """Auf der Test-HA kosteten 1.577 Entitäten ohne Statistik rund zwei Minuten – je eine Pause für den nicht
    gefragten db-server und eine Datei."""
    t = _basis(30)
    eids = ["sensor.a", "sensor.z", *(f"switch.s{i:02}" for i in range(40))]
    for e in eids:
        _setze(hass, e, "on" if e.startswith("switch") else "5", t, {} if e.startswith("switch") else W)
    entry = await _start(hass, db)
    for e in eids[:2]:
        db.stunden(e, t, [1.0, 2.0])
    aus = entry.runtime_data.ausgeber
    gespeichert = pausen = 0
    speichern, schlafen = aus._sofort_speichern, a.asyncio.sleep
    monkeypatch.setattr(a, "EXPORT_PAUSE_S", 0.00123)

    async def zaehlt():
        nonlocal gespeichert
        gespeichert += 1
        await speichern()

    async def schlaf(s, *args):
        nonlocal pausen
        pausen += s == 0.00123
        return await schlafen(s, *args)

    monkeypatch.setattr(aus, "_sofort_speichern", zaehlt)
    monkeypatch.setattr(a.asyncio, "sleep", schlaf)
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + 2 * H, filter="nur_auswahl", auswahl=eids)
    stand = aus.stand
    assert (stand["zustand"], stand["nicht_statistikfaehig"], stand["entitaeten_fertig"]) == ("fertig", 40, 2)
    assert gespeichert <= 8 and pausen <= 10, (gespeichert, pausen)       # vorher 46 und 50


async def test_absturz_beim_ueberspringen(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    """Der gespeicherte Stand darf ein paar Sekunden alt sein. Nach einem Absturz geht es dort weiter – jede
    Entität zählt am Ende genau einmal, nichts wird doppelt geschrieben."""
    t = _basis(30)
    eids = [*(f"number.n{i}" for i in range(6)), "sensor.a", *(f"switch.s{i}" for i in range(6)), "sensor.ohne_ziel"]
    for e in eids:
        _setze(hass, e, "5", t, W if e == "sensor.a" else {})
    entry = await _start(hass, db)
    db.stunden("sensor.a", t, [1.0, 2.0])
    aus = entry.runtime_data.ausgeber
    monkeypatch.setattr(a, "EXPORT_SPEICHERN_S", 0)
    staende = []
    speichern = aus._store_stand.async_save

    async def merken(daten):
        staende.append(copy.deepcopy(daten))
        await speichern(daten)

    monkeypatch.setattr(aus._store_stand, "async_save", merken)
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + 2 * H, filter="nur_auswahl", auswahl=eids)
    ganz = {k: aus.stand[k] for k in a.ZAEHLER}
    assert (ganz["nicht_statistikfaehig"], ganz["entitaeten_fertig"], ganz["entitaeten_uebersprungen"]) == (12, 1, 1)
    mitten = [x for x in staende if x["zustand"] == "laeuft" and x["teil"] is None]
    assert len({x["stand"]["entitaet"] for x in mitten}) == 15      # 0 bis 14
    for x in mitten:
        await speichern(x)                                          # so lag die Datei beim Absturz
        neu = a.Ausgeber(hass, aus.s, aus.entry_id)
        await neu.fortsetzen()
        await neu._task
        jetzt = {k: neu.stand[k] for k in a.ZAEHLER}
        if x["zaehler"]["entitaeten_fertig"]:
            assert jetzt == ganz, x["stand"]
        else:       # vor dem Sensor abgestürzt: Seine Stunden stehen schon da
            assert (jetzt["schon_da"], jetzt["stunden_geschrieben"]) == (2, 0), x["stand"]
            assert {k: v for k, v in jetzt.items() if k.startswith(("entitaeten", "nicht_st"))} == {
                k: v for k, v in ganz.items() if k.startswith(("entitaeten", "nicht_st"))}
        assert neu.stand["zustand"] == "fertig" and len(await _ha_lesen(hass, "sensor.a", t, t + 2 * H)) == 2


async def test_grenze_der_rohdaten_nicht_je_entitaet(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    entry, _eids, _t, kw = await _sensoren(hass, db, 5)
    n = 0
    echt = db.import_grenzen

    async def grenzen():
        nonlocal n
        n += 1
        return await echt()

    monkeypatch.setattr(db, "import_grenzen", grenzen)
    await _export(hass, entry, **kw)
    assert entry.runtime_data.ausgeber.stand["entitaeten_fertig"] == 5 and n == 1


async def test_nach_einer_wiederholung_wieder_laeuft(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    entry, _eids, _t, kw = await _sensoren(hass, db, 1)
    aus = entry.runtime_data.ausgeber
    gesehen = []
    echt = aus._entitaet

    async def entitaet(*args):
        gesehen.append(aus.stand["zustand"])
        return await echt(*args)

    monkeypatch.setattr(aus, "_entitaet", entitaet)
    db.werte_fehler = 1
    await _export(hass, entry, **kw)
    assert gesehen == ["laeuft", "laeuft"]


async def test_vorschau_hoert_nach_der_zeit_auf(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    _entry, _eids, _t, kw = await _sensoren(hass, db, 5)
    monkeypatch.setattr(a, "EXPORT_VORSCHAU_S", 0)
    v = await _vorschau(hass, **kw)
    assert v["geeignet"] == 5 and v["gerechnet"]["entitaeten"] == 1
    assert any("ersten 1 von 5" in h for h in v["hinweise"])
    monkeypatch.setattr(a, "EXPORT_VORSCHAU_S", 60)
    v = await _vorschau(hass, **kw)
    assert v["gerechnet"]["entitaeten"] == 5 and not any("Durchgerechnet" in h for h in v["hinweise"])


async def test_zwei_fehlende_stunden_lesen_nicht_alles_dazwischen(recorder_mock, hass: HomeAssistant,
                                                                db: ExportDB) -> None:
    """Sieben Tage stehen schon in HA, nur die 3. und die 160. Stunde fehlen."""
    n = 168
    t = _basis(n + 6)
    _setze(hass, "sensor.s", "5", t, W)
    fehlt = (3, 160)
    await _ha_schreiben(hass, "sensor.s", "W", False, [
        {"start": t + i * H, "mean": float(i), "min": float(i), "max": float(i)} for i in range(n) if i not in fehlt])
    entry = await _start(hass, db)
    db.stunden("sensor.s", t, [float(i) for i in range(n)])
    db.roh["sensor.s"] = [(t + i * H + m * M, float(i), None, "wert") for i in range(n) for m in (1, 31)]
    db.aufrufe.clear()
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + n * H, filter="nur_auswahl", auswahl=["sensor.s"])
    da = await _ha_lesen(hass, "sensor.s", t, t + n * H)
    assert len(da) == n
    for i in fehlt:     # in der ersten Minute galt noch der Wert der Stunde davor
        z = da[t + i * H]
        assert (z["min"], z["max"]) == (i - 1, i) and z["mean"] == pytest.approx(i - 1 / 60)
    roh = [(bis - von) for _e, von, bis, stufe in db.aufrufe if stufe == "roh"]
    assert len(roh) == 2 and sum(roh, timedelta(0)) == 4 * H        # früher 7 Abfragen über 159 Stunden


async def test_luecke_am_ende_des_fensters(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Lücke in der letzten gesuchten Stunde, der nächste Wert kommt Stunden später: Der alte galt weiter."""
    t = _basis(30)
    _setze(hass, "sensor.s", "10", t, W)
    entry = await _start(hass, db)
    db.stunden("sensor.s", t, [10.0, 20.0])
    db.stunden("sensor.s", t + 5 * H, [30.0])
    db.luecken = [(t + H + 20 * M, t + H + 27 * M)]
    db.roh["sensor.s"] = [(t + 5 * M, 10.0, None, "wert"), (t + H + 10 * M, 20.0, None, "wert"),
                          (t + H + 20 * M, None, None, "keine_daten"), (t + 5 * H + 30 * M, 30.0, None, "wert")]
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + 2 * H, filter="nur_auswahl", auswahl=["sensor.s"])
    da = await _ha_lesen(hass, "sensor.s", t, t + 2 * H)
    assert da[t + H]["mean"] == pytest.approx((10 * 10 + 50 * 20) / 60)     # früher nur die Zeit bis zur Lücke


async def test_luecke_ueber_das_ende_des_fensters_hinaus(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Die Lücke reicht in die nächste Stunde: Die Zeile, die werte() dort an den Anfang setzt, entscheidet nichts."""
    t = _basis(30)
    _setze(hass, "sensor.s", "10", t, W)
    entry = await _start(hass, db)
    db.stunden("sensor.s", t, [10.0, 20.0])
    db.luecken = [(t + H + 50 * M, t + 2 * H + 10 * M)]
    db.roh["sensor.s"] = [(t + 5 * M, 10.0, None, "wert"), (t + H + 10 * M, 20.0, None, "wert"),
                          (t + H + 50 * M, None, None, "keine_daten"), (t + 5 * H + 30 * M, 30.0, None, "wert")]
    await _export(hass, entry, zeitraum="von_bis", von=t, bis=t + 2 * H, filter="nur_auswahl", auswahl=["sensor.s"])
    da = await _ha_lesen(hass, "sensor.s", t, t + 2 * H)
    assert da[t + H]["mean"] == pytest.approx((10 * 10 + 50 * 20) / 60)


def test_strecken() -> None:
    t = datetime(2026, 12, 1, tzinfo=UTC)
    tag = timedelta(hours=24)
    alle = [t + i * H for i in range(200)]
    assert lg.rohstrecken([t + 5 * H, t + 190 * H], alle, t, tag) == [(t + 4 * H, t + 6 * H), (t + 189 * H, t + 191 * H)]
    assert lg.rohstrecken([t + 5 * H, t + 20 * H], alle, t, tag) == [(t + 4 * H, t + 21 * H)]
    # vor der zweiten Stunde lange still: Die Kette reicht zurück bis zum letzten Wert
    assert lg.rohstrecken([t + 5 * H, t + 190 * H], [t + 5 * H, t + 190 * H], t, tag) == [(t + 4 * H, t + 191 * H)]


async def test_messwerte_wie_alles_am_stueck_gerechnet(monkeypatch) -> None:
    """3.000 Zufallsfälle: Der Export liest nur die nötigen Strecken, in Fenstern, mit den eigenen Lücken- und
    Ausfallzeilen am Fensteranfang – und kommt auf dasselbe wie eine Rechnung über alle Rohzeilen am Stück."""
    monkeypatch.setattr(a, "EXPORT_PAUSE_S", 0)
    verglichen = 0
    for saat in range(3000):
        z = random.Random(saat)
        monkeypatch.setattr(a, "EXPORT_ROH_FENSTER_H", z.choice([1, 2, 5, 24]))
        verglichen += await _vergleich(z)
    assert verglichen > 8000


async def _vergleich(z: random.Random) -> int:
    t = (dt_util.utcnow() - timedelta(days=11)).replace(minute=0, second=0, microsecond=0)
    ende = t + 240 * H
    luecken, p = [], []
    b = t
    for _ in range(z.randint(0, 5)):        # Lücken überlappen sich nie
        b += z.randint(60, 60 * 60) * M
        luecken.append((b, b + z.randint(6, 300) * M))
        b = luecken[-1][1]
    zeit = t + z.randint(0, 600) * M
    while zeit < ende:
        art = z.random()
        if not any(b <= zeit < e for b, e in luecken):
            p.append((zeit, float(z.randint(0, 5)), None, "wert") if art < .85 else
                     (zeit, None, None, "ausfall") if art < .95 else (zeit, None, "text", "wert"))
        zeit += z.choice([3, 20, 70, 300, 1500]) * M
    p = sorted(p + [(b, None, None, "keine_daten") for b, _e in luecken], key=lambda x: x[0])
    mit_wert = sorted({x[0].replace(minute=0) for x in p if x[1] is not None})
    if not mit_wert:
        return 0
    noetig = sorted(z.sample(mit_wert, z.randint(1, min(6, len(mit_wert)))))
    ganz = lg.RohLauf(luecken)
    soll = ganz.stunden(p, t - H, ende)
    daten = ExportDB()
    daten.roh["sensor.s"], daten.luecken, daten.geloescht = p, luecken, t - 2 * H
    aus = a.Ausgeber.__new__(a.Ausgeber)
    aus.s, aus._roh_grenze, aus._luecken = SimpleNamespace(db=daten), None, None
    minmax, mittel = await aus._messwert_roh("sensor.s", noetig, mit_wert)
    for h in noetig:
        if h == mit_wert[0] and h not in minmax:
            continue        # vor dem allerersten Wert ist nichts bekannt: Der Export nimmt das Mittel aus lzs
        assert minmax.get(h) == soll.get(h) and mittel.get(h) == ganz.mittel.get(h), (h, luecken, noetig)
    return len(noetig)


def test_luecke_macht_unbekanntes_nicht_bekannt() -> None:
    """Beginnt das Lesen mitten in einer Datenlücke, ist offen, ob vorher ein Wert galt: kein Ergebnis statt eines
    Mittels, dem die Zeit bis zum ersten Wert fehlt."""
    t = datetime(2026, 12, 1, tzinfo=UTC)
    luecke = [(t - 20 * M, t + 10 * M)]
    zeilen = [(t, None, None, "keine_daten"), (t + H + 30 * M, 5.0, None, "wert"), (t + 2 * H + 30 * M, 7.0, None, "wert")]
    lauf = lg.RohLauf(luecke)
    assert lauf.stunden(zeilen, t, t + 3 * H) == {t + 2 * H: (5.0, 7.0)}        # früher auch die Stunde davor
    # nach einem Ausfall steht dagegen fest, dass kein Wert galt
    lauf = lg.RohLauf(luecke)
    assert lauf.stunden([(t, None, None, "ausfall"), *zeilen], t, t + 3 * H)[t + H] == (5.0, 5.0)
