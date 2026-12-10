-- Langzeitspeicher (lzs) – Abfrage-Schicht
--   psql -d homeassistant -v schema=lzs -f 003_abfrage.sql
-- Abfragen gehen nur über diese Funktionen und Views, nie direkt auf die Tabellen.
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;

-- Nummer einer Entität (auch über Alias)
CREATE FUNCTION entitaet_nummer(p_entity text)
RETURNS int
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT coalesce(
        (SELECT a.entitaet_id FROM entitaet_alias a WHERE a.alias = p_entity),
        (SELECT e.id FROM entitaet e WHERE e.entity_id = p_entity));
$$;

-- Zeitreihe einer Entität. Stufe automatisch nach Zeitraum, oder fest über p_stufe
-- ('roh', '15', '60', 'tag'). Wert je nach Art: Mittelwert oder letzter Wert.
-- Ausfälle kommen als NULL zurück, damit Graphen dort eine Lücke zeigen.
CREATE FUNCTION werte(p_entity text, p_von timestamptz, p_bis timestamptz, p_stufe text DEFAULT NULL)
RETURNS TABLE (zeit timestamptz, wert double precision, text_wert text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_id    int := entitaet_nummer(p_entity);
    v_art   text;
    v_stufe text := p_stufe;
    v_span  interval := p_bis - p_von;
BEGIN
    IF v_id IS NULL THEN
        RETURN;
    END IF;
    SELECT e.art INTO v_art FROM entitaet e WHERE e.id = v_id;

    IF v_stufe IS NULL THEN
        v_stufe := CASE
            WHEN v_span <= INTERVAL '2 days'  AND p_von > now() - INTERVAL '10 days' THEN 'roh'
            WHEN v_span <= INTERVAL '30 days' AND p_von > now() - INTERVAL '30 days' THEN '15'
            WHEN v_span <= INTERVAL '2 years' THEN '60'
            ELSE 'tag'
        END;
    END IF;

    IF v_stufe = 'roh' THEN
        RETURN QUERY
            SELECT m.zeit, m.wert_num, m.wert_text
            FROM messung m
            WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis
            ORDER BY m.zeit;
    ELSIF v_stufe = '15' THEN
        RETURN QUERY
            SELECT s.zeit,
                   CASE WHEN v_art = 'letzter' THEN s.letzter ELSE s.summe / nullif(s.anzahl, 0) END,
                   s.letzter_text
            FROM stufe_15 s
            WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
            ORDER BY s.zeit;
    ELSIF v_stufe = '60' THEN
        -- Grenze start_neu: ein Stufen-Raster zählt, sobald sein Ende nach start_neu
        -- liegt; ein Archiv-Raster nur, wenn es vollständig davor endet.
        -- So entsteht weder Lücke noch Doppelung.
        RETURN QUERY
            SELECT x.zeit,
                   CASE WHEN v_art = 'letzter' THEN x.letzter ELSE x.summe / nullif(x.anzahl, 0) END,
                   x.letzter_text
            FROM (
                SELECT a.zeit, a.summe, a.anzahl, a.letzter, a.letzter_text
                FROM archiv_stunde a
                WHERE a.entitaet_id = v_id AND a.zeit >= p_von AND a.zeit < p_bis
                  AND a.zeit + INTERVAL '1 hour' <= start_neu()
                UNION ALL
                SELECT s.zeit, s.summe, s.anzahl, s.letzter, s.letzter_text
                FROM stufe_60 s
                WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
                  AND s.zeit + INTERVAL '1 hour' > start_neu()
            ) x
            ORDER BY x.zeit;
    ELSE
        RETURN QUERY
            SELECT x.zeit,
                   CASE WHEN v_art = 'letzter' THEN x.letzter ELSE x.summe / nullif(x.anzahl, 0) END,
                   x.letzter_text
            FROM (
                SELECT a.zeit, a.summe, a.anzahl, a.letzter, a.letzter_text
                FROM archiv_tag a
                WHERE a.entitaet_id = v_id AND a.zeit >= p_von AND a.zeit < p_bis
                  AND a.zeit + INTERVAL '1 day' <= start_neu()
                UNION ALL
                SELECT s.zeit, s.summe, s.anzahl, s.letzter, s.letzter_text
                FROM stufe_tag s
                WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
                  AND s.zeit + INTERVAL '1 day' > start_neu()
            ) x
            ORDER BY x.zeit;
    END IF;
END
$$;

-- Aktueller Stand aller Entitäten
CREATE VIEW aktuell AS
SELECT e.entity_id, e.einheit, e.art, l.zeit, l.wert_num, l.wert_text
FROM letzter_wert l
JOIN entitaet e ON e.id = l.entitaet_id;

-- Kompatibilität zur heutigen public.ltss_alle: exakt dieselben drei Spalten
-- (time, entity_id, state). Beim Umschalten (Phase 6) zeigt ltss_alle hierauf.
CREATE VIEW ltss_kompat AS
SELECT m.zeit AS time, e.entity_id,
       coalesce(m.wert_num::text, m.wert_text) AS state
FROM messung m
JOIN entitaet e ON e.id = m.entitaet_id
WHERE m.zeit >= now() - INTERVAL '10 days'
UNION ALL
SELECT s.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter ELSE s.summe / nullif(s.anzahl, 0) END)::text,
                s.letzter_text)
FROM stufe_15 s
JOIN entitaet e ON e.id = s.entitaet_id
WHERE s.zeit < now() - INTERVAL '10 days' AND s.zeit >= now() - INTERVAL '30 days'
UNION ALL
SELECT s.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter ELSE s.summe / nullif(s.anzahl, 0) END)::text,
                s.letzter_text)
FROM stufe_60 s
JOIN entitaet e ON e.id = s.entitaet_id
WHERE s.zeit < now() - INTERVAL '30 days' AND s.zeit + INTERVAL '1 hour' > start_neu()
UNION ALL
SELECT a.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN a.letzter ELSE a.summe / nullif(a.anzahl, 0) END)::text,
                a.letzter_text)
FROM archiv_stunde a
JOIN entitaet e ON e.id = a.entitaet_id
WHERE a.zeit + INTERVAL '1 hour' <= start_neu();

-- Zustand aller Jobs (Verdichtung, Kompression, Löschen, Aufräumen) fürs Server-Board
CREATE VIEW system_zustand AS
SELECT j.job_id,
       j.proc_name,
       j.hypertable_name,
       j.schedule_interval,
       s.last_run_status,
       s.last_successful_finish,
       s.next_start,
       s.total_failures,
       j.scheduled AS aktiv
FROM timescaledb_information.jobs j
LEFT JOIN timescaledb_information.job_stats s ON s.job_id = j.job_id
WHERE j.hypertable_schema = current_schema()
   OR j.hypertable_schema LIKE '_timescaledb%'
   OR j.proc_name = 'lieferung_aufraeumen';

-- Größe je Stufe (Daten, Indizes, gesamt) in Byte
CREATE FUNCTION groessen()
RETURNS TABLE (stufe text, daten bigint, indizes bigint, gesamt bigint)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT 'roh', d.table_bytes, d.index_bytes, d.total_bytes
    FROM hypertable_detailed_size('messung') d
    UNION ALL
    SELECT c.view_name::text, d.table_bytes, d.index_bytes, d.total_bytes
    FROM timescaledb_information.continuous_aggregates c,
         LATERAL hypertable_detailed_size(
             format('%I.%I', c.materialization_hypertable_schema, c.materialization_hypertable_name)::regclass) d
    WHERE c.view_schema = current_schema();
$$;

-- Lieferungen der letzten 24 Stunden, zusammengefasst
CREATE VIEW lieferung_24h AS
SELECT count(*)                                  AS lieferungen,
       coalesce(sum(zeilen_ist), 0)              AS zeilen,
       max(empfangen)                            AS letzte,
       count(*) FILTER (WHERE zeilen_ist IS DISTINCT FROM zeilen_soll) AS abweichungen
FROM lieferung
WHERE empfangen > now() - INTERVAL '24 hours';

REVOKE ALL ON FUNCTION werte(text, timestamptz, timestamptz, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION groessen() FROM PUBLIC;

INSERT INTO schema_version (version, skript) VALUES (3, '003_abfrage.sql');
