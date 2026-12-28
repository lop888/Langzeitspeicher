"""Export in die HA-Langzeitstatistik – mit echtem Recorder (SQLite) und
nachgebildetem db-server (werte() liefert, was die Tests vorgeben).

Die Gegenprobe gegen HA selbst steht in test_ausgeben_gegen_ha.py.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import os
import time

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder import get_instance, statistics
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from test_einlesen_ha import ImportDB, _setze
from test_integration import _einrichten

H = timedelta(hours=1)
W = {"unit_of_measurement": "W", "state_class": "measurement"}
KWH = {"unit_of_measurement": "kWh", "state_class": "total_increasing"}


class ExportDB(ImportDB):
    """ImportDB plus werte(): Stundenwerte, Tageswerte und Rohzeilen, wie die Tests sie vorgeben."""

    version_server = 18
    mit_werte = True

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.version = 18
        self.h: dict[str, dict[datetime, tuple]] = {}
        self.roh: dict[str, list[tuple]] = {}
        self.luecken: list[tuple[datetime, datetime]] = []      # Datenlücken (Beginn, Ende)
        self.werte_fehler = 0        # so viele werte()-Aufrufe scheitern mit Verbindungsfehler
        self.werte_kaputt = 0        # ... mit einem anderen Fehler
        self.aufrufe: list[tuple] = []

    def stunden(self, eid: str, t0: datetime, werte: list, status: str = "wert") -> None:
        """Stunden ab t0: Zahl = Wert, None = keine Daten, ("x", status) = Wert mit Status."""
        d = self.h.setdefault(eid, {})
        for i, w in enumerate(werte):
            if w is None:
                continue
            d[t0 + i * H] = w if isinstance(w, tuple) else (w, status)

    async def datenluecken(self, von, bis):
        self._pruefen()
        return [(a, b) for a, b in self.luecken if b > von and b < bis]

    async def werte(self, eid, von, bis, stufe):
        self._pruefen()
        self.aufrufe.append((eid, von, bis, stufe))
        if self.werte_fehler > 0:
            self.werte_fehler -= 1
            raise ConnectionError("db-server kurz weg")
        if self.werte_kaputt > 0:
            self.werte_kaputt -= 1
            raise KeyError("unerwartet")
        bis = min(bis, dt_util.utcnow())
        d = self.h.get(eid, {})
        aus = []
        if stufe == "60":
            t = von.replace(minute=0, second=0, microsecond=0)
            if t < von:
                t += H
            while t < bis:
                w, st = d.get(t, (None, "keine_daten"))
                aus.append((t, w, None, st))
                t += H
        elif stufe == "tag":
            t = von.replace(hour=0, minute=0, second=0, microsecond=0)
            if t < von:
                t += timedelta(days=1)
            while t < bis:
                tag = [w for z, (w, _s) in d.items() if t <= z < t + timedelta(days=1) and w is not None]
                aus.append((t, tag[-1] if tag else None, None, "wert" if tag else "keine_daten"))
                t += timedelta(days=1)
        elif stufe == "roh":
            alle = self.roh.get(eid, [])
            aus = [p for p in alle if von <= p[0] < bis]
            # wie das echte werte() (_luecken in SQL 018): Läuft zu Beginn des Fensters schon eine Datenlücke oder ein
            # Ausfall, steht dort eine eigene Zeile dafür
            davor = [p for p in alle if p[0] < von and p[3] != "keine_daten"]
            if davor and davor[-1][3] == "ausfall":
                aus.insert(0, (von, None, None, "ausfall"))
            if any(b < von < e for b, e in self.luecken):
                aus.insert(0, (von, None, None, "keine_daten"))
        else:
            raise ValueError(stufe)
        return aus


@pytest.fixture
def db():
    return ExportDB()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def _export_an(monkeypatch):
    # 0.1.65: Die Grenze des Exports ist die volle Stunde. Springt sie um, während ein Test seine Welt aufbaut, erwartet er
    # eine Stunde zu wenig (volle Reihe vom 25.12.2026, 22:00 Uhr). Kurz davor deshalb warten, bis sie vorbei ist.
    rest = 3600 - time.time() % 3600
    if rest < 40:
        time.sleep(rest + 1)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_PAUSE_S", 0)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_WARTEN_S", 0.01)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_NACHLESEN_S", 0.01)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_NACHLESEN_VERSUCHE", 3)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_LOGBUCH_WARTEN_S", 0.2)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_LOGBUCH_TAKT_S", 0.01)


async def _start(hass: HomeAssistant, db: ExportDB, **optionen):
    """Einrichten und den Startbestand ausliefern: Erst damit stehen die Entitäten im lzs-Register."""
    entry = await _einrichten(hass, db, **optionen)
    await entry.runtime_data.schreiber.leeren()
    return entry


def _basis(stunden_zurueck: int = 30) -> datetime:
    return (dt_util.utcnow() - timedelta(hours=stunden_zurueck)).replace(minute=0, second=0, microsecond=0)


def _meta(eid: str, einheit: str | None, summe: bool) -> dict:
    return {"statistic_id": eid, "source": "recorder", "name": None, "unit_of_measurement": einheit,
            "has_sum": summe, "mean_type": StatisticMeanType.NONE if summe else StatisticMeanType.ARITHMETIC,
            "unit_class": {"kWh": "energy", "W": "power"}.get(einheit)}


async def _ha_schreiben(hass: HomeAssistant, eid: str, einheit: str | None, summe: bool, zeilen: list[dict]) -> None:
    statistics.async_import_statistics(hass, _meta(eid, einheit, summe), [dict(z) for z in zeilen])
    await async_wait_recording_done(hass)


async def _ha_lesen(hass: HomeAssistant, eid: str, von: datetime, bis: datetime) -> dict[datetime, dict]:
    d = await get_instance(hass).async_add_executor_job(
        lambda: statistics.statistics_during_period(hass, von, bis, {eid}, "hour", None,
                                                    {"mean", "min", "max", "state", "sum", "last_reset"}))
    return {datetime.fromtimestamp(r["start"], UTC): r for r in d.get(eid, [])}


async def _export(hass, entry, **angaben) -> dict:
    antwort = await hass.services.async_call(DOMAIN, "export_starten", angaben, blocking=True, return_response=True)
    await entry.runtime_data.ausgeber._task
    return antwort


async def _vorschau(hass, **angaben) -> dict:
    return await hass.services.async_call(DOMAIN, "export_vorschau", angaben, blocking=True, return_response=True)


# --------------------------------------------------------------- Messwert

async def test_mittel_nur_fehlende_stunden(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    await _ha_schreiben(hass, "sensor.p", "W", False, [
        {"start": t0, "mean": 1.0, "min": 0.5, "max": 1.5},
        {"start": t0 + H, "mean": 99.0, "min": 98.0, "max": 100.0},      # weicht von lzs ab, bleibt aber
        {"start": t0 + 5 * H, "mean": 6.0, "min": 6.0, "max": 6.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0, (None, "ausfall"), (3.0, "unveraendert"), 6.0, 7.0])

    v = await _vorschau(hass, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.p"], unveraendert=True)
    assert (v["entitaeten"], v["geeignet"], v["mittel"], v["summe"]) == (1, 1, 1, 0)
    assert v["gerechnet"]["stunden_schreiben"] == 3 and v["gerechnet"]["schon_da"] == 3
    assert v["gerechnet"]["luecken"] >= 1
    assert len(await _ha_lesen(hass, "sensor.p", t0, t0 + 10 * H)) == 3, "Vorschau schreibt nichts"

    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.p"],
                  unveraendert=True)
    da = await _ha_lesen(hass, "sensor.p", t0, t0 + 10 * H)
    assert sorted(da) == [t0, t0 + H, t0 + 2 * H, t0 + 4 * H, t0 + 5 * H, t0 + 6 * H]     # Ausfall-Stunde fehlt
    assert da[t0 + H]["mean"] == 99.0 and da[t0 + H]["min"] == 98.0                        # unverändert
    assert (da[t0 + 2 * H]["mean"], da[t0 + 2 * H]["min"], da[t0 + 2 * H]["max"]) == (3.0, None, None)
    assert (da[t0 + 4 * H]["mean"], da[t0 + 4 * H]["min"], da[t0 + 4 * H]["max"]) == (3.0, 3.0, 3.0)
    assert da[t0 + 6 * H]["mean"] == 7.0
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig" and stand["fortschritt"] == 100.0
    assert (stand["stunden_geschrieben"], stand["schon_da"], stand["entitaeten_fertig"]) == (3, 3, 1)
    assert stand["statistik_neu"] == 0 and stand["stunden_ueberschrieben"] == 0

    # zweiter Lauf: nichts mehr zu tun
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.p"],
                  unveraendert=True)
    stand = entry.runtime_data.ausgeber.stand
    assert stand["stunden_geschrieben"] == 0 and stand["schon_da"] == 6
    assert await _ha_lesen(hass, "sensor.p", t0, t0 + 10 * H) == da


async def test_stunden_ohne_neuen_wert_nur_auf_wunsch(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Vorgabe: "unveraendert"-Stunden (lzs führt den letzten Wert weiter) werden nicht geschrieben."""
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    _setze(hass, "sensor.e", "120", t0, KWH)
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [{"start": t0, "state": 100.0, "sum": 0.0},
                                                         {"start": t0 + 4 * H, "state": 104.0, "sum": 4.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, (1.0, "unveraendert"), (1.0, "unveraendert"), 2.0])
    db.stunden("sensor.e", t0, [100.0, 101.0, (101.0, "unveraendert"), 103.0, 104.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 5 * H, filter="nur_auswahl", auswahl=["sensor.p", "sensor.e"])
    v = await _vorschau(hass, **kw)
    assert v["gerechnet"]["unveraendert_ausgelassen"] == 3 and v["gerechnet"]["stunden_schreiben"] == 4
    assert any("ohne neuen Wert" in h for h in v["hinweise"])
    await _export(hass, entry, **kw)
    assert sorted(await _ha_lesen(hass, "sensor.p", t0, t0 + 5 * H)) == [t0, t0 + 3 * H]
    e = await _ha_lesen(hass, "sensor.e", t0, t0 + 5 * H)
    assert sorted(e) == [t0, t0 + H, t0 + 3 * H, t0 + 4 * H]
    # die Summe stimmt über die ausgelassene Stunde hinweg (kein Zuwachs darin)
    assert [(e[h]["state"], e[h]["sum"]) for h in sorted(e)] == [(100.0, 0.0), (101.0, 1.0), (103.0, 3.0), (104.0, 4.0)]
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["unveraendert_ausgelassen"], stand["stunden_geschrieben"], stand["abweichungen"]) == (3, 4, 0)
    # auf Wunsch kommen sie dazu
    await _export(hass, entry, unveraendert=True, **kw)
    assert sorted(await _ha_lesen(hass, "sensor.p", t0, t0 + 5 * H)) == [t0 + i * H for i in range(4)]
    e = await _ha_lesen(hass, "sensor.e", t0, t0 + 5 * H)
    assert (e[t0 + 2 * H]["state"], e[t0 + 2 * H]["sum"]) == (101.0, 1.0)
    assert entry.runtime_data.ausgeber.stand["stunden_geschrieben"] == 3


async def test_laufende_und_vorige_stunde_bleiben_ha(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(4)
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0, 4.0, 5.0])          # bis in die laufende Stunde
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0 - H, t0 + 6 * H)
    assert sorted(da) == [t0, t0 + H, t0 + 2 * H]                   # t0+3 = vorige, t0+4 = laufende Stunde
    # 'bis' in der Zukunft wird auf dieselbe Grenze gekürzt
    v = await _vorschau(hass, zeitraum="von_bis", von=t0, bis=t0 + 100 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    assert v["zeitraum"]["bis"] == (t0 + 3 * H).isoformat()
    with pytest.raises(ServiceValidationError):
        await _vorschau(hass, zeitraum="seit", von=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.p"])


async def test_minmax_aus_rohdaten(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(10)
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.geloescht = t0 - 2 * H                                       # Rohdaten ab hier vollständig
    db.stunden("sensor.p", t0, [4.0, 6.0, 2.5])
    db.roh["sensor.p"] = [(t0 - timedelta(minutes=30), 3.0, None, "wert"),
                          (t0 + timedelta(minutes=20), 5.0, None, "wert"),
                          (t0 + timedelta(minutes=80), 9.0, None, "wert"),
                          (t0 + timedelta(minutes=100), 4.0, None, "wert")]   # Stunde 2 ohne Rohzeile
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0, t0 + 3 * H)
    assert (da[t0]["min"], da[t0]["max"]) == (3.0, 5.0)            # 3 galt zu Stundenbeginn
    assert (da[t0 + H]["min"], da[t0 + H]["max"]) == (4.0, 9.0)
    assert (da[t0 + 2 * H]["min"], da[t0 + 2 * H]["max"]) == (None, None)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["mit_minmax"], stand["ohne_minmax"]) == (2, 1)


async def test_minmax_nicht_vor_der_rohgrenze_und_abschaltbar(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(10)
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.geloescht = t0 + 2 * H                                       # Rohdaten erst ab Stunde 2 sicher
    db.stunden("sensor.p", t0, [4.0, 6.0, 2.0, 3.0])
    db.roh["sensor.p"] = [(t0 + i * H + timedelta(minutes=10), float(i), None, "wert") for i in range(4)]
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 4 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0, t0 + 4 * H)
    assert [da[t0 + i * H]["min"] for i in range(4)] == [None, None, None, 2.0]   # Stunde 2: Startwert unbekannt
    assert all(a[3] != "roh" or a[1] >= t0 + 2 * H for a in db.aufrufe), "nie Rohdaten vor der Grenze lesen"

    # zweite Entität ohne Minimum/Maximum: keine Rohabfrage
    _setze(hass, "sensor.q", "5", t0, W)
    await hass.async_block_till_done()
    await entry.runtime_data.schreiber.leeren()
    db.stunden("sensor.q", t0, [4.0, 6.0])
    db.aufrufe.clear()
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.q"],
                  minmax=False)
    assert not [a for a in db.aufrufe if a[3] == "roh"]


# --------------------------------------------------------------- Zähler

async def test_zaehler_luecke_schliesst_und_vorhandenes_bleibt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.e", "120", t0, KWH)
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [
        {"start": t0, "state": 100.0, "sum": 1000.0},
        {"start": t0 + H, "state": 101.0, "sum": 1001.0},
        {"start": t0 + 5 * H, "state": 110.0, "sum": 1010.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, [100.0, 101.0, 103.0, (103.0, "unveraendert"), 106.0, 110.0, 112.0])
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.e"], unveraendert=True)
    da = await _ha_lesen(hass, "sensor.e", t0, t0 + 8 * H)
    assert [(da[t0 + i * H]["state"], da[t0 + i * H]["sum"]) for i in range(6)] == [
        (100.0, 1000.0), (101.0, 1001.0), (103.0, 1003.0), (103.0, 1003.0), (106.0, 1006.0), (110.0, 1010.0)]
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_geschrieben"], stand["abweichungen"], stand["nicht_geschrieben"]) == (3, 0, 0)
    # Stunde 6 liegt hinter der letzten HA-Zeile: HA führt den Zähler selbst weiter und hat danach noch
    # keine eigene Zeile – zurückgestellt statt mit ungewissem Anschluss geschrieben
    assert t0 + 6 * H not in da and stand["ohne_anschluss"] == 1
    assert [p["art"] for p in stand["protokoll"]] == ["ohne_anschluss"]
    # sobald HA seine nächste Zeile geschrieben hat, schließt auch diese Stunde an
    spaeter = t0 + 20 * H
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [{"start": spaeter, "state": 120.0, "sum": 1020.0}])
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 7 * H, filter="nur_auswahl", auswahl=["sensor.e"])
    da = await _ha_lesen(hass, "sensor.e", t0, t0 + 8 * H)
    assert (da[t0 + 6 * H]["state"], da[t0 + 6 * H]["sum"]) == (112.0, 1012.0)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_geschrieben"], stand["ohne_anschluss"], stand["abweichungen"]) == (1, 0, 0)


async def test_zaehler_historie_vor_neuer_ha_datenbank(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """HA-Datenbank neu: HA zählt seit Stunde 4 ab 0 – die Historie davor hängt rückwärts daran."""
    t0 = _basis()
    _setze(hass, "sensor.e", "120", t0, KWH)
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [
        {"start": t0 + 4 * H, "state": 108.0, "sum": 0.0},
        {"start": t0 + 5 * H, "state": 110.0, "sum": 2.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, [100.0, 101.0, 103.0, 106.0, 108.0, 110.0])
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.e"])
    da = await _ha_lesen(hass, "sensor.e", t0, t0 + 8 * H)
    assert [da[t0 + i * H]["sum"] for i in range(6)] == [-8.0, -7.0, -5.0, -2.0, 0.0, 2.0]
    # Zuwachs je Stunde, wie HA ihn zeigt, stimmt über die Nahtstelle hinweg
    assert [da[t0 + i * H]["sum"] - da[t0 + (i - 1) * H]["sum"] for i in range(1, 6)] == [1.0, 2.0, 3.0, 2.0, 2.0]


async def test_zaehler_anker_vor_und_nach_dem_zeitraum(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.e", "120", t0, KWH)
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [
        {"start": t0, "state": 100.0, "sum": 50.0},
        {"start": t0 + 6 * H, "state": 112.0, "sum": 62.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, [100.0, 101.0, 103.0, 106.0, 108.0, 110.0, 112.0])
    await _export(hass, entry, zeitraum="von_bis", von=t0 + 2 * H, bis=t0 + 4 * H, filter="nur_auswahl",
                  auswahl=["sensor.e"])
    da = await _ha_lesen(hass, "sensor.e", t0, t0 + 8 * H)
    assert sorted(da) == [t0, t0 + 2 * H, t0 + 3 * H, t0 + 6 * H]
    assert (da[t0 + 2 * H]["sum"], da[t0 + 3 * H]["sum"]) == (53.0, 56.0)
    assert entry.runtime_data.ausgeber.stand["abweichungen"] == 0


async def test_zaehler_abweichung_wird_gemeldet_nicht_geschrieben(recorder_mock, hass: HomeAssistant,
                                                                  db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.e", "120", t0, KWH)
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [
        {"start": t0, "state": 100.0, "sum": 0.0},
        {"start": t0 + 3 * H, "state": 130.0, "sum": 5.0}])         # HA: +5, lzs: +30
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, [100.0, 110.0, 120.0, 130.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 4 * H, filter="nur_auswahl", auswahl=["sensor.e"])
    v = await _vorschau(hass, **kw)
    assert v["gerechnet"]["abweichungen"] == 1 and v["gerechnet"]["nicht_geschrieben"] == 2
    assert v["abweichungen_liste"][0]["differenz"] == 25.0
    await _export(hass, entry, **kw)
    assert sorted(await _ha_lesen(hass, "sensor.e", t0, t0 + 4 * H)) == [t0, t0 + 3 * H]
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["abweichungen"], stand["nicht_geschrieben"], stand["stunden_geschrieben"]) == (1, 2, 0)
    assert stand["protokoll"][0]["art"] == "abweichung" and stand["protokoll"][0]["entity_id"] == "sensor.e"
    # auf ausdrücklichen Wunsch trotzdem
    await _export(hass, entry, bei_abweichung="schreiben", **kw)
    da = await _ha_lesen(hass, "sensor.e", t0, t0 + 4 * H)
    assert [da[t0 + i * H]["sum"] for i in range(4)] == [0.0, 10.0, 20.0, 5.0]


async def test_ueberschreiben_mit_sicherung(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    reset = t0 - 100 * H
    _setze(hass, "sensor.e", "120", t0, KWH)
    _setze(hass, "sensor.p", "5", t0, W)
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [
        {"start": t0, "state": 100.0, "sum": 10.0, "last_reset": reset},
        {"start": t0 + H, "state": 999.0, "sum": 909.0, "last_reset": reset},      # falscher Wert in HA
        {"start": t0 + 2 * H, "state": 104.0, "sum": 14.0, "last_reset": reset},
        {"start": t0 + 3 * H, "state": 107.0, "sum": 17.0, "last_reset": reset}])   # HA läuft weiter
    await _ha_schreiben(hass, "sensor.p", "W", False, [
        {"start": t0, "mean": 1.0, "min": 0.0, "max": 2.0},
        {"start": t0 + H, "mean": 50.0, "min": 40.0, "max": 60.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, [100.0, 102.0, 104.0])
    db.stunden("sensor.p", t0, [1.0, 2.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.e", "sensor.p"])
    antwort = await _export(hass, entry, modus="ueberschreiben", **kw)
    e = await _ha_lesen(hass, "sensor.e", t0, t0 + 3 * H)
    assert [(e[t0 + i * H]["state"], e[t0 + i * H]["sum"]) for i in range(3)] == [(100.0, 10.0), (102.0, 12.0),
                                                                                (104.0, 14.0)]
    assert e[t0 + H]["last_reset"] == reset.timestamp(), "last_reset bleibt beim Überschreiben"
    p = await _ha_lesen(hass, "sensor.p", t0, t0 + 3 * H)
    assert (p[t0 + H]["mean"], p[t0 + H]["min"], p[t0 + H]["max"]) == (2.0, None, None)
    assert (p[t0]["mean"], p[t0]["min"]) == (1.0, 0.0)             # gleich: nicht angefasst
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_ueberschrieben"], stand["gleich"], stand["stunden_geschrieben"]) == (2, 3, 0)
    # Sicherung: genau die überschriebenen Stunden mit ihren alten Werten
    pfad = antwort["sicherung"]
    assert pfad == stand["sicherung"] and os.path.isfile(pfad)
    zeilen = [json.loads(z) for z in open(pfad, encoding="utf-8").read().splitlines()]
    assert {(z["statistic_id"], z["start"]) for z in zeilen} == {("sensor.e", (t0 + H).isoformat()),
                                                                 ("sensor.p", (t0 + H).isoformat())}
    alt_e = next(z for z in zeilen if z["statistic_id"] == "sensor.e")
    assert (alt_e["state"], alt_e["sum"], alt_e["last_reset"]) == (999.0, 909.0, reset.isoformat())
    alt_p = next(z for z in zeilen if z["statistic_id"] == "sensor.p")
    assert (alt_p["mean"], alt_p["min"], alt_p["max"]) == (50.0, 40.0, 60.0)
    # ohne Überschreiben gibt es keine Sicherung
    antwort = await _export(hass, entry, **kw)
    assert antwort["sicherung"] is None


# --------------------------------------------------------------- Einordnen / neu anlegen

async def test_statistik_neu_anlegen(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    _setze(hass, "sensor.e", "120", t0, KWH)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0])
    db.stunden("sensor.e", t0, [100.0, 103.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p", "sensor.e"])
    v = await _vorschau(hass, neu_anlegen=False, **kw)
    assert v["geeignet"] == 0 and v["uebersprungen"] == 2
    v = await _vorschau(hass, **kw)
    assert (v["geeignet"], v["statistik_neu"], v["mittel"], v["summe"]) == (2, 2, 1, 1)
    await _export(hass, entry, **kw)
    # Der Zähler lebt in HA, HA hat aber noch keine eigene Zeile: zurückgestellt, nichts angelegt
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["statistik_neu"], stand["ohne_anschluss"], stand["stunden_geschrieben"]) == (1, 2, 2)
    assert not await _ha_lesen(hass, "sensor.e", t0, t0 + 2 * H)
    # ausdrücklich ohne Anschluss schreiben: beginnt bei 0 wie eine neue HA-Statistik
    await _export(hass, entry, bei_abweichung="schreiben", **kw)
    meta = await get_instance(hass).async_add_executor_job(
        lambda: statistics.get_metadata(hass, statistic_ids={"sensor.p", "sensor.e"}))
    mp, me = meta["sensor.p"][1], meta["sensor.e"][1]
    assert (mp["source"], mp["unit_of_measurement"], mp["has_sum"], mp["mean_type"], mp["unit_class"]) == (
        "recorder", "W", False, StatisticMeanType.ARITHMETIC, "power")
    assert (me["unit_of_measurement"], me["has_sum"], me["mean_type"], me["unit_class"]) == (
        "kWh", True, StatisticMeanType.NONE, "energy")
    e = await _ha_lesen(hass, "sensor.e", t0, t0 + 2 * H)
    assert [(e[t0 + i * H]["state"], e[t0 + i * H]["sum"]) for i in range(2)] == [(100.0, 0.0), (103.0, 3.0)]
    assert entry.runtime_data.ausgeber.stand["statistik_neu"] == 1


async def test_zaehler_einer_verschwundenen_entitaet_beginnt_bei_null(recorder_mock, hass: HomeAssistant,
                                                                      db: ExportDB) -> None:
    """Die Entität gibt es nicht mehr, HA führt nichts weiter: Die Reihe darf frei bei 0 beginnen."""
    t0 = _basis()
    db.register["sensor.alt_e"] = (905, "letzter", "kWh")
    await _ha_schreiben(hass, "sensor.alt_e", "kWh", True, [{"start": t0 - 50 * H, "state": 1.0, "sum": 7.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.alt_e", t0, [100.0, 103.0])
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl",
                  auswahl=["sensor.alt_e"])
    e = await _ha_lesen(hass, "sensor.alt_e", t0, t0 + 2 * H)
    # hängt vorwärts an der alten HA-Zeile (Stand 1 -> 100: +99)
    assert [(e[t0 + i * H]["state"], e[t0 + i * H]["sum"]) for i in range(2)] == [(100.0, 106.0), (103.0, 109.0)]
    assert entry.runtime_data.ausgeber.stand["ohne_anschluss"] == 0


async def test_metadaten_einer_vorhandenen_statistik_bleiben(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    await _ha_schreiben(hass, "sensor.p", "W", False, [{"start": t0, "mean": 1.0}])

    def lesen():
        return statistics.get_metadata(hass, statistic_ids={"sensor.p"})["sensor.p"]

    vorher = await get_instance(hass).async_add_executor_job(lesen)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0])
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    assert await get_instance(hass).async_add_executor_job(lesen) == vorher


async def test_uebersprungen_mit_grund(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.einheit", "5", t0, {"unit_of_measurement": "kW", "state_class": "measurement"})
    _setze(hass, "sensor.ohne_klasse", "5", t0, {"unit_of_measurement": "W"})
    _setze(hass, "sensor.text", "abc", t0)
    _setze(hass, "sensor.gut", "5", t0, W)
    await _ha_schreiben(hass, "sensor.einheit", "W", False, [{"start": t0, "mean": 1.0}])    # HA führt W, lzs kW
    entry = await _start(hass, db)
    for eid in ("sensor.einheit", "sensor.ohne_klasse", "sensor.text", "sensor.gut"):
        db.stunden(eid, t0, [1.0, 2.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.*"])
    v = await _vorschau(hass, **kw)
    assert v["geeignet"] == 1
    assert "Einheit" in v["uebersprungen_liste"]["sensor.einheit"]
    assert "state_class" in v["uebersprungen_liste"]["sensor.ohne_klasse"]
    assert "sensor.text" in v["uebersprungen_liste"]
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["entitaeten_fertig"], stand["entitaeten_uebersprungen"]) == (1, 3)
    # Übersprungene je Grund gezählt (mit Beispielen), nicht einzeln im Protokoll
    assert sum(stand["uebersprungen_gruende"].values()) == 3
    beispiele = {e for u in entry.runtime_data.ausgeber.plan["uebersprungen"].values() for e in u["beispiele"]}
    assert beispiele == {"sensor.einheit", "sensor.ohne_klasse", "sensor.text"}
    assert not [p for p in stand["protokoll"] if p["art"] == "uebersprungen"]
    assert sorted(await _ha_lesen(hass, "sensor.einheit", t0, t0 + 2 * H)) == [t0]
    assert not await _ha_lesen(hass, "sensor.ohne_klasse", t0, t0 + 2 * H)


async def test_zaehler_als_mittel_in_lzs_wird_abgelehnt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    db.register["sensor.alt"] = (901, "mittel", "kWh")
    await _ha_schreiben(hass, "sensor.alt", "kWh", True, [{"start": t0, "state": 1.0, "sum": 0.0}])
    await _start(hass, db)
    db.stunden("sensor.alt", t0, [1.0, 2.0])
    v = await _vorschau(hass, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.alt"])
    assert v["geeignet"] == 0 and "Zählerstand" in v["uebersprungen_liste"]["sensor.alt"]


async def test_verschwundene_entitaet_kein_nachlauf(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Die Entität gibt es in HA nicht mehr: lzs führt den letzten Wert weiter, der Export nicht."""
    t0 = _basis()
    db.register["sensor.weg"] = (902, "mittel", "W")
    await _ha_schreiben(hass, "sensor.weg", "W", False, [{"start": t0, "mean": 1.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.weg", t0, [1.0, 2.0, (2.0, "unveraendert"), 3.0, (3.0, "unveraendert"), (3.0, "unveraendert")])
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.weg"],
                  unveraendert=True)
    assert sorted(await _ha_lesen(hass, "sensor.weg", t0, t0 + 8 * H)) == [t0, t0 + H, t0 + 2 * H, t0 + 3 * H]
    assert entry.runtime_data.ausgeber.stand["nachlauf"] == 2


async def test_nicht_verfuegbarer_zaehler_gilt_als_fortgefuehrt(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Zähler gerade "unavailable" (ohne Attribute): HA führt ihn später weiter – kein offenes Ende."""
    t0 = _basis()
    db.register["sensor.e"] = (906, "letzter", "kWh")
    hass.states.async_set("sensor.e", "unavailable")
    await _ha_schreiben(hass, "sensor.e", "kWh", True, [{"start": t0, "state": 100.0, "sum": 0.0}])
    entry = await _start(hass, db)
    db.stunden("sensor.e", t0, [100.0, 101.0, 102.0])
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.e"])
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_geschrieben"], stand["ohne_anschluss"]) == (0, 2)
    assert sorted(await _ha_lesen(hass, "sensor.e", t0, t0 + 3 * H)) == [t0]


async def test_filter_und_fehler_entitaeten(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    for eid in ("sensor.a", "sensor.b", "sensor.c"):
        _setze(hass, eid, "5", t0, W)
    db.register["sensor.a#f1g"] = (950, "letzter", None)           # Fehler-Entität: nie exportieren
    db.register["sensor.c"] = (951, "mittel", "W")                 # früher gespeichert, heute "Nie senden"
    entry = await _start(hass, db, nie_senden=["sensor.c"])
    assert "sensor.a#f1g" in entry.runtime_data.schreiber._register
    for eid in ("sensor.a", "sensor.b", "sensor.c"):
        db.stunden(eid, t0, [1.0])
    v = await _vorschau(hass, zeitraum="von_bis", von=t0, bis=t0 + H)
    assert v["entitaeten"] == 2, "Regeln: ohne Nie-senden, ohne Fehler-Entität, ohne eigene Entitäten"
    v = await _vorschau(hass, zeitraum="von_bis", von=t0, bis=t0 + H, filter="alle", ausschluss=["sensor.b"])
    assert v["entitaeten"] == 2 and v["geeignet"] == 2, "alle: auch sensor.c, nie die Fehler-Entität"
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + H, ausschluss=["sensor.a"])
    assert not await _ha_lesen(hass, "sensor.a", t0, t0 + H)
    assert await _ha_lesen(hass, "sensor.b", t0, t0 + H)


# --------------------------------------------------------------- Zeitraum "alles"

async def test_alles_beginnt_beim_aeltesten_wert(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(24 * 500)                                           # gut 16 Monate zurück
    _setze(hass, "sensor.p", "5", dt_util.utcnow() - H, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0])
    db.stunden("sensor.p", t0 + 24 * 400 * H, [4.0])
    v = await _vorschau(hass, filter="nur_auswahl", auswahl=["sensor.p"])
    assert v["zeitraum"]["von"] is None and v["gerechnet"]["stunden_schreiben"] == 4
    assert v["gerechnet"]["je_entitaet"]["sensor.p"]["von"] == t0.replace(hour=0).isoformat()
    await _export(hass, entry, filter="nur_auswahl", auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0 - 24 * H, dt_util.utcnow())
    assert sorted(da) == [t0, t0 + H, t0 + 2 * H, t0 + 24 * 400 * H]
    # Zeitraum "bis": ebenfalls ab dem ältesten Wert
    v = await _vorschau(hass, zeitraum="bis", bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p"],
                        modus="ueberschreiben")
    assert v["gerechnet"]["gleich"] == 2 and v["gerechnet"]["stunden_schreiben"] == 0


async def test_entitaet_ohne_daten(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    await _export(hass, entry, filter="nur_auswahl", auswahl=["sensor.p"])
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig" and stand["entitaeten_ohne_daten"] == 1 and stand["stunden_geschrieben"] == 0


# --------------------------------------------------------------- Störungen, Abbruch, Fortsetzen

async def test_db_ausfall_wird_abgewartet(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0])
    db.werte_fehler = 3
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig" and stand["stunden_geschrieben"] == 2 and stand["entitaeten_fertig"] == 1
    assert len(await _ha_lesen(hass, "sensor.p", t0, t0 + 2 * H)) == 2


async def test_anderer_fehler_bricht_nach_versuchen_ab(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0])
    db.werte_kaputt = 99
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fehler" and "KeyError" in stand["fehler"]
    assert db.werte_kaputt == 99 - 5
    assert not await _ha_lesen(hass, "sensor.p", t0, t0 + 2 * H)
    # der Betrieb läuft weiter, ein neuer Export ist möglich
    db.werte_kaputt = 0
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    assert entry.runtime_data.ausgeber.stand["zustand"] == "fertig"


async def test_abbrechen_und_kein_zweiter_lauf(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    for i in range(3):
        _setze(hass, f"sensor.p{i}", "5", t0, W)
    entry = await _start(hass, db)
    for i in range(3):
        db.stunden(f"sensor.p{i}", t0, [1.0, 2.0])
    aus = entry.runtime_data.ausgeber
    halt = asyncio.Event()
    echt = db.werte

    async def langsam(eid, von, bis, stufe):
        if eid == "sensor.p1":
            await halt.wait()
        return await echt(eid, von, bis, stufe)

    db.werte = langsam
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p*"])
    await hass.services.async_call(DOMAIN, "export_starten", kw, blocking=True, return_response=True)
    for _ in range(200):
        if aus.stand.get("entitaeten_fertig") == 1:
            break
        await asyncio.sleep(0.01)
    assert aus.laeuft and aus.stand["entitaeten_fertig"] == 1
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "export_starten", kw, blocking=True, return_response=True)
    r = await hass.services.async_call(DOMAIN, "export_abbrechen", {}, blocking=True, return_response=True)
    assert r == {"abgebrochen": True} and aus.stand["zustand"] == "abgebrochen"
    assert len(await _ha_lesen(hass, "sensor.p0", t0, t0 + 2 * H)) == 2      # Geschriebenes bleibt
    assert not await _ha_lesen(hass, "sensor.p1", t0, t0 + 2 * H)
    r = await hass.services.async_call(DOMAIN, "export_abbrechen", {}, blocking=True, return_response=True)
    assert r == {"abgebrochen": False}


async def test_fortsetzen_nach_neustart(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Entladen mitten im Lauf, neu laden: Es geht bei der unterbrochenen Entität weiter."""
    t0 = _basis()
    for i in range(3):
        _setze(hass, f"sensor.p{i}", "5", t0, W)
    entry = await _start(hass, db)
    for i in range(3):
        db.stunden(f"sensor.p{i}", t0, [1.0, 2.0])
    halt = asyncio.Event()
    echt = db.werte

    async def langsam(eid, von, bis, stufe):
        if eid == "sensor.p1" and not halt.is_set():
            await halt.wait()
        return await echt(eid, von, bis, stufe)

    db.werte = langsam
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p*"])
    await hass.services.async_call(DOMAIN, "export_starten", kw, blocking=True, return_response=True)
    aus = entry.runtime_data.ausgeber
    for _ in range(200):
        if aus.stand.get("entitaeten_fertig") == 1:
            break
        await asyncio.sleep(0.01)
    plan_id = aus.plan["id"]
    from unittest.mock import patch

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    halt.set()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    aus = entry.runtime_data.ausgeber
    assert aus.plan["id"] == plan_id
    await aus._task
    assert aus.stand["zustand"] == "fertig" and aus.stand["entitaeten_fertig"] == 3
    for i in range(3):
        assert len(await _ha_lesen(hass, f"sensor.p{i}", t0, t0 + 2 * H)) == 2
    # ein fertiger Lauf startet nach dem nächsten Neustart nicht erneut
    db.aufrufe.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert not entry.runtime_data.ausgeber.laeuft and entry.runtime_data.ausgeber.stand["zustand"] == "fertig"
    assert not db.aufrufe


async def test_pruefung_nach_dem_schreiben(recorder_mock, hass: HomeAssistant, db: ExportDB, monkeypatch) -> None:
    """Kommt beim Recorder nichts an, zählt der Export nichts als geschrieben und endet mit Fehler."""
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0])
    monkeypatch.setattr(statistics, "async_import_statistics", lambda *a, **k: None)
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fehler" and "nach dem Schreiben" in stand["fehler"]
    assert stand["stunden_geschrieben"] == 0 and stand["entitaeten_fertig"] == 0


async def test_langsamer_recorder_wird_abgewartet(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                   monkeypatch) -> None:
    """Der Recorder hat den Schreibauftrag schon aus der Warteschlange genommen, schreibt aber noch:
    Der Export wartet, statt zu früh nachzulesen (kein Fehlversuch, richtige Zählung)."""
    import time

    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0])
    echt = statistics.import_statistics
    aufrufe = []

    def langsam(*a, **k):
        aufrufe.append(1)
        time.sleep(0.3)
        return echt(*a, **k)

    async def sofort() -> None:
        """So verhält sich async_block_till_done, wenn die Warteschlange gerade leer aussieht."""

    monkeypatch.setattr(statistics, "import_statistics", langsam)
    monkeypatch.setattr(get_instance(hass), "async_block_till_done", sofort)
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_VERSUCHE", 1)
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.p"])
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig", stand.get("fehler")
    assert stand["stunden_geschrieben"] == 2 and len(aufrufe) == 1


# --------------------------------------------------------------- Zufall: was immer gelten muss

def erwartet_ueberschreiben(entitaeten: dict) -> int:
    """Messwert-Stunden, die HA und lzs beide haben (dort stehen in HA absichtlich andere Werte)."""
    return sum(len(in_ha & in_lzs) for z, _w, _s, in_lzs, in_ha in entitaeten.values() if not z)


async def viele_aufbauen(hass: HomeAssistant, db: ExportDB, saat: int, n_h: int = 40, stand_bekannt: bool = False) -> tuple:
    """Viele Entitäten mit zufälligen Lücken in HA und in lzs. Rückgabe: (Eintrag, Entitäten, HA vorher, t0, Grenze).

    stand_bekannt: lzs hat die Stunden um jeden Rücksprung eines Zählers. Fehlen sie, weiß niemand, wie weit er davor noch
    kam – der Export meldet dann eine Abweichung und schreibt dort nichts."""
    import random

    from custom_components.lzs.ausgeben_logik import delta, exportgrenze

    zufall = random.Random(saat)
    t0 = _basis(n_h - 3)                       # die Reihe reicht bis in die laufende Stunde
    grenze = exportgrenze(dt_util.utcnow())
    entitaeten = {}
    for i in range(14):
        zaehler = i % 2 == 0
        eid = f"sensor.{'z' if zaehler else 'm'}{i}"
        vorhanden = zufall.random() < 0.7      # gibt es die Entität noch in HA?
        if vorhanden:
            _setze(hass, eid, "1", t0, KWH if zaehler else W)
        else:
            db.register[eid] = (700 + i, "letzter" if zaehler else "mittel", "kWh" if zaehler else "W")
        # wahre Stundenreihe: Wert und ob lzs / HA die Stunde hat
        wahr, w = [], zufall.uniform(10, 500)
        ruecksprung = zufall.randrange(5, n_h) if zaehler and zufall.random() < 0.5 else None
        for k in range(n_h):
            if zaehler:
                w = zufall.uniform(0, 2) if k == ruecksprung else w + zufall.choice([0.0, zufall.uniform(0.1, 5)])
            else:
                w = zufall.uniform(-20, 3000)
            wahr.append(round(w, 3))
        # Summen, wie HA sie über die ganze Reihe gerechnet hätte
        summen, s = [], zufall.uniform(0, 1000)
        for k in range(n_h):
            if k:
                s += delta(wahr[k - 1], wahr[k], True)
            summen.append(s)
        in_lzs = {k for k in range(n_h) if zufall.random() < 0.8}
        if stand_bekannt and ruecksprung is not None:
            in_lzs |= {ruecksprung - 1, ruecksprung}
        in_ha = {k for k in range(n_h) if zufall.random() < 0.45 and t0 + k * H < grenze}
        if vorhanden and zaehler:
            in_ha.add(max(k for k in range(n_h) if t0 + k * H < grenze))     # HA führt den Zähler weiter
        if not in_ha:
            in_ha.add(0)
        db.stunden(eid, t0, [wahr[k] if k in in_lzs else None for k in range(n_h)])
        zeilen = [({"start": t0 + k * H, "state": wahr[k], "sum": summen[k]} if zaehler
                   else {"start": t0 + k * H, "mean": wahr[k] + 1000.0, "min": wahr[k], "max": wahr[k] + 2000.0})
                  for k in sorted(in_ha)]
        await _ha_schreiben(hass, eid, "kWh" if zaehler else "W", zaehler, zeilen)
        entitaeten[eid] = (zaehler, wahr, summen, in_lzs, in_ha)
    entry = await _start(hass, db)
    for eid, (zaehler, wahr, _s, in_lzs, _ha) in entitaeten.items():          # Startbestand ändert nichts daran
        db.h[eid] = {t0 + k * H: (wahr[k], "wert") for k in in_lzs}
    vorher = {eid: await _ha_lesen(hass, eid, t0, t0 + n_h * H) for eid in entitaeten}
    return entry, entitaeten, vorher, t0, grenze


async def viele_pruefen(hass: HomeAssistant, entitaeten: dict, vorher: dict, t0: datetime, grenze: datetime,
                        n_h: int = 40) -> int:
    """Nach dem Export fehlender Stunden: Vorhandenes unverändert, alles aus lzs da, Zähler schließen exakt an.
    Rückgabe: Zahl der neuen Stunden."""
    geschrieben = 0
    for eid, (zaehler, wahr, summen, in_lzs, in_ha) in entitaeten.items():
        nachher = await _ha_lesen(hass, eid, t0, t0 + n_h * H)
        for h, r in vorher[eid].items():
            assert nachher[h] == r, (eid, h, "vorhandene Zeile verändert")
        for h, r in nachher.items():
            k = int((h - t0) / H)
            assert h < grenze, (eid, h, "jenseits der Grenze geschrieben")
            if h in vorher[eid]:
                continue
            geschrieben += 1
            assert k in in_lzs, (eid, h, "Stunde, die lzs gar nicht hat")
            if zaehler:
                assert r["state"] == wahr[k] and r["sum"] == pytest.approx(summen[k], abs=1e-6), (eid, h)
            else:
                assert r["mean"] == wahr[k] and r["min"] is None and r["max"] is None, (eid, h)
        # alles, was lzs hat und HA fehlte, ist jetzt da – außer am offenen Ende eines lebenden Zählers
        fehlt = {k for k in in_lzs if t0 + k * H < grenze and t0 + k * H not in nachher}
        assert not fehlt, (eid, sorted(fehlt))
    return geschrieben


@pytest.mark.parametrize("saat", [11, 12, 13, 14])
async def test_zufall_invarianten(recorder_mock, hass: HomeAssistant, db: ExportDB, saat: int) -> None:
    """Viele Entitäten mit zufälligen Lücken in HA und in lzs. Es muss immer gelten:
    vorhandene HA-Zeilen bleiben unverändert, nichts jenseits der Grenze, nur was lzs wirklich hat,
    Zähler schließen exakt an, und ein zweiter Lauf schreibt nichts mehr."""
    n_h = 40
    entry, entitaeten, vorher, t0, grenze = await viele_aufbauen(hass, db, saat, n_h)
    kw = dict(zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.z*", "sensor.m*"])
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig", stand.get("fehler")
    assert (stand["abweichungen"], stand["unsichere_zaehler"]) == (0, 0), stand["protokoll"]
    geschrieben = await viele_pruefen(hass, entitaeten, vorher, t0, grenze, n_h)
    assert stand["stunden_geschrieben"] == geschrieben and stand["ohne_anschluss"] == 0
    assert geschrieben > 100 and erwartet_ueberschreiben(entitaeten) > 20, "der Test hat wirklich etwas geprüft"

    # zweiter Lauf, auch mit Überschreiben: für Zähler nichts mehr; Messwerte hatten in HA andere Werte
    await _export(hass, entry, **kw)
    assert entry.runtime_data.ausgeber.stand["stunden_geschrieben"] == 0
    await _export(hass, entry, modus="ueberschreiben", **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig" and stand["stunden_geschrieben"] == 0 and stand["abweichungen"] == 0
    erwartet = erwartet_ueberschreiben(entitaeten)
    assert stand["stunden_ueberschrieben"] == erwartet
    for eid, (zaehler, wahr, summen, in_lzs, in_ha) in entitaeten.items():
        nachher = await _ha_lesen(hass, eid, t0, t0 + n_h * H)
        for h, r in nachher.items():
            k = int((h - t0) / H)
            if zaehler:
                assert r["state"] == wahr[k] and r["sum"] == pytest.approx(summen[k], abs=1e-6), (eid, h)
            elif k in in_lzs:
                # überschrieben: Mittel aus lzs; das alte Minimum/Maximum bleibt, weil das neue Mittel dazwischen liegt
                assert (r["mean"], r["min"], r["max"]) == (
                    (wahr[k], wahr[k], wahr[k] + 2000.0) if k in in_ha else (wahr[k], None, None)), (eid, h)
            else:
                assert r["mean"] == wahr[k] + 1000.0, (eid, h, "HA-Zeile ohne lzs-Wert bleibt")
    sicherung = [__import__("json").loads(z) for z in open(stand["sicherung"], encoding="utf-8").read().splitlines()]
    assert len(sicherung) == erwartet and all(z["mean"] is not None for z in sicherung)


# --------------------------------------------------------------- Voraussetzungen

async def test_export_ist_immer_dabei(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """0.1.62: Aktionen und Sensor gibt es in jeder lzs. Von selbst läuft der Export nie los."""
    entry = await _start(hass, db)
    for dienst in ("export_vorschau", "export_starten", "export_abbrechen", "import_vorschau"):
        assert hass.services.has_service(DOMAIN, dienst)
    sensoren = [s for s in hass.states.async_entity_ids("sensor") if s.endswith("_export")]
    assert len(sensoren) == 1 and hass.states.get(sensoren[0]).state == "bereit"
    assert not entry.runtime_data.ausgeber.laeuft and entry.runtime_data.ausgeber.plan is None


async def test_braucht_sql_014_und_verbindung(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    await _start(hass, db)
    db.mit_werte = False
    with pytest.raises(ServiceValidationError, match="014"):
        await _vorschau(hass, zeitraum="seit", von=t0)
    db.mit_werte = True
    db.verbunden = False
    with pytest.raises(ServiceValidationError, match="nicht erreichbar"):
        await _vorschau(hass, zeitraum="seit", von=t0)


async def test_angaben_werden_geprueft(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    import voluptuous as vol

    await _start(hass, db)
    with pytest.raises(ServiceValidationError):
        await _vorschau(hass, zeitraum="von_bis", von=_basis())           # bis fehlt
    with pytest.raises(ServiceValidationError):
        await _vorschau(hass, zeitraum="seit")                            # von fehlt
    with pytest.raises(ServiceValidationError):
        await _vorschau(hass, filter="nur_auswahl")                       # Auswahl fehlt
    with pytest.raises(vol.Invalid):
        await _vorschau(hass, modus="alles")
    with pytest.raises(vol.Invalid):
        await _vorschau(hass, bei_abweichung="egal")
