-- Nachbildung der Objekte, die 014 braucht, auf PostgreSQL OHNE TimescaleDB.
-- Continuous Aggregates als normale Views, time_bucket über date_bin/date_trunc.
-- Ersetzt keinen Test auf einer echten TimescaleDB.
\set ON_ERROR_STOP on
DROP SCHEMA IF EXISTS lzs_test CASCADE;
CREATE SCHEMA lzs_test;
SET search_path TO lzs_test, public;

CREATE OR REPLACE FUNCTION public.time_bucket(b interval, ts timestamptz) RETURNS timestamptz
LANGUAGE sql IMMUTABLE AS $$ SELECT date_bin(b, ts, '2000-01-03 00:00:00+00'::timestamptz) $$;
CREATE OR REPLACE FUNCTION public.time_bucket(b interval, ts timestamptz, tz text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$ SELECT date_trunc('day', ts, tz) $$;   -- nur 1 Tag wird so genutzt

CREATE TABLE schema_version (version int PRIMARY KEY, skript text NOT NULL,
                             eingespielt timestamptz NOT NULL DEFAULT now(), erstellt date);
INSERT INTO schema_version (version, skript) SELECT g, 'stub' FROM generate_series(1, 13) g;
CREATE TABLE entitaet (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, entity_id text NOT NULL UNIQUE,
                       art text NOT NULL DEFAULT 'mittel');
CREATE TABLE entitaet_alias (alias text PRIMARY KEY, entitaet_id int NOT NULL);
CREATE TABLE messung (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, wert_num double precision,
                      wert_text text, attribut_id int);
CREATE INDEX messung_ent_zeit ON messung (entitaet_id, zeit DESC);
CREATE TABLE roh_behalten (LIKE messung);
CREATE TABLE lieferung (id uuid PRIMARY KEY, empfangen timestamptz NOT NULL DEFAULT now(),
                        von timestamptz, bis timestamptz, zeilen_soll int NOT NULL,
                        summe_soll double precision NOT NULL, zeilen_ist int, summe_ist double precision,
                        quelle text);
CREATE TABLE einstellung (name text PRIMARY KEY, wert text NOT NULL);
INSERT INTO einstellung VALUES ('start_neu', '2000-01-01 00:00+00');
CREATE TABLE archiv_stunde (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, summe double precision,
                            anzahl bigint NOT NULL DEFAULT 1, letzter double precision, letzter_text text, quelle text);
CREATE TABLE archiv_tag (LIKE archiv_stunde);
CREATE TABLE zeitmittel_15 (zeit timestamptz, entitaet_id int, integral double precision, dauer double precision);
CREATE TABLE zeitmittel_60 (LIKE zeitmittel_15);
CREATE TABLE zeitmittel_tag (LIKE zeitmittel_15);

CREATE VIEW stufe_15 AS
SELECT time_bucket(INTERVAL '15 minutes', zeit) AS zeit, entitaet_id, sum(wert_num) AS summe,
       count(wert_num) AS anzahl,
       (array_agg(wert_num ORDER BY zeit DESC) FILTER (WHERE wert_num IS NOT NULL))[1] AS letzter,
       (array_agg(wert_text ORDER BY zeit DESC) FILTER (WHERE wert_text IS NOT NULL))[1] AS letzter_text
FROM messung GROUP BY 1, 2;
CREATE VIEW stufe_60 AS
SELECT time_bucket(INTERVAL '1 hour', zeit) AS zeit, entitaet_id, sum(summe) AS summe,
       sum(anzahl)::bigint AS anzahl,
       (array_agg(letzter ORDER BY zeit DESC) FILTER (WHERE letzter IS NOT NULL))[1] AS letzter,
       (array_agg(letzter_text ORDER BY zeit DESC) FILTER (WHERE letzter_text IS NOT NULL))[1] AS letzter_text
FROM stufe_15 GROUP BY 1, 2;
CREATE VIEW stufe_tag AS
SELECT time_bucket(INTERVAL '1 day', zeit, 'Europe/Berlin') AS zeit, entitaet_id, sum(summe) AS summe,
       sum(anzahl)::bigint AS anzahl,
       (array_agg(letzter ORDER BY zeit DESC) FILTER (WHERE letzter IS NOT NULL))[1] AS letzter,
       (array_agg(letzter_text ORDER BY zeit DESC) FILTER (WHERE letzter_text IS NOT NULL))[1] AS letzter_text
FROM stufe_60 GROUP BY 1, 2;

CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE
AS $$ SELECT wert::timestamptz FROM einstellung WHERE name = 'start_neu' $$;
CREATE FUNCTION tag_ende(ts timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE
AS $$ SELECT ((ts AT TIME ZONE 'Europe/Berlin') + INTERVAL '1 day') AT TIME ZONE 'Europe/Berlin' $$;
CREATE FUNCTION entitaet_nummer(p_entity text) RETURNS int LANGUAGE sql STABLE
AS $$ SELECT coalesce((SELECT a.entitaet_id FROM entitaet_alias a WHERE a.alias = p_entity),
                      (SELECT e.id FROM entitaet e WHERE e.entity_id = p_entity)) $$;
CREATE VIEW lieferung_24h AS
SELECT count(*) AS lieferungen, coalesce(sum(zeilen_ist), 0) AS zeilen, max(empfangen) AS letzte,
       count(*) FILTER (WHERE zeilen_ist IS DISTINCT FROM zeilen_soll) AS abweichungen
FROM lieferung WHERE empfangen > now() - INTERVAL '24 hours';
