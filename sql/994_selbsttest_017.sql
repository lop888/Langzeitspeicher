-- Langzeitspeicher (lzs) – Selbsttest für 017 (Korrekturen aus dem Zufallstest)
--
-- Läuft in 980 nach 996 im Wegwerf-Schema lzs_probe, nachdem dort 017 eingespielt ist.
-- Verweigert sich bei lzs/lzs_test. Erwartet: am Ende "SELBSTTEST 017 BESTANDEN".
-- Jeder Test schlägt mit dem Stand vor 017 fehl (geprüft am 19.12.2026).
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET client_min_messages TO notice;
DO $$ BEGIN
    IF current_schema() IN ('lzs', 'lzs_test') THEN
        RAISE EXCEPTION 'Selbsttest nicht in lzs/lzs_test ausführen';
    END IF;
    IF (SELECT max(version) FROM schema_version) < 17 THEN
        RAISE EXCEPTION '017 ist nicht eingespielt';
    END IF;
END $$;

-- Testdaten, drei Tage zurück (T = volle Stunde), weit weg von den Daten der anderen Selbsttests:
--   _neu     erster Wert überhaupt um T+50 min (5), dann T+58 min (9)
--   _selten  Wert 20 um T-3h+10 min, dann lange nichts, T+50 min (21), T+58 min (23)
DO $$
DECLARE
    T  timestamptz := date_trunc('hour', now()) - INTERVAL '3 days';
    e1 int; e2 int;
BEGIN
    -- Die Stufen gelten erst ab start_neu: im Wegwerf-Schema nach hinten legen (in einem echten
    -- Schema wandert start_neu nie nach vorn)
    UPDATE einstellung SET wert = least(wert::timestamptz, T - INTERVAL '8 hours')::text WHERE name = 'start_neu';
    SELECT e_id INTO e1 FROM register_entitaet('sensor.selbsttest_017_neu', 'W', 'mittel');
    SELECT e_id INTO e2 FROM register_entitaet('sensor.selbsttest_017_selten', 'W', 'mittel');
    PERFORM register_entitaet('sensor.selbsttest_017_luecke', 'W', 'mittel');
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (T + INTERVAL '50 minutes', e1, 5), (T + INTERVAL '58 minutes', e1, 9),
        (T - INTERVAL '3 hours' + INTERVAL '10 minutes', e2, 20),
        (T + INTERVAL '50 minutes', e2, 21), (T + INTERVAL '58 minutes', e2, 23);
END $$;
SELECT (date_trunc('hour', now()) - INTERVAL '3 days') AS t50 \gset
CALL refresh_continuous_aggregate('stufe_15', :'t50'::timestamptz - INTERVAL '6 hours', :'t50'::timestamptz + INTERVAL '2 hours');
CALL refresh_continuous_aggregate('stufe_60', :'t50'::timestamptz - INTERVAL '6 hours', :'t50'::timestamptz + INTERVAL '2 hours');

DO $$
DECLARE
    T  timestamptz := date_trunc('hour', now()) - INTERVAL '3 days';
    S  timestamptz;
    L  timestamptz := date_trunc('hour', now()) - INTERVAL '3 days' + INTERVAL '10 hours';
    e1 int := entitaet_nummer('sensor.selbsttest_017_neu');
    e2 int := entitaet_nummer('sensor.selbsttest_017_selten');
    d  double precision;
    i  double precision;
    n  bigint;
BEGIN
    -- Wie nach dem Aufräumen: die alte Rohzeile ist weg, die Stufen haben sie noch
    DELETE FROM messung WHERE entitaet_id = e2 AND zeit < T;

    -- 50. Zeitmittel 15 min, Fenster beginnt mitten in der Stunde: der Anfangswert darf nicht
    --     aus der laufenden Stunde kommen (das sind die Werte des Fensters selbst)
    PERFORM _zeitmittel_rechnen('15', T + INTERVAL '45 minutes', T + INTERVAL '1 hour');
    SELECT z.integral, z.dauer INTO i, d FROM zeitmittel_15 z WHERE z.entitaet_id = e1 AND z.zeit = T + INTERVAL '45 minutes';
    IF d IS DISTINCT FROM 600 OR i IS DISTINCT FROM 5 * 480 + 9 * 120 THEN
        RAISE EXCEPTION '50: neue Entität – Dauer % s, Integral % statt 600 s und 3480 (Wert vor dem ersten Eintrag mitgezählt?)', d, i;
    END IF;
    SELECT z.integral, z.dauer INTO i, d FROM zeitmittel_15 z WHERE z.entitaet_id = e2 AND z.zeit = T + INTERVAL '45 minutes';
    IF d IS DISTINCT FROM 900 OR i IS DISTINCT FROM 20 * 300 + 21 * 480 + 23 * 120 THEN
        RAISE EXCEPTION '50: lange unveränderte Entität – Dauer % s, Mittel % statt 900 s und 20,93 (späterer Wert schon ab Rasterbeginn?)', d, round((i / d)::numeric, 2);
    END IF;
    RAISE NOTICE 'OK 50: Zeitmittel 15 min – Anfangswert nur aus abgeschlossenen Stunden';

    -- 51. Zeitraum endet mitten in einer festgehaltenen Lücke: genau eine Lückenzeile
    INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
    SELECT gen_random_uuid(), L + g * INTERVAL '1 minute', L + (g + 1) * INTERVAL '1 minute', 0, 0, 0, 0, 'selbsttest_017'
    FROM generate_series(0, 64) g
    UNION ALL
    SELECT gen_random_uuid(), L + g * INTERVAL '1 minute', L + (g + 1) * INTERVAL '1 minute', 0, 0, 0, 0, 'selbsttest_017'
    FROM generate_series(180, 239) g;
    PERFORM _luecken_festschreiben();
    SELECT count(*), count(*) FILTER (WHERE x.status = 'keine_daten') INTO n, d
    FROM werte('sensor.selbsttest_017_luecke', L + INTERVAL '70 minutes', L + INTERVAL '120 minutes', 'roh') x;
    IF n <> 1 OR d <> 1 THEN
        RAISE EXCEPTION '51: % Zeilen (% Lückenzeilen) statt genau einer Lückenzeile', n, d;
    END IF;
    DELETE FROM lieferung WHERE quelle = 'selbsttest_017';
    SELECT count(*) INTO n
    FROM werte('sensor.selbsttest_017_luecke', L + INTERVAL '70 minutes', L + INTERVAL '120 minutes', 'roh') x
    WHERE x.status = 'keine_daten';
    IF n <> 1 THEN
        RAISE EXCEPTION '51: nach dem Löschen des Protokolls % Lückenzeilen statt 1', n;
    END IF;
    RAISE NOTICE 'OK 51: festgehaltene Lücke kommt in den Rohdaten genau einmal';

    -- 52. Ohne Stufe, Beginn vor start_neu: Stundenstufe (dort schließen Altdaten und neue Daten an)
    S := date_trunc('hour', start_neu());
    SELECT count(*), count(*) FILTER (WHERE x.zeit = date_trunc('hour', x.zeit)) INTO n, d
    FROM werte('sensor.selbsttest_017_neu', S - INTERVAL '3 hours', S + INTERVAL '2 hours') x;
    IF n <> 5 OR d <> 5 THEN
        RAISE EXCEPTION '52: ohne Stufe % Zeilen (% zur vollen Stunde) statt 5 Stundenraster', n, d;
    END IF;
    SELECT count(*), count(*) FILTER (WHERE x.zeit = date_trunc('hour', x.zeit)) INTO n, d
    FROM werte('sensor.selbsttest_017_neu', S - INTERVAL '3 hours', S + INTERVAL '2 hours', NULL, 1000) x;
    IF n <> 5 OR d <> 5 THEN
        RAISE EXCEPTION '52: mit max_punkte 1000 % Zeilen (% zur vollen Stunde) statt 5 Stundenraster', n, d;
    END IF;
    RAISE NOTICE 'OK 52: Automatik nimmt vor start_neu die Stundenstufe';
END $$;

\echo
\echo '=== SELBSTTEST 017 BESTANDEN ==='
