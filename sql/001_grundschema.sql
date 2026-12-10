-- Langzeitspeicher (lzs) – Grundschema
-- Aufruf auf dem db-server (als postgres oder DB-Owner):
--   psql -d homeassistant -v schema=lzs -f 001_grundschema.sql
-- Beta-Schema:  -v schema=lzs_test
\set ON_ERROR_STOP on

CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE SCHEMA IF NOT EXISTS :"schema";
SET search_path TO :"schema", public;

-- Version des eingespielten Schemas, wird von der Integration beim Start geprüft
CREATE TABLE schema_version (
    version     int PRIMARY KEY,
    skript      text NOT NULL,
    eingespielt timestamptz NOT NULL DEFAULT now()
);

-- Register: jede Entität genau einmal
CREATE TABLE entitaet (
    id        int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_id text NOT NULL UNIQUE,
    einheit   text,
    art       text NOT NULL DEFAULT 'mittel' CHECK (art IN ('mittel', 'letzter')),
    art_fest  boolean NOT NULL DEFAULT false,   -- true = in der UI festgelegt, wird nicht automatisch geändert
    langzeit  boolean NOT NULL DEFAULT true,    -- Reserve: Schalter „Langzeit ja/nein“
    angelegt  timestamptz NOT NULL DEFAULT now()
);

-- Alte oder doppelte Namen (z. B. _2) zeigen auf dieselbe Nummer
CREATE TABLE entitaet_alias (
    alias       text PRIMARY KEY,
    entitaet_id int NOT NULL REFERENCES entitaet(id)
);

-- Jeder unterschiedliche Attributsatz genau einmal
CREATE TABLE attribut_satz (
    id        int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    hash      bytea NOT NULL UNIQUE,
    attribute jsonb NOT NULL,
    angelegt  timestamptz NOT NULL DEFAULT now()
);

-- Rohdaten
CREATE TABLE messung (
    zeit        timestamptz NOT NULL,
    entitaet_id int NOT NULL,
    wert_num    double precision,   -- NULL ohne wert_text = markierter Ausfall
    wert_text   text,               -- nur bei Nicht-Zahlen
    attribut_id int                 -- nur gesetzt, wenn sich der Attributsatz geändert hat
);

SELECT create_hypertable('messung', by_range('zeit', INTERVAL '1 day'));
CREATE INDEX messung_ent_zeit ON messung (entitaet_id, zeit DESC);

ALTER TABLE messung SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'entitaet_id',
    timescaledb.compress_orderby   = 'zeit DESC'
);
SELECT add_compression_policy('messung', compress_after => INTERVAL '1 day');
SELECT add_retention_policy('messung', drop_after => INTERVAL '10 days');

-- Aktueller Stand jeder Entität (für Abfragen ohne Zeitbereich)
CREATE TABLE letzter_wert (
    entitaet_id int PRIMARY KEY REFERENCES entitaet(id),
    zeit        timestamptz NOT NULL,
    wert_num    double precision,
    wert_text   text
);

-- Lieferprotokoll
CREATE TABLE lieferung (
    id          uuid PRIMARY KEY,
    empfangen   timestamptz NOT NULL DEFAULT now(),
    von         timestamptz,
    bis         timestamptz,
    zeilen_soll int NOT NULL,
    summe_soll  double precision NOT NULL,
    zeilen_ist  int,
    summe_ist   double precision,
    quelle      text
);
CREATE INDEX lieferung_empfangen ON lieferung (empfangen);

-- Entität anlegen oder nachschlagen (inkl. Alias). Liefert Nummer und Art.
CREATE FUNCTION register_entitaet(p_entity text, p_einheit text, p_art text)
RETURNS TABLE (e_id int, e_art text)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_id int;
BEGIN
    SELECT a.entitaet_id INTO v_id FROM entitaet_alias a WHERE a.alias = p_entity;
    IF v_id IS NULL THEN
        INSERT INTO entitaet (entity_id, einheit, art)
        VALUES (p_entity, p_einheit, coalesce(p_art, 'mittel'))
        ON CONFLICT (entity_id) DO NOTHING;
        SELECT e.id INTO v_id FROM entitaet e WHERE e.entity_id = p_entity;
    END IF;
    RETURN QUERY SELECT e.id, e.art FROM entitaet e WHERE e.id = v_id;
END
$$;

-- Attributsatz anlegen oder nachschlagen
CREATE FUNCTION register_attribut(p_hash bytea, p_attr jsonb)
RETURNS int
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_id int;
BEGIN
    INSERT INTO attribut_satz (hash, attribute) VALUES (p_hash, p_attr)
    ON CONFLICT (hash) DO NOTHING;
    SELECT s.id INTO v_id FROM attribut_satz s WHERE s.hash = p_hash;
    RETURN v_id;
END
$$;

-- Art aus der UI festlegen (nur vorhandene Entitäten)
CREATE FUNCTION setze_art(p_entities text[], p_art text)
RETURNS int
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_anzahl int;
BEGIN
    IF p_art NOT IN ('mittel', 'letzter') THEN
        RAISE EXCEPTION 'Unbekannte Art: %', p_art;
    END IF;
    UPDATE entitaet SET art = p_art, art_fest = true
    WHERE entity_id = ANY (p_entities) AND (art <> p_art OR NOT art_fest);
    GET DIAGNOSTICS v_anzahl = ROW_COUNT;
    RETURN v_anzahl;
END
$$;

-- Lieferprotokoll nach 30 Tagen aufräumen (als Timescale-Job)
CREATE PROCEDURE lieferung_aufraeumen(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
BEGIN
    DELETE FROM lieferung WHERE empfangen < now() - INTERVAL '30 days';
END
$$;
SELECT add_job('lieferung_aufraeumen', INTERVAL '1 day', initial_start => date_trunc('day', now()) + INTERVAL '1 day 4 hours 15 minutes');

REVOKE ALL ON FUNCTION register_entitaet(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION register_attribut(bytea, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION setze_art(text[], text) FROM PUBLIC;

INSERT INTO schema_version (version, skript) VALUES (1, '001_grundschema.sql');
