-- Langzeitspeicher (lzs) – DB-User und Rechte
--   psql -d homeassistant -v schema=lzs \
--        -v writer_pw='GEHEIM1' -v reader_pw='GEHEIM2' -f 004_rechte.sql
-- Legt <schema>_writer (Integration) und <schema>_reader (Abfragen) an.
-- Der Writer kann keine Tabellen anlegen, ändern oder löschen.
\set ON_ERROR_STOP on
\set writer :schema '_writer'
\set reader :schema '_reader'
SET search_path TO :"schema", public;

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'writer', :'writer_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'writer') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'reader', :'reader_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'reader') \gexec

GRANT CONNECT, TEMPORARY ON DATABASE :"DBNAME" TO :"writer";
GRANT CONNECT ON DATABASE :"DBNAME" TO :"reader";
GRANT USAGE ON SCHEMA :"schema" TO :"writer", :"reader";

-- Writer: Register lesen (Cache), Messungen, letzter Wert, Lieferungen
GRANT SELECT ON schema_version, entitaet, entitaet_alias, attribut_satz TO :"writer";
GRANT SELECT, INSERT ON messung TO :"writer";
GRANT SELECT, INSERT, UPDATE ON letzter_wert, lieferung TO :"writer";
GRANT EXECUTE ON FUNCTION register_entitaet(text, text, text) TO :"writer";
GRANT EXECUTE ON FUNCTION register_attribut(bytea, jsonb) TO :"writer";
GRANT EXECUTE ON FUNCTION setze_art(text[], text) TO :"writer";
-- Lesen für die Diagnose in HA
GRANT SELECT ON system_zustand, lieferung_24h TO :"writer";
GRANT EXECUTE ON FUNCTION groessen() TO :"writer";

-- Reader: nur Views und Funktionen der Abfrage-Schicht
GRANT SELECT ON aktuell, ltss_kompat, system_zustand, lieferung_24h TO :"reader";
GRANT EXECUTE ON FUNCTION werte(text, timestamptz, timestamptz, text) TO :"reader";
GRANT EXECUTE ON FUNCTION entitaet_nummer(text) TO :"reader";
GRANT EXECUTE ON FUNCTION start_neu() TO :"reader", :"writer";
GRANT EXECUTE ON FUNCTION groessen() TO :"reader";

-- Für ltss_kompat und aktuell braucht der Reader keinen Tabellenzugriff
-- (Views laufen mit den Rechten ihres Besitzers).

INSERT INTO schema_version (version, skript) VALUES (4, '004_rechte.sql');
