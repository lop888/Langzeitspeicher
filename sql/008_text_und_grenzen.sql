-- Langzeitspeicher (lzs) – Aufräum-Prüfung mit Textwerten, Rastergrenzen in ltss_kompat
-- (Audit Runde 5, Befund 4 und 7)
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 008_text_und_grenzen.sql
--
-- Setzt 007 voraus. Kann gefahrlos mehrfach laufen. Löscht keine Daten.
-- REIHENFOLGE: zuerst die Integration 0.1.10 einspielen (kennt Schema-Version 8),
-- dann dieses Skript.
--
-- 1. _lzs_pruefen_und_grenze vergleicht je Raster und Entität zusätzlich den letzten
--    Text (messung.wert_text gegen stufe_15.letzter_text, stufe_15.letzter_text gegen
--    stufe_60.letzter_text). Vorher zählte nur count(wert_num): Eine nachträgliche
--    Textzeile in einem schon verdichteten Raster fiel nicht auf, letzter_text blieb
--    veraltet und die Rohzeile wurde trotzdem gelöscht.
--    Text in der Stufe, aber nicht in der Quelle = Quelle unvollständig ("NICHT
--    nachrechnen"), wie bei den Anzahlen.
-- 2. ltss_kompat: Die Grenzen 10 und 30 Tage liegen jetzt auf vollen Stunden. Vorher
--    überlappten an jeder Grenze ein 15-min-Raster mit Rohwerten bzw. ein
--    Stunden-Raster mit 15-min-Werten.
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_tables
                   WHERE schemaname = current_setting('lzs.ziel') AND tablename = 'schema_version') THEN
        RAISE EXCEPTION 'Schema % fehlt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;
DO $$
BEGIN
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 7 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION '007 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

-- ------------------------------------------------ 1. Prüfung mit Textwerten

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
    v_text text := CASE p_quelle WHEN 'messung' THEN 'wert_text' ELSE 'letzter_text' END;
    v_hin  text;
    d      record;
BEGIN
    EXECUTE format('SELECT date_trunc(''day'', min(zeit), ''UTC'') FROM %I', p_quelle) INTO v_tag;
    WHILE v_tag IS NOT NULL AND v_tag + INTERVAL '1 day' <= p_bis LOOP
        -- n = Anzahl Werte, t = letzter Text im Raster (wie last() in den Stufen)
        -- gefahr: Die Stufe hat ein Raster, mehr Werte oder einen Text, die in der
        -- Quelle fehlen. Dann ist die Quelle unvollständig, Nachrechnen würde löschen.
        EXECUTE format(
            'WITH q AS (SELECT time_bucket($1, zeit) AS r, entitaet_id AS e, %s::bigint AS n,
                               (array_agg(%I ORDER BY zeit DESC) FILTER (WHERE %I IS NOT NULL))[1] AS t
                        FROM %I
                        WHERE zeit >= $2 AND zeit < $2 + INTERVAL ''1 day'' GROUP BY 1, 2),
                  s AS (SELECT zeit AS r, entitaet_id AS e, anzahl::bigint AS n, letzter_text AS t FROM %I
                        WHERE zeit >= $2 AND zeit < $2 + INTERVAL ''1 day'')
             SELECT coalesce(q.r, s.r) AS r, coalesce(q.e, s.e) AS e, q.n AS quelle, s.n AS stufe,
                    (q.n IS NOT DISTINCT FROM s.n) AS nur_text,
                    count(*) OVER () AS anzahl,
                    bool_or(s.n IS NOT NULL AND (q.n IS NULL OR s.n > q.n
                                                 OR (s.t IS NOT NULL AND q.t IS NULL))) OVER () AS gefahr
             FROM q FULL JOIN s USING (r, e)
             WHERE q.n IS DISTINCT FROM s.n OR q.t IS DISTINCT FROM s.t
             ORDER BY 1, 2 LIMIT 1', v_wert, v_text, v_text, p_quelle, p_stufe)
            INTO d USING p_raster, v_tag;
        v_hin := CASE WHEN d.nur_text THEN ' (Anzahl gleich, letzter Text weicht ab)' ELSE '' END;
        IF d.r IS NOT NULL AND d.gefahr THEN
            RAISE EXCEPTION 'lzs_aufraeumen: % am % (UTC) unvollständig verdichtet: % abweichende Raster, erstes % Entität % (% hat %, % hat %)% – nichts gelöscht. ACHTUNG: % enthält Werte, die in % fehlen – die Quelle ist unvollständig (z. B. alte Daten in einen schon gelöschten Tag nachgeliefert). NICHT nachrechnen: refresh_continuous_aggregate würde diese Stufenwerte löschen. Rohzeilen ansehen als postgres: SELECT * FROM %.% WHERE zeit >= ''%'' AND zeit < ''%'';',
                p_stufe, v_tag::date, d.anzahl, d.r, (SELECT entity_id FROM entitaet WHERE id = d.e),
                p_quelle, coalesce(d.quelle::text, 'nichts'), p_stufe, coalesce(d.stufe::text, 'nichts'), v_hin,
                p_stufe, p_quelle,
                current_schema(), p_quelle, v_tag, v_tag + INTERVAL '1 day';
        ELSIF d.r IS NOT NULL THEN
            RAISE EXCEPTION 'lzs_aufraeumen: % am % (UTC) unvollständig verdichtet: % abweichende Raster, erstes % Entität % (% hat %, % hat %)% – nichts gelöscht. Die Quelle ist vollständig, Nachrechnen ist sicher. Nachrechnen als postgres: CALL refresh_continuous_aggregate(''%.%'', ''%'', ''%'');',
                p_stufe, v_tag::date, d.anzahl, d.r, (SELECT entity_id FROM entitaet WHERE id = d.e),
                p_quelle, coalesce(d.quelle::text, 'nichts'), p_stufe, coalesce(d.stufe::text, 'nichts'), v_hin,
                current_schema(), p_stufe, v_tag, v_tag + INTERVAL '1 day';
        END IF;
        v_tag := v_tag + INTERVAL '1 day';
        v_ok := v_tag;
    END LOOP;
    RETURN v_ok;
END
$$;

REVOKE ALL ON FUNCTION _lzs_pruefen_und_grenze(text, text, interval, timestamptz) FROM PUBLIC;

-- ------------------------------------------------ 2. ltss_kompat ohne Überlappung
--
-- Mit vierter Spalte attributes (Attributsatz der Rohzeile, sonst NULL), wie die View
-- auf dem db-server schon war (lzs_test, nachträglich ergänzt, nicht in 003).
-- PostgreSQL erlaubt beim Ersetzen kein Entfernen von Spalten, aber das Anfügen am
-- Ende: Das Skript läuft daher auf Schemas mit und ohne diese Spalte.

-- Grenzen auf volle Stunden (damit auch auf 15-min-Raster): Jedes Raster liegt ganz
-- auf einer Seite. Die Grenzen stehen direkt in den Bedingungen (nicht in einer CTE),
-- damit TimescaleDB alte Chunks weiterhin zur Laufzeit ausschließen kann.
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
       coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter ELSE s.summe / nullif(s.anzahl, 0) END)::text,
                s.letzter_text),
       NULL::jsonb AS attributes
FROM stufe_15 s
JOIN entitaet e ON e.id = s.entitaet_id
WHERE s.zeit < date_trunc('hour', now() - INTERVAL '10 days')
  AND s.zeit >= date_trunc('hour', now() - INTERVAL '30 days')
UNION ALL
SELECT s.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN s.letzter ELSE s.summe / nullif(s.anzahl, 0) END)::text,
                s.letzter_text),
       NULL::jsonb AS attributes
FROM stufe_60 s
JOIN entitaet e ON e.id = s.entitaet_id
WHERE s.zeit < date_trunc('hour', now() - INTERVAL '30 days') AND s.zeit + INTERVAL '1 hour' > start_neu()
UNION ALL
SELECT a.zeit, e.entity_id,
       coalesce((CASE WHEN e.art = 'letzter' THEN a.letzter ELSE a.summe / nullif(a.anzahl, 0) END)::text,
                a.letzter_text),
       NULL::jsonb AS attributes
FROM archiv_stunde a
JOIN entitaet e ON e.id = a.entitaet_id
WHERE a.zeit + INTERVAL '1 hour' <= start_neu();

INSERT INTO schema_version (version, skript) VALUES (8, '008_text_und_grenzen.sql')
ON CONFLICT (version) DO NOTHING;
