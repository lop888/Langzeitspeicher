-- Langzeitspeicher (lzs) – Archiv in groessen_mb() aufgeschlüsselt (Board-Skript, kein Schema-Stand)
--   sudo -u postgres psql -d homeassistant -P pager=off -v schema=lzs_test -f 846_archiv_groessen.sql
--
-- Setzt 840 (groessen_mb) voraus. Kann gefahrlos mehrfach laufen. NUR LESEN: ändert keine Messdaten.
--
-- Die Karte "Größe" zeigte das Archiv als eine Zahl (archiv_mb). Am 21.12.2026 lagen dort nach einem
-- Import 300 MB, ohne dass zu sehen war, woraus sie bestehen und dass 286 MB davon nur nicht komprimiert
-- waren. groessen_mb() liefert deshalb vier Spalten mehr – der YAML-Sensor "LZS (Beta) Größe" übernimmt
-- sie von selbst als Attribute (kein neuer Sensor, kein HA-Neustart):
--   intern_mb          alles außer dem Archiv (gesamt_mb − archiv_mb: Roh, 15 min, Stunde, Tag)
--   archiv_stunde_mb   Tabelle archiv_stunde (Stundenwerte vor start_neu)
--   archiv_tag_mb      Tageswerte daraus (archiv_tag)
--   archiv_offen_mb    was davon NICHT komprimiert auf der Platte liegt (Daten und Indizes außerhalb des
--                      komprimierten Teils). Normal genau 0,0; größer nur zwischen einem Import und dem
--                      nächsten Lauf des Jobs lzs_archiv_tag, der das Archiv komprimiert (016, 0.1.55b).
-- Die bisherigen Spalten bleiben, wie sie sind: Die Funktion aus 840 heißt jetzt groessen_mb_basis(),
-- groessen_mb() hängt intern_mb und die drei Spalten aus archiv_groessen() an. Wird 840 später noch
-- einmal eingespielt, danach auch dieses Skript noch einmal.
\set ON_ERROR_STOP on
SELECT set_config('lzs.ziel', :'schema', false);
DO $$
BEGIN
    IF to_regclass(format('%I.archiv_stunde', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION 'Schema % ohne archiv_stunde – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
    IF to_regprocedure(format('%I.groessen_mb()', current_setting('lzs.ziel'))) IS NULL
       AND to_regprocedure(format('%I.groessen_mb_basis()', current_setting('lzs.ziel'))) IS NULL THEN
        RAISE EXCEPTION '840 (groessen_mb) ist in % nicht eingespielt – Abbruch, nichts geändert', current_setting('lzs.ziel');
    END IF;
END $$;
SET search_path TO :"schema", public;

BEGIN;

-- 1. Größen des Archivs in MB (1 MB = 1024 × 1024 Byte, wie pg_size_pretty)
CREATE OR REPLACE FUNCTION archiv_groessen()
RETURNS TABLE (stunde_mb numeric, tag_mb numeric, offen_mb numeric)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    WITH t AS (
        SELECT 'stunde' AS teil, current_schema()::name AS hs, 'archiv_stunde'::name AS hn
        WHERE to_regclass(format('%I.archiv_stunde', current_schema())) IS NOT NULL
        UNION ALL
        SELECT 'tag', c.materialization_hypertable_schema, c.materialization_hypertable_name
        FROM timescaledb_information.continuous_aggregates c
        WHERE c.view_schema = current_schema() AND c.view_name = 'archiv_tag'
    ), g AS (
        SELECT t.teil,
               (SELECT sum(d.total_bytes) FROM hypertable_detailed_size(format('%I.%I', t.hs, t.hn)::regclass) d) AS gesamt,
               -- Der Block selbst ohne seinen komprimierten Teil. Nach dem Komprimieren ist er leer bis auf
               -- wenige kB für leere Indizes – die zählen nicht. Gezählt wird nach derselben Regel, nach der
               -- der Job lzs_archiv_tag (016) einen Block packt: nicht komprimiert, oder Daten bzw. mehr als
               -- 1 MB neben dem komprimierten Teil. 0,0 heißt also: Der Job hat nichts zu tun.
               (SELECT sum(x.offen) FILTER (WHERE NOT x.voll OR x.daten > 0 OR x.offen > 1048576)
                FROM (SELECT b.is_compressed AS voll,
                             pg_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) AS daten,
                             pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) AS offen
                      FROM timescaledb_information.chunks b
                      WHERE b.hypertable_schema = t.hs AND b.hypertable_name = t.hn) x) AS offen
        FROM t
    )
    SELECT round(coalesce(sum(g.gesamt) FILTER (WHERE g.teil = 'stunde'), 0) / 1048576.0, 1),
           round(coalesce(sum(g.gesamt) FILTER (WHERE g.teil = 'tag'), 0) / 1048576.0, 1),
           round(coalesce(sum(g.offen), 0) / 1048576.0, 1)
    FROM g
$$;

-- 2. groessen_mb(): bisherige Spalten + Archiv. Die Spaltenliste kommt aus der vorhandenen Funktion
--    (840 steht nicht im Projekt), ihre Rechte werden übernommen.
DO $$
DECLARE
    v_jetzt  regprocedure := to_regprocedure('groessen_mb()');
    v_unsere boolean;
    v_sp     text;
    v_acl    aclitem[];
    r        record;
BEGIN
    IF v_jetzt IS NOT NULL THEN
        SELECT 'archiv_stunde_mb' = ANY (p.proargnames) INTO v_unsere FROM pg_proc p WHERE p.oid = v_jetzt;
        IF coalesce(v_unsere, false) THEN
            IF to_regprocedure('groessen_mb_basis()') IS NULL THEN
                RAISE EXCEPTION 'groessen_mb() ist schon erweitert, groessen_mb_basis() fehlt aber – 840 neu einspielen, dann 846';
            END IF;
            DROP FUNCTION groessen_mb();
        ELSE
            -- Fassung aus 840 (erstes Mal, oder 840 wurde danach neu eingespielt): sie wird die Basis
            IF to_regprocedure('groessen_mb_basis()') IS NOT NULL THEN
                DROP FUNCTION groessen_mb_basis();
            END IF;
            ALTER FUNCTION groessen_mb() RENAME TO groessen_mb_basis;
        END IF;
    END IF;
    SELECT string_agg(format('%I %s', a.n, format_type(a.t, NULL)), ', ' ORDER BY a.i) INTO v_sp
    FROM pg_proc p, unnest(p.proargnames, p.proallargtypes, p.proargmodes) WITH ORDINALITY AS a(n, t, m, i)
    WHERE p.oid = 'groessen_mb_basis()'::regprocedure AND a.m IN ('t', 'o');
    SELECT p.proacl INTO v_acl FROM pg_proc p WHERE p.oid = 'groessen_mb_basis()'::regprocedure;
    IF v_sp IS NULL THEN
        RAISE EXCEPTION 'groessen_mb_basis() liefert keine benannten Spalten – Abbruch, nichts geändert';
    END IF;
    IF (SELECT NOT (p.proargnames @> ARRAY['gesamt_mb', 'archiv_mb']) FROM pg_proc p
        WHERE p.oid = 'groessen_mb_basis()'::regprocedure) THEN
        RAISE EXCEPTION 'groessen_mb_basis() hat die Spalten gesamt_mb/archiv_mb nicht – Abbruch, nichts geändert';
    END IF;
    EXECUTE format($f$
        CREATE FUNCTION groessen_mb()
        RETURNS TABLE (%s, intern_mb numeric, archiv_stunde_mb numeric, archiv_tag_mb numeric, archiv_offen_mb numeric)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = %I, public, pg_temp
        AS $q$ SELECT b.*, (b.gesamt_mb - b.archiv_mb)::numeric, a.stunde_mb, a.tag_mb, a.offen_mb
               FROM groessen_mb_basis() b, archiv_groessen() a $q$
    $f$, v_sp, current_schema());
    -- Rechte wie bei der Basis (ohne eigene Rechte gilt die Vorgabe von PostgreSQL)
    IF v_acl IS NOT NULL THEN
        REVOKE ALL ON FUNCTION groessen_mb() FROM PUBLIC;
        FOR r IN SELECT x.grantee FROM aclexplode(v_acl) x WHERE x.privilege_type = 'EXECUTE' LOOP
            IF r.grantee = 0 THEN
                GRANT EXECUTE ON FUNCTION groessen_mb() TO PUBLIC;
            ELSE
                EXECUTE format('GRANT EXECUTE ON FUNCTION groessen_mb() TO %I', pg_get_userbyid(r.grantee));
            END IF;
        END LOOP;
    END IF;
END $$;

ALTER FUNCTION archiv_groessen() SET search_path = :"schema", public, pg_temp;
REVOKE ALL ON FUNCTION archiv_groessen() FROM PUBLIC;

COMMIT;

-- Stand zeigen: Blöcke des Archivs, dann die Zeile, die HA liest
SELECT CASE WHEN b.hypertable_name = 'archiv_stunde' THEN 'archiv_stunde' ELSE 'archiv_tag' END AS tabelle,
       b.chunk_name AS block, b.range_start::date AS von, b.range_end::date AS bis,
       CASE WHEN b.is_compressed THEN 'ja' ELSE 'NEIN' END AS komprimiert,
       pg_size_pretty(d.total_bytes) AS groesse,
       pg_size_pretty(pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass)) AS davon_offen
FROM timescaledb_information.chunks b
     JOIN LATERAL chunks_detailed_size(format('%I.%I', b.hypertable_schema, b.hypertable_name)::regclass) d
          ON d.chunk_schema = b.chunk_schema AND d.chunk_name = b.chunk_name
WHERE (b.hypertable_schema = :'schema' AND b.hypertable_name = 'archiv_stunde')
   OR (b.hypertable_schema, b.hypertable_name) IN (
        SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
        FROM timescaledb_information.continuous_aggregates c
        WHERE c.view_schema = :'schema' AND c.view_name = 'archiv_tag')
ORDER BY 1, b.range_start;
\timing on
SELECT * FROM groessen_mb();
\timing off
