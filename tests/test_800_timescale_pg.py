"""0.1.45: 800 (LTSS-Übernahme) erneut laufen lassen, wenn das Archiv schon komprimiert ist.

TimescaleDB (nachgestellt mit 2.17) verwirft bei INSERT … ON CONFLICT DO NOTHING in einen komprimierten
Chunk auch die neuen Zeilen derselben Anweisung, sobald eine davon mit komprimierten Daten kollidiert –
still. Ein zweiter Lauf von 800 (z. B. für neu hinzugekommene Entitäten) übernahm dann nichts.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_800_timescale_pg.py
"""

from __future__ import annotations

import subprocess

import pytest

import test_016_pg as t16
from test_016_pg import _psql, pytestmark  # noqa: F401

DB = "lzs_test_800ts"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


@pytest.fixture
def datenbank():
    if not t16._timescale_da():
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")
    for r in ("lzs8_writer", "lzs8_reader"):
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb", db=DB)
    for f in t16.SKRIPTE_015:
        _psql(datei=t16.SQL / f"{f}.sql", db=DB, schema="lzs8", writer_pw="a", reader_pw="b")
    _psql("""
        CREATE TABLE public.ltss (time timestamptz, entity_id text, state text, attributes jsonb);
        CREATE TABLE public.ltss_15 (time timestamptz, entity_id text, state text);
        CREATE TABLE public.ltss_60 (time timestamptz, entity_id text, state text);
        CREATE TABLE public.ltss_last (entity_id text);
        UPDATE lzs8.einstellung SET wert = '2026-01-01 00:00+00' WHERE name = 'start_neu';
    """, db=DB)
    yield
    _psql("SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE proc_schema = 'lzs8' "
          "OR config->>'schema' = 'lzs8'", db=DB)
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("lzs8_writer", "lzs8_reader"):
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")


def _lauf() -> None:
    r = subprocess.run(["psql", "-h", t16.HOST, "-p", str(t16.PORT), "-U", "postgres", "-d", DB, "-q",
                        "-v", "schema=lzs8", "-v", "pause=0", "-v", "luecken=verwerfen",
                        "-f", str(t16.SQL / "800_uebernahme_ltss.sql")],
                       text=True, capture_output=True, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"}, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]


def test_zweiter_lauf_mit_komprimiertem_archiv(datenbank) -> None:
    # Lauf 1: zehn Entitäten, je 2000 Stunden in 2025
    _psql("""INSERT INTO public.ltss_60 SELECT '2025-02-01'::timestamptz + h * interval '1 hour', 'sensor.a' || e, '1'
             FROM generate_series(1, 10) e, generate_series(0, 1999) h""", db=DB)
    _lauf()
    assert _psql("SELECT count(*) FROM lzs8.archiv_stunde WHERE quelle = 'ltss_60'", db=DB) == "20000"
    _psql("""SELECT count(compress_chunk(format('%I.%I', chunk_schema, chunk_name)::regclass, if_not_compressed => true))
             FROM timescaledb_information.chunks WHERE hypertable_schema = 'lzs8' AND hypertable_name = 'archiv_stunde'""",
          db=DB)
    # Lauf 2: eine neue Entität in denselben Stunden (die alten Zeilen kommen erneut mit)
    _psql("""INSERT INTO public.ltss_60 SELECT '2025-02-01'::timestamptz + h * interval '1 hour', 'sensor.neu', '2'
             FROM generate_series(0, 1999) h""", db=DB)
    _lauf()
    assert _psql("SELECT count(*) FROM lzs8.archiv_stunde a JOIN lzs8.entitaet e ON e.id = a.entitaet_id "
                 "WHERE e.entity_id = 'sensor.neu'", db=DB) == "2000"
    assert _psql("SELECT count(*) FROM lzs8.archiv_stunde WHERE quelle = 'ltss_60'", db=DB) == "22000"
