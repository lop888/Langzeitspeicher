-- Langzeitspeicher (lzs) – Prüfung "Rohdaten behalten" (010), nach dem ersten Löschen
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 995_pruefung_roh_behalten.sql
--
-- NUR LESEN. Vergleicht je markierter Entität und 15-Minuten-Raster die behaltenen
-- Zahlenwerte mit stufe_15.anzahl (unabhängig aus den Rohdaten verdichtet, bevor sie
-- gelöscht wurden). Gleich = nichts verloren, nichts doppelt.
\set ON_ERROR_STOP on
\set QUIET on
\pset footer off
\pset pager off
\if :{?schema}
\else
\set schema lzs_test
\endif
SET search_path TO :"schema", public;

\echo
\echo '=================== 1. Stand'
SELECT * FROM roh_behalten_stand;
SELECT entity_id AS markiert FROM entitaet WHERE roh_behalten ORDER BY 1;
SELECT wert AS roh_geloescht_bis FROM einstellung WHERE name = 'roh_geloescht_bis';

\echo
\echo '=================== 2. Protokoll (neueste zuerst)'
SELECT to_char(zeit AT TIME ZONE 'Europe/Berlin', 'DD.MM. HH24:MI') AS wann, aktion,
       to_char(von AT TIME ZONE 'Europe/Berlin', 'DD.MM.') AS von,
       to_char(bis AT TIME ZONE 'Europe/Berlin', 'DD.MM.') AS bis, zeilen, bemerkung
FROM roh_behalten_protokoll ORDER BY zeit DESC LIMIT 20;

\echo
\echo '=================== 3. Behaltene Zeilen gegen stufe_15 (je 15-Minuten-Raster)'
-- 06.12.2026: behaltene Zeilen auf dieselbe Menge wie stufe_15 begrenzen (nur noch markierte
-- Entitaeten, nur Raster bis roh_behalten_bis) - vorher zeigten entmarkierte Entitaeten "zu_viel"
WITH b AS (
    SELECT r.entitaet_id AS e, time_bucket(INTERVAL '15 minutes', r.zeit) AS raster,
           count(r.wert_num) AS behalten
    FROM roh_behalten r
    JOIN entitaet en ON en.id = r.entitaet_id AND en.roh_behalten
    GROUP BY 1, 2
    HAVING time_bucket(INTERVAL '15 minutes', r.zeit) + INTERVAL '15 minutes'
           <= (SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis')
), s AS (
    SELECT s.entitaet_id AS e, s.zeit AS raster, s.anzahl
    FROM stufe_15 s
    JOIN entitaet en ON en.id = s.entitaet_id AND en.roh_behalten
    WHERE s.zeit >= (SELECT min(zeit) FROM roh_behalten)
      AND s.zeit + INTERVAL '15 minutes' <= (SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis')
)
SELECT e.entity_id,
       count(*) AS raster,
       count(*) FILTER (WHERE coalesce(b.behalten, 0) = coalesce(s.anzahl, 0)) AS gleich,
       count(*) FILTER (WHERE coalesce(b.behalten, 0) < coalesce(s.anzahl, 0)) AS fehlt,
       count(*) FILTER (WHERE coalesce(b.behalten, 0) > coalesce(s.anzahl, 0)) AS zu_viel
FROM b FULL JOIN s USING (e, raster)
JOIN entitaet e ON e.id = coalesce(b.e, s.e)
WHERE coalesce(b.raster, s.raster) >= (SELECT min(zeit) FROM roh_behalten)
GROUP BY 1 ORDER BY 1;
\echo '   (fehlt/zu_viel = 0 erwartet; liegen Raster vor dem Markieren, zeigt "fehlt" das zu Recht)'

\echo
\echo '=================== 4. Attributsätze'
SELECT count(*) AS saetze,
       count(*) FILTER (WHERE zuletzt < now() - INTERVAL '30 days') AS aelter_30_tage,
       min(zuletzt) AS aeltester_zuletzt
FROM attribut_satz;

\echo
\echo 'Fertig. Nichts wurde verändert.'
