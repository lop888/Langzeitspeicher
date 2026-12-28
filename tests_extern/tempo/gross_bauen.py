"""Eine Datenbank in der Größe der echten bauen, wahlweise mit mehreren Jahren Bestand (Prüfung 26.12.2026, 0.1.65).

Vorbild: db-server im Dezember 2026 – rund 2.250 Entitäten, 1,65 Mio. Rohzeilen am Tag, 10 Tage Rohdaten, 30 Tage in
15-Minuten-Werten, Stunden- und Tageswerte seit dem Start, dazu 2,4 Mio. Stundenwerte aus dem Import (Archiv), alle 5 s eine
Lieferung und jede Minute ein Lebenszeichen (30 Tage). Mit --jahre 5 kommen fünf Jahre Stunden- und Tageswerte dazu: So groß
wird die Datenbank im Lauf der Zeit, denn diese beiden Stufen werden nie gelöscht.

    python3 gross_bauen.py --port 55450 --db lzs_gross --jahre 0
    python3 gross_bauen.py --port 55450 --db lzs_jahre --jahre 5
    python3 gross_bauen.py --port 5432 --db lzs --stand12 ORDNER   die stabile Datenbank der 0.1.22 (Schema 12), um den Umstieg in
                                                                   echter Größe zu messen; ORDNER enthält deren Skripte

Nur gegen einen Wegwerf-Cluster. Die Stundenwerte der alten Jahre schreibt das Skript direkt in die Tabellen der Stufen
(über Rohdaten zu gehen, dauerte Tage); die letzten 32 Tage entstehen auf dem gewöhnlichen Weg.
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import time

HIER = pathlib.Path(__file__).resolve().parent
QUELLE = HIER.parent.parent
SQL = QUELLE / "sql"
S = "lzs"

# Gruppen: Name, Anzahl, Sekunden zwischen zwei Werten, Art, Einheit, wie der Wert entsteht (t = Zeit, i = laufende Nummer)
GRUPPEN = [
    ("dicht",   60,      5, "mittel",  "W",   "400 + i * 7 + 300 * sin(extract(epoch FROM t) / 700 + i)"),
    ("mess",   150,     35, "mittel",  "°C",  "20 + i % 9 + 4 * sin(extract(epoch FROM t) / 20000 + i)"),
    ("zaehler", 250,   200, "letzter", "kWh", "round((extract(epoch FROM t) - 1500000000) / 36000.0 * (1 + i % 5) + i * 100, 3)"),
    ("ruhig",   600,   900, "mittel",  "%",   "50 + i % 40 + 5 * cos(extract(epoch FROM t) / 9000 + i)"),
    ("text",    120,  1800, "letzter", None,  None),
    ("bool",    170,  2400, "letzter", None,  "((extract(epoch FROM t)::bigint / 2400) + i) % 2"),
    ("selten",  900, 21600, "letzter", "m³",  "round((extract(epoch FROM t) - 1500000000) / 86400.0 + i, 2)"),
]


def psql(sql: str | None, a, db: str | None = None, datei: pathlib.Path | None = None, **var) -> str:
    cmd = ["psql", "-X", "-q", "-A", "-t", "-h", "127.0.0.1", "-p", str(a.port), "-U", "postgres", "-d", db or a.db, "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    r = subprocess.run(cmd + (["-f", str(datei)] if datei else ["-f", "-"]), input=None if datei else sql, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"{datei or sql[:400]}\n{r.stderr[-1500:]}")
    return r.stdout.strip()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=55450)
    p.add_argument("--db", default="lzs_gross")
    p.add_argument("--jahre", type=int, default=0)
    p.add_argument("--roh", type=int, default=10, help="Tage mit vollen Rohdaten")
    p.add_argument("--duenn", type=float, default=1.0, help="nur diesen Anteil der Entitäten je Gruppe")
    p.add_argument("--stand12", type=pathlib.Path, help="Schema 12 aus diesem Ordner statt des heutigen")
    a = p.parse_args()
    t0 = time.monotonic()

    def sag(*x) -> None:
        print(f"{time.monotonic() - t0:7.0f} s ", *x, flush=True)

    psql(f"DROP DATABASE IF EXISTS {a.db} WITH (FORCE)", a, "postgres")
    psql(f"CREATE DATABASE {a.db}", a, "postgres")
    psql("CREATE EXTENSION IF NOT EXISTS timescaledb", a)
    psql("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN CREATE ROLE yaml LOGIN; END IF; END $$", a, "postgres")
    if psql("SELECT 1 FROM pg_roles WHERE rolname = 'lzs_writer'", a, "postgres"):
        psql(f"SELECT 1", a)
    skripte = sorted(SQL.glob("0*.sql"))
    if a.stand12:
        skripte = [*sorted((a.stand12 / "lzs-db-einrichten" / "sql").glob("0*.sql")), a.stand12 / "lzs-0.1.22" / "sql" / "012_erstellt.sql"]
    for f in skripte:
        text = f.read_text(encoding="utf-8")
        if "CREATE ROLE" in text and psql("SELECT 1 FROM pg_roles WHERE rolname = 'lzs_writer'", a, "postgres"):
            text = text.replace("CREATE ROLE", "-- (Rolle gibt es schon) CREATE ROLE")
            psql("\n".join(["\\set schema " + S, "\\set writer_pw pw", "\\set reader_pw pw"]) + "\n" + text, a)
        else:
            psql(None, a, datei=f, schema=S, writer_pw="pw", reader_pw="pw")
    if not a.stand12:
        for n in ("842", "843", "844", "845"):
            psql(None, a, datei=next(SQL.glob(f"{n}_*.sql")), schema=S)
        nachbau = QUELLE / "tests" / "840_nachbau.sql"
        psql(None, a, datei=nachbau, schema=S)
        for n in ("846", "861", "880"):
            psql(None, a, datei=next(SQL.glob(f"{n}_*.sql")), schema=S)
    psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000", a)
    psql(f"ALTER DATABASE {a.db} SET search_path = {S}, public", a)
    sag("Schema steht")

    # ---- Entitäten
    for name, n, takt, art, einheit, _w in GRUPPEN:
        n = max(1, int(n * a.duenn))
        eh = f"'{einheit}'" if einheit else "NULL"
        psql(f"SELECT count(*) FROM generate_series(1, {n}) i, LATERAL register_entitaet('sensor.{name}_' || lpad(i::text, 3, '0'), {eh}, '{art}') r", a)
    if not a.stand12:
        psql("SELECT count(*) FROM (SELECT entity_id FROM entitaet WHERE entity_id NOT LIKE '%#f1g' AND id % 5 < 2 ORDER BY id) e, LATERAL register_entitaet(entity_id || '#f1g', NULL, 'letzter') r", a)
    start = f"(date_trunc('day', now()) - INTERVAL '32 days' - INTERVAL '{365 * a.jahre} days')"
    psql(f"UPDATE einstellung SET wert = {start}::text WHERE name = 'start_neu'", a)
    sag(psql("SELECT count(*) || ' Entitäten' FROM entitaet", a))

    # ---- Archiv (Import): ein Jahr Stundenwerte aus HA, davor dünner bis 2019
    psql(f"""SET maintenance_work_mem = '512MB';
        INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
        SELECT t, e.id, 10 * (e.id % 50) + 5, 1 + e.id % 20, (e.id % 50) + extract(epoch FROM t) / 1e6, 'ha'
        FROM (SELECT id, row_number() OVER (ORDER BY id) AS nr FROM entitaet WHERE entity_id LIKE ANY (ARRAY['sensor.dicht%', 'sensor.mess%', 'sensor.zaehler%'])
              AND entity_id NOT LIKE '%#f1g') e,
             generate_series({start} - INTERVAL '365 days', {start} - INTERVAL '1 hour', INTERVAL '1 hour') t WHERE e.nr <= 250;
        INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
        SELECT t, e.id, 10, 1, (e.id % 50) + extract(epoch FROM t) / 1e6, 'ltss_60'
        FROM (SELECT id, row_number() OVER (ORDER BY id) AS nr FROM entitaet WHERE entity_id LIKE 'sensor.zaehler%' AND entity_id NOT LIKE '%#f1g') e,
             generate_series({start} - INTERVAL '7 years', {start} - INTERVAL '365 days 1 hour', INTERVAL '6 hours') t WHERE e.nr <= 60;
        CALL refresh_continuous_aggregate('archiv_tag', NULL, NULL);
        SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('archiv_stunde') c;""", a)
    sag("Archiv:", psql("SELECT count(*) FROM archiv_stunde", a), "Stundenwerte")

    # ---- alte Jahre: Stunden- und Tageswerte unmittelbar in die Tabellen der Stufen
    if a.jahre:
        mat = dict(z.split("|") for z in psql("""SELECT view_name || '|' || format('%I.%I', materialization_hypertable_schema, materialization_hypertable_name)
                                                 FROM timescaledb_information.continuous_aggregates""", a).splitlines())
        schritt = 60
        for ab in range(365 * a.jahre, 0, -schritt):
            von, bis = f"({start} + INTERVAL '{365 * a.jahre - ab} days')", f"({start} + INTERVAL '{min(365 * a.jahre, 365 * a.jahre - ab + schritt)} days')"
            for stufe, takt, faktor in (("stufe_60", "1 hour", 3600), ("stufe_tag", "1 day", 86400)):
                zm = stufe.replace("stufe", "zeitmittel")
                psql(f"""SET synchronous_commit = off;
                    CREATE TEMP TABLE n ON COMMIT PRESERVE ROWS AS
                    SELECT t AS zeit, e.id AS entitaet_id, 10.0 * (e.id % 50) + extract(hour FROM t) AS w, 1 + e.id % 60 AS anzahl,
                           e.id + extract(epoch FROM t) / 1e5 AS letzter, CASE WHEN e.entity_id LIKE 'sensor.text%' THEN 'zustand' END AS tx
                    FROM generate_series({von}, {bis} - INTERVAL '1 hour', INTERVAL '{takt}') t,
                         (SELECT id, entity_id FROM entitaet WHERE entity_id NOT LIKE '%#f1g') e
                    WHERE e.entity_id NOT LIKE 'sensor.selten%' OR (extract(epoch FROM t)::bigint / {faktor} + e.id) % {5 if stufe == 'stufe_60' else 1} = 0;
                    INSERT INTO {mat[stufe]} (zeit, entitaet_id, summe, anzahl, letzter, letzter_text)
                    SELECT zeit, entitaet_id, CASE WHEN tx IS NULL THEN w * anzahl END, CASE WHEN tx IS NULL THEN anzahl ELSE 0 END, CASE WHEN tx IS NULL THEN letzter END, tx FROM n;
                    INSERT INTO {zm} (zeit, entitaet_id, integral, dauer)
                    SELECT n.zeit, n.entitaet_id, w * {faktor}, {faktor} FROM n JOIN entitaet e ON e.id = n.entitaet_id WHERE tx IS NULL AND e.art = 'mittel';""", a)
        for tab in (mat["stufe_60"], mat["stufe_tag"], "zeitmittel_60", "zeitmittel_tag"):
            alt = "3 months" if "60" in tab or tab == mat["stufe_60"] else "1 year"
            psql(f"SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('{tab}', older_than => now() - INTERVAL '{alt}') c", a)
        sag(f"{a.jahre} Jahre:", psql(f"SELECT count(*) FROM {mat['stufe_60']}", a), "Stundenwerte,", psql(f"SELECT count(*) FROM {mat['stufe_tag']}", a), "Tageswerte")

    # ---- die letzten 32 Tage auf dem gewöhnlichen Weg: Rohdaten, verdichten, Zeitmittel, packen, löschen
    for tag in range(32, -1, -1):
        von, bis = f"(date_trunc('day', now()) - INTERVAL '{tag} days')", f"least(date_trunc('day', now()) - INTERVAL '{tag - 1} days', now())"
        voll = tag <= a.roh
        teile = []
        for name, _n, takt, _art, _eh, w in GRUPPEN:
            tk = takt if voll else max(takt, 900)
            wert = f"round(({w})::numeric, 3)::float8, NULL::text" if w else "NULL::float8, 'zustand_' || ((extract(epoch FROM t)::bigint / 1800 + i) % 5)"
            teile.append(f"SELECT t + (i % 97) * INTERVAL '1 second' * {min(tk, 97)} / 97, e.id, {wert} FROM (SELECT id, right(entity_id, 3)::int AS i FROM entitaet "
                         f"WHERE entity_id LIKE 'sensor.{name}\\_%' AND entity_id NOT LIKE '%#f1g') e, generate_series({von}, {bis} - INTERVAL '2 minutes', INTERVAL '{tk} seconds') t")
        teile.append(f"SELECT {von} + (e.id % 1300 + k * 3) * INTERVAL '1 minute', e.id, (k % 2 = 0)::int, NULL FROM entitaet e, generate_series(0, 3) k "
                     f"WHERE entity_id LIKE '%#f1g' AND (e.id + {tag}) % 9 = 0 AND {von} + (e.id % 1300 + 10) * INTERVAL '1 minute' < now()")
        psql("SET synchronous_commit = off; INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text)\n" + "\nUNION ALL ".join(teile), a)
        # verdichten: ganze Raster bis zur letzten vollen Grenze
        psql(f"CALL refresh_continuous_aggregate('stufe_15', {von} - INTERVAL '15 minutes', least({bis}, date_bin('15 minutes', now(), '2000-01-01')))", a)
        psql(f"CALL refresh_continuous_aggregate('stufe_60', {von} - INTERVAL '1 hour', least({bis}, date_trunc('hour', now())))", a)
        if tag > 0:
            psql(f"SELECT _zeitmittel_rechnen('15', {von}, {bis}); SELECT _zeitmittel_rechnen('60', {von}, {bis}); SELECT _zeitmittel_rechnen('tag', {von}, {bis})", a)
        if tag > 1:
            psql("SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('messung', older_than => " + bis + ") c", a)
        if tag % 8 == 0:
            sag(f"Tag −{tag}:", psql("SELECT approximate_row_count('messung')", a), "Rohzeilen (geschätzt)")
    psql("CALL refresh_continuous_aggregate('stufe_tag', now() - INTERVAL '33 days', date_trunc('day', now()))", a)
    psql(f"""INSERT INTO roh_behalten (zeit, entitaet_id, wert_num)
             SELECT m.zeit, m.entitaet_id, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id
             WHERE e.entity_id LIKE '%#f1g' AND m.zeit < now() - INTERVAL '10 days';
             INSERT INTO einstellung (name, wert) VALUES ('roh_behalten_bis', date_trunc('day', now() - INTERVAL '10 days')::text) ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
             INSERT INTO einstellung (name, wert) SELECT 'zm_' || s, date_trunc('day', now())::text FROM unnest(ARRAY['15', '60', 'tag']) s ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
             INSERT INTO einstellung (name, wert) VALUES ('zm_lieferung_seit', now()::text) ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
             SELECT count(*) FROM drop_chunks('messung', older_than => date_trunc('day', now() - INTERVAL '10 days'));""", a)
    sag("Rohdaten:", psql("SELECT count(*) FROM messung", a), "Zeilen")

    psql("""SET synchronous_commit = off;
        INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text)
        SELECT e.id, x.zeit, x.wert_num, x.wert_text FROM entitaet e, LATERAL (SELECT zeit, wert_num, wert_text FROM messung m WHERE m.entitaet_id = e.id ORDER BY zeit DESC LIMIT 1) x
        ON CONFLICT (entitaet_id) DO UPDATE SET zeit = EXCLUDED.zeit, wert_num = EXCLUDED.wert_num, wert_text = EXCLUDED.wert_text;
        INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
        SELECT gen_random_uuid(), t, t - INTERVAL '5 seconds', t, 95, 1, 95, 1, 'ha_lzs' FROM generate_series(now() - INTERVAL '30 days', now(), INTERVAL '5 seconds') t;
        INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
        SELECT gen_random_uuid(), t, t - INTERVAL '1 minute', t, 0, 0, 0, 0, 'ha_lzs' FROM generate_series(now() - INTERVAL '30 days', now(), INTERVAL '1 minute') t
        WHERE t NOT BETWEEN now() - INTERVAL '3 days 2 hours' AND now() - INTERVAL '3 days';""", a)
    if a.stand12:       # Zusätze, die er im Dezember 2026 auf der stabilen Datenbank hatte
        for f in (a.stand12 / "lzs-kennzahlen" / "830_kennzahlen_lzs.sql", SQL / "831_kennzahlen_schnell.sql",
                  SQL / "832_kennzahlen_umstellen.sql", a.stand12 / "lzs-groessen" / "840_stabil.sql", SQL / "860_job_waechter.sql"):
            psql(None, a, datei=f)
        psql("SELECT alter_job(job_id, scheduled => true) FROM timescaledb_information.jobs WHERE job_id >= 1000", a)
    else:
        psql(f"SELECT {S}_notfall.notfall_sperre_setzen(true, 'Tempo')", a)
    psql("SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('zeitmittel_15', older_than => now() - INTERVAL '10 days') c", a)
    psql("SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('stufe_15', older_than => now() - INTERVAL '7 days') c", a)
    psql("VACUUM ANALYZE", a)
    sag("FERTIG:", psql(f"SELECT pg_size_pretty(pg_database_size('{a.db}'))", a), "| Rohzeilen", psql("SELECT count(*) FROM messung", a))


if __name__ == "__main__":
    main()
