-- Langzeitspeicher Beta – Ausnahmen für die Ausfall-Liste + Board-Werte (ersetzt 841)
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 842_fehler_ausnahmen.sql
--
-- Setzt 013 voraus. Kann gefahrlos mehrfach laufen. Ändert und löscht keine Messdaten.
-- Board-Skript wie 840/841: kein neuer Schema-Stand (die Integration bleibt bei 13).
--
-- Manche Sensoren melden kurz unknown/unavailable, weil ihre Quelle in Abständen liefert
-- (Ecowitt-Sendeintervall, Optolink-Abfragen). Das sind Lücken, keine Geräteausfälle.
-- Ausnahmen blenden sie in ausfaelle(), ausfall_rangliste() und im Board aus.
-- Ab Integration 0.1.27 werden für Ausgenommene auch keine Fehler-Entitäten mehr
-- geschrieben; schon gespeicherte bleiben und erscheinen wieder, wenn die Ausnahme
-- entfällt. Ab 0.1.26 wird die Liste in HA gepflegt (843), nicht mehr hier von Hand.
--
-- Muster wie bei den Filterregeln: * = beliebig, sonst genau (auch "_" ist ein echtes Zeichen).
--   Hinzufügen:  INSERT INTO lzs_test.fehler_ausnahme (muster, notiz) VALUES ('sensor.xyz_*', 'Grund');
--   Entfernen:   DELETE FROM lzs_test.fehler_ausnahme WHERE muster = 'sensor.xyz_*';
--   Anzeigen:    SELECT * FROM lzs_test.fehler_ausnahme;
-- Ungefilterte Liste: lzs_test._ausfaelle_alle(von, bis) (nur postgres).
--
-- fehler_board() wie 841, dazu ausgeblendet_30d (Ausfälle, die eine Ausnahme verbirgt)
-- und ausnahmen (Liste der Muster mit Grund).
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regprocedure(format('%I.ausfall_rangliste(integer)', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION '013 ist in % nicht eingespielt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

BEGIN;

CREATE TABLE IF NOT EXISTS fehler_ausnahme (
    muster   text PRIMARY KEY CHECK (muster ~ '^[a-z_]+\.[a-z0-9_*]+$'),
    notiz    text,
    angelegt timestamptz NOT NULL DEFAULT now()
);

-- Keine Vorgaben: Die Liste wird ab 843 / Integration 0.1.26 in Home Assistant gepflegt
-- (Konfigurieren > Ungültige Werte > "Ausfall-Liste: ausblenden"). Beispiel von Hand:
--   INSERT INTO fehler_ausnahme (muster, notiz) VALUES
--       ('sensor.wetterstation_*', 'Lücken durch Sendeintervall, kein Geräteausfall')
--   ON CONFLICT (muster) DO NOTHING;

-- Muster -> LIKE: "_" und "%" wörtlich, "*" beliebig
CREATE OR REPLACE FUNCTION _fehler_ausgenommen(p_entity text)
RETURNS boolean
LANGUAGE sql STABLE
SET search_path FROM CURRENT
AS $$
    SELECT EXISTS (SELECT 1 FROM fehler_ausnahme x
                   WHERE p_entity LIKE replace(replace(replace(x.muster, '%', '\%'), '_', '\_'), '*', '%'))
$$;

-- Alle Ausfälle ohne Ausnahmen (Logik unverändert aus 013)
CREATE OR REPLACE FUNCTION _ausfaelle_alle(p_von timestamptz, p_bis timestamptz)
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

-- Ausfälle ohne die Ausnahmen (gleiche Signatur wie 013: Rangliste und Board filtern mit)
CREATE OR REPLACE FUNCTION ausfaelle(p_von timestamptz DEFAULT now() - INTERVAL '30 days',
                                     p_bis timestamptz DEFAULT now())
RETURNS TABLE (entity_id text, beginn timestamptz, ende timestamptz, dauer interval,
               zustand text, meldungen int)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT a.* FROM _ausfaelle_alle(p_von, p_bis) a
    WHERE NOT _fehler_ausgenommen(a.entity_id)
    ORDER BY a.beginn, a.entity_id
$$;

DROP FUNCTION IF EXISTS fehler_board();
CREATE FUNCTION fehler_board()
RETURNS TABLE (ausfaelle_30d bigint, ausfaelle_7d bigint, ausfaelle_24h bigint, laufend bigint,
               betroffen_30d bigint, letzter_beginn timestamptz, fehler_entitaeten bigint,
               fehler_zeilen bigint, fehler_kb numeric, roh_behalten_prozent numeric,
               logbuch_mb numeric, rangliste json, ausgeblendet_30d bigint, ausnahmen json)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH a AS (
        SELECT * FROM ausfaelle(now() - INTERVAL '30 days', now())
    ), f AS (
        SELECT id FROM entitaet WHERE right(entity_id, 4) = '#f1g'
    ), z AS (
        SELECT (SELECT count(*) FROM messung m WHERE m.entitaet_id IN (SELECT id FROM f)
                  AND m.zeit >= coalesce((SELECT wert::timestamptz FROM einstellung
                                          WHERE name = 'roh_behalten_bis'), '-infinity'))
             + (SELECT count(*) FROM roh_behalten r WHERE r.entitaet_id IN (SELECT id FROM f)) AS n
    ), r AS (
        SELECT json_agg(json_build_object(
                   'entity_id', x.entity_id,
                   'anzahl', x.anzahl,
                   'gesamt_min', round(extract(epoch FROM x.gesamt) / 60.0, 1),
                   'laengster_min', round(extract(epoch FROM x.laengster) / 60.0, 1),
                   'letzter_beginn', x.letzter_beginn,
                   'laeuft', x.laeuft) ORDER BY x.anzahl DESC, x.gesamt DESC, x.entity_id) AS liste
        FROM (SELECT * FROM ausfall_rangliste(30) LIMIT 10) x
    )
    SELECT (SELECT count(*) FROM a),
           (SELECT count(*) FROM a WHERE coalesce(a.ende, 'infinity') > now() - INTERVAL '7 days'),
           (SELECT count(*) FROM a WHERE coalesce(a.ende, 'infinity') > now() - INTERVAL '24 hours'),
           (SELECT count(*) FROM a WHERE a.ende IS NULL),
           (SELECT count(DISTINCT a.entity_id) FROM a),
           (SELECT max(a.beginn) FROM a),
           (SELECT count(*) FROM f),
           z.n,
           round(z.n * 100 / 1024.0, 1),
           round(100.0 * (SELECT count(*) FROM roh_behalten)
                 / nullif(floor(coalesce((SELECT wert::numeric FROM einstellung
                                          WHERE name = 'roh_behalten_limit_mb'), 500) * 1048576 / 100), 0), 1),
           (SELECT round(pg_database_size(d.datname) / 1048576.0, 1)
              FROM pg_database d WHERE d.datname = 'lzs_logbuch'),
           coalesce(r.liste, '[]'::json),
           (SELECT count(*) FROM _ausfaelle_alle(now() - INTERVAL '30 days', now())) - (SELECT count(*) FROM a),
           coalesce((SELECT json_agg(json_build_object('muster', x.muster, 'notiz', x.notiz) ORDER BY x.muster)
                     FROM fehler_ausnahme x), '[]'::json)
    FROM z, r
$$;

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

REVOKE ALL ON FUNCTION _fehler_ausgenommen(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION _ausfaelle_alle(timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION ausfaelle(timestamptz, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION fehler_board() FROM PUBLIC;
DO $$
DECLARE
    rolle text;
BEGIN
    FOREACH rolle IN ARRAY ARRAY[current_schema() || '_writer', current_schema() || '_reader'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = rolle) THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION ausfaelle(timestamptz, timestamptz) TO %I', rolle);
            EXECUTE format('GRANT SELECT ON fehler_ausnahme TO %I', rolle);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO yaml', current_schema());
        GRANT EXECUTE ON FUNCTION fehler_board() TO yaml;
    END IF;
END $$;

COMMIT;

\echo
\echo '== 842 eingespielt. Ausnahmen:'
SELECT muster, notiz FROM fehler_ausnahme ORDER BY muster;
\echo '== Board (ausgeblendet = von den Ausnahmen verborgen):'
SELECT ausfaelle_30d, ausfaelle_24h, laufend, betroffen_30d, ausgeblendet_30d, fehler_entitaeten, logbuch_mb
FROM fehler_board();
\echo '== Rangliste ohne Ausnahmen:'
SELECT * FROM ausfall_rangliste(30) LIMIT 10;
