-- Langzeitspeicher (lzs) – Selbsttest der Skripte 001–004
--
-- NUR in einem Wegwerf-Schema ausführen (verweigert sich bei "lzs"):
--   psql -d homeassistant -v schema=lzs_probe -f 990_selbsttest.sql
-- Erwartet: am Ende "SELBSTTEST BESTANDEN". Jede Abweichung bricht mit
-- einer Fehlermeldung ab, die sagt, was nicht stimmt.
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SELECT set_config('lzs.selbsttest_schema', :'schema', false) AS selbsttest_schema;
SET client_min_messages TO notice;

DO $$
DECLARE
    T      timestamptz := date_trunc('hour', now()) - INTERVAL '3 hours';
    v_m    int;
    v_z    int;
    n      bigint;
    n2     bigint;
    w      double precision;
BEGIN
    IF current_schema() = 'lzs' THEN
        RAISE EXCEPTION 'Selbsttest nicht im Produktiv-Schema lzs ausführen';
    END IF;

    -- Testdaten -----------------------------------------------------------
    SELECT e_id INTO v_m FROM register_entitaet('sensor.selbsttest_mittel', 'W', 'mittel');
    SELECT e_id INTO v_z FROM register_entitaet('sensor.selbsttest_zaehler', 'kWh', 'letzter');
    UPDATE einstellung SET wert = T::text WHERE name = 'start_neu';

    -- Rohdaten ab T: Mittelwert-Sensor konstant 10, Zähler = Minuten seit T
    INSERT INTO messung (zeit, entitaet_id, wert_num)
    SELECT g, v_m, 10 FROM generate_series(T, now(), INTERVAL '1 minute') g;
    INSERT INTO messung (zeit, entitaet_id, wert_num)
    SELECT g, v_z, extract(epoch FROM g - T) / 60 FROM generate_series(T, now(), INTERVAL '1 minute') g;
    -- markierter Ausfall
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (T + INTERVAL '30 minutes 30 seconds', v_m, NULL);

    -- Archiv: drei Stunden vor T
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
    SELECT T - h * INTERVAL '1 hour', v_m, 20, 1, 20, 'selbsttest' FROM generate_series(1, 3) h;
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
    SELECT T - h * INTERVAL '1 hour', v_z, -h, 1, -h, 'selbsttest' FROM generate_series(1, 3) h;
    RAISE NOTICE 'Testdaten angelegt, start_neu = %', T;
END $$;

-- Stufen aktualisieren (CALL geht nicht innerhalb von DO)
SELECT (date_trunc('hour', now()) - INTERVAL '3 hours') AS t \gset
CALL refresh_continuous_aggregate('stufe_15', :'t'::timestamptz, now());
CALL refresh_continuous_aggregate('stufe_60', :'t'::timestamptz, now());

DO $$
DECLARE
    T     timestamptz := date_trunc('hour', now()) - INTERVAL '3 hours';
    v_m   int := entitaet_nummer('sensor.selbsttest_mittel');
    v_z   int := entitaet_nummer('sensor.selbsttest_zaehler');
    n     bigint;
    n2    bigint;
    w     double precision;
BEGIN
    -- 1. Ausfall zählt nicht im Mittel
    SELECT anzahl INTO n FROM stufe_15 WHERE entitaet_id = v_m AND zeit = T + INTERVAL '30 minutes';
    IF n IS DISTINCT FROM 15 THEN
        RAISE EXCEPTION '1: stufe_15 anzahl % statt 15 (Ausfall mitgezählt?)', n;
    END IF;
    RAISE NOTICE 'OK 1: Ausfall nicht mitgezählt (anzahl 15)';

    -- 2. Stundenwerte: Archiv vor T, Stufe ab T, keine Doppelung
    SELECT count(*), count(DISTINCT zeit) INTO n, n2
    FROM werte('sensor.selbsttest_mittel', T - INTERVAL '3 hours', now(), '60');
    IF n <> n2 THEN
        RAISE EXCEPTION '2: doppelte Stunden in werte() (% Zeilen, % verschieden)', n, n2;
    END IF;
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_mittel', T - INTERVAL '3 hours', now(), '60')
    WHERE zeit < T AND wert = 20;
    IF n <> 3 THEN
        RAISE EXCEPTION '2: % Archivstunden statt 3', n;
    END IF;
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_mittel', T - INTERVAL '3 hours', now(), '60')
    WHERE zeit >= T AND abs(wert - 10) < 1e-9;
    IF n < 3 THEN
        RAISE EXCEPTION '2: nur % Stufenstunden ab start_neu (mind. 3 erwartet)', n;
    END IF;
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_mittel', T - INTERVAL '3 hours', now(), '60')
    WHERE NOT (abs(wert - 10) < 1e-9 OR wert = 20);
    IF n <> 0 THEN
        RAISE EXCEPTION '2: % Stunden mit falschem Mittelwert', n;
    END IF;
    RAISE NOTICE 'OK 2: Grenze Archiv/Stufe ohne Lücke und ohne Doppelung';

    -- 3. Zähler: letzter Wert, nicht Mittel
    SELECT wert INTO w FROM werte('sensor.selbsttest_zaehler', T - INTERVAL '3 hours', now(), '60') WHERE zeit = T;
    IF w IS DISTINCT FROM 59 THEN
        RAISE EXCEPTION '3: Zähler in Stunde T = % statt 59 (gemittelt?)', w;
    END IF;
    SELECT wert INTO w FROM werte('sensor.selbsttest_zaehler', T - INTERVAL '3 hours', now(), '60')
    WHERE zeit = T - INTERVAL '1 hour';
    IF w IS DISTINCT FROM -1 THEN
        RAISE EXCEPTION '3: Zähler aus Archiv = % statt -1', w;
    END IF;
    RAISE NOTICE 'OK 3: Zähler behalten den letzten Wert, auch aus dem Archiv';

    -- 4. Rohdaten zeigen den Ausfall als Lücke
    SELECT count(*) INTO n FROM werte('sensor.selbsttest_mittel', T + INTERVAL '30 minutes', T + INTERVAL '31 minutes', 'roh')
    WHERE wert IS NULL AND text_wert IS NULL;
    IF n <> 1 THEN
        RAISE EXCEPTION '4: Ausfall in Rohdaten % mal statt 1', n;
    END IF;
    RAISE NOTICE 'OK 4: Ausfall bleibt in den Rohdaten sichtbar';

    -- 5. Automatische Stufenwahl funktioniert ohne Fehler
    PERFORM * FROM werte('sensor.selbsttest_mittel', now() - INTERVAL '1 day', now());
    PERFORM * FROM werte('sensor.selbsttest_mittel', now() - INTERVAL '20 days', now());
    PERFORM * FROM werte('sensor.selbsttest_mittel', now() - INTERVAL '1 year', now());
    PERFORM * FROM werte('sensor.selbsttest_mittel', now() - INTERVAL '5 years', now());
    PERFORM * FROM werte('sensor.gibt_es_nicht', now() - INTERVAL '1 day', now());
    RAISE NOTICE 'OK 5: Stufenwahl roh/15/60/tag und unbekannte Entität';

    -- 6. Kompatibilitäts-View
    SELECT count(*) INTO n FROM ltss_kompat WHERE entity_id = 'sensor.selbsttest_mittel' AND time < T;
    IF n <> 3 THEN
        RAISE EXCEPTION '6: ltss_kompat zeigt % Archivstunden statt 3', n;
    END IF;
    SELECT count(*) INTO n FROM ltss_kompat WHERE entity_id = 'sensor.selbsttest_mittel' AND time >= T;
    IF n < 180 THEN
        RAISE EXCEPTION '6: ltss_kompat zeigt nur % Rohzeilen', n;
    END IF;
    RAISE NOTICE 'OK 6: ltss_kompat liefert Archiv und Rohdaten';
END $$;

-- 7. Rechte des Writers (genau die Schritte einer Lieferung)
DO $$
DECLARE
    v_writer text := current_schema() || '_writer';
    n bigint;
BEGIN
    EXECUTE format('SET LOCAL ROLE %I', v_writer);
    INSERT INTO lieferung (id, zeilen_soll, summe_soll) VALUES (gen_random_uuid(), 1, 42);
    CREATE TEMP TABLE IF NOT EXISTS lzs_eingang (LIKE messung INCLUDING DEFAULTS) ON COMMIT DELETE ROWS;
    INSERT INTO lzs_eingang VALUES (now(), entitaet_nummer('sensor.selbsttest_mittel'), 42, NULL, NULL);
    INSERT INTO messung SELECT * FROM lzs_eingang;
    INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text)
    SELECT entitaet_id, zeit, wert_num, wert_text FROM lzs_eingang
    ON CONFLICT (entitaet_id) DO UPDATE SET zeit = EXCLUDED.zeit, wert_num = EXCLUDED.wert_num
    WHERE letzter_wert.zeit <= EXCLUDED.zeit;
    PERFORM register_entitaet('sensor.selbsttest_neu', 'W', 'mittel');
    PERFORM register_attribut(decode('00', 'hex'), '{"a":1}'::jsonb);
    PERFORM setze_art(ARRAY['sensor.selbsttest_neu'], 'letzter');
    PERFORM * FROM system_zustand;
    PERFORM * FROM lieferung_24h;
    PERFORM * FROM groessen();
    BEGIN
        DROP TABLE messung;
        RAISE EXCEPTION '7: Writer durfte messung löschen';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    BEGIN
        DELETE FROM messung;
        RAISE EXCEPTION '7: Writer durfte Messungen löschen';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    RAISE NOTICE 'OK 7: Writer kann liefern, aber nichts löschen';
END $$;

-- 8. Rechte des Readers
DO $$
DECLARE
    v_reader text := current_schema() || '_reader';
BEGIN
    EXECUTE format('SET LOCAL ROLE %I', v_reader);
    PERFORM * FROM werte('sensor.selbsttest_mittel', now() - INTERVAL '1 day', now());
    PERFORM * FROM aktuell;
    PERFORM * FROM ltss_kompat LIMIT 1;
    PERFORM * FROM system_zustand;
    PERFORM * FROM groessen();
    BEGIN
        PERFORM * FROM messung LIMIT 1;
        RAISE EXCEPTION '8: Reader darf direkt auf messung';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    BEGIN
        PERFORM register_entitaet('sensor.x', NULL, NULL);
        RAISE EXCEPTION '8: Reader darf ins Register schreiben';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    RAISE NOTICE 'OK 8: Reader kann nur abfragen';
END $$;

-- 9. Kompression aller Tabellen nach Entität segmentiert
DO $$
DECLARE
    n bigint;
BEGIN
    SELECT count(*) INTO n
    FROM timescaledb_information.hypertable_compression_settings s
    WHERE (s.hypertable::text IN ('messung', 'archiv_stunde')
           OR s.hypertable IN (
               SELECT format('%I.%I', materialization_hypertable_schema, materialization_hypertable_name)::regclass
               FROM timescaledb_information.continuous_aggregates WHERE view_schema = current_schema()))
      AND s.segmentby IS DISTINCT FROM 'entitaet_id';
    IF n <> 0 THEN
        RAISE EXCEPTION '9: % Tabellen ohne segmentby entitaet_id', n;
    END IF;
    RAISE NOTICE 'OK 9: Kompression überall nach Entität segmentiert';
END $$;

-- 10. Ab Schema 5: ausfall_seit vorhanden und für Writer schreibbar
DO $$
DECLARE
    v_writer text := current_schema() || '_writer';
    v_id int := entitaet_nummer('sensor.selbsttest_mittel');
    w timestamptz;
BEGIN
    IF (SELECT max(version) FROM schema_version) < 5 THEN
        RAISE NOTICE 'OK 10: übersprungen (005 nicht eingespielt)';
        RETURN;
    END IF;
    EXECUTE format('SET LOCAL ROLE %I', v_writer);
    UPDATE letzter_wert SET ausfall_seit = now() WHERE entitaet_id = v_id;
    SELECT ausfall_seit INTO w FROM letzter_wert WHERE entitaet_id = v_id;
    IF w IS NULL THEN
        RAISE EXCEPTION '10: ausfall_seit nicht gesetzt';
    END IF;
    UPDATE letzter_wert SET ausfall_seit = NULL WHERE entitaet_id = v_id;
    RESET ROLE;
    PERFORM ausfall_seit FROM aktuell LIMIT 1;
    RAISE NOTICE 'OK 10: ausfall_seit vorhanden, Writer darf es pflegen, View aktuell zeigt es';
END $$;

-- 11.–15. Ab Schema 6
DO $$
DECLARE
    n bigint;
    v text;
    v_writer text := current_schema() || '_writer';
BEGIN
    IF (SELECT max(version) FROM schema_version) < 6 THEN
        RAISE NOTICE 'OK 11–15: übersprungen (006 nicht eingespielt)';
        RETURN;
    END IF;

    -- 11. Keine starre Löschung mehr, eigener Aufräum-Job, Fenster knapp unter Haltedauer
    SELECT count(*) INTO n FROM timescaledb_information.jobs
    WHERE proc_name = 'policy_retention'
      AND (hypertable_name = 'messung' AND hypertable_schema = current_schema()
           OR (hypertable_schema, hypertable_name) = (
               SELECT materialization_hypertable_schema, materialization_hypertable_name
               FROM timescaledb_information.continuous_aggregates
               WHERE view_schema = current_schema() AND view_name = 'stufe_15'));
    IF n <> 0 THEN
        RAISE EXCEPTION '11: noch % starre Lösch-Richtlinien', n;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_name = 'lzs_aufraeumen' AND proc_schema = current_schema()) THEN
        RAISE EXCEPTION '11: Job lzs_aufraeumen fehlt';
    END IF;
    SELECT max(j.config->>'start_offset') INTO v
    FROM system_zustand z
    JOIN timescaledb_information.jobs j ON j.job_id = z.job_id
    WHERE j.proc_name = 'policy_refresh_continuous_aggregate'
      AND (j.hypertable_name = 'stufe_15'
           OR format('%I.%I', j.hypertable_schema, j.hypertable_name)::regclass = _stufe_tabelle('stufe_15'));
    IF v IS NULL OR v::interval < INTERVAL '9 days' THEN
        RAISE EXCEPTION '11: Fenster stufe_15 nur %', v;
    END IF;
    CALL lzs_aufraeumen(0, NULL);
    SELECT count(*) INTO n FROM messung WHERE entitaet_id = entitaet_nummer('sensor.selbsttest_mittel');
    IF n = 0 THEN
        RAISE EXCEPTION '11: lzs_aufraeumen hat frische Rohdaten gelöscht';
    END IF;
    RAISE NOTICE 'OK 11: Löschen nach Verdichtung, Fenster stufe_15 = %', v;

    -- 12. Tagesgrenze Sommerzeit, unabhängig von der Sitzungszeitzone
    SET LOCAL TimeZone = 'UTC';
    IF tag_ende('2026-03-29 00:00:00+01') <> '2026-03-30 00:00:00+02'
       OR tag_ende('2026-03-29 00:00:00+01') - '2026-03-29 00:00:00+01'::timestamptz <> INTERVAL '23 hours' THEN
        RAISE EXCEPTION '12: Sommerzeit-Umstellung falsch: %', tag_ende('2026-03-29 00:00:00+01');
    END IF;
    IF tag_ende('2026-10-25 00:00:00+02') - '2026-10-25 00:00:00+02'::timestamptz <> INTERVAL '25 hours' THEN
        RAISE EXCEPTION '12: Winterzeit-Umstellung falsch: %', tag_ende('2026-10-25 00:00:00+02');
    END IF;
    IF tag_ende('2026-11-24 00:00:00+01') - '2026-11-24 00:00:00+01'::timestamptz <> INTERVAL '24 hours' THEN
        RAISE EXCEPTION '12: normaler Tag falsch';
    END IF;
    RESET TimeZone;
    RAISE NOTICE 'OK 12: Tagesgrenzen 23/24/25 Stunden korrekt, auch mit Sitzungszeitzone UTC';

    -- 13. SECURITY DEFINER: fester Suchpfad mit pg_temp am Ende
    SELECT count(*) INTO n FROM pg_proc p
    WHERE p.pronamespace = current_schema()::regnamespace AND p.prosecdef
      AND NOT EXISTS (SELECT 1 FROM unnest(p.proconfig) c WHERE c LIKE 'search_path=%pg_temp');
    IF n <> 0 THEN
        RAISE EXCEPTION '13: % SECURITY-DEFINER-Funktionen ohne pg_temp im Suchpfad', n;
    END IF;
    RAISE NOTICE 'OK 13: alle SECURITY-DEFINER-Funktionen gehärtet';

    -- 14. Unbekannte Stufe ist ein Fehler
    BEGIN
        PERFORM * FROM werte('sensor.selbsttest_mittel', now() - INTERVAL '1 day', now(), 'woche');
        RAISE EXCEPTION '14: unbekannte Stufe wurde akzeptiert';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM NOT LIKE 'Unbekannte Stufe%' THEN
            RAISE;
        END IF;
    END;
    RAISE NOTICE 'OK 14: unbekannte Stufe wird abgelehnt';

    -- 15. Diagnose: nur eigene Jobs, Rückstand lesbar für den Writer
    SELECT count(*) INTO n FROM system_zustand
    WHERE proc_name = 'lieferung_aufraeumen'
      AND job_id NOT IN (SELECT job_id FROM timescaledb_information.jobs WHERE proc_schema = current_schema());
    IF n <> 0 THEN
        RAISE EXCEPTION '15: system_zustand zeigt fremde Jobs';
    END IF;
    SELECT count(*) INTO n FROM system_zustand WHERE proc_name = 'policy_refresh_continuous_aggregate';
    IF n <> 3 THEN
        RAISE EXCEPTION '15: system_zustand zeigt % statt 3 Verdichtungs-Jobs', n;
    END IF;
    -- unabhängig vom Suchpfad des Abfragenden
    PERFORM set_config('search_path', 'public', true);
    EXECUTE format('SELECT count(*) FROM %I.system_zustand WHERE proc_name = %L', current_setting('lzs.selbsttest_schema', true), 'policy_refresh_continuous_aggregate') INTO n;
    PERFORM set_config('search_path', current_setting('lzs.selbsttest_schema', true) || ', public', true);
    IF n <> 3 THEN
        RAISE EXCEPTION '15: system_zustand zeigt % statt 3 Verdichtungs-Jobs', n;
    END IF;
    SELECT count(*) INTO n FROM system_zustand
    WHERE job_id IN (SELECT job_id FROM timescaledb_information.jobs
                     WHERE hypertable_schema NOT IN (current_schema(), '_timescaledb_internal')
                       AND proc_schema <> current_schema());
    IF n <> 0 THEN
        RAISE EXCEPTION '15: system_zustand zeigt % Jobs anderer Schemas', n;
    END IF;
    EXECUTE format('SET LOCAL ROLE %I', v_writer);
    SELECT count(*) INTO n FROM verdichtung_rueckstand WHERE verdichtet_bis IS NOT NULL;
    RESET ROLE;
    IF n < 2 THEN
        RAISE EXCEPTION '15: verdichtung_rueckstand liefert nur % Stufen', n;
    END IF;
    RAISE NOTICE 'OK 15: Diagnose zeigt die 3 Verdichtungs-Jobs und nur eigene Jobs, Rückstand für Writer lesbar';
END $$;

-- 16. Lücke in der Verdichtung unterhalb des Wasserstands (Audit Runde 3):
--     alte Rohdaten, die stufe_15 nie erfasst hat, dürfen nicht gelöscht werden.
DO $$
DECLARE
    v_m   int := entitaet_nummer('sensor.selbsttest_mittel');
    v_tag timestamptz := date_trunc('day', now() - INTERVAL '20 days', 'UTC');
    n     bigint;
BEGIN
    IF (SELECT max(version) FROM schema_version) < 6 THEN
        RETURN;
    END IF;
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (v_tag + INTERVAL '12 hours', v_m, 1),
        (v_tag + INTERVAL '12 hours 5 minutes', v_m, 2),
        (v_tag + INTERVAL '12 hours 20 minutes', v_m, 3);
    BEGIN
        CALL lzs_aufraeumen(0, NULL);
        RAISE EXCEPTION '16: lzs_aufraeumen hat die Lücke nicht erkannt';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM NOT LIKE '%unvollständig verdichtet%' THEN
            RAISE;
        END IF;
    END;
    SELECT count(*) INTO n FROM messung WHERE zeit >= v_tag AND zeit < v_tag + INTERVAL '1 day';
    IF n <> 3 THEN
        RAISE EXCEPTION '16: unverdichtete Rohdaten gelöscht (% statt 3)', n;
    END IF;
END $$;

SELECT date_trunc('day', now() - INTERVAL '20 days', 'UTC') AS luecke \gset
CALL refresh_continuous_aggregate('stufe_15', :'luecke'::timestamptz, :'luecke'::timestamptz + INTERVAL '1 day');

DO $$
DECLARE
    v_tag timestamptz := date_trunc('day', now() - INTERVAL '20 days', 'UTC');
    n     bigint;
BEGIN
    IF (SELECT max(version) FROM schema_version) < 6 THEN
        RAISE NOTICE 'OK 16: übersprungen (006 nicht eingespielt)';
        RETURN;
    END IF;
    SELECT count(*) INTO n FROM stufe_15 WHERE zeit >= v_tag AND zeit < v_tag + INTERVAL '1 day';
    IF n <> 2 THEN
        RAISE EXCEPTION '16: stufe_15 nach Nachrechnen % statt 2 Raster', n;
    END IF;
    -- ab 009 löscht das Aufräumen erst, wenn die Zeitmittel berechnet sind: Stand setzen
    -- wie der Job (Test 19 prüft, dass das allein nichts Junges löschen lässt)
    IF (SELECT max(version) FROM schema_version) >= 9 THEN
        INSERT INTO einstellung (name, wert)
        SELECT 'zm_' || s, now()::text FROM unnest(ARRAY['15', '60', 'tag']) s
        ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
    END IF;
    CALL lzs_aufraeumen(0, NULL);
    SELECT count(*) INTO n FROM messung WHERE zeit >= v_tag AND zeit < v_tag + INTERVAL '1 day';
    IF n <> 0 THEN
        RAISE EXCEPTION '16: nach Nachrechnen nicht gelöscht (% Zeilen)', n;
    END IF;
    SELECT count(*) INTO n FROM messung WHERE entitaet_id = entitaet_nummer('sensor.selbsttest_mittel')
                                          AND zeit > now() - INTERVAL '1 day';
    IF n = 0 THEN
        RAISE EXCEPTION '16: frische Rohdaten mitgelöscht';
    END IF;
    RAISE NOTICE 'OK 16: Lücke unter dem Wasserstand erkannt, nichts gelöscht; nach Nachrechnen gelöscht';
END $$;

-- 17. Ausgleich zwischen Entitäten (Audit Runde 4): Raster bei A fehlt, gleich
--     großes Raster bei B zu viel – Tagessummen gleich, trotzdem nicht löschen.
DO $$
DECLARE
    v_tag timestamptz := date_trunc('day', now() - INTERVAL '25 days', 'UTC');
BEGIN
    IF (SELECT max(version) FROM schema_version) < 6 THEN
        RETURN;
    END IF;
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (v_tag + INTERVAL '12 hours', entitaet_nummer('sensor.selbsttest_mittel'), 1),
        (v_tag + INTERVAL '12 hours 5 minutes', entitaet_nummer('sensor.selbsttest_mittel'), 2);
END $$;

SELECT date_trunc('day', now() - INTERVAL '25 days', 'UTC') AS ausgleich \gset
CALL refresh_continuous_aggregate('stufe_15', :'ausgleich'::timestamptz, :'ausgleich'::timestamptz + INTERVAL '1 day');

DO $$
DECLARE
    v_tag timestamptz := date_trunc('day', now() - INTERVAL '25 days', 'UTC');
    v_m   int := entitaet_nummer('sensor.selbsttest_mittel');
    v_z   int := entitaet_nummer('sensor.selbsttest_zaehler');
    n     bigint;
BEGIN
    IF (SELECT max(version) FROM schema_version) < 6 THEN
        RAISE NOTICE 'OK 17: übersprungen (006 nicht eingespielt)';
        RETURN;
    END IF;
    -- stufe_15 kennt A; die Rohdaten tauschen A gegen B mit gleicher Anzahl und Zeit
    DELETE FROM messung WHERE entitaet_id = v_m AND zeit >= v_tag AND zeit < v_tag + INTERVAL '1 day';
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (v_tag + INTERVAL '12 hours', v_z, 1),
        (v_tag + INTERVAL '12 hours 5 minutes', v_z, 2);
    BEGIN
        CALL lzs_aufraeumen(0, NULL);
        RAISE EXCEPTION '17: Ausgleich zwischen Entitäten nicht erkannt';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM NOT LIKE '%abweichende Raster%' THEN
            RAISE;
        END IF;
    END;
    SELECT count(*) INTO n FROM messung WHERE zeit >= v_tag AND zeit < v_tag + INTERVAL '1 day';
    IF n <> 2 THEN
        RAISE EXCEPTION '17: Rohdaten trotz Abweichung gelöscht (% statt 2)', n;
    END IF;
    -- aufräumen, damit der Test wiederholbar bleibt
    DELETE FROM messung WHERE zeit >= v_tag AND zeit < v_tag + INTERVAL '1 day';
    RAISE NOTICE 'OK 17: Ausgleich zwischen Entitäten erkannt, nichts gelöscht';
END $$;

-- 18. Zeitmittel (009): Stunde T des Mittelwert-Sensors ist konstant 10 mit 30 s
--     Ausfall -> Dauer 3570 s, Mittel 10; der Zähler (0..59, je 60 s) mittelt 29,5.
DO $$
DECLARE
    T     timestamptz := date_trunc('hour', now()) - INTERVAL '3 hours';
    v_m   int := entitaet_nummer('sensor.selbsttest_mittel');
    v_z   int := entitaet_nummer('sensor.selbsttest_zaehler');
    r     record;
    w     double precision;
BEGIN
    IF (SELECT max(version) FROM schema_version) < 9 THEN
        RAISE NOTICE 'OK 18: übersprungen (009 nicht eingespielt)';
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_name = 'lzs_zeitmittel' AND proc_schema = current_schema()) THEN
        RAISE EXCEPTION '18: Job lzs_zeitmittel fehlt';
    END IF;
    PERFORM _zeitmittel_rechnen('60', T, T + INTERVAL '1 hour');
    PERFORM _zeitmittel_rechnen('15', T, T + INTERVAL '1 hour');
    SELECT integral, dauer INTO r FROM zeitmittel_60 WHERE entitaet_id = v_m AND zeit = T;
    IF r.dauer IS DISTINCT FROM 3570::double precision OR abs(r.integral / r.dauer - 10) > 1e-9 THEN
        RAISE EXCEPTION '18: Zeitmittel Mittelwert-Sensor falsch (integral %, dauer %)', r.integral, r.dauer;
    END IF;
    SELECT integral, dauer INTO r FROM zeitmittel_60 WHERE entitaet_id = v_z AND zeit = T;
    IF r.dauer IS DISTINCT FROM 3600::double precision OR abs(r.integral / r.dauer - 29.5) > 1e-9 THEN
        RAISE EXCEPTION '18: Zeitmittel Zähler falsch (integral %, dauer %)', r.integral, r.dauer;
    END IF;
    SELECT sum(dauer) INTO w FROM zeitmittel_15 WHERE entitaet_id = v_m AND zeit >= T AND zeit < T + INTERVAL '1 hour';
    IF w IS DISTINCT FROM 3570::double precision THEN
        RAISE EXCEPTION '18: Zeitmittel 15 min, Dauer % statt 3570', w;
    END IF;
    SELECT wert INTO w FROM werte('sensor.selbsttest_mittel', T, T + INTERVAL '1 hour', '60') WHERE zeit = T;
    IF abs(w - 10) > 1e-9 THEN
        RAISE EXCEPTION '18: werte() liefert % statt Zeitmittel 10', w;
    END IF;
    IF (SELECT count(*) FROM verdichtung_rueckstand WHERE stufe LIKE 'zeitmittel%') <> 3 THEN
        RAISE EXCEPTION '18: verdichtung_rueckstand ohne die drei Zeitmittel-Zeilen';
    END IF;
    RAISE NOTICE 'OK 18: Zeitmittel (Ausfall zählt nicht, Zähler 29,5, werte() zeitgewichtet)';
END $$;

-- 19. Junge Rohdaten bleiben (Fehler 009, gefunden 29.11.2026): Ist kein Tag älter als
--     10 Tage, liefert die Verdichtungsprüfung NULL; least(NULL, Zeitmittel − 1 Tag)
--     ergab das Zeitmittel, und der Job löschte bis vorgestern.
DO $$
DECLARE
    v_m   int := entitaet_nummer('sensor.selbsttest_mittel');
    v_alt timestamptz := now() - INTERVAL '5 days';
    v_zm  text[];
    n     bigint;
BEGIN
    IF (SELECT max(version) FROM schema_version) < 10 THEN
        RAISE NOTICE 'OK 19: übersprungen (010 nicht eingespielt)';
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM messung WHERE zeit < now() - INTERVAL '10 days') THEN
        RAISE EXCEPTION '19: Voraussetzung verletzt – es gibt noch Rohdaten älter als 10 Tage';
    END IF;
    SELECT array_agg(name || '=' || wert ORDER BY name) INTO v_zm
    FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag');
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (v_alt, v_m, 42);
    INSERT INTO einstellung (name, wert)
    SELECT 'zm_' || s, now()::text FROM unnest(ARRAY['15', '60', 'tag']) s
    ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
    CALL lzs_aufraeumen(0, NULL);
    SELECT count(*) INTO n FROM messung WHERE entitaet_id = v_m AND zeit = v_alt;
    IF n <> 1 THEN
        RAISE EXCEPTION '19: Rohdaten von vor 5 Tagen gelöscht – die 10-Tage-Grenze greift nicht';
    END IF;
    -- aufräumen, damit der Test wiederholbar bleibt
    DELETE FROM messung WHERE entitaet_id = v_m AND zeit = v_alt;
    RAISE NOTICE 'OK 19: junge Rohdaten bleiben, auch wenn die Zeitmittel aktuell sind (vorher: %)', v_zm;
END $$;

\echo
\echo '=== SELBSTTEST BESTANDEN ==='
