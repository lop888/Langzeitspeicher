-- Langzeitspeicher (lzs) – Selbsttest für 018 (Ausfall-Markierungen, Tag von start_neu, Gleichstand)
--
-- Läuft in 980 nach 994 im Wegwerf-Schema lzs_probe, nachdem dort 018 eingespielt ist.
-- Verweigert sich bei lzs/lzs_test. Erwartet: am Ende "SELBSTTEST 018 BESTANDEN".
-- Jeder Test schlägt mit dem Stand vor 018 fehl (geprüft am 19.12.2026).
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET client_min_messages TO notice;
DO $$ BEGIN
    IF current_schema() IN ('lzs', 'lzs_test') THEN
        RAISE EXCEPTION 'Selbsttest nicht in lzs/lzs_test ausführen';
    END IF;
    IF (SELECT max(version) FROM schema_version) < 18 THEN
        RAISE EXCEPTION '018 ist nicht eingespielt';
    END IF;
END $$;

-- Testdaten, 36 Stunden zurück (T = volle Stunde):
--   _marke   500 um T-5h+5 min, 480 um T-4h+10 min, Markierung um T-4h+20 min (dieselbe Stunde wie ein
--            gültiger Wert), Rückkehr mit 100 um T-1h+7 min
--   _offen   7 um T-5h, Markierung um T-4h+30 min, weitere Markierung um T-2h, noch nicht zurück
--   _gl_a/_gl_b  zwei verschiedene Zahlen (5 und 9) in derselben Mikrosekunde um T+3h+10 min, in beiden
--            Reihenfolgen eingefügt; nächster Wert (2) um T+3h+50 min
-- Der Tag von start_neu: start_neu liegt im Wegwerf-Schema danach um 10:00 Uhr (Berlin), zwei Tage
-- vor dem Tag von T (alle Testdaten oben liegen damit nach start_neu)
--   _tag     Altdaten-Stunden 08 und 09 Uhr mit Mittel 10, neuer Wert 100 ab 10:10 Uhr
--   _stand   Altdaten-Stunde 09 Uhr mit Stand 49, nichts Neues
-- Zwei Texte in derselben Mikrosekunde (_tx_a, _tx_b): drei Tage vor den ältesten Rohdaten, damit der
-- Wächter genau diesen einen Tag prüft (er beginnt immer beim ältesten Tag). Hier kommt zuerst nur ein
-- Text je Entität (heat bzw. idle); die Stufe wird damit gerechnet. Der zweite folgt weiter unten.
DO $$
DECLARE
    v_t  timestamptz := date_trunc('hour', now()) - INTERVAL '36 hours';
    v_s  timestamptz;
    v_d  timestamptz;
    e_m  int; e_o int; e_a int; e_b int; e_g int; e_h int; e_x int; e_y int;
BEGIN
    -- start_neu von Hand setzen (im Wegwerf-Schema erlaubt; in einem echten Schema wandert start_neu
    -- nie nach vorn und wird nicht von Hand gesetzt)
    v_s := ((date_trunc('day', v_t AT TIME ZONE 'Europe/Berlin') - INTERVAL '2 days' + INTERVAL '10 hours')
            AT TIME ZONE 'Europe/Berlin');
    UPDATE einstellung SET wert = v_s::text WHERE name = 'start_neu';
    IF start_neu() IS DISTINCT FROM v_s THEN
        RAISE EXCEPTION 'Testaufbau: start_neu ließ sich nicht setzen (% statt %)', start_neu(), v_s;
    END IF;
    v_d := date_trunc('day', least(coalesce((SELECT min(m.zeit) FROM messung m), v_s), v_s), 'UTC') - INTERVAL '3 days';

    SELECT e_id INTO e_m FROM register_entitaet('sensor.selbsttest_018_marke', 'W', 'mittel');
    SELECT e_id INTO e_o FROM register_entitaet('sensor.selbsttest_018_offen', 'W', 'mittel');
    SELECT e_id INTO e_a FROM register_entitaet('sensor.selbsttest_018_gl_a', 'W', 'mittel');
    SELECT e_id INTO e_b FROM register_entitaet('sensor.selbsttest_018_gl_b', 'W', 'mittel');
    SELECT e_id INTO e_g FROM register_entitaet('sensor.selbsttest_018_tag', 'W', 'mittel');
    SELECT e_id INTO e_h FROM register_entitaet('sensor.selbsttest_018_stand', 'kWh', 'letzter');
    SELECT e_id INTO e_x FROM register_entitaet('sensor.selbsttest_018_tx_a', NULL, 'letzter');
    SELECT e_id INTO e_y FROM register_entitaet('sensor.selbsttest_018_tx_b', NULL, 'letzter');

    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (v_t - INTERVAL '5 hours' + INTERVAL '5 minutes', e_m, 500),
        (v_t - INTERVAL '4 hours' + INTERVAL '10 minutes', e_m, 480),
        (v_t - INTERVAL '4 hours' + INTERVAL '20 minutes', e_m, NULL),
        (v_t - INTERVAL '1 hour' + INTERVAL '7 minutes', e_m, 100),
        (v_t - INTERVAL '5 hours', e_o, 7),
        (v_t - INTERVAL '4 hours' + INTERVAL '30 minutes', e_o, NULL),
        (v_t - INTERVAL '2 hours', e_o, NULL),
        (v_t + INTERVAL '3 hours 10 minutes', e_a, 5), (v_t + INTERVAL '3 hours 10 minutes', e_a, 9),
        (v_t + INTERVAL '3 hours 10 minutes', e_b, 9), (v_t + INTERVAL '3 hours 10 minutes', e_b, 5),
        (v_t + INTERVAL '3 hours 50 minutes', e_a, 2), (v_t + INTERVAL '3 hours 50 minutes', e_b, 2),
        (v_s + INTERVAL '10 minutes', e_g, 100), (v_s + INTERVAL '6 hours', e_g, 100);
    INSERT INTO messung (zeit, entitaet_id, wert_text) VALUES
        (v_d + INTERVAL '6 hours 50 minutes', e_x, 'heat'), (v_d + INTERVAL '6 hours 50 minutes', e_y, 'idle');
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, letzter_text, quelle) VALUES
        (v_s - INTERVAL '2 hours', e_g, 40, 4, 12, NULL, 'selbsttest_018'),
        (v_s - INTERVAL '1 hour',  e_g, 40, 4, 12, NULL, 'selbsttest_018'),
        (v_s - INTERVAL '1 hour',  e_h, 49, 1, 49, NULL, 'selbsttest_018');
END $$;
SELECT (date_trunc('hour', now()) - INTERVAL '36 hours') AS t60,
       start_neu() AS s60,
       time_bucket(INTERVAL '1 day', start_neu(), 'Europe/Berlin') AS b60,
       date_trunc('day', (SELECT min(m.zeit) FROM messung m), 'UTC') AS d60 \gset
CALL refresh_continuous_aggregate('stufe_15', :'t60'::timestamptz - INTERVAL '6 hours', :'t60'::timestamptz + INTERVAL '5 hours');
CALL refresh_continuous_aggregate('stufe_60', :'t60'::timestamptz - INTERVAL '6 hours', :'t60'::timestamptz + INTERVAL '5 hours');
CALL refresh_continuous_aggregate('stufe_15', :'b60'::timestamptz, :'b60'::timestamptz + INTERVAL '2 days');
CALL refresh_continuous_aggregate('stufe_60', :'b60'::timestamptz, :'b60'::timestamptz + INTERVAL '2 days');
CALL refresh_continuous_aggregate('stufe_tag', :'b60'::timestamptz, :'b60'::timestamptz + INTERVAL '2 days');
CALL refresh_continuous_aggregate('stufe_15', :'d60'::timestamptz, :'d60'::timestamptz + INTERVAL '1 day');

DO $$
DECLARE
    v_t   timestamptz := date_trunc('hour', now()) - INTERVAL '36 hours';
    v_s   timestamptz := start_neu();
    v_b   timestamptz := time_bucket(INTERVAL '1 day', start_neu(), 'Europe/Berlin');
    v_d   timestamptz := date_trunc('day', (SELECT min(m.zeit) FROM messung m), 'UTC');
    e_m   int := entitaet_nummer('sensor.selbsttest_018_marke');
    e_o   int := entitaet_nummer('sensor.selbsttest_018_offen');
    e_a   int := entitaet_nummer('sensor.selbsttest_018_gl_a');
    e_b   int := entitaet_nummer('sensor.selbsttest_018_gl_b');
    e_x   int := entitaet_nummer('sensor.selbsttest_018_tx_a');
    e_y   int := entitaet_nummer('sensor.selbsttest_018_tx_b');
    n     bigint;
    n2    bigint;
    s1    text;
    s2    text;
    v_int double precision;
    v_dau double precision;
    v_w   double precision;
    v_z   timestamptz;
    v_z2  timestamptz;
BEGIN
    -- 60. Festhalten wie in lzs_aufraeumen vor dem Löschen, dann die Rohzeilen vor der Rückkehr löschen
    IF (SELECT position('_marken_festschreiben(v_bis)' IN p.prosrc) FROM pg_proc p
        WHERE p.proname = 'lzs_aufraeumen' AND p.pronamespace = current_schema()::regnamespace) = 0 THEN
        RAISE EXCEPTION '60: lzs_aufraeumen ruft _marken_festschreiben nicht auf';
    END IF;
    PERFORM _marken_festschreiben(v_t);
    SELECT count(*), min(m.beginn), min(m.ende) INTO n, v_z, v_z2 FROM ausfall_marke m WHERE m.entitaet_id = e_m;
    IF n <> 1 OR v_z <> v_t - INTERVAL '4 hours' + INTERVAL '20 minutes'
       OR v_z2 IS DISTINCT FROM v_t - INTERVAL '1 hour' + INTERVAL '7 minutes' THEN
        RAISE EXCEPTION '60: festgehalten % Ausfall/Ausfälle, Beginn %, Ende % statt eines von T-4h+20 min bis T-1h+7 min', n, v_z, v_z2;
    END IF;
    SELECT count(*), min(m.beginn), count(m.ende) INTO n, v_z, n2 FROM ausfall_marke m WHERE m.entitaet_id = e_o;
    IF n <> 1 OR v_z <> v_t - INTERVAL '4 hours' + INTERVAL '30 minutes' OR n2 <> 0 THEN
        RAISE EXCEPTION '60: offener Ausfall: % Zeile(n), Beginn %, % mit Ende statt einer offenen ab T-4h+30 min', n, v_z, n2;
    END IF;
    DELETE FROM messung m WHERE m.entitaet_id IN (e_m, e_o) AND m.zeit < v_t - INTERVAL '1 hour';
    SELECT string_agg(x.status, ',' ORDER BY x.zeit) INTO s1
    FROM werte('sensor.selbsttest_018_marke', v_t - INTERVAL '4 hours', v_t, '60') x;
    SELECT string_agg(x.status, ',' ORDER BY x.zeit) INTO s2
    FROM werte('sensor.selbsttest_018_marke', v_t - INTERVAL '3 hours', v_t, '60') x;
    IF s1 IS DISTINCT FROM 'wert,ausfall,ausfall,wert' OR s2 IS DISTINCT FROM 'ausfall,ausfall,wert' THEN
        RAISE EXCEPTION '60: Status % (Beginn vor der Markierung) und % (Beginn danach) statt wert,ausfall,ausfall,wert und ausfall,ausfall,wert', s1, s2;
    END IF;
    -- der noch offene Ausfall: bis jetzt Ausfall; kommt der Sensor zurück, schließt der nächste Lauf ihn
    SELECT string_agg(DISTINCT x.status, ',') INTO s1
    FROM werte('sensor.selbsttest_018_offen', v_t - INTERVAL '3 hours', v_t + INTERVAL '2 hours', '60') x;
    IF s1 IS DISTINCT FROM 'ausfall' THEN
        RAISE EXCEPTION '60: offener Ausfall zeigt % statt nur ausfall', s1;
    END IF;
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (v_t + INTERVAL '90 minutes', e_o, 8);
    PERFORM _marken_festschreiben(v_t);
    SELECT m.ende INTO v_z FROM ausfall_marke m WHERE m.entitaet_id = e_o;
    IF v_z IS DISTINCT FROM v_t + INTERVAL '90 minutes' THEN
        RAISE EXCEPTION '60: offener Ausfall nicht geschlossen (Ende % statt T+90 min)', v_z;
    END IF;
    RAISE NOTICE 'OK 60: Ausfall-Markierungen festgehalten, nach dem Löschen der Rohdaten weiter als Ausfall sichtbar, offener Ausfall geschlossen';

    -- 61. Zeitmittel in der Stunde der Rückkehr: der Wert von vor dem Ausfall (480, in derselben Stunde
    --     wie die Markierung) zählt nicht mit
    PERFORM _zeitmittel_rechnen('60', v_t - INTERVAL '1 hour', v_t);
    SELECT x.integral, x.dauer INTO v_int, v_dau FROM zeitmittel_60 x
    WHERE x.entitaet_id = e_m AND x.zeit = v_t - INTERVAL '1 hour';
    IF v_dau IS DISTINCT FROM 3180 OR v_int IS DISTINCT FROM 100 * 3180 THEN
        RAISE EXCEPTION '61: Stunde der Rückkehr – Dauer % s, Mittel % statt 3180 s und 100 (alter Wert bis zur Rückkehr mitgezählt?)', v_dau, round((v_int / nullif(v_dau, 0))::numeric, 2);
    END IF;
    RAISE NOTICE 'OK 61: Zeitmittel nach langem Ausfall ohne den alten Wert';

    -- 62. Zwei verschiedene Zahlen in derselben Mikrosekunde vor dem Fenster: es gilt die größere,
    --     gleich, in welcher Reihenfolge sie kamen
    PERFORM _zeitmittel_rechnen('15', v_t + INTERVAL '3 hours 15 minutes', v_t + INTERVAL '4 hours');
    SELECT count(*) FILTER (WHERE x.integral = 9 * 300 + 2 * 600 AND x.dauer = 900), count(*) INTO n, n2
    FROM zeitmittel_15 x WHERE x.entitaet_id IN (e_a, e_b) AND x.zeit = v_t + INTERVAL '3 hours 45 minutes';
    IF n <> 2 OR n2 <> 2 THEN
        RAISE EXCEPTION '62: % von % Rastern mit 9 als Anfangswert (erwartet 2 von 2: Mittel 4,33 über 900 s)', n, n2;
    END IF;
    RAISE NOTICE 'OK 62: Zeitmittel – bei gleicher Zeit gilt der größere gültige Wert auch als Anfangswert';

    -- 63. Zwei verschiedene Texte in derselben Mikrosekunde: der Wächter vor dem Löschen hält nicht an.
    --     Aufbau: Die Stufe kennt aus dem ersten Schritt heat (_tx_a) und idle (_tx_b). Jetzt stehen bei
    --     beiden Entitäten beide Texte zur selben Zeit in den Rohdaten, in derselben Reihenfolge. Welchen
    --     der beiden die Prüfung auch als "letzten" liest – bei einer der zwei Entitäten ist es nicht
    --     der Text der Stufe. (So entsteht der Fall auch im Betrieb: last() in der Stufe und die
    --     Sortierung im Wächter wählen bei gleicher Zeit nicht zwingend denselben Text.)
    DELETE FROM messung m WHERE m.entitaet_id IN (e_x, e_y);
    INSERT INTO messung (zeit, entitaet_id, wert_text) VALUES
        (v_d + INTERVAL '6 hours 50 minutes', e_x, 'idle'), (v_d + INTERVAL '6 hours 50 minutes', e_y, 'idle'),
        (v_d + INTERVAL '6 hours 50 minutes', e_x, 'heat'), (v_d + INTERVAL '6 hours 50 minutes', e_y, 'heat');
    IF (SELECT count(*) FROM stufe_15 s WHERE s.zeit = v_d + INTERVAL '6 hours 45 minutes'
          AND ((s.entitaet_id = e_x AND s.letzter_text = 'heat') OR (s.entitaet_id = e_y AND s.letzter_text = 'idle'))) <> 2
       OR (SELECT min(m.zeit) FROM messung m) <> v_d + INTERVAL '6 hours 50 minutes' THEN
        RAISE EXCEPTION 'Testaufbau 63: Stufe oder ältester Tag stimmen nicht (Tag %)', v_d;
    END IF;
    BEGIN
        v_z := _lzs_pruefen_und_grenze('messung', 'stufe_15', INTERVAL '15 minutes', v_d + INTERVAL '1 day');
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION '63: Wächter hält an: %', left(SQLERRM, 300);
    END;
    IF v_z IS DISTINCT FROM v_d + INTERVAL '1 day' THEN
        RAISE EXCEPTION '63: Wächter gibt % frei statt %', v_z, v_d + INTERVAL '1 day';
    END IF;
    -- ... aber weiterhin bei einem Text, den es in den Rohdaten nicht gibt
    UPDATE messung m SET wert_text = 'anders' WHERE m.entitaet_id = entitaet_nummer('sensor.selbsttest_018_tx_a');
    s1 := NULL;
    BEGIN
        v_z := _lzs_pruefen_und_grenze('messung', 'stufe_15', INTERVAL '15 minutes', v_d + INTERVAL '1 day');
    EXCEPTION WHEN OTHERS THEN
        s1 := SQLERRM;
    END;
    IF s1 IS NULL THEN
        RAISE EXCEPTION '63: Wächter lässt einen Text durch, den es in den Rohdaten nicht gibt';
    ELSIF s1 NOT LIKE 'lzs_aufraeumen:%letzter Text weicht ab%' THEN
        RAISE EXCEPTION '63: Wächter hält mit einer anderen Meldung an: %', left(s1, 300);
    END IF;
    RAISE NOTICE 'OK 63: Wächter duldet mehrere Texte zum selben Zeitpunkt, hält bei einem fremden Text weiter an';

    -- 64. Tag von start_neu: Altdaten-Stunden und neue Daten zusammen
    PERFORM _zeitmittel_rechnen('tag', v_b, tag_ende(v_b));
    v_dau := extract(epoch FROM tag_ende(v_b) - (v_s + INTERVAL '10 minutes'));
    SELECT count(*), min(x.wert), min(x.status) INTO n, v_w, s1
    FROM werte('sensor.selbsttest_018_tag', v_b, tag_ende(v_b), 'tag') x;
    IF n <> 1 OR s1 <> 'wert' OR v_w IS NULL OR abs(v_w - (2 * 10 * 3600 + 100 * v_dau) / (7200 + v_dau)) > 1e-6 THEN
        RAISE EXCEPTION '64: Tagesmittel % (%, % Zeile(n)) statt % (2 Stunden mit 10, danach 100)', v_w, s1, n, (2 * 10 * 3600 + 100 * v_dau) / (7200 + v_dau);
    END IF;
    SELECT count(*), min(x.wert), min(x.status) INTO n, v_w, s1
    FROM werte('sensor.selbsttest_018_stand', v_b, tag_ende(v_b), 'tag') x;
    IF n <> 1 OR s1 <> 'wert' OR v_w IS DISTINCT FROM 49 THEN
        RAISE EXCEPTION '64: Tagesstand % (%, % Zeile(n)) statt 49 als Wert', v_w, s1, n;
    END IF;
    RAISE NOTICE 'OK 64: Tag von start_neu enthält Altdaten-Stunden und neue Daten';
END $$;

\echo
\echo '=== SELBSTTEST 018 BESTANDEN ==='
