"""0.1.55b: 846_archiv_groessen.sql – groessen_mb() zeigt das Archiv aufgeschlüsselt.

Die Karte „Größe“ zeigte das Archiv als eine Zahl; am 21.12.2026 war nicht zu sehen, dass 286 von
300 MB nur nicht komprimiert waren. 846 hängt an groessen_mb() vier Spalten an (intern_mb,
archiv_stunde_mb, archiv_tag_mb, archiv_offen_mb) und lässt die bisherigen unverändert.

840 (das Original von groessen_mb) liegt nur auf dem db-server; hier steht dafür tests/840_nachbau.sql.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_846_pg.py
"""

from __future__ import annotations

import pathlib
import subprocess

import pytest

import test_016_pg as t16
from test_016_pg import _psql as _p16, pytestmark  # noqa: F401

DB = "lzs_test_846"
S = "lzsg"
HIER = pathlib.Path(__file__).resolve().parent
JOB = f"""CALL {S}.lzs_archiv_tag(0, '{{"schema": "{S}"}}')"""
ALT = "gesamt_mb|roh_mb|stufe_15_mb|stufe_60_mb|stufe_tag_mb|archiv_mb"
NEU = ALT + "|intern_mb|archiv_stunde_mb|archiv_tag_mb|archiv_offen_mb"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


def q(sql: str) -> str:
    return _p16(sql, db=DB)


def spalten(funktion: str) -> str:
    return q(f"SELECT string_agg(a.n, '|' ORDER BY a.i) FROM pg_proc p, "
             f"unnest(p.proargnames) WITH ORDINALITY AS a(n, i) WHERE p.oid = '{S}.{funktion}()'::regprocedure")


def zeile(funktion: str = "groessen_mb") -> list[float]:
    return [float(x) for x in q(f"SELECT * FROM {S}.{funktion}()").split("|")]


def einspielen_846() -> subprocess.CompletedProcess:
    return subprocess.run(["psql", "-h", t16.HOST, "-p", str(t16.PORT), "-U", "postgres", "-d", DB, "-X",
                           "-v", "ON_ERROR_STOP=1", "-v", f"schema={S}", "-f", str(t16.SQL / "846_archiv_groessen.sql")],
                          capture_output=True, text=True, timeout=300)


@pytest.fixture(scope="module")
def datenbank():
    if not t16._timescale_da():
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _p16(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in (f"{S}_writer", f"{S}_reader", "lzs_test_846_fremd"):
        _p16(f"DROP ROLE IF EXISTS {r}", db="postgres")
    _p16(f"CREATE DATABASE {DB}", db="postgres")
    q("CREATE EXTENSION IF NOT EXISTS timescaledb")
    for f in [*t16.SKRIPTE_015, "016_import"]:
        _p16(datei=t16.SQL / f"{f}.sql", db=DB, schema=S, writer_pw="a", reader_pw="b")
    q("SELECT (alter_job(job_id, scheduled => false)).job_id FROM timescaledb_information.jobs "
      f"WHERE proc_schema = '{S}' OR hypertable_schema = '{S}' OR config->>'schema' = '{S}'")
    q(f"SELECT count(*) FROM (SELECT ({S}.register_entitaet('sensor.g' || g, 'W', 'mittel')).e_id "
      "FROM generate_series(1, 60) g) x")
    _p16("CREATE ROLE lzs_test_846_fremd", db="postgres")
    q(f"GRANT USAGE ON SCHEMA {S} TO lzs_test_846_fremd")
    yield
    q(f"SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE proc_schema = '{S}' "
      f"OR hypertable_schema = '{S}' OR config->>'schema' = '{S}'")
    _p16(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in (f"{S}_writer", f"{S}_reader", "lzs_test_846_fremd"):
        _p16(f"DROP ROLE IF EXISTS {r}", db="postgres")


def test_1_ohne_840_bricht_846_ab_und_aendert_nichts(datenbank) -> None:
    r = einspielen_846()
    assert r.returncode != 0 and "840 (groessen_mb) ist in lzsg nicht eingespielt" in r.stderr
    assert q(f"SELECT count(*) FROM pg_proc WHERE pronamespace = '{S}'::regnamespace "
             "AND proname IN ('archiv_groessen', 'groessen_mb', 'groessen_mb_basis')") == "0"


def test_2_bisherige_spalten_bleiben_neue_kommen_dazu(datenbank) -> None:
    _p16(datei=HIER / "840_nachbau.sql", db=DB, schema=S)
    # Archiv füllen (noch nicht komprimiert): 60 Entitäten, 100 Tage Stundenwerte
    n = q(f"""SELECT {S}.archiv_importieren(array_agg(e.id), array_agg(h), array_agg(1.5::float8), array_agg(1::bigint),
                     array_agg(1.5::float8), array_agg(NULL::text), 'test')
              FROM {S}.entitaet e, generate_series({S}.start_neu() - 120 * INTERVAL '24 hours',
                                                  {S}.start_neu() - 20 * INTERVAL '24 hours', INTERVAL '1 hour') h""")
    assert int(n) == 60 * 2401
    vorher = zeile()
    assert spalten("groessen_mb") == ALT
    r = einspielen_846()
    assert r.returncode == 0, r.stderr[-1500:]
    assert "NEIN" in r.stdout, "die Übersicht muss den nicht komprimierten Block zeigen"
    assert spalten("groessen_mb") == NEU and spalten("groessen_mb_basis") == ALT
    z = zeile()
    assert z[:6] == vorher == zeile("groessen_mb_basis"), "bisherige Spalten haben sich geändert"
    gesamt, archiv, intern, stunde, tag, offen = z[0], z[5], z[6], z[7], z[8], z[9]
    assert intern == pytest.approx(gesamt - archiv, abs=0.01)
    assert stunde > 10, "144.060 Stunden unkomprimiert müssen sichtbar Platz brauchen"
    assert stunde + tag == pytest.approx(archiv, abs=0.15), "Stunde + Tag = bisheriger Archiv-Wert"
    assert offen == pytest.approx(stunde + tag, abs=0.3), "nichts komprimiert: alles offen"


def test_3_nach_dem_job_ist_nichts_mehr_offen(datenbank) -> None:
    for _ in range(8):
        q(JOB)
    assert q(f"SELECT count(*) FROM {S}.einstellung WHERE name LIKE 'archiv\\_tag\\_%'") == "0"
    z = zeile()
    assert z[9] == 0.0, f"archiv_offen_mb nach dem Komprimieren: {z[9]}"
    # genau 0, nicht nur gerundet: die leeren Indizes komprimierter Blöcke (je rund 24 kB) zählen nicht –
    # sonst stünde bei drei und mehr Blöcken dauerhaft 0,1 MB „offen“ da
    assert q(f"SELECT offen_mb = 0 FROM {S}.archiv_groessen()") == "t"
    assert int(q(f"SELECT sum(pg_total_relation_size(format('%I.%I', chunk_schema, chunk_name)::regclass)) "
                 f"FROM timescaledb_information.chunks WHERE hypertable_schema = '{S}' "
                 "AND hypertable_name = 'archiv_stunde'")) > 0
    assert 0 < z[7] < 3 and z[8] > 0, z
    assert z[7] + z[8] == pytest.approx(z[5], abs=0.15)
    # ein neuer Import (noch nicht nachgerechnet) ist als „offen“ zu sehen
    q(f"""SELECT {S}.archiv_importieren(array_agg(e.id), array_agg(h), array_agg(2::float8), array_agg(1::bigint),
                 array_agg(2::float8), array_agg(NULL::text), 'spaeter')
          FROM {S}.entitaet e, generate_series({S}.start_neu() - 200 * INTERVAL '24 hours',
                                              {S}.start_neu() - 150 * INTERVAL '24 hours', INTERVAL '1 hour') h""")
    assert zeile()[9] > 3
    for _ in range(6):
        q(JOB)
    assert zeile()[9] == 0.0


def test_4_rechte_wie_bei_der_basis(datenbank) -> None:
    assert zeile() == [float(x) for x in q(f"SET ROLE yaml; SELECT * FROM {S}.groessen_mb()").split("|")]
    for rolle, funktion in (("yaml", "archiv_groessen"), ("lzs_test_846_fremd", "groessen_mb"),
                            ("lzs_test_846_fremd", "archiv_groessen")):
        with pytest.raises(AssertionError, match="permission denied for function"):
            q(f"SET ROLE {rolle}; SELECT * FROM {S}.{funktion}()")
    # alle drei mit festem Suchpfad und den Rechten des Besitzers
    assert q(f"SELECT count(*) FROM pg_proc WHERE pronamespace = '{S}'::regnamespace AND prosecdef "
             "AND proconfig::text LIKE '%search_path=%' AND proname IN ('archiv_groessen', 'groessen_mb', "
             "'groessen_mb_basis')") == "3"


def test_5_mehrfach_einspielen_und_840_danach_neu(datenbank) -> None:
    z = zeile()
    for _ in range(2):
        r = einspielen_846()
        assert r.returncode == 0, r.stderr[-1500:]
        assert "NEIN" not in r.stdout
    assert spalten("groessen_mb") == NEU and zeile() == z
    # 840 wird später noch einmal eingespielt (hier mit einer Spalte mehr, als OUT-Parameter): 846 nimmt
    # die neue Fassung als Basis, nicht die alte Kopie
    q(f"""SET search_path TO {S}, public;
          DROP FUNCTION groessen_mb();
          CREATE FUNCTION groessen_mb(OUT gesamt_mb numeric, OUT roh_mb numeric, OUT stufe_15_mb numeric,
                                      OUT stufe_60_mb numeric, OUT stufe_tag_mb numeric, OUT archiv_mb numeric,
                                      OUT extra_mb numeric)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path FROM CURRENT
          AS $$ SELECT 9.0, 1.0, 2.0, 3.0, 0.5, 2.5, 42.0 $$""")
    # ohne eigene Rechte an der neuen Fassung gilt die Vorgabe (PUBLIC) – sie wird übernommen
    r = einspielen_846()
    assert r.returncode == 0, r.stderr[-1500:]
    assert spalten("groessen_mb") == ALT + "|extra_mb|intern_mb|archiv_stunde_mb|archiv_tag_mb|archiv_offen_mb"
    neu = zeile()
    assert neu[:7] == [9.0, 1.0, 2.0, 3.0, 0.5, 2.5, 42.0], "Spalten der neuen Basis"
    assert neu[7] == 6.5 and neu[8:] == z[7:], "intern = gesamt − archiv der neuen Basis; Archiv-Spalten wie vorher"
    assert q(f"SET ROLE lzs_test_846_fremd; SELECT extra_mb FROM {S}.groessen_mb()") == "42.0"


def test_6_basis_ohne_die_noetigen_spalten_wird_abgelehnt(datenbank) -> None:
    bild = q(f"SELECT md5(string_agg(proname || prosrc, '|' ORDER BY proname)) FROM pg_proc "
             f"WHERE pronamespace = '{S}'::regnamespace AND proname LIKE 'groessen_mb%'")
    q(f"""SET search_path TO {S}, public;
          DROP FUNCTION groessen_mb();
          CREATE FUNCTION groessen_mb() RETURNS TABLE (alles numeric) LANGUAGE sql STABLE AS $$ SELECT 1.0 $$""")
    r = einspielen_846()
    assert r.returncode != 0 and "gesamt_mb/archiv_mb nicht" in r.stderr
    # nichts geändert: die abgelehnte Fassung steht noch da, die Basis von vorher auch
    assert spalten("groessen_mb") == "alles"
    assert spalten("groessen_mb_basis").startswith(ALT)
    q(f"DROP FUNCTION {S}.groessen_mb()")
    assert bild
