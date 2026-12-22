-- Langzeitspeicher (lzs) – Ausfall-Markierungen festhalten, Tag von start_neu, Gleichstand (19.12.2026)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 018_markierungen.sql
--
-- Setzt 017 voraus. Kann gefahrlos mehrfach laufen. Ändert und löscht keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.50 einspielen (kennt Schema-Version 18),
-- dann dieses Skript. Mit einer älteren Integration hält die Lieferung an ("Schema zu neu").
-- Die Funktionen hier stammen aus 008, 010 und 017. Werden ältere Skripte später noch einmal
-- eingespielt (immer der Reihe nach), kommen deren Fassungen zurück – dann 018 als letztes noch
-- einmal. 997_abgleich_skripte.sql zeigt den Fall als "abweichend".
--
-- 0.1.54b (20.12.2026, zweite Korrektur am selben Tag, gefunden vom neuen Tempo-Test
-- tests/test_tempo_pg.py): _luecken() las weiterhin je Aufruf (a) alle noch nicht komprimierten
-- Rohzeilen aller Entitäten und (b) ganz roh_behalten, wenn die Entität dort keinen Eintrag hat.
-- werte() zählte für die Automatik (max_punkte) alle Rohzeilen der Entität im Zeitraum statt nur
-- bis max_punkte + 1. Ergebnisse unverändert. 018 erneut einspielen (Schema-Version bleibt 18); die
-- vorletzte Zeile der Ausgabe muss "2 von 2 Funktionen auf dem Stand 0.1.54b" lauten. Danach 997.
--
-- 0.1.54 (20.12.2026): _luecken() schnell – die Suche in den Fehler-Entitäten las alle Rohzeilen
-- aller Entitäten (31 s je Aufruf von werte() am db-server). Ergebnis unverändert.
--
-- 0.1.51 (19.12.2026): drei Korrekturen aus einer Gegenprüfung, in _marken_festschreiben, _luecken
-- und werte (jeweils mit "0.1.51" markiert). Bestehende Installationen spielen 018 einfach erneut
-- ein (Schema-Version bleibt 18, festgehaltene Ausfälle bleiben erhalten); die letzte Zeile der
-- Ausgabe muss "3 von 3 Funktionen auf dem Stand 0.1.51" lauten. Danach 997 neu.
--   a) Ein gültiger Wert, der verspätet ankommt (Nachlieferung, Import) und vor dem schon
--      festgehaltenen Ende eines Ausfalls liegt, zieht dieses Ende jetzt vor. Vorher blieb das
--      Ende stehen: Nach dem Löschen der Rohdaten des Nachzüglers zeigte werte() die Raster ohne
--      eigenen Eintrag bis zum alten Ende als "ausfall" statt als "unveraendert".
--   b) werte(..., 'roh') gab die Markierung einer Entität mit "Rohdaten behalten" doppelt aus
--      (die behaltene Zeile und noch einmal den Beginn des festgehaltenen Ausfalls).
--   c) Gültiger Eintrag und Markierung einer Entität in derselben Mikrosekunde (kann Home
--      Assistant nicht liefern, ein eigener Import schon): _luecken() meldete einen Ausfall,
--      alle anderen Stellen (Zeitmittel, letzter Wert, Festhalten) werteten den gültigen Eintrag –
--      der Ausfall verschwand dadurch mit dem Löschen der Rohdaten. Jetzt gilt überall der
--      gültige Eintrag. Meldet die Fehler-Entität zur selben Zeit einen Ausfall, gewinnt
--      weiterhin der Ausfall.
--
-- Die drei Punkte, die der Zufallstest vom 19.12.2026 gefunden und 017 offen gelassen hatte:
--
-- 1. Ausfall-Markierungen überleben die Rohdaten (neue Tabelle ausfall_marke).
--    Im Lücken-Modus "NULL" oder "markieren" steht ein Ausfall als leere Zeile im Sensor selbst.
--    Nach 10 Tagen werden die Rohdaten gelöscht – bisher auch die Markierung. Dauerte ein Ausfall
--    länger, zählte das Zeitmittel im Raster der Rückkehr den Wert von vor dem Ausfall mit (wenn
--    in der Stunde der Markierung noch ein gültiger Wert lag), und werte() zeigte die Zeit ohne
--    Fehler-Entität als "unveraendert" oder "keine_daten" statt als "ausfall".
--    Jetzt hält lzs_aufraeumen vor dem Löschen fest, von wann bis wann ein Sensor markiert war
--    (Beginn = erste Markierung nach einem gültigen Wert, Ende = nächster gültiger Wert; solange
--    der fehlt, bleibt der Ausfall offen und wird beim nächsten Lauf geschlossen). _luecken() und
--    _zeitmittel_rechnen() lesen das mit. Das Festhalten ist Pflicht: Scheitert es, wird nichts
--    gelöscht. Im Modus "verwerfen" gibt es keine Markierungen – dort bleibt die Tabelle leer.
--    Markierungen, die schon gelöscht sind, kommen nicht zurück: Es wirkt für Rohdaten, die ab
--    jetzt gelöscht werden (also für Ausfälle der letzten 10 Tage und alle künftigen).
-- 2. werte(), Tagesstufe: Der Tag, in dem start_neu liegt, enthält jetzt seine Altdaten-Stunden
--    (bis start_neu) und die neuen Daten (ab start_neu). Vorher zählten die Altdaten-Stunden
--    dieses einen Tages in keinem Tageswert.
-- 3. Mehrere Einträge einer Entität in derselben Mikrosekunde (kann Home Assistant nicht liefern,
--    ein eigener Import schon):
--    a) _zeitmittel_rechnen(): Der Anfangswert eines Fensters folgt jetzt derselben Regel wie
--       im Fenster (gültiger Wert vor Markierung, dann der größere). Vorher war es eine
--       beliebige der Zeilen. Das gilt, solange die Rohzeilen da sind. Sind sie gelöscht (nach
--       10 Tagen), kommt der Anfangswert wie bisher aus stufe_60 – dort steht als letzter Wert
--       eine der Zeilen (last() der Stufe legt nicht fest, welche).
--    b) _lzs_pruefen_und_grenze(): Zwei verschiedene Texte zum jüngsten Zeitpunkt eines Rasters
--       ließen lzs_aufraeumen für diesen Tag jeden Tag abbrechen ("letzter Text weicht ab"),
--       und Nachrechnen half nicht. Jetzt gilt jeder dieser Texte als richtiger letzter Text.
--       Anzahl und Vollständigkeit prüft der Wächter unverändert.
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 17 THEN
        RAISE EXCEPTION '017 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

-- Festgehaltene Markierungs-Ausfälle: beginn = erste Markierung nach einem gültigen Eintrag,
-- ende = nächster gültiger Eintrag (Zahl oder Text); NULL = der Sensor ist noch nicht zurück
CREATE TABLE IF NOT EXISTS ausfall_marke (
    entitaet_id int         NOT NULL REFERENCES entitaet (id),
    beginn      timestamptz NOT NULL,
    ende        timestamptz,
    erkannt     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entitaet_id, beginn),
    CHECK (ende IS NULL OR ende > beginn)
);
CREATE INDEX IF NOT EXISTS ausfall_marke_ende ON ausfall_marke (entitaet_id, ende);

-- Hält die Markierungs-Ausfälle aller Rohzeilen vor p_bis fest (die gleich gelöscht werden).
-- Ergebnis = neu festgehaltene Ausfälle. Aufruf nur aus lzs_aufraeumen, vor dem Löschen.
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
    --    0.1.51: Auch ein schon festgehaltenes Ende wird vorgezogen, wenn inzwischen ein gültiger
    --    Eintrag mit früherem Zeitstempel nachgeliefert wurde (Nachlieferung, Import). Nur
    --    Ausfälle, deren Ende noch in den Rohdaten liegt – ältere kann nichts mehr treffen.
    UPDATE ausfall_marke a
    SET ende = x.zeit
    FROM (SELECT o.entitaet_id, o.beginn,
                 (SELECT min(m.zeit) FROM messung m
                  WHERE m.entitaet_id = o.entitaet_id AND m.zeit > o.beginn
                    AND (o.ende IS NULL OR m.zeit < o.ende)
                    AND (m.wert_num IS NOT NULL OR m.wert_text IS NOT NULL)) AS zeit
          FROM ausfall_marke o
          WHERE o.ende IS NULL
             OR o.ende > coalesce((SELECT e.wert::timestamptz FROM einstellung e
                                   WHERE e.name = 'roh_geloescht_bis'), '-infinity'::timestamptz)) x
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

-- lzs_aufraeumen: unverändert aus 010 bis auf den Aufruf von _marken_festschreiben (018)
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
        -- 018: Ausfall-Markierungen festhalten – sonst sind sie mit den Rohdaten weg
        PERFORM _marken_festschreiben(v_bis);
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

-- Wächter vor dem Löschen: unverändert aus 008 bis auf zwei Texte in derselben Mikrosekunde (018)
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
    -- 018: Stehen in den Rohdaten zum jüngsten Text-Zeitpunkt eines Rasters mehrere verschiedene
    -- Texte (gleiche Mikrosekunde), ist jeder davon ein richtiger "letzter Text" – last() in der
    -- Stufe und die Sortierung hier wählen nicht zwingend denselben. Vorher brach das Aufräumen
    -- dann jeden Tag ab, und Nachrechnen half nicht. Zahl und Vollständigkeit prüft das weiterhin.
    v_gleich text := CASE p_quelle WHEN 'messung' THEN
        '(s.t IS NOT NULL AND q.tz IS NOT NULL AND EXISTS (SELECT 1 FROM messung m WHERE m.entitaet_id = q.e AND m.zeit = q.tz AND m.wert_text = s.t))'
        ELSE 'false' END;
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
                               (array_agg(%I ORDER BY zeit DESC) FILTER (WHERE %I IS NOT NULL))[1] AS t,
                               max(zeit) FILTER (WHERE %I IS NOT NULL) AS tz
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
             WHERE q.n IS DISTINCT FROM s.n OR (q.t IS DISTINCT FROM s.t AND NOT %s)
             ORDER BY 1, 2 LIMIT 1', v_wert, v_text, v_text, v_text, p_quelle, p_stufe, v_gleich)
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

-- Zeitmittel einer Stufe für [p_von, p_bis) neu rechnen: Stand 017, dazu festgehaltene
-- Markierungs-Ausfälle und die Regel bei mehreren Rohzeilen zum selben Zeitpunkt (018)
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
        -- gibt es keine mehr (Rohdaten gelöscht), der letzte Wert aus stufe_60.
        -- 017: nur Stunden, die vor dem Beginn zu Ende sind. Vorher zählte auch die laufende
        -- Stunde (s.zeit < $1): Beginnt das Fenster mitten in der Stunde, enthält sie schon
        -- die Werte des Fensters selbst – für eine neue oder länger als 10 Tage unveränderte
        -- Entität galt dann ihr späterer Wert bereits ab Rasterbeginn.
        vorher AS (
            SELECT x.e, $1 AS t,
                   CASE WHEN r.da THEN r.v
                        -- 018: ein festgehaltener Markierungs-Ausfall reicht über den Beginn: kein Wert
                        WHEN EXISTS (SELECT 1 FROM ausfall_marke a
                                     WHERE a.entitaet_id = x.e AND a.beginn < $1
                                       AND (a.ende IS NULL OR a.ende > $1)) THEN NULL
                        ELSE (SELECT s.letzter FROM stufe_60 s
                              WHERE s.entitaet_id = x.e AND s.zeit <= $1 - INTERVAL '1 hour'
                              ORDER BY s.zeit DESC LIMIT 1) END AS v,
                   0 AS k
            FROM (SELECT DISTINCT e FROM pts) x
            LEFT JOIN LATERAL (
                -- 018: mehrere Rohzeilen zum selben letzten Zeitpunkt: dieselbe Regel wie im Fenster
                -- (gültiger Wert vor Markierung, dann der größere). Erst der Zeitpunkt über den
                -- Index, dann die Zeile dort – keine Sortierung über die Rohdaten.
                SELECT true AS da, m.wert_num AS v FROM messung m
                WHERE m.entitaet_id = x.e
                  AND m.zeit = (SELECT m0.zeit FROM messung m0
                                WHERE m0.entitaet_id = x.e AND m0.zeit < $1
                                ORDER BY m0.zeit DESC LIMIT 1)
                ORDER BY (m.wert_num IS NOT NULL) DESC, m.wert_num DESC LIMIT 1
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

-- Lücken einer Entität: Stand 017, dazu die festgehaltenen Markierungs-Ausfälle (018)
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
        -- 0.1.54: Fehler-Entitäten je Nummer über LATERAL (Index entitaet_id, zeit). Mit dem Join
        -- las die Datenbank alle Rohzeilen ALLER Entitäten im Zeitraum bzw. – für den Zustand davor –
        -- der ganzen 10 Tage und sortierte sie auf der Platte: hatte die Fehler-Entität keinen Eintrag,
        -- endete LIMIT 1 nie früh (db-server 20.12.2026: 16,3 Mio. Zeilen, 31 s je Aufruf).
        -- 0.1.54b: OFFSET 0 hält die Unterabfrage zusammen. Ohne ihn löste die Datenbank LATERAL in
        -- einen gewöhnlichen Join auf und las je Aufruf alle noch nicht komprimierten Rohzeilen aller
        -- Entitäten (Tempo-Test: 460.000 statt 0 Zeilen). OFFSET 0 ändert kein Ergebnis.
        SELECT x.zeit, x.aus
        FROM f CROSS JOIN g CROSS JOIN LATERAL (
            SELECT m.zeit, (m.wert_num > 0) AS aus FROM messung m
            WHERE m.entitaet_id = f.id AND m.zeit >= greatest(g.rb, p_von) AND m.zeit < p_bis
              AND m.wert_num IS NOT NULL
            OFFSET 0) x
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
            -- 0.1.54b: je Fehler-Entität ihr jüngster Eintrag in roh_behalten, gesucht als "größtes Paar
            -- (Nummer, Zeit) unter (Nummer, p_von)" – das geht nur über den Index (entitaet_id, zeit) und
            -- liest eine Zeile. Vorher (Join, ORDER BY zeit DESC LIMIT 1) lief die Datenbank rückwärts durch
            -- ALLE Zeilen von roh_behalten, wenn die Entität dort keinen Eintrag hatte (Tempo-Test: 540.000
            -- Zeilen je Aufruf). Gleicher Zeitpunkt mehrfach: Ausfall gewinnt wie bisher (bool_or).
            (SELECT x.zeit, x.aus
             FROM f CROSS JOIN LATERAL (
                 SELECT z.zeit, (SELECT bool_or(r2.wert_num > 0) FROM roh_behalten r2
                                 WHERE r2.entitaet_id = f.id AND r2.zeit = z.zeit AND r2.wert_num IS NOT NULL) AS aus
                 FROM (SELECT r.entitaet_id, r.zeit FROM roh_behalten r
                       WHERE (r.entitaet_id, r.zeit) < (f.id, p_von) AND r.wert_num IS NOT NULL
                       ORDER BY r.entitaet_id DESC, r.zeit DESC LIMIT 1) z
                 WHERE z.entitaet_id = f.id) x
             ORDER BY x.zeit DESC, x.aus DESC LIMIT 1)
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

-- werte(): Stand 017, dazu der Tag von start_neu in der Tagesstufe (018)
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
            -- 0.1.54b: nur bis max_punkte + 1 zählen. Vorher zählte die Automatik ALLE Rohzeilen der Entität
            -- im Zeitraum, nur um zu erfahren, dass es zu viele sind (Tempo-Test: 95.000 Zeilen aus
            -- roh_behalten für 30 Tage; ein Sekundenzähler hat in 7 Tagen 600.000). Das Ergebnis ist gleich:
            -- Danach zählt nur, ob v_n <= max_punkte ist, und bis dahin ist die Zahl genau.
            SELECT count(*) INTO v_n FROM (
                SELECT 1 FROM (
                    SELECT 1 FROM messung m WHERE m.entitaet_id = v_id AND m.zeit >= p_von AND m.zeit < p_bis
                                             AND m.zeit >= v_rb_bis
                    UNION ALL
                    SELECT 1 FROM roh_behalten rb WHERE rb.entitaet_id = v_id AND rb.zeit >= p_von AND rb.zeit < p_bis) y
                LIMIT p_max_punkte::bigint + 1) x;
            IF v_n <= p_max_punkte THEN
                -- 0.1.36: die Lückenzeilen, die der Rohpfad zusätzlich ausgibt, zählen mit
                -- (vorher konnte werte() dadurch mehr als max_punkte Zeilen liefern)
                SELECT v_n + count(*) INTO v_n
                FROM _luecken(v_id, p_entity, p_von, p_bis) l
                WHERE l.beginn < p_bis
                  AND NOT EXISTS (SELECT 1 FROM messung m2
                                  WHERE m2.entitaet_id = v_id AND m2.zeit = greatest(l.beginn, p_von)
                                    AND m2.wert_num IS NULL AND m2.wert_text IS NULL)
                  -- 0.1.51: auch eine behaltene Markierung steht schon da (siehe Rohpfad unten)
                  AND NOT EXISTS (SELECT 1 FROM roh_behalten rb2
                                  WHERE rb2.entitaet_id = v_id AND rb2.zeit = greatest(l.beginn, p_von)
                                    AND rb2.wert_num IS NULL AND rb2.wert_text IS NULL);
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
                  -- 0.1.51: Die Markierung einer Entität mit "Rohdaten behalten" steht nach dem
                  -- Löschen der Rohdaten in roh_behalten UND als festgehaltener Ausfall in
                  -- ausfall_marke – sie kam doppelt. Eine behaltene Markierung steht auch schon da.
                  AND NOT EXISTS (SELECT 1 FROM roh_behalten rb2
                                  WHERE rb2.entitaet_id = v_id AND rb2.zeit = greatest(l.beginn, p_von)
                                    AND rb2.wert_num IS NULL AND rb2.wert_text IS NULL)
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

-- Härtung und Rechte wie in 014/015/017
ALTER FUNCTION _luecken(int, text, timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION werte(text, timestamptz, timestamptz, text, int) SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION _luecken(int, text, timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _marken_festschreiben(timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _zeitmittel_rechnen(text, timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _lzs_pruefen_und_grenze(text, text, interval, timestamptz) FROM PUBLIC;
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

INSERT INTO schema_version (version, skript) VALUES (18, '018_markierungen.sql')
ON CONFLICT (version) DO NOTHING;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'schema_version'
                 AND column_name = 'erstellt') THEN
        EXECUTE 'UPDATE schema_version SET erstellt = DATE ''2026-12-19'' WHERE version = 18 AND erstellt IS NULL';
    END IF;
END $$;
COMMIT;

SELECT version, skript, eingespielt FROM schema_version ORDER BY version DESC LIMIT 1;
-- 0.1.51: Beim erneuten Einspielen bleibt die Zeile oben, wie sie war. Ob die drei korrigierten
-- Funktionen jetzt die neuen sind, zeigt diese Zeile (erwartet: 3 von 3).
SELECT count(*) || ' von 2 Funktionen auf dem Stand 0.1.54b' AS stand_0154b
FROM pg_proc p
WHERE p.pronamespace = current_schema()::regnamespace AND p.proname IN ('_luecken', 'werte') AND p.prosrc LIKE '%0.1.54b%';
SELECT count(*) || ' von 3 Funktionen auf dem Stand 0.1.51' AS stand
FROM pg_proc p
WHERE p.pronamespace = current_schema()::regnamespace
  AND p.proname IN ('_marken_festschreiben', '_luecken', 'werte')
  AND p.prosrc LIKE '%0.1.51%';
