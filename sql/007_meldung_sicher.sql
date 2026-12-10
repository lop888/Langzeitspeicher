-- Langzeitspeicher (lzs) – Meldung von lzs_aufraeumen nur dann mit "Nachrechnen",
-- wenn Nachrechnen sicher ist (Audit Runde 5, Befund 1)
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 007_meldung_sicher.sql
--
-- Setzt 006 voraus. Kann gefahrlos mehrfach laufen. Löscht keine Daten.
-- REIHENFOLGE: zuerst die Integration 0.1.7 einspielen (kennt Schema-Version 7),
-- dann dieses Skript. 0.1.6 lehnt Version 7 beim nächsten Start ab.
--
-- Hintergrund: Weicht ein Tag ab, empfahl die Meldung immer
-- refresh_continuous_aggregate. Das ist nur sicher, wenn die Quelle (Rohdaten bzw.
-- stufe_15) den Tag vollständig enthält. Enthält die Stufe Raster oder Werte, die
-- in der Quelle fehlen, ist die Quelle unvollständig (z. B. alte Daten in einen
-- schon gelöschten Tag nachgeliefert). Nachrechnen würde dann diese Stufenwerte
-- löschen – auf dem db-server mit 991_pruefung_runde5.sql nachgewiesen, bis in
-- stufe_60. Jetzt sagt die Meldung in diesem Fall ausdrücklich: NICHT nachrechnen.
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regprocedure(format('%I._lzs_pruefen_und_grenze(text, text, interval, timestamptz)',
                              current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % hat 006 nicht – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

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
        -- gefahr: Die Stufe hat ein Raster, das in der Quelle fehlt, oder mehr Werte
        -- als die Quelle. Dann ist die Quelle unvollständig, Nachrechnen würde löschen.
        EXECUTE format(
            'WITH q AS (SELECT time_bucket($1, zeit) AS r, entitaet_id AS e, %s::bigint AS n FROM %I
                        WHERE zeit >= $2 AND zeit < $2 + INTERVAL ''1 day'' GROUP BY 1, 2),
                  s AS (SELECT zeit AS r, entitaet_id AS e, anzahl::bigint AS n FROM %I
                        WHERE zeit >= $2 AND zeit < $2 + INTERVAL ''1 day'')
             SELECT coalesce(q.r, s.r) AS r, coalesce(q.e, s.e) AS e, q.n AS quelle, s.n AS stufe,
                    count(*) OVER () AS anzahl,
                    bool_or(s.n IS NOT NULL AND (q.n IS NULL OR s.n > q.n)) OVER () AS gefahr
             FROM q FULL JOIN s USING (r, e)
             WHERE q.n IS DISTINCT FROM s.n
             ORDER BY 1, 2 LIMIT 1', v_wert, p_quelle, p_stufe)
            INTO d USING p_raster, v_tag;
        IF d.r IS NOT NULL AND d.gefahr THEN
            RAISE EXCEPTION 'lzs_aufraeumen: % am % (UTC) unvollständig verdichtet: % abweichende Raster, erstes % Entität % (% hat %, % hat %) – nichts gelöscht. ACHTUNG: % enthält Werte, die in % fehlen – die Quelle ist unvollständig (z. B. alte Daten in einen schon gelöschten Tag nachgeliefert). NICHT nachrechnen: refresh_continuous_aggregate würde diese Stufenwerte löschen. Rohzeilen ansehen als postgres: SELECT * FROM %.% WHERE zeit >= ''%'' AND zeit < ''%'';',
                p_stufe, v_tag::date, d.anzahl, d.r, (SELECT entity_id FROM entitaet WHERE id = d.e),
                p_quelle, coalesce(d.quelle::text, 'nichts'), p_stufe, coalesce(d.stufe::text, 'nichts'),
                p_stufe, p_quelle,
                current_schema(), p_quelle, v_tag, v_tag + INTERVAL '1 day';
        ELSIF d.r IS NOT NULL THEN
            RAISE EXCEPTION 'lzs_aufraeumen: % am % (UTC) unvollständig verdichtet: % abweichende Raster, erstes % Entität % (% hat %, % hat %) – nichts gelöscht. Die Quelle ist vollständig, Nachrechnen ist sicher. Nachrechnen als postgres: CALL refresh_continuous_aggregate(''%.%'', ''%'', ''%'');',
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

REVOKE ALL ON FUNCTION _lzs_pruefen_und_grenze(text, text, interval, timestamptz) FROM PUBLIC;

INSERT INTO schema_version (version, skript) VALUES (7, '007_meldung_sicher.sql')
ON CONFLICT (version) DO NOTHING;
