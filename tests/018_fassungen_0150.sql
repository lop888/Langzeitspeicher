-- NUR FÜR TESTS – nicht auf einem Server einspielen.
-- Die drei Funktionen aus 018_markierungen.sql im Stand 0.1.50 (vor den Korrekturen aus 0.1.51):
-- _marken_festschreiben, _luecken und werte, unverändert übernommen. tests/test_018_pg.py spielt sie
-- in ein Wegwerf-Schema über das aktuelle 018 und prüft, dass die Tests 65–67 des Selbsttests 993
-- damit fehlschlagen (Gegenprobe) und dass ein erneutes Einspielen von 018 den Stand herstellt.
--   psql -v schema=<wegwerf-schema> -f tests/018_fassungen_0150.sql
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
DO $$ BEGIN
    IF current_schema() IN ('lzs', 'lzs_test') THEN
        RAISE EXCEPTION 'Testdatei – nicht in lzs/lzs_test einspielen';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION _marken_festschreiben(p_bis timestamptz)
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_n bigint;
BEGIN
    IF p_bis IS NULL THEN
        RETURN 0;
    END IF;
    -- 1. Offene Ausfälle schließen: der nächste gültige Eintrag nach dem Beginn. Er liegt noch in
    --    den Rohdaten, weil dieser Lauf vor jedem Löschen kommt (Rohdaten bleiben 10 Tage).
    UPDATE ausfall_marke a
    SET ende = x.zeit
    FROM (SELECT o.entitaet_id, o.beginn,
                 (SELECT min(m.zeit) FROM messung m
                  WHERE m.entitaet_id = o.entitaet_id AND m.zeit > o.beginn
                    AND (m.wert_num IS NOT NULL OR m.wert_text IS NOT NULL)) AS zeit
          FROM ausfall_marke o WHERE o.ende IS NULL) x
    WHERE a.entitaet_id = x.entitaet_id AND a.beginn = x.beginn AND x.zeit IS NOT NULL;

    -- 2. Neue Ausfälle aus den Rohzeilen vor p_bis. Nur Entitäten, die dort überhaupt eine
    --    Markierung haben (im Modus "verwerfen": keine – dann ist hier nichts zu tun).
    --    Je Entität und Zeitpunkt ein Stand; stehen dort Markierung und gültiger Eintrag
    --    zugleich, gilt der gültige (wie beim Zeitmittel und bei letzter_wert).
    WITH kand AS (
        SELECT DISTINCT m.entitaet_id AS e FROM messung m
        WHERE m.zeit < p_bis AND m.wert_num IS NULL AND m.wert_text IS NULL
    ), r AS (
        SELECT m.entitaet_id AS e, m.zeit, bool_and(m.wert_num IS NULL AND m.wert_text IS NULL) AS mk
        FROM messung m JOIN kand k ON k.e = m.entitaet_id
        WHERE m.zeit < p_bis
        GROUP BY 1, 2
    ), w AS (
        SELECT e, zeit, mk, lag(mk) OVER (PARTITION BY e ORDER BY zeit) AS vor FROM r
    )
    INSERT INTO ausfall_marke (entitaet_id, beginn, ende)
    SELECT w.e, w.zeit,
           (SELECT min(m2.zeit) FROM messung m2
            WHERE m2.entitaet_id = w.e AND m2.zeit > w.zeit
              AND (m2.wert_num IS NOT NULL OR m2.wert_text IS NOT NULL))
    FROM w
    WHERE w.mk
      AND (w.vor = false
           -- erste Zeile der Entität in diesen Rohdaten: neu, wenn kein festgehaltener Ausfall sie deckt
           OR (w.vor IS NULL AND NOT EXISTS (
                   SELECT 1 FROM ausfall_marke a
                   WHERE a.entitaet_id = w.e AND a.beginn < w.zeit AND (a.ende IS NULL OR a.ende > w.zeit))))
    ON CONFLICT (entitaet_id, beginn) DO NOTHING;
    GET DIAGNOSTICS v_n = ROW_COUNT;
    RETURN v_n;
END
$$;

CREATE OR REPLACE FUNCTION _luecken(p_id int, p_entity text, p_von timestamptz, p_bis timestamptz)
RETURNS TABLE (beginn timestamptz, ende timestamptz, status text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH g AS (
        SELECT coalesce((SELECT e.wert::timestamptz FROM einstellung e WHERE e.name = 'roh_behalten_bis'),
                        '-infinity'::timestamptz) AS rb
    ), n AS (
        -- alle Namen der Basis-ID (kanonisch, jeder Alias, der übergebene Name)
        SELECT k.entity_id AS name FROM entitaet k WHERE k.id = p_id
        UNION SELECT a.alias FROM entitaet_alias a WHERE a.entitaet_id = p_id
        UNION SELECT p_entity
    ), f AS (
        -- Fehler-Entitäten dieser Namen, auch wenn der Fehlername selbst nur noch als Alias existiert
        SELECT e.id FROM entitaet e JOIN n ON e.entity_id = n.name || '#f1g'
        UNION
        SELECT a.entitaet_id FROM entitaet_alias a JOIN n ON a.alias = n.name || '#f1g'
    ), ev AS (
        -- je Quelle nur die Ereignisse im Zeitraum plus der jüngste Zustand davor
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
        -- 018: festgehaltene Markierungs-Ausfälle (ihre Rohzeilen sind gelöscht): Beginn und Ende
        SELECT a.beginn, true FROM ausfall_marke a
        WHERE a.entitaet_id = p_id AND a.beginn >= p_von AND a.beginn < p_bis
        UNION ALL
        SELECT a.ende, false FROM ausfall_marke a
        WHERE a.entitaet_id = p_id AND a.ende >= p_von AND a.ende < p_bis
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
            UNION ALL
            (SELECT a.beginn, true FROM ausfall_marke a
             WHERE a.entitaet_id = p_id AND a.beginn < p_von
             ORDER BY a.beginn DESC LIMIT 1)
            UNION ALL
            (SELECT a.ende, false FROM ausfall_marke a
             WHERE a.entitaet_id = p_id AND a.ende < p_von
             ORDER BY a.ende DESC LIMIT 1)
         ) v ORDER BY v.zeit DESC, v.aus DESC LIMIT 1)
        -- Vorrangregel: mehrere Meldungen zum selben Zeitpunkt -> Ausfall gewinnt
    ), w AS (
        SELECT zeit, aus, lag(aus) OVER (ORDER BY zeit, aus) AS vorher FROM ev
    ), wechsel AS (
        SELECT zeit, aus FROM w WHERE aus IS DISTINCT FROM coalesce(vorher, false)
    ), aus AS (
        SELECT zeit AS beginn, lead(zeit) OVER (ORDER BY zeit) AS ende, aus FROM wechsel
    ), lz AS (
        -- 015: nur Lebenszeichen, ab dem letzten vor (p_von - 1 Tag), über den Teilindex in
        -- Zeitreihenfolge (ein Bereich, keine Sortierung)
        SELECT l.von, l.bis FROM lieferung l
        WHERE l.zeilen_soll = 0 AND l.von < p_bis
          AND l.von >= coalesce((SELECT max(l2.von) FROM lieferung l2
                                 WHERE l2.zeilen_soll = 0 AND l2.von < p_von - INTERVAL '1 day'),
                                p_von - INTERVAL '1 day')
    ), lo AS (
        SELECT von, max(bis) OVER (ORDER BY von ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS bis_vorher
        FROM lz
    )
    SELECT a.beginn, a.ende, 'ausfall'::text FROM aus a
    WHERE a.aus AND coalesce(a.ende, 'infinity') > p_von
    UNION
    -- Lücke in der Lebenszeichen-Kette (das Lebenszeichen davor ist der Beleg)
    SELECT lo.bis_vorher, lo.von, 'keine_daten' FROM lo
    WHERE lo.von > lo.bis_vorher + INTERVAL '5 minutes' AND lo.von > p_von
    UNION
    -- offene Lücke am Ende: letztes Lebenszeichen zu lange her
    SELECT x.bis, NULL::timestamptz, 'keine_daten'
    FROM (SELECT max(lz.bis) AS bis FROM lz) x
    WHERE x.bis < least(p_bis, now()) - INTERVAL '5 minutes'
      -- 017: endet der Zeitraum mitten in einer schon festgehaltenen Lücke, kam sie doppelt
      -- (hier offen, unten mit ihrem Ende) und werte(..., 'roh') gab zwei Lückenzeilen aus
      AND NOT EXISTS (SELECT 1 FROM luecke u WHERE u.beginn = x.bis)
    UNION
    -- 015: festgehaltene Lücken (überleben das Aufräumen des Protokolls nach 30 Tagen);
    -- eine Lücke, die noch im Protokoll steht, kommt oben identisch und fällt durch UNION weg
    SELECT u.beginn, u.ende, 'keine_daten' FROM luecke u
    WHERE u.ende > p_von AND u.beginn < p_bis
$$;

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
    v_neu    boolean;              -- 017: der Zeitraum beginnt nicht vor start_neu
    v_gt     timestamptz;          -- 018: Beginn des Tages, in dem start_neu liegt (leer: start_neu ist Mitternacht)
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
    -- 017: Rohdaten und die 15-Minuten-Stufe gibt es erst ab start_neu. Beginnt der Zeitraum
    -- davor, wählt die Automatik die Stundenstufe (Archiv und Stufe schließen dort lückenlos an);
    -- vorher blieb in den ersten 10 bzw. 30 Tagen nach dem Start der Teil vor start_neu leer
    -- oder zeigte einen alten Stand als "unveraendert". Eine ausdrücklich verlangte Stufe bleibt.
    v_neu := coalesce(p_von >= start_neu(), true);
    v_roh_ok := (p_von > now() - INTERVAL '10 days' AND v_neu) OR (v_rb_ab IS NOT NULL AND v_rb_ab <= p_von);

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
                WHEN p_von > now() - INTERVAL '30 days' AND v_neu
                     AND ceil(extract(epoch FROM v_span) / 900) <= p_max_punkte THEN '15'
                WHEN ceil(extract(epoch FROM v_span) / 3600) <= p_max_punkte THEN '60'
                ELSE 'tag'
            END;
        END IF;
    ELSIF v_stufe IS NULL THEN
        v_stufe := CASE
            WHEN v_span <= INTERVAL '2 days'  AND p_von > now() - INTERVAL '10 days' AND v_neu THEN 'roh'
            WHEN v_span <= INTERVAL '2 days'  AND v_rb_ab IS NOT NULL AND v_rb_ab <= p_von THEN 'roh'
            WHEN v_span <= INTERVAL '30 days' AND p_von > now() - INTERVAL '30 days' AND v_neu THEN '15'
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
    v_gt := time_bucket(INTERVAL '1 day', start_neu(), 'Europe/Berlin');
    IF v_gt >= start_neu() THEN
        v_gt := NULL;
    END IF;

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
              AND tag_ende(s.zeit) > start_neu() AND s.zeit IS DISTINCT FROM v_gt
            UNION ALL
            -- 018: Tag von start_neu. Seine Altdaten-Stunden (bis start_neu) und die neuen Daten (ab
            -- start_neu) ergeben zusammen den Tageswert; vorher zählten die Altdaten-Stunden dieses
            -- einen Tages in keinem Tageswert. Mittel zeitgewichtet: Jede Altdaten-Stunde zählt eine
            -- Stunde mit ihrem Stundenmittel, der neue Teil mit seinem Zeitmittel (solange das noch
            -- nicht berechnet ist: Wechsel-Mittel über die Zeit seit start_neu).
            SELECT v_gt, g.anzahl, g.letzter, g.letzter_text, g.w
            FROM (
                SELECT coalesce(ar.anzahl, 0) + coalesce(nt.anzahl, 0) AS anzahl,
                       coalesce(nt.letzter, ar.letzter) AS letzter,
                       coalesce(nt.letzter_text, ar.letzter_text) AS letzter_text,
                       CASE WHEN v_art = 'letzter' THEN coalesce(nt.letzter, ar.letzter)
                            ELSE (coalesce(ar.integral, 0) + coalesce(nt.integral, 0))
                                 / nullif(coalesce(ar.dauer, 0) + coalesce(nt.dauer, 0), 0) END AS w,
                       (ar.n > 0 OR nt.n > 0) AS da
                FROM (SELECT count(*) AS n, sum(a.anzahl)::bigint AS anzahl,
                             last(a.letzter, a.zeit) FILTER (WHERE a.letzter IS NOT NULL) AS letzter,
                             last(a.letzter_text, a.zeit) FILTER (WHERE a.letzter_text IS NOT NULL) AS letzter_text,
                             sum(a.summe / a.anzahl * 3600) FILTER (WHERE a.anzahl > 0 AND a.summe IS NOT NULL) AS integral,
                             (3600 * count(*) FILTER (WHERE a.anzahl > 0 AND a.summe IS NOT NULL))::double precision AS dauer
                      FROM archiv_stunde a
                      WHERE a.entitaet_id = v_id AND a.zeit >= v_gt
                        AND a.zeit + INTERVAL '1 hour' <= start_neu()) ar
                CROSS JOIN
                     (SELECT count(*) AS n, max(s.anzahl) AS anzahl, max(s.letzter) AS letzter,
                             max(s.letzter_text) AS letzter_text,
                             max(CASE WHEN z.dauer > 0 THEN z.integral
                                      WHEN s.anzahl > 0 THEN s.summe / s.anzahl
                                           * extract(epoch FROM least(tag_ende(v_gt), now()) - start_neu())::double precision
                                 END) AS integral,
                             max(CASE WHEN z.dauer > 0 THEN z.dauer
                                      WHEN s.anzahl > 0 THEN
                                           extract(epoch FROM least(tag_ende(v_gt), now()) - start_neu())::double precision
                                 END) AS dauer
                      FROM stufe_tag s
                      LEFT JOIN zeitmittel_tag z ON z.entitaet_id = s.entitaet_id AND z.zeit = s.zeit
                      WHERE s.entitaet_id = v_id AND s.zeit = v_gt) nt
            ) g
            WHERE v_stufe = 'tag' AND v_gt IS NOT NULL AND v_gt >= v_start AND v_gt < v_ende AND g.da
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

ALTER FUNCTION _luecken(int, text, timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION werte(text, timestamptz, timestamptz, text, int) SET search_path = :"schema", public, pg_temp;
