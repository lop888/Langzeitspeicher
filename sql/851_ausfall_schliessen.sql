-- Langzeitspeicher – einzelne offene Ausfälle von Hand schließen (17.12.2026, zu 0.1.47)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test \
--        -v namen='sensor.a,switch.b' -f 851_ausfall_schliessen.sql
--
-- Wofür: Vor 0.1.47 blieb der Ausfall einer Entität offen, wenn sie entfernt oder umbenannt wurde,
-- während sie ausgefallen war. Ab 0.1.64 schließt die Integration solche Altfälle selbst, eine Stunde nach dem
-- HA-Start; dann braucht es dieses Skript nicht mehr. Es schreibt für jeden genannten Namen, dessen Ausfall noch
-- offen ist, eine 0 ("wieder gültig") mit dem Zeitpunkt jetzt in die Fehler-Entität "<name>#f1g" –
-- dasselbe, was die Integration ab 0.1.47 beim Entfernen schreibt.
--
-- Ändert und löscht keine vorhandenen Zeilen, fügt je Name höchstens eine Zeile hinzu. Namen ohne
-- offenen Ausfall werden übersprungen (mehrfaches Ausführen ist harmlos). Alles in einer Transaktion.
-- Danach die Integration neu laden, damit sie den Stand aus der DB übernimmt.
\set ON_ERROR_STOP on
\if :{?schema}
\else
  \echo 'Abbruch: bitte mit -v schema=lzs_test aufrufen.'
  \quit
\endif
\if :{?namen}
\else
  \echo 'Abbruch: bitte die Entitäten mit -v namen=''sensor.a,switch.b'' angeben.'
  \quit
\endif
SELECT set_config('lzs.ziel', :'schema', false) AS schema;
DO $$
BEGIN
    IF to_regclass(format('%I.schema_version', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % fehlt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

BEGIN;
SET LOCAL lock_timeout = '30s';

-- Genannte Namen mit offenem Ausfall (letzter Code der Fehler-Entität > 0)
CREATE TEMP TABLE _zu ON COMMIT DROP AS
SELECT e.id, a.entity_id, a.beginn, a.zustand
FROM ausfaelle() a
JOIN entitaet e ON e.entity_id = a.entity_id || '#f1g'
WHERE a.ende IS NULL
  AND a.entity_id = ANY (string_to_array(replace(:'namen', ' ', ''), ','));

\echo '== Wird geschlossen:'
SELECT entity_id, beginn, zustand FROM _zu ORDER BY beginn, entity_id;
\echo '== Genannt, aber ohne offenen Ausfall (übersprungen):'
SELECT n AS entity_id FROM unnest(string_to_array(replace(:'namen', ' ', ''), ',')) n
WHERE n <> '' AND n NOT IN (SELECT entity_id FROM _zu) ORDER BY 1;

INSERT INTO messung (zeit, entitaet_id, wert_num)
SELECT now(), id, 0 FROM _zu;

-- letzter Stand wie nach einer Lieferung (daraus liest die Integration beim Start den offenen Code)
UPDATE letzter_wert l
SET zeit = now(), wert_num = 0, wert_text = NULL
FROM _zu z
WHERE l.entitaet_id = z.id AND l.zeit <= now();

-- Gegenprobe: keiner der genannten Namen darf noch offen sein
DO $$
DECLARE
    n int;
BEGIN
    SELECT count(*) INTO n FROM ausfaelle() a JOIN _zu z ON z.entity_id = a.entity_id WHERE a.ende IS NULL;
    IF n > 0 THEN
        RAISE EXCEPTION 'Gegenprobe gescheitert: % Ausfälle noch offen – nichts geändert', n;
    END IF;
END $$;
COMMIT;

\echo '== Danach noch offen (alle Entitäten):'
SELECT count(*) AS offene_ausfaelle FROM ausfaelle() WHERE ende IS NULL;
