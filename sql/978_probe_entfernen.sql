-- Langzeitspeicher (lzs) – Wegwerf-Schema sicher entfernen (für 980 und 985)
--   sudo -u postgres psql -d homeassistant -v schema=lzs_probe -f 978_probe_entfernen.sql
--   optional: -v warte=120   (Sekunden, so lange auf laufende Jobs warten)
--
-- NUR für die Wegwerf-Schemas lzs_probe (980) und lzs_import (985), alles andere bricht ab.
-- Prüfung 29.11.2026, Befund 2/3: Vorher wurden Jobs ohne Rücksicht auf einen laufenden
-- Lauf gelöscht, und der Filter fand die Jobs der Stufen (Refresh, Kompression) nicht,
-- weil sie an der Materialisierungstabelle in _timescaledb_internal hängen.
--
-- Ablauf, fail closed: Jeder Fehler und jede Unsicherheit = nichts gelöscht.
-- 1. Jobs des Schemas sammeln: eigene Prozeduren, Tabellen des Schemas UND die
--    Materialisierungstabellen seiner Stufen.
-- 2. Nächsten Start aufschieben (alter_job next_start => 'infinity', laut Doku das
--    Aufschieben; scheduled => false wird bewusst nicht benutzt).
-- 3. Warten, bis keiner läuft (job_stats "Running" oder ein Hintergrundprozess mit der
--    Job-Nummer). Läuft nach :warte Sekunden noch einer: ABBRUCH, alles bleibt stehen.
-- 4. In einer Transaktion: noch einmal prüfen, dann Jobs, Stufen und Schema löschen.
-- 5. Gegenprobe: keiner der gesammelten Jobs darf übrig sein.
\set ON_ERROR_STOP on
\if :{?warte}
\else
\set warte 120
\endif
SELECT set_config('lzs.probe', :'schema', false) AS schema,
       set_config('lzs.warte', :'warte', false) AS warte_sekunden;

DO $$
BEGIN
    IF current_setting('lzs.probe') NOT IN ('lzs_probe', 'lzs_import') THEN
        RAISE EXCEPTION 'ABBRUCH: % ist kein Wegwerf-Schema (nur lzs_probe, lzs_import) – nichts angefasst',
            current_setting('lzs.probe');
    END IF;
END $$;

-- 1. Jobs sammeln (die Liste überlebt das Schema, für die Gegenprobe)
CREATE TEMP TABLE probe_jobs AS
SELECT DISTINCT j.job_id
FROM timescaledb_information.jobs j
WHERE j.proc_schema = current_setting('lzs.probe')
   OR j.hypertable_schema = current_setting('lzs.probe')
   OR (j.hypertable_schema, j.hypertable_name) IN (
          SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
          FROM timescaledb_information.continuous_aggregates c
          WHERE c.view_schema = current_setting('lzs.probe'));
SELECT count(*) AS jobs_gefunden FROM probe_jobs;

-- Läuft einer der Jobs? Zwei unabhängige Zeichen; im Zweifel "läuft".
CREATE FUNCTION pg_temp.probe_laufend() RETURNS int[] LANGUAGE sql VOLATILE AS $f$
    SELECT coalesce(array_agg(p.job_id ORDER BY p.job_id), '{}')
    FROM probe_jobs p
    WHERE EXISTS (SELECT 1 FROM timescaledb_information.job_stats s
                  WHERE s.job_id = p.job_id AND s.job_status = 'Running')
       OR EXISTS (SELECT 1 FROM pg_stat_activity a
                  WHERE a.pid <> pg_backend_pid()
                    AND a.application_name LIKE '%[' || p.job_id || ']%')
$f$;

-- 2./3. Aufschieben und warten. COMMIT je Runde, damit der Scheduler das Aufschieben
-- sieht; nach einem Lauf setzt er next_start neu, darum jede Runde erneut aufschieben.
DO $$
DECLARE
    v_ende timestamptz := clock_timestamp() + make_interval(secs => current_setting('lzs.warte')::int);
    v_lauf int[];
    v_id   int;
BEGIN
    LOOP
        FOR v_id IN SELECT job_id FROM probe_jobs LOOP
            PERFORM alter_job(v_id, next_start => 'infinity');
        END LOOP;
        COMMIT;
        v_lauf := pg_temp.probe_laufend();
        EXIT WHEN cardinality(v_lauf) = 0;
        IF clock_timestamp() >= v_ende THEN
            RAISE EXCEPTION 'ABBRUCH: Jobs % laufen nach % s noch – nichts gelöscht, Schema % bleibt stehen. Später erneut entfernen.',
                v_lauf, current_setting('lzs.warte'), current_setting('lzs.probe');
        END IF;
        RAISE NOTICE 'warte auf laufende Jobs %', v_lauf;
        PERFORM pg_sleep(2);
    END LOOP;
END $$;

-- 4. Löschen in einer Transaktion: läuft doch wieder einer, bleibt alles stehen
BEGIN;
DO $$
DECLARE
    v_lauf int[] := pg_temp.probe_laufend();
    v_id   int;
    v      record;
BEGIN
    IF cardinality(v_lauf) > 0 THEN
        RAISE EXCEPTION 'ABBRUCH: Jobs % laufen wieder – nichts gelöscht, Schema % bleibt stehen',
            v_lauf, current_setting('lzs.probe');
    END IF;
    FOR v_id IN SELECT job_id FROM probe_jobs ORDER BY job_id LOOP
        PERFORM delete_job(v_id);
    END LOOP;
    FOR v IN SELECT view_name FROM timescaledb_information.continuous_aggregates
             WHERE view_schema = current_setting('lzs.probe') ORDER BY view_name DESC LOOP
        EXECUTE format('DROP MATERIALIZED VIEW IF EXISTS %I.%I CASCADE', current_setting('lzs.probe'), v.view_name);
    END LOOP;
    EXECUTE format('DROP SCHEMA IF EXISTS %I CASCADE', current_setting('lzs.probe'));
END $$;
COMMIT;

-- 5. Gegenprobe: gesammelte Jobs und das Schema sind weg
DO $$
DECLARE
    v_rest int[] := (SELECT coalesce(array_agg(p.job_id), '{}') FROM probe_jobs p
                     JOIN timescaledb_information.jobs j USING (job_id));
BEGIN
    IF cardinality(v_rest) > 0 OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = current_setting('lzs.probe')) THEN
        RAISE EXCEPTION 'Rest nach dem Entfernen: Jobs %, Schema vorhanden: %', v_rest,
            EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = current_setting('lzs.probe'));
    END IF;
    RAISE NOTICE 'ENTFERNT: Schema %, % Jobs', current_setting('lzs.probe'), (SELECT count(*) FROM probe_jobs);
END $$;
