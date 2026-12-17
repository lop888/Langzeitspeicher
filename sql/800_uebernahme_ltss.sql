-- Langzeitspeicher (lzs) – Übernahme der LTSS-Daten
--
-- Liest public.ltss, ltss_15, ltss_60 und ltss_last NUR LESEND und schreibt in
-- das angegebene Schema. LTSS selbst wird nicht verändert.
--
--   ltss_60 (stündlich)        -> archiv_stunde
--   ltss_15 (15 min)           -> archiv_stunde, zu Stunden zusammengefasst
--   ltss (roh, letzte 10 Tage) -> messung, tageweise mit Pause
--   start_neu                  -> Beginn der Rohdaten (volle Stunde)
--
-- Vorher im Zielschema 001–003 einspielen. Probelauf:
--   psql -d homeassistant -v schema=lzs_import -v luecken=verwerfen -f 800_uebernahme_ltss.sql
--
-- luecken (Pflicht) = wie „Ungültige Werte“ in der Integration (global):
--   verwerfen  ungültige Zustände (unavailable, unknown, …) weglassen
--   uebergang  nur den ersten ungültigen nach einem gültigen als Lücke (NULL) schreiben
--   null       jeden ungültigen als Lücke schreiben
-- Listen pro Entität/Label aus der Integration kennt 800 nicht.
-- Teil 1 (Archiv) dauert Sekunden bis wenige Minuten, Teil 2 (Rohdaten) je Tag
-- etwa 1–3 Minuten plus Pause. Abbruch mit Strg+C ist jederzeit möglich:
-- fertige Tage bleiben erhalten, ein erneuter Lauf überspringt sie.
-- Nicht mit -1 / --single-transaction ausführen.
--
-- Mehrfach starten ist sicher: Eine Sperre verhindert zwei gleichzeitige Läufe,
-- start_neu wandert nie nach vorn, und schreibt HA schon in das Zielschema, endet die
-- Übernahme der Rohdaten am ersten Live-Wert (festgehalten in uebernahme_live_ab) –
-- nichts wird doppelt geschrieben. Ein Tag, der einmal übernommen ist, bleibt es.
\set ON_ERROR_STOP on
\if :{?pause}
\else
\set pause 20
\endif
SET search_path TO :"schema", public;
\if :{?luecken}
\else
\set luecken ''
\endif
SELECT set_config('lzs.luecken', :'luecken', false) AS luecken;

-- Sperre für diese Sitzung (bis psql endet). Hält ein anderer Lauf sie, Abbruch.
DO $$
BEGIN
    IF NOT pg_try_advisory_lock(hashtext(current_schema() || '.uebernahme_ltss')) THEN
        RAISE EXCEPTION 'Übernahme läuft bereits in einer anderen Sitzung (Schema %)', current_schema();
    END IF;
    IF current_setting('lzs.luecken') NOT IN ('verwerfen', 'uebergang', 'null') THEN
        RAISE EXCEPTION 'Bitte -v luecken=verwerfen|uebergang|null angeben (wie „Ungültige Werte“ in der Integration), nicht „%“',
            current_setting('lzs.luecken');
    END IF;
END $$;

DO $$
BEGIN
    IF current_schema() = 'lzs_test' THEN
        RAISE EXCEPTION 'Nicht in das laufende Beta-Schema lzs_test übernehmen';
    END IF;
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 3 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION 'Zielschema unvollständig: zuerst 001–003 einspielen';
    END IF;
END $$;

-- Wert aus dem LTSS-Text: Zahl, Text, oder gar nicht (ungültig) – genau wie die
-- Integration (logik.wert_aufteilen, Python float()):
--   ungültig: NULL, unknown, unavailable, '', None (Standard der Integration)
--   on/off bei Schaltern -> 1/0
--   Zahl wie Python: Leerzeichen außen, _ zwischen Ziffern, Exponent beliebig groß
--   nicht endlich (nan, inf, auch 1e400) -> Text, wie die Integration
--   zu klein für double (1e-400) -> 0, wie Python (PostgreSQL bräche hier ab)
-- Bekannter Rest: Ziffern anderer Schriften (z. B. arabisch-indisch) und Steuerzeichen
-- als Leerraum liest Python als Zahl, hier bleiben sie Text – nichts geht verloren.
CREATE OR REPLACE FUNCTION _ltss_wert(p_entity text, p_state text,
                                      OUT wert_num double precision, OUT wert_text text, OUT gueltig boolean)
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE
    m   text[];
    e   numeric;
    v   numeric;
BEGIN
    gueltig := p_state IS NOT NULL AND p_state NOT IN ('unknown', 'unavailable', '', 'None');
    IF NOT gueltig THEN
        RETURN;
    END IF;
    IF split_part(p_entity, '.', 1) IN ('binary_sensor','switch','input_boolean','light','fan','siren')
       AND p_state IN ('on', 'off') THEN
        wert_num := CASE p_state WHEN 'on' THEN 1 ELSE 0 END;
        RETURN;
    END IF;
    -- schneller Weg: gewöhnliche Dezimalzahl, immer im Bereich von double
    IF p_state ~ '^\s*[-+]?[0-9]{1,15}(\.[0-9]{0,15})?\s*$' THEN
        wert_num := p_state::double precision;
        RETURN;
    END IF;
    m := regexp_match(p_state,
        '^\s*([-+]?)([0-9](?:_?[0-9])*\.(?:[0-9](?:_?[0-9])*)?|\.[0-9](?:_?[0-9])*|[0-9](?:_?[0-9])*)'
        '(?:[eE]([-+]?[0-9](?:_?[0-9])*))?\s*$');
    IF m IS NULL THEN
        wert_text := p_state;          -- Text, auch nan/inf
        RETURN;
    END IF;
    e := coalesce(replace(m[3], '_', '')::numeric, 0);
    -- Zustände haben höchstens 255 Zeichen: jenseits ±2000 ist das Ergebnis sicher
    -- unendlich bzw. 0 (Mantisse zwischen 1e-255 und 1e255, sofern nicht 0)
    v := (replace(m[2], '_', '') || 'e' || greatest(-2000, least(2000, e))::text)::numeric;
    IF v = 0 OR e < -2000 THEN
        wert_num := CASE WHEN m[1] = '-' THEN '-0'::double precision ELSE 0 END;
    ELSIF e > 2000 OR v >= power(2::numeric, 1024) - power(2::numeric, 970) THEN
        wert_text := p_state;          -- rundet auf unendlich: Text wie die Integration
    ELSIF v * power(2::numeric, 1075) <= 1 THEN
        wert_num := CASE WHEN m[1] = '-' THEN '-0'::double precision ELSE 0 END;
    ELSE
        wert_num := (m[1] || v::text)::double precision;
    END IF;
END
$f$;

-- Alle Tage einer Übernahme mit demselben Modus: ein späterer Lauf mit anderem bricht ab
INSERT INTO einstellung (name, wert) VALUES ('uebernahme_luecken', current_setting('lzs.luecken'))
ON CONFLICT (name) DO NOTHING;
DO $$
BEGIN
    IF (SELECT wert FROM einstellung WHERE name = 'uebernahme_luecken') <> current_setting('lzs.luecken') THEN
        RAISE EXCEPTION 'Diese Übernahme lief mit luecken=%, jetzt %: bitte gleich lassen',
            (SELECT wert FROM einstellung WHERE name = 'uebernahme_luecken'), current_setting('lzs.luecken');
    END IF;
END $$;

\echo '== Register'
INSERT INTO entitaet (entity_id, art)
SELECT x.entity_id,
       -- wie die Integration (Schalter/Binär) plus die Endwert-Liste von LTSS; weitere
       -- (kWh ohne state_class, Windrichtung) stuft die Integration selbst hoch
       CASE WHEN x.entity_id IN (SELECT entity_id FROM public.ltss_last)
              OR split_part(x.entity_id, '.', 1) IN ('binary_sensor','switch','input_boolean','light','fan','siren')
            THEN 'letzter' ELSE 'mittel' END
FROM (
    SELECT DISTINCT entity_id FROM public.ltss_60
    UNION SELECT DISTINCT entity_id FROM public.ltss_15
    UNION SELECT DISTINCT entity_id FROM public.ltss
) x
ON CONFLICT (entity_id) DO NOTHING;
SELECT count(*) AS entitaeten_im_register FROM entitaet;

-- start_neu = Beginn der Rohdaten, auf volle Stunde. Nur nach vorn verschieben ist
-- ausgeschlossen: Beim zweiten Lauf hat LTSS ältere Rohdaten schon gelöscht.
UPDATE einstellung
SET wert = least(wert::timestamptz, (SELECT date_trunc('hour', min(time)) FROM public.ltss))::text
WHERE name = 'start_neu' AND (SELECT min(time) FROM public.ltss) IS NOT NULL;
SELECT start_neu() AS start_neu;

-- Beginn der Live-Daten (HA schreibt schon in das Zielschema): bis dorthin werden
-- Rohdaten übernommen, nicht darüber hinaus. Maßgeblich ist, wann die erste Lieferung
-- ankam (empfangen), nicht ihr ältester Zeitstempel: Der Startbestand trägt den Zeitpunkt
-- der letzten Änderung, bis zu 7 Tage zurück. Was davor schon gleich in messung steht
-- (Startbestand, Puffer der ersten Lieferung), wird nicht doppelt geschrieben.
-- Ohne Lieferprotokoll (älter als 30 Tage aufgeräumt) beim ersten Lauf der älteste Wert
-- in messung – dort stehen dann nur Live-Daten; das ist eher zu früh als zu spät.
-- Festgehalten und nur früher, nie später gesetzt.
INSERT INTO einstellung (name, wert)
SELECT 'uebernahme_live_ab', x.ab::text
FROM (SELECT coalesce((SELECT min(empfangen) FROM lieferung),
                      CASE WHEN NOT EXISTS (SELECT 1 FROM einstellung WHERE name LIKE 'uebernahme\_roh\_%')
                           THEN (SELECT min(zeit) FROM messung) END) AS ab) x
WHERE x.ab IS NOT NULL
ON CONFLICT (name) DO UPDATE
    SET wert = least(einstellung.wert::timestamptz, EXCLUDED.wert::timestamptz)::text;
SELECT (SELECT wert::timestamptz FROM einstellung WHERE name = 'uebernahme_live_ab') AS live_ab,
       least(date_trunc('day', now()),
             (SELECT wert::timestamptz FROM einstellung WHERE name = 'uebernahme_live_ab')) AS rohdaten_bis;

\echo '== Archiv aus ltss_60'
INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, letzter_text, quelle)
SELECT l.time, e.id,
       w.wert_num, CASE WHEN w.wert_num IS NULL THEN 0 ELSE 1 END,
       w.wert_num, w.wert_text, 'ltss_60'
FROM public.ltss_60 l
JOIN entitaet e ON e.entity_id = l.entity_id
CROSS JOIN LATERAL _ltss_wert(l.entity_id, l.state) w
WHERE w.gueltig AND l.time + INTERVAL '1 hour' <= start_neu()
  -- 0.1.45: Vorhandenes vorher aussortieren – TimescaleDB verwirft bei ON CONFLICT mit komprimierten
  -- Chunks sonst auch die neuen Zeilen (zweiter Lauf nach 30 Tagen übernahm still nichts)
  AND NOT EXISTS (SELECT 1 FROM archiv_stunde a WHERE a.entitaet_id = e.id AND a.zeit = l.time)
ON CONFLICT (entitaet_id, zeit) DO NOTHING;

\echo '== Archiv aus ltss_15 (zu Stunden)'
INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, letzter_text, quelle)
SELECT time_bucket(INTERVAL '1 hour', l.time), e.id,
       sum(w.wert_num), count(w.wert_num),
       last(w.wert_num, l.time) FILTER (WHERE w.wert_num IS NOT NULL),
       last(w.wert_text, l.time) FILTER (WHERE w.wert_text IS NOT NULL),
       'ltss_15'
FROM public.ltss_15 l
JOIN entitaet e ON e.entity_id = l.entity_id
CROSS JOIN LATERAL _ltss_wert(l.entity_id, l.state) w
WHERE w.gueltig AND time_bucket(INTERVAL '1 hour', l.time) + INTERVAL '1 hour' <= start_neu()
  AND NOT EXISTS (SELECT 1 FROM archiv_stunde a
                  WHERE a.entitaet_id = e.id AND a.zeit = time_bucket(INTERVAL '1 hour', l.time))
GROUP BY 1, 2
ON CONFLICT (entitaet_id, zeit) DO NOTHING;

SELECT quelle, count(*) AS zeilen, min(zeit), max(zeit) FROM archiv_stunde GROUP BY 1 ORDER BY 3;

-- Rohdaten tageweise, mit COMMIT nach jedem Tag und Pause dazwischen
CREATE OR REPLACE PROCEDURE _ltss_roh_uebernehmen(p_pause int, p_luecken text)
LANGUAGE plpgsql AS $$
DECLARE
    v_tag  date;
    v_n    bigint;
    v_t0   timestamptz;
    -- heute 0 Uhr (heute wird ausgelassen) oder früher der Beginn der Live-Daten
    v_live timestamptz := (SELECT wert::timestamptz FROM einstellung WHERE name = 'uebernahme_live_ab');
    v_bis  timestamptz := least(date_trunc('day', now()), v_live);
BEGIN
    FOR v_tag IN
        SELECT d::date FROM generate_series(
            (SELECT min(time) FROM public.ltss)::date,
            (v_bis - INTERVAL '1 microsecond')::date, INTERVAL '1 day') d
    LOOP
        IF EXISTS (SELECT 1 FROM einstellung WHERE name = 'uebernahme_roh_' || v_tag) THEN
            RAISE NOTICE '% bereits übernommen, übersprungen', v_tag;
            CONTINUE;
        END IF;
        -- Tag und Merker in einer Transaktion: Abbruch mitten im Tag hinterlässt nichts
        v_t0 := clock_timestamp();
        -- Ungültige Zustände wie die Integration (AusfallVerfolger): Lücke = Zeile ohne
        -- Zahl und Text. "uebergang" braucht den Zustand davor; für den ersten Eintrag des
        -- Tages ist das der letzte LTSS-Eintrag der Entität davor, egal wie alt. Ohne
        -- Vorzustand (Beginn der LTSS-Rohdaten) wird nichts markiert, wie nach dem Start.
        INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text)
        SELECT r.time, r.eid, r.wert_num, r.wert_text
        FROM (
            SELECT l.time, e.id AS eid, l.entity_id, w.wert_num, w.wert_text, w.gueltig,
                   lag(w.gueltig) OVER (PARTITION BY l.entity_id ORDER BY l.time) AS vorher
            FROM public.ltss l
            JOIN entitaet e ON e.entity_id = l.entity_id
            CROSS JOIN LATERAL _ltss_wert(l.entity_id, l.state) w
            WHERE l.time >= v_tag::timestamptz
              AND l.time <  least((v_tag + 1)::timestamptz, v_bis)
        ) r
        WHERE (v_live IS NULL OR r.time < v_live - INTERVAL '8 days'
               OR NOT EXISTS (SELECT 1 FROM messung m
                              WHERE m.entitaet_id = r.eid AND m.zeit = r.time
                                AND m.wert_num IS NOT DISTINCT FROM CASE WHEN r.gueltig THEN r.wert_num END
                                AND m.wert_text IS NOT DISTINCT FROM CASE WHEN r.gueltig THEN r.wert_text END))
          AND (r.gueltig
           OR p_luecken = 'null'
           OR (p_luecken = 'uebergang' AND coalesce(r.vorher,
                  (SELECT g.gueltig FROM public.ltss p
                   CROSS JOIN LATERAL _ltss_wert(p.entity_id, p.state) g
                   WHERE p.entity_id = r.entity_id AND p.time < v_tag::timestamptz
                   ORDER BY p.time DESC LIMIT 1))));
        GET DIAGNOSTICS v_n = ROW_COUNT;
        INSERT INTO einstellung (name, wert) VALUES ('uebernahme_roh_' || v_tag, v_n::text);
        COMMIT;
        RAISE NOTICE '% : % Zeilen in % s', v_tag, v_n,
            round(extract(epoch FROM clock_timestamp() - v_t0)::numeric, 1);
        PERFORM pg_sleep(p_pause);
    END LOOP;
END
$$;

\echo '== Rohdaten (tageweise bis zum Beginn der Live-Daten, heute wird ausgelassen)'
CALL _ltss_roh_uebernehmen(:pause, current_setting('lzs.luecken'));

\echo '== Zeitmittel für die übernommenen Rohdaten anstoßen'
-- Schreibt HA schon in das Zielschema, steht der Zeitmittel-Job (009) bereits bei
-- "jetzt" und würde die übernommenen Tage überspringen (800 schreibt kein
-- Lieferprotokoll). zeitmittel_neu_ab setzt ihn nur zurück, nie vor. Der Job holt
-- die Tage dann in Etappen nach (3 Tage je Lauf, alle 15 min). Ohne 009: nichts zu tun,
-- der Job beginnt nach dem Einspielen ohnehin bei der ältesten Rohzeile.
DO $$
BEGIN
    IF to_regprocedure('zeitmittel_neu_ab(timestamptz)') IS NULL THEN
        RAISE NOTICE 'Zeitmittel (009) nicht eingespielt – nichts zu tun';
    ELSIF start_neu() IS NULL THEN
        RAISE NOTICE 'Keine Rohdaten übernommen – nichts zu tun';
    ELSE
        PERFORM zeitmittel_neu_ab(start_neu());
        RAISE NOTICE 'Zeitmittel ab % neu angestoßen', start_neu();
    END IF;
END $$;

\echo '== Fertig. Als Nächstes 810_vergleich_ltss.sql (berechnet die Stufen und vergleicht).'
