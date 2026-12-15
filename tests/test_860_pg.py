"""860: Job-Wächter – Einstufung fehlgeschlagen/überfällig/hängt, pausierte zählen nicht.

Ohne TimescaleDB: timescaledb_information.jobs/job_stats als Tabellen nachgebildet.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from test_fehler_013_pg import psql
from test_fehler_013_pg import pytestmark  # noqa: F401  (0.1.36: Freigabe LZS_PG_LOKAL=1)

SQL = pathlib.Path(__file__).resolve().parent.parent / "sql" / "860_job_waechter.sql"
DB = "lzs_test_860"

GRUND = """
CREATE SCHEMA timescaledb_information;
CREATE TABLE timescaledb_information.jobs (job_id int, proc_schema text, proc_name text, hypertable_name text,
    scheduled boolean, schedule_interval interval);
CREATE TABLE timescaledb_information.job_stats (job_id int, job_status text, last_run_status text,
    last_run_started_at timestamptz, last_successful_finish timestamptz, next_start timestamptz, total_failures int);
DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN CREATE ROLE yaml LOGIN; END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fremd') THEN CREATE ROLE fremd LOGIN; END IF; END $$;
"""


def q(sql: str) -> str:
    return psql(sql, db=DB).stdout.strip()


@pytest.fixture(autouse=True)
def datenbank():
    psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")
    psql(f"CREATE DATABASE {DB}", db="postgres")
    psql(GRUND, db=DB)
    psql("", db=DB, datei=SQL)
    yield
    psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")


def job(nr: int, scheduled: bool = True, takt: str = "15 minutes", status: str = "Scheduled",
        letzter: str = "Success", gestartet: str = "now() - interval '5 minutes'",
        naechster: str = "now() + interval '10 minutes'") -> None:
    q(f"INSERT INTO timescaledb_information.jobs VALUES ({nr}, 'lzs', 'job_{nr}', NULL, {scheduled}, '{takt}');"
      f"INSERT INTO timescaledb_information.job_stats VALUES ({nr}, '{status}', '{letzter}', {gestartet}, "
      f"{gestartet}, {naechster}, 0);")


def test_alles_gut() -> None:
    job(1)
    job(2, takt="1 day", naechster="now() + interval '20 hours'")
    assert q("SELECT probleme, aktiv, pausiert, liste FROM public.job_waechter()") == "0|2|0|[]"


def test_einstufung() -> None:
    job(1, letzter="Failed")
    job(2, naechster="now() - interval '1 hour'")                        # Scheduler steht
    job(3, status="Running", gestartet="now() - interval '3 hours'")    # hängt
    job(4, status="Running", takt="1 day", gestartet="now() - interval '3 hours'")   # langer Takt: noch ok
    job(5, naechster="now() - interval '5 minutes'")                    # knapp verspätet: ok
    job(6, scheduled=False, letzter="Failed", naechster="now() - interval '9 days'")   # pausiert: zählt nicht
    r = q("SELECT probleme, fehlgeschlagen, ueberfaellig, haengt, aktiv, pausiert FROM public.job_waechter()")
    assert r == "3|1|1|1|5|1"
    liste = json.loads(q("SELECT liste FROM public.job_waechter()"))
    assert [(x["job_id"], x["problem"]) for x in liste] == [(1, "fehlgeschlagen"), (2, "ueberfaellig"),
                                                             (3, "haengt")]


def test_job_ohne_statistik_noch_nie_gelaufen() -> None:
    q("INSERT INTO timescaledb_information.jobs VALUES (7, 'public', 'neu', NULL, true, '5 minutes')")
    assert q("SELECT probleme FROM public.job_waechter()") == "0"


def test_rechte_und_zweimal() -> None:
    psql("", db=DB, datei=SQL)
    assert psql("SET ROLE yaml; SELECT * FROM public.job_waechter()", db=DB, check=False).returncode == 0
    assert psql("SET ROLE fremd; SELECT * FROM public.job_waechter()", db=DB, check=False).returncode != 0
