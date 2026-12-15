-- Langzeitspeicher (lzs) – Rohdaten behalten, Attributsätze aufräumen
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 010_roh_behalten.sql
--
-- Setzt 009 voraus. Kann gefahrlos mehrfach laufen. Löscht beim Einspielen nichts.
-- REIHENFOLGE: zuerst die Integration 0.1.19 einspielen (kennt Schema-Version 10 und
-- schlägt Attributsätze mindestens wöchentlich neu nach), dann dieses Skript.
--
-- 1. Rohdaten behalten: Spalte entitaet.roh_behalten (Standard false). Für markierte
--    Entitäten kopiert lzs_aufraeumen die Rohzeilen in die Tabelle roh_behalten, BEVOR
--    es die Zeitblöcke löscht – in derselben Transaktion: Scheitert das Kopieren, wird
--    in dieser Nacht nichts gelöscht. Markieren: SELECT setze_roh_behalten(ARRAY[...], true);
--    Wirkt für alles, was beim Markieren noch roh vorliegt (rund 10 Tage) und später.
--    Zurücksetzen behält die schon kopierten Zeilen.
-- 2. Grenze: einstellung roh_behalten_limit_mb (Standard 500). Gezählt wird mit 100 Byte
--    je Zeile (Zeile, Index, Verwaltung – eher großzügig), damit gelöschte Zeilen sofort
--    zählen (die Datei schrumpft erst durch VACUUM). Warnung ab 80 % (roh_behalten_stand);
--    über 100 % werden die ältesten ganzen Tage gekürzt, bis 90 % erreicht sind –
--    jede Kürzung steht in roh_behalten_protokoll. Danach gelten für diese Zeit die Stufen.
-- 3. Attributsätze aufräumen: neue Spalte attribut_satz.zuletzt (register_attribut
--    setzt sie bei jedem Nachschlagen, höchstens einmal am Tag). Gelöscht wird ein Satz
--    nur, wenn er 30 Tage nicht nachgeschlagen wurde UND keine Zeile in messung oder
--    roh_behalten auf ihn zeigt. Die Integration (ab 0.1.19) leert ihren Merker
--    spätestens nach 7 Tagen; ein Satz, den sie noch kennt, ist also nie älter.
--    Bestehende Sätze bekommen beim Einspielen zuletzt = jetzt: 30 Tage lang wird nichts
--    gelöscht.
-- 4. werte(): Stufe "roh" liefert für markierte Entitäten auch die behaltenen Zeilen;
--    die automatische Wahl nimmt "roh", wenn die behaltenen Daten so weit zurückreichen.
--    ltss_kompat bleibt unverändert (dort gelten nach 10 Tagen die Stufen).
-- Kopieren ist Pflicht (Fehler = nichts löschen); Kürzen und Attribut-Aufräumen sind
-- Beiwerk: ein Fehler dort wird gemeldet und protokolliert, hält das Löschen aber nicht auf.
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 9 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION '009 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

-- ------------------------------------------------------------ 1. Tabellen und Spalten

ALTER TABLE entitaet ADD COLUMN IF NOT EXISTS roh_behalten boolean NOT NULL DEFAULT false;
ALTER TABLE attribut_satz ADD COLUMN IF NOT EXISTS zuletzt timestamptz NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS roh_behalten (
    zeit        timestamptz NOT NULL,
    entitaet_id int NOT NULL,
    wert_num    double precision,
    wert_text   text,
    attribut_id int
);
CREATE INDEX IF NOT EXISTS roh_behalten_ent_zeit ON roh_behalten (entitaet_id, zeit);
CREATE INDEX IF NOT EXISTS roh_behalten_zeit ON roh_behalten (zeit);
CREATE INDEX IF NOT EXISTS roh_behalten_attr ON roh_behalten (attribut_id) WHERE attribut_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS roh_behalten_protokoll (
    zeit      timestamptz NOT NULL DEFAULT now(),
    aktion    text NOT NULL,          -- markiert, entmarkiert, gesichert, gekuerzt, fehler, attribute
    von       timestamptz,
    bis       timestamptz,
    zeilen    bigint,
    bemerkung text
);

INSERT INTO einstellung (name, wert) VALUES ('roh_behalten_limit_mb', '500')
ON CONFLICT (name) DO NOTHING;

-- ------------------------------------------------------------ 2. Funktionen

-- Attributsatz anlegen oder nachschlagen; merkt sich, wann zuletzt (höchstens 1× am Tag)
CREATE OR REPLACE FUNCTION register_attribut(p_hash bytea, p_attr jsonb)
RETURNS int
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_id int;
BEGIN
    INSERT INTO attribut_satz (hash, attribute) VALUES (p_hash, p_attr)
    ON CONFLICT (hash) DO UPDATE SET zuletzt = now()
        WHERE attribut_satz.zuletzt < now() - INTERVAL '1 day';
    SELECT s.id INTO v_id FROM attribut_satz s WHERE s.hash = p_hash;
    RETURN v_id;
END
$$;

-- Rohdaten behalten an/aus (Namen oder Aliase); Rückgabe: Zahl geänderter Entitäten
CREATE OR REPLACE FUNCTION setze_roh_behalten(p_entities text[], p_behalten boolean)
RETURNS int
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_n     int;
    v_namen text[];
BEGIN
    WITH g AS (
        UPDATE entitaet e SET roh_behalten = p_behalten
        WHERE (e.entity_id = ANY (p_entities)
               OR e.id IN (SELECT a.entitaet_id FROM entitaet_alias a WHERE a.alias = ANY (p_entities)))
          AND e.roh_behalten IS DISTINCT FROM p_behalten
        RETURNING e.entity_id
    )
    SELECT count(*), array_agg(entity_id ORDER BY entity_id) INTO v_n, v_namen FROM g;
    IF v_n > 0 THEN
        INSERT INTO roh_behalten_protokoll (aktion, zeilen, bemerkung)
        VALUES (CASE WHEN p_behalten THEN 'markiert' ELSE 'entmarkiert' END, v_n,
                array_to_string(v_namen, ', '));
    END IF;
    RETURN v_n;
END
$$;

-- Kopiert die Rohzeilen markierter Entitäten vor p_bis, die noch nicht kopiert sind.
-- Fehler werden NICHT abgefangen: lzs_aufraeumen löscht dann nichts.
CREATE OR REPLACE FUNCTION _roh_behalten_sichern(p_bis timestamptz)
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_von timestamptz := coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis'),
                                  '-infinity'::timestamptz);
    v_n   bigint;
BEGIN
    IF p_bis IS NULL OR p_bis <= v_von THEN
        RETURN 0;
    END IF;
    INSERT INTO roh_behalten (zeit, entitaet_id, wert_num, wert_text, attribut_id)
    SELECT m.zeit, m.entitaet_id, m.wert_num, m.wert_text, m.attribut_id
    FROM messung m
    JOIN entitaet e ON e.id = m.entitaet_id AND e.roh_behalten
    WHERE m.zeit >= v_von AND m.zeit < p_bis;
    GET DIAGNOSTICS v_n = ROW_COUNT;
    INSERT INTO einstellung (name, wert) VALUES ('roh_behalten_bis', p_bis::text)
    ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
    IF v_n > 0 THEN
        INSERT INTO roh_behalten_protokoll (aktion, von, bis, zeilen)
        VALUES ('gesichert', CASE WHEN v_von = '-infinity' THEN NULL ELSE v_von END, p_bis, v_n);
    END IF;
    RETURN v_n;
END
$$;

-- Zeilen-Grenze aus dem Limit (100 Byte je Zeile)
CREATE OR REPLACE FUNCTION _roh_behalten_max_zeilen()
RETURNS bigint
LANGUAGE sql STABLE
SET search_path FROM CURRENT
AS $$
    SELECT floor(coalesce((SELECT wert::numeric FROM einstellung WHERE name = 'roh_behalten_limit_mb'), 500)
                 * 1048576 / 100)::bigint
$$;

-- Über dem Limit: älteste ganze Tage (UTC) löschen, bis höchstens 90 % belegt sind
CREATE OR REPLACE FUNCTION _roh_behalten_begrenzen()
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_max   bigint := _roh_behalten_max_zeilen();
    v_n     bigint := (SELECT count(*) FROM roh_behalten);
    v_ab    timestamptz;
    v_grenze timestamptz;
    v_weg   bigint;
BEGIN
    IF v_n <= v_max THEN
        RETURN 0;
    END IF;
    SELECT min(zeit) INTO v_ab FROM roh_behalten;
    -- Ziel 90 %: Ab der ersten Zeile, die bleiben soll, wird der ganze Tag (UTC) behalten;
    -- liegt man damit noch über dem Limit, fällt Tag für Tag mehr weg – nie mehr als nötig
    SELECT date_trunc('day', r.zeit, 'UTC') INTO v_grenze
    FROM roh_behalten r ORDER BY r.zeit
    OFFSET greatest(v_n - (v_max * 9 / 10), 0) LIMIT 1;
    WHILE (SELECT count(*) FROM roh_behalten WHERE zeit >= v_grenze) > v_max LOOP
        -- in UTC weiterzählen: "+ 1 day" auf timestamptz rechnet in der Zeitzone der
        -- Sitzung und wäre über eine Sommerzeitumstellung 23 oder 25 Stunden (011)
        v_grenze := (v_grenze AT TIME ZONE 'UTC' + INTERVAL '1 day') AT TIME ZONE 'UTC';
    END LOOP;
    DELETE FROM roh_behalten WHERE zeit < v_grenze;
    GET DIAGNOSTICS v_weg = ROW_COUNT;
    INSERT INTO roh_behalten_protokoll (aktion, von, bis, zeilen, bemerkung)
    VALUES ('gekuerzt', v_ab, v_grenze, v_weg,
            format('Limit %s Zeilen (%s MB) überschritten: %s Zeilen, danach %s',
                   v_max, (SELECT wert FROM einstellung WHERE name = 'roh_behalten_limit_mb'), v_n, v_n - v_weg));
    RAISE WARNING 'lzs_aufraeumen: roh_behalten über dem Limit, % Zeilen vor % gelöscht (Protokoll)', v_weg, v_grenze;
    RETURN v_weg;
END
$$;

-- Attributsätze, die 30 Tage nicht nachgeschlagen wurden und auf die nichts zeigt
CREATE OR REPLACE FUNCTION _attribute_aufraeumen()
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_kand int[];
    v_n    bigint;
BEGIN
    SELECT array_agg(id) INTO v_kand FROM attribut_satz WHERE zuletzt < now() - INTERVAL '30 days';
    IF v_kand IS NULL THEN
        RETURN 0;
    END IF;
    DELETE FROM attribut_satz s
    WHERE s.id = ANY (v_kand)
      AND s.zuletzt < now() - INTERVAL '30 days'
      AND NOT EXISTS (SELECT 1 FROM roh_behalten r WHERE r.attribut_id = s.id)
      AND s.id NOT IN (SELECT m.attribut_id FROM messung m
                       WHERE m.attribut_id = ANY (v_kand));
    GET DIAGNOSTICS v_n = ROW_COUNT;
    IF v_n > 0 THEN
        INSERT INTO roh_behalten_protokoll (aktion, zeilen, bemerkung)
        VALUES ('attribute', v_n, 'Attributsätze ohne Verweis, 30 Tage unbenutzt');
    END IF;
    RETURN v_n;
END
$$;

-- ------------------------------------------------------------ 3. Aufräumen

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
        -- Pflicht: erst behalten, dann löschen (ein Fehler hier bricht alles ab)
        PERFORM _roh_behalten_sichern(v_bis);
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
    -- Beiwerk: Fehler melden und protokollieren, Löschen nicht aufhalten
    BEGIN
        PERFORM _roh_behalten_begrenzen();
    EXCEPTION WHEN OTHERS THEN
        RAISE WARNING 'lzs_aufraeumen: roh_behalten begrenzen fehlgeschlagen: %', SQLERRM;
        INSERT INTO roh_behalten_protokoll (aktion, bemerkung) VALUES ('fehler', 'begrenzen: ' || SQLERRM);
    END;
    BEGIN
        PERFORM _attribute_aufraeumen();
    EXCEPTION WHEN OTHERS THEN
        RAISE WARNING 'lzs_aufraeumen: Attributsätze aufräumen fehlgeschlagen: %', SQLERRM;
        INSERT INTO roh_behalten_protokoll (aktion, bemerkung) VALUES ('fehler', 'attribute: ' || SQLERRM);
    END;
END
$$;

-- ------------------------------------------------------------ 4. Abfragen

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
    v_rb_ab  timestamptz;
    v_rb_bis timestamptz := '-infinity';
BEGIN
    IF v_stufe IS NOT NULL AND v_stufe NOT IN ('roh', '15', '60', 'tag') THEN
        RAISE EXCEPTION 'Unbekannte Stufe %, erlaubt: roh, 15, 60, tag', v_stufe;
    END IF;
    IF v_id IS NULL THEN
        RETURN;
    END IF;
    SELECT e.art INTO v_art FROM entitaet e WHERE e.id = v_id;

    -- Behaltene Rohdaten (010): Grenze zwischen roh_behalten und messung, nur wenn die
    -- Entität behaltene Zeilen hat (sonst bliebe nichts verborgen)
    SELECT min(r.zeit) INTO v_rb_ab FROM roh_behalten r WHERE r.entitaet_id = v_id;
    IF v_rb_ab IS NOT NULL THEN
        v_rb_bis := coalesce((SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'roh_behalten_bis'),
                             '-infinity'::timestamptz);
    END IF;

    IF v_stufe IS NULL THEN
        v_stufe := CASE
            WHEN v_span <= INTERVAL '2 days'  AND p_von > now() - INTERVAL '10 days' THEN 'roh'
            WHEN v_span <= INTERVAL '2 days'  AND v_rb_ab IS NOT NULL AND v_rb_ab <= p_von THEN 'roh'
            WHEN v_span <= INTERVAL '30 days' AND p_von > now() - INTERVAL '30 days' THEN '15'
            WHEN v_span <= INTERVAL '2 years' THEN '60'
            ELSE 'tag'
        END;
    END IF;

    -- Art "mittel": Zeitmittel; fehlt es (jüngstes, noch offenes Raster), der Mittelwert
    -- der Wertwechsel. Archiv (aus LTSS übernommen): unverändert dessen Mittelwert.
    IF v_stufe = 'roh' THEN
        RETURN QUERY
            SELECT x.zeit, x.wert_num, x.wert_text
            FROM (
                SELECT m.zeit, m.wert_num, m.wert_text
                FROM messung m
                WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis
                  AND m.zeit >= v_rb_bis
                UNION ALL
                SELECT r.zeit, r.wert_num, r.wert_text
                FROM roh_behalten r
                WHERE r.entitaet_id = v_id AND r.zeit >= p_von AND r.zeit < p_bis
            ) x
            ORDER BY x.zeit;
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

-- Stand für Board und Prüfung
CREATE OR REPLACE VIEW roh_behalten_stand AS
-- ohne interne Funktionen: Funktionen in Views laufen mit den Rechten des Aufrufers
SELECT (SELECT count(*) FROM entitaet WHERE roh_behalten)                        AS entitaeten,
       z.zeilen,
       g.max_zeilen,
       round(100.0 * z.zeilen / nullif(g.max_zeilen, 0), 1)                      AS belegt_prozent,
       z.zeilen >= g.max_zeilen * 8 / 10                                         AS warnung,
       g.limit_mb,
       round(pg_total_relation_size('roh_behalten') / 1048576.0, 1)              AS datei_mb,
       z.aelteste, z.juengste,
       (SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis') AS gesichert_bis
FROM (SELECT count(*) AS zeilen, min(zeit) AS aelteste, max(zeit) AS juengste FROM roh_behalten) z,
     (SELECT l.mb AS limit_mb, floor(l.mb * 1048576 / 100)::bigint AS max_zeilen
      FROM (SELECT coalesce((SELECT wert::numeric FROM einstellung
                             WHERE name = 'roh_behalten_limit_mb'), 500) AS mb) l) g;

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

REVOKE ALL ON FUNCTION setze_roh_behalten(text[], boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION _roh_behalten_sichern(timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _roh_behalten_max_zeilen() FROM PUBLIC;
REVOKE ALL ON FUNCTION _roh_behalten_begrenzen() FROM PUBLIC;
REVOKE ALL ON FUNCTION _attribute_aufraeumen() FROM PUBLIC;
REVOKE ALL ON FUNCTION register_attribut(bytea, jsonb) FROM PUBLIC;

DO $$
DECLARE
    w text := current_schema() || '_writer';
    r text := current_schema() || '_reader';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION register_attribut(bytea, jsonb) TO %I', w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION setze_roh_behalten(text[], boolean) TO %I', w);
        EXECUTE format('GRANT SELECT ON roh_behalten_stand TO %I', w);
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('GRANT SELECT ON roh_behalten_stand TO %I', r);
        EXECUTE format('GRANT EXECUTE ON FUNCTION werte(text, timestamptz, timestamptz, text) TO %I', r);
    END IF;
END $$;

INSERT INTO schema_version (version, skript) VALUES (10, '010_roh_behalten.sql')
ON CONFLICT (version) DO NOTHING;

\echo
\echo '== 010 eingespielt. Stand:'
SELECT * FROM roh_behalten_stand;
