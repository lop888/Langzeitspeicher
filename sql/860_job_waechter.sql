-- Job-Wächter (Punkt 9): fehlgeschlagene, überfällige und hängende Timescale-Jobs einer DB
--   sudo -u postgres psql -X -d lzs           -P pager=off -f 860_job_waechter.sql
--   sudo -u postgres psql -X -d homeassistant -P pager=off -f 860_job_waechter.sql
--
-- Legt public.job_waechter() an (je DB, liest timescaledb_information.jobs/job_stats dieser DB).
-- Pausierte Jobs (scheduled = false, z. B. Telemetrie-Job 1, alte LTSS-Jobs) zählen nicht.
--   fehlgeschlagen  letzter Lauf "Failed"
--   ueberfaellig    nächster Start liegt mehr als 15 min zurück (Scheduler steht / Job wird nicht gestartet)
--   haengt          läuft länger als 2 Stunden bzw. länger als zwei Takte, wenn der Takt länger ist
-- Ergebnis eine Zeile: Zähler, Gesamtzahl, Liste der auffälligen Jobs (JSON) für die Board-Kachel.
-- Kann mehrfach laufen. Ändert keine Daten.
\set ON_ERROR_STOP on
SET search_path TO public;
BEGIN;

CREATE OR REPLACE FUNCTION public.job_waechter()
RETURNS TABLE (probleme int, fehlgeschlagen int, ueberfaellig int, haengt int,
               aktiv int, pausiert int, liste json, geprueft timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path TO pg_catalog, public
AS $$
    WITH j AS (
        SELECT j.job_id, j.proc_schema, j.proc_name, j.hypertable_name, j.scheduled, j.schedule_interval,
               s.job_status, s.last_run_status, s.last_run_started_at, s.last_successful_finish,
               s.next_start, s.total_failures
        FROM timescaledb_information.jobs j
        LEFT JOIN timescaledb_information.job_stats s USING (job_id)
    ), b AS (
        SELECT j.*,
               CASE
                   WHEN NOT j.scheduled THEN NULL
                   WHEN j.job_status = 'Running'
                        AND j.last_run_started_at < now() - greatest(INTERVAL '2 hours', 2 * j.schedule_interval)
                        THEN 'haengt'
                   WHEN j.last_run_status = 'Failed' THEN 'fehlgeschlagen'
                   WHEN j.job_status IS DISTINCT FROM 'Running'
                        AND j.next_start < now() - INTERVAL '15 minutes' THEN 'ueberfaellig'
               END AS problem
        FROM j
    )
    SELECT count(problem)::int,
           count(*) FILTER (WHERE problem = 'fehlgeschlagen')::int,
           count(*) FILTER (WHERE problem = 'ueberfaellig')::int,
           count(*) FILTER (WHERE problem = 'haengt')::int,
           count(*) FILTER (WHERE scheduled)::int,
           count(*) FILTER (WHERE NOT scheduled)::int,
           coalesce(json_agg(json_build_object(
               'job_id', job_id,
               'name', coalesce(proc_schema || '.', '') || proc_name
                       || coalesce(' (' || hypertable_name || ')', ''),
               'problem', problem,
               'letzter_lauf', last_run_started_at,
               'letzter_erfolg', last_successful_finish,
               'naechster_start', next_start,
               'fehler_gesamt', total_failures) ORDER BY job_id) FILTER (WHERE problem IS NOT NULL), '[]'),
           now()
    FROM b
$$;

REVOKE ALL ON FUNCTION public.job_waechter() FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN
        GRANT EXECUTE ON FUNCTION public.job_waechter() TO yaml;
    END IF;
END $$;
COMMIT;

\echo '== Job-Wächter in dieser DB:'
SELECT current_database() AS db, probleme, fehlgeschlagen, ueberfaellig, haengt, aktiv, pausiert FROM public.job_waechter();
SELECT liste FROM public.job_waechter() WHERE probleme > 0;
