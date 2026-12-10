-- Langzeitspeicher (lzs) – Index-Gedächtnis (Logbuch), eigene Datenbank
--
-- Hält Änderungen am Entitäten-Index fest: Einheit, device_class, state_class, Art
-- (mittel/letzter), Umbenennen, Entfernen, Neuaufnahme. Wird nie verdichtet oder gekürzt.
-- Die Messdaten-Datenbank (homeassistant bzw. lzs) wird hier NICHT angefasst.
--
-- Einmalig als postgres (Beispiel Beta, Schema lzs_test, Benutzer lzs_test_writer):
--   sudo -u postgres psql -c "CREATE DATABASE lzs_logbuch"
--   sudo -u postgres psql -d lzs_logbuch -v schema=lzs_test -v nutzer=lzs_test_writer -f logbuch_001_einrichten.sql
-- Später für die stabile Integration dasselbe Skript noch einmal mit deren Schema/Benutzer
-- (z. B. -v schema=lzs -v nutzer=<Schreib-Benutzer der stabilen lzs>).
--
-- Dazu in pg_hba.conf eine Zeile für die neue Datenbank (wie die vorhandene des Benutzers):
--   host  lzs_logbuch  lzs_test_writer  192.168.1.0/24  scram-sha-256
-- und danach:  sudo systemctl reload postgresql
--
-- Kann gefahrlos mehrfach laufen.
\set ON_ERROR_STOP on
\if :{?schema}
\else
\echo 'Bitte -v schema=... angeben (z. B. lzs_test)'
\quit
\endif
\if :{?nutzer}
\else
\echo 'Bitte -v nutzer=... angeben (z. B. lzs_test_writer)'
\quit
\endif

BEGIN;
CREATE SCHEMA IF NOT EXISTS :"schema";
REVOKE ALL ON SCHEMA :"schema" FROM PUBLIC;

CREATE TABLE IF NOT EXISTS :"schema".index_logbuch (
    id          bigserial PRIMARY KEY,
    zeit        timestamptz NOT NULL,                 -- wann HA die Änderung gesehen hat
    entity_id   text NOT NULL,                        -- '*' bei 'basis'
    art         text NOT NULL CHECK (art IN ('basis', 'neu', 'einheit', 'device_class', 'state_class',
                                             'art', 'umbenannt', 'entfernt')),
    alt         text,
    neu         text,
    notiz       text,
    quelle      text NOT NULL,                        -- lzs oder lzs_beta
    eingetragen timestamptz NOT NULL DEFAULT now()    -- wann es in der DB ankam (offline gesammelt = später)
);
CREATE INDEX IF NOT EXISTS index_logbuch_zeit ON :"schema".index_logbuch (zeit DESC);
CREATE INDEX IF NOT EXISTS index_logbuch_entitaet ON :"schema".index_logbuch (entity_id, zeit DESC);

-- Letzter bekannter Stand je Entität: daran erkennt die Integration Änderungen,
-- auch solche, die passiert sind, während HA aus war
CREATE TABLE IF NOT EXISTS :"schema".index_stand (
    entity_id    text PRIMARY KEY,
    einheit      text,
    device_class text,
    state_class  text,
    geaendert    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS :"schema".logbuch_version (
    version     int PRIMARY KEY,
    skript      text NOT NULL,
    erstellt    date NOT NULL,
    eingespielt timestamptz NOT NULL DEFAULT now()
);
INSERT INTO :"schema".logbuch_version (version, skript, erstellt)
VALUES (1, 'logbuch_001_einrichten.sql', DATE '2026-12-06')
ON CONFLICT (version) DO NOTHING;

-- Rechte: Logbuch nur anhängen (kein UPDATE/DELETE), Stand pflegen
GRANT USAGE ON SCHEMA :"schema" TO :"nutzer";
GRANT SELECT, INSERT ON :"schema".index_logbuch TO :"nutzer";
GRANT USAGE ON SEQUENCE :"schema".index_logbuch_id_seq TO :"nutzer";
GRANT SELECT, INSERT, UPDATE, DELETE ON :"schema".index_stand TO :"nutzer";
GRANT SELECT ON :"schema".logbuch_version TO :"nutzer";
COMMIT;

REVOKE CONNECT ON DATABASE :"DBNAME" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"DBNAME" TO :"nutzer";

\echo
\echo 'Index-Gedächtnis eingerichtet:'
SELECT version, skript, erstellt, eingespielt::timestamp(0) AS eingespielt FROM :"schema".logbuch_version ORDER BY version;
SELECT count(*) AS eintraege FROM :"schema".index_logbuch;
