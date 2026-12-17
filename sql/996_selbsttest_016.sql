-- Langzeitspeicher (lzs) – Selbsttest für 016 (Import ins Archiv)
--
-- Läuft in 980 nach 999 im Wegwerf-Schema lzs_probe, nachdem dort 016 eingespielt ist.
-- Verweigert sich bei lzs/lzs_test. Erwartet: am Ende "SELBSTTEST 016 BESTANDEN".
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET client_min_messages TO notice;
DO $$ BEGIN
    IF current_schema() IN ('lzs', 'lzs_test') THEN
        RAISE EXCEPTION 'Selbsttest nicht in lzs/lzs_test ausführen';
    END IF;
    IF (SELECT max(version) FROM schema_version) < 16 THEN
        RAISE EXCEPTION '016 ist nicht eingespielt';
    END IF;
END $$;

-- 40. Nur ganze Stunden vor start_neu, nur bekannte Entitäten, Vorhandenes bleibt
DO $$
DECLARE
    S   timestamptz := date_trunc('hour', start_neu());
    v_e int;
    n   int;
    r   record;
BEGIN
    SELECT e_id INTO v_e FROM register_entitaet('sensor.selbsttest_016', 'kWh', 'letzter');
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
    VALUES (S - INTERVAL '5 hours', v_e, 99, 1, 99, 'vorher');
    n := archiv_importieren(
        ARRAY[v_e, v_e, v_e, v_e, v_e, 999999, v_e],
        ARRAY[S - INTERVAL '5 hours', S - INTERVAL '4 hours', S - INTERVAL '3 hours',
              S - INTERVAL '2 hours 30 minutes', S, S - INTERVAL '2 hours', S - INTERVAL '1 hour'],
        ARRAY[1, 2, 3, 4, 5, 6, NULL]::float8[], ARRAY[1, 1, 2, 1, 1, 1, 0]::bigint[],
        ARRAY[1, 2, 3, 4, 5, 6, NULL]::float8[], ARRAY[NULL, NULL, NULL, NULL, NULL, NULL, 'Text']::text[], 'selbsttest');
    -- neu: -4 h, -3 h, -1 h (nur Text); abgelehnt: -5 h (schon da), -2:30 (keine volle Stunde),
    -- S (nicht vor start_neu), Entität 999999 (unbekannt)
    IF n <> 3 THEN
        RAISE EXCEPTION '40: % Stunden eingefügt statt 3', n;
    END IF;
    SELECT summe, quelle INTO r FROM archiv_stunde WHERE entitaet_id = v_e AND zeit = S - INTERVAL '5 hours';
    IF r.summe <> 99 OR r.quelle <> 'vorher' THEN
        RAISE EXCEPTION '40: vorhandene Stunde überschrieben (% / %)', r.summe, r.quelle;
    END IF;
    IF (SELECT letzter_text FROM archiv_stunde WHERE entitaet_id = v_e AND zeit = S - INTERVAL '1 hour') IS DISTINCT FROM 'Text'
       OR (SELECT anzahl FROM archiv_stunde WHERE entitaet_id = v_e AND zeit = S - INTERVAL '1 hour') <> 0 THEN
        RAISE EXCEPTION '40: Textstunde falsch übernommen';
    END IF;
    n := archiv_importieren(ARRAY[v_e], ARRAY[S - INTERVAL '4 hours'], ARRAY[7]::float8[], ARRAY[1]::bigint[],
                            ARRAY[7]::float8[], ARRAY[NULL]::text[], 'selbsttest');
    IF n <> 0 THEN
        RAISE EXCEPTION '40: zweites Senden fügte % Stunden ein', n;
    END IF;
    BEGIN
        PERFORM archiv_importieren(ARRAY[v_e], ARRAY[S, S], ARRAY[1]::float8[], ARRAY[1]::bigint[],
                                   ARRAY[1]::float8[], ARRAY[NULL]::text[], 'x');
        RAISE EXCEPTION '40: ungleich lange Felder nicht abgelehnt';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM NOT LIKE '%unterschiedlich lang%' THEN RAISE; END IF;
    END;
    RAISE NOTICE 'OK 40: Archiv-Import nur ganze Stunden vor start_neu, bekannte Entitäten, Vorhandenes bleibt';
END $$;

-- 41. Tageswerte: Merker gesetzt, Job rechnet nach und löscht die Merker
DO $$ BEGIN
    IF (SELECT count(*) FROM einstellung WHERE name IN ('archiv_tag_offen_von', 'archiv_tag_offen_bis')) <> 2 THEN
        RAISE EXCEPTION '41: Merker für archiv_tag fehlen';
    END IF;
END $$;
CALL lzs_archiv_tag(0, NULL);   -- Handaufruf (Schema aus dem Suchpfad)
DO $$
DECLARE
    S timestamptz := date_trunc('hour', start_neu());
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    n bigint;
BEGIN
    IF (SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\_tag\_%') <> 0 THEN
        RAISE EXCEPTION '41: Merker nach dem Nachrechnen nicht gelöscht';
    END IF;
    SELECT sum(anzahl) INTO n FROM archiv_tag WHERE entitaet_id = v_e;
    IF n IS DISTINCT FROM (SELECT sum(anzahl) FROM archiv_stunde WHERE entitaet_id = v_e) THEN
        RAISE EXCEPTION '41: archiv_tag hat % Werte, archiv_stunde %', n, (SELECT sum(anzahl) FROM archiv_stunde WHERE entitaet_id = v_e);
    END IF;
    RAISE NOTICE 'OK 41: Job lzs_archiv_tag rechnet die Tageswerte nach (% Werte), Merker gelöscht', n;
END $$;

-- 41b. Derselbe Ablauf über den Job (Schema aus der Job-Konfiguration, Suchpfad ohne das Schema)
DO $$
DECLARE
    S   timestamptz := date_trunc('hour', start_neu());
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
BEGIN
    PERFORM archiv_importieren(ARRAY[v_e], ARRAY[S - INTERVAL '30 hours'], ARRAY[8]::float8[], ARRAY[1]::bigint[],
                               ARRAY[8]::float8[], ARRAY[NULL]::text[], 'selbsttest');
END $$;
SELECT job_id AS jid FROM timescaledb_information.jobs WHERE proc_name = 'lzs_archiv_tag' AND proc_schema = current_schema() \gset
SET search_path TO public;
CALL run_job(:jid);
SET search_path TO :"schema", public;
DO $$
DECLARE
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
BEGIN
    IF (SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\_tag\_%') <> 0 THEN
        RAISE EXCEPTION '41b: Job hat die Merker nicht abgearbeitet';
    END IF;
    IF (SELECT sum(anzahl) FROM archiv_tag WHERE entitaet_id = v_e) IS DISTINCT FROM (SELECT sum(anzahl) FROM archiv_stunde WHERE entitaet_id = v_e) THEN
        RAISE EXCEPTION '41b: archiv_tag nach dem Job unvollständig';
    END IF;
    RAISE NOTICE 'OK 41b: Job lzs_archiv_tag (über den Scheduler, Schema aus der Konfiguration)';
END $$;

-- 41c. Großer Zeitraum (Import über Jahre): der Job rechnet in Etappen von höchstens 31 Tagen
DO $$
DECLARE
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    B   timestamptz := date_trunc('day', least(start_neu(), now()) - INTERVAL '300 days');
    n   int := 0;
BEGIN
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
    SELECT B + d * INTERVAL '1 day' + INTERVAL '12 hours', v_e, 3, 1, 3, 'test41c' FROM generate_series(0, 99) d;
    INSERT INTO einstellung (name, wert) VALUES ('archiv_tag_offen_von', B::text), ('archiv_tag_offen_bis', (B + INTERVAL '100 days')::text)
    ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
END $$;
CALL lzs_archiv_tag(0, jsonb_build_object('schema', current_schema()));
DO $$
DECLARE
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    B   timestamptz := date_trunc('day', least(start_neu(), now()) - INTERVAL '300 days');
    -- 0.1.47: der Job übernimmt die Merker vor dem Rechnen; der Rest steht unter archiv_tag_arbeit_*
    v   text := (SELECT wert FROM einstellung WHERE name = 'archiv_tag_arbeit_von');
BEGIN
    IF (SELECT count(*) FROM einstellung WHERE name IN ('archiv_tag_offen_von', 'archiv_tag_offen_bis')) <> 0 THEN
        RAISE EXCEPTION '41c: Merker nicht übernommen (archiv_tag_offen_* stehen noch)';
    END IF;
    IF v IS NULL OR v::timestamptz <= B OR v::timestamptz > B + INTERVAL '33 days' THEN
        RAISE EXCEPTION '41c: nach dem ersten Lauf steht der Beginn bei % (erwartet: gut einen Monat weiter)', v;
    END IF;
    IF (SELECT count(*) FROM archiv_tag WHERE entitaet_id = v_e AND zeit >= B - INTERVAL '1 day' AND zeit < B + INTERVAL '100 days') >= 100 THEN
        RAISE EXCEPTION '41c: erster Lauf hat alles auf einmal gerechnet';
    END IF;
END $$;
CALL lzs_archiv_tag(0, jsonb_build_object('schema', current_schema()));
CALL lzs_archiv_tag(0, jsonb_build_object('schema', current_schema()));
CALL lzs_archiv_tag(0, jsonb_build_object('schema', current_schema()));
CALL lzs_archiv_tag(0, jsonb_build_object('schema', current_schema()));
DO $$
DECLARE
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    B   timestamptz := date_trunc('day', least(start_neu(), now()) - INTERVAL '300 days');
BEGIN
    IF (SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\_tag\_%') <> 0 THEN
        RAISE EXCEPTION '41c: Merker nach fünf Läufen noch da';
    END IF;
    IF (SELECT sum(anzahl) FROM archiv_tag WHERE entitaet_id = v_e AND zeit >= B - INTERVAL '1 day' AND zeit < B + INTERVAL '101 days')
       IS DISTINCT FROM (SELECT sum(anzahl) FROM archiv_stunde WHERE entitaet_id = v_e AND quelle = 'test41c') THEN
        RAISE EXCEPTION '41c: Tageswerte unvollständig';
    END IF;
    DELETE FROM archiv_stunde WHERE quelle = 'test41c';
    RAISE NOTICE 'OK 41c: großer Zeitraum in Etappen (je höchstens 31 Tage) nachgerechnet';
END $$;

-- 41d. (0.1.47) Abgebrochener Lauf: Merker schon übernommen (archiv_tag_arbeit_*), nichts gerechnet –
--      der nächste Lauf rechnet den Zeitraum trotzdem und vereint ihn mit einem neuen Import
DO $$
DECLARE
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    C   timestamptz := date_trunc('day', least(start_neu(), now()) - INTERVAL '200 days') + INTERVAL '10 hours';
BEGIN
    IF archiv_importieren(ARRAY[v_e], ARRAY[C], ARRAY[5]::float8[], ARRAY[1]::bigint[], ARRAY[5]::float8[],
                          ARRAY[NULL]::text[], 'test41d') <> 1 THEN
        RAISE EXCEPTION '41d: Testwert nicht eingefügt';
    END IF;
    UPDATE einstellung SET name = replace(name, '_offen_', '_arbeit_') WHERE name LIKE 'archiv\_tag\_offen\_%';
    -- neuer Import 20 Tage später, bevor der nächste Lauf kommt
    IF archiv_importieren(ARRAY[v_e], ARRAY[C + INTERVAL '20 days'], ARRAY[6]::float8[], ARRAY[1]::bigint[],
                          ARRAY[6]::float8[], ARRAY[NULL]::text[], 'test41d') <> 1 THEN
        RAISE EXCEPTION '41d: zweiter Testwert nicht eingefügt';
    END IF;
END $$;
CALL lzs_archiv_tag(0, jsonb_build_object('schema', current_schema()));
DO $$
DECLARE
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    C   timestamptz := date_trunc('day', least(start_neu(), now()) - INTERVAL '200 days');
    n   bigint;
BEGIN
    IF (SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\_tag\_%') <> 0 THEN
        RAISE EXCEPTION '41d: Merker nach dem Lauf noch da';
    END IF;
    SELECT sum(anzahl) INTO n FROM archiv_tag WHERE entitaet_id = v_e AND zeit >= C - INTERVAL '1 day' AND zeit < C + INTERVAL '22 days';
    IF n IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION '41d: archiv_tag hat % von 2 Werten', n;
    END IF;
    DELETE FROM archiv_stunde WHERE quelle = 'test41d';
    RAISE NOTICE 'OK 41d: abgebrochener Lauf fortgesetzt, neuer Import mitgerechnet';
END $$;
CALL refresh_continuous_aggregate('archiv_tag', NULL, NULL);

-- 42. Komprimierte Archiv-Chunks: Einfügen und "schon da" funktionieren auch dort
DO $$
DECLARE
    A   timestamptz := date_trunc('hour', least(start_neu(), now()) - INTERVAL '400 days');
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    c   regclass;
    n   int;
BEGIN
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle) VALUES (A, v_e, 1, 1, 1, 'vorher');
    FOR c IN SELECT format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass
             FROM timescaledb_information.chunks ch
             WHERE ch.hypertable_schema = current_schema() AND ch.hypertable_name = 'archiv_stunde'
               AND ch.range_start <= A AND ch.range_end > A LOOP
        PERFORM compress_chunk(c, if_not_compressed => true);
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.chunks ch
                   WHERE ch.hypertable_schema = current_schema() AND ch.hypertable_name = 'archiv_stunde'
                     AND ch.range_start <= A AND ch.range_end > A AND ch.is_compressed) THEN
        RAISE EXCEPTION '42: Vorbereitung – Chunk nicht komprimiert';
    END IF;
    n := archiv_importieren(ARRAY[v_e, v_e], ARRAY[A, A + INTERVAL '1 hour'], ARRAY[5, 6]::float8[], ARRAY[1, 1]::bigint[],
                            ARRAY[5, 6]::float8[], ARRAY[NULL, NULL]::text[], 'selbsttest');
    IF n <> 1 OR (SELECT summe FROM archiv_stunde WHERE entitaet_id = v_e AND zeit = A) <> 1 THEN
        RAISE EXCEPTION '42: komprimierter Chunk: % eingefügt, vorhandene Stunde %', n,
            (SELECT summe FROM archiv_stunde WHERE entitaet_id = v_e AND zeit = A);
    END IF;
    RAISE NOTICE 'OK 42: Import in komprimierte Archiv-Chunks, vorhandene Stunde bleibt';
END $$;

-- 42b. Gemischter Stapel im komprimierten Chunk: neue Stunden neben vorhandenen (mehrere Entitäten).
--      TimescaleDB 2.17 verwarf bei ON CONFLICT mit komprimierten Daten auch die neuen Zeilen –
--      still, mit RETURNING 0 (nachgestellt: 10 Entitäten × 2000 Stunden komprimiert, Stapel aus
--      vorhandenen und neuen Stunden -> 0 eingefügt).
DO $$
DECLARE
    A   timestamptz := date_trunc('hour', least(start_neu(), now()) - INTERVAL '700 days');
    ids int[];
    v_f int;
    c   regclass;
    n   int;
BEGIN
    SELECT array_agg(r.e_id ORDER BY g) INTO ids
    FROM generate_series(1, 10) g, LATERAL register_entitaet('sensor.selbsttest_016_' || g, NULL, 'mittel') r;
    SELECT r.e_id INTO v_f FROM register_entitaet('sensor.selbsttest_016_neu', NULL, 'mittel') r;
    INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle)
    SELECT A + h * INTERVAL '1 hour', e, 1, 1, 1, 'vorher' FROM unnest(ids) e, generate_series(0, 1999) h;
    -- show_chunks(older_than) nähme nur Chunks, die ganz vor der Grenze enden (Chunks gehen hier über ein Jahr)
    FOR c IN SELECT format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass
             FROM timescaledb_information.chunks ch
             WHERE ch.hypertable_schema = current_schema() AND ch.hypertable_name = 'archiv_stunde'
               AND ch.range_start < A + INTERVAL '100 days' AND ch.range_end > A LOOP
        PERFORM compress_chunk(c, if_not_compressed => true);
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.chunks ch
                   WHERE ch.hypertable_schema = current_schema() AND ch.hypertable_name = 'archiv_stunde'
                     AND ch.range_start <= A AND ch.range_end > A AND ch.is_compressed) THEN
        RAISE EXCEPTION '42b: Vorbereitung – Chunk mit den Testdaten nicht komprimiert';
    END IF;
END $$;
-- Aufruf auf oberster Ebene, eigene Transaktion – wie aus der Integration (der Fehler zeigte sich
-- nicht, wenn Komprimieren und Einfügen in einer Transaktion bzw. in einem DO-Block liefen)
CREATE TEMP TABLE t42b AS
SELECT archiv_importieren(array_agg(q.e), array_agg(q.z), array_agg(9.0::float8), array_agg(1::bigint),
                          array_agg(9.0::float8), array_agg(NULL::text), 'selbsttest') AS n
FROM (SELECT e.id AS e,
             date_trunc('hour', least(start_neu(), now()) - INTERVAL '700 days') + h * INTERVAL '1 hour' AS z
      FROM entitaet e, generate_series(1990, 2009) h
      WHERE e.entity_id ~ '^sensor\.selbsttest_016_([0-9]+|neu)$') q;
DO $$
DECLARE
    ids int[] := (SELECT array_agg(id ORDER BY id) FROM entitaet WHERE entity_id ~ '^sensor\.selbsttest_016_[0-9]+$');
    v_f int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016_neu');
    n   int := (SELECT t42b.n FROM t42b);
BEGIN
    -- je alte Entität 10 vorhandene und 10 neue Stunden, dazu 20 neue für v_f
    IF n IS DISTINCT FROM 10 * 10 + 20
       OR (SELECT count(*) FROM archiv_stunde WHERE summe = 9 AND entitaet_id = ANY (ids || v_f)) <> 120
       OR (SELECT count(*) FROM archiv_stunde WHERE summe = 1 AND entitaet_id = ANY (ids)) <> 20000 THEN
        RAISE EXCEPTION '42b: gemischter Stapel: % gemeldet, % neue Stunden da (120 erwartet), % alte (20000)', n,
            (SELECT count(*) FROM archiv_stunde WHERE summe = 9 AND entitaet_id = ANY (ids || v_f)),
            (SELECT count(*) FROM archiv_stunde WHERE summe = 1 AND entitaet_id = ANY (ids));
    END IF;
    RAISE NOTICE 'OK 42b: gemischter Stapel im komprimierten Chunk – alle neuen Stunden da, vorhandene unverändert';
END $$;
DROP TABLE t42b;

-- 43. Rechte: Der Writer darf importieren, aber nicht direkt ins Archiv schreiben
SELECT current_schema() || '_writer' AS w \gset
SET ROLE :"w";
DO $$
DECLARE
    S timestamptz := (SELECT start_neu FROM import_grenzen());
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    n int;
BEGIN
    n := archiv_importieren(ARRAY[v_e], ARRAY[date_trunc('hour', S) - INTERVAL '10 hours'], ARRAY[1]::float8[],
                            ARRAY[1]::bigint[], ARRAY[1]::float8[], ARRAY[NULL]::text[], 'writer');
    IF n <> 1 THEN RAISE EXCEPTION '43: Writer konnte nicht importieren'; END IF;
    PERFORM * FROM import_bestand(ARRAY[v_e], S - INTERVAL '1 day', S);
    BEGIN
        INSERT INTO archiv_stunde (zeit, entitaet_id, anzahl) VALUES (S - INTERVAL '20 hours', v_e, 1);
        RAISE EXCEPTION '43: Writer durfte direkt ins Archiv schreiben';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    RAISE NOTICE 'OK 43: Writer importiert über die Funktion, direktes Schreiben ins Archiv verboten';
END $$;
RESET ROLE;

-- 44. Bestand für die Vorschau
DO $$
DECLARE
    S timestamptz := date_trunc('hour', start_neu());
    v_e int := (SELECT id FROM entitaet WHERE entity_id = 'sensor.selbsttest_016');
    r record;
BEGIN
    SELECT * INTO r FROM import_bestand(ARRAY[v_e], S - INTERVAL '6 hours', S);
    IF r.archiv <> 4 OR r.roh <> 0 THEN
        RAISE EXCEPTION '44: Bestand roh=% archiv=% statt 0/4', r.roh, r.archiv;
    END IF;
    RAISE NOTICE 'OK 44: Bestand für die Vorschau (roh 0, archiv 4)';
END $$;

\echo
\echo '=== SELBSTTEST 016 BESTANDEN ==='
