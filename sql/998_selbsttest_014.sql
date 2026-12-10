-- Langzeitspeicher (lzs) – Selbsttest für 014 (werte() mit Status und max_punkte)
--
-- Läuft in 980 nach 990 im Wegwerf-Schema lzs_probe, nachdem dort 012–014 eingespielt sind.
-- Nutzt die Testdaten aus 990 (sensor.selbsttest_mittel). Verweigert sich bei "lzs".
-- Erwartet: am Ende "SELBSTTEST 014 BESTANDEN".
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET client_min_messages TO notice;
DO $$ BEGIN
    IF current_schema() IN ('lzs', 'lzs_test') THEN
        RAISE EXCEPTION 'Selbsttest nicht in lzs/lzs_test ausführen';
    END IF;
    IF (SELECT max(version) FROM schema_version) < 14 THEN
        RAISE EXCEPTION '014 ist nicht eingespielt';
    END IF;
END $$;

-- 20. werte() aus 014: jedes Raster mit Status, letzter Wert gilt weiter, max_punkte
DO $$
DECLARE
    T   timestamptz := date_trunc('hour', now()) - INTERVAL '3 hours';
    v_l int;
BEGIN
    SELECT e_id INTO v_l FROM register_entitaet('sensor.selbsttest_luecke', 'W', 'mittel');
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (T + INTERVAL '5 minutes', v_l, 5), (T + INTERVAL '2 hours 5 minutes', v_l, 7);
END $$;
SELECT (date_trunc('hour', now()) - INTERVAL '3 hours') AS t20 \gset
CALL refresh_continuous_aggregate('stufe_15', :'t20'::timestamptz, now());
CALL refresh_continuous_aggregate('stufe_60', :'t20'::timestamptz, now());
DO $$
DECLARE
    T  timestamptz := date_trunc('hour', now()) - INTERVAL '3 hours';
    s  text;
    w  double precision;
    n  bigint;
BEGIN
    SELECT string_agg(x.status, ',' ORDER BY x.zeit) INTO s
    FROM werte('sensor.selbsttest_luecke', T, T + INTERVAL '3 hours', '60') x;
    IF s IS DISTINCT FROM 'wert,unveraendert,wert' THEN
        RAISE EXCEPTION '20: Status der Stunden % statt wert,unveraendert,wert', s;
    END IF;
    SELECT x.wert INTO w FROM werte('sensor.selbsttest_luecke', T, T + INTERVAL '3 hours', '60') x
    WHERE x.zeit = T + INTERVAL '1 hour';
    IF w IS DISTINCT FROM 5::double precision THEN
        RAISE EXCEPTION '20: unveränderte Stunde zeigt % statt des letzten Werts 5', w;
    END IF;
    -- 3 volle Stunden: roh (180 Zeilen) und 15 min (12 Raster) passen nicht in 10, 60 min schon
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_mittel', T, T + INTERVAL '3 hours', NULL, 10);
    IF n <> 3 THEN
        RAISE EXCEPTION '20: max_punkte 10 liefert % Zeilen statt 3 Stunden', n;
    END IF;
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_mittel', T, T + INTERVAL '3 hours', NULL, 10) x WHERE x.status <> 'wert';
    IF n <> 0 THEN
        RAISE EXCEPTION '20: % Stunden des lückenlosen Sensors nicht als wert', n;
    END IF;
    RAISE NOTICE 'OK 20: werte() mit Status je Raster, letzter Wert gilt weiter, max_punkte wählt 60 min';
END $$;

\echo
\echo '=== SELBSTTEST 014 BESTANDEN ==='
