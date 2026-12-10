-- Langzeitspeicher (lzs) – Erstelldatum je SQL-Skript in schema_version (fürs Board)
--   sudo -u postgres psql -d lzs           -v schema=lzs      -f 012_erstellt.sql
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 012_erstellt.sql
--
-- Setzt 011 voraus. Kann gefahrlos mehrfach laufen. Ändert keine Messdaten.
-- Neue Spalte "erstellt" = Tag, an dem das Skript geschrieben wurde ("eingespielt" = Tag
-- des Einspielens gibt es schon). Ab 012 trägt jedes neue Skript sein Datum selbst ein.
-- Integration ab 0.1.22 zuerst aktualisieren (kennt Schema 4–12), dann dieses Skript.
\set ON_ERROR_STOP on
BEGIN;
ALTER TABLE :"schema".schema_version ADD COLUMN IF NOT EXISTS erstellt date;
UPDATE :"schema".schema_version s SET erstellt = v.d::date
  FROM (VALUES (1,'2026-11-23'),(2,'2026-11-23'),(3,'2026-11-23'),(4,'2026-11-23'),
               (5,'2026-11-23'),(6,'2026-11-24'),(7,'2026-11-25'),(8,'2026-11-25'),
               (9,'2026-11-27'),(10,'2026-11-29'),(11,'2026-11-29')) v(n, d)
 WHERE s.version = v.n AND s.erstellt IS NULL;
INSERT INTO :"schema".schema_version (version, skript, erstellt)
VALUES (12, '012_erstellt.sql', DATE '2026-12-04')
ON CONFLICT (version) DO NOTHING;
COMMIT;
SELECT version, skript, erstellt, eingespielt::timestamp(0) AS eingespielt
  FROM :"schema".schema_version ORDER BY version;
