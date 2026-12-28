-- Langzeitspeicher (lzs) – Import aus dem HA-Recorder (Integration 0.1.45)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 016_import.sql
--
-- Setzt 015 voraus. Kann gefahrlos mehrfach laufen. Ändert und löscht keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.45 einspielen (kennt Schema-Version 16), dann dieses Skript.
-- 0.1.47 (17.12.2026): Job lzs_archiv_tag übernimmt die Merker vor dem Nachrechnen (siehe dort).
-- 0.1.55b (21.12.2026): Job lzs_archiv_tag komprimiert das Archiv, sobald nichts mehr nachzurechnen ist
--   (siehe dort). Vorher blieb der Block des laufenden Jahres bis zu 13 Monate unkomprimiert.
-- 0.1.57 (21.12.2026): archiv_importieren nimmt die Sperre für das Einfügen von Anfang an. Vorher konnten sich
--   ein Import und der gerade neu packende Job gegenseitig abbrechen (deadlock detected, siehe dort).
-- Bestehende Installationen spielen 016 einfach erneut ein (Schema-Version bleibt 16), danach 997 neu.
--
-- Die Integration liest Zustände und Langzeitstatistik aus dem HA-Recorder und liefert sie nach
-- (Dienst import_starten). Wohin was darf, entscheidet die Integration nach Zonen
-- (einlesen_logik.py); dieses Skript stellt nur die Funktionen für das Archiv bereit:
--
-- 1. import_grenzen(): start_neu und bis wohin Rohdaten gelöscht sind (der Writer darf die
--    Tabelle einstellung nicht lesen).
-- 2. archiv_importieren(...): Stundenwerte VOR start_neu in archiv_stunde. Nur ganze Stunden, nur
--    vor start_neu, nur bekannte Entitäten; eine schon vorhandene Stunde bleibt unverändert
--    (ON CONFLICT DO NOTHING) – mehrfaches Senden ist harmlos. Das Archiv wird nie gelöscht
--    und nie aus Rohdaten nachgerechnet, darum ist das Einfügen dort immer sicher.
-- 3. Tageswerte des Archivs (archiv_tag) haben keine automatische Aktualisierung: Jeder Import
--    merkt sich den betroffenen Zeitraum (einstellung: archiv_tag_offen_von/_bis), der Job
--    lzs_archiv_tag (stündlich) übernimmt ihn (archiv_tag_arbeit_von/_bis) und rechnet ihn nach.
--    Nachrechnen von archiv_tag ist immer sicher (Quelle archiv_stunde wird nie gelöscht).
--    Ist alles nachgerechnet, komprimiert derselbe Job die Blöcke von archiv_stunde und archiv_tag (0.1.55b).
-- 4. import_bestand(...): was lzs in einem Zeitraum schon hat (für die Vorschau).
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 15 THEN
        RAISE EXCEPTION '015 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

CREATE OR REPLACE FUNCTION import_grenzen()
RETURNS TABLE (start_neu timestamptz, roh_geloescht_bis timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT (SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'start_neu'),
           (SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'roh_geloescht_bis')
$$;

-- Stundenwerte ins Archiv. Rückgabe: Zahl neu eingefügter Stunden.
CREATE OR REPLACE FUNCTION archiv_importieren(p_e int[], p_zeit timestamptz[], p_summe float8[],
                                              p_anzahl bigint[], p_letzter float8[], p_letzter_text text[],
                                              p_quelle text)
RETURNS int
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_n    int;
    v_von  timestamptz;
    v_bis  timestamptz;
    v_sn   timestamptz := (SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'start_neu');
BEGIN
    IF cardinality(p_e) IS DISTINCT FROM cardinality(p_zeit)
       OR cardinality(p_e) IS DISTINCT FROM cardinality(p_summe)
       OR cardinality(p_e) IS DISTINCT FROM cardinality(p_anzahl)
       OR cardinality(p_e) IS DISTINCT FROM cardinality(p_letzter)
       OR cardinality(p_e) IS DISTINCT FROM cardinality(p_letzter_text) THEN
        RAISE EXCEPTION 'archiv_importieren: Felder unterschiedlich lang';
    END IF;
    IF v_sn IS NULL THEN
        RAISE EXCEPTION 'archiv_importieren: start_neu fehlt';
    END IF;
    -- 0.1.57: Sperre gleich in der Stärke nehmen, die das Einfügen braucht, für alle Blöcke des Archivs.
    -- Die Anweisung unten prüft erst "Stunde schon da?" (schwache Sperre je Block) und fügt dann ein
    -- (stärkere Sperre). Packt der Job lzs_archiv_tag gerade einen Block neu (öffnen und packen, seit
    -- 0.1.55b), hält er den Block und will seine Sperre anheben, während dieser Aufruf die seine
    -- anheben will: PostgreSQL brach dann einen von beiden ab – den Lauf des Jobs (Job-Fehler am Board,
    -- neuer Versuch eine Stunde später) oder dieses Paket (die Integration wiederholt das Fenster).
    -- So wartet der Import einfach, bis der Block gepackt ist.
    LOCK TABLE archiv_stunde IN ROW EXCLUSIVE MODE;
    -- Schon vorhandene Stunden vorher aussortieren, nicht erst über ON CONFLICT: TimescaleDB 2.17
    -- verwirft bei einem Konflikt mit komprimierten Daten auch neue Zeilen derselben Anweisung
    -- (still, RETURNING stimmt dann auch nicht). ON CONFLICT bleibt nur für gleichzeitige Aufrufe.
    WITH u AS (
        SELECT DISTINCT ON (u.e, u.z) u.*
        FROM unnest(p_e, p_zeit, p_summe, p_anzahl, p_letzter, p_letzter_text) AS u(e, z, s, a, l, t)
        WHERE u.z IS NOT NULL AND u.e IS NOT NULL
          AND u.z = date_trunc('hour', u.z)                 -- nur ganze Stunden
          AND u.z + INTERVAL '1 hour' <= v_sn               -- nur vor start_neu
          AND EXISTS (SELECT 1 FROM entitaet x WHERE x.id = u.e)
          AND (u.s IS NOT NULL OR u.l IS NOT NULL OR u.t IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM archiv_stunde v WHERE v.entitaet_id = u.e AND v.zeit = u.z)
        ORDER BY u.e, u.z
    ), n AS (
        INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, letzter_text, quelle)
        SELECT u.z, u.e, u.s, coalesce(u.a, 0), u.l, u.t, left(coalesce(p_quelle, 'import'), 40)
        FROM u
        ON CONFLICT (entitaet_id, zeit) DO NOTHING
        RETURNING zeit
    )
    SELECT count(*), min(zeit), max(zeit) INTO v_n, v_von, v_bis FROM n;
    IF v_n > 0 THEN
        -- Tageswerte für diesen Zeitraum nachrechnen lassen (Job lzs_archiv_tag)
        INSERT INTO einstellung (name, wert) VALUES ('archiv_tag_offen_von', v_von::text)
        ON CONFLICT (name) DO UPDATE SET wert = least(einstellung.wert::timestamptz, EXCLUDED.wert::timestamptz)::text;
        INSERT INTO einstellung (name, wert) VALUES ('archiv_tag_offen_bis', (v_bis + INTERVAL '1 hour')::text)
        ON CONFLICT (name) DO UPDATE SET wert = greatest(einstellung.wert::timestamptz, EXCLUDED.wert::timestamptz)::text;
    END IF;
    RETURN v_n;
END
$$;

-- Was lzs schon hat: Rohzeilen und Archivstunden der Entitäten im Zeitraum (Vorschau)
CREATE OR REPLACE FUNCTION import_bestand(p_e int[], p_von timestamptz, p_bis timestamptz)
RETURNS TABLE (roh bigint, archiv bigint)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT (SELECT count(*) FROM messung m WHERE m.entitaet_id = ANY (p_e) AND m.zeit >= p_von AND m.zeit < p_bis),
           (SELECT count(*) FROM archiv_stunde a WHERE a.entitaet_id = ANY (p_e) AND a.zeit >= p_von AND a.zeit < p_bis)
$$;

-- Tageswerte des Archivs für den gemerkten Zeitraum nachrechnen (stündlicher Job).
-- Ganze Berliner Tage mit einem Tag Rand.
-- 0.1.47: Der Job ÜBERNIMMT die Merker, bevor er rechnet (archiv_tag_offen_* -> archiv_tag_arbeit_*,
-- in einer Transaktion), statt sie nur zu lesen und danach zu löschen, "wenn ihr Text gleich blieb".
-- Ein Import in denselben Zeitraum ändert den Text nicht (least/greatest): Kamen seine Stunden an,
-- während das Nachrechnen lief, wurden die Merker trotzdem gelöscht und die Tageswerte blieben für
-- diese Stunden dauerhaft unvollständig; wuchs nur das Ende, blieb archiv_tag_offen_bis allein
-- liegen und kein Lauf fasste es mehr an. Jetzt legt jeder Import, der nach der Übernahme bestätigt
-- wird, neue Merker an – der nächste Lauf rechnet sie. Bricht ein Lauf ab, bleibt sein Zeitraum in
-- archiv_tag_arbeit_* stehen und wird beim nächsten Lauf mitgerechnet.
-- Ohne "SET search_path": Eine Prozedur mit SET-Klausel darf kein COMMIT ausführen, und
-- refresh_continuous_aggregate darf nicht in einer offenen Transaktion laufen. Das Schema kommt
-- deshalb aus der Job-Konfiguration ({"schema": ...}), beim Handaufruf aus dem Suchpfad.
--
-- 0.1.55b: Der Job KOMPRIMIERT das Archiv, sobald nichts mehr nachzurechnen ist. Vorher galt für
-- archiv_stunde nur die Regel "30 Tage nach dem Ende des Blocks" – bei Blöcken von einem Jahr blieb
-- der Block des laufenden Jahres bis zu 13 Monate unkomprimiert (am db-server 286 MB statt 25 MB),
-- archiv_tag hatte gar keine Regel. Das Archiv ändert sich nur durch Importe, darum:
--   a) Vor dem Nachrechnen werden komprimierte Blöcke von archiv_tag im Zeitraum geöffnet. (Das
--      Nachrechnen ginge auch auf komprimierten Blöcken, hinterlässt dort aber halb geöffnete Blöcke.)
--   b) Steht nichts mehr an (keine Merker), wird jeder Block von archiv_stunde und archiv_tag
--      komprimiert, der es nicht ist. Ein komprimierter Block, in den danach geschrieben wurde
--      (Import in einen alten Zeitraum), wird ganz geöffnet und neu gepackt: Das bloße Nachpacken
--      lässt die Indizes der geöffneten Zeilen in voller Größe liegen. Erkannt wird so ein Block an
--      Daten oder Indizes außerhalb des komprimierten Teils (pg_relation_size > 0 bzw. gesamt > 1 MB);
--      nach dem Packen ist dort nichts mehr, ein weiterer Lauf fasst den Block nicht wieder an.
--   Öffnen und Packen eines Blocks laufen in EINER Transaktion: Scheitert das Packen, bleibt der Block,
--   wie er war, und der nächste Lauf versucht es erneut. An den Werten ändert die Kompression nichts.
CREATE OR REPLACE PROCEDURE lzs_archiv_tag(job_id int, config jsonb)
LANGUAGE plpgsql
AS $$
DECLARE
    s         text := coalesce(config ->> 'schema', current_schema());
    v_von_txt text;
    v_bis_txt text;
    v_von     timestamptz;
    v_bis     timestamptz;
    v_ende    timestamptz;
    k         text;
    v_tag     regclass;            -- Tabelle hinter archiv_tag
    v_tag_k   boolean := false;    -- Kompression dort eingeschaltet
    v_std_k   boolean := false;    -- Kompression für archiv_stunde eingeschaltet
    v_wartet  boolean;
    v_bloecke regclass[];
    v_offen   boolean[];
    i         int;
BEGIN
    IF to_regclass(format('%I.archiv_tag', s)) IS NULL THEN
        RAISE EXCEPTION 'lzs_archiv_tag: %.archiv_tag fehlt', s;
    END IF;
    SELECT format('%I.%I', c.materialization_hypertable_schema, c.materialization_hypertable_name)::regclass,
           coalesce(c.compression_enabled, false)
    INTO v_tag, v_tag_k
    FROM timescaledb_information.continuous_aggregates c
    WHERE c.view_schema = s AND c.view_name = 'archiv_tag';
    SELECT coalesce(h.compression_enabled, false) INTO v_std_k
    FROM timescaledb_information.hypertables h
    WHERE h.hypertable_schema = s AND h.hypertable_name = 'archiv_stunde';
    -- Merker übernehmen: neue (offen) mit einem Rest aus einem früheren Lauf (arbeit) vereinen.
    -- DELETE wartet auf einen gerade laufenden Import und sieht danach dessen Stand. Reihenfolge
    -- wie in archiv_importieren (erst von, dann bis), damit sich beide nie gegenseitig sperren.
    FOREACH k IN ARRAY ARRAY['von', 'bis'] LOOP
        EXECUTE format($q$
            WITH neu AS (
                DELETE FROM %1$I.einstellung WHERE name = %2$L RETURNING wert
            )
            INSERT INTO %1$I.einstellung (name, wert)
            SELECT %3$L, wert FROM neu
            ON CONFLICT (name) DO UPDATE
                SET wert = %4$s(einstellung.wert::timestamptz, EXCLUDED.wert::timestamptz)::text
        $q$, s, 'archiv_tag_offen_' || k, 'archiv_tag_arbeit_' || k,
             CASE k WHEN 'von' THEN 'least' ELSE 'greatest' END);
    END LOOP;
    EXECUTE format('SELECT wert FROM %I.einstellung WHERE name = %L', s, 'archiv_tag_arbeit_von') INTO v_von_txt;
    EXECUTE format('SELECT wert FROM %I.einstellung WHERE name = %L', s, 'archiv_tag_arbeit_bis') INTO v_bis_txt;
    -- Fehlt einer der beiden, ist nichts nachzurechnen; ein einzelner Merker (Überbleibsel aus der
    -- Fassung vor 0.1.47) wartet auf den nächsten Import, der sein Gegenstück anlegt
    IF v_von_txt IS NOT NULL AND v_bis_txt IS NOT NULL THEN
        v_von := (date_trunc('day', v_von_txt::timestamptz AT TIME ZONE 'Europe/Berlin') - INTERVAL '1 day')
                 AT TIME ZONE 'Europe/Berlin';
        v_bis := (date_trunc('day', v_bis_txt::timestamptz AT TIME ZONE 'Europe/Berlin') + INTERVAL '2 days')
                 AT TIME ZONE 'Europe/Berlin';
        -- Je Lauf höchstens 31 Tage (ein Import über Jahre wird in Etappen nachgerechnet, statt den
        -- db-server mit einer riesigen Aktualisierung zu blockieren)
        v_ende := least(v_bis, ((v_von AT TIME ZONE 'Europe/Berlin') + INTERVAL '31 days') AT TIME ZONE 'Europe/Berlin');
        COMMIT;   -- Übernahme festschreiben
        -- 0.1.55b a): komprimierte Blöcke der Tageswerte in diesem Zeitraum vorher öffnen
        SELECT array_agg(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) INTO v_bloecke
        FROM timescaledb_information.chunks b
        WHERE format('%I.%I', b.hypertable_schema, b.hypertable_name)::regclass = v_tag
          AND b.is_compressed AND b.range_start < v_ende AND b.range_end > v_von;
        FOR i IN 1 .. coalesce(cardinality(v_bloecke), 0) LOOP
            PERFORM decompress_chunk(v_bloecke[i], if_compressed => true);
        END LOOP;
        COMMIT;   -- refresh_continuous_aggregate darf nicht in einer offenen Transaktion laufen
        CALL refresh_continuous_aggregate(format('%I.archiv_tag', s)::regclass, v_von, v_ende);
        IF v_ende >= v_bis THEN
            EXECUTE format('DELETE FROM %I.einstellung WHERE name IN (%L, %L)',
                           s, 'archiv_tag_arbeit_von', 'archiv_tag_arbeit_bis');
        ELSE
            -- weiter ab v_ende (der nächste Lauf vereint das mit inzwischen neuen Merkern)
            EXECUTE format('UPDATE %I.einstellung SET wert = %L WHERE name = %L',
                           s, v_ende::text, 'archiv_tag_arbeit_von');
        END IF;
        COMMIT;
    END IF;
    -- 0.1.55b b): Archiv komprimieren – nur wenn nichts mehr ansteht (weder ein Rest dieses Laufs noch
    -- ein Import, der inzwischen ankam; sonst würde archiv_tag gleich wieder geöffnet)
    EXECUTE format($q$
        SELECT count(*) FILTER (WHERE name IN ('archiv_tag_arbeit_von', 'archiv_tag_arbeit_bis')) = 2
            OR count(*) FILTER (WHERE name IN ('archiv_tag_offen_von', 'archiv_tag_offen_bis')) = 2
        FROM %I.einstellung
    $q$, s) INTO v_wartet;
    IF v_wartet THEN
        RETURN;
    END IF;
    SELECT array_agg(x.b ORDER BY x.b::text), array_agg(NOT x.voll ORDER BY x.b::text) INTO v_bloecke, v_offen
    FROM (
        SELECT format('%I.%I', b.chunk_schema, b.chunk_name)::regclass AS b, b.is_compressed AS voll
        FROM timescaledb_information.chunks b
        WHERE (v_std_k AND b.hypertable_schema = s AND b.hypertable_name = 'archiv_stunde')
           OR (v_tag_k AND format('%I.%I', b.hypertable_schema, b.hypertable_name)::regclass = v_tag)
    ) x
    WHERE NOT x.voll OR pg_relation_size(x.b) > 0 OR pg_total_relation_size(x.b) > 1048576;
    FOR i IN 1 .. coalesce(cardinality(v_bloecke), 0) LOOP
        IF NOT v_offen[i] THEN
            PERFORM decompress_chunk(v_bloecke[i], if_compressed => true);
        END IF;
        PERFORM compress_chunk(v_bloecke[i], if_not_compressed => true);
        COMMIT;
        RAISE LOG 'lzs_archiv_tag: Archiv-Block % komprimiert%', v_bloecke[i],
                  CASE WHEN v_offen[i] THEN '' ELSE ' (neu gepackt)' END;
    END LOOP;
END
$$;

ALTER FUNCTION import_grenzen() SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION archiv_importieren(int[], timestamptz[], float8[], bigint[], float8[], text[], text)
    SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION import_bestand(int[], timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION import_grenzen() FROM PUBLIC;
REVOKE ALL ON FUNCTION archiv_importieren(int[], timestamptz[], float8[], bigint[], float8[], text[], text) FROM PUBLIC;
REVOKE ALL ON FUNCTION import_bestand(int[], timestamptz, timestamptz) FROM PUBLIC;
DO $$
DECLARE
    w text := current_schema() || '_writer';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION import_grenzen() TO %I', w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION archiv_importieren(int[], timestamptz[], float8[], bigint[], float8[], text[], text) TO %I', w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION import_bestand(int[], timestamptz, timestamptz) TO %I', w);
    END IF;
END $$;

INSERT INTO schema_version (version, skript) VALUES (16, '016_import.sql')
ON CONFLICT (version) DO NOTHING;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'schema_version'
                 AND column_name = 'erstellt') THEN
        EXECUTE 'UPDATE schema_version SET erstellt = DATE ''2026-12-16'' WHERE version = 16 AND erstellt IS NULL';
    END IF;
END $$;

-- Job anlegen (einmal). 0.1.65: in derselben Transaktion wie die Versionsnummer. Vorher stand das COMMIT davor: Riss die Verbindung
-- genau dazwischen ab, übersprang der nächste Umstieg dieses Skript, und der Job fehlte für immer
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_name = 'lzs_archiv_tag' AND proc_schema = current_schema()) THEN
        PERFORM add_job(format('%I.lzs_archiv_tag', current_schema())::regproc, INTERVAL '1 hour',
                        config => jsonb_build_object('schema', current_schema()),
                        initial_start => date_trunc('hour', now()) + INTERVAL '1 hour 37 minutes');
    END IF;
END $$;
COMMIT;

-- 0.1.55b: Archiv gleich jetzt komprimieren (sonst erst beim nächsten Lauf des Jobs) und den Stand zeigen.
-- Steht noch Nachrechnen an (ein Import läuft oder lief eben), rechnet dieser Aufruf eine Etappe und
-- komprimiert nicht – das holt der Job nach, sobald alles nachgerechnet ist.
\echo 'Archiv komprimieren (kann bei einem großen Archiv eine Minute dauern) …'
CALL lzs_archiv_tag(0, jsonb_build_object('schema', :'schema'));
SELECT CASE WHEN b.hypertable_name = 'archiv_stunde' THEN 'archiv_stunde' ELSE 'archiv_tag' END AS tabelle,
       b.chunk_name AS block, b.range_start::date AS von, b.range_end::date AS bis,
       CASE WHEN b.is_compressed THEN 'ja' ELSE 'NEIN' END AS komprimiert,
       pg_size_pretty(pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass)) AS unkomprimierter_teil
FROM timescaledb_information.chunks b
WHERE (b.hypertable_schema = :'schema' AND b.hypertable_name = 'archiv_stunde')
   OR (b.hypertable_schema, b.hypertable_name) IN (
        SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
        FROM timescaledb_information.continuous_aggregates c
        WHERE c.view_schema = :'schema' AND c.view_name = 'archiv_tag')
ORDER BY 1, b.range_start;
DO $$
DECLARE
    s       text := current_setting('lzs.ziel');
    v_offen int;
    v_alle  int;
    v_wartet boolean;
BEGIN
    SELECT count(*),
           count(*) FILTER (WHERE NOT b.is_compressed
                               OR pg_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) > 0
                               OR pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) > 1048576)
    INTO v_alle, v_offen
    FROM timescaledb_information.chunks b
    WHERE (b.hypertable_schema = s AND b.hypertable_name = 'archiv_stunde')
       OR (b.hypertable_schema, b.hypertable_name) IN (
            SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
            FROM timescaledb_information.continuous_aggregates c
            WHERE c.view_schema = s AND c.view_name = 'archiv_tag');
    -- 0.1.57: "wird noch nachgerechnet" genau dann, wenn auch der Job wartet (ein vollständiges Merker-Paar);
    -- ein einzelner übrig gebliebener Merker zählt nicht
    EXECUTE format($q$
        SELECT count(*) FILTER (WHERE name IN ('archiv_tag_arbeit_von', 'archiv_tag_arbeit_bis')) = 2
            OR count(*) FILTER (WHERE name IN ('archiv_tag_offen_von', 'archiv_tag_offen_bis')) = 2
        FROM %I.einstellung
    $q$, s) INTO v_wartet;
    IF v_offen = 0 AND v_wartet THEN
        -- 0.1.57: nicht "nichts offen" melden, solange noch nachgerechnet wird
        RAISE NOTICE 'Archiv: alle % Blöcke komprimiert, es wird aber noch nachgerechnet – der Job lzs_archiv_tag packt danach von selbst neu', v_alle;
    ELSIF v_offen = 0 THEN
        RAISE NOTICE 'Archiv: % von % Blöcken komprimiert – nichts offen', v_alle, v_alle;
    ELSIF v_wartet THEN
        RAISE NOTICE 'Archiv: % von % Blöcken noch offen – es wird noch nachgerechnet, der Job lzs_archiv_tag komprimiert danach von selbst', v_offen, v_alle;
    ELSE
        RAISE WARNING 'Archiv: % von % Blöcken NICHT komprimiert, obwohl nichts mehr nachzurechnen ist – bitte melden', v_offen, v_alle;
    END IF;
END $$;
SELECT CASE WHEN position('0.1.55b' IN p.prosrc) > 0 THEN 'lzs_archiv_tag auf dem Stand 0.1.55b'
            ELSE 'lzs_archiv_tag NICHT auf dem Stand 0.1.55b' END AS stand
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = :'schema' AND p.proname = 'lzs_archiv_tag'
UNION ALL
SELECT CASE WHEN position('0.1.57' IN p.prosrc) > 0 THEN 'archiv_importieren auf dem Stand 0.1.57'
            ELSE 'archiv_importieren NICHT auf dem Stand 0.1.57' END
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = :'schema' AND p.proname = 'archiv_importieren';

SELECT version, skript, eingespielt FROM schema_version ORDER BY version DESC LIMIT 1;
