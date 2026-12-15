-- Langzeitspeicher (lzs) – Fehler-Entitäten: nie reduzieren, Ausfälle auswerten
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 013_fehler_entitaeten.sql
--
-- Setzt 011 voraus (012 optional). Kann gefahrlos mehrfach laufen. Ändert und löscht
-- keine Messdaten.
-- REIHENFOLGE: zuerst die Integration 0.1.24 einspielen (kennt Schema-Version 13),
-- dann dieses Skript. Erst ab Schema 13 schreibt die Integration Fehler-Entitäten.
-- ACHTUNG: 842 ersetzt ausfaelle() durch die gefilterte Fassung. Wird 013 danach erneut
-- eingespielt, gilt wieder die ungefilterte – dann 842 noch einmal einspielen (das Skript
-- meldet das am Ende).
--
-- Die Integration schreibt neben einem Sensor, der ungültig wird, eine eigene Entität
-- "<entity_id>#f1g" mit einem Code: 1 unknown, 2 unavailable, 3 sonstiger ungültiger
-- Wert, 0 wieder gültig – nur bei einem Wechsel. "#" kommt in HA-Entity-IDs nie vor.
--
-- 1. Nicht reduzieren: Jede neue Fehler-Entität bekommt beim Anlegen roh_behalten = true
--    (Mechanik aus 010: Rohzeilen werden vor dem Löschen nach roh_behalten kopiert, zählen
--    zum 500-MB-Limit) und Art "letzter", fest. Ein Ausfall von 20 Sekunden bleibt so
--    auch nach Jahren sichtbar, statt im 15-Minuten-Raster zu verschwinden.
-- 2. ausfaelle(von, bis): eine Zeile je Ausfall (Entität, Beginn, Ende, Dauer, Art).
--    Ende NULL = läuft noch. Wechsel unknown -> unavailable bleibt EIN Ausfall.
--    Doppelte Codes (z. B. nach einem HA-Neustart) zählen nicht doppelt.
-- 3. ausfall_rangliste(tage): wer fällt am häufigsten aus (Anzahl, Gesamtdauer im
--    Zeitraum, längster Ausfall, letzter Beginn, läuft gerade).
--    Hinweis: "gesamt" zählt nur den Teil im Zeitraum, "laengster" ist die volle Dauer
--    eines Ausfalls. Bei einem Ausfall, der vor dem Zeitraum begann, kann "laengster"
--    daher größer als "gesamt" sein – gewollt.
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 11 THEN   -- 0.1.36: leere Tabelle = fehlt
        RAISE EXCEPTION '011 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

-- ------------------------------------------------------------ 1. Nicht reduzieren

CREATE OR REPLACE FUNCTION _fehler_entitaet_vorgaben()
RETURNS trigger
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
BEGIN
    IF right(NEW.entity_id, 4) = '#f1g' THEN
        NEW.roh_behalten := true;
        NEW.art := 'letzter';
        NEW.art_fest := true;
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS fehler_entitaet_vorgaben ON entitaet;
CREATE TRIGGER fehler_entitaet_vorgaben
    BEFORE INSERT ON entitaet
    FOR EACH ROW EXECUTE FUNCTION _fehler_entitaet_vorgaben();

-- Falls schon welche da sind (erneutes Einspielen): gleich behandeln
UPDATE entitaet SET roh_behalten = true, art = 'letzter', art_fest = true
WHERE right(entity_id, 4) = '#f1g' AND (NOT roh_behalten OR art <> 'letzter' OR NOT art_fest);

-- ------------------------------------------------------------ 2. Ausfälle

-- Rohzeilen aus messung (ab der Grenze von roh_behalten) und roh_behalten, wie werte().
-- Insel = alles ab einer 0 bis vor die nächste 0; die Codes > 0 einer Insel sind ein
-- Ausfall, die 0 der nächsten Insel ist sein Ende.
CREATE OR REPLACE FUNCTION ausfaelle(p_von timestamptz DEFAULT now() - INTERVAL '30 days',
                                     p_bis timestamptz DEFAULT now())
RETURNS TABLE (entity_id text, beginn timestamptz, ende timestamptz, dauer interval,
               zustand text, meldungen int)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH f AS (
        SELECT e.id, left(e.entity_id, length(e.entity_id) - 4) AS basis
        FROM entitaet e
        WHERE right(e.entity_id, 4) = '#f1g'
    ), g AS (
        SELECT coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis'),
                        '-infinity'::timestamptz) AS rb
    ), z AS (
        SELECT f.basis, m.zeit, m.wert_num::int AS code
        FROM messung m JOIN f ON f.id = m.entitaet_id, g
        WHERE m.zeit >= g.rb AND m.wert_num IS NOT NULL
        UNION ALL
        SELECT f.basis, r.zeit, r.wert_num::int
        FROM roh_behalten r JOIN f ON f.id = r.entitaet_id
        WHERE r.wert_num IS NOT NULL
    ), i AS (
        SELECT basis, zeit, code,
               sum((code = 0)::int) OVER (PARTITION BY basis ORDER BY zeit, code
                                          ROWS UNBOUNDED PRECEDING) AS insel
        FROM z
    ), a AS (
        SELECT basis, insel,
               min(zeit) AS insel_start,
               min(zeit) FILTER (WHERE code > 0) AS beginn,
               (array_agg(code ORDER BY zeit) FILTER (WHERE code > 0))[1] AS erster,
               count(*) FILTER (WHERE code > 0) AS n
        FROM i
        GROUP BY basis, insel
    ), b AS (
        SELECT basis, beginn, erster, n,
               lead(insel_start) OVER (PARTITION BY basis ORDER BY insel) AS ende
        FROM a
    )
    SELECT b.basis, b.beginn, b.ende, coalesce(b.ende, now()) - b.beginn,
           CASE b.erster WHEN 1 THEN 'unknown' WHEN 2 THEN 'unavailable' ELSE 'ungültig' END,
           b.n::int
    FROM b
    WHERE b.beginn IS NOT NULL
      AND b.beginn < p_bis
      AND coalesce(b.ende, 'infinity'::timestamptz) > p_von
    ORDER BY b.beginn, b.basis
$$;

-- Wer fällt am häufigsten aus. Gesamtdauer nur innerhalb des Zeitraums gezählt.
CREATE OR REPLACE FUNCTION ausfall_rangliste(p_tage int DEFAULT 30)
RETURNS TABLE (entity_id text, anzahl bigint, gesamt interval, laengster interval,
               letzter_beginn timestamptz, laeuft boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT a.entity_id,
           count(*),
           sum(least(coalesce(a.ende, now()), now())
               - greatest(a.beginn, now() - make_interval(days => p_tage))),
           max(a.dauer),
           max(a.beginn),
           bool_or(a.ende IS NULL)
    FROM ausfaelle(now() - make_interval(days => p_tage), now()) a
    GROUP BY a.entity_id
    ORDER BY count(*) DESC, 3 DESC, a.entity_id
$$;

-- ------------------------------------------- Härtung und Rechte (wie 010)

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

REVOKE ALL ON FUNCTION _fehler_entitaet_vorgaben() FROM PUBLIC;
REVOKE ALL ON FUNCTION ausfaelle(timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ausfall_rangliste(int) FROM PUBLIC;

DO $$
DECLARE
    w text := current_schema() || '_writer';
    r text := current_schema() || '_reader';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION ausfaelle(timestamptz, timestamptz) TO %I', w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION ausfall_rangliste(int) TO %I', w);
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION ausfaelle(timestamptz, timestamptz) TO %I', r);
        EXECUTE format('GRANT EXECUTE ON FUNCTION ausfall_rangliste(int) TO %I', r);
    END IF;
END $$;

INSERT INTO schema_version (version, skript) VALUES (13, '013_fehler_entitaeten.sql')
ON CONFLICT (version) DO NOTHING;
-- Spalte "erstellt" gibt es erst ab 012
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'schema_version'
                 AND column_name = 'erstellt') THEN
        EXECUTE 'UPDATE schema_version SET erstellt = DATE ''2026-12-06'' WHERE version = 13 AND erstellt IS NULL';
    END IF;
END $$;

COMMIT;

\echo
\echo '== 013 eingespielt. Fehler-Entitäten bisher:'
SELECT count(*) AS fehler_entitaeten,
       count(*) FILTER (WHERE roh_behalten AND art = 'letzter' AND art_fest) AS davon_roh_behalten
FROM entitaet WHERE right(entity_id, 4) = '#f1g';
SELECT CASE WHEN to_regclass('fehler_ausnahme') IS NOT NULL
            THEN 'ACHTUNG: 842 ist eingespielt – bitte 842_fehler_ausnahmen.sql erneut einspielen (Ausnahmen-Filter)'
            ELSE 'ok' END AS hinweis_842;
\echo '== Wer fällt am häufigsten aus (30 Tage, anfangs leer):'
SELECT * FROM ausfall_rangliste(30) LIMIT 10;
