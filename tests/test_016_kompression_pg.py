"""0.1.55b: Job lzs_archiv_tag (SQL 016) komprimiert das Archiv, sobald nichts mehr nachzurechnen ist.

Vorher galt für archiv_stunde nur die Regel „30 Tage nach dem Ende des Blocks“. Bei Blöcken von einem
Jahr blieb der Block des laufenden Jahres bis zu 13 Monate unkomprimiert (am db-server nach dem Import
vom 20.12.2026: 286 MB statt 25 MB), archiv_tag hatte gar keine Regel.

Geprüft wird gegen echtes TimescaleDB (ohne Erweiterung übersprungen):
  - nach Import und Nachrechnen ist jeder Block von archiv_stunde und archiv_tag komprimiert,
  - solange noch nachgerechnet wird, wird nicht komprimiert,
  - ein weiterer Lauf fasst nichts an (kein stündliches Neu-Packen),
  - ein Import in ein schon komprimiertes Archiv kommt vollständig an, die Tageswerte stimmen, und
    danach ist wieder alles komprimiert – ohne Reste außerhalb des komprimierten Teils,
  - ein halb fertiger Zustand (geöffnet, nicht gepackt; direkt eingefügte Zeilen) wird nachgeholt,
  - an den Werten ändert sich nichts (Tabellen und werte() vor und nach dem Komprimieren gleich).

Gegenprobe: mit dem 016 aus 0.1.55 schlagen die Tests fehl, die Kompression erwarten.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_016_kompression_pg.py
"""

from __future__ import annotations

import os
import pathlib

import pytest

import test_016_pg as t16
from test_016_pg import _psql as _p16, pytestmark  # noqa: F401

DB = "lzs_test_016k"
S = "lzsk"
SQL016 = pathlib.Path(os.environ.get("LZS_016_DATEI", t16.SQL / "016_import.sql"))
JOB = f"""CALL {S}.lzs_archiv_tag(0, '{{"schema": "{S}"}}')"""
# Blöcke des Archivs: Tabelle, Block, komprimiert, Daten außerhalb des komprimierten Teils, dort gesamt
BLOECKE = f"""
    SELECT CASE WHEN b.hypertable_name = 'archiv_stunde' THEN 'stunde' ELSE 'tag' END || '|' || b.chunk_name || '|' ||
           b.is_compressed || '|' || pg_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) || '|' ||
           pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass)
    FROM timescaledb_information.chunks b
    WHERE (b.hypertable_schema = '{S}' AND b.hypertable_name = 'archiv_stunde')
       OR (b.hypertable_schema, b.hypertable_name) IN (
            SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
            FROM timescaledb_information.continuous_aggregates c
            WHERE c.view_schema = '{S}' AND c.view_name = 'archiv_tag')
    ORDER BY 1"""
IMPORT = f"""
    SELECT {S}.archiv_importieren(array_agg(e.id), array_agg(h), array_agg(w), array_agg(1::bigint), array_agg(w),
                                  array_agg(NULL::text), %(quelle)s)
    FROM (SELECT e.id, h, (e.id * 1000 + extract(epoch FROM h) / 3600 %% 977)::float8 AS w
          FROM {S}.entitaet e,
               -- in Stunden gerechnet, nicht in Tagen: die Zahl der Stunden hängt sonst von der Zeitumstellung ab
               generate_series({S}.start_neu() - %(von)s * INTERVAL '24 hours' + INTERVAL '%(versatz)s hours',
                               {S}.start_neu() - %(bis)s * INTERVAL '24 hours', INTERVAL '%(schritt)s hours') h
          WHERE e.entity_id LIKE %(muster)s) e(id, h, w)"""


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


def q(sql: str) -> str:
    return _p16(sql, db=DB)


def job(n: int = 1) -> None:
    """Läufe, wie sie stündlich auf dem Server kommen (je Aufruf eine eigene Verbindung: die Prozedur schreibt fest)."""
    for _ in range(n):
        q(JOB)


def importieren(muster: str, von: int, bis: int, schritt: int = 1, versatz: int = 0, quelle: str = "test") -> int:
    return int(q(IMPORT % {"muster": f"'{muster}'", "von": von, "bis": bis, "schritt": schritt, "versatz": versatz,
                           "quelle": f"'{quelle}'"}))


def bloecke() -> list[tuple[str, str, bool, int, int]]:
    return [(a, b, c == "true", int(d), int(e)) for a, b, c, d, e in
            (z.split("|") for z in q(BLOECKE).splitlines())]


def merker() -> list[str]:
    return q(f"SELECT name FROM {S}.einstellung WHERE name LIKE 'archiv\\_tag\\_%' ORDER BY 1").splitlines()


def inhalt() -> tuple[str, str]:
    return (q(f"SELECT md5(coalesce(string_agg(a::text, '|' ORDER BY entitaet_id, zeit), '')) FROM {S}.archiv_stunde a"),
            q(f"SELECT md5(coalesce(string_agg(a::text, '|' ORDER BY entitaet_id, zeit), '')) FROM {S}.archiv_tag a"))


def werte_bild(stufen: tuple[str, ...] = ("60", "tag")) -> str:
    """werte() über das Archiv (Stunden und Tage) für drei Entitäten als Prüfsumme."""
    liste = ", ".join(f"('{s}')" for s in stufen)
    return q(f"""
        SELECT md5(string_agg(x, '#' ORDER BY x)) FROM (
            SELECT e.entity_id || st.s || w::text AS x
            FROM {S}.entitaet e, (VALUES {liste}) st(s),
                 LATERAL {S}.werte(e.entity_id, {S}.start_neu() - INTERVAL '140 days', {S}.start_neu() - INTERVAL '15 days',
                                   st.s, NULL) w
            WHERE e.entity_id IN ('sensor.k1', 'sensor.k7', 'sensor.k40')) y""")


def tag_stimmt() -> bool:
    """archiv_tag = Tagessummen, direkt aus archiv_stunde gerechnet (Berliner Tage)."""
    return q(f"""
        WITH soll AS (SELECT time_bucket(INTERVAL '1 day', zeit, 'Europe/Berlin') AS zeit, entitaet_id,
                             sum(summe) AS summe, sum(anzahl)::bigint AS anzahl
                      FROM {S}.archiv_stunde GROUP BY 1, 2),
             ist AS (SELECT zeit, entitaet_id, summe, anzahl FROM {S}.archiv_tag)
        SELECT (SELECT count(*) FROM soll) > 0
           AND NOT EXISTS (SELECT 1 FROM soll FULL JOIN ist USING (zeit, entitaet_id)
                           WHERE soll.anzahl IS DISTINCT FROM ist.anzahl
                              OR abs(coalesce(soll.summe, 0) - coalesce(ist.summe, 0)) > 1e-6)""") == "t"


def alles_komprimiert() -> None:
    b = bloecke()
    assert b, "Archiv ohne Blöcke"
    assert {x[0] for x in b} == {"stunde", "tag"}, b
    assert all(x[2] for x in b), f"nicht komprimiert: {[x for x in b if not x[2]]}"
    assert all(x[3] == 0 for x in b), f"Daten außerhalb des komprimierten Teils: {b}"
    assert all(x[4] < 200_000 for x in b), f"Reste (Indizes) außerhalb des komprimierten Teils: {b}"


def gepackte_tabellen() -> str:
    """Die inneren Tabellen der komprimierten Blöcke – ändern sich nur, wenn neu gepackt wird.
    (TimescaleDB 2.32 nennt sie <Block>_compressed, ältere Fassungen compress_hyper_…)"""
    return q("SELECT coalesce(string_agg(c.oid::text || ':' || c.relfilenode::text, ',' ORDER BY c.oid), '') "
             "FROM pg_class c WHERE c.relnamespace = '_timescaledb_internal'::regnamespace AND c.relkind = 'r' "
             "AND (c.relname LIKE 'compress\\_hyper\\_%' OR c.relname LIKE '%\\_chunk\\_compressed')")


@pytest.fixture(scope="module")
def datenbank():
    if not t16._timescale_da():
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _p16(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in (f"{S}_writer", f"{S}_reader"):
        _p16(f"DROP ROLE IF EXISTS {r}", db="postgres")
    _p16(f"CREATE DATABASE {DB}", db="postgres")
    q("CREATE EXTENSION IF NOT EXISTS timescaledb")
    for f in t16.SKRIPTE_015:
        _p16(datei=t16.SQL / f"{f}.sql", db=DB, schema=S, writer_pw="a", reader_pw="b")
    _p16(datei=SQL016, db=DB, schema=S, writer_pw="a", reader_pw="b")
    for f in ("017_korrekturen", "018_markierungen"):
        _p16(datei=t16.SQL / f"{f}.sql", db=DB, schema=S, writer_pw="a", reader_pw="b")
    # der Scheduler soll den Tests nicht dazwischenkommen: Jobs dieses Schemas anhalten
    q("SELECT (alter_job(job_id, scheduled => false)).job_id FROM timescaledb_information.jobs "
      f"WHERE proc_schema = '{S}' OR hypertable_schema = '{S}' OR config->>'schema' = '{S}'")
    q(f"SELECT count(*) FROM (SELECT ({S}.register_entitaet('sensor.k' || g, 'W', 'mittel')).e_id "
      "FROM generate_series(1, 40) g) x")
    yield
    q(f"SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE proc_schema = '{S}' "
      f"OR hypertable_schema = '{S}' OR config->>'schema' = '{S}'")
    _p16(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in (f"{S}_writer", f"{S}_reader"):
        _p16(f"DROP ROLE IF EXISTS {r}", db="postgres")


def test_1_nach_import_und_nachrechnen_ist_das_archiv_komprimiert(datenbank) -> None:
    """Der Fall vom 20.12.2026: großer Import, danach muss alles von selbst komprimiert sein."""
    # jede zweite Stunde über 110 Tage (die Lücken füllt Test 3)
    n = importieren("sensor.k%", 130, 20, schritt=2)
    assert n == 40 * (110 * 12 + 1)
    vorher = inhalt()[0]
    assert all(not x[2] for x in bloecke() if x[0] == "stunde"), "frisch importiert: noch nicht komprimiert"
    job()
    # 110 Tage brauchen mehrere Etappen von 31 Tagen: Solange noch nachgerechnet wird, bleibt das Archiv offen
    assert merker() == ["archiv_tag_arbeit_bis", "archiv_tag_arbeit_von"]
    assert all(not x[2] for x in bloecke()), f"zu früh komprimiert: {bloecke()}"
    job(6)
    assert merker() == []
    alles_komprimiert()
    assert tag_stimmt()
    assert inhalt()[0] == vorher, "archiv_stunde hat sich durch das Komprimieren geändert"


def test_2_weiterer_lauf_fasst_nichts_an(datenbank) -> None:
    """Kein stündliches Öffnen und Neu-Packen: Der Job erkennt, dass nichts offen ist."""
    alles_komprimiert()
    a, w = gepackte_tabellen(), inhalt()
    assert a
    job(3)
    assert gepackte_tabellen() == a, "ein Lauf ohne Arbeit hat neu gepackt"
    assert inhalt() == w
    alles_komprimiert()


def test_3_import_in_ein_komprimiertes_archiv(datenbank) -> None:
    """Zweiter Import: Lücken zwischen vorhandenen Stunden, neue Entität, früherer Zeitraum."""
    alles_komprimiert()
    bild = werte_bild()
    q(f"SELECT {S}.register_entitaet('sensor.neu', 'W', 'mittel')")
    # derselbe Import noch einmal: nichts Neues, nichts wird geöffnet
    assert importieren("sensor.k%", 130, 20, schritt=2) == 0
    assert merker() == []
    alles_komprimiert()
    # Lücken (ungerade Stunden) bei allen 40 Entitäten: 110 Tage
    assert importieren("sensor.k%", 130, 20, schritt=2, versatz=1, quelle="luecken") == 40 * 110 * 12
    # neue Entität im selben Zeitraum und alle noch 30 Tage früher
    assert importieren("sensor.neu", 130, 20) == 110 * 24 + 1
    assert importieren("sensor.%", 160, 131, schritt=6) == 41 * (29 * 4 + 1)
    gesamt = 40 * (110 * 12 + 1) + 40 * 110 * 12 + 110 * 24 + 1 + 41 * (29 * 4 + 1)
    assert gesamt == 113_078
    assert int(q(f"SELECT count(*) FROM {S}.archiv_stunde")) == gesamt
    vorher = inhalt()[0]
    assert any(x[0] == "stunde" and x[2] and x[3] > 0 for x in bloecke()), "Import liegt neben dem komprimierten Teil"
    assert werte_bild() != bild, "werte() zeigt die neuen Stunden nicht"
    bild = werte_bild(("60",))          # Stundenwerte: stehen schon fest (die Tageswerte rechnet erst der Job nach)
    job()
    # während des Nachrechnens: Tageswerte geöffnet, nichts neu gepackt
    assert merker() == ["archiv_tag_arbeit_bis", "archiv_tag_arbeit_von"]
    assert all(not x[2] for x in bloecke() if x[0] == "tag"), "archiv_tag wurde nicht vor dem Nachrechnen geöffnet"
    job(8)
    assert merker() == []
    alles_komprimiert()
    assert tag_stimmt()
    assert inhalt()[0] == vorher
    assert int(q(f"SELECT count(*) FROM {S}.archiv_stunde")) == gesamt
    assert werte_bild(("60",)) == bild, "werte() liefert nach dem Komprimieren andere Stundenwerte"
    a = gepackte_tabellen()
    job(2)
    assert gepackte_tabellen() == a


def test_4_halb_fertiger_zustand_wird_nachgeholt(datenbank) -> None:
    """Abbruch zwischen Öffnen und Packen, und Zeilen, die ohne archiv_importieren ins Archiv kamen (800)."""
    alles_komprimiert()
    w, bild = inhalt(), werte_bild()
    # a) alles geöffnet, keine Merker (wie nach einem Absturz vor dem Packen)
    q("SELECT count(decompress_chunk(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass)) "
      f"FROM timescaledb_information.chunks b WHERE b.is_compressed AND ((b.hypertable_schema = '{S}' "
      "AND b.hypertable_name = 'archiv_stunde') OR b.hypertable_name LIKE '\\_materialized\\_hypertable\\_%' "
      "AND (b.hypertable_schema, b.hypertable_name) IN (SELECT c.materialization_hypertable_schema, "
      f"c.materialization_hypertable_name FROM timescaledb_information.continuous_aggregates c "
      f"WHERE c.view_schema = '{S}' AND c.view_name = 'archiv_tag'))")
    assert all(not x[2] for x in bloecke())
    # geöffnet und komprimiert liefern dasselbe – Tabellen und werte() (Stunden und Tage)
    assert inhalt() == w and werte_bild() == bild
    job()
    alles_komprimiert()
    assert inhalt() == w and werte_bild() == bild
    # b) eine Zeile direkt eingefügt (so schreibt 800_uebernahme_ltss): Block ist „komprimiert“, hat aber offene Daten
    q(f"INSERT INTO {S}.archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle) "
      f"SELECT {S}.start_neu() - 200 * INTERVAL '24 hours', id, 1, 1, 1, 'direkt' "
      f"FROM {S}.entitaet WHERE entity_id = 'sensor.k1'")
    assert any(x[2] and x[3] > 0 for x in bloecke()) or any(not x[2] for x in bloecke())
    job()
    alles_komprimiert()
    assert int(q(f"SELECT count(*) FROM {S}.archiv_stunde WHERE quelle = 'direkt'")) == 1
    # c) ein einzelner alter Merker (Rest aus der Fassung vor 0.1.47) blockiert das Komprimieren nicht
    q(f"INSERT INTO {S}.einstellung (name, wert) VALUES ('archiv_tag_offen_bis', now()::text)")
    q(f"INSERT INTO {S}.archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle) "
      f"SELECT {S}.start_neu() - 201 * INTERVAL '24 hours', id, 1, 1, 1, 'direkt' "
      f"FROM {S}.entitaet WHERE entity_id = 'sensor.k1'")
    job()
    alles_komprimiert()
    q(f"DELETE FROM {S}.einstellung WHERE name = 'archiv_tag_offen_bis'")


def test_5_einspielen_komprimiert_sofort_und_meldet_den_stand(datenbank) -> None:
    """016 erneut einspielen (so kommt die Fassung auf den db-server): komprimiert gleich und sagt es."""
    q("SELECT count(decompress_chunk(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass)) "
      f"FROM timescaledb_information.chunks b WHERE b.is_compressed AND b.hypertable_schema = '{S}' "
      "AND b.hypertable_name = 'archiv_stunde'")
    assert any(not x[2] for x in bloecke())
    w = inhalt()
    import subprocess
    r = subprocess.run(["psql", "-h", t16.HOST, "-p", str(t16.PORT), "-U", "postgres", "-d", DB, "-X",
                        "-v", "ON_ERROR_STOP=1", "-v", f"schema={S}", "-v", "writer_pw=a", "-v", "reader_pw=b",
                        "-f", str(SQL016)], capture_output=True, text=True, timeout=600,
                       env={**os.environ, "LC_ALL": "C", "LC_MESSAGES": "C"})
    assert r.returncode == 0, r.stderr[-1500:]
    aus = r.stdout + r.stderr
    assert "nichts offen" in aus and "WARNING" not in aus, aus[-1500:]
    assert "lzs_archiv_tag auf dem Stand 0.1.55b" in aus
    assert "NEIN" not in aus
    alles_komprimiert()
    assert inhalt() == w
    # die Kompressionsregel aus 002 bleibt daneben bestehen
    assert q("SELECT count(*) FROM timescaledb_information.jobs WHERE proc_name = 'policy_compression' "
             f"AND hypertable_schema = '{S}' AND hypertable_name = 'archiv_stunde'") == "1"


def test_6_meldung_solange_noch_nachgerechnet_wird(datenbank) -> None:
    """0.1.57 (Prüfung Astra 21.12.2026, S1): Stehen alle Blöcke komprimiert da, während noch nachgerechnet wird
    (vollständiges Merker-Paar), meldete das Einspielen trotzdem „nichts offen“."""
    alles_komprimiert()
    # Rest aus test_4 (ein einzelner Merker wandert beim Lauf von "offen" nach "arbeit" und bliebe sonst als Ende stehen)
    q(f"DELETE FROM {S}.einstellung WHERE name LIKE 'archiv\\_tag\\_%'")
    q(f"INSERT INTO {S}.einstellung (name, wert) VALUES ('archiv_tag_offen_von', '2001-01-01 00:00+00'), "
      "('archiv_tag_offen_bis', '2001-06-01 00:00+00') ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert")
    import subprocess
    r = subprocess.run(["psql", "-h", t16.HOST, "-p", str(t16.PORT), "-U", "postgres", "-d", DB, "-X",
                        "-v", "ON_ERROR_STOP=1", "-v", f"schema={S}", "-v", "writer_pw=a", "-v", "reader_pw=b",
                        "-f", str(SQL016)], capture_output=True, text=True, timeout=600,
                       env={**os.environ, "LC_ALL": "C", "LC_MESSAGES": "C"})
    assert r.returncode == 0, r.stderr[-1500:]
    aus = r.stdout + r.stderr
    assert "arbeit" in " ".join(merker()), "nach einer Etappe von 31 Tagen steht noch Nachrechnen an"
    assert "es wird aber noch nachgerechnet" in aus and "nichts offen" not in aus and "WARNING" not in aus, aus[-1500:]
    job(8)
    assert merker() == []
    alles_komprimiert()
