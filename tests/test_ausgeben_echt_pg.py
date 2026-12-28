"""Export – Gegenprobe gegen Home Assistant mit der ECHTEN Lese-Funktion.

Wie test_ausgeben_gegen_ha.py, aber die lzs-Seite ist nicht nachgerechnet, sondern echt:
PostgreSQL mit TimescaleDB, das volle Schema 001–018, dieselben Zustände als Rohzeilen in
``messung``, verdichtet mit den echten Continuous Aggregates und dem echten Zeitmittel-Job.
Der Export liest über das echte ``werte()`` (als Writer, wie in HA) und muss die aus der
HA-Statistik gelöschten Stunden so wiederherstellen, wie HA sie selbst gerechnet hatte.

Läuft nur mit LZS_PG_HOST (Wegwerf-Instanz, siehe pg_schranke.py) und TimescaleDB.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_ausgeben_echt_pg.py
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import pathlib
import random
import subprocess
from types import SimpleNamespace

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.lzs.ausgeben import Ausgeber
from custom_components.lzs.db import Datenbank, Verbindungsdaten
from test_ausgeben_gegen_ha import _ha_rechnet, _loeschen
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    KWH,
    W,
    ExportDB,
    _export,
    _export_an,
    _ha_lesen,
    _start,
    _vorschau,
    auto_enable_custom_integrations,
)
from test_einlesen_ha import _setze

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB = "lzs_test_export"
S = "lzsexp"
PW = "pw_export_test"
H = timedelta(hours=1)

pytestmark = [
    pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]


def _psql(sql: str | None = None, db: str = DB, datei: pathlib.Path | None = None, **var) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t",
           "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2000:]}")
    return r.stdout.strip()


def q(sql: str) -> str:
    return _psql(f"SET search_path TO {S}, public; SET timezone TO 'UTC'; {sql}")


@pytest.fixture
def datenbank():
    try:
        da = _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres") == "1"
    except Exception:  # noqa: BLE001
        da = False
    if not da:
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb")
    for f in sorted(x.name for x in SQL.glob("0*.sql")):
        _psql(datei=SQL / f, schema=S, writer_pw=PW, reader_pw=PW + "r")
    # die Jobs laufen hier nur von Hand
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    q("UPDATE einstellung SET wert = (date_trunc('day', now(), 'UTC') - INTERVAL '20 days')::text WHERE name = 'start_neu'")
    yield
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")


class EchtDB(ExportDB):
    """Schreiben wie in den anderen Tests (Attrappe), Lesen für den Export über das echte werte()."""

    def __init__(self, echt: Datenbank) -> None:
        super().__init__()
        self.echt = echt
        self.gelesen: dict[str, int] = {}

    async def werte(self, eid, von, bis, stufe):
        self._pruefen()
        zeilen = await self.echt.werte(eid, von, bis, stufe)
        self.gelesen[stufe] = self.gelesen.get(stufe, 0) + len(zeilen)
        return zeilen

    async def datenluecken(self, von, bis):
        return await self.echt.datenluecken(von, bis)

    async def import_grenzen(self):
        return await self.echt.import_grenzen()


def _verdichten(von: datetime, bis: datetime) -> None:
    """Was auf dem db-server die Jobs tun: Stufen auffrischen, Zeitmittel rechnen."""
    for stufe in ("stufe_15", "stufe_60", "stufe_tag"):
        _psql(f"CALL refresh_continuous_aggregate('{S}.{stufe}', '{von.isoformat()}'::timestamptz, "
              f"'{bis.isoformat()}'::timestamptz)")
    for _ in range(40):
        vor = q("SELECT string_agg(name || '=' || wert, ',' ORDER BY name) FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag')")
        _psql(f"CALL {S}.lzs_zeitmittel(0, NULL)")
        if vor == q("SELECT string_agg(name || '=' || wert, ',' ORDER BY name) FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag')"):
            return
    raise AssertionError("lzs_zeitmittel kommt nicht zur Ruhe")


def _nach_lzs(tmp_path: pathlib.Path, eid: str, einheit: str, art: str, punkte: list[tuple[datetime, float]]) -> None:
    q(f"SELECT register_entitaet('{eid}', '{einheit}', '{art}')")
    f = tmp_path / f"{eid}.sql"
    zeilen = ",\n".join(f"('{z.isoformat()}'::timestamptz, entitaet_nummer('{eid}'), {w!r})" for z, w in punkte)
    f.write_text(f"SET search_path TO {S}, public;\nINSERT INTO messung (zeit, entitaet_id, wert_num) VALUES\n{zeilen};\n",
                 encoding="utf-8")
    _psql(datei=f)


def _lebenszeichen(von: datetime, bis: datetime) -> None:
    """Lieferprotokoll, wie die Integration es schreibt: jede Minute eine Zeile ohne Datensätze."""
    q("INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) "
      "SELECT gen_random_uuid(), g + INTERVAL '1 minute', g, g + INTERVAL '1 minute', 0, 0, 0, 0, 'test' "
      f"FROM generate_series('{von.isoformat()}'::timestamptz, '{bis.isoformat()}'::timestamptz, INTERVAL '1 minute') g")


async def _echt_verbinden() -> Datenbank:
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{S}_writer", PW, S), "test_export")
    await d.verbinden()
    await d.schema_pruefen()
    assert d.version == 18 and d.mit_werte and d.mit_import
    return d


@pytest.mark.parametrize("saat", [int(x) for x in os.environ.get("EXPORT_SAATEN", "1,2,3,4,5,6").split(",")])
async def test_export_ueber_echtes_werte_stellt_ha_statistik_wieder_her(
        recorder_mock, hass: HomeAssistant, datenbank, tmp_path, saat: int) -> None:
    zufall = random.Random(1000 + saat)
    stunden_n = 12
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=stunden_n + 3)).replace(minute=0, second=0, microsecond=0)
    ende = t0 + stunden_n * H

    # Zustände wie in test_ausgeben_gegen_ha: Leistung (mit einer Ruhezeit) und Zähler
    # (kleiner Rückgang, ein Rücksprung genau zur vollen Stunde)
    p_punkte: list[tuple[datetime, float]] = []
    e_punkte: list[tuple[datetime, float]] = []
    t = t0 - timedelta(minutes=40)
    e = 500.0
    ruhe = (t0 + 4 * H, t0 + 5 * H + timedelta(minutes=20))
    resets = set(zufall.sample([t0 + i * H for i in range(1, stunden_n)], 1))
    rueckgang_in: set[datetime] = set()
    while t < ende + timedelta(minutes=30):
        if not (ruhe[0] <= t < ruhe[1]):
            p_punkte.append((t, round(zufall.uniform(0, 3000), 1)))
        stunde = t.replace(minute=0, second=0, microsecond=0)
        if zufall.random() < 0.05 and len(rueckgang_in) < 2 and stunde not in rueckgang_in:
            rueckgang_in.add(stunde)
            e = round(e * 0.999, 3)
        else:
            e = round(e + zufall.uniform(0.5, 2), 3)
        e_punkte.append((t, e))
        naechster = t + timedelta(seconds=zufall.randint(120, 1500))
        grenze = stunde + H
        if naechster >= grenze and grenze in resets:
            e = round(zufall.uniform(0, 5), 3)
            e_punkte.append((grenze, e))
            if naechster == grenze:
                naechster += timedelta(seconds=60)
        t = naechster
    for z, eid, w, attrs in sorted([(z, "sensor.p", w, W) for z, w in p_punkte]
                                   + [(z, "sensor.e", w, KWH) for z, w in e_punkte], key=lambda x: (x[0], x[1])):
        _setze(hass, eid, str(w), z, attrs)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0 - H, ende + H)
    wahr_p = await _ha_lesen(hass, "sensor.p", t0, ende)
    wahr_e = await _ha_lesen(hass, "sensor.e", t0, ende)
    stunden = [t0 + i * H for i in range(stunden_n)]
    assert sorted(wahr_p) == stunden and sorted(wahr_e) == stunden, "HA hat jede Stunde gerechnet"

    # dieselben Zustände in das echte lzs-Schema, dann verdichten wie die Jobs auf dem db-server
    inst = get_instance(hass)
    await hass.async_add_executor_job(_nach_lzs, tmp_path, "sensor.p", "W", "mittel", p_punkte)
    await hass.async_add_executor_job(_nach_lzs, tmp_path, "sensor.e", "kWh", "letzter", e_punkte)
    await hass.async_add_executor_job(_lebenszeichen, t0 - 2 * H, jetzt)
    await hass.async_add_executor_job(_verdichten, t0 - timedelta(days=2), ende + H)

    weg = sorted({stunden[0], stunden[1], *zufall.sample(stunden[2:-1], 4)})
    for eid in ("sensor.p", "sensor.e"):
        await inst.async_add_executor_job(_loeschen, hass, eid, weg)

    echt = await _echt_verbinden()
    db = EchtDB(echt)
    try:
        entry = await _start(hass, db)
        kw = dict(zeitraum="von_bis", von=t0, bis=ende, filter="nur_auswahl", auswahl=["sensor.p", "sensor.e"])
        vor = await _vorschau(hass, **kw)
        assert vor["entitaeten"] == 2, vor
        await _export(hass, entry, unveraendert=True, **kw)
        stand = entry.runtime_data.ausgeber.stand
        assert stand["zustand"] == "fertig", stand
        assert (stand["abweichungen"], stand["unsichere_zaehler"]) == (0, 0), stand["protokoll"]
        assert stand["stunden_geschrieben"] == 2 * len(weg), stand
        assert db.gelesen.get("60", 0) >= 2 * stunden_n and db.gelesen.get("roh", 0) > 0, db.gelesen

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
        for a, b in zip(stunden, stunden[1:]):
            assert neu_e[b]["sum"] - neu_e[a]["sum"] == pytest.approx(wahr_e[b]["sum"] - wahr_e[a]["sum"], abs=1e-9)
    finally:
        await echt.schliessen()


async def test_zeitraum_alles_findet_den_beginn_ueber_echte_tageswerte(
        recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Ohne Zeitangabe sucht der Export den Beginn über die Tageswerte von werte(). Mit Daten von vor
    15 Tagen (Rohdaten dort schon gelöschtes Gebiet: nur Stufen) muss er dort anfangen – und die
    Stunden ohne Daten dazwischen bleiben Lücken."""
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    alt = (jetzt - timedelta(days=15)).replace(hour=6, minute=0, second=0, microsecond=0)
    neu = (jetzt - timedelta(hours=6)).replace(minute=0, second=0, microsecond=0)
    punkte = [(alt + timedelta(minutes=10), 100.0), (alt + timedelta(minutes=50), 300.0),
              (alt + H + timedelta(minutes=30), 200.0),
              (neu + timedelta(minutes=15), 50.0), (neu + H + timedelta(minutes=15), 70.0)]
    await hass.async_add_executor_job(_nach_lzs, tmp_path, "sensor.p", "W", "mittel", punkte)
    await hass.async_add_executor_job(_lebenszeichen, alt, alt + 3 * H)
    await hass.async_add_executor_job(_lebenszeichen, neu, jetzt)
    await hass.async_add_executor_job(_verdichten, alt - timedelta(days=2), neu + 3 * H)
    hass.states.async_set("sensor.p", "70.0", W)

    echt = await _echt_verbinden()
    db = EchtDB(echt)
    try:
        entry = await _start(hass, db)
        await _export(hass, entry, zeitraum="alles", filter="nur_auswahl", auswahl=["sensor.p"], minmax=False)
        stand = entry.runtime_data.ausgeber.stand
        assert stand["zustand"] == "fertig", stand
        da = await _ha_lesen(hass, "sensor.p", alt - H, jetzt)
        # geschrieben sind genau die Stunden mit Werten – nichts dazwischen, nichts aufgefüllt
        assert sorted(da) == [alt, alt + H, neu, neu + H], sorted(da)
        erwartet = {z.replace(tzinfo=None).isoformat(sep=" "): float(w) for z, w in (
            zeile.split("|") and (datetime.fromisoformat(zeile.split("|")[0]), zeile.split("|")[1])
            for zeile in q(f"SELECT zeit, wert FROM werte('sensor.p', '{(alt - H).isoformat()}'::timestamptz, "
                           f"now(), '60') WHERE status = 'wert'").splitlines())}
        assert len(erwartet) == 4
        for h, r in da.items():
            assert r["mean"] == pytest.approx(erwartet[h.replace(tzinfo=None).isoformat(sep=" ")], rel=1e-9), h
    finally:
        await echt.schliessen()


async def test_ausfall_mitten_in_der_stunde_wie_ha_sie_rechnet(
        recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Der Ausfall steht nur in der Fehler-Entität (Lücken-Modus „verwerfen“, die Vorgabe). Das Stundenmittel
    der Stufe führt den alten Wert durch den Ausfall weiter; der Export rechnet aus den Rohdaten, wie HA."""
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=8)).replace(minute=0, second=0, microsecond=0)
    m = timedelta(minutes=1)
    werte = [(t0 - 20 * m, 6.51), (t0 + 13 * m + timedelta(seconds=20), 6.14), (t0 + 14 * m, 6.16), (t0 + 32 * m, 6.1),
             (t0 + 47 * m, 6.07), (t0 + H + 2 * m, 5.98), (t0 + 3 * H + 41 * m, 9.0), (t0 + 4 * H + 5 * m, 8.0)]
    ausfaelle = [(t0 - 10 * m, werte[1][0]), (t0 + H + 30 * m, werte[6][0])]
    ereignisse = sorted([(z, str(w)) for z, w in werte] + [(a, "unavailable") for a, _b in ausfaelle])
    for z, w in ereignisse:
        _setze(hass, "sensor.p", w, z, W)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0 - H, t0 + 5 * H)
    wahr = await _ha_lesen(hass, "sensor.p", t0, t0 + 5 * H)
    stunden = [t0, t0 + H, t0 + 3 * H, t0 + 4 * H]
    assert sorted(wahr) == stunden

    def _db() -> None:
        _nach_lzs(tmp_path, "sensor.p", "W", "mittel", werte)
        _nach_lzs(tmp_path, "sensor.p#f1g", "", "letzter",
                  sorted([(a, 1.0) for a, _b in ausfaelle] + [(b, 0.0) for _a, b in ausfaelle]))
        _lebenszeichen(t0 - 2 * H, jetzt)
        _verdichten(t0 - timedelta(days=2), t0 + 6 * H)
    await hass.async_add_executor_job(_db)
    await get_instance(hass).async_add_executor_job(_loeschen, hass, "sensor.p", stunden)

    echt = await _echt_verbinden()
    db = EchtDB(echt)
    try:
        stufe = {dt_util.as_utc(z): w for z, w, _t, st in await echt.werte("sensor.p", t0, t0 + 5 * H, "60") if st == "wert"}
        assert sorted(stufe) == stunden
        assert abs(stufe[t0] - wahr[t0]["mean"]) > 0.05, "sonst prüft der Test nichts"
        entry = await _start(hass, db)
        await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 5 * H, filter="nur_auswahl", auswahl=["sensor.p"])
        assert entry.runtime_data.ausgeber.stand["zustand"] == "fertig"
        neu = await _ha_lesen(hass, "sensor.p", t0, t0 + 5 * H)
        assert sorted(neu) == stunden
        for h in stunden:
            assert neu[h]["mean"] == pytest.approx(wahr[h]["mean"], rel=1e-9), h
            assert (neu[h]["min"], neu[h]["max"]) == (wahr[h]["min"], wahr[h]["max"]), h
    finally:
        await echt.schliessen()


async def test_datenluecke_wie_ha_sie_rechnet(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """lzs lief 20 Minuten nicht, HA schon. Der Wert blieb gleich, also schreibt lzs danach keine Zeile –
    für den Export muss er trotzdem weiter gelten. Beginn und Ende der Lücke wie in werte()."""
    assert await async_setup_component(hass, "sensor", {})
    jetzt = dt_util.utcnow()
    t0 = (jetzt - timedelta(hours=9)).replace(minute=0, second=0, microsecond=0)
    m = timedelta(minutes=1)
    werte = [(t0 + 5 * m, 40.0), (t0 + 50 * m, 41.0), (t0 + 5 * H + 42 * m, 50.0)]
    for z, w in werte:
        _setze(hass, "sensor.p", str(w), z, W)
    await async_wait_recording_done(hass)
    await _ha_rechnet(hass, t0, t0 + 6 * H)
    wahr = await _ha_lesen(hass, "sensor.p", t0, t0 + 6 * H)
    luecke = (t0 + H + 10 * m, t0 + H + 30 * m)

    def _db() -> None:
        _nach_lzs(tmp_path, "sensor.p", "W", "mittel", werte)
        _lebenszeichen(t0 - 2 * H, luecke[0] - m)
        _lebenszeichen(luecke[1], jetzt)
        _verdichten(t0 - timedelta(days=2), t0 + 7 * H)
    await hass.async_add_executor_job(_db)
    await get_instance(hass).async_add_executor_job(_loeschen, hass, "sensor.p", [t0 + i * H for i in range(6)])

    echt = await _echt_verbinden()
    db = EchtDB(echt)
    try:
        assert await echt.datenluecken(t0 - 2 * H, jetzt) == [luecke]
        assert await echt.datenluecken(luecke[1], jetzt) == []
        assert await echt.datenluecken(t0 - 2 * H, luecke[0]) == []
        roh = await echt.werte("sensor.p", t0, t0 + 6 * H, "roh")
        assert [dt_util.as_utc(r[0]) for r in roh if r[3] == "keine_daten"] == [luecke[0]], "nur der Beginn"
        entry = await _start(hass, db)
        await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 6 * H, filter="nur_auswahl", auswahl=["sensor.p"])
        neu = await _ha_lesen(hass, "sensor.p", t0, t0 + 6 * H)
        h = t0 + 5 * H
        assert neu[h]["mean"] == pytest.approx(wahr[h]["mean"], rel=1e-9) == pytest.approx((42 * 41 + 18 * 50) / 60)
        assert (neu[h]["min"], neu[h]["max"]) == (wahr[h]["min"], wahr[h]["max"]) == (41.0, 50.0)
    finally:
        await echt.schliessen()


async def test_datenluecke_am_fensterende(recorder_mock, hass: HomeAssistant, datenbank, tmp_path, monkeypatch) -> None:
    """0.1.59: Endet das gelesene Fenster in einer Datenlücke, entscheidet erst die nächste echte Zeile danach, ob der
    alte Wert weiter galt. werte() stellt der Lücke an jeden Fensteranfang eine eigene Zeile – sie zählt dafür nicht."""
    m = timedelta(minutes=1)
    t = (dt_util.utcnow() - timedelta(hours=10)).replace(minute=0, second=0, microsecond=0)
    faelle = {
        # nächster Wert Stunden später: Der alte galt weiter
        "sensor.still": ([(t + 5 * m, 10.0), (t + H + 10 * m, 20.0), (t + 5 * H + 30 * m, 30.0)], (10 * 10 + 50 * 20) / 60),
        # nächster Wert kurz nach der Lücke: Der Sensor lief erst an, nach dem Beginn der Lücke ist offen, was galt. Wie in
        # HA zählt der 5-Minuten-Abschnitt, in dem sie beginnt, noch ganz: 2 mit 10, 9 mit 20, der letzte fehlt
        "sensor.anlauf": ([(t + 5 * m, 10.0), (t + H + 10 * m, 20.0), (t + 2 * H + 12 * m, 30.0)], (2 * 10 + 9 * 20) / 11),
    }

    def _db() -> None:
        for eid, (punkte, _soll) in faelle.items():
            _nach_lzs(tmp_path, eid, "W", "mittel", punkte)
        _lebenszeichen(t - 2 * H, t + H + 49 * m)          # Lücke von 1:50 bis 2:10
        _lebenszeichen(t + 2 * H + 10 * m, dt_util.utcnow())
    await hass.async_add_executor_job(_db)
    echt = await _echt_verbinden()
    try:
        assert await echt.datenluecken(t - H, dt_util.utcnow()) == [(t + H + 50 * m, t + 2 * H + 10 * m)]
        am_anfang = await echt.werte("sensor.still", t + 2 * H, t + 3 * H, "roh")
        assert [(dt_util.as_utc(z), w, st) for z, w, _t, st in am_anfang] == [(t + 2 * H, None, "keine_daten")]
        for fenster_h in (1, 24):
            monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_ROH_FENSTER_H", fenster_h)
            for eid, (_punkte, soll) in faelle.items():
                aus = Ausgeber(hass, SimpleNamespace(db=echt), "x")
                minmax, mittel = await aus._messwert_roh(eid, [t + H], [t, t + H])
                assert minmax == {t + H: (10.0, 20.0)} and mittel[t + H] == pytest.approx(soll), (eid, fenster_h)
    finally:
        await echt.schliessen()
