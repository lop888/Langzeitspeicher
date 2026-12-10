-- Langzeitspeicher Beta – fehler_board() alle 5 min vorausrechnen (Board-Skript, kein Schema-Stand)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 845_fehler_board_vorausrechnen.sql
--
-- Setzt 844 voraus. Kann gefahrlos mehrfach laufen. Ändert keine Messdaten.
--
-- Der YAML-Sensor "LZS Beta Ausfälle" fragt alle 30 s ab (2.880 Aufrufe am Tag), das Board
-- braucht aber keine Sekunden-Aktualität. Neu:
--   fehler_board_live()      die Rechnung aus 844 (unverändert, nur umbenannt)
--   fehler_board_stand       eine Zeile: Ergebnis der letzten Rechnung + Zeitpunkt
--   fehler_board_rechnen()   Job alle 5 min: rechnet live und legt das Ergebnis ab
--   fehler_board()           liest die abgelegte Zeile; ist sie älter als 15 min (Job hängt),
--                            wird live gerechnet – nie unbemerkt alte Werte.
--                            Neue letzte Spalte "berechnet" = Zeitpunkt der Rechnung.
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regprocedure(format('%I.fehler_board()', current_setting('lzs.ziel'))) IS NULL
       AND to_regprocedure(format('%I.fehler_board_live()', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION '844 ist in % nicht eingespielt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

BEGIN;

-- 1. bisherige Rechnung behalten (nur beim ersten Mal umbenennen)
DO $$
BEGIN
    IF to_regprocedure('fehler_board_live()') IS NULL THEN
        ALTER FUNCTION fehler_board() RENAME TO fehler_board_live;
    ELSE
        DROP FUNCTION IF EXISTS fehler_board();
    END IF;
END $$;

-- 2. Ablage
CREATE TABLE IF NOT EXISTS fehler_board_stand (
    id        int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    berechnet timestamptz NOT NULL,
    daten     jsonb NOT NULL
);

-- 3. Job
CREATE OR REPLACE PROCEDURE fehler_board_rechnen(job_id int DEFAULT NULL, config jsonb DEFAULT NULL)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
BEGIN
    INSERT INTO fehler_board_stand (id, berechnet, daten)
    SELECT 1, now(), to_jsonb(b) FROM fehler_board_live() b
    ON CONFLICT (id) DO UPDATE SET berechnet = EXCLUDED.berechnet, daten = EXCLUDED.daten;
END
$$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_schema = current_schema() AND proc_name = 'fehler_board_rechnen') THEN
        PERFORM add_job(format('%I.fehler_board_rechnen', current_schema())::regproc, INTERVAL '5 minutes');
    END IF;
END $$;

-- 4. Lesen: abgelegter Stand, sonst live
CREATE FUNCTION fehler_board()
RETURNS TABLE (ausfaelle_30d bigint, ausfaelle_7d bigint, ausfaelle_24h bigint, laufend bigint,
               betroffen_30d bigint, letzter_beginn timestamptz, fehler_entitaeten bigint,
               fehler_zeilen bigint, fehler_kb numeric, roh_behalten_prozent numeric,
               logbuch_mb numeric, rangliste json, ausgeblendet_30d bigint, ausnahmen json,
               berechnet timestamptz)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    s record;
BEGIN
    SELECT * INTO s FROM fehler_board_stand WHERE id = 1 AND fehler_board_stand.berechnet > now() - INTERVAL '15 minutes';
    IF FOUND THEN
        RETURN QUERY
            SELECT x.ausfaelle_30d, x.ausfaelle_7d, x.ausfaelle_24h, x.laufend, x.betroffen_30d,
                   x.letzter_beginn, x.fehler_entitaeten, x.fehler_zeilen, x.fehler_kb,
                   x.roh_behalten_prozent, x.logbuch_mb, x.rangliste, x.ausgeblendet_30d, x.ausnahmen,
                   s.berechnet
            FROM jsonb_to_record(s.daten) AS x(ausfaelle_30d bigint, ausfaelle_7d bigint, ausfaelle_24h bigint,
                 laufend bigint, betroffen_30d bigint, letzter_beginn timestamptz, fehler_entitaeten bigint,
                 fehler_zeilen bigint, fehler_kb numeric, roh_behalten_prozent numeric, logbuch_mb numeric,
                 rangliste json, ausgeblendet_30d bigint, ausnahmen json);
        RETURN;
    END IF;
    RETURN QUERY SELECT l.*, now() FROM fehler_board_live() l;
END
$$;

-- Härtung und Rechte
ALTER FUNCTION fehler_board() SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION fehler_board_live() SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION fehler_board() FROM PUBLIC;
REVOKE ALL ON FUNCTION fehler_board_live() FROM PUBLIC;
REVOKE ALL ON PROCEDURE fehler_board_rechnen(int, jsonb) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN
        GRANT EXECUTE ON FUNCTION fehler_board() TO yaml;
        -- das Recht aus 842 wandert beim Umbenennen mit; yaml braucht nur den Stand
        REVOKE ALL ON FUNCTION fehler_board_live() FROM yaml;
    END IF;
END $$;

-- erster Stand sofort
CALL fehler_board_rechnen();

-- Gegenprobe: abgelegter Stand = Live-Rechnung (gleiche Transaktion, gleiches now())
DO $$
BEGIN
    IF (SELECT to_jsonb(b) - 'berechnet' FROM fehler_board() b)
       IS DISTINCT FROM (SELECT to_jsonb(l) FROM fehler_board_live() l) THEN
        RAISE EXCEPTION 'Abgelegter Stand weicht von der Live-Rechnung ab – nichts geändert';
    END IF;
    RAISE NOTICE 'fehler_board() liest jetzt den Stand von %, Job alle 5 min', (SELECT berechnet FROM fehler_board_stand);
END $$;

COMMIT;

\timing on
SELECT ausfaelle_30d, laufend, betroffen_30d, berechnet FROM fehler_board();
\timing off
