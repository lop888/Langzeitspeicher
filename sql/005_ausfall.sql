-- Langzeitspeicher (lzs) – letzter_wert zeigt laufende Ausfälle an
--   psql -d homeassistant -v schema=lzs_test -f 005_ausfall.sql
--
-- letzter_wert bleibt der letzte GÜLTIGE Wert (Kacheln werden bei einem kurzen
-- Ausfall nicht leer). Neu: ausfall_seit ist gesetzt, solange die jüngste
-- Meldung einer Entität eine Ausfall-Markierung (NULL) war, und wird beim
-- nächsten gültigen Wert wieder geleert. Gepflegt von der Integration ab 0.1.3.
-- Rein additiv: bestehende Abfragen und Rechte bleiben unverändert.
\set ON_ERROR_STOP on
-- Schutz: Schema muss mit 001–004 angelegt sein, sonst landen Funktionen in public
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regclass(format('%I.messung', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % ist nicht mit 001–004 eingerichtet – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

ALTER TABLE letzter_wert ADD COLUMN IF NOT EXISTS ausfall_seit timestamptz;

CREATE OR REPLACE VIEW aktuell AS
SELECT e.entity_id, e.einheit, e.art, l.zeit, l.wert_num, l.wert_text, l.ausfall_seit
FROM letzter_wert l
JOIN entitaet e ON e.id = l.entitaet_id;

INSERT INTO schema_version (version, skript) VALUES (5, '005_ausfall.sql')
ON CONFLICT (version) DO NOTHING;
