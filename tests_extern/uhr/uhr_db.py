#!/usr/bin/env python3
"""Was geschieht, wenn die Uhr des db-servers falsch geht? (Prüfung 25.12.2026)

Eigener Wegwerf-Cluster unter libfaketime, mit laufendem Job-Dienst von TimescaleDB. Home Assistant (hier: dieses Programm)
hat immer die richtige Zeit und liefert alle paar Sekunden weiter. Die Uhr der Datenbank springt, bleibt einige Minuten falsch
und wird wieder gestellt. Danach muss alles dastehen wie vorher:

  * die Rohdaten der letzten 10 und die 15-Minuten-Werte der letzten 30 Tage
  * werte() für jeden früheren Zeitraum wie vor dem Sprung, ohne neue Lücken
  * keine Werte für die Zukunft
  * die Jobs laufen weiter, und was während und nach dem Sprung kam, steht auch zwei Nächte später richtig in allen Stufen,
    ohne eine Lücke, wo keine war

    python3 tests_extern/uhr/uhr_db.py --port 55440 --uhr <Datei> [--absichern] +400d -11y ...
--absichern: mit sql/861_uhr_absichern.sql, vorher eingespielt und nach dem Stellen der Uhr noch einmal ausgeführt.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import time

SQL = pathlib.Path(__file__).resolve().parents[2] / "sql"
DB, SCH = "lzs_test_uhr", "lzs_uhr"
TAGE = 40


class Cluster:
    def __init__(self, port: int, uhr: str) -> None:
        self.port, self.uhr = port, pathlib.Path(uhr)

    def psql(self, sql: str, db: str = DB, **var) -> str:
        cmd = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(self.port), "-U", "postgres", "-d", db]
        for k, v in var.items():
            cmd += ["-v", f"{k}={v}"]
        r = subprocess.run([*cmd, *(["-f", sql] if sql.endswith(".sql") else [])], input=None if sql.endswith(".sql") else
                           f"SET search_path = {SCH}, public;\n{sql}" if db == DB else sql, capture_output=True, text=True,
                           env={**os.environ, "PGOPTIONS": "-c client_min_messages=warning"})
        if r.returncode:
            raise RuntimeError(f"{sql[:120]}: {r.stderr[-800:]}")
        return r.stdout.strip()

    def stellen(self, versatz: str) -> None:
        neu = self.uhr.with_suffix(".neu")
        neu.write_text(versatz + "\n")
        os.chmod(neu, 0o644)
        os.replace(neu, self.uhr)


def einrichten(c: Cluster) -> None:
    """40 Tage Daten: zwei Zähler, zwei Messwerte, ein Text; Lebenszeichen lückenlos bis auf eine Stunde vor 5 Tagen."""
    c.psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE);", "postgres")
    for rolle in (f"{SCH}_writer", f"{SCH}_reader"):
        c.psql(f"DROP ROLE IF EXISTS {rolle};", "postgres")
    c.psql(f"CREATE DATABASE {DB};", "postgres")
    for f in sorted(SQL.glob("0*.sql")):
        c.psql(str(f), schema=SCH, writer_pw="pw1", reader_pw="pw2")
    c.psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000;")
    c.psql(f"""UPDATE einstellung SET wert = date_trunc('hour', now() - INTERVAL '{TAGE} days')::text WHERE name = 'start_neu';
        SELECT register_entitaet('sensor.zaehler1', 'kWh', 'letzter'), register_entitaet('sensor.zaehler2', 'm³', 'letzter'),
               register_entitaet('sensor.watt', 'W', 'mittel'), register_entitaet('sensor.grad', '°C', 'mittel'), register_entitaet('sensor.text', NULL, 'letzter');
        INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text)
        SELECT t + e.id * INTERVAL '1 second', e.id,
               CASE WHEN e.entity_id ~ 'zaehler' THEN round(extract(epoch FROM t)::numeric / 3600 / e.id, 3)
                    WHEN e.entity_id ~ 'text' THEN NULL ELSE round((100 + 90 * sin(extract(epoch FROM t) / 9000 / e.id))::numeric, 2) END,
               CASE WHEN e.entity_id ~ 'text' THEN 'Lage ' || (extract(epoch FROM t)::bigint / 7200) % 5 END
        FROM entitaet e, generate_series(date_trunc('minute', now() - INTERVAL '{TAGE} days'), now() - INTERVAL '2 minutes', INTERVAL '2 minutes') t
        WHERE NOT (t >= date_trunc('hour', now() - INTERVAL '5 days') AND t < date_trunc('hour', now() - INTERVAL '5 days') + INTERVAL '1 hour');
        INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
        SELECT gen_random_uuid(), t + INTERVAL '1 minute', t, t + INTERVAL '1 minute', 0, 0, 0, 0, 'ha'
        FROM generate_series(date_trunc('minute', now() - INTERVAL '29 days'), now() - INTERVAL '1 minute', INTERVAL '1 minute') t
        WHERE NOT (t >= date_trunc('hour', now() - INTERVAL '5 days') AND t < date_trunc('hour', now() - INTERVAL '5 days') + INTERVAL '1 hour');""")
    for s in ("stufe_15", "stufe_60", "stufe_tag"):
        c.psql(f"CALL refresh_continuous_aggregate('{s}', NULL, date_trunc('hour', now()));")
    for _ in range(60):
        vor = c.psql("SELECT string_agg(wert, ',' ORDER BY name) FROM einstellung WHERE name LIKE 'zm\\_%' AND name <> 'zm_lieferung_seit';")
        c.psql("CALL lzs_zeitmittel(0, NULL);")
        if vor == c.psql("SELECT string_agg(wert, ',' ORDER BY name) FROM einstellung WHERE name LIKE 'zm\\_%' AND name <> 'zm_lieferung_seit';"):
            break
    for j in ("lieferung_aufraeumen", "lzs_aufraeumen"):
        c.psql(f"CALL {j}(0, NULL);")
    c.psql("SELECT alter_job(job_id, scheduled => true, next_start => now() + INTERVAL '20 seconds') FROM timescaledb_information.jobs WHERE job_id >= 1000;")


GELIEFERT: list[float] = []


def liefern(c: Cluster) -> None:
    """Wie Home Assistant: ein paar Werte und ein Lebenszeichen, mit der richtigen Zeit (von hier, nicht von der Datenbank)."""
    t = time.time()
    GELIEFERT.append(t)
    c.psql(f"""INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text)
        SELECT to_timestamp({t}) - INTERVAL '1 second' * e.id / 10, e.id, CASE WHEN e.entity_id ~ 'zaehler' THEN round((({t})::numeric) / 3600 / e.id, 3)
               WHEN e.entity_id ~ 'text' THEN NULL ELSE 7 END, CASE WHEN e.entity_id ~ 'text' THEN 'jetzt' END FROM entitaet e;
        INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
        SELECT gen_random_uuid(), coalesce((SELECT max(bis) FROM lieferung WHERE zeilen_soll = 0 AND bis < to_timestamp({t})), to_timestamp({t - 5})), to_timestamp({t}), 0, 0, 0, 0, 'ha';""")


ABFRAGEN = {
    "Rohzeilen der letzten 9 Tage": "SELECT count(*) FROM messung WHERE zeit >= to_timestamp({t}) - INTERVAL '9 days' AND zeit < to_timestamp({t}) - INTERVAL '10 minutes'",
    "15-min-Zeilen der letzten 29 Tage": "SELECT count(*) FROM stufe_15 WHERE zeit >= to_timestamp({t}) - INTERVAL '29 days' AND zeit < to_timestamp({t}) - INTERVAL '1 hour'",
    "Lebenszeichen der letzten 25 Tage": "SELECT count(*) FROM lieferung WHERE von >= to_timestamp({t}) - INTERVAL '25 days' AND von < to_timestamp({t}) - INTERVAL '10 minutes'"}
FENSTER = {"6 Stunden": ("6 hours", "30 minutes"), "vorgestern bis gestern": ("2 days", "1 day"), "8 Tage": ("8 days", "1 hour"),
           "28 Tage": ("28 days", "1 hour"), "38 Tage": ("38 days", "1 day")}


def stand(c: Cluster, t: float) -> dict[str, str]:
    aus = {n: c.psql(q.format(t=t) + ";") for n, q in ABFRAGEN.items()}
    for e in ("sensor.zaehler1", "sensor.watt", "sensor.text"):
        for n, (von, bis) in FENSTER.items():
            r = f"FROM werte('{e}', date_trunc('hour', to_timestamp({t})) - INTERVAL '{von}', date_trunc('hour', to_timestamp({t})) - INTERVAL '{bis}')"
            aus[f"{e}, {n}"] = c.psql(f"SELECT count(*) || ' Punkte ' || md5(string_agg(zeit::text || coalesce(round(wert::numeric, 6)::text, text_wert, '-') || status, ',' ORDER BY zeit)) {r};")
            aus[f"{e}, {n}, Lücken"] = c.psql(f"SELECT coalesce(string_agg(DISTINCT status, ','), '') || ' ' || count(*) FILTER (WHERE status = 'keine_daten') {r};")
    return aus


def naechte_danach(c: Cluster) -> list[str]:
    """Zwei Nächte von Hand (die Uhr stimmt wieder) und danach alles, was seit dem Beginn kam, gegen das Gelieferte."""
    aus = []
    for _ in range(2):
        for db_job in c.psql("SELECT job_id FROM timescaledb_information.jobs WHERE job_id >= 1000 AND scheduled AND proc_name LIKE 'policy_refresh%' ORDER BY job_id;").split():
            c.psql(f"CALL run_job({db_job});")
        for _ in range(8):
            c.psql("CALL lzs_zeitmittel(0, NULL);")
        for j in ("lieferung_aufraeumen", "lzs_aufraeumen"):
            c.psql(f"CALL {j}(0, NULL);")
    ab, bis = GELIEFERT[0] - 1, GELIEFERT[-1] + 1
    for e in ("sensor.zaehler1", "sensor.watt", "sensor.text"):
        r = c.psql(f"SELECT count(*) FILTER (WHERE status = 'wert') || ' ' || count(*) FILTER (WHERE status = 'keine_daten') FROM werte('{e}', to_timestamp({ab}), to_timestamp({bis}), 'roh');")
        if r != f"{len(GELIEFERT)} 0":
            aus.append(f"{e}: {r} statt {len(GELIEFERT)} 0 (Werte, Lücken) während und nach dem Sprung")
    n = c.psql(f"SELECT count(*) || ' (' || min(beginn) || ' bis ' || max(ende) || ')' FROM luecke WHERE ende > to_timestamp({ab}) HAVING count(*) > 0;")
    if n:
        aus.append(f"falsche Lücken für immer festgehalten: {n}")
    for s in ("15", "60", "tag"):
        n = c.psql(f"""BEGIN; CREATE TEMP TABLE alt ON COMMIT DROP AS SELECT * FROM zeitmittel_{s} WHERE zeit >= _zm_raster('{s}', to_timestamp({ab}) - INTERVAL '1 day') AND zeit < _zm_raster('{s}', now());
            SELECT count(*) FROM (SELECT _zeitmittel_rechnen('{s}', _zm_raster('{s}', to_timestamp({ab}) - INTERVAL '1 day'), _zm_raster('{s}', now()))) x WHERE false;
            SELECT count(*) FROM ((SELECT * FROM alt EXCEPT SELECT * FROM zeitmittel_{s}) UNION ALL
                (SELECT * FROM zeitmittel_{s} WHERE zeit >= _zm_raster('{s}', to_timestamp({ab}) - INTERVAL '1 day') AND zeit < _zm_raster('{s}', now()) EXCEPT SELECT * FROM alt)) d; ROLLBACK;""").split()
        if n[-1] != "0":
            aus.append(f"zeitmittel_{s}: {n[-1]} Zeilen weichen von einer frischen Rechnung ab")
    # Das jüngste, noch offene Raster zeigt die Stufe erst nach dem nächsten Lauf des Verdichtungs-Jobs vollständig, wenn die Uhr vorging:
    # Den Lauf hier vorwegnehmen. Er rechnet nur nach, was die Datenbank selbst als geändert vermerkt hat.
    for s in ("stufe_15", "stufe_60"):
        c.psql(f"CALL refresh_continuous_aggregate('{s}', now() - INTERVAL '1 day', NULL);")
    for s, breite in (("stufe_15", "15 minutes"), ("stufe_60", "1 hour")):
        n = c.psql(f"""SELECT count(*) FROM (SELECT time_bucket('{breite}', zeit) AS z, entitaet_id AS e, count(wert_num) AS n FROM messung WHERE zeit >= to_timestamp({ab}) - INTERVAL '3 hours' GROUP BY 1, 2) m
            FULL JOIN (SELECT zeit AS z, entitaet_id AS e, anzahl AS n FROM {s} WHERE zeit >= time_bucket('{breite}', to_timestamp({ab}) - INTERVAL '3 hours') + INTERVAL '{breite}') s USING (z, e)
            WHERE z >= time_bucket('{breite}', to_timestamp({ab}) - INTERVAL '3 hours') + INTERVAL '{breite}' AND m.n IS DISTINCT FROM s.n;""")
        if n != "0":
            aus.append(f"{s}: {n} Raster weichen von den Rohdaten ab")
    return aus


def jobs(c: Cluster) -> str:
    return c.psql("SELECT string_agg(proc_name || ' ' || coalesce(to_char(next_start, 'YYYY-MM-DD HH24:MI'), '-'), ', ' ORDER BY job_id) "
                  "FROM timescaledb_information.job_stats JOIN timescaledb_information.jobs USING (job_id) WHERE job_id >= 1000;".replace("next_start", "job_stats.next_start"))


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=55440)
    p.add_argument("--uhr", default="/var/tmp/lzs_uhr/uhr")
    p.add_argument("--falsch", type=int, default=100, help="Sekunden mit falscher Uhr")
    p.add_argument("--danach", type=int, default=60, help="Sekunden nach dem Stellen")
    p.add_argument("--absichern", action="store_true")
    p.add_argument("versatz", nargs="+")
    a = p.parse_args([x if not x.startswith("-") or x.startswith("--") else f"\0{x}" for x in sys.argv[1:]])
    c = Cluster(a.port, a.uhr)
    schlecht = 0
    for v in (x.lstrip("\0") for x in a.versatz):
        c.stellen("+0")
        einrichten(c)
        if a.absichern:
            c.psql(str(SQL / "861_uhr_absichern.sql"), schema=SCH)
        GELIEFERT.clear()
        for _ in range(12):         # die Jobs laufen einmal mit richtiger Uhr
            liefern(c)
            time.sleep(3)
        t0 = time.time()
        vorher = stand(c, t0)
        print(f"\n=== Uhr {v} | Jobs vorher: {jobs(c)[:400]}", flush=True)
        c.stellen(v)
        ende = time.time() + a.falsch
        while time.time() < ende:
            liefern(c)
            time.sleep(4)
        c.stellen("+0")
        if a.absichern:
            c.psql(str(SQL / "861_uhr_absichern.sql"), schema=SCH)
        t1 = time.time()
        while time.time() < t1 + a.danach:
            liefern(c)
            time.sleep(4)
        nachher = stand(c, t0)
        for n, w in vorher.items():
            if nachher[n] != w:
                schlecht += 1
                print(f"  ANDERS {n}: {w} -> {nachher[n]}")
        zukunft = c.psql("""SELECT string_agg(s || ': ' || n, ', ') FROM (SELECT 'zeitmittel_15' s, count(*) n FROM zeitmittel_15 WHERE zeit > now() + INTERVAL '20 minutes'
            UNION ALL SELECT 'zeitmittel_60', count(*) FROM zeitmittel_60 WHERE zeit > now() + INTERVAL '2 hours'
            UNION ALL SELECT 'zeitmittel_tag', count(*) FROM zeitmittel_tag WHERE zeit > now() + INTERVAL '1 day') x WHERE n > 0;""")
        steht = c.psql("""SELECT string_agg(proc_name || ' erst wieder ' || to_char(s.next_start, 'YYYY-MM-DD HH24:MI'), ', ') FROM timescaledb_information.job_stats s
            JOIN timescaledb_information.jobs j USING (job_id) WHERE job_id >= 1000 AND s.next_start > now() + j.schedule_interval + INTERVAL '1 hour';""")
        merker = c.psql("SELECT string_agg(name || '=' || wert, ', ' ORDER BY name) FROM einstellung WHERE name ~ '^zm_|roh_geloescht' AND wert::timestamptz > now() + INTERVAL '20 minutes';")
        for n, w in (("Werte für die Zukunft", zukunft), ("Jobs stehen still", steht), ("Merker in der Zukunft", merker)):
            if w:
                schlecht += 1
                print(f"  BEFUND {n}: {w[:500]}")
        fehler = c.psql("SELECT string_agg(DISTINCT proc_name || ': ' || left(err_message, 160), ' | ') FROM timescaledb_information.job_errors;")
        for b in naechte_danach(c):
            schlecht += 1
            print(f"  BEFUND zwei Nächte später: {b}")
        print(f"  Meldungen der Jobs: {fehler[:700] or 'keine'}")
        print(f"  Jobs danach: {jobs(c)[:500]}", flush=True)
    print(f"\n{'ALLES IN ORDNUNG' if not schlecht else f'{schlecht} Abweichungen'}")
    return 1 if schlecht else 0


if __name__ == "__main__":
    sys.exit(main())
