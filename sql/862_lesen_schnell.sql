-- Langzeitspeicher (lzs) – 862: Verläufe schneller lesen (0.1.65)
--   sudo -u postgres psql -X -d lzs           -P pager=off -v schema=lzs      -f 862_lesen_schnell.sql
--   sudo -u postgres psql -X -d homeassistant -P pager=off -v schema=lzs_test -f 862_lesen_schnell.sql
--
-- Freiwillig und ohne neue Versionsnummer: Die Integration läuft mit und ohne. Kann mehrfach laufen, setzt 018 voraus und ändert
-- keine Messdaten. Was die Abfragen liefern, bleibt gleich: Das Skript vergleicht alt gegen neu an den eigenen Daten und bricht
-- ab, wenn sich etwas unterscheidet. Home Assistant läuft dabei weiter; beim Anlegen des Index warten Lieferungen ein paar Sekunden.
--
-- Gemessen an einer Datenbank in der Größe der echten (17 Mio. Rohzeilen, 2.250 Entitäten):
-- 1. ltss_kompat für eine Entität über mehr als zehn Tage las die 15-Minuten- und Stundenwerte ALLER Entitäten (30 Tage: 1 s und 166 MB
--    Zwischendateien, jetzt höchstens 20 ms; bei fünf Jahren Bestand ein Jahr 39 s, jetzt 60 ms). Die Sicht geht jetzt von der
--    Entität aus und liest nur deren Zeilen. Dafür dauert eine Abfrage über alle Entitäten auf einmal länger (eine Stunde: 40 → 190 ms).
-- 2. _luecken(), bisher vier Fünftel der Zeit jedes Aufrufs von werte():
--    a) Von einer Entität, die oft meldet, las sie jede Rohzeile des Zeitraums, um Ausfall-Markierungen zu finden und das Ende der
--       Ausfälle. Markierungen findet jetzt ein kleiner Index, und das Ende eines Ausfalls ist der erste gültige Wert danach.
--    b) Für „keine Daten“ las sie alle Lebenszeichen des Zeitraums (43.000 in 30 Tagen). Der nächtliche Job hält die Lücken ohnehin
--       fest und merkt sich jetzt, bis wohin. Gelesen wird nur noch, was danach kam.
--    c) PostgreSQL plante sie bei jedem Aufruf neu. Jetzt merkt es sich den Plan je Verbindung.
--    Dazu berichtigt der nächtliche Job festgehaltene Lücken, die keine waren (Lebenszeichen kam später an, Uhr von HA ging vor).
-- 3. werte() las für den letzten bekannten Wert vor dem Zeitraum alle Stundenwerte der Entität seit dem Start, mit jedem Jahr mehr
--    (die Suche in stufe_60 kann nicht beim ersten Treffer aufhören). Jetzt sucht sie zuerst zwei Tage zurück, dann 60, dann überall.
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 18 THEN
        RAISE EXCEPTION '018 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

-- Nur Ausfall-Markierungen (weder Zahl noch Text): im Lücken-Modus „verwerfen“ bleibt er leer. Eigene Transaktion, damit
-- Lieferungen nur so lange warten, wie er entsteht
CREATE INDEX IF NOT EXISTS messung_marken ON messung (entitaet_id, zeit) WHERE wert_num IS NULL AND wert_text IS NULL;

BEGIN;

-- Der Stand vorher, zum Vergleichen am Ende (nur in dieser Sitzung)
DO $$
DECLARE
    f text := pg_get_functiondef('_luecken(int, text, timestamptz, timestamptz)'::regprocedure);
    w text := pg_get_functiondef('werte(text, timestamptz, timestamptz, text, int)'::regprocedure);
BEGIN
    DROP FUNCTION IF EXISTS pg_temp._luecken_vorher(int, text, timestamptz, timestamptz);
    DROP FUNCTION IF EXISTS pg_temp.werte_vorher(text, timestamptz, timestamptz, text, int);
    DROP VIEW IF EXISTS pg_temp.ltss_vorher;
    EXECUTE regexp_replace(f, 'FUNCTION [^(]*\(', 'FUNCTION pg_temp._luecken_vorher(');
    EXECUTE regexp_replace(w, 'FUNCTION [^(]*\(', 'FUNCTION pg_temp.werte_vorher(');
    EXECUTE 'CREATE TEMP VIEW ltss_vorher AS ' || pg_get_viewdef('ltss_kompat'::regclass);
END $$;

-- ------------------------------------------------ Lücken festhalten: Stand 015, dazu bis wohin
CREATE OR REPLACE FUNCTION _luecken_festschreiben()
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_n bigint;
BEGIN
    -- 862: Eine festgehaltene Lücke, in die ein Lebenszeichen fällt, war keine: Es kam erst nach dem nächtlichen Lauf an, oder die Uhr
    -- von HA ging vor. Vorher blieb sie für immer stehen, obwohl alle Werte da sind
    DELETE FROM luecke u
    WHERE EXISTS (SELECT 1 FROM lieferung l WHERE l.zeilen_soll = 0 AND l.von < u.ende AND l.bis > u.beginn);
    -- luecken_bis = Ende des letzten Lebenszeichens, das hier mitzählte. Alles in einer Anweisung: Ein Lebenszeichen, das gerade
    -- dazukommt, zählt für beides oder für keines. Was in der Zukunft liegt, zählt noch nicht
    WITH l AS MATERIALIZED (
        SELECT l.von, l.bis FROM lieferung l WHERE l.zeilen_soll = 0 AND l.von <= now()
    ), marke AS (
        INSERT INTO einstellung (name, wert)
        SELECT 'luecken_bis', max(l.bis)::text FROM l WHERE l.bis <= now() HAVING max(l.bis) IS NOT NULL
        ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert
    )
    INSERT INTO luecke (beginn, ende)
    SELECT x.bis_vorher, x.von
    FROM (
        SELECT l.von, max(l.bis) OVER (ORDER BY l.von ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS bis_vorher
        FROM l
    ) x
    WHERE x.von > x.bis_vorher + INTERVAL '5 minutes'
      AND x.bis_vorher >= start_neu()       -- davor gab es lzs nicht: Die Uhr von HA ging nach
    ON CONFLICT (beginn) DO NOTHING;
    GET DIAGNOSTICS v_n = ROW_COUNT;
    RETURN v_n;
END
$$;

-- ------------------------------------------------ Lücken einer Entität: dieselben Regeln wie in 018
CREATE OR REPLACE FUNCTION _luecken(p_id int, p_entity text, p_von timestamptz, p_bis timestamptz)
RETURNS TABLE (beginn timestamptz, ende timestamptz, status text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
SET plan_cache_mode TO force_generic_plan
AS $$
#variable_conflict use_column
DECLARE
    v_rb    timestamptz;      -- Einträge der Fehler-Entitäten: davor in roh_behalten, danach in messung
    v_lb    timestamptz;      -- bis hierhin stehen alle Lücken in luecke
    v_f     int[];            -- Nummern der Fehler-Entitäten dieser Entität
    v_aus   timestamptz[];    -- gemeldet „ausgefallen“: im Zeitraum, dazu der jüngste Stand davor
    v_an    timestamptz[];    -- gemeldet „gültig“
    v_viele boolean;
BEGIN
    v_rb := coalesce((SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'roh_behalten_bis'), '-infinity');
    v_lb := coalesce((SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'luecken_bis'), '-infinity');

    -- Fehler-Entitäten zu allen Namen der Basis-ID (kanonisch, jeder Alias, der übergebene Name), auch wenn der Fehlername selbst
    -- nur noch als Alias existiert
    WITH n AS (
        SELECT k.entity_id || '#f1g' AS name FROM entitaet k WHERE k.id = p_id
        UNION SELECT a.alias || '#f1g' FROM entitaet_alias a WHERE a.entitaet_id = p_id
        UNION SELECT p_entity || '#f1g'
    )
    SELECT coalesce(array_agg(x.id), '{}') INTO v_f
    FROM (SELECT e.id FROM entitaet e JOIN n ON e.entity_id = n.name
          UNION SELECT a.entitaet_id FROM entitaet_alias a JOIN n ON a.alias = n.name) x;

    SELECT coalesce(array_agg(x.zeit) FILTER (WHERE x.aus), '{}'), coalesce(array_agg(x.zeit) FILTER (WHERE NOT x.aus), '{}')
    INTO v_aus, v_an
    FROM (
        -- Fehler-Entitäten, je Nummer über den Index (entitaet_id, zeit); OFFSET 0 hält die Unterabfrage zusammen (0.1.54b)
        SELECT y.zeit, y.aus FROM unnest(v_f) f(id) CROSS JOIN LATERAL (
            SELECT m.zeit, m.wert_num > 0 AS aus FROM messung m
            WHERE m.entitaet_id = f.id AND m.zeit >= greatest(v_rb, p_von) AND m.zeit < p_bis AND m.wert_num IS NOT NULL
            OFFSET 0) y
        UNION ALL
        SELECT r.zeit, r.wert_num > 0 FROM roh_behalten r
        WHERE r.entitaet_id = ANY (v_f) AND r.zeit >= p_von AND r.zeit < p_bis AND r.wert_num IS NOT NULL
        UNION ALL
        -- Ausfall-Markierungen in den Rohdaten (Lücken-Modus null/übergang). Steht zum selben Zeitpunkt auch ein gültiger Eintrag
        -- der Entität, gilt der gültige (0.1.51)
        SELECT m.zeit, true FROM messung m
        WHERE m.entitaet_id = p_id AND m.zeit >= p_von AND m.zeit < p_bis AND m.wert_num IS NULL AND m.wert_text IS NULL
          AND NOT EXISTS (SELECT 1 FROM messung m3
                          WHERE m3.entitaet_id = p_id AND m3.zeit = m.zeit AND (m3.wert_num IS NOT NULL OR m3.wert_text IS NOT NULL))
        UNION ALL
        -- 018: festgehaltene Markierungs-Ausfälle (ihre Rohzeilen sind gelöscht): Beginn und Ende
        SELECT a.beginn, true FROM ausfall_marke a WHERE a.entitaet_id = p_id AND a.beginn >= p_von AND a.beginn < p_bis
        UNION ALL
        SELECT a.ende, false FROM ausfall_marke a WHERE a.entitaet_id = p_id AND a.ende >= p_von AND a.ende < p_bis
        UNION ALL
        -- der jüngste Stand vor dem Zeitraum; mehrere Meldungen zum selben Zeitpunkt: Ausfall gewinnt
        (SELECT v.zeit, v.aus FROM (
            (SELECT y.zeit, y.aus FROM unnest(v_f) f(id) CROSS JOIN LATERAL (
                 SELECT m.zeit, m.wert_num > 0 AS aus FROM messung m
                 WHERE m.entitaet_id = f.id AND m.zeit >= v_rb AND m.zeit < p_von AND m.wert_num IS NOT NULL
                 ORDER BY m.zeit DESC, (m.wert_num > 0) DESC LIMIT 1) y
             ORDER BY y.zeit DESC, y.aus DESC LIMIT 1)
            UNION ALL
            -- roh_behalten: „größtes Paar (Nummer, Zeit) unter (Nummer, p_von)“ liest nur eine Zeile (0.1.54b)
            (SELECT y.zeit, y.aus FROM unnest(v_f) f(id) CROSS JOIN LATERAL (
                 SELECT z.zeit, (SELECT bool_or(r2.wert_num > 0) FROM roh_behalten r2
                                 WHERE r2.entitaet_id = f.id AND r2.zeit = z.zeit AND r2.wert_num IS NOT NULL) AS aus
                 FROM (SELECT r.entitaet_id, r.zeit FROM roh_behalten r
                       WHERE (r.entitaet_id, r.zeit) < (f.id, p_von) AND r.wert_num IS NOT NULL
                       ORDER BY r.entitaet_id DESC, r.zeit DESC LIMIT 1) z
                 WHERE z.entitaet_id = f.id) y
             ORDER BY y.zeit DESC, y.aus DESC LIMIT 1)
            UNION ALL
            (SELECT m.zeit, (m.wert_num IS NULL AND m.wert_text IS NULL) FROM messung m
             WHERE m.entitaet_id = p_id AND m.zeit < p_von
             ORDER BY m.zeit DESC, (m.wert_num IS NULL AND m.wert_text IS NULL) ASC LIMIT 1)
            UNION ALL
            (SELECT a.beginn, true FROM ausfall_marke a WHERE a.entitaet_id = p_id AND a.beginn < p_von ORDER BY a.beginn DESC LIMIT 1)
            UNION ALL
            (SELECT a.ende, false FROM ausfall_marke a WHERE a.entitaet_id = p_id AND a.ende < p_von ORDER BY a.ende DESC LIMIT 1)
         ) v ORDER BY v.zeit DESC, v.aus DESC LIMIT 1)
    ) x;

    -- 862: Ein gültiger Wert der Entität beendet einen Ausfall. Kam seit der letzten Meldung schon einer, ändert ein weiterer nichts
    -- mehr. Es genügt also der erste nach jeder Meldung; nur bei sehr vielen Meldungen geht es schneller, alle zu lesen
    v_viele := cardinality(v_aus) > 500;
    IF cardinality(v_aus) > 0 THEN
        v_an := v_an || ARRAY(
            SELECT y.zeit FROM (SELECT DISTINCT u.t FROM unnest(v_aus) u(t) WHERE NOT v_viele) u CROSS JOIN LATERAL (
                SELECT m.zeit FROM messung m
                WHERE m.entitaet_id = p_id AND m.zeit > u.t AND m.zeit >= p_von AND m.zeit < p_bis
                  AND (m.wert_num IS NOT NULL OR m.wert_text IS NOT NULL)
                ORDER BY m.zeit LIMIT 1) y
            UNION ALL
            SELECT m.zeit FROM messung m
            WHERE v_viele AND m.entitaet_id = p_id AND m.zeit >= p_von AND m.zeit < p_bis
              AND (m.wert_num IS NOT NULL OR m.wert_text IS NOT NULL));
    ELSE
        v_an := '{}';
    END IF;

    RETURN QUERY
    WITH ev AS (
        SELECT u.t AS zeit, true AS aus FROM unnest(v_aus) u(t)
        UNION ALL
        SELECT u.t, false FROM unnest(v_an) u(t)
        -- Vorrangregel: mehrere Meldungen zum selben Zeitpunkt -> Ausfall gewinnt (false vor true)
    ), w AS (
        SELECT zeit, aus, lag(aus) OVER (ORDER BY zeit, aus) AS vorher FROM ev
    ), wechsel AS (
        SELECT zeit, aus FROM w WHERE aus IS DISTINCT FROM coalesce(vorher, false)
    ), aus AS (
        SELECT zeit AS beginn, lead(zeit) OVER (ORDER BY zeit) AS ende, aus FROM wechsel
    ), lz AS (
        -- Lebenszeichen ab dem letzten vor (p_von - 1 Tag), über den Teilindex in Zeitreihenfolge. 862: höchstens ab einem Tag vor
        -- luecken_bis; dafür steht dieser Zeitpunkt selbst als Lebenszeichen da
        SELECT l.von, l.bis FROM lieferung l
        WHERE l.zeilen_soll = 0 AND l.von < p_bis
          AND l.von >= greatest(v_lb - INTERVAL '1 day',
                                coalesce((SELECT max(l2.von) FROM lieferung l2
                                          WHERE l2.zeilen_soll = 0 AND l2.von < p_von - INTERVAL '1 day'),
                                         p_von - INTERVAL '1 day'))
        UNION ALL
        SELECT v_lb, v_lb WHERE v_lb > '-infinity' AND v_lb < p_bis
    ), lo AS (
        SELECT von, max(bis) OVER (ORDER BY von ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS bis_vorher FROM lz
    )
    SELECT a.beginn, a.ende, 'ausfall'::text FROM aus a
    WHERE a.aus AND coalesce(a.ende, 'infinity') > p_von
    UNION
    -- Lücke in der Lebenszeichen-Kette (das Lebenszeichen davor ist der Beleg)
    SELECT lo.bis_vorher, lo.von, 'keine_daten' FROM lo
    WHERE lo.von > lo.bis_vorher + INTERVAL '5 minutes' AND lo.von > p_von AND lo.von > v_lb
    UNION
    -- offene Lücke am Ende: letztes Lebenszeichen zu lange her. 017: nicht, wenn sie schon mit ihrem Ende festgehalten ist
    SELECT x.bis, NULL::timestamptz, 'keine_daten'
    FROM (SELECT max(lz.bis) AS bis FROM lz) x
    WHERE x.bis < least(p_bis, now()) - INTERVAL '5 minutes'
      AND NOT EXISTS (SELECT 1 FROM luecke u WHERE u.beginn = x.bis)
    UNION
    -- 015: festgehaltene Lücken
    SELECT u.beginn, u.ende, 'keine_daten' FROM luecke u
    WHERE u.ende > p_von AND u.beginn < p_bis;
END
$$;

-- ------------------------------------------------ werte(): wie in 018, nur die Suche nach dem letzten bekannten Wert ist begrenzt
DO $$
DECLARE
    c_name  CONSTANT regprocedure := 'werte(text, timestamptz, timestamptz, text, int)'::regprocedure;
    c_paare CONSTANT text[] := ARRAY[
        ['    r        record;\nBEGIN\n',
         '    r        record;\n    v_weit   interval;             -- 862: so weit zurück wird der letzte bekannte Wert gesucht\nBEGIN\n'],
        ['    -- Letzter bekannter Wert vor dem ersten Raster\n',
         '    -- Letzter bekannter Wert vor dem ersten Raster. 862: erst zwei Tage zurück, dann 60, dann überall\n'
         '    FOREACH v_weit IN ARRAY ARRAY[INTERVAL ''2 days'', INTERVAL ''60 days'', INTERVAL ''1000 years''] LOOP\n'],
        ['s.entitaet_id = v_id AND s.zeit < v_start\n', 's.entitaet_id = v_id AND s.zeit < v_start AND s.zeit >= v_start - v_weit\n'],
        ['s.zeit + INTERVAL ''1 hour'' <= v_start\n', 's.zeit <= v_start - INTERVAL ''1 hour'' AND s.zeit >= v_start - v_weit\n'],
        ['a.zeit + INTERVAL ''1 hour'' <= v_start\n', 'a.zeit <= v_start - INTERVAL ''1 hour'' AND a.zeit >= v_start - v_weit\n'],
        ['    ) x ORDER BY x.zeit DESC LIMIT 1;\n', '    ) x ORDER BY x.zeit DESC LIMIT 1;\n    EXIT WHEN FOUND;\n    END LOOP;\n']];
    v_text  text := pg_get_functiondef(c_name);
    v_alt   text;
BEGIN
    IF strpos(v_text, 'v_weit') > 0 THEN
        RETURN;                     -- steht schon so da
    END IF;
    FOR i IN 1 .. array_length(c_paare, 1) LOOP
        v_alt := replace(c_paare[i][1], '\n', E'\n');
        IF length(v_text) - length(replace(v_text, v_alt, '')) <> length(v_alt) THEN
            RAISE EXCEPTION 'werte() ist nicht die aus 018 (Stelle % passt nicht) – nichts geändert', i;
        END IF;
        v_text := replace(v_text, v_alt, replace(c_paare[i][2], '\n', E'\n'));
    END LOOP;
    EXECUTE v_text;
END $$;
-- Auch ihre Abfragen plant PostgreSQL jetzt nur noch einmal je Verbindung
ALTER FUNCTION werte(text, timestamptz, timestamptz, text, int) SET plan_cache_mode TO force_generic_plan;

-- ------------------------------------------------ ltss_kompat: gleiche Quellen, Grenzen und Werte wie in 009
CREATE OR REPLACE VIEW ltss_kompat AS
SELECT x.zeit AS time, e.entity_id, x.state, x.attributes
FROM entitaet e
CROSS JOIN LATERAL (
    SELECT m.zeit, coalesce(m.wert_num::text, m.wert_text) AS state, a.attribute AS attributes
    FROM messung m
    LEFT JOIN attribut_satz a ON a.id = m.attribut_id
    WHERE m.entitaet_id = e.id AND m.zeit >= date_trunc('hour', now() - INTERVAL '10 days')
    UNION ALL
    SELECT s.zeit,
           coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter
                          ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END)::text,
                    s.letzter_text),
           NULL::jsonb
    FROM stufe_15 s
    LEFT JOIN zeitmittel_15 z ON z.entitaet_id = e.id AND z.zeit = s.zeit
    WHERE s.entitaet_id = e.id AND s.zeit < date_trunc('hour', now() - INTERVAL '10 days')
      AND s.zeit >= date_trunc('hour', now() - INTERVAL '30 days')
    UNION ALL
    SELECT s.zeit,
           coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter
                          ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END)::text,
                    s.letzter_text),
           NULL::jsonb
    FROM stufe_60 s
    LEFT JOIN zeitmittel_60 z ON z.entitaet_id = e.id AND z.zeit = s.zeit
    WHERE s.entitaet_id = e.id AND s.zeit < date_trunc('hour', now() - INTERVAL '30 days')
      AND s.zeit > start_neu() - INTERVAL '1 hour'          -- so geschrieben nutzt die Bedingung den Index
    UNION ALL
    SELECT a.zeit,
           coalesce((CASE WHEN e.art = 'letzter' THEN a.letzter ELSE a.summe / nullif(a.anzahl, 0) END)::text, a.letzter_text),
           NULL::jsonb
    FROM archiv_stunde a
    WHERE a.entitaet_id = e.id AND a.zeit <= start_neu() - INTERVAL '1 hour'
) x;

-- Härtung und Rechte wie in 018
ALTER FUNCTION _luecken(int, text, timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION _luecken(int, text, timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _luecken_festschreiben() FROM PUBLIC;

-- Die Lücken bis jetzt festhalten (sonst geschähe es erst heute Nacht), dann gilt für den Vergleich schon die kurze Kette
SELECT _luecken_festschreiben() AS "neu festgehaltene Lücken";

-- ------------------------------------------------ alt gegen neu an den eigenen Daten, sonst Abbruch
DO $$
DECLARE
    v_e    text[];
    v_n    bigint;
    v_z    bigint;
    v_alt  interval := '0';
    v_neu  interval := '0';
    v_bsp  text;
    t0     timestamptz;
    f      record;
BEGIN
    -- Stichprobe: Entitäten mit den jüngsten Ausfällen, mit Markierungen, die lebhaftesten und ein paar beliebige
    SELECT array_agg(DISTINCT x.n) INTO v_e FROM (
        (SELECT left(e.entity_id, -4) AS n FROM letzter_wert l JOIN entitaet e ON e.id = l.entitaet_id
         WHERE right(e.entity_id, 4) = '#f1g' ORDER BY l.zeit DESC LIMIT 6)
        UNION ALL (SELECT e.entity_id FROM ausfall_marke a JOIN entitaet e ON e.id = a.entitaet_id GROUP BY 1 ORDER BY max(a.beginn) DESC LIMIT 3)
        UNION ALL (SELECT e.entity_id FROM letzter_wert l JOIN entitaet e ON e.id = l.entitaet_id
                   WHERE right(e.entity_id, 4) <> '#f1g' ORDER BY l.zeit DESC LIMIT 4)
        UNION ALL (SELECT e.entity_id FROM entitaet e WHERE right(e.entity_id, 4) <> '#f1g' ORDER BY md5(e.entity_id) LIMIT 4)) x;
    v_e := coalesce(v_e, '{}');
    v_n := 0;
    FOR f IN SELECT * FROM (VALUES (INTERVAL '1 hour', INTERVAL '0'), (INTERVAL '1 day', INTERVAL '0'), (INTERVAL '30 days', INTERVAL '0'),
                                   (INTERVAL '5 days', INTERVAL '3 days'), (INTERVAL '12 days', INTERVAL '9 days')) w(von, bis) LOOP
        t0 := clock_timestamp();
        PERFORM count(*) FROM unnest(v_e) n, LATERAL pg_temp._luecken_vorher(entitaet_nummer(n), n, now() - f.von, now() - f.bis);
        v_alt := v_alt + (clock_timestamp() - t0);
        t0 := clock_timestamp();
        PERFORM count(*) FROM unnest(v_e) n, LATERAL _luecken(entitaet_nummer(n), n, now() - f.von, now() - f.bis);
        v_neu := v_neu + (clock_timestamp() - t0);
        -- in einer Anweisung: Was HA gerade schreibt, sehen beide oder keine
        WITH a AS MATERIALIZED (SELECT n, l.* FROM unnest(v_e) n, LATERAL pg_temp._luecken_vorher(entitaet_nummer(n), n, now() - f.von, now() - f.bis) l),
             b AS MATERIALIZED (SELECT n, l.* FROM unnest(v_e) n, LATERAL _luecken(entitaet_nummer(n), n, now() - f.von, now() - f.bis) l)
        SELECT (SELECT count(*) FROM a), (SELECT string_agg(d::text, ' // ') FROM (
                   (SELECT 'nur alt', a.* FROM a EXCEPT ALL SELECT 'nur alt', b.* FROM b) UNION ALL
                   (SELECT 'nur neu', b.* FROM b EXCEPT ALL SELECT 'nur neu', a.* FROM a)) d) INTO v_z, v_bsp;
        IF v_bsp IS NOT NULL THEN
            RAISE EXCEPTION '_luecken() weicht ab – nichts geändert. Zeitraum % bis % zurück: %', f.von, f.bis, left(v_bsp, 1500);
        END IF;
        v_n := v_n + v_z;
    END LOOP;
    RAISE NOTICE 'Lücken: % Entitäten in fünf Zeiträumen gleich (% Lücken und Ausfälle). Vorher % ms, jetzt % ms', cardinality(v_e), v_n,
        round((extract(epoch FROM v_alt) * 1000)::numeric), round((extract(epoch FROM v_neu) * 1000)::numeric);

    -- werte() mit beiden Fassungen über dieselben Zeiträume, dazu der Beginn der Aufzeichnung (dort gibt es davor nur Altdaten)
    v_alt := '0'; v_neu := '0'; v_n := 0;
    FOR f IN SELECT now() - w.von AS von, now() - w.bis AS bis, w.stufe, w.punkte
             FROM (VALUES (INTERVAL '6 hours', INTERVAL '0', NULL, 400), (INTERVAL '7 days', INTERVAL '0', NULL, 400),
                          (INTERVAL '40 days', INTERVAL '0', '60', NULL), (INTERVAL '4 days', INTERVAL '3 days', '15', NULL),
                          (now() - start_neu() + INTERVAL '3 days', now() - start_neu() - INTERVAL '3 days', 'tag', NULL),
                          (now() - start_neu() - INTERVAL '1 day', now() - start_neu() - INTERVAL '2 days', '60', NULL)) w(von, bis, stufe, punkte) LOOP
        t0 := clock_timestamp();
        PERFORM count(*) FROM unnest(v_e) n, LATERAL pg_temp.werte_vorher(n, f.von, f.bis, f.stufe, f.punkte);
        v_alt := v_alt + (clock_timestamp() - t0);
        t0 := clock_timestamp();
        PERFORM count(*) FROM unnest(v_e) n, LATERAL werte(n, f.von, f.bis, f.stufe, f.punkte);
        v_neu := v_neu + (clock_timestamp() - t0);
        WITH a AS MATERIALIZED (SELECT n, x.* FROM unnest(v_e) n, LATERAL pg_temp.werte_vorher(n, f.von, f.bis, f.stufe, f.punkte) x),
             b AS MATERIALIZED (SELECT n, x.* FROM unnest(v_e) n, LATERAL werte(n, f.von, f.bis, f.stufe, f.punkte) x)
        SELECT (SELECT count(*) FROM a), (SELECT string_agg(d::text, ' // ') FROM (SELECT * FROM (
                   (SELECT 'nur alt', a.* FROM a EXCEPT ALL SELECT 'nur alt', b.* FROM b) UNION ALL
                   (SELECT 'nur neu', b.* FROM b EXCEPT ALL SELECT 'nur neu', a.* FROM a)) d1 LIMIT 5) d) INTO v_z, v_bsp;
        IF v_bsp IS NOT NULL THEN
            RAISE EXCEPTION 'werte() weicht ab – nichts geändert. % bis %, Stufe %: %', f.von, f.bis, f.stufe, left(v_bsp, 1500);
        END IF;
        v_n := v_n + v_z;
    END LOOP;
    RAISE NOTICE 'werte(): % Zeilen in sechs Zeiträumen gleich. Vorher % ms, jetzt % ms', v_n,
        round((extract(epoch FROM v_alt) * 1000)::numeric), round((extract(epoch FROM v_neu) * 1000)::numeric);

    v_alt := '0'; v_neu := '0'; v_n := 0;
    FOR f IN SELECT now() - w.von AS von, now() - w.bis AS bis
             FROM (VALUES (INTERVAL '1 day', INTERVAL '0'), (INTERVAL '11 days', INTERVAL '9 days'), (INTERVAL '31 days', INTERVAL '29 days'),
                          (now() - start_neu() + INTERVAL '1 day', now() - start_neu() - INTERVAL '1 day')) w(von, bis) LOOP
        t0 := clock_timestamp();
        PERFORM count(x.state) FROM pg_temp.ltss_vorher x WHERE x.entity_id = ANY (v_e) AND x.time >= f.von AND x.time < f.bis;
        v_alt := v_alt + (clock_timestamp() - t0);
        t0 := clock_timestamp();
        PERFORM count(x.state) FROM ltss_kompat x WHERE x.entity_id = ANY (v_e) AND x.time >= f.von AND x.time < f.bis;
        v_neu := v_neu + (clock_timestamp() - t0);
        WITH a AS MATERIALIZED (SELECT x.time, x.entity_id, x.state, x.attributes FROM pg_temp.ltss_vorher x WHERE x.entity_id = ANY (v_e) AND x.time >= f.von AND x.time < f.bis),
             b AS MATERIALIZED (SELECT x.time, x.entity_id, x.state, x.attributes FROM ltss_kompat x WHERE x.entity_id = ANY (v_e) AND x.time >= f.von AND x.time < f.bis)
        SELECT (SELECT count(*) FROM a), (SELECT string_agg(d::text, ' // ') FROM (SELECT * FROM (
                   (SELECT 'nur alt', a.* FROM a EXCEPT ALL SELECT 'nur alt', b.* FROM b) UNION ALL
                   (SELECT 'nur neu', b.* FROM b EXCEPT ALL SELECT 'nur neu', a.* FROM a)) d1 LIMIT 5) d) INTO v_z, v_bsp;
        IF v_bsp IS NOT NULL THEN
            RAISE EXCEPTION 'ltss_kompat weicht ab – nichts geändert. % bis %: %', f.von, f.bis, left(v_bsp, 1500);
        END IF;
        v_n := v_n + v_z;
    END LOOP;
    RAISE NOTICE 'ltss_kompat: % Zeilen in vier Zeiträumen gleich. Vorher % ms, jetzt % ms', v_n,
        round((extract(epoch FROM v_alt) * 1000)::numeric), round((extract(epoch FROM v_neu) * 1000)::numeric);
END $$;
DROP FUNCTION pg_temp._luecken_vorher(int, text, timestamptz, timestamptz);
DROP FUNCTION pg_temp.werte_vorher(text, timestamptz, timestamptz, text, int);
DROP VIEW pg_temp.ltss_vorher;
COMMIT;
\echo '== 862 eingespielt'
