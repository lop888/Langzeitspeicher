-- Langzeitspeicher (lzs) – Notfall-API: Sperre und Abfragen (20.12.2026, lzs 0.1.54)
--   Beta:    sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 880_notfall_api.sql
--   Stabil:  sudo -u postgres psql -d lzs           -P pager=off -v schema=lzs      -f 880_notfall_api.sql
--
-- Setzt 014 voraus (werte() mit Lücken). Kann gefahrlos mehrfach laufen. Ändert keine Messdaten.
-- Zusatz-Skript wie 843: kein neuer Schema-Stand, die Integration braucht es nicht zum Schreiben.
--
-- Was es anlegt – alles in einem EIGENEN Schema "<schema>_notfall" (z. B. lzs_test_notfall):
--   notfall_sperre          eine Zeile: frei ja/nein. Fehlt die Zeile, gilt GESPERRT.
--   notfall_sperre_setzen() nur für die Integration (Rolle <schema>_writer): Option
--                           Konfigurieren › Notfall-API in Home Assistant. Standard: gesperrt.
--   notfall_status()        frei ja/nein, seit wann, von wem – das darf die API immer fragen
--   notfall_suche()         Entitäten suchen   ┐ prüfen ZUERST die Sperre und brechen sonst mit
--   notfall_wert()          aktueller Wert     │ "Abfrage gesperrt" ab (Fehlercode LZ001).
--   notfall_verlauf()       Verlauf über werte()┘ Höchstens 400 Punkte je Abruf.
--   Rolle lzs_notfall_api   Anmeldung ohne Passwort, nur lokal über den Socket (peer). Sie darf nur
--                           diese vier Funktionen ausführen und sieht das lzs-Schema selbst nicht:
--                           Ohne Freigabe kommt sie an keine Tabelle und keine andere Funktion
--                           heran, auch nicht an werte() direkt.
--
-- Die Sperre steht in der Datenbank, in die die zugehörige Integration schreibt: Beta in
-- lzs_test_notfall (DB homeassistant), stabil in lzs_notfall (DB lzs). Jede Integration gibt nur
-- ihre eigene Quelle frei.
--
-- Notweg ohne Home Assistant (HA ist führend und setzt beim nächsten Start seinen Wert wieder):
--   sudo -u postgres psql -d homeassistant -P pager=off -c "SELECT lzs_test_notfall.notfall_sperre_setzen(true, 'von Hand')"
\set ON_ERROR_STOP on
\set nschema :schema '_notfall'
SELECT set_config('lzs.ziel', :'schema', false);
SELECT set_config('lzs.notfall', :'nschema', false);
DO $$
BEGIN
    IF to_regclass(format('%I.schema_version', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % fehlt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
    IF length(current_setting('lzs.notfall')) > 63 THEN
        RAISE EXCEPTION 'Schema-Name % zu lang für das Notfall-Schema – Abbruch', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;
DO $$
BEGIN
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 14 THEN
        RAISE EXCEPTION '014 ist nicht eingespielt (werte() fehlt) – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

CREATE SCHEMA IF NOT EXISTS :"nschema";
REVOKE ALL ON SCHEMA :"nschema" FROM PUBLIC;

-- Fehlt die Zeile, ist die API gesperrt. Es gibt nie mehr als eine Zeile.
CREATE TABLE IF NOT EXISTS :"nschema".notfall_sperre (
    id        smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    frei      boolean NOT NULL DEFAULT false,
    geaendert timestamptz NOT NULL DEFAULT now(),
    quelle    text NOT NULL DEFAULT 'unbekannt'
);
REVOKE ALL ON :"nschema".notfall_sperre FROM PUBLIC;

SET search_path TO :"schema", :"nschema", public;

-- Nur die Integration. geaendert/quelle wandern nur bei einem echten Wechsel mit
-- (HA setzt den Wert bei jedem Verbinden).
CREATE OR REPLACE FUNCTION :"nschema".notfall_sperre_setzen(p_frei boolean, p_quelle text DEFAULT 'Home Assistant')
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
BEGIN
    IF p_frei IS NULL THEN
        RAISE EXCEPTION 'notfall_sperre_setzen: frei darf nicht leer sein';
    END IF;
    INSERT INTO notfall_sperre AS s (id, frei, geaendert, quelle)
    VALUES (1, p_frei, now(), left(coalesce(p_quelle, 'unbekannt'), 100))
    ON CONFLICT (id) DO UPDATE
        SET frei      = EXCLUDED.frei,
            geaendert = CASE WHEN s.frei IS DISTINCT FROM EXCLUDED.frei THEN EXCLUDED.geaendert ELSE s.geaendert END,
            quelle    = CASE WHEN s.frei IS DISTINCT FROM EXCLUDED.frei THEN EXCLUDED.quelle ELSE s.quelle END;
    RETURN p_frei;
END
$$;

-- frei = true nur, wenn die Zeile da ist und ausdrücklich freigegeben wurde
CREATE OR REPLACE FUNCTION :"nschema".notfall_status()
RETURNS TABLE (frei boolean, geaendert timestamptz, quelle text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT coalesce(s.frei, false), s.geaendert, s.quelle
    FROM (SELECT 1) x LEFT JOIN notfall_sperre s ON s.id = 1
$$;

-- Erster Schritt jeder Abfrage
CREATE OR REPLACE FUNCTION :"nschema"._notfall_pruefen()
RETURNS void
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
BEGIN
    IF NOT coalesce((SELECT s.frei FROM notfall_sperre s WHERE s.id = 1), false) THEN
        RAISE EXCEPTION 'Abfrage gesperrt'
            USING ERRCODE = 'LZ001',
                  HINT = 'Freigeben in Home Assistant: Langzeitspeicher › Konfigurieren › Notfall-API';
    END IF;
END
$$;

-- Suche: alle Wörter müssen im Namen vorkommen (ohne Platzhalter), mindestens 3 Zeichen.
-- Fehler-Entitäten (Name mit #) bleiben draußen.
CREATE OR REPLACE FUNCTION :"nschema".notfall_suche(p_text text, p_max int DEFAULT 20)
RETURNS TABLE (entity_id text, einheit text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_text  text := lower(btrim(coalesce(p_text, '')));
    v_woert text[];
BEGIN
    PERFORM _notfall_pruefen();
    IF length(v_text) < 3 THEN
        RETURN;
    END IF;
    v_woert := array_remove(regexp_split_to_array(v_text, '\s+'), '');
    RETURN QUERY
    SELECT e.entity_id, e.einheit
    FROM entitaet e
    WHERE strpos(e.entity_id, '#') = 0
      AND NOT EXISTS (SELECT 1 FROM unnest(v_woert) w WHERE strpos(lower(e.entity_id), w) = 0)
    ORDER BY strpos(lower(split_part(e.entity_id, '.', 2)), v_woert[1]) <> 1, length(e.entity_id), e.entity_id
    LIMIT least(greatest(coalesce(p_max, 20), 1), 50);
END
$$;

-- Aktueller Wert (letzter_wert); auch über einen Alias-Namen
CREATE OR REPLACE FUNCTION :"nschema".notfall_wert(p_entity text)
RETURNS TABLE (entity_id text, einheit text, zeit timestamptz, wert double precision, text_wert text,
               ausfall_seit timestamptz)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_id int;
BEGIN
    PERFORM _notfall_pruefen();
    v_id := entitaet_nummer(p_entity);
    IF v_id IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
    SELECT e.entity_id, e.einheit, l.zeit, l.wert_num, l.wert_text, l.ausfall_seit
    FROM entitaet e LEFT JOIN letzter_wert l ON l.entitaet_id = e.id
    WHERE e.id = v_id;
END
$$;

-- Verlauf: werte() mit automatischer Auflösung, höchstens 400 Punkte, nie in die Zukunft,
-- nie weiter zurück als 30 Jahre. Lücken kommen als Lücken (wert NULL, status ausfall/keine_daten).
-- Über mehr als gut ein Jahr liefert werte() Tageswerte – mehr als 400. Dann werden je n
-- aufeinanderfolgende Zeilen zusammengefasst: Mittel (bei Zählern der letzte Wert) der vorhandenen
-- Werte. Fehlt in so einem Block ein Teil, heißt der Status "teilweise" – die Lücke bleibt sichtbar.
-- Ganz leere Blöcke bleiben leer. Bis 400 Zeilen kommt werte() unverändert durch.
CREATE OR REPLACE FUNCTION :"nschema".notfall_verlauf(p_entity text, p_von timestamptz, p_bis timestamptz)
RETURNS TABLE (zeit timestamptz, wert double precision, text_wert text, status text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_von timestamptz := greatest(p_von, now() - INTERVAL '30 years');
    v_bis timestamptz := least(p_bis, now());
    v_art text;
BEGIN
    PERFORM _notfall_pruefen();
    IF p_von IS NULL OR p_bis IS NULL OR v_bis <= v_von THEN
        RETURN;
    END IF;
    SELECT e.art INTO v_art FROM entitaet e WHERE e.id = entitaet_nummer(p_entity);
    RETURN QUERY
    WITH w AS (
        SELECT row_number() OVER (ORDER BY x.zeit) - 1 AS i, x.zeit, x.wert, x.text_wert, x.status
        FROM werte(p_entity, v_von, v_bis, NULL, 400) x
    ), g AS (
        SELECT w.*, w.i / greatest(1, ceil((SELECT count(*) FROM w) / 400.0))::bigint AS b FROM w
    )
    SELECT min(g.zeit),
           CASE WHEN v_art = 'letzter'
                THEN (array_agg(g.wert ORDER BY g.zeit DESC) FILTER (WHERE g.wert IS NOT NULL))[1]
                ELSE avg(g.wert) END,
           (array_agg(g.text_wert ORDER BY g.zeit DESC) FILTER (WHERE g.text_wert IS NOT NULL))[1],
           CASE WHEN count(*) = 1 THEN min(g.status)
                WHEN count(g.wert) + count(g.text_wert) = 0 THEN mode() WITHIN GROUP (ORDER BY g.status)
                WHEN count(*) FILTER (WHERE g.wert IS NULL AND g.text_wert IS NULL) > 0 THEN 'teilweise'
                ELSE 'wert' END
    FROM g
    GROUP BY g.b
    ORDER BY 1;
END
$$;

-- Härtung wie in den anderen Skripten
ALTER FUNCTION :"nschema".notfall_sperre_setzen(boolean, text) SET search_path = :"nschema", public, pg_temp;
ALTER FUNCTION :"nschema".notfall_status() SET search_path = :"nschema", public, pg_temp;
ALTER FUNCTION :"nschema"._notfall_pruefen() SET search_path = :"nschema", public, pg_temp;
ALTER FUNCTION :"nschema".notfall_suche(text, int) SET search_path = :"schema", :"nschema", public, pg_temp;
ALTER FUNCTION :"nschema".notfall_wert(text) SET search_path = :"schema", :"nschema", public, pg_temp;
ALTER FUNCTION :"nschema".notfall_verlauf(text, timestamptz, timestamptz) SET search_path = :"schema", :"nschema", public, pg_temp;
REVOKE ALL ON FUNCTION :"nschema".notfall_sperre_setzen(boolean, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION :"nschema".notfall_status() FROM PUBLIC;
REVOKE ALL ON FUNCTION :"nschema"._notfall_pruefen() FROM PUBLIC;
REVOKE ALL ON FUNCTION :"nschema".notfall_suche(text, int) FROM PUBLIC;
REVOKE ALL ON FUNCTION :"nschema".notfall_wert(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION :"nschema".notfall_verlauf(text, timestamptz, timestamptz) FROM PUBLIC;

-- Rolle der API: ohne Passwort, nur lokal (peer). Gibt es sie schon (zweite Quelle), bleibt sie.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lzs_notfall_api') THEN
        CREATE ROLE lzs_notfall_api LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 5;
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO lzs_notfall_api', current_database());
    EXECUTE format('ALTER ROLE lzs_notfall_api IN DATABASE %I SET default_transaction_read_only = on',
                   current_database());
    EXECUTE format('ALTER ROLE lzs_notfall_api IN DATABASE %I SET statement_timeout = %L',
                   current_database(), '15s');
END $$;
GRANT USAGE ON SCHEMA :"nschema" TO lzs_notfall_api;
GRANT EXECUTE ON FUNCTION :"nschema".notfall_status() TO lzs_notfall_api;
GRANT EXECUTE ON FUNCTION :"nschema".notfall_suche(text, int) TO lzs_notfall_api;
GRANT EXECUTE ON FUNCTION :"nschema".notfall_wert(text) TO lzs_notfall_api;
GRANT EXECUTE ON FUNCTION :"nschema".notfall_verlauf(text, timestamptz, timestamptz) TO lzs_notfall_api;

-- Integration: setzen und den Stand lesen
DO $$
DECLARE
    w  text := current_setting('lzs.ziel') || '_writer';
    ns text := current_setting('lzs.notfall');
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', ns, w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION %I.notfall_sperre_setzen(boolean, text) TO %I', ns, w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION %I.notfall_status() TO %I', ns, w);
    ELSE
        RAISE WARNING 'Rolle % fehlt – die Integration kann die Sperre nicht setzen, die API bleibt gesperrt', w;
    END IF;
END $$;
COMMIT;

\echo
\echo '== 880 eingespielt. Stand der Notfall-API (frei = f heißt gesperrt):'
SELECT * FROM :"nschema".notfall_status();
