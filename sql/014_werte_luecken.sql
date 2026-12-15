-- Langzeitspeicher (lzs) – werte() mit max_punkte und sichtbaren Lücken (Punkte 2+3)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 014_werte_luecken.sql
--
-- Setzt 013 voraus. Kann gefahrlos mehrfach laufen. Ändert und löscht keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.32 einspielen (kennt Schema-Version 14),
-- dann dieses Skript.
-- 0.1.35 (13.12.2026): _luecken() wertet Lücken im Lieferprotokoll nur noch mit Lebenszeichen
-- der Integration als keine_daten (siehe unten) und liest nur den Zustand vor dem Zeitraum
-- plus die Ereignisse darin; lieferung_24h zählt Lebenszeichen nicht. Bestehende Installationen
-- spielen 014 einfach erneut ein (Schema-Version bleibt 14). Reihenfolge zur Integration 0.1.35
-- egal: Ohne Lebenszeichen gilt eine Ruhezeit als unverändert, mit altem 014 decken die
-- Lebenszeichen die Ruhezeit ab.
-- 0.1.36 (13.12.2026): max_punkte zählt im Rohpfad die zusätzlichen Lückenzeilen mit; leere
-- schema_version bricht ab. Wieder einfach erneut einspielen (Schema-Version bleibt 14).
-- 0.1.40 (15.12.2026): Fehler-Entitäten aller Namen der Basis-ID (auch frühere Namen/zweiter
-- Alias); bei gleichzeitigen Meldungen gilt fest "Ausfall vor wieder gültig", im Zustand vor dem
-- Zeitraum wie im Zeitraum (vorher konnte LIMIT 1 zufällig wählen: breites und enges Fenster
-- widersprachen sich). Erneut einspielen (Version bleibt 14), danach 997 neu.
-- 0.1.39 (14.12.2026): Abfrage über einen Alias zeigt Ausfälle der Fehler-Entität jetzt genauso
-- wie über den kanonischen Namen (vorher "unveraendert"). Erneut einspielen (Version bleibt 14).
--
-- werte(entity, von, bis, stufe DEFAULT NULL, max_punkte DEFAULT NULL)
--   -> zeit, wert, text_wert, status
--
-- 1. max_punkte: Ohne feste Stufe wird die feinste Stufe gewählt, die höchstens so viele
--    Punkte liefert: roh (wenn vorhanden und die Zeilenzahl passt), sonst 15 min (nur
--    innerhalb von 30 Tagen), 60 min, Tag. Passt nicht einmal die Tagesstufe, kommt sie
--    trotzdem (es wird nie über Tage hinaus zusammengefasst). Ohne max_punkte bleibt die
--    bisherige Wahl nach Zeitraum.
-- 2. Lücken: Die Stufen liefern jetzt jedes Raster im Zeitraum (bis jetzt), nicht nur die
--    mit Einträgen. Status je Zeile:
--      wert         Raster mit Einträgen (Wert wie bisher)
--      unveraendert kein Eintrag, Sensor hat sich nicht geändert: der letzte Wert gilt weiter
--                   (das ist der tatsächliche Zustand, keine Interpolation)
--      ausfall      Sensor war ausgefallen: Fehler-Entität (013) oder Ausfall-Markierung in den
--                   Rohdaten, oder ein Raster nur mit Ausfällen. Wert NULL.
--      keine_daten  HA hat in der Zeit nachweislich nichts geliefert oder es ist noch kein Wert
--                   bekannt. Wert NULL. "Nachweislich" heißt (0.1.35): Die Integration schreibt
--                   ab 0.1.35 mindestens jede Minute ein Lebenszeichen ins Lieferprotokoll
--                   (Zeile mit zeilen_soll = 0, von = Ende des vorigen Lebenszeichens). Eine
--                   Lücke im Protokoll zählt nur, wenn direkt davor (≤ 10 min) ein Lebenszeichen
--                   steht. Ohne Lebenszeichen (ältere Integration, Zeit vor dem Update) gibt
--                   es dafür keinen Beleg: Die Zeit gilt als unverändert, der letzte Wert gilt
--                   weiter. Bis 0.1.34 wurde jede Ruhezeit über 5 min fälschlich zu keine_daten,
--                   weil die Integration nur bei Zustandsänderungen liefert.
--    Rohdaten: wie bisher, dazu je Lücke (Ausfall laut Fehler-Entität, keine Lieferung)
--    eine NULL-Zeile an ihrem Beginn, damit ein Graph dort abreißt.
--    Interpoliert wird nichts.
-- 3. Signatur geändert (5 Parameter, 4 Spalten): Aufrufe mit 3 oder 4 Parametern laufen
--    unverändert, "SELECT *" bekommt die zusätzliche Spalte status.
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 13 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION '013 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

-- Lücken im Lieferprotokoll schnell finden
CREATE INDEX IF NOT EXISTS lieferung_von ON lieferung (von);
-- Lebenszeichen der Integration (0.1.35): Zeilen ohne Datensätze
CREATE INDEX IF NOT EXISTS lieferung_lebenszeichen ON lieferung (bis) WHERE zeilen_soll = 0;

-- Lebenszeichen zählen nicht als Lieferung (Sensor "Lieferungen 24h" bleibt vergleichbar)
CREATE OR REPLACE VIEW lieferung_24h AS
SELECT count(*)                                  AS lieferungen,
       coalesce(sum(zeilen_ist), 0)              AS zeilen,
       max(empfangen)                            AS letzte,
       count(*) FILTER (WHERE zeilen_ist IS DISTINCT FROM zeilen_soll) AS abweichungen
FROM lieferung
WHERE empfangen > now() - INTERVAL '24 hours'
  AND zeilen_soll <> 0;

-- Lücken einer Entität, die den Zeitraum berühren (Beginn kann davor liegen, ende NULL = läuft).
CREATE OR REPLACE FUNCTION _luecken(p_id int, p_entity text, p_von timestamptz, p_bis timestamptz)
RETURNS TABLE (beginn timestamptz, ende timestamptz, status text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH g AS (
        SELECT coalesce((SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'roh_behalten_bis'),
                        '-infinity'::timestamptz) AS rb
    ), n AS (
        -- 0.1.40: alle Namen der Basis-ID (kanonisch, jeder Alias, der übergebene Name). Vorher nur
        -- kanonisch + übergeben: eine Fehlerreihe unter einem früheren Namen fehlte je nach Abfrage.
        SELECT k.entity_id AS name FROM entitaet k WHERE k.id = p_id
        UNION SELECT a.alias FROM entitaet_alias a WHERE a.entitaet_id = p_id
        UNION SELECT p_entity
    ), f AS (
        -- Fehler-Entitäten dieser Namen, auch wenn der Fehlername selbst nur noch als Alias existiert
        SELECT e.id FROM entitaet e JOIN n ON e.entity_id = n.name || '#f1g'
        UNION
        SELECT a.entitaet_id FROM entitaet_alias a JOIN n ON a.alias = n.name || '#f1g'
    ), ev AS (
        -- 0.1.35: je Quelle nur die Ereignisse im Zeitraum plus der jüngste Zustand davor –
        -- vorher wurden alle Rohdaten der Entität bis p_bis gelesen.
        -- Fehler-Entität (013): Code > 0 Ausfall, 0 wieder gültig
        SELECT m.zeit, (m.wert_num > 0) AS aus
        FROM messung m JOIN f ON f.id = m.entitaet_id, g
        WHERE m.zeit >= greatest(g.rb, p_von) AND m.zeit < p_bis AND m.wert_num IS NOT NULL
        UNION ALL
        SELECT r.zeit, (r.wert_num > 0)
        FROM roh_behalten r JOIN f ON f.id = r.entitaet_id
        WHERE r.zeit >= p_von AND r.zeit < p_bis AND r.wert_num IS NOT NULL
        UNION ALL
        -- Ausfall-Markierungen in den Rohdaten (Lücken-Modus null/übergang)
        SELECT m.zeit, (m.wert_num IS NULL AND m.wert_text IS NULL)
        FROM messung m
        WHERE m.entitaet_id = p_id AND m.zeit >= p_von AND m.zeit < p_bis
        UNION ALL
        (SELECT v.zeit, v.aus FROM (
            (SELECT m.zeit, (m.wert_num > 0) AS aus
             FROM messung m JOIN f ON f.id = m.entitaet_id, g
             WHERE m.zeit >= g.rb AND m.zeit < p_von AND m.wert_num IS NOT NULL
             ORDER BY m.zeit DESC, (m.wert_num > 0) DESC LIMIT 1)
            UNION ALL
            (SELECT r.zeit, (r.wert_num > 0)
             FROM roh_behalten r JOIN f ON f.id = r.entitaet_id
             WHERE r.zeit < p_von AND r.wert_num IS NOT NULL
             ORDER BY r.zeit DESC, (r.wert_num > 0) DESC LIMIT 1)
            UNION ALL
            (SELECT m.zeit, (m.wert_num IS NULL AND m.wert_text IS NULL)
             FROM messung m
             WHERE m.entitaet_id = p_id AND m.zeit < p_von
             ORDER BY m.zeit DESC, (m.wert_num IS NULL AND m.wert_text IS NULL) DESC LIMIT 1)
         ) v ORDER BY v.zeit DESC, v.aus DESC LIMIT 1)
        -- Vorrangregel (0.1.40), überall gleich: mehrere Meldungen zum selben Zeitpunkt -> Ausfall
        -- gewinnt. Im Zeitraum sortiert w nach (zeit, aus), d. h. der Ausfall kommt zuletzt und gilt.
    ), w AS (
        SELECT zeit, aus, lag(aus) OVER (ORDER BY zeit, aus) AS vorher FROM ev
    ), wechsel AS (
        SELECT zeit, aus FROM w WHERE aus IS DISTINCT FROM coalesce(vorher, false)
    ), aus AS (
        SELECT zeit AS beginn, lead(zeit) OVER (ORDER BY zeit) AS ende, aus FROM wechsel
    ), lf AS (
        SELECT l.von, l.bis FROM lieferung l
        WHERE l.von >= p_von - INTERVAL '1 day' AND l.von < p_bis
        UNION
        (SELECT l.von, l.bis FROM lieferung l WHERE l.von < p_von - INTERVAL '1 day' ORDER BY l.von DESC LIMIT 1)
    ), lo AS (
        SELECT von, max(bis) OVER (ORDER BY von ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS bis_vorher
        FROM lf
    )
    SELECT a.beginn, a.ende, 'ausfall'::text FROM aus a
    WHERE a.aus AND coalesce(a.ende, 'infinity') > p_von
    UNION ALL
    -- Lücke im Protokoll: nur mit Lebenszeichen direkt davor ein Beleg für "nichts geliefert"
    SELECT lo.bis_vorher, lo.von, 'keine_daten' FROM lo
    WHERE lo.von > lo.bis_vorher + INTERVAL '5 minutes' AND lo.von > p_von
      AND EXISTS (SELECT 1 FROM lieferung h
                  WHERE h.zeilen_soll = 0 AND h.bis <= lo.bis_vorher
                    AND h.bis > lo.bis_vorher - INTERVAL '10 minutes')
    UNION ALL
    SELECT x.bis, NULL::timestamptz, 'keine_daten'
    FROM (SELECT max(lf.bis) AS bis FROM lf) x
    WHERE x.bis < least(p_bis, now()) - INTERVAL '5 minutes'
      AND EXISTS (SELECT 1 FROM lieferung h
                  WHERE h.zeilen_soll = 0 AND h.bis <= x.bis AND h.bis > x.bis - INTERVAL '10 minutes')
$$;

DROP FUNCTION IF EXISTS werte(text, timestamptz, timestamptz, text);
CREATE OR REPLACE FUNCTION werte(p_entity text, p_von timestamptz, p_bis timestamptz,
                                 p_stufe text DEFAULT NULL, p_max_punkte int DEFAULT NULL)
RETURNS TABLE (zeit timestamptz, wert double precision, text_wert text, status text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
SET timezone TO 'Europe/Berlin'   -- Tagesraster: generate_series springt Kalendertage
AS $$
DECLARE
    v_id     int := entitaet_nummer(p_entity);
    v_art    text;
    v_stufe  text := p_stufe;
    v_span   interval := p_bis - p_von;
    v_rb_ab  timestamptz;
    v_rb_bis timestamptz := '-infinity';
    v_roh_ok boolean;
    v_n      bigint;
    v_raster interval;
    v_start  timestamptz;
    v_ende   timestamptz;
    v_num    double precision;     -- letzter bekannter Wert (gilt weiter, solange nichts kommt)
    v_txt    text;
    v_lb     timestamptz[];
    v_le     timestamptz[];
    v_ls     text[];
    v_i      int;
    v_st     text;
    r        record;
BEGIN
    IF v_stufe IS NOT NULL AND v_stufe NOT IN ('roh', '15', '60', 'tag') THEN
        RAISE EXCEPTION 'Unbekannte Stufe %, erlaubt: roh, 15, 60, tag', v_stufe;
    END IF;
    IF p_max_punkte IS NOT NULL AND p_max_punkte < 1 THEN
        RAISE EXCEPTION 'max_punkte muss mindestens 1 sein (ist %)', p_max_punkte;
    END IF;
    IF v_id IS NULL OR p_bis <= p_von THEN
        RETURN;
    END IF;
    SELECT e.art INTO v_art FROM entitaet e WHERE e.id = v_id;

    -- Behaltene Rohdaten (010): Grenze zwischen roh_behalten und messung
    SELECT min(rb.zeit) INTO v_rb_ab FROM roh_behalten rb WHERE rb.entitaet_id = v_id;
    IF v_rb_ab IS NOT NULL THEN
        v_rb_bis := coalesce((SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'roh_behalten_bis'),
                             '-infinity'::timestamptz);
    END IF;
    v_roh_ok := p_von > now() - INTERVAL '10 days' OR (v_rb_ab IS NOT NULL AND v_rb_ab <= p_von);

    IF v_stufe IS NULL AND p_max_punkte IS NOT NULL THEN
        IF v_roh_ok THEN
            SELECT count(*) INTO v_n FROM (
                SELECT 1 FROM messung m WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis
                                         AND m.zeit >= v_rb_bis
                UNION ALL
                SELECT 1 FROM roh_behalten rb WHERE rb.entitaet_id = v_id AND rb.zeit >= p_von AND rb.zeit < p_bis) x;
            IF v_n <= p_max_punkte THEN
                -- 0.1.36: die Lückenzeilen, die der Rohpfad zusätzlich ausgibt, zählen mit
                -- (vorher konnte werte() dadurch mehr als max_punkte Zeilen liefern)
                SELECT v_n + count(*) INTO v_n
                FROM _luecken(v_id, p_entity, p_von, p_bis) l
                WHERE l.beginn < p_bis
                  AND NOT EXISTS (SELECT 1 FROM messung m2
                                  WHERE m2.entitaet_id = v_id AND m2.zeit = greatest(l.beginn, p_von)
                                    AND m2.wert_num IS NULL AND m2.wert_text IS NULL);
            END IF;
            IF v_n <= p_max_punkte THEN
                v_stufe := 'roh';
            END IF;
        END IF;
        IF v_stufe IS NULL THEN
            v_stufe := CASE
                WHEN p_von > now() - INTERVAL '30 days'
                     AND ceil(extract(epoch FROM v_span) / 900) <= p_max_punkte THEN '15'
                WHEN ceil(extract(epoch FROM v_span) / 3600) <= p_max_punkte THEN '60'
                ELSE 'tag'
            END;
        END IF;
    ELSIF v_stufe IS NULL THEN
        v_stufe := CASE
            WHEN v_span <= INTERVAL '2 days'  AND p_von > now() - INTERVAL '10 days' THEN 'roh'
            WHEN v_span <= INTERVAL '2 days'  AND v_rb_ab IS NOT NULL AND v_rb_ab <= p_von THEN 'roh'
            WHEN v_span <= INTERVAL '30 days' AND p_von > now() - INTERVAL '30 days' THEN '15'
            WHEN v_span <= INTERVAL '2 years' THEN '60'
            ELSE 'tag'
        END;
    END IF;

    -- ------------------------------------------------------------ Rohdaten
    IF v_stufe = 'roh' THEN
        RETURN QUERY
            SELECT x.zeit, x.wert_num, x.wert_text, x.st
            FROM (
                SELECT m.zeit, m.wert_num, m.wert_text,
                       CASE WHEN m.wert_num IS NULL AND m.wert_text IS NULL THEN 'ausfall' ELSE 'wert' END AS st,
                       1 AS rang
                FROM messung m
                WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis AND m.zeit >= v_rb_bis
                UNION ALL
                SELECT rb.zeit, rb.wert_num, rb.wert_text,
                       CASE WHEN rb.wert_num IS NULL AND rb.wert_text IS NULL THEN 'ausfall' ELSE 'wert' END,
                       1
                FROM roh_behalten rb
                WHERE rb.entitaet_id = v_id AND rb.zeit >= p_von AND rb.zeit < p_bis
                UNION ALL
                -- Beginn jeder Lücke als NULL-Zeile (eine Ausfall-Markierung steht schon da)
                SELECT greatest(l.beginn, p_von), NULL::double precision, NULL::text, l.status, 0
                FROM _luecken(v_id, p_entity, p_von, p_bis) l
                WHERE l.beginn < p_bis
                  AND NOT EXISTS (SELECT 1 FROM messung m2
                                  WHERE m2.entitaet_id = v_id AND m2.zeit = greatest(l.beginn, p_von)
                                    AND m2.wert_num IS NULL AND m2.wert_text IS NULL)
            ) x
            ORDER BY x.zeit, x.rang;
        RETURN;
    END IF;

    -- ------------------------------------------------------------ Stufen: jedes Raster
    v_raster := CASE v_stufe WHEN '15' THEN INTERVAL '15 minutes' WHEN '60' THEN INTERVAL '1 hour'
                             ELSE INTERVAL '1 day' END;
    v_start := CASE WHEN v_stufe = 'tag' THEN time_bucket(INTERVAL '1 day', p_von, 'Europe/Berlin')
                    ELSE time_bucket(v_raster, p_von) END;
    IF v_start < p_von THEN
        v_start := v_start + v_raster;   -- nur Raster, die im Zeitraum beginnen (wie bisher)
    END IF;
    v_ende := least(p_bis, now());

    -- Letzter bekannter Wert vor dem ersten Raster
    SELECT x.letzter, x.letzter_text INTO v_num, v_txt FROM (
        (SELECT s.zeit, s.letzter, s.letzter_text FROM stufe_15 s
         WHERE v_stufe = '15' AND s.entitaet_id = v_id AND s.zeit < v_start
           AND (s.letzter IS NOT NULL OR s.letzter_text IS NOT NULL)
         ORDER BY s.zeit DESC LIMIT 1)
        UNION ALL
        (SELECT s.zeit, s.letzter, s.letzter_text FROM stufe_60 s
         WHERE s.entitaet_id = v_id AND s.zeit + INTERVAL '1 hour' <= v_start
           AND (s.letzter IS NOT NULL OR s.letzter_text IS NOT NULL)
         ORDER BY s.zeit DESC LIMIT 1)
        UNION ALL
        (SELECT a.zeit, a.letzter, a.letzter_text FROM archiv_stunde a
         WHERE a.entitaet_id = v_id AND a.zeit + INTERVAL '1 hour' <= v_start
           AND (a.letzter IS NOT NULL OR a.letzter_text IS NOT NULL)
         ORDER BY a.zeit DESC LIMIT 1)
    ) x ORDER BY x.zeit DESC LIMIT 1;

    -- Lücken als Arrays (nach Beginn sortiert), zum Durchgehen neben den Rastern
    SELECT array_agg(l.beginn ORDER BY l.beginn), array_agg(coalesce(l.ende, 'infinity') ORDER BY l.beginn),
           array_agg(l.status ORDER BY l.beginn)
    INTO v_lb, v_le, v_ls
    FROM _luecken(v_id, p_entity, v_start, v_ende) l;

    FOR r IN
        WITH raster AS (
            SELECT g AS zeit FROM generate_series(v_start, v_ende - INTERVAL '1 microsecond', v_raster) g
        ), d AS (
            -- dieselben Quellen wie bisher (Archiv vor start_neu, Stufe danach, Zeitmittel)
            SELECT s.zeit, s.anzahl, s.letzter, s.letzter_text,
                   CASE WHEN v_art = 'letzter' THEN s.letzter
                        ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END AS w
            FROM stufe_15 s
            LEFT JOIN zeitmittel_15 z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
            WHERE v_stufe = '15' AND s.entitaet_id = v_id AND s.zeit >= v_start AND s.zeit < v_ende
            UNION ALL
            SELECT a.zeit, a.anzahl, a.letzter, a.letzter_text,
                   CASE WHEN v_art = 'letzter' THEN a.letzter ELSE a.summe / nullif(a.anzahl, 0) END
            FROM archiv_stunde a
            WHERE v_stufe = '60' AND a.entitaet_id = v_id AND a.zeit >= v_start AND a.zeit < v_ende
              AND a.zeit + INTERVAL '1 hour' <= start_neu()
            UNION ALL
            SELECT s.zeit, s.anzahl, s.letzter, s.letzter_text,
                   CASE WHEN v_art = 'letzter' THEN s.letzter
                        ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END
            FROM stufe_60 s
            LEFT JOIN zeitmittel_60 z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
            WHERE v_stufe = '60' AND s.entitaet_id = v_id AND s.zeit >= v_start AND s.zeit < v_ende
              AND s.zeit + INTERVAL '1 hour' > start_neu()
            UNION ALL
            SELECT a.zeit, a.anzahl, a.letzter, a.letzter_text,
                   CASE WHEN v_art = 'letzter' THEN a.letzter ELSE a.summe / nullif(a.anzahl, 0) END
            FROM archiv_tag a
            WHERE v_stufe = 'tag' AND a.entitaet_id = v_id AND a.zeit >= v_start AND a.zeit < v_ende
              AND tag_ende(a.zeit) <= start_neu()
            UNION ALL
            SELECT s.zeit, s.anzahl, s.letzter, s.letzter_text,
                   CASE WHEN v_art = 'letzter' THEN s.letzter
                        ELSE coalesce(z.integral / nullif(z.dauer, 0), s.summe / nullif(s.anzahl, 0)) END
            FROM stufe_tag s
            LEFT JOIN zeitmittel_tag z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
            WHERE v_stufe = 'tag' AND s.entitaet_id = v_id AND s.zeit >= v_start AND s.zeit < v_ende
              AND tag_ende(s.zeit) > start_neu()
        )
        SELECT ra.zeit, d.anzahl, d.letzter, d.letzter_text, d.w, (d.zeit IS NOT NULL) AS da
        FROM raster ra LEFT JOIN d ON d.zeit = ra.zeit
        ORDER BY ra.zeit
    LOOP
        IF r.da AND (r.anzahl > 0 OR r.letzter_text IS NOT NULL) THEN
            zeit := r.zeit; wert := r.w; text_wert := r.letzter_text; status := 'wert';
            v_num := coalesce(r.letzter, v_num);
            v_txt := coalesce(r.letzter_text, v_txt);
            RETURN NEXT;
            CONTINUE;
        END IF;
        IF r.da THEN
            -- Raster nur mit Ausfall-Markierungen (anzahl 0)
            zeit := r.zeit; wert := NULL; text_wert := NULL; status := 'ausfall';
            v_num := NULL; v_txt := NULL;
            RETURN NEXT;
            CONTINUE;
        END IF;
        -- Kein Eintrag: Lücke zu diesem Zeitpunkt? Ausfall geht vor keine_daten.
        v_st := NULL;
        IF v_lb IS NOT NULL THEN
            FOR v_i IN 1 .. array_length(v_lb, 1) LOOP
                EXIT WHEN v_lb[v_i] > r.zeit;
                IF v_le[v_i] > r.zeit THEN
                    IF v_ls[v_i] = 'ausfall' THEN
                        v_st := 'ausfall';
                    ELSIF v_st IS NULL THEN
                        v_st := v_ls[v_i];
                    END IF;
                END IF;
            END LOOP;
        END IF;
        zeit := r.zeit;
        IF v_st IS NOT NULL THEN
            wert := NULL; text_wert := NULL; status := v_st;
        ELSIF v_num IS NULL AND v_txt IS NULL THEN
            wert := NULL; text_wert := NULL; status := 'keine_daten';
        ELSE
            wert := v_num; text_wert := v_txt; status := 'unveraendert';
        END IF;
        RETURN NEXT;
    END LOOP;
END
$$;

-- Härtung und Rechte wie die übrigen Skripte
ALTER FUNCTION _luecken(int, text, timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION werte(text, timestamptz, timestamptz, text, int) SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION _luecken(int, text, timestamptz, timestamptz) FROM PUBLIC;
DO $$
DECLARE
    w text := current_schema() || '_writer';
    r text := current_schema() || '_reader';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION werte(text, timestamptz, timestamptz, text, int) TO %I', r);
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION werte(text, timestamptz, timestamptz, text, int) TO %I', w);
    END IF;
END $$;

INSERT INTO schema_version (version, skript) VALUES (14, '014_werte_luecken.sql')
ON CONFLICT (version) DO NOTHING;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'schema_version'
                 AND column_name = 'erstellt') THEN
        EXECUTE 'UPDATE schema_version SET erstellt = DATE ''2026-12-10'' WHERE version = 14 AND erstellt IS NULL';
    END IF;
END $$;
COMMIT;

SELECT version, skript, eingespielt FROM schema_version ORDER BY version DESC LIMIT 1;
