"""0.1.65: Die Uhr des db-servers ging falsch – SQL 861 (Schutz und Reparatur) und der Hinweis im Sensor „DB-Jobs mit Fehler“.

Hier mit Daten nachgestellt, die so nur nach einer falschen Uhr dastehen. Mit wirklich verstellter Uhr und laufendem Job-Dienst:
tests_extern/uhr/uhr_db.py.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_uhr_861_pg.py
"""

from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

from custom_components.lzs.db import Datenbank, Verbindungsdaten

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB, SCH, PW = "lzs_test_861", "lzs861", "pw_861"

pytestmark = [
    pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


def _psql(sql: str | None = None, db: str = DB, datei: str | None = None, pruefen: bool = True) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
           "-v", f"schema={SCH}", "-v", f"writer_pw={PW}", "-v", f"reader_pw={PW}r"]
    r = subprocess.run([*cmd, "-f", str(SQL / datei)] if datei else cmd, input=None if datei else f"SET search_path = {SCH}, public;\n{sql}",
                       capture_output=True, text=True, timeout=600)
    if pruefen and r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2000:]}")
    return r.stdout.strip() if pruefen else r.stdout + r.stderr


@pytest.fixture
def datenbank():
    if _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres") != "1":
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")

    def weg():
        _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
        for r in ("writer", "reader"):
            _psql(f"DROP ROLE IF EXISTS {SCH}_{r}", db="postgres")
    weg()
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    for f in sorted(SQL.glob("0*.sql")):
        _psql(datei=f.name)
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    # 14 Tage Werte und Lebenszeichen, alles verdichtet
    _psql("""UPDATE einstellung SET wert = date_trunc('hour', now() - INTERVAL '14 days')::text WHERE name = 'start_neu';
        SELECT register_entitaet('sensor.a', 'W', 'mittel');
        INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT t, 1, extract(minute FROM t) FROM generate_series(now() - INTERVAL '14 days', now() - INTERVAL '3 minutes', INTERVAL '7 minutes') t;
        INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
        SELECT gen_random_uuid(), t + INTERVAL '1 minute', t, t + INTERVAL '1 minute', 0, 0, 0, 0, 'ha' FROM generate_series(now() - INTERVAL '14 days', now() - INTERVAL '1 minute', INTERVAL '1 minute') t;""")
    for s in ("stufe_15", "stufe_60", "stufe_tag"):
        _psql(f"CALL refresh_continuous_aggregate('{s}', NULL, date_trunc('hour', now()));")
    for _ in range(8):
        _psql("CALL lzs_zeitmittel(0, NULL);")
    yield
    weg()


def _roh() -> int:
    return int(_psql("SELECT count(*) FROM messung"))


async def _zustand() -> dict:
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{SCH}_writer", PW, SCH), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()
        return await d.zustand()
    finally:
        await d.schliessen()


async def test_stehende_jobs_fallen_auf_und_861_weckt_sie(datenbank) -> None:
    _psql("SELECT alter_job(job_id, scheduled => true, next_start => now() + INTERVAL '3 hours') FROM timescaledb_information.jobs WHERE proc_name = 'lzs_aufraeumen'")
    assert (await _zustand())["jobs_fehler"] == 0, "ein ganz gewöhnlicher Termin"
    _psql("SELECT alter_job(job_id, next_start => now() + INTERVAL '400 days') FROM timescaledb_information.jobs WHERE proc_name = 'lzs_aufraeumen'")
    z = await _zustand()
    assert z["jobs_fehler"] == 1 and z["jobs_fehler_liste"][0]["proc_name"] == "lzs_aufraeumen"
    assert z["jobs_fehler_liste"][0]["last_run_status"].startswith("steht bis ")
    aus = _psql(datei="861_uhr_absichern.sql")
    assert "lzs_aufraeumen" in aus
    assert (await _zustand())["jobs_fehler"] == 0
    assert _psql("SELECT job_stats.next_start < now() + INTERVAL '2 minutes' FROM timescaledb_information.job_stats JOIN timescaledb_information.jobs USING (job_id) WHERE proc_name = 'lzs_aufraeumen'") == "t"
    assert "lzs_aufraeumen" not in _psql(datei="861_uhr_absichern.sql"), "beim zweiten Mal gibt es nichts zu wecken"


@pytest.mark.parametrize("mit_861", [True, False])
def test_uhr_geht_vor_nichts_wird_geloescht(datenbank, mit_861: bool) -> None:
    """Die Uhr des db-servers ist drei Tage weiter als der jüngste Wert (hier: alles um drei Tage in die Vergangenheit gerückt)."""
    if mit_861:
        _psql(datei="861_uhr_absichern.sql")
    _psql("""CREATE TEMP TABLE m AS SELECT * FROM messung; TRUNCATE messung; INSERT INTO messung SELECT zeit - INTERVAL '3 days', entitaet_id, wert_num, wert_text, attribut_id FROM m;
        CREATE TEMP TABLE l AS SELECT * FROM lieferung; TRUNCATE lieferung; UPDATE l SET empfangen = empfangen - INTERVAL '26 days', von = von - INTERVAL '26 days', bis = bis - INTERVAL '26 days'; INSERT INTO lieferung SELECT * FROM l;""")
    for s in ("stufe_15", "stufe_60", "stufe_tag"):
        _psql(f"CALL refresh_continuous_aggregate('{s}', NULL, NULL);")
    vorher, protokoll = _roh(), int(_psql("SELECT count(*) FROM lieferung"))
    aus = _psql("CALL lieferung_aufraeumen(0, NULL); CALL lzs_aufraeumen(0, NULL);", pruefen=False)
    nachher, protokoll_nachher = _roh(), int(_psql("SELECT count(*) FROM lieferung"))
    if mit_861:
        assert nachher == vorher and "nichts gelöscht" in aus
        # jüngste Lieferung 26 Tage alt, plus ein Tag Spielraum: Gelöscht wird nur, was 30 Tage davor liegt – hier nichts
        assert protokoll_nachher == protokoll
    else:
        assert nachher < vorher and protokoll_nachher < protokoll, "Gegenprobe: ohne 861 sind Werte weg"


def test_normal_wird_weiter_geloescht(datenbank) -> None:
    _psql(datei="861_uhr_absichern.sql")
    vorher = _roh()
    _psql("UPDATE lieferung SET empfangen = empfangen - INTERVAL '20 days', von = von - INTERVAL '20 days', bis = bis - INTERVAL '20 days' WHERE bis < now() - INTERVAL '10 days'")
    protokoll = int(_psql("SELECT count(*) FROM lieferung"))
    alt = int(_psql("SELECT count(*) FROM lieferung WHERE empfangen < now() - INTERVAL '30 days'"))
    assert "nichts gelöscht" not in _psql("CALL lieferung_aufraeumen(0, NULL); CALL lzs_aufraeumen(0, NULL);", pruefen=False)
    assert 0 < _roh() < vorher
    assert alt > 0 and int(_psql("SELECT count(*) FROM lieferung")) == protokoll - alt


@pytest.mark.parametrize("mit_861", [True, False])
def test_uhr_ging_nach_keine_falsche_luecke(datenbank, mit_861: bool) -> None:
    """Zwei Stunden lang glaubte der db-server, es sei 2015 (leere Batterie, kein Zeitserver). HA hatte die richtige Zeit."""
    if mit_861:
        _psql(datei="861_uhr_absichern.sql")
    _psql("UPDATE lieferung SET empfangen = '2015-01-01' WHERE von BETWEEN now() - INTERVAL '1 day' AND now() - INTERVAL '22 hours'")
    for _ in range(2):      # zwei Nächte
        _psql("CALL lieferung_aufraeumen(0, NULL);")
    luecken = _psql("SELECT count(*) FROM luecke")
    assert luecken == ("0" if mit_861 else "1"), "ohne 861 hält die zweite Nacht eine Lücke fest, wo keine war"


@pytest.mark.parametrize("mit_861", [True, False])
def test_zeitmittel_erholen_sich(datenbank, mit_861: bool) -> None:
    """Der Stand der Zeitmittel liegt in der Zukunft: Was seitdem kam, muss trotzdem eingerechnet werden."""
    if mit_861:
        _psql(datei="861_uhr_absichern.sql")
    soll = _psql("SELECT md5(string_agg(z::text, '|' ORDER BY zeit)) FROM zeitmittel_60 z")
    _psql("""UPDATE einstellung SET wert = (now() + INTERVAL '400 days')::text WHERE name = 'zm_lieferung_seit';
             UPDATE einstellung SET wert = (date_trunc('day', now()) + INTERVAL '3 days')::text WHERE name IN ('zm_15', 'zm_60', 'zm_tag');
             DELETE FROM zeitmittel_60 WHERE zeit > now() - INTERVAL '5 hours'; UPDATE zeitmittel_60 SET integral = -1 WHERE zeit > now() - INTERVAL '10 hours';""")
    for _ in range(8):
        _psql("CALL lzs_zeitmittel(0, NULL);")
    ist = _psql("SELECT md5(string_agg(z::text, '|' ORDER BY zeit)) FROM zeitmittel_60 z")
    assert (ist == soll) == mit_861


async def test_beide_uhren_verglichen(datenbank) -> None:
    assert abs((await _zustand())["uhr_abweichung_s"]) <= 2
