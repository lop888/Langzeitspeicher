-- Langzeitspeicher (lzs) – Index-Gedächtnis: feste Ereignis-ID (0.1.40, 15.12.2026)
--
-- Jeder Logbuch-Eintrag bekommt in der Integration eine feste ID, die auch in der Sicherung
-- (.storage) mitwandert. Mit dieser Spalte schreibt die Integration doppelsicher
-- (INSERT ... ON CONFLICT (ereignis) DO NOTHING): Ein Eintrag, der schon in der DB steht, kommt nicht
-- ein zweites Mal hinein – auch nicht, wenn nach dem Commit die Bestätigung verloren ging oder HA mit
-- einer älteren Sicherung neu startet. Ohne dieses Skript schreibt 0.1.40 wie bisher (ohne Doppelschutz).
--
-- Als postgres in der Logbuch-Datenbank, Schema wie bei logbuch_001:
--   sudo -u postgres psql -d lzs_logbuch -P pager=off -v schema=lzs_test -f logbuch_002_ereignis_id.sql
-- Später für die stabile lzs dasselbe mit -v schema=lzs.
--
-- Kann gefahrlos mehrfach laufen. Bestehende Zeilen behalten ereignis = NULL (zählt nicht als Konflikt).
-- Reihenfolge zur Integration egal: 0.1.40 erkennt die Spalte beim Verbinden.
\set ON_ERROR_STOP on
\if :{?schema}
\else
\echo 'Bitte -v schema=... angeben (z. B. lzs_test)'
\quit
\endif

SELECT set_config('lzs.ziel', :'schema', false) AS schema;
BEGIN;
DO $$
BEGIN
    IF to_regclass(format('%I.index_logbuch', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'index_logbuch fehlt im Schema % – zuerst logbuch_001 einspielen', current_setting('lzs.ziel');
    END IF;
END $$;
ALTER TABLE :"schema".index_logbuch ADD COLUMN IF NOT EXISTS ereignis uuid;
CREATE UNIQUE INDEX IF NOT EXISTS index_logbuch_ereignis ON :"schema".index_logbuch (ereignis);
INSERT INTO :"schema".logbuch_version (version, skript, erstellt)
VALUES (2, 'logbuch_002_ereignis_id.sql', DATE '2026-12-15')
ON CONFLICT (version) DO NOTHING;
COMMIT;

\echo
SELECT version, skript, erstellt, eingespielt FROM :"schema".logbuch_version ORDER BY version;
SELECT count(*) AS zeilen, count(ereignis) AS mit_ereignis_id FROM :"schema".index_logbuch;
