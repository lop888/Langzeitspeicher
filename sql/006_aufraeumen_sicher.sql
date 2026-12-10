-- Langzeitspeicher (lzs) – sicheres Löschen, Sommerzeit, Härtung
--   psql -d homeassistant -v schema=lzs_test -f 006_aufraeumen_sicher.sql
--
-- Gehört zu jeder Installation (neu: 001–006; bestehend: nur 006 nachspielen).
-- Kann gefahrlos mehrfach laufen. Löscht keine Daten.
--
-- 1. Löschen erst nach Verdichtung: Rohdaten und 15-Minuten-Werte werden nicht mehr
--    stur nach Alter gelöscht, sondern frühestens, wenn die nächste Stufe sie
--    nachweislich vollständig enthält (Tag für Tag jedes Raster jeder Entität
--    verglichen, dazu 1 Tag Abstand zum Wasserstand). Bei einer Abweichung wird
--    nichts gelöscht und der Job meldet einen Fehler. Die DB wächst, statt Daten
--    zu verlieren.
-- 2. Aktualisierungsfenster der Stufen knapp unter der Haltedauer ihrer Quelle:
--    nach einem Ausfall der Verdichtung bis 9 Tage (Rohdaten) bzw. 29 Tage
--    (15 min) wird alles automatisch nachgeholt.
-- 3. Tagesgrenzen in Europe/Berlin (23- und 25-Stunden-Tage), unabhängig von der
--    Zeitzone der Sitzung.
-- 4. SECURITY-DEFINER-Funktionen: Suchpfad fest mit pg_temp am Ende (temporäre
--    Tabellen können Namen nicht mehr überdecken).
-- 5. werte(): unbekannte Stufe ist ein Fehler statt still „Tag“.
-- 6. system_zustand: nur noch Jobs dieses Schemas (vorher auch fremde Schemas).
-- 7. Neue View verdichtung_rueckstand für die Diagnose in HA.
\set ON_ERROR_STOP on
-- Schutz: Schema muss mit 001–004 angelegt sein, sonst landen Funktionen in public
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regclass(format('%I.messung', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % ist nicht mit 001–004 eingerichtet – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

-- ---------------------------------------------------------------- Hilfen

-- Ende des Berliner Kalendertags, der zu Beginn ts startet (23/24/25 Stunden)
CREATE OR REPLACE FUNCTION tag_ende(ts timestamptz)
RETURNS timestamptz
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT ((ts AT TIME ZONE 'Europe/Berlin') + INTERVAL '1 day') AT TIME ZONE 'Europe/Berlin' $$;

-- Materialisierungstabelle einer Stufe dieses Schemas
CREATE OR REPLACE FUNCTION _stufe_tabelle(p_stufe text)
RETURNS regclass
LANGUAGE sql STABLE
SET search_path FROM CURRENT
AS $$
    SELECT format('%I.%I', materialization_hypertable_schema, materialization_hypertable_name)::regclass
    FROM timescaledb_information.continuous_aggregates
    WHERE view_schema = current_schema() AND view_name = p_stufe
$$;

-- Bis wohin eine Stufe tatsächlich verdichtet ist (letzter materialisierter Zeitpunkt)
-- SECURITY DEFINER: Writer/Reader dürfen die Materialisierungstabellen nicht selbst lesen
CREATE OR REPLACE FUNCTION stufe_wasserstand(p_stufe text)
RETURNS timestamptz
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_tab regclass := _stufe_tabelle(p_stufe);
    v_max timestamptz;
BEGIN
    IF v_tab IS NULL THEN
        RETURN NULL;
    END IF;
    EXECUTE format('SELECT max(zeit) FROM %s', v_tab) INTO v_max;
    RETURN v_max;
END
$$;

-- ------------------------------------------------- 1. Löschen nach Verdichtung

DO $$
BEGIN
    PERFORM remove_retention_policy('messung', if_exists => true);
    PERFORM remove_retention_policy('stufe_15', if_exists => true);
END $$;

-- Gelöscht wird nur, was die nächste Stufe nachweislich vollständig enthält:
-- Tag für Tag (UTC) wird jedes Raster jeder Entität verglichen – Anzahl der Werte
-- in der Quelle gegen die Anzahl in der Stufe, in beide Richtungen. Der
-- Wasserstand allein reicht nicht (nach einem langen Ausfall der Verdichtung
-- springt er nach vorn), und Tagessummen allein auch nicht (ein fehlendes Raster
-- bei A könnte ein überzähliges bei B ausgleichen). Bei einer Abweichung wird
-- nichts gelöscht und der Job meldet einen Fehler (in HA: Sensor „DB-Jobs mit
-- Fehler“), mit Entität, Raster und dem Befehl zum Nachrechnen.
CREATE OR REPLACE FUNCTION _lzs_pruefen_und_grenze(
    p_quelle text, p_stufe text, p_raster interval, p_bis timestamptz)
RETURNS timestamptz
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_tag  timestamptz;
    v_ok   timestamptz;
    v_wert text := CASE p_quelle WHEN 'messung' THEN 'count(wert_num)' ELSE 'sum(anzahl)' END;
    d      record;
BEGIN
    EXECUTE format('SELECT date_trunc(''day'', min(zeit), ''UTC'') FROM %I', p_quelle) INTO v_tag;
    WHILE v_tag IS NOT NULL AND v_tag + INTERVAL '1 day' <= p_bis LOOP
        EXECUTE format(
            'WITH q AS (SELECT time_bucket($1, zeit) AS r, entitaet_id AS e, %s::bigint AS n FROM %I
                        WHERE zeit >= $2 AND zeit < $2 + INTERVAL ''1 day'' GROUP BY 1, 2),
                  s AS (SELECT zeit AS r, entitaet_id AS e, anzahl::bigint AS n FROM %I
                        WHERE zeit >= $2 AND zeit < $2 + INTERVAL ''1 day'')
             SELECT coalesce(q.r, s.r) AS r, coalesce(q.e, s.e) AS e, q.n AS quelle, s.n AS stufe,
                    count(*) OVER () AS anzahl
             FROM q FULL JOIN s USING (r, e)
             WHERE q.n IS DISTINCT FROM s.n
             ORDER BY 1, 2 LIMIT 1', v_wert, p_quelle, p_stufe)
            INTO d USING p_raster, v_tag;
        IF d.r IS NOT NULL THEN
            RAISE EXCEPTION 'lzs_aufraeumen: % am % (UTC) unvollständig verdichtet: % abweichende Raster, erstes % Entität % (% hat %, % hat %) – nichts gelöscht. Nachrechnen als postgres: CALL refresh_continuous_aggregate(''%.%'', ''%'', ''%'');',
                p_stufe, v_tag::date, d.anzahl, d.r, (SELECT entity_id FROM entitaet WHERE id = d.e),
                p_quelle, coalesce(d.quelle::text, 'nichts'), p_stufe, coalesce(d.stufe::text, 'nichts'),
                current_schema(), p_stufe, v_tag, v_tag + INTERVAL '1 day';
        END IF;
        v_tag := v_tag + INTERVAL '1 day';
        v_ok := v_tag;
    END LOOP;
    RETURN v_ok;
END
$$;

CREATE OR REPLACE PROCEDURE lzs_aufraeumen(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_wm15 timestamptz := stufe_wasserstand('stufe_15');
    v_wm60 timestamptz := stufe_wasserstand('stufe_60');
    v_bis  timestamptz;
BEGIN
    -- Erst alles prüfen, dann löschen: eine Abweichung bricht ab, bevor etwas weg ist.
    -- Rohdaten: älter als 10 Tage und 1 Tag Abstand zum Wasserstand von stufe_15
    IF v_wm15 IS NULL THEN
        RAISE WARNING 'lzs_aufraeumen: stufe_15 noch leer, Rohdaten werden nicht gelöscht';
    ELSE
        v_bis := _lzs_pruefen_und_grenze('messung', 'stufe_15', INTERVAL '15 minutes',
                     date_trunc('day', least(now() - INTERVAL '10 days', v_wm15 - INTERVAL '1 day'), 'UTC'));
    END IF;
    -- 15-Minuten-Werte: älter als 30 Tage und 1 Tag Abstand zum Wasserstand von stufe_60
    IF v_wm60 IS NOT NULL THEN
        v_wm60 := _lzs_pruefen_und_grenze('stufe_15', 'stufe_60', INTERVAL '1 hour',
                     date_trunc('day', least(now() - INTERVAL '30 days', v_wm60 - INTERVAL '1 day'), 'UTC'));
    END IF;
    IF v_bis IS NOT NULL THEN
        PERFORM drop_chunks('messung', older_than => v_bis);
    END IF;
    IF v_wm60 IS NOT NULL THEN
        PERFORM drop_chunks('stufe_15', older_than => v_wm60);
    END IF;
END
$$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE proc_name = 'lzs_aufraeumen' AND proc_schema = current_schema()) THEN
        PERFORM add_job(format('%I.lzs_aufraeumen', current_schema())::regproc, INTERVAL '1 day',
                        initial_start => date_trunc('day', now()) + INTERVAL '1 day 4 hours 45 minutes');
    END IF;
END $$;

-- ---------------------------------------------- 2. Aktualisierungsfenster

-- Das Fenster darf nicht in komprimierte Bereiche reichen: stufe_15 erst nach
-- 10 Tagen komprimieren (vorher 7), bevor ihr Fenster auf 9 Tage wächst.
DO $$
BEGIN
    PERFORM remove_compression_policy('stufe_15', if_exists => true);
    PERFORM add_compression_policy('stufe_15', compress_after => INTERVAL '10 days');
END $$;

DO $$
DECLARE
    r record;
BEGIN
    FOR r IN SELECT * FROM (VALUES
        ('stufe_15',  INTERVAL '9 days',  INTERVAL '15 minutes', INTERVAL '15 minutes'),
        ('stufe_60',  INTERVAL '29 days', INTERVAL '1 hour',     INTERVAL '1 hour'),
        ('stufe_tag', INTERVAL '60 days', INTERVAL '1 day',      INTERVAL '1 day')
    ) AS v(stufe, start_off, end_off, takt)
    LOOP
        PERFORM remove_continuous_aggregate_policy(r.stufe::regclass, if_exists => true);
        PERFORM add_continuous_aggregate_policy(r.stufe::regclass,
            start_offset => r.start_off, end_offset => r.end_off, schedule_interval => r.takt);
    END LOOP;
END $$;

-- ------------------------------------------------ 3. + 5. werte() neu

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

    IF v_stufe = 'roh' THEN
        RETURN QUERY
            SELECT m.zeit, m.wert_num, m.wert_text
            FROM messung m
            WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis
            ORDER BY m.zeit;
    ELSIF v_stufe = '15' THEN
        RETURN QUERY
            SELECT s.zeit,
                   CASE WHEN v_art = 'letzter' THEN s.letzter ELSE s.summe / nullif(s.anzahl, 0) END,
                   s.letzter_text
            FROM stufe_15 s
            WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
            ORDER BY s.zeit;
    ELSIF v_stufe = '60' THEN
        -- Grenze start_neu: Stufen-Raster zählt, sobald sein Ende nach start_neu liegt;
        -- Archiv-Raster nur, wenn es vollständig davor endet (keine Lücke, keine Doppelung).
        RETURN QUERY
            SELECT x.zeit,
                   CASE WHEN v_art = 'letzter' THEN x.letzter ELSE x.summe / nullif(x.anzahl, 0) END,
                   x.letzter_text
            FROM (
                SELECT a.zeit, a.summe, a.anzahl, a.letzter, a.letzter_text
                FROM archiv_stunde a
                WHERE a.entitaet_id = v_id AND a.zeit >= p_von AND a.zeit < p_bis
                  AND a.zeit + INTERVAL '1 hour' <= start_neu()
                UNION ALL
                SELECT s.zeit, s.summe, s.anzahl, s.letzter, s.letzter_text
                FROM stufe_60 s
                WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
                  AND s.zeit + INTERVAL '1 hour' > start_neu()
            ) x
            ORDER BY x.zeit;
    ELSE
        -- Tagesgrenze in Berliner Zeit (23/24/25 Stunden), nicht pauschal 24 Stunden
        RETURN QUERY
            SELECT x.zeit,
                   CASE WHEN v_art = 'letzter' THEN x.letzter ELSE x.summe / nullif(x.anzahl, 0) END,
                   x.letzter_text
            FROM (
                SELECT a.zeit, a.summe, a.anzahl, a.letzter, a.letzter_text
                FROM archiv_tag a
                WHERE a.entitaet_id = v_id AND a.zeit >= p_von AND a.zeit < p_bis
                  AND tag_ende(a.zeit) <= start_neu()
                UNION ALL
                SELECT s.zeit, s.summe, s.anzahl, s.letzter, s.letzter_text
                FROM stufe_tag s
                WHERE s.entitaet_id = v_id AND s.zeit >= p_von AND s.zeit < p_bis
                  AND tag_ende(s.zeit) > start_neu()
            ) x
            ORDER BY x.zeit;
    END IF;
END
$$;

-- ------------------------------------------------ 6. + 7. Diagnose-Views

-- Schemaname fest eingesetzt: current_schema() in einer View hinge vom Suchpfad des Abfragenden ab
CREATE OR REPLACE VIEW system_zustand AS
SELECT j.job_id,
       j.proc_name,
       j.hypertable_name,
       j.schedule_interval,
       s.last_run_status,
       s.last_successful_finish,
       s.next_start,
       s.total_failures,
       j.scheduled AS aktiv
FROM timescaledb_information.jobs j
LEFT JOIN timescaledb_information.job_stats s ON s.job_id = j.job_id
WHERE j.hypertable_schema = :'schema'
   OR j.proc_schema = :'schema'
   -- Verdichtungs-Jobs: je nach TimescaleDB-Version unter dem Stufennamen (2.32)
   -- oder unter der Materialisierungstabelle geführt; nur öffentliche Views
   OR (j.hypertable_schema, j.hypertable_name) IN (
        SELECT materialization_hypertable_schema, materialization_hypertable_name
        FROM timescaledb_information.continuous_aggregates
        WHERE view_schema = :'schema');

CREATE OR REPLACE VIEW verdichtung_rueckstand AS
SELECT v.stufe,
       stufe_wasserstand(v.stufe) AS verdichtet_bis,
       now() - stufe_wasserstand(v.stufe) AS rueckstand
FROM (VALUES ('stufe_15'), ('stufe_60'), ('stufe_tag')) v(stufe);

-- ------------------------------------------------ 4. Suchpfad härten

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

-- Rechte für die neuen Objekte (Writer liest den Rückstand für die Diagnose)
DO $$
DECLARE
    w text := current_schema() || '_writer';
    r text := current_schema() || '_reader';
BEGIN
    REVOKE ALL ON FUNCTION stufe_wasserstand(text) FROM PUBLIC;
    REVOKE ALL ON FUNCTION _stufe_tabelle(text) FROM PUBLIC;
    REVOKE ALL ON FUNCTION _lzs_pruefen_und_grenze(text, text, interval, timestamptz) FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT SELECT ON verdichtung_rueckstand TO %I', w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION stufe_wasserstand(text), _stufe_tabelle(text) TO %I', w);
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('GRANT SELECT ON verdichtung_rueckstand TO %I', r);
        EXECUTE format('GRANT EXECUTE ON FUNCTION stufe_wasserstand(text), _stufe_tabelle(text) TO %I', r);
    END IF;
END $$;

INSERT INTO schema_version (version, skript) VALUES (6, '006_aufraeumen_sicher.sql')
ON CONFLICT (version) DO NOTHING;
