-- Langzeitspeicher (lzs) – Verdichtungsstufen als Continuous Aggregates
--   psql -d homeassistant -v schema=lzs -f 002_stufen.sql
--
-- Jede Stufe speichert Summe, Anzahl, letzten gültigen Wert und letzten Text.
-- Mittelwert = summe / anzahl (exakt, auch über Stufen hinweg).
-- Ausfälle (wert_num NULL) zählen weder in der Summe noch als letzter Wert.
-- Ein Zeitraster, in dem nur Ausfälle lagen, hat anzahl = 0 -> sichtbare Lücke.
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;

-- Stufe 15 Minuten (aus Rohdaten)
CREATE MATERIALIZED VIEW stufe_15
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
    time_bucket(INTERVAL '15 minutes', zeit)                       AS zeit,
    entitaet_id,
    sum(wert_num)                                                  AS summe,
    count(wert_num)                                                AS anzahl,
    last(wert_num, zeit)  FILTER (WHERE wert_num  IS NOT NULL)     AS letzter,
    last(wert_text, zeit) FILTER (WHERE wert_text IS NOT NULL)     AS letzter_text
FROM messung
GROUP BY 1, 2
WITH NO DATA;

-- Stufe 60 Minuten (aus stufe_15)
CREATE MATERIALIZED VIEW stufe_60
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
    time_bucket(INTERVAL '1 hour', zeit)                           AS zeit,
    entitaet_id,
    sum(summe)                                                     AS summe,
    sum(anzahl)::bigint                                            AS anzahl,
    last(letzter, zeit)      FILTER (WHERE letzter      IS NOT NULL) AS letzter,
    last(letzter_text, zeit) FILTER (WHERE letzter_text IS NOT NULL) AS letzter_text
FROM stufe_15
GROUP BY 1, 2
WITH NO DATA;

-- Stufe Tag (aus stufe_60), Tagesgrenze nach deutscher Zeit
CREATE MATERIALIZED VIEW stufe_tag
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
    time_bucket(INTERVAL '1 day', zeit, 'Europe/Berlin')           AS zeit,
    entitaet_id,
    sum(summe)                                                     AS summe,
    sum(anzahl)::bigint                                            AS anzahl,
    last(letzter, zeit)      FILTER (WHERE letzter      IS NOT NULL) AS letzter,
    last(letzter_text, zeit) FILTER (WHERE letzter_text IS NOT NULL) AS letzter_text
FROM stufe_60
GROUP BY 1, 2
WITH NO DATA;

-- Chunk-Größen der Stufen (auf den Materialisierungstabellen, vor dem ersten Befüllen)
SELECT set_chunk_time_interval(
         format('%I.%I', materialization_hypertable_schema, materialization_hypertable_name)::regclass,
         CASE view_name
              WHEN 'stufe_15'  THEN INTERVAL '7 days'
              WHEN 'stufe_60'  THEN INTERVAL '3 months'   -- Start; nach der 50-Tage-Probe ggf. 6 oder 12 Monate
              WHEN 'stufe_tag' THEN INTERVAL '1 year'
         END)
FROM timescaledb_information.continuous_aggregates
WHERE view_schema = current_schema()
  AND view_name IN ('stufe_15', 'stufe_60', 'stufe_tag');

-- Aktualisierung
SELECT add_continuous_aggregate_policy('stufe_15',
         start_offset => INTERVAL '3 days', end_offset => INTERVAL '15 minutes',
         schedule_interval => INTERVAL '15 minutes');
SELECT add_continuous_aggregate_policy('stufe_60',
         start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 hour',
         schedule_interval => INTERVAL '1 hour');
SELECT add_continuous_aggregate_policy('stufe_tag',
         start_offset => INTERVAL '7 days', end_offset => INTERVAL '1 day',
         schedule_interval => INTERVAL '1 day');

-- Kompression
-- segmentby ausdrücklich setzen: ohne Angabe wählt Timescale (2.32) nur
-- orderby "zeit, entitaet_id" und segmentiert nicht nach Entität
ALTER MATERIALIZED VIEW stufe_15  SET (timescaledb.compress = true,
    timescaledb.compress_segmentby = 'entitaet_id', timescaledb.compress_orderby = 'zeit DESC');
ALTER MATERIALIZED VIEW stufe_60  SET (timescaledb.compress = true,
    timescaledb.compress_segmentby = 'entitaet_id', timescaledb.compress_orderby = 'zeit DESC');
ALTER MATERIALIZED VIEW stufe_tag SET (timescaledb.compress = true,
    timescaledb.compress_segmentby = 'entitaet_id', timescaledb.compress_orderby = 'zeit DESC');
SELECT add_compression_policy('stufe_15',  compress_after => INTERVAL '7 days');
SELECT add_compression_policy('stufe_60',  compress_after => INTERVAL '3 months');
SELECT add_compression_policy('stufe_tag', compress_after => INTERVAL '1 year');

-- Haltedauer: nur stufe_15 wird gelöscht, stufe_60 und stufe_tag bleiben
SELECT add_retention_policy('stufe_15', drop_after => INTERVAL '30 days');

-- ---------------------------------------------------------------------------
-- Archiv für Altdaten (Übernahme aus ltss_60, CSV-, EHW+-Importe)
--
-- WICHTIG: Continuous Aggregates dürfen nie über einen Zeitraum neu berechnet
-- werden, dessen Quelldaten schon gelöscht sind – sonst löschen sie ihre eigenen
-- Werte. Altdaten landen deshalb NICHT in den Stufen, sondern hier.
-- Gleiche Spalten wie stufe_60. Abfragen nehmen das Archiv für alles vor
-- start_neu, die Stufen ab start_neu.
-- ---------------------------------------------------------------------------
CREATE TABLE einstellung (
    name text PRIMARY KEY,
    wert text NOT NULL
);
-- Zeitpunkt, ab dem die Stufen gelten (wird beim ersten Start gesetzt bzw. bei
-- der Übernahme der Altdaten auf den ersten Wert der neuen Integration)
INSERT INTO einstellung (name, wert) VALUES ('start_neu', date_trunc('hour', now())::text);

CREATE TABLE archiv_stunde (
    zeit         timestamptz NOT NULL,
    entitaet_id  int NOT NULL,
    summe        double precision,
    anzahl       bigint NOT NULL DEFAULT 1,
    letzter      double precision,
    letzter_text text,
    quelle       text,
    UNIQUE (entitaet_id, zeit)
);
SELECT create_hypertable('archiv_stunde', by_range('zeit', INTERVAL '1 year'));
ALTER TABLE archiv_stunde SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'entitaet_id',
    timescaledb.compress_orderby   = 'zeit DESC'
);
SELECT add_compression_policy('archiv_stunde', compress_after => INTERVAL '30 days');

-- Tageswerte des Archivs. Keine automatische Aktualisierung: wird nach einem
-- Import mit 900_import_nachrechnen.sql einmal neu berechnet (sicher, weil
-- archiv_stunde nie gelöscht wird).
CREATE MATERIALIZED VIEW archiv_tag
WITH (timescaledb.continuous, timescaledb.materialized_only = true) AS
SELECT
    time_bucket(INTERVAL '1 day', zeit, 'Europe/Berlin')             AS zeit,
    entitaet_id,
    sum(summe)                                                       AS summe,
    sum(anzahl)::bigint                                              AS anzahl,
    last(letzter, zeit)      FILTER (WHERE letzter      IS NOT NULL) AS letzter,
    last(letzter_text, zeit) FILTER (WHERE letzter_text IS NOT NULL) AS letzter_text
FROM archiv_stunde
GROUP BY 1, 2
WITH NO DATA;

-- Kompression auch hier ausdrücklich setzen (2.32 aktiviert sie bei Stufen
-- sonst mit Standardwerten ohne Segmentierung nach Entität)
ALTER MATERIALIZED VIEW archiv_tag SET (timescaledb.compress = true,
    timescaledb.compress_segmentby = 'entitaet_id', timescaledb.compress_orderby = 'zeit DESC');

CREATE FUNCTION start_neu()
RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$ SELECT wert::timestamptz FROM einstellung WHERE name = 'start_neu' $$;

INSERT INTO schema_version (version, skript) VALUES (2, '002_stufen.sql');
