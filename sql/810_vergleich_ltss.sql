-- Langzeitspeicher (lzs) – Vergleich nach der Übernahme mit 800_uebernahme_ltss.sql
--
--   psql -d homeassistant -v schema=lzs_import -P pager=off -f 810_vergleich_ltss.sql
--
-- 1. berechnet die Stufen für den übernommenen Zeitraum und holt das Zeitmittel nach
-- 2. komprimiert wie im Betrieb (Rohdaten älter 1 Tag, Archiv älter 30 Tage)
-- 3. vergleicht Zeilen pro Tag, Zählerstände pro Tag, Stundenmittel
-- 4. vergleicht Größen und Abfragezeiten mit LTSS
-- LTSS wird nur gelesen. Werte liest 810 mit derselben Funktion wie 800 (_ltss_wert,
-- geprüft gegen die Integration). Schreibt HA schon in das Schema (Live-Daten ab
-- uebernahme_live_ab), vergleicht 3a/3c nur bis dorthin; danach wird nur gezählt.
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SELECT start_neu() AS s \gset
-- Ende der übernommenen Rohdaten (wie in 800): heute 0 Uhr oder Beginn der Live-Daten
SELECT least(date_trunc('day', now()),
             (SELECT wert::timestamptz FROM einstellung WHERE name = 'uebernahme_live_ab')) AS bis \gset
SELECT coalesce((SELECT wert FROM einstellung WHERE name = 'uebernahme_luecken'), '?') AS luecken,
       :'bis'::timestamptz AS rohdaten_bis;

\echo '== 1. Stufen berechnen'
CALL refresh_continuous_aggregate('stufe_15',   :'s'::timestamptz, now());
CALL refresh_continuous_aggregate('stufe_60',   :'s'::timestamptz, now());
CALL refresh_continuous_aggregate('stufe_tag',  :'s'::timestamptz, now());
CALL refresh_continuous_aggregate('archiv_tag', '2000-01-01'::timestamptz, :'s'::timestamptz);

\echo '== 1b. Zeitmittel nachholen (sonst erledigt der Job das in Etappen zu 3 Tagen)'
SELECT 'CALL lzs_zeitmittel(0, NULL)'
FROM generate_series(1, ceil(extract(epoch FROM now() - :'s'::timestamptz) / 259200)::int + 1)
WHERE to_regprocedure('lzs_zeitmittel(integer,jsonb)') IS NOT NULL \gexec
SELECT * FROM verdichtung_rueckstand ORDER BY 1;

\echo '== 2. Komprimieren wie im Betrieb'
SELECT count(compress_chunk(c, if_not_compressed => true)) AS roh_chunks_komprimiert
FROM show_chunks('messung', older_than => INTERVAL '1 day') c;
SELECT count(compress_chunk(c, if_not_compressed => true)) AS archiv_chunks_komprimiert
FROM show_chunks('archiv_stunde', older_than => INTERVAL '30 days') c;

\echo '== 3a. Rohzeilen pro Tag: gültige LTSS-Werte gegen lzs-Werte (ohne Lücken), bis rohdaten_bis'
\echo '   luecken = geschriebene Lücken (je nach Modus), live = Zeilen der Integration danach'
-- 3a_anfang
CREATE TEMP TABLE _vergleich_3a AS
SELECT d.tag,
       coalesce(t.ltss_gueltig, 0) AS ltss_gueltig,
       coalesce(m.lzs, 0) AS lzs,
       coalesce(t.ltss_gueltig, 0) - coalesce(m.lzs, 0) AS differenz,
       coalesce(m.luecken, 0) AS luecken,
       coalesce(m.live, 0) AS live
FROM (SELECT time::date AS tag FROM public.ltss WHERE time < date_trunc('day', now())
      UNION SELECT zeit::date FROM messung WHERE zeit < date_trunc('day', now())) d
LEFT JOIN (
    SELECT time::date AS tag, count(*) AS ltss_gueltig
    FROM public.ltss
    WHERE state IS NOT NULL AND state NOT IN ('unknown', 'unavailable', '', 'None')
      AND time < :'bis'::timestamptz
    GROUP BY 1
) t USING (tag)
LEFT JOIN (
    SELECT zeit::date AS tag,
           count(*) FILTER (WHERE zeit < :'bis'::timestamptz
                            AND (wert_num IS NOT NULL OR wert_text IS NOT NULL)) AS lzs,
           count(*) FILTER (WHERE zeit < :'bis'::timestamptz
                            AND wert_num IS NULL AND wert_text IS NULL) AS luecken,
           count(*) FILTER (WHERE zeit >= :'bis'::timestamptz) AS live
    FROM messung GROUP BY 1
) m USING (tag);
SELECT * FROM _vergleich_3a ORDER BY tag;
SELECT count(*) AS tage, sum(differenz) AS differenz_gesamt,
       count(*) FILTER (WHERE differenz <> 0) AS tage_mit_differenz,
       sum(luecken) AS luecken, sum(live) AS live
FROM _vergleich_3a;
-- 3a_ende

\echo '== 3b. Zählerstände: letzter Wert pro Tag, alle Entitäten aus ltss_last'
CREATE TEMP TABLE _ltss_tag AS
SELECT DISTINCT ON (entity_id, tag) entity_id, tag, state::double precision AS wert
FROM (
    SELECT l.entity_id, time_bucket(INTERVAL '1 day', l.time, 'Europe/Berlin') AS tag, l.time,
           w.wert_num AS state
    FROM public.ltss_alle l
    CROSS JOIN LATERAL _ltss_wert(l.entity_id, l.state) w
    WHERE l.entity_id IN (SELECT entity_id FROM public.ltss_last)
      AND w.wert_num IS NOT NULL
      AND l.time < date_trunc('day', now())
) x
ORDER BY entity_id, tag, time DESC;

CREATE TEMP TABLE _lzs_tag AS
SELECT e.entity_id, x.zeit AS tag, x.letzter AS wert
FROM (
    SELECT entitaet_id, zeit, letzter FROM archiv_tag WHERE tag_ende(zeit) <= start_neu()
    UNION ALL
    SELECT entitaet_id, zeit, letzter FROM stufe_tag  WHERE tag_ende(zeit) >  start_neu()
) x
JOIN entitaet e ON e.id = x.entitaet_id;

SELECT count(*)                                                        AS tage_verglichen,
       count(*) FILTER (WHERE z.wert IS NULL)                          AS fehlt_in_lzs,
       count(*) FILTER (WHERE z.wert IS NOT NULL
                        AND abs(z.wert - l.wert) > 1e-6 * greatest(1, abs(l.wert))) AS abweichend,
       count(DISTINCT l.entity_id)                                     AS zaehler
FROM _ltss_tag l
LEFT JOIN _lzs_tag z ON z.entity_id = l.entity_id AND z.tag = l.tag;

\echo '   erste Abweichungen (leer = keine):'
SELECT l.entity_id, l.tag::date, l.wert AS ltss, z.wert AS lzs
FROM _ltss_tag l
LEFT JOIN _lzs_tag z ON z.entity_id = l.entity_id AND z.tag = l.tag
WHERE z.wert IS NULL OR abs(z.wert - l.wert) > 1e-6 * greatest(1, abs(l.wert))
ORDER BY l.tag DESC, l.entity_id
LIMIT 20;

\echo '== 3c. Stundenmittel der Wertwechsel im übernommenen Zeitraum (Entitäten mit Mittelwert)'
\echo '   prüft Rohdaten -> stufe_60; das Zeitmittel prüft 994'
WITH l AS (
    SELECT l.entity_id, time_bucket(INTERVAL '1 hour', l.time) AS stunde, avg(w.wert_num) AS mittel
    FROM public.ltss l
    CROSS JOIN LATERAL _ltss_wert(l.entity_id, l.state) w
    WHERE l.entity_id NOT IN (SELECT entity_id FROM public.ltss_last)
      AND w.wert_num IS NOT NULL
      AND time_bucket(INTERVAL '1 hour', l.time) + INTERVAL '1 hour' <= least(:'bis'::timestamptz,
                                                    date_trunc('hour', now()) - INTERVAL '1 hour')
    GROUP BY 1, 2
), z AS (
    SELECT e.entity_id, s.zeit AS stunde, s.summe / nullif(s.anzahl, 0) AS mittel
    FROM stufe_60 s JOIN entitaet e ON e.id = s.entitaet_id
    WHERE e.art = 'mittel'
)
SELECT count(*)                                                         AS stunden_verglichen,
       count(*) FILTER (WHERE z.mittel IS NULL)                         AS fehlt_in_lzs,
       count(*) FILTER (WHERE abs(z.mittel - l.mittel) > 1e-6 * greatest(1, abs(l.mittel))) AS abweichend
FROM l LEFT JOIN z USING (entity_id, stunde)
WHERE l.entity_id IN (SELECT entity_id FROM entitaet WHERE art = 'mittel');

\echo '== 4a. Größen'
SELECT 'LTSS ' || h AS tabelle,
       pg_size_pretty(d.table_bytes) AS daten, pg_size_pretty(d.index_bytes) AS indizes,
       pg_size_pretty(d.total_bytes) AS gesamt
FROM unnest(ARRAY['public.ltss', 'public.ltss_15', 'public.ltss_60']) h,
     LATERAL hypertable_detailed_size(h::regclass) d
UNION ALL
SELECT 'lzs ' || stufe, pg_size_pretty(daten), pg_size_pretty(indizes), pg_size_pretty(gesamt)
FROM groessen()
UNION ALL
SELECT 'lzs archiv_stunde', pg_size_pretty(d.table_bytes), pg_size_pretty(d.index_bytes), pg_size_pretty(d.total_bytes)
FROM hypertable_detailed_size('archiv_stunde') d;

SELECT 'LTSS gesamt' AS system, pg_size_pretty(sum(d.total_bytes)) AS gesamt
FROM unnest(ARRAY['public.ltss', 'public.ltss_15', 'public.ltss_60']) h,
     LATERAL hypertable_detailed_size(h::regclass) d
UNION ALL
SELECT 'lzs gesamt', pg_size_pretty(sum(gesamt) + (SELECT total_bytes FROM hypertable_detailed_size('archiv_stunde')))
FROM groessen();

\echo '== 4b. Abfragezeiten (jeweils LTSS, dann lzs)'
\timing on
SELECT count(*) AS ltss_7tage FROM public.ltss_alle
WHERE entity_id = 'sensor.ecotracker_hausverbrauch_aktuell' AND time > now() - INTERVAL '7 days';
SELECT count(*) AS lzs_7tage_roh FROM werte('sensor.ecotracker_hausverbrauch_aktuell', now() - INTERVAL '7 days', now(), 'roh');
SELECT count(*) AS ltss_1jahr FROM public.ltss_alle
WHERE entity_id = 'sensor.180_neu' AND time > now() - INTERVAL '1 year';
SELECT count(*) AS lzs_1jahr FROM werte('sensor.180_neu', now() - INTERVAL '1 year', now());
\timing off

DROP TABLE _ltss_tag;
DROP TABLE _lzs_tag;
DROP TABLE _vergleich_3a;
\echo '== Fertig'
