-- Langzeitspeicher (lzs) – Lücken schnell und dauerhaft (Prüfung 16.12.2026, Punkte 2 + A)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 015_luecken_schnell.sql
--
-- Setzt 014 voraus. Kann gefahrlos mehrfach laufen. Ändert und löscht keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.44 einspielen (kennt Schema-Version 15),
-- dann dieses Skript. Mit einer älteren Integration hält die Lieferung an ("Schema zu neu").
--
-- 1. _luecken() wertet für "keine_daten" nur noch die Lebenszeichen aus (zeilen_soll = 0),
--    nicht mehr jede Lieferung. Gemessen am 16.12.2026 auf dem db-server (lzs_test,
--    431.627 Protokollzeilen, davon 4.547 Lebenszeichen): werte() über 30 Tage für
--    sensor.gw3000a_outdoor_temperature 1.792 ms, davon _luecken 1.466 ms mit ~46 MB
--    Temp-Dateien (Sortierung aller Lieferungen). Die Lebenszeichen bilden lückenlose
--    Ketten (von = Ende des vorigen), solange HA erfasst und alles geliefert ist – genau
--    der Beleg, den 014 brauchte. Die Bedingung "Lebenszeichen direkt davor" ist damit
--    immer erfüllt. Nebenbei kann eine einzelne Lieferung mit weiter Spanne (z. B. ein
--    nachgetragener alter Startbestand, von alt bis jetzt) keine echte Lücke mehr überdecken.
--    Gelesen wird über einen neuen Teilindex in Zeitreihenfolge, ohne Sortierung.
-- 2. Neue Tabelle luecke: Lücken "keine_daten" werden dauerhaft festgehalten, bevor
--    lieferung_aufraeumen das Protokoll nach 30 Tagen löscht. Vorher verschwand eine
--    HA-Auszeit nach 30 Tagen aus werte() und wurde als "unveraendert" mit dem letzten
--    Wert gefüllt. Das Festschreiben ist Pflicht: scheitert es, wird nichts gelöscht.
--    Beim Einspielen werden alle schon vorhandenen Lücken einmal übernommen.
-- 3. Nicht festgehalten wird eine noch offene Lücke (HA gerade aus). Sie wird beim ersten
--    Lebenszeichen danach geschlossen und dann übernommen – sofern das letzte Lebenszeichen
--    davor noch im Protokoll steht (HA kürzer als 30 Tage aus).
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 14 THEN
        RAISE EXCEPTION '014 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

-- Lebenszeichen in Zeitreihenfolge (ersetzt das Sortieren aller Lieferungen)
CREATE INDEX IF NOT EXISTS lieferung_lebenszeichen_von ON lieferung (von) WHERE zeilen_soll = 0;

-- Festgehaltene Lücken "keine_daten": beginn = Ende des letzten Lebenszeichens davor,
-- ende = Beginn des nächsten
CREATE TABLE IF NOT EXISTS luecke (
    beginn  timestamptz PRIMARY KEY,
    ende    timestamptz NOT NULL,
    erkannt timestamptz NOT NULL DEFAULT now(),
    CHECK (ende > beginn)
);
CREATE INDEX IF NOT EXISTS luecke_ende ON luecke (ende);

-- Alle geschlossenen Lücken der Lebenszeichen-Kette übernehmen (schon vorhandene bleiben)
CREATE OR REPLACE FUNCTION _luecken_festschreiben()
RETURNS bigint
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_n bigint;
BEGIN
    INSERT INTO luecke (beginn, ende)
    SELECT x.bis_vorher, x.von
    FROM (
        SELECT l.von,
               max(l.bis) OVER (ORDER BY l.von ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS bis_vorher
        FROM lieferung l
        WHERE l.zeilen_soll = 0 AND l.von IS NOT NULL
    ) x
    WHERE x.von > x.bis_vorher + INTERVAL '5 minutes'
    ON CONFLICT (beginn) DO NOTHING;
    GET DIAGNOSTICS v_n = ROW_COUNT;
    RETURN v_n;
END
$$;

-- Lieferprotokoll nach 30 Tagen aufräumen – vorher die Lücken festhalten (in derselben
-- Transaktion: scheitert das Festhalten, wird nichts gelöscht)
CREATE OR REPLACE PROCEDURE lieferung_aufraeumen(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
BEGIN
    PERFORM _luecken_festschreiben();
    DELETE FROM lieferung WHERE empfangen < now() - INTERVAL '30 days';
END
$$;

-- Lücken einer Entität, die den Zeitraum berühren (Beginn kann davor liegen, ende NULL = läuft).
-- Teil "ausfall" unverändert aus 014 (0.1.40); Teil "keine_daten" neu (015).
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
    UNION
    -- 015: festgehaltene Lücken (überleben das Aufräumen des Protokolls nach 30 Tagen);
    -- eine Lücke, die noch im Protokoll steht, kommt oben identisch und fällt durch UNION weg
    SELECT u.beginn, u.ende, 'keine_daten' FROM luecke u
    WHERE u.ende > p_von AND u.beginn < p_bis
$$;

ALTER FUNCTION _luecken(int, text, timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION _luecken(int, text, timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION _luecken_festschreiben() FROM PUBLIC;

-- Vorhandene Lücken einmal übernehmen
SELECT _luecken_festschreiben() AS luecken_uebernommen;

INSERT INTO schema_version (version, skript) VALUES (15, '015_luecken_schnell.sql')
ON CONFLICT (version) DO NOTHING;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'schema_version'
                 AND column_name = 'erstellt') THEN
        EXECUTE 'UPDATE schema_version SET erstellt = DATE ''2026-12-16'' WHERE version = 15 AND erstellt IS NULL';
    END IF;
END $$;
COMMIT;

SELECT version, skript, eingespielt FROM schema_version ORDER BY version DESC LIMIT 1;
