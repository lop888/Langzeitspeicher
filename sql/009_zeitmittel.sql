-- Langzeitspeicher (lzs) – zeitgewichtete Mittelwerte (Zeitmittel)
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 009_zeitmittel.sql
--
-- Setzt 008 voraus. Kann gefahrlos mehrfach laufen. Löscht keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.16 einspielen (kennt Schema-Version 9),
-- dann dieses Skript.
--
-- Hintergrund (Vergleich mit LTSS am 27.11.2026): Die Stufen bilden den Mittelwert über
-- die gespeicherten Wertwechsel (summe/anzahl). Ein Wert, der lange gleich bleibt, ist
-- eine einzige Zeile, eine unruhige Phase sind hundert – sie zählt viel zu stark.
-- Haushaltsverbrauch 13–14 Uhr: Wechsel-Mittel 2.501 W, zeitgewichtet richtig 1.438 W.
--
-- Neu:
-- 1. Tabellen zeitmittel_15, zeitmittel_60, zeitmittel_tag: je Raster und Entität
--    integral (Wert × Sekunden) und dauer (Sekunden mit gültigem Wert).
--    Mittelwert = integral / dauer. Jeder Wert gilt bis zum nächsten Eintrag; eine
--    Lücken-Markierung (NULL) oder ein Text beendet die Gültigkeit. Den Wert vor dem
--    Raster liefert die letzte Rohzeile davor (sonst stufe_60.letzter).
--    Eine Zeile gibt es nur für Raster, in denen die Entität mindestens einen Eintrag
--    hat (wie bei den Stufen); sie deckt dann das ganze Raster ab.
-- 2. Job lzs_zeitmittel (alle 15 min): rechnet abgeschlossene Raster; Nachlieferungen
--    erkennt er am Lieferprotokoll (lieferung.von) und rechnet ab dort neu.
-- 3. lzs_aufraeumen löscht Rohdaten erst, wenn ihre Zeitmittel berechnet sind.
-- 4. werte() und ltss_kompat liefern für Art "mittel" das Zeitmittel (für das noch
--    offene, jüngste Raster weiter den bisherigen Mittelwert, bis der Job es rechnet).
-- Unverändert: Anzahl, Summe, letzter Wert, Zählerstände, Art "letzter".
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 8 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION '008 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

-- ------------------------------------------------------------ 1. Tabellen

CREATE TABLE IF NOT EXISTS zeitmittel_15 (
    zeit        timestamptz NOT NULL,       -- Rasterbeginn
    entitaet_id int NOT NULL,
    integral    double precision NOT NULL,  -- Σ Wert × Sekunden
    dauer       double precision NOT NULL   -- Sekunden mit gültigem Wert
);
CREATE TABLE IF NOT EXISTS zeitmittel_60 (LIKE zeitmittel_15);
CREATE TABLE IF NOT EXISTS zeitmittel_tag (LIKE zeitmittel_15);

SELECT create_hypertable('zeitmittel_15',  by_range('zeit', INTERVAL '7 days'),   if_not_exists => true);
SELECT create_hypertable('zeitmittel_60',  by_range('zeit', INTERVAL '3 months'), if_not_exists => true);
SELECT create_hypertable('zeitmittel_tag', by_range('zeit', INTERVAL '1 year'),   if_not_exists => true);
CREATE UNIQUE INDEX IF NOT EXISTS zeitmittel_15_ent_zeit  ON zeitmittel_15  (entitaet_id, zeit);
CREATE UNIQUE INDEX IF NOT EXISTS zeitmittel_60_ent_zeit  ON zeitmittel_60  (entitaet_id, zeit);
CREATE UNIQUE INDEX IF NOT EXISTS zeitmittel_tag_ent_zeit ON zeitmittel_tag (entitaet_id, zeit);

-- Kompression erst nach dem Neuberechnungs-Fenster (Nachlieferungen bis 8 Tage)
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN SELECT * FROM (VALUES ('zeitmittel_15', INTERVAL '10 days'),
                                   ('zeitmittel_60', INTERVAL '3 months'),
                                   ('zeitmittel_tag', INTERVAL '1 year')) v(t, nach)
    LOOP
        -- nur beim ersten Mal: mit schon komprimierten Chunks lehnt TimescaleDB das ab
        IF NOT (SELECT h.compression_enabled FROM timescaledb_information.hypertables h
                WHERE h.hypertable_schema = current_schema() AND h.hypertable_name = r.t) THEN
            EXECUTE format('ALTER TABLE %I SET (timescaledb.compress, timescaledb.compress_segmentby = ''entitaet_id'',
                            timescaledb.compress_orderby = ''zeit'')', r.t);
        END IF;
        PERFORM remove_compression_policy(r.t::regclass, if_exists => true);
        PERFORM add_compression_policy(r.t::regclass, compress_after => r.nach);
    END LOOP;
END $$;

-- Wasserstände in einstellung: zm_15, zm_60, zm_tag = bis wohin (exklusiv) jede Stufe
-- gerechnet ist; zm_lieferung_seit = letzter Lauf. Fehlt eine Zeile, ist noch nichts
-- gerechnet (einstellung.wert darf nicht leer sein; der Job legt die Zeilen an).

-- ------------------------------------------------------------ 2. Berechnung

-- Rasterbeginn einer Stufe ('15', '60', 'tag'; Tag nach Berliner Zeit).
-- Ohne eigenen Suchpfad, damit PostgreSQL sie einbetten kann (läuft je Rohzeile);
-- alle Aufrufer setzen den Suchpfad des Schemas.
CREATE OR REPLACE FUNCTION _zm_raster(p_stufe text, ts timestamptz)
RETURNS timestamptz
LANGUAGE sql STABLE
AS $$
    SELECT CASE p_stufe
        WHEN '15' THEN time_bucket(INTERVAL '15 minutes', ts)
        WHEN '60' THEN time_bucket(INTERVAL '1 hour', ts)
        ELSE time_bucket(INTERVAL '1 day', ts, 'Europe/Berlin')
    END
$$;

-- Rasterende (Tag: 23/24/25 Stunden)
CREATE OR REPLACE FUNCTION _zm_ende(p_stufe text, r timestamptz)
RETURNS timestamptz
LANGUAGE sql STABLE
AS $$
    SELECT CASE p_stufe
        WHEN '15' THEN r + INTERVAL '15 minutes'
        WHEN '60' THEN r + INTERVAL '1 hour'
        ELSE tag_ende(r)
    END
$$;

-- Zeitmittel einer Stufe für [p_von, p_bis) neu rechnen (Grenzen auf Rasterbeginn).
-- Löscht die Zeilen des Zeitraums und schreibt sie neu; Ergebnis = geschriebene Zeilen.
CREATE OR REPLACE FUNCTION _zeitmittel_rechnen(p_stufe text, p_von timestamptz, p_bis timestamptz)
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
SET timezone TO 'Europe/Berlin'   -- Tagesraster: generate_series springt Kalendertage
AS $$
DECLARE
    v_tab  text := 'zeitmittel_' || p_stufe;
    v_takt interval := CASE p_stufe WHEN '15' THEN INTERVAL '15 minutes'
                                    WHEN '60' THEN INTERVAL '1 hour' ELSE INTERVAL '1 day' END;
    v_n    bigint;
BEGIN
    IF p_stufe NOT IN ('15', '60', 'tag') THEN
        RAISE EXCEPTION 'Unbekannte Stufe %', p_stufe;
    END IF;
    IF p_von <> _zm_raster(p_stufe, p_von) OR p_bis <> _zm_raster(p_stufe, p_bis) THEN
        RAISE EXCEPTION '_zeitmittel_rechnen: % bis % liegt nicht auf Rastergrenzen der Stufe %',
            p_von, p_bis, p_stufe;
    END IF;
    EXECUTE format('DELETE FROM %I WHERE zeit >= $1 AND zeit < $2', v_tab) USING p_von, p_bis;
    IF p_von >= p_bis THEN
        RETURN 0;
    END IF;
    EXECUTE format($q$
        WITH pts AS (
            SELECT m.entitaet_id AS e, m.zeit AS t, m.wert_num AS v, 1 AS k
            FROM messung m
            WHERE m.zeit >= $1 AND m.zeit < $2
        ),
        belegt AS (
            SELECT DISTINCT e, _zm_raster($3, t) AS r FROM pts
        ),
        -- Wert, der zu Beginn gilt: letzte Rohzeile davor (auch eine Lücken-Markierung);
        -- gibt es keine mehr (Rohdaten gelöscht), der letzte Wert aus stufe_60
        vorher AS (
            SELECT x.e, $1 AS t,
                   CASE WHEN r.da THEN r.v
                        ELSE (SELECT s.letzter FROM stufe_60 s
                              WHERE s.entitaet_id = x.e AND s.zeit < $1
                              ORDER BY s.zeit DESC LIMIT 1) END AS v,
                   0 AS k
            FROM (SELECT DISTINCT e FROM pts) x
            LEFT JOIN LATERAL (
                SELECT true AS da, m.wert_num AS v FROM messung m
                WHERE m.entitaet_id = x.e AND m.zeit < $1
                ORDER BY m.zeit DESC LIMIT 1
            ) r ON true
        ),
        alle AS (
            SELECT e, t, v, k FROM pts UNION ALL SELECT e, t, v, k FROM vorher
        ),
        -- Gültigkeit bis zum nächsten Eintrag; bei gleicher Zeit gilt der gültige Wert
        -- (Lücken-Markierung zuerst), wie bei letzter_wert
        iv AS (
            SELECT e, t AS s,
                   lead(t, 1, $2) OVER (PARTITION BY e ORDER BY t, k, (v IS NOT NULL), v) AS en,
                   v
            FROM alle
        ),
        stuecke AS (
            SELECT iv.e, g.r,
                   extract(epoch FROM least(iv.en, _zm_ende($3, g.r)) - greatest(iv.s, g.r))::double precision AS sek,
                   iv.v
            FROM iv
            CROSS JOIN LATERAL generate_series(_zm_raster($3, iv.s), iv.en - INTERVAL '1 microsecond', $4) g(r)
            WHERE iv.v IS NOT NULL AND iv.en > iv.s
        )
        INSERT INTO %I (zeit, entitaet_id, integral, dauer)
        SELECT st.r, st.e, sum(st.v * st.sek), sum(st.sek)
        FROM stuecke st
        JOIN belegt b ON b.e = st.e AND b.r = st.r
        GROUP BY st.r, st.e
        HAVING sum(st.sek) > 0
    $q$, v_tab) USING p_von, p_bis, p_stufe, v_takt;
    GET DIAGNOSTICS v_n = ROW_COUNT;
    RETURN v_n;
END
$$;

-- Ab wann neu gerechnet werden soll (z. B. nach einer Übernahme alter Daten mit 800).
-- Setzt die Wasserstände zurück; der Job holt dann alles ab diesem Zeitpunkt nach.
CREATE OR REPLACE FUNCTION zeitmittel_neu_ab(p_ab timestamptz)
RETURNS void
LANGUAGE sql
SET search_path FROM CURRENT
AS $$
    INSERT INTO einstellung (name, wert)
    SELECT 'zm_' || s, _zm_raster(s, p_ab)::text FROM unnest(ARRAY['15', '60', 'tag']) s
    ON CONFLICT (name) DO UPDATE
        SET wert = least(einstellung.wert::timestamptz, EXCLUDED.wert::timestamptz)::text;
$$;

-- Job: alle 15 min. Je Lauf und Stufe höchstens drei Tage, damit ein großer Rückstand
-- (Erstlauf, Übernahme) in Etappen abgearbeitet wird.
CREATE OR REPLACE PROCEDURE lzs_zeitmittel(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_jetzt timestamptz := now();
    v_seit  timestamptz := (SELECT wert::timestamptz FROM einstellung WHERE name = 'zm_lieferung_seit');
    v_nach  timestamptz;
    v_roh   timestamptz;
    v_stufe text;
    v_wm    timestamptz;
    v_bis   timestamptz;
    v_ende  timestamptz;
    i       int;
BEGIN
    -- Nie zwei Läufe gleichzeitig (Job und Handaufruf)
    IF NOT pg_try_advisory_xact_lock(hashtext(current_schema() || '.lzs_zeitmittel')) THEN
        RAISE NOTICE 'lzs_zeitmittel läuft schon – übersprungen';
        RETURN;
    END IF;
    -- Nachlieferungen: frühester Zeitpunkt aller Lieferungen seit dem letzten Lauf
    -- (10 min Überlappung für Lieferungen, die während des letzten Laufs liefen)
    SELECT min(von) INTO v_nach FROM lieferung
    WHERE von IS NOT NULL AND empfangen > coalesce(v_seit, '-infinity'::timestamptz) - INTERVAL '10 minutes';
    -- Bis hier sind Rohdaten gelöscht (lzs_aufraeumen merkt es sich; gelöscht wird nach
    -- ganzen UTC-Tagen). Ein Raster, das davor beginnt (Berliner Tag: 1–2 Stunden), behält
    -- seinen Wert aus vollständigen Rohdaten, statt aus dem Rest neu gerechnet zu werden.
    v_roh := coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'),
                      '-infinity'::timestamptz);

    FOREACH v_stufe IN ARRAY ARRAY['15', '60', 'tag'] LOOP
        v_wm := (SELECT wert::timestamptz FROM einstellung WHERE name = 'zm_' || v_stufe);
        IF v_wm IS NULL THEN
            v_wm := _zm_raster('tag', (SELECT min(zeit) FROM messung));
            CONTINUE WHEN v_wm IS NULL;   -- noch keine Daten
        END IF;
        IF v_nach IS NOT NULL AND v_nach < v_wm THEN
            v_wm := _zm_raster(v_stufe, greatest(v_nach, v_roh));
            IF v_wm < v_roh THEN
                v_wm := _zm_ende(v_stufe, v_wm);
            END IF;
        END IF;
        -- nur abgeschlossene Raster (2 min Abstand für Daten unterwegs)
        v_bis := _zm_raster(v_stufe, v_jetzt - INTERVAL '2 minutes');
        FOR i IN 1..3 LOOP
            EXIT WHEN v_wm >= v_bis;
            v_ende := least(v_bis, tag_ende(_zm_raster('tag', v_wm)));
            v_ende := _zm_raster(v_stufe, v_ende);   -- Tagesende liegt auf jedem Raster
            PERFORM _zeitmittel_rechnen(v_stufe, v_wm, v_ende);
            v_wm := v_ende;
        END LOOP;
        INSERT INTO einstellung (name, wert) VALUES ('zm_' || v_stufe, v_wm::text)
        ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
    END LOOP;
    INSERT INTO einstellung (name, wert) VALUES ('zm_lieferung_seit', v_jetzt::text)
    ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
END
$$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_name = 'lzs_zeitmittel' AND proc_schema = current_schema()) THEN
        PERFORM add_job(format('%I.lzs_zeitmittel', current_schema())::regproc, INTERVAL '15 minutes',
                        initial_start => date_trunc('hour', now()) + INTERVAL '1 hour 3 minutes');
    END IF;
END $$;

-- ------------------------------------------- 3. Löschen erst nach dem Zeitmittel

CREATE OR REPLACE PROCEDURE lzs_aufraeumen(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_wm15 timestamptz := stufe_wasserstand('stufe_15');
    v_wm60 timestamptz := stufe_wasserstand('stufe_60');
    v_zm   timestamptz := (SELECT CASE WHEN count(wert) = 3 THEN min(wert::timestamptz) END
                           FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag'));
    v_bis  timestamptz;
BEGIN
    -- Erst alles prüfen, dann löschen: eine Abweichung bricht ab, bevor etwas weg ist.
    -- Rohdaten: älter als 10 Tage, 1 Tag Abstand zum Wasserstand von stufe_15, und
    -- ihre Zeitmittel (alle drei Stufen) sind berechnet
    -- Die Verdichtungsprüfung läuft immer (meldet Lücken auch, solange Zeitmittel fehlen);
    -- das Zeitmittel begrenzt nur, bis wohin gelöscht werden darf.
    IF v_wm15 IS NULL THEN
        RAISE WARNING 'lzs_aufraeumen: stufe_15 noch leer, Rohdaten werden nicht gelöscht';
    ELSE
        v_bis := _lzs_pruefen_und_grenze('messung', 'stufe_15', INTERVAL '15 minutes',
                     date_trunc('day', least(now() - INTERVAL '10 days', v_wm15 - INTERVAL '1 day'), 'UTC'));
        -- ACHTUNG least(): ignoriert NULL. Liefert die Prüfung NULL (noch kein Tag alt
        -- genug), darf das Zeitmittel die Grenze nicht allein bestimmen – sonst wird
        -- jünger als 10 Tage gelöscht (Fehler in 009, gefunden am 29.11.2026).
        IF v_bis IS NULL THEN
            NULL;  -- nichts alt genug, nichts löschen
        ELSIF v_zm IS NULL THEN
            RAISE WARNING 'lzs_aufraeumen: Zeitmittel noch nicht berechnet, Rohdaten werden nicht gelöscht';
            v_bis := NULL;
        ELSE
            v_bis := least(v_bis, date_trunc('day', v_zm - INTERVAL '1 day', 'UTC'));
        END IF;
    END IF;
    -- 15-Minuten-Werte: älter als 30 Tage und 1 Tag Abstand zum Wasserstand von stufe_60
    IF v_wm60 IS NOT NULL THEN
        v_wm60 := _lzs_pruefen_und_grenze('stufe_15', 'stufe_60', INTERVAL '1 hour',
                     date_trunc('day', least(now() - INTERVAL '30 days', v_wm60 - INTERVAL '1 day'), 'UTC'));
    END IF;
    IF v_bis IS NOT NULL THEN
        PERFORM drop_chunks('messung', older_than => v_bis);
        -- für lzs_zeitmittel: davor sind die Rohdaten unvollständig
        INSERT INTO einstellung (name, wert) VALUES ('roh_geloescht_bis', v_bis::text)
        ON CONFLICT (name) DO UPDATE
            SET wert = greatest(einstellung.wert::timestamptz, EXCLUDED.wert::timestamptz)::text;
    END IF;
    IF v_wm60 IS NOT NULL THEN
        PERFORM drop_chunks('stufe_15', older_than => v_wm60);
        PERFORM drop_chunks('zeitmittel_15', older_than => v_wm60);
    END IF;
END
$$;

-- ------------------------------------------- 4. Abfragen mit Zeitmittel

CREATE OR REPLACE FUNCTION werte(p_entity text, p_von timestamptz, p_bis timestamptz, p_stufe text DEFAULT NULL)
RETURNS TABLE (zeit timestamptz, wert double precision, text_wert text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_id    int := entitaet_nummer(p_entity);
    v_art   text;
    v_stufe text := p_stufe;
    v_span  interval := p_bis - p_von;
BEGIN
    IF v_stufe IS NOT NULL AND v_stufe NOT IN ('roh', '15', '60', 'tag') THEN
        RAISE EXCEPTION 'Unbekannte Stufe %, erlaubt: roh, 15, 60, tag', v_stufe;
    END IF;
    IF v_id IS NULL THEN
        RETURN;
    END IF;
    SELECT e.art INTO v_art FROM entitaet e WHERE e.id = v_id;

    IF v_stufe IS NULL THEN
        v_stufe := CASE
            WHEN v_span <= INTERVAL '2 days'  AND p_von > now() - INTERVAL '10 days' THEN 'roh'
            WHEN v_span <= INTERVAL '30 days' AND p_von > now() - INTERVAL '30 days' THEN '15'
            WHEN v_span <= INTERVAL '2 years' THEN '60'
            ELSE 'tag'
        END;
    END IF;

    -- Art "mittel": Zeitmittel; fehlt es (jüngstes, noch offenes Raster), der Mittelwert
    -- der Wertwechsel. Archiv (aus LTSS übernommen): unverändert dessen Mittelwert.
    IF v_stufe = 'roh' THEN
        RETURN QUERY
            SELECT m.zeit, m.wert_num, m.wert_text
            FROM messung m
            WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis
            ORDER BY m.zeit;
    ELSIF v_stufe = '15' THEN
        RETURN QUERY
            SELECT s.zeit,
                   CASE WHEN v_art = 'letzter' THEN s.letzter
                        ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END,
                   s.letzter_text
            FROM stufe_15 s
            LEFT JOIN zeitmittel_15 z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
            WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
            ORDER BY s.zeit;
    ELSIF v_stufe = '60' THEN
        -- Grenze start_neu: Stufen-Raster zählt, sobald sein Ende nach start_neu liegt;
        -- Archiv-Raster nur, wenn es vollständig davor endet (keine Lücke, keine Doppelung).
        RETURN QUERY
            SELECT x.zeit,
                   CASE WHEN v_art = 'letzter' THEN x.letzter ELSE x.mittel END,
                   x.letzter_text
            FROM (
                SELECT a.zeit, a.summe / nullif(a.anzahl, 0) AS mittel, a.letzter, a.letzter_text
                FROM archiv_stunde a
                WHERE a.entitaet_id = v_id AND a.zeit >= p_von AND a.zeit < p_bis
                  AND a.zeit + INTERVAL '1 hour' <= start_neu()
                UNION ALL
                SELECT s.zeit, coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)),
                       s.letzter, s.letzter_text
                FROM stufe_60 s
                LEFT JOIN zeitmittel_60 z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
                WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
                  AND s.zeit + INTERVAL '1 hour' > start_neu()
            ) x
            ORDER BY x.zeit;
    ELSE
        -- Tagesgrenze in Berliner Zeit (23/24/25 Stunden), nicht pauschal 24 Stunden
        RETURN QUERY
            SELECT x.zeit,
                   CASE WHEN v_art = 'letzter' THEN x.letzter ELSE x.mittel END,
                   x.letzter_text
            FROM (
                SELECT a.zeit, a.summe / nullif(a.anzahl, 0) AS mittel, a.letzter, a.letzter_text
                FROM archiv_tag a
                WHERE a.entitaet_id = v_id AND a.zeit >= p_von AND a.zeit < p_bis
                  AND tag_ende(a.zeit) <= start_neu()
                UNION ALL
                SELECT s.zeit, coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)),
                       s.letzter, s.letzter_text
                FROM stufe_tag s
                LEFT JOIN zeitmittel_tag z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
                WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
                  AND tag_ende(s.zeit) > start_neu()
            ) x
            ORDER BY x.zeit;
    END IF;
END
$$;

-- Wie 008 (vier Spalten, Stundengrenzen), Mittelwerte jetzt zeitgewichtet
CREATE OR REPLACE VIEW ltss_kompat AS
SELECT m.zeit AS time, e.entity_id,
       coalesce(m.wert_num::text, m.wert_text) AS state,
       a.attribute AS attributes
FROM messung m
JOIN entitaet e ON e.id = m.entitaet_id
LEFT JOIN attribut_satz a ON a.id = m.attribut_id
WHERE m.zeit >= date_trunc('hour', now() - INTERVAL '10 days')
UNION ALL
SELECT s.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter
                      ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END)::text,
                s.letzter_text),
       NULL::jsonb AS attributes
FROM stufe_15 s
JOIN entitaet e ON e.id = s.entitaet_id
LEFT JOIN zeitmittel_15 z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
WHERE s.zeit < date_trunc('hour', now() - INTERVAL '10 days')
  AND s.zeit >= date_trunc('hour', now() - INTERVAL '30 days')
UNION ALL
SELECT s.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter
                      ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END)::text,
                s.letzter_text),
       NULL::jsonb AS attributes
FROM stufe_60 s
JOIN entitaet e ON e.id = s.entitaet_id
LEFT JOIN zeitmittel_60 z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
WHERE s.zeit < date_trunc('hour', now() - INTERVAL '30 days') AND s.zeit + INTERVAL '1 hour' > start_neu()
UNION ALL
SELECT a.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN a.letzter ELSE a.summe / nullif(a.anzahl, 0) END)::text,
                a.letzter_text),
       NULL::jsonb AS attributes
FROM archiv_stunde a
JOIN entitaet e ON e.id = a.entitaet_id
WHERE a.zeit + INTERVAL '1 hour' <= start_neu();

-- Rückstand fürs Board: Stufen wie bisher, dazu die Zeitmittel (bis wohin gerechnet).
-- Einstellungen direkt in der View gelesen: läuft mit den Rechten des Besitzers.
CREATE OR REPLACE VIEW verdichtung_rueckstand AS
SELECT v.stufe,
       stufe_wasserstand(v.stufe) AS verdichtet_bis,
       now() - stufe_wasserstand(v.stufe) AS rueckstand
FROM (VALUES ('stufe_15'), ('stufe_60'), ('stufe_tag')) v(stufe)
UNION ALL
SELECT 'zeitmittel_' || s.stufe, e.wert::timestamptz, now() - e.wert::timestamptz
FROM (VALUES ('15'), ('60'), ('tag')) s(stufe)
LEFT JOIN einstellung e ON e.name = 'zm_' || s.stufe;

-- ------------------------------------------- Härtung und Rechte (wie 006)

DO $$
DECLARE
    f record;
BEGIN
    FOR f IN
        SELECT p.oid::regprocedure AS sig
        FROM pg_proc p
        WHERE p.pronamespace = current_schema()::regnamespace AND p.prosecdef
    LOOP
        EXECUTE format('ALTER FUNCTION %s SET search_path = %I, public, pg_temp', f.sig, current_schema());
    END LOOP;
END $$;

REVOKE ALL ON FUNCTION _zm_raster(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _zm_ende(text, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _zeitmittel_rechnen(text, timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION zeitmittel_neu_ab(timestamptz) FROM PUBLIC;
REVOKE ALL ON PROCEDURE lzs_zeitmittel(int, jsonb) FROM PUBLIC;

INSERT INTO schema_version (version, skript) VALUES (9, '009_zeitmittel.sql')
ON CONFLICT (version) DO NOTHING;
