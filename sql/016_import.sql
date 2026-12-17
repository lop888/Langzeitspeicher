-- Langzeitspeicher (lzs) – Import aus dem HA-Recorder (Integration 0.1.45)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 016_import.sql
--
-- Setzt 015 voraus. Kann gefahrlos mehrfach laufen. Ändert und löscht keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.45 einspielen (kennt Schema-Version 16), dann dieses Skript.
-- 0.1.47 (17.12.2026): Job lzs_archiv_tag übernimmt die Merker vor dem Nachrechnen (siehe dort).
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
BEGIN
    IF to_regclass(format('%I.archiv_tag', s)) IS NULL THEN
        RAISE EXCEPTION 'lzs_archiv_tag: %.archiv_tag fehlt', s;
    END IF;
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
    IF v_von_txt IS NULL OR v_bis_txt IS NULL THEN
        -- nichts zu tun; ein einzelner Merker (Überbleibsel aus der Fassung vor 0.1.47) wartet auf
        -- den nächsten Import, der sein Gegenstück anlegt
        RETURN;
    END IF;
    v_von := (date_trunc('day', v_von_txt::timestamptz AT TIME ZONE 'Europe/Berlin') - INTERVAL '1 day')
             AT TIME ZONE 'Europe/Berlin';
    v_bis := (date_trunc('day', v_bis_txt::timestamptz AT TIME ZONE 'Europe/Berlin') + INTERVAL '2 days')
             AT TIME ZONE 'Europe/Berlin';
    -- Je Lauf höchstens 31 Tage (ein Import über Jahre wird in Etappen nachgerechnet, statt den
    -- db-server mit einer riesigen Aktualisierung zu blockieren)
    v_ende := least(v_bis, ((v_von AT TIME ZONE 'Europe/Berlin') + INTERVAL '31 days') AT TIME ZONE 'Europe/Berlin');
    COMMIT;   -- Übernahme festschreiben; refresh_continuous_aggregate darf nicht in einer offenen Transaktion laufen
    CALL refresh_continuous_aggregate(format('%I.archiv_tag', s)::regclass, v_von, v_ende);
    IF v_ende >= v_bis THEN
        EXECUTE format('DELETE FROM %I.einstellung WHERE name IN (%L, %L)',
                       s, 'archiv_tag_arbeit_von', 'archiv_tag_arbeit_bis');
    ELSE
        -- weiter ab v_ende (der nächste Lauf vereint das mit inzwischen neuen Merkern)
        EXECUTE format('UPDATE %I.einstellung SET wert = %L WHERE name = %L',
                       s, v_ende::text, 'archiv_tag_arbeit_von');
    END IF;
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
COMMIT;

-- Job außerhalb der Transaktion anlegen (einmal)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_name = 'lzs_archiv_tag' AND proc_schema = current_schema()) THEN
        PERFORM add_job(format('%I.lzs_archiv_tag', current_schema())::regproc, INTERVAL '1 hour',
                        config => jsonb_build_object('schema', current_schema()),
                        initial_start => date_trunc('hour', now()) + INTERVAL '1 hour 37 minutes');
    END IF;
END $$;

SELECT version, skript, eingespielt FROM schema_version ORDER BY version DESC LIMIT 1;
