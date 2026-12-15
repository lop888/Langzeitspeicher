-- Langzeitspeicher (lzs) – Kürzen von roh_behalten in ganzen UTC-Tagen
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 011_kuerzen_utc.sql
--
-- Setzt 010 voraus. Kann gefahrlos mehrfach laufen. Löscht beim Einspielen nichts.
-- REIHENFOLGE: zuerst die Integration 0.1.20 einspielen (kennt Schema-Version 11),
-- dann dieses Skript.
--
-- Fehler aus 010 (Prüfung 29.11.2026, Befund 5): _roh_behalten_begrenzen zählte die
-- Kürzungsgrenze mit "+ INTERVAL '1 day'" weiter. Auf timestamptz rechnet das in der
-- Zeitzone der Sitzung: Bei Europe/Berlin wird über die Umstellung im Herbst aus
-- 00:00 UTC 01:00 UTC – eine Stunde des nächsten Tages wäre mit gelöscht worden, im
-- Frühjahr eine Stunde zu wenig. Betrifft nur das Kürzen über dem Limit (500 MB).
-- Jetzt wird in UTC weitergezählt. Dieselbe Fassung steht auch in 010, damit ein
-- erneutes Einspielen von 010 den Fehler nicht zurückbringt.
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regclass(format('%I.schema_version', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % fehlt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;
DO $$
BEGIN
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 10 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION '010 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

-- Über dem Limit: älteste ganze Tage (UTC) löschen, bis höchstens 90 % belegt sind
CREATE OR REPLACE FUNCTION _roh_behalten_begrenzen()
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_max   bigint := _roh_behalten_max_zeilen();
    v_n     bigint := (SELECT count(*) FROM roh_behalten);
    v_ab    timestamptz;
    v_grenze timestamptz;
    v_weg   bigint;
BEGIN
    IF v_n <= v_max THEN
        RETURN 0;
    END IF;
    SELECT min(zeit) INTO v_ab FROM roh_behalten;
    -- Ziel 90 %: Ab der ersten Zeile, die bleiben soll, wird der ganze Tag (UTC) behalten;
    -- liegt man damit noch über dem Limit, fällt Tag für Tag mehr weg – nie mehr als nötig
    SELECT date_trunc('day', r.zeit, 'UTC') INTO v_grenze
    FROM roh_behalten r ORDER BY r.zeit
    OFFSET greatest(v_n - (v_max * 9 / 10), 0) LIMIT 1;
    WHILE (SELECT count(*) FROM roh_behalten WHERE zeit >= v_grenze) > v_max LOOP
        -- in UTC weiterzählen: "+ 1 day" auf timestamptz rechnet in der Zeitzone der
        -- Sitzung und wäre über eine Sommerzeitumstellung 23 oder 25 Stunden (011)
        v_grenze := (v_grenze AT TIME ZONE 'UTC' + INTERVAL '1 day') AT TIME ZONE 'UTC';
    END LOOP;
    DELETE FROM roh_behalten WHERE zeit < v_grenze;
    GET DIAGNOSTICS v_weg = ROW_COUNT;
    INSERT INTO roh_behalten_protokoll (aktion, von, bis, zeilen, bemerkung)
    VALUES ('gekuerzt', v_ab, v_grenze, v_weg,
            format('Limit %s Zeilen (%s MB) überschritten: %s Zeilen, danach %s',
                   v_max, (SELECT wert FROM einstellung WHERE name = 'roh_behalten_limit_mb'), v_n, v_n - v_weg));
    RAISE WARNING 'lzs_aufraeumen: roh_behalten über dem Limit, % Zeilen vor % gelöscht (Protokoll)', v_weg, v_grenze;
    RETURN v_weg;
END
$$;

REVOKE ALL ON FUNCTION _roh_behalten_begrenzen() FROM PUBLIC;

INSERT INTO schema_version (version, skript) VALUES (11, '011_kuerzen_utc.sql')
ON CONFLICT (version) DO NOTHING;

\echo
\echo '== 011 eingespielt. Stand:'
SELECT max(version) AS schema_version FROM schema_version;
