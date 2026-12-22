-- NUR FÜR TESTS: _luecken() im Stand 0.1.54 (erste Korrektur vom 20.12.2026, vor 0.1.54b) als
-- _luecken_0154 – Vergleich und Gegenprobe zu tests/test_tempo_pg.py. Nicht auf dem db-server einspielen.
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
CREATE OR REPLACE FUNCTION _luecken_0154(p_id int, p_entity text, p_von timestamptz, p_bis timestamptz)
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
        -- 0.1.54: Fehler-Entitäten je Nummer über LATERAL (Index entitaet_id, zeit). Mit dem Join
        -- las die Datenbank alle Rohzeilen ALLER Entitäten im Zeitraum bzw. – für den Zustand davor –
        -- der ganzen 10 Tage und sortierte sie auf der Platte: hatte die Fehler-Entität keinen Eintrag,
        -- endete LIMIT 1 nie früh (db-server 20.12.2026: 16,3 Mio. Zeilen, 31 s je Aufruf).
        SELECT x.zeit, x.aus
        FROM f CROSS JOIN g CROSS JOIN LATERAL (
            SELECT m.zeit, (m.wert_num > 0) AS aus FROM messung m
            WHERE m.entitaet_id = f.id AND m.zeit >= greatest(g.rb, p_von) AND m.zeit < p_bis
              AND m.wert_num IS NOT NULL) x
        UNION ALL
        SELECT r.zeit, (r.wert_num > 0)
        FROM roh_behalten r JOIN f ON f.id = r.entitaet_id
        WHERE r.zeit >= p_von AND r.zeit < p_bis AND r.wert_num IS NOT NULL
        UNION ALL
        -- Ausfall-Markierungen in den Rohdaten (Lücken-Modus null/übergang)
        -- 0.1.51: Steht zum selben Zeitpunkt auch ein gültiger Eintrag der Entität, gilt der
        -- gültige (wie beim Zeitmittel, bei letzter_wert und in _marken_festschreiben) – die
        -- Markierung zählt dann nicht. Vorher meldete nur diese Funktion dafür einen Ausfall,
        -- und der verschwand mit dem Löschen der Rohdaten.
        SELECT m.zeit, (m.wert_num IS NULL AND m.wert_text IS NULL)
        FROM messung m
        WHERE m.entitaet_id = p_id AND m.zeit >= p_von AND m.zeit < p_bis
          AND NOT (m.wert_num IS NULL AND m.wert_text IS NULL
                   AND EXISTS (SELECT 1 FROM messung m3
                               WHERE m3.entitaet_id = p_id AND m3.zeit = m.zeit
                                 AND (m3.wert_num IS NOT NULL OR m3.wert_text IS NOT NULL)))
        UNION ALL
        -- 018: festgehaltene Markierungs-Ausfälle (ihre Rohzeilen sind gelöscht): Beginn und Ende
        SELECT a.beginn, true FROM ausfall_marke a
        WHERE a.entitaet_id = p_id AND a.beginn >= p_von AND a.beginn < p_bis
        UNION ALL
        SELECT a.ende, false FROM ausfall_marke a
        WHERE a.entitaet_id = p_id AND a.ende >= p_von AND a.ende < p_bis
        UNION ALL
        (SELECT v.zeit, v.aus FROM (
            -- 0.1.54: je Fehler-Entität ihr jüngster Eintrag (Index), dann der jüngste davon
            (SELECT x.zeit, x.aus
             FROM f CROSS JOIN g CROSS JOIN LATERAL (
                 SELECT m.zeit, (m.wert_num > 0) AS aus FROM messung m
                 WHERE m.entitaet_id = f.id AND m.zeit >= g.rb AND m.zeit < p_von AND m.wert_num IS NOT NULL
                 ORDER BY m.zeit DESC, (m.wert_num > 0) DESC LIMIT 1) x
             ORDER BY x.zeit DESC, x.aus DESC LIMIT 1)
            UNION ALL
            (SELECT r.zeit, (r.wert_num > 0)
             FROM roh_behalten r JOIN f ON f.id = r.entitaet_id
             WHERE r.zeit < p_von AND r.wert_num IS NOT NULL
             ORDER BY r.zeit DESC, (r.wert_num > 0) DESC LIMIT 1)
            UNION ALL
            -- 0.1.51: am jüngsten Zeitpunkt zuerst der gültige Eintrag (ASC: gültig vor Markierung)
            (SELECT m.zeit, (m.wert_num IS NULL AND m.wert_text IS NULL)
             FROM messung m
             WHERE m.entitaet_id = p_id AND m.zeit < p_von
             ORDER BY m.zeit DESC, (m.wert_num IS NULL AND m.wert_text IS NULL) ASC LIMIT 1)
            UNION ALL
            (SELECT a.beginn, true FROM ausfall_marke a
             WHERE a.entitaet_id = p_id AND a.beginn < p_von
             ORDER BY a.beginn DESC LIMIT 1)
            UNION ALL
            (SELECT a.ende, false FROM ausfall_marke a
             WHERE a.entitaet_id = p_id AND a.ende < p_von
             ORDER BY a.ende DESC LIMIT 1)
         ) v ORDER BY v.zeit DESC, v.aus DESC LIMIT 1)
        -- Vorrangregel: mehrere Meldungen zum selben Zeitpunkt -> Ausfall gewinnt (zwischen den
        -- Quellen: Fehler-Entität, Markierung, festgehaltener Ausfall; innerhalb der eigenen
        -- Rohzeilen der Entität gilt seit 0.1.51 der gültige Eintrag, siehe oben)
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
ALTER FUNCTION _luecken_0154(int, text, timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
