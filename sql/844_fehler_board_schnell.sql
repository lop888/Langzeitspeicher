-- Langzeitspeicher Beta – fehler_board() und Ausfall-Liste schneller (Board-Skript, kein Schema-Stand)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 844_fehler_board_schnell.sql
--
-- Setzt 842 voraus. Kann gefahrlos mehrfach laufen. Ändert keine Daten.
--
-- Befund (pg_stat_statements 15.11.–10.12.2026): fehler_board() 0,3 s je Aufruf, >11.000 Aufrufe.
-- Ursache: Jeder Aufruf wertete die GESAMTE Fehler-Historie dreimal mit Fensterfunktionen aus
-- (ausfaelle(), ausfall_rangliste(), ausgeblendet) – und wurde mit jedem Tag langsamer.
-- Neu:
-- 1. _ausfaelle_alle() liest je Fehler-Entität erst ab der letzten Rückmeldung "wieder gültig"
--    (Code 0) vor Fensterbeginn. Davor liegende Ausfälle sind abgeschlossen und fallen ohnehin
--    aus dem Zeitraum. Ergebnis unverändert; ausfaelle() und ausfall_rangliste() profitieren mit.
-- 2. fehler_board() rechnet die Ausfälle einmal und leitet Rangliste und "ausgeblendet" daraus ab.
--
-- Sicherung: Das Skript rechnet vor dem Ersetzen alte Ergebnisse (Board, Liste 30 Tage und 1 Jahr),
-- ersetzt in derselben Transaktion und vergleicht. Weicht etwas ab: Abbruch, nichts geändert.
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regclass(format('%I.fehler_ausnahme', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION '842 ist in % nicht eingespielt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

BEGIN;

-- ------------------------------------------------ vorher: alte Ergebnisse und Zeit
CREATE TEMP TABLE _vorher ON COMMIT DROP AS
SELECT clock_timestamp() AS t0,
       (SELECT to_jsonb(b) FROM fehler_board() b) AS board,
       clock_timestamp() AS t1,
       (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.beginn, x.entity_id, x.ende), '[]')
          FROM _ausfaelle_alle(now() - INTERVAL '30 days', now()) x) AS liste_30,
       (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.beginn, x.entity_id, x.ende), '[]')
          FROM _ausfaelle_alle(now() - INTERVAL '1 year', now()) x) AS liste_1j,
       (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.beginn, x.entity_id, x.ende), '[]')
          FROM _ausfaelle_alle(now() - INTERVAL '3 days', now() - INTERVAL '1 day') x) AS liste_mitte;

-- ------------------------------------------------ 1. Ausfälle ab der letzten Rückmeldung
CREATE OR REPLACE FUNCTION _ausfaelle_alle(p_von timestamptz, p_bis timestamptz)
RETURNS TABLE (entity_id text, beginn timestamptz, ende timestamptz, dauer interval,
               zustand text, meldungen int)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH g AS (
        SELECT coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis'),
                        '-infinity'::timestamptz) AS rb
    ), f AS (
        -- je Fehler-Entität: letzte Rückmeldung "wieder gültig" vor Fensterbeginn (Indexsuche rückwärts)
        SELECT e.id, left(e.entity_id, length(e.entity_id) - 4) AS basis,
               coalesce(greatest(
                   (SELECT max(m.zeit) FROM messung m, g
                    WHERE m.entitaet_id = e.id AND m.zeit >= g.rb AND m.zeit < p_von AND m.wert_num = 0),
                   (SELECT max(r.zeit) FROM roh_behalten r
                    WHERE r.entitaet_id = e.id AND r.zeit < p_von AND r.wert_num = 0)),
                   '-infinity'::timestamptz) AS ab
        FROM entitaet e
        WHERE right(e.entity_id, 4) = '#f1g'
    ), z AS (
        SELECT f.basis, m.zeit, m.wert_num::int AS code
        FROM messung m JOIN f ON f.id = m.entitaet_id, g
        WHERE m.zeit >= g.rb AND m.zeit >= f.ab AND m.wert_num IS NOT NULL
        UNION ALL
        SELECT f.basis, r.zeit, r.wert_num::int
        FROM roh_behalten r JOIN f ON f.id = r.entitaet_id
        WHERE r.zeit >= f.ab AND r.wert_num IS NOT NULL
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

-- ------------------------------------------------ 2. Board: Ausfälle einmal rechnen
CREATE OR REPLACE FUNCTION fehler_board()
RETURNS TABLE (ausfaelle_30d bigint, ausfaelle_7d bigint, ausfaelle_24h bigint, laufend bigint,
               betroffen_30d bigint, letzter_beginn timestamptz, fehler_entitaeten bigint,
               fehler_zeilen bigint, fehler_kb numeric, roh_behalten_prozent numeric,
               logbuch_mb numeric, rangliste json, ausgeblendet_30d bigint, ausnahmen json)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH alle AS MATERIALIZED (
        SELECT * FROM _ausfaelle_alle(now() - INTERVAL '30 days', now())
    ), a AS MATERIALIZED (
        SELECT * FROM alle WHERE NOT _fehler_ausgenommen(alle.entity_id)
    ), f AS (
        SELECT id FROM entitaet WHERE right(entity_id, 4) = '#f1g'
    ), rb AS (
        SELECT count(*) FILTER (WHERE r.entitaet_id IN (SELECT id FROM f)) AS fehler, count(*) AS alle
        FROM roh_behalten r
    ), z AS (
        SELECT (SELECT count(*) FROM messung m WHERE m.entitaet_id IN (SELECT id FROM f)
                  AND m.zeit >= coalesce((SELECT wert::timestamptz FROM einstellung
                                          WHERE name = 'roh_behalten_bis'), '-infinity'))
             + rb.fehler AS n, rb.alle
        FROM rb
    ), rl AS (
        -- wie ausfall_rangliste(30), aus denselben Ausfällen
        SELECT a.entity_id,
               count(*) AS anzahl,
               sum(least(coalesce(a.ende, now()), now()) - greatest(a.beginn, now() - INTERVAL '30 days')) AS gesamt,
               max(a.dauer) AS laengster,
               max(a.beginn) AS letzter_beginn,
               bool_or(a.ende IS NULL) AS laeuft
        FROM a
        GROUP BY a.entity_id
        ORDER BY count(*) DESC, 3 DESC, a.entity_id
        LIMIT 10
    ), r AS (
        SELECT json_agg(json_build_object(
                   'entity_id', x.entity_id,
                   'anzahl', x.anzahl,
                   'gesamt_min', round(extract(epoch FROM x.gesamt) / 60.0, 1),
                   'laengster_min', round(extract(epoch FROM x.laengster) / 60.0, 1),
                   'letzter_beginn', x.letzter_beginn,
                   'laeuft', x.laeuft) ORDER BY x.anzahl DESC, x.gesamt DESC, x.entity_id) AS liste
        FROM rl x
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
           round(100.0 * z.alle
                 / nullif(floor(coalesce((SELECT wert::numeric FROM einstellung
                                          WHERE name = 'roh_behalten_limit_mb'), 500) * 1048576 / 100), 0), 1),
           (SELECT round(pg_database_size(d.datname) / 1048576.0, 1)
              FROM pg_database d WHERE d.datname = 'lzs_logbuch'),
           coalesce(r.liste, '[]'::json),
           (SELECT count(*) FROM alle) - (SELECT count(*) FROM a),
           coalesce((SELECT json_agg(json_build_object('muster', x.muster, 'notiz', x.notiz) ORDER BY x.muster)
                     FROM fehler_ausnahme x), '[]'::json)
    FROM z, r
$$;

ALTER FUNCTION _ausfaelle_alle(timestamptz, timestamptz) SET search_path = :"schema", public, pg_temp;
ALTER FUNCTION fehler_board() SET search_path = :"schema", public, pg_temp;

-- ------------------------------------------------ nachher: vergleichen, sonst Abbruch
DO $$
DECLARE
    v record;
    t_neu interval;
    b_neu jsonb;
    t0 timestamptz;
BEGIN
    SELECT * INTO v FROM _vorher;
    t0 := clock_timestamp();
    SELECT to_jsonb(b) INTO b_neu FROM fehler_board() b;
    t_neu := clock_timestamp() - t0;
    IF b_neu IS DISTINCT FROM v.board THEN
        RAISE EXCEPTION 'fehler_board() weicht ab – nichts geändert. alt: %, neu: %', v.board, b_neu;
    END IF;
    IF (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.beginn, x.entity_id, x.ende), '[]')
          FROM _ausfaelle_alle(now() - INTERVAL '30 days', now()) x) IS DISTINCT FROM v.liste_30
       OR (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.beginn, x.entity_id, x.ende), '[]')
             FROM _ausfaelle_alle(now() - INTERVAL '1 year', now()) x) IS DISTINCT FROM v.liste_1j
       OR (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.beginn, x.entity_id, x.ende), '[]')
             FROM _ausfaelle_alle(now() - INTERVAL '3 days', now() - INTERVAL '1 day') x)
          IS DISTINCT FROM v.liste_mitte THEN
        RAISE EXCEPTION 'Ausfall-Liste weicht ab – nichts geändert';
    END IF;
    RAISE NOTICE 'Vergleich: Board und Ausfall-Listen gleich. fehler_board() vorher % ms, jetzt % ms',
        round((extract(epoch FROM v.t1 - v.t0) * 1000)::numeric), round((extract(epoch FROM t_neu) * 1000)::numeric);
END $$;

COMMIT;
