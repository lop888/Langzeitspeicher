-- Nachbau von 840 (groessen_mb) NUR FÜR TESTS – das Original liegt nur auf dem db-server und steht nicht
-- im Projekt. Gleiche Spalten wie der YAML-Sensor "LZS Größe" sie zeigt (gesamt_mb, roh_mb, stufe_15_mb,
-- stufe_60_mb, stufe_tag_mb, archiv_mb), Rechte nur für die Rolle yaml. Nicht auf dem db-server einspielen.
--   psql -v schema=… -f 840_nachbau.sql
SET search_path TO :"schema", public;
DROP FUNCTION IF EXISTS groessen_mb();
CREATE FUNCTION groessen_mb()
RETURNS TABLE (gesamt_mb numeric, roh_mb numeric, stufe_15_mb numeric, stufe_60_mb numeric, stufe_tag_mb numeric,
               archiv_mb numeric)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH g AS (SELECT stufe, gesamt FROM groessen()),
         a AS (SELECT hypertable_size(format('%I.archiv_stunde', current_schema())::regclass) AS b)
    SELECT round(((SELECT sum(gesamt) FROM g) + (SELECT b FROM a)) / 1048576.0, 1),
           round((SELECT gesamt FROM g WHERE stufe = 'roh') / 1048576.0, 1),
           round((SELECT gesamt FROM g WHERE stufe = 'stufe_15') / 1048576.0, 1),
           round((SELECT gesamt FROM g WHERE stufe = 'stufe_60') / 1048576.0, 1),
           round((SELECT gesamt FROM g WHERE stufe = 'stufe_tag') / 1048576.0, 1),
           round(((SELECT gesamt FROM g WHERE stufe = 'archiv_tag') + (SELECT b FROM a)) / 1048576.0, 1)
$$;
REVOKE ALL ON FUNCTION groessen_mb() FROM PUBLIC;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN
        CREATE ROLE yaml;
    END IF;
END $$;
GRANT USAGE ON SCHEMA :"schema" TO yaml;
GRANT EXECUTE ON FUNCTION groessen_mb() TO yaml;
