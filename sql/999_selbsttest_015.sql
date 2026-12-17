-- Langzeitspeicher (lzs) – Selbsttest für 015 (Lücken über Lebenszeichen, dauerhaft festgehalten)
--
-- Läuft in 980 nach 998 im Wegwerf-Schema lzs_probe, nachdem dort 015 eingespielt ist.
-- Verweigert sich bei lzs/lzs_test. Erwartet: am Ende "SELBSTTEST 015 BESTANDEN".
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET client_min_messages TO notice;
DO $$ BEGIN
    IF current_schema() IN ('lzs', 'lzs_test') THEN
        RAISE EXCEPTION 'Selbsttest nicht in lzs/lzs_test ausführen';
    END IF;
    IF (SELECT max(version) FROM schema_version) < 15 THEN
        RAISE EXCEPTION '015 ist nicht eingespielt';
    END IF;
END $$;

-- 30. Testdaten: Wert um T+5 min, Lebenszeichen T..T+65 min und T+3h..T+4h (HA dazwischen aus),
--     dazu eine breite Lieferung von T-2 Tage bis T+3h50 (überdeckt die Lücke nicht mehr)
DO $$
DECLARE
    T   timestamptz := date_trunc('hour', now()) - INTERVAL '6 hours';
    v_e int;
BEGIN
    -- Die Stufen gelten erst ab start_neu (davor liest werte() das Archiv): Testzeitraum davor
    -- legen ist im Wegwerf-Schema erlaubt (in einem echten Schema wandert start_neu nie nach vorn)
    UPDATE einstellung SET wert = least(wert::timestamptz, T - INTERVAL '1 hour')::text WHERE name = 'start_neu';
    SELECT e_id INTO v_e FROM register_entitaet('sensor.selbsttest_015', 'W', 'mittel');
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (T + INTERVAL '5 minutes', v_e, 5);
    INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
    SELECT gen_random_uuid(), T + g * INTERVAL '1 minute', T + (g + 1) * INTERVAL '1 minute', 0, 0, 0, 0, 'selbsttest_015'
    FROM generate_series(0, 64) g
    UNION ALL
    SELECT gen_random_uuid(), T + g * INTERVAL '1 minute', T + (g + 1) * INTERVAL '1 minute', 0, 0, 0, 0, 'selbsttest_015'
    FROM generate_series(180, 239) g;
    INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
    VALUES (gen_random_uuid(), T - INTERVAL '2 days', T + INTERVAL '230 minutes', 50, 0, 50, 0, 'selbsttest_015');
END $$;
SELECT (date_trunc('hour', now()) - INTERVAL '6 hours') AS t30 \gset
CALL refresh_continuous_aggregate('stufe_15', :'t30'::timestamptz, now());
CALL refresh_continuous_aggregate('stufe_60', :'t30'::timestamptz, now());

DO $$
DECLARE
    T  timestamptz := date_trunc('hour', now()) - INTERVAL '6 hours';
    s  text;
    n  bigint;
BEGIN
    SELECT string_agg(x.status, ',' ORDER BY x.zeit) INTO s
    FROM werte('sensor.selbsttest_015', T, T + INTERVAL '4 hours', '60') x;
    IF s IS DISTINCT FROM 'wert,unveraendert,keine_daten,unveraendert' THEN
        RAISE EXCEPTION '30: Status % statt wert,unveraendert,keine_daten,unveraendert (breite Lieferung überdeckt die Lücke?)', s;
    END IF;
    RAISE NOTICE 'OK 30: Lücke aus den Lebenszeichen erkannt, breite Lieferung überdeckt sie nicht';

    -- 31. Festhalten und Protokoll löschen wie nach 30 Tagen: Lücke bleibt
    PERFORM _luecken_festschreiben();
    SELECT count(*) INTO n FROM luecke WHERE beginn = T + INTERVAL '65 minutes' AND ende = T + INTERVAL '180 minutes';
    IF n <> 1 THEN
        RAISE EXCEPTION '31: Lücke T+65..T+180 nicht festgehalten (% Zeilen)', n;
    END IF;
    DELETE FROM lieferung WHERE quelle = 'selbsttest_015';
    SELECT string_agg(x.status, ',' ORDER BY x.zeit) INTO s
    FROM werte('sensor.selbsttest_015', T, T + INTERVAL '4 hours', '60') x;
    IF s IS DISTINCT FROM 'wert,unveraendert,keine_daten,unveraendert' THEN
        RAISE EXCEPTION '31: nach dem Löschen des Protokolls Status % statt wert,unveraendert,keine_daten,unveraendert', s;
    END IF;
    RAISE NOTICE 'OK 31: Lücke festgehalten, nach dem Löschen des Protokolls weiter sichtbar';

    -- 32. Rohdaten: genau ein Abriss am Beginn der Lücke
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_015', T, T + INTERVAL '4 hours', 'roh') x
    WHERE x.status = 'keine_daten';
    IF n <> 1 THEN
        RAISE EXCEPTION '32: Rohdaten mit % Abrissen statt 1', n;
    END IF;
    RAISE NOTICE 'OK 32: Rohdaten mit genau einem Abriss';
END $$;

-- 33. Der Job sichert vor dem Löschen (Lebenszeichen mit altem Empfang, Lücke dazwischen)
DO $$
DECLARE
    A timestamptz := date_trunc('hour', now()) - INTERVAL '40 days';
    n bigint;
BEGIN
    INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
    VALUES (gen_random_uuid(), A + INTERVAL '1 minute', A, A + INTERVAL '1 minute', 0, 0, 0, 0, 'selbsttest_015'),
           (gen_random_uuid(), A + INTERVAL '2 hours', A + INTERVAL '2 hours', A + INTERVAL '121 minutes', 0, 0, 0, 0, 'selbsttest_015');
    CALL lieferung_aufraeumen(0, NULL);
    SELECT count(*) INTO n FROM lieferung WHERE quelle = 'selbsttest_015';
    IF n <> 0 THEN
        RAISE EXCEPTION '33: lieferung_aufraeumen hat die alten Zeilen nicht gelöscht (% übrig)', n;
    END IF;
    SELECT count(*) INTO n FROM luecke WHERE beginn = A + INTERVAL '1 minute' AND ende = A + INTERVAL '2 hours';
    IF n <> 1 THEN
        RAISE EXCEPTION '33: Lücke vor dem Löschen nicht festgehalten';
    END IF;
    RAISE NOTICE 'OK 33: lieferung_aufraeumen hält Lücken fest, bevor es löscht';
END $$;

\echo
\echo '=== SELBSTTEST 015 BESTANDEN ==='
