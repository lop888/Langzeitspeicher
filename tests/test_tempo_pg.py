"""Tempo-Tests der Lese-Funktionen mit großer Datenmenge (seit 0.1.54).

WARUM: Am 20.12.2026 brauchte werte() am db-server 21–46 s. Der Fehler steckte seit SQL 013 in
_luecken(): logisch richtig, alle Ergebnisse stimmten, in jeder Testdatenbank mit ein paar tausend
Zeilen lief es in Millisekunden – und mehreren Prüfrunden (auch von anderen KIs) fiel es nicht auf.
Sichtbar wurde es erst mit 16 Mio. Rohzeilen und einem Sensor, der nie ausgefallen war.

WAS DIESER TEST TUT: Er baut eine Datenbank, die dem db-server im Kleinen gleicht (rund 2,5 Mio.
Rohzeilen von gut 300 Entitäten über 8 Tage, alte Tage komprimiert, Stufen verdichtet, Lieferprotokoll
mit Lebenszeichen, Fehler-Entitäten, roh_behalten mit 540.000 Zeilen, Board-Skripte 842–845,
Notfall-API 880), und ruft jede Lese-Funktion für die ungünstigen Fälle auf. Zwei Wächter je Aufruf:

  1. ZEILEN: Der Aufruf darf höchstens LZS_TEMPO_ZEILEN Zeilen anfassen (Vorgabe 100.000; die
     jüngsten, nicht komprimierten Tage haben hier rund 450.000, roh_behalten 540.000). Gezählt wird
     mit den Zählern der Datenbank (siehe messen()). Das ist der eigentliche Wächter: Er hängt nicht
     vom Rechner ab und schlägt an, wenn eine Abfrage „alles liest“ – wie _luecken() bis 0.1.54.
     Zum Vergleich: Die größten zulässigen Aufrufe (30 Tage, 1 Jahr) lesen rund 55.000 Zeilen, davon
     43.000 Lebenszeichen aus dem Lieferprotokoll.
  2. ZEIT: höchstens LZS_TEMPO_ZEIT_MS (Vorgabe 1000 ms, bei Überschreitung einmal wiederholt) –
     für das, was nur in komprimierten Tagen zu viel liest.

Der Wächter prüft sich selbst (test_waechter_erkennt_die_alten_fehler): Die Fassungen von _luecken()
aus 0.1.53 und aus der ersten Korrektur 0.1.54 müssen am Zeilen-Wächter scheitern. Und er prüft das
Ergebnis (test_luecken_gleiches_ergebnis_wie_vorher): Die schnelle Fassung muss für rund 300
Kombinationen aus Entität und Zeitraum dasselbe liefern wie die Fassung aus 0.1.53.

ERSTER LAUF (20.12.2026): Der Test fand sofort zwei weitere Stellen in _luecken(), die die erste
Korrektur übrig gelassen hatte (0.1.54b in SQL 018): Die Suche im Zeitraum las alle noch nicht
komprimierten Rohzeilen aller Entitäten, die Suche in roh_behalten die ganze Tabelle.

BEKANNT (steht unten in BEKANNT, der Test erwartet das Scheitern): „letzter Wert“ über die Sicht
ltss_kompat ohne Zeitgrenze (ORDER BY time DESC LIMIT 1) liest alle nicht komprimierten Rohzeilen.
Für den letzten Wert die Sicht aktuell nehmen oder eine Zeitgrenze mitgeben.

WANN LAUFEN LASSEN: bei JEDER Änderung an einem SQL-Skript, das eine Lese-Funktion oder Sicht anfasst
(werte, _luecken, ausfaelle, fehler_board, ltss_kompat, notfall_*), und vor jeder Freigabe. Neue
Lese-Funktionen hier in AUFRUFE eintragen.

    LZS_PG_HOST=127.0.0.1 python3 -m pytest tests/test_tempo_pg.py -q -s
    LZS_TEMPO_AUS=/pfad/tempo.md ...   schreibt die Messwerte als Tabelle (fürs Prüfpaket)

Grenzen: Die Datenbank ist kleiner als die echte (2,5 statt 16 Mio. Rohzeilen, 300 statt 2.250
Entitäten) und läuft mit der PostgreSQL-Fassung der Testumgebung. Der Zeilen-Wächter gleicht das aus,
ersetzt aber keine Messung am db-server nach dem Einspielen.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import time

import pytest

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
ALT = pathlib.Path(__file__).resolve().parent / "018_luecken_0153.sql"          # _luecken_alt  (bis 0.1.53)
ALT_0154 = pathlib.Path(__file__).resolve().parent / "018_luecken_0154.sql"     # _luecken_0154 (erste Korrektur)
DB = "lzs_test_tempo"
S = "lzst"
NS = S + "_notfall"
PW = "pw_tempo"
ZEILEN_MAX = int(os.environ.get("LZS_TEMPO_ZEILEN", "100000"))
ZEIT_MAX_MS = float(os.environ.get("LZS_TEMPO_ZEIT_MS", "1000"))
ZEIT_JOB_MS = float(os.environ.get("LZS_TEMPO_JOB_MS", "5000"))
AUS = os.environ.get("LZS_TEMPO_AUS")

pytestmark = pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt")

_ZEIT_RE = re.compile(r"^Time: ([\d.]+) ms", re.M)
_MESSUNGEN: list[tuple[str, float, int, int]] = []


def _psql(sql: str | None = None, db: str = DB, datei: pathlib.Path | None = None, **var) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, env={**os.environ, "PGTZ": "UTC"})
    if r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2000:]}")
    return r.stdout.strip()


def q(sql: str) -> str:
    return _psql(f"SET search_path TO {S}, public; {sql}")


def _dauer(sql: str) -> float:
    t = time.perf_counter()
    q(sql)
    return time.perf_counter() - t


def messen(sql: str) -> tuple[float, int, int]:
    """Abfrage ausführen und zählen, wie viele Zeilen die Datenbank dafür angefasst hat.

    Rückgabe: (Zeit in ms, gelesene Zeilen, Ergebniszeilen). Gezählt wird über die Zähler der
    Datenbank für die laufende Transaktion (pg_stat_xact_all_tables: seq_tup_read + idx_tup_fetch),
    also auch alles, was die Anweisungen IN den Funktionen lesen. Komprimierte Tage zählen nicht
    mit: Dort liest die Datenbank Pakete (bis 1.000 Zeilen), und der Zähler sagt nicht, ob sie
    ausgepackt wurden. Eine Abfrage, die „alles liest“, geht aber immer auch durch die jüngsten,
    noch nicht komprimierten Tage (hier rund 450.000 Zeilen) – daran erkennt sie der Wächter. Was
    nur in alten, komprimierten Tagen zu viel liest, fängt die Zeitgrenze.

    WICHTIG für eigene Messungen: SQL-Funktionen plant PostgreSQL (bis 17) ohne die Werte der
    Parameter. Dieselbe Abfrage, von Hand mit eingesetzten Werten ausgeführt, bekommt einen anderen,
    oft besseren Plan – und sagt deshalb nichts über die Funktion. Immer die Funktion selbst messen
    (oder PREPARE mit SET plan_cache_mode = force_generic_plan).

    Nicht über den Ausführungsplan (auto_explain): TimescaleDB 2.32 bricht bei der Ausgabe mancher
    Pläne mit Sortierausdruck ab („no tlist entry for key“) – ein Fehler nur der Plan-Ausgabe, der
    aber die Abfrage mitreißt.
    """
    skript = f"""SET search_path TO {S}, {NS}, public;
BEGIN;
\\timing on
SELECT count(*) FROM ({sql}) tempo_x;
\\timing off
SELECT 'gelesen=' || coalesce(sum(coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0)), 0)::bigint
FROM pg_stat_xact_all_tables
WHERE schemaname IN ('{S}', '{NS}', '_timescaledb_internal') AND relname NOT LIKE 'compress\\_hyper\\_%';
COMMIT;
"""
    r = subprocess.run(["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", DB, "-X", "-q", "-A", "-t",
                        "-v", "ON_ERROR_STOP=1", "-f", "-"], input=skript, capture_output=True, text=True,
                       timeout=600, env={**os.environ, "PGTZ": "UTC", "LC_ALL": "C", "LC_MESSAGES": "C"})
    if r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-1500:]}")
    zeiten = _ZEIT_RE.findall(r.stdout)
    gelesen = re.search(r"^gelesen=(\d+)", r.stdout, re.M)
    assert zeiten and gelesen, f"Ausgabe nicht lesbar: {r.stdout[-300:]}"
    ergebnis = int(next(z for z in r.stdout.splitlines() if z.strip().isdigit()))
    return float(zeiten[0]), int(gelesen.group(1)), ergebnis


# ------------------------------------------------------------------ Datenbank wie am db-server, nur kleiner

@pytest.fixture(scope="module")
def gross():
    if _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres") != "1":
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")
    _psql("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN CREATE ROLE yaml LOGIN; "
          "END IF; END $$", db="postgres")
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb")
    for f in sorted(x.name for x in SQL.glob("0*.sql")):
        _psql(datei=SQL / f, schema=S, writer_pw=PW, reader_pw=PW + "r")
    for f in ("842_fehler_ausnahmen.sql", "843_fehler_ausnahmen_ha.sql", "844_fehler_board_schnell.sql",
              "845_fehler_board_vorausrechnen.sql", "880_notfall_api.sql"):
        _psql(datei=SQL / f, schema=S)
    _psql(datei=ALT, schema=S)
    _psql(datei=ALT_0154, schema=S)
    # 0.1.55b: groessen_mb() mit Archiv-Spalten (846). 840 liegt nur auf dem db-server – hier der Nachbau.
    _psql(datei=pathlib.Path(__file__).resolve().parent / "840_nachbau.sql", schema=S)
    _psql(datei=SQL / "846_archiv_groessen.sql", schema=S)
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    q("UPDATE einstellung SET wert = (date_trunc('day', now(), 'UTC') - INTERVAL '40 days')::text WHERE name = 'start_neu'")
    q("""
      -- 300 gewöhnliche Sensoren: zusammen alle 300 ms ein Wert, 8 Tage (rund 2,3 Mio. Zeilen)
      SELECT register_entitaet('sensor.e' || i, 'W', 'mittel') FROM generate_series(1, 300) i;
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.e' || (1 + ((extract(epoch FROM t) * 10)::bigint / 3 % 300))), random() * 1000
      FROM generate_series(now() - interval '8 days', now() - interval '1 minute', interval '300 milliseconds') t;
      -- jede zweite mit Fehler-Entität im Register, 40 davon mit Ausfällen
      SELECT register_entitaet('sensor.e' || i || '#f1g', NULL, 'letzter') FROM generate_series(1, 300, 2) i;
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT now() - (k * interval '11 hours') - (i * interval '7 minutes') + (j * interval '20 minutes'),
             entitaet_nummer('sensor.e' || i || '#f1g'), (1 + i % 2) * (1 - j)
      FROM generate_series(1, 80, 2) i, generate_series(1, 16) k, generate_series(0, 1) j;

      -- DICHT: Zähler alle 20 s über 35 Tage; Fehler-Entität im Register, aber NIE ein Ausfall (der Fall vom 20.12.)
      SELECT register_entitaet('sensor.dicht', 'kWh', 'letzter');
      SELECT register_entitaet('sensor.dicht#f1g', NULL, 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.dicht'), extract(epoch FROM t) / 3600
      FROM generate_series(now() - interval '35 days', now(), interval '20 seconds') t;
      -- WACKEL: jede Minute, viele Ausfälle über die Fehler-Entität, dazu eine Markierung im Sensor
      SELECT register_entitaet('sensor.wackel', 'W', 'mittel');
      SELECT register_entitaet('sensor.wackel#f1g', NULL, 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.wackel'), 5 + extract(minute FROM t)
      FROM generate_series(now() - interval '35 days', now(), interval '1 minute') t;
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT now() - (k * interval '7 hours') + (j * interval '25 minutes'), entitaet_nummer('sensor.wackel#f1g'), 1 - j
      FROM generate_series(1, 26) k, generate_series(0, 1) j;
      INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text)
      VALUES (now() - interval '3 hours 10 minutes', entitaet_nummer('sensor.wackel'), NULL, NULL);
      -- ALTFEHLER: letzter Eintrag der Fehler-Entität liegt 7,5 Tage zurück
      SELECT register_entitaet('sensor.altfehler', 'W', 'mittel');
      SELECT register_entitaet('sensor.altfehler#f1g', NULL, 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.altfehler'), 7 FROM generate_series(now() - interval '8 days', now(), interval '1 minute') t;
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      VALUES (now() - interval '7 days 13 hours', entitaet_nummer('sensor.altfehler#f1g'), 2),
             (now() - interval '7 days 12 hours', entitaet_nummer('sensor.altfehler#f1g'), 0);
      -- STILL: seit 6 Tagen kein Wert mehr
      SELECT register_entitaet('sensor.still', 'W', 'mittel');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.still'), 3
      FROM generate_series(now() - interval '8 days', now() - interval '6 days', interval '1 minute') t;
      -- SELTEN: ein Wert am Tag
      SELECT register_entitaet('sensor.selten', 'm³', 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.selten'), extract(epoch FROM t) / 86400
      FROM generate_series(now() - interval '35 days', now(), interval '1 day') t;
      -- TEXT: Textwerte alle 10 Minuten
      SELECT register_entitaet('sensor.text', NULL, 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_text)
      SELECT t, entitaet_nummer('sensor.text'), 'zustand_' || (extract(epoch FROM t)::bigint / 600 % 5)
      FROM generate_series(now() - interval '8 days', now(), interval '10 minutes') t;

      -- RBFALL: Ausfall seit 15 Tagen, dessen Beginn nur noch in roh_behalten steht – dort zweimal derselbe
      -- Zeitpunkt (0 und 2: Ausfall gewinnt). Das Ende steht vor 2 Tagen in den Rohdaten, seitdem kommen
      -- wieder Werte (während des Ausfalls keine).
      SELECT register_entitaet('sensor.rbfall', 'W', 'mittel');
      SELECT register_entitaet('sensor.rbfall#f1g', NULL, 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.rbfall'), 1 FROM generate_series(now() - interval '2 days', now(), interval '1 minute') t;
      INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (now() - interval '2 days', entitaet_nummer('sensor.rbfall#f1g'), 0);
      INSERT INTO roh_behalten (zeit, entitaet_id, wert_num)
      SELECT now() - d, entitaet_nummer('sensor.rbfall#f1g'), w
      FROM (VALUES (interval '20 days', 1), (interval '19 days', 0), (interval '15 days', 0), (interval '15 days', 2)) v(d, w);

      -- roh_behalten wie am db-server: die Einträge der Fehler-Entitäten bleiben erhalten (SQL 013), dazu
      -- zwei dichte, vom Nutzer markierte Sensoren (zusammen rund 540.000 Zeilen, 60 Tage)
      INSERT INTO roh_behalten (zeit, entitaet_id, wert_num)
      SELECT now() - interval '8 days' - (k * interval '31 hours') - (i * interval '13 minutes') + (j * interval '40 minutes'),
             entitaet_nummer('sensor.e' || i || '#f1g'), (1 + i % 2) * (1 - j)
      FROM generate_series(1, 300, 2) i, generate_series(1, 20) k, generate_series(0, 1) j;
      INSERT INTO roh_behalten (zeit, entitaet_id, wert_num)
      SELECT now() - interval '8 days' - (k * interval '19 hours') + (j * interval '50 minutes'),
             entitaet_nummer('sensor.wackel#f1g'), 1 - j
      FROM generate_series(1, 30) k, generate_series(0, 1) j;
      INSERT INTO roh_behalten (zeit, entitaet_id, wert_num)
      VALUES (now() - interval '20 days', entitaet_nummer('sensor.altfehler#f1g'), 1),
             (now() - interval '19 days 20 hours', entitaet_nummer('sensor.altfehler#f1g'), 0);
      INSERT INTO roh_behalten (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.e' || (2 + 2 * ((extract(epoch FROM t)::bigint / 20) % 2))), 1
      FROM generate_series(now() - interval '70 days', now() - interval '8 days', interval '10 seconds') t;
      INSERT INTO einstellung (name, wert) VALUES ('roh_behalten_bis', (now() - interval '8 days')::text)
      ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;

      -- letzter Wert jeder Entität
      INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text)
      SELECT DISTINCT ON (m.entitaet_id) m.entitaet_id, m.zeit, m.wert_num, m.wert_text
      FROM messung m ORDER BY m.entitaet_id, m.zeit DESC
      ON CONFLICT (entitaet_id) DO NOTHING;

      -- Lieferprotokoll: alle 5 s eine Lieferung (8 Tage), jede Minute ein Lebenszeichen (30 Tage),
      -- vor 3 Tagen zwei Stunden ohne HA
      INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
      SELECT gen_random_uuid(), t, t + interval '5 seconds', 20, 0, 20, 0, 'tempo'
      FROM generate_series(now() - interval '8 days', now(), interval '5 seconds') t;
      INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
      SELECT gen_random_uuid(), t, t + interval '1 minute', 0, 0, 0, 0, 'tempo'
      FROM generate_series(now() - interval '30 days', now(), interval '1 minute') t
      WHERE t NOT BETWEEN now() - interval '3 days 2 hours' AND now() - interval '3 days';
      """)
    # wie am db-server: Stufen verdichten, Zeitmittel rechnen, alte Tage komprimieren
    for stufe, rand in (("stufe_15", "15 minutes"), ("stufe_60", "1 hour"), ("stufe_tag", "1 day")):
        _psql(f"CALL refresh_continuous_aggregate('{S}.{stufe}', now() - interval '36 days', now() - interval '{rand}')")
    for _ in range(60):
        vor = q("SELECT string_agg(name || '=' || wert, ',' ORDER BY name) FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag')")
        _psql(f"CALL {S}.lzs_zeitmittel(0, NULL)")
        if vor == q("SELECT string_agg(name || '=' || wert, ',' ORDER BY name) FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag')"):
            break
    _psql(f"SELECT count(compress_chunk(c, if_not_compressed => true)) "
          f"FROM show_chunks('{S}.messung', older_than => now() - interval '1 day') c")
    q("CALL fehler_board_rechnen(); ANALYZE;")
    _psql(f"SELECT {NS}.notfall_sperre_setzen(true, 'Tempo-Test')")
    yield int(q("SELECT count(*) FROM messung"))
    if AUS and _MESSUNGEN:
        zeilen = ["| Aufruf | ms | gelesene Zeilen | Ergebniszeilen |", "|---|---:|---:|---:|"]
        zeilen += [f"| `{n}` | {ms:.0f} | {gr} | {erg} |" for n, ms, gr, erg in sorted(_MESSUNGEN, key=lambda m: -m[1])]
        pathlib.Path(AUS).write_text("\n".join(zeilen) + "\n", encoding="utf-8")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")


# ------------------------------------------------------------------ Aufrufe

ENTITAETEN = ["sensor.dicht", "sensor.wackel", "sensor.altfehler", "sensor.rbfall", "sensor.still", "sensor.selten",
              "sensor.text", "sensor.e7", "sensor.e2", "sensor.gibt_es_nicht"]
FENSTER = {
    "1h": ("now() - interval '1 hour'", "now()"),
    "1d": ("now() - interval '1 day'", "now()"),
    "7d": ("now() - interval '7 days'", "now()"),
    "30d": ("now() - interval '30 days'", "now()"),
    "1j": ("now() - interval '365 days'", "now()"),
    "alt2d": ("now() - interval '5 days'", "now() - interval '3 days'"),
}


def _aufrufe() -> list[tuple[str, str]]:
    a: list[tuple[str, str]] = []
    for e in ENTITAETEN:
        k = e.split(".")[1]
        for f, (von, bis) in FENSTER.items():
            a.append((f"werte auto {k} {f}", f"SELECT * FROM werte('{e}', {von}, {bis}, NULL, 400)"))
            a.append((f"_luecken {k} {f}", f"SELECT * FROM _luecken(entitaet_nummer('{e}'), '{e}', {von}, {bis})"))
        for stufe, fenster in (("roh", ("1h", "1d")), ("15", ("1d", "7d", "alt2d")), ("60", ("7d", "30d")),
                               ("tag", ("30d", "1j"))):
            for f in fenster:
                von, bis = FENSTER[f]
                a.append((f"werte {stufe} {k} {f}", f"SELECT * FROM werte('{e}', {von}, {bis}, '{stufe}', NULL)"))
    for e in ("sensor.dicht", "sensor.wackel", "sensor.text"):
        k = e.split(".")[1]
        for f, (von, bis) in FENSTER.items():
            a.append((f"notfall_verlauf {k} {f}", f"SELECT * FROM notfall_verlauf('{e}', {von}, {bis})"))
        a.append((f"notfall_wert {k}", f"SELECT * FROM notfall_wert('{e}')"))
        a.append((f"aktuell {k}", f"SELECT * FROM aktuell WHERE entity_id = '{e}'"))
        a.append((f"ltss_kompat letzter {k}",
                  f"SELECT state FROM ltss_kompat WHERE entity_id = '{e}' ORDER BY time DESC LIMIT 1"))
        a.append((f"ltss_kompat 1d {k}",
                  f"SELECT * FROM ltss_kompat WHERE entity_id = '{e}' AND time > now() - interval '1 day'"))
        a.append((f"ltss_kompat alt {k}",
                  f"SELECT * FROM ltss_kompat WHERE entity_id = '{e}' AND time BETWEEN now() - interval '20 days' "
                  f"AND now() - interval '19 days'"))
    a += [
        ("notfall_suche dic", "SELECT * FROM notfall_suche('dic')"),
        ("notfall_suche zwei Wörter", "SELECT * FROM notfall_suche('sensor e12')"),
        ("notfall_suche ohne Treffer", "SELECT * FROM notfall_suche('gibtesnicht')"),
        ("notfall_status", "SELECT * FROM notfall_status()"),
        ("groessen_mb", "SELECT * FROM groessen_mb()"),        # YAML-Sensor "LZS Größe", alle 30 s (0.1.55b: mit Archiv)
        ("ausfaelle 30d", "SELECT * FROM ausfaelle()"),
        ("ausfaelle 1d", "SELECT * FROM ausfaelle(now() - interval '1 day', now())"),
        ("ausfall_rangliste", "SELECT * FROM ausfall_rangliste(30)"),
        ("fehler_board", "SELECT * FROM fehler_board()"),
        ("aktuell alle", "SELECT * FROM aktuell"),
        ("system_zustand", "SELECT * FROM system_zustand"),
        ("lieferung_24h", "SELECT * FROM lieferung_24h"),
        ("verdichtung_rueckstand", "SELECT * FROM verdichtung_rueckstand"),
    ]
    return a


AUFRUFE = _aufrufe()

# Was die Jobs am Server rechnen (alle 5 Minuten bzw. stündlich): Sie dürfen viel lesen – fehler_board_live
# zählt zum Beispiel ganz roh_behalten für den Füllstand. Hier gilt nur eine großzügige Zeitgrenze.
JOBS = [
    ("fehler_board_live", "SELECT * FROM fehler_board_live()"),
    ("fehler_board_rechnen", "CALL fehler_board_rechnen()"),
]

# Bekannte Grenzen: Aufrufe, die heute zu viel lesen und (noch) nicht geändert sind. Der Test erwartet
# das Scheitern – wird einer davon schnell, meldet pytest das (XPASS), und der Eintrag kann weg.
BEKANNT = {
    name: "Sicht ltss_kompat: ORDER BY time DESC LIMIT 1 ohne Zeitgrenze liest alle nicht komprimierten "
          "Rohzeilen – für den letzten Wert die Sicht aktuell nehmen oder eine Zeitgrenze mitgeben"
    for name, _ in AUFRUFE if name.startswith("ltss_kompat letzter ")
}


def _messen_zweimal(sql: str, grenze_ms: float) -> tuple[float, int, int]:
    ms, zeilen, ergebnis = messen(sql)
    if ms > grenze_ms:                      # Zeit schwankt mit dem Rechner: einmal wiederholen, die bessere zählt
        ms2, zeilen, ergebnis = messen(sql)
        ms = min(ms, ms2)
    return ms, zeilen, ergebnis


@pytest.mark.parametrize("name,sql", AUFRUFE, ids=[n.replace(" ", "_") for n, _ in AUFRUFE])
def test_lese_funktion_liest_nicht_alles(gross, name, sql, request) -> None:
    if name in BEKANNT:
        request.applymarker(pytest.mark.xfail(reason=BEKANNT[name], strict=True))
    if name == "fehler_board":              # am Server rechnet der Job alle 5 Minuten vor; älter als 15 Minuten = live
        q("CALL fehler_board_rechnen()")
    ms, zeilen, ergebnis = _messen_zweimal(sql, ZEIT_MAX_MS)
    _MESSUNGEN.append((name, ms, zeilen, ergebnis))
    assert zeilen <= ZEILEN_MAX, (
        f"{name}: {zeilen} Zeilen angefasst (Grenze {ZEILEN_MAX}, Rohdaten {gross}) – die Abfrage liest zu viel")
    assert ms <= ZEIT_MAX_MS, f"{name}: {ms:.0f} ms (Grenze {ZEIT_MAX_MS:.0f} ms)"


@pytest.mark.parametrize("name,sql", JOBS, ids=[n for n, _ in JOBS])
def test_job_rechnung_bleibt_im_rahmen(gross, name, sql) -> None:
    if sql.startswith("CALL "):
        ms = 1000 * _dauer(sql)
        _MESSUNGEN.append((name + " (Job)", ms, 0, 0))
    else:
        ms, zeilen, ergebnis = _messen_zweimal(sql, ZEIT_JOB_MS)
        _MESSUNGEN.append((name + " (Job)", ms, zeilen, ergebnis))
    assert ms <= ZEIT_JOB_MS, f"{name}: {ms:.0f} ms (Grenze {ZEIT_JOB_MS:.0f} ms)"


def test_datenbank_ist_gross_genug(gross) -> None:
    assert gross > 2_300_000, gross
    assert int(q("SELECT count(*) FROM timescaledb_information.chunks WHERE hypertable_schema = current_schema() "
                 "AND hypertable_name = 'messung' AND is_compressed")) >= 6
    assert int(q("SELECT count(*) FROM timescaledb_information.chunks WHERE hypertable_schema = current_schema() "
                 "AND hypertable_name = 'messung' AND NOT is_compressed")) >= 1
    assert int(q("SELECT count(*) FROM lieferung")) > 150_000
    assert int(q("SELECT count(*) FROM roh_behalten")) > 500_000
    assert int(q("SELECT count(DISTINCT entitaet_id) FROM roh_behalten")) > 100
    # die Aufrufe liefern wirklich etwas (sonst misst der Test leere Abfragen)
    for name, minimum in (("werte auto dicht 1d", 50), ("werte roh dicht 1h", 150), ("ausfaelle 30d", 100),
                          ("notfall_verlauf wackel 7d", 100), ("ltss_kompat 1d dicht", 4000), ("_luecken wackel 7d", 20)):
        treffer = [m for m in _MESSUNGEN if m[0] == name]
        if treffer:
            assert treffer[0][3] >= minimum, (name, treffer[0])


@pytest.mark.parametrize("fn,was", [("_luecken_alt", "bis 0.1.53"), ("_luecken_0154", "erste Korrektur 0.1.54")])
def test_waechter_erkennt_die_alten_fehler(gross, fn, was) -> None:
    """Gegenprobe: Die früheren Fassungen von _luecken() müssen am Zeilen-Wächter scheitern, die heutige nicht."""
    for e in ("sensor.dicht", "sensor.still"):          # mit Fehler-Entität ohne Einträge / ganz ohne Fehler-Entität
        _ms, alt, _n = messen(f"SELECT * FROM {fn}(entitaet_nummer('{e}'), '{e}', now() - interval '1 hour', now())")
        _ms, neu, _n = messen(f"SELECT * FROM _luecken(entitaet_nummer('{e}'), '{e}', now() - interval '1 hour', now())")
        assert alt > ZEILEN_MAX, f"der Wächter hätte den Fehler ({was}) bei {e} nicht bemerkt ({alt} Zeilen)"
        assert neu <= ZEILEN_MAX and alt > 20 * max(neu, 1), (e, alt, neu)


# Zeiträume für den Vergleich: auch solche, die in roh_behalten reichen oder die Grenze (8 Tage) überspannen
_VGL_FENSTER = {**FENSTER,
                "rb": ("now() - interval '25 days'", "now() - interval '15 days'"),
                "rb_tie": ("now() - interval '15 days 1 hour'", "now() - interval '14 days'"),
                "grenze": ("now() - interval '12 days'", "now() - interval '7 days'"),
                "kurz_alt": ("now() - interval '5 hours'", "now() - interval '2 hours'")}
_VGL_ENTITAETEN = ENTITAETEN + [f"sensor.e{i}" for i in range(1, 25) if i not in (2, 7)]


def _vergleich(fn: str) -> tuple[int, int, int, str]:
    """(verglichen, davon mit Ausfall, abweichend, Beispiele) – neu und alt in EINER Anweisung (gleiches now())."""
    ent = ", ".join(f"('{e}')" for e in _VGL_ENTITAETEN)
    fen = ", ".join(f"('{k}', {von}, {bis})" for k, (von, bis) in _VGL_FENSTER.items())
    text = ("(SELECT coalesce(string_agg(coalesce(l.beginn::text, '-') || '|' || coalesce(l.ende::text, '-') || '|' || l.status, "
            "',' ORDER BY l.beginn, l.ende, l.status), '') FROM {fn}(entitaet_nummer(e.n), e.n, f.von, f.bis) l)")
    aus = q(f"""
      WITH e(n) AS (VALUES {ent}), f(k, von, bis) AS (VALUES {fen}),
      v AS MATERIALIZED (SELECT e.n, f.k, {text.format(fn='_luecken')} AS neu, {text.format(fn=fn)} AS alt FROM e, f)
      SELECT count(*) || ';' || count(*) FILTER (WHERE neu LIKE '%ausfall%') || ';' || count(*) FILTER (WHERE neu <> alt)
             || ';' || coalesce(string_agg(n || ' ' || k || ': neu=' || left(neu, 120) || ' alt=' || left(alt, 120), ' // ')
                                FILTER (WHERE neu <> alt), '')
      FROM v""")
    n, mit, ab, bsp = aus.split(";", 3)
    return int(n), int(mit), int(ab), bsp


@pytest.mark.parametrize("fn", ["_luecken_alt", "_luecken_0154"])
def test_luecken_gleiches_ergebnis_wie_vorher(gross, fn) -> None:
    n, mit_ausfall, abweichend, beispiele = _vergleich(fn)
    assert n == len(_VGL_ENTITAETEN) * len(_VGL_FENSTER) and n >= 300, n
    assert abweichend == 0, f"{abweichend} von {n} Ergebnissen weichen von {fn} ab: {beispiele[:1500]}"
    assert mit_ausfall >= 60, f"nur {mit_ausfall} von {n} Vergleichen enthalten einen Ausfall – der Vergleich prüft zu wenig"


@pytest.mark.parametrize("e,von,bis", [
    ("sensor.dicht", "now() - interval '2 hours'", "now() - interval '1 hour'"),      # 180 Rohzeilen, keine Lücke
    ("sensor.wackel", "now() - interval '9 hours'", "now() - interval '2 hours'"),     # mit Ausfall und Markierung
    ("sensor.text", "now() - interval '1 day'", "now() - interval '1 hour'"),
    ("sensor.e2", "now() - interval '9 days'", "now() - interval '7 days'"),          # roh_behalten und Rohdaten
    ("sensor.rbfall", "now() - interval '3 days'", "now() - interval '1 day'"),
    ("sensor.altfehler", "now() - interval '3 hours'", "now() - interval '1 hour'"),
])
def test_werte_automatik_an_der_grenze_von_max_punkte(gross, e, von, bis) -> None:
    """0.1.54b: werte() zählt für die Automatik nur noch bis max_punkte + 1. Genau an der Grenze muss gelten:
    Passen die Rohzeilen (mit Lückenzeilen) gerade noch, kommen die Rohdaten; bei einer weniger nicht mehr.
    (Zeiträume mit vielen Rohzeilen: Die Tagesstufe als letzte Wahl darf max_punkte überschreiten.)"""
    # 0.1.56: Grenzen einmal festhalten. Mit now() in jeder Abfrage wanderte das Fenster zwischen den
    # Abfragen weiter; lag gerade eine Zeile an der Grenze, zählte die zweite Abfrage eine mehr oder weniger
    # (im Lauf vom 21.12.2026: 5.271 statt 5.270) – der Test scheiterte dann ohne Fehler im Code.
    von, bis = (f"'{x}'::timestamptz" for x in q(f"SELECT ({von})::text || ';' || ({bis})::text").split(";"))
    roh = int(q(f"SELECT count(*) FROM werte('{e}', {von}, {bis}, 'roh', NULL)"))
    assert roh >= 5, (e, roh)
    def auto(maxp: int) -> tuple[int, str]:
        n, gleich = q(f"""
          WITH z AS (SELECT {von} AS von, {bis} AS bis),
          a AS MATERIALIZED (SELECT w.* FROM z, werte('{e}', z.von, z.bis, NULL, {maxp}) w),
          r AS MATERIALIZED (SELECT w.* FROM z, werte('{e}', z.von, z.bis, 'roh', NULL) w)
          SELECT (SELECT count(*) FROM a) || ';' ||
                 (NOT EXISTS (SELECT * FROM a EXCEPT ALL SELECT * FROM r) AND NOT EXISTS (SELECT * FROM r EXCEPT ALL SELECT * FROM a))
          """).split(";")
        return int(n), gleich
    assert auto(roh) == (roh, "true"), "die Rohdaten passen genau und müssen kommen"
    assert auto(2147483647) == (roh, "true"), "größtes max_punkte: kein Überlauf beim Zählen"
    n, gleich = auto(roh - 1)
    assert n <= roh - 1 and gleich == "false", f"{e}: {n} Zeilen bei max_punkte {roh - 1} – die Automatik hat falsch gezählt"


def test_luecken_ausfall_aus_roh_behalten(gross) -> None:
    """Der Beginn steht nur in roh_behalten, dort zweimal zum selben Zeitpunkt (0 und 2): Ausfall gewinnt."""
    e = "sensor.rbfall"
    def zeilen(von: str, bis: str) -> str:
        return q(f"SELECT coalesce(string_agg(round(extract(epoch FROM now() - beginn) / 86400)::text || '|' || "
                 f"coalesce(round(extract(epoch FROM now() - ende) / 86400)::text, '-') || '|' || status, ',' ORDER BY beginn), '') "
                 f"FROM _luecken(entitaet_nummer('{e}'), '{e}', {von}, {bis}) WHERE status = 'ausfall'")
    assert zeilen("now() - interval '5 days'", "now() - interval '3 days'") == "15|-|ausfall"      # läuft durch den Zeitraum
    assert zeilen("now() - interval '5 days'", "now()") == "15|2|ausfall"                            # Ende aus den Rohdaten
    assert zeilen("now() - interval '1 day'", "now()") == ""                                          # schon vorbei
    assert zeilen("now() - interval '18 days'", "now() - interval '16 days'") == ""                  # zwischen den Ausfällen
    assert zeilen("now() - interval '21 days'", "now() - interval '18 days'") == "20|19|ausfall"
