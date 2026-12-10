-- Langzeitspeicher Beta – Ausnahmen der Ausfall-Liste aus Home Assistant pflegen
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 843_fehler_ausnahmen_ha.sql
--
-- Setzt 842 voraus. Kann gefahrlos mehrfach laufen. Ändert keine Messdaten.
-- Board-Skript: kein neuer Schema-Stand. Ab Integration 0.1.26 ist HA führend: Die Liste
-- unter Konfigurieren › Ungültige Werte › "Ausfall-Liste: ausblenden" (oder im Board) wird
-- mit setze_fehler_ausnahmen() in die Tabelle fehler_ausnahme gespiegelt. Beim ersten Mal
-- übernimmt HA den heutigen Inhalt der Tabelle (fehler_ausnahmen_lesen()).
-- Von Hand in der Tabelle geänderte Muster überschreibt HA beim nächsten Abgleich.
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

CREATE OR REPLACE FUNCTION fehler_ausnahmen_lesen()
RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
    SELECT coalesce(array_agg(muster ORDER BY muster), '{}') FROM fehler_ausnahme
$$;

-- Tabelle genau auf p_muster bringen. Ungültige Muster: Fehler, nichts geändert.
-- Rückgabe: Zahl der Muster danach.
CREATE OR REPLACE FUNCTION setze_fehler_ausnahmen(p_muster text[])
RETURNS int
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    v_falsch text;
    v_n      int;
BEGIN
    SELECT m INTO v_falsch FROM unnest(coalesce(p_muster, '{}')) m
    WHERE m IS NULL OR m !~ '^[a-z_]+\.[a-z0-9_*]+$' LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'Ungültiges Muster: % (Form domain.objekt, Platzhalter nur *)', v_falsch;
    END IF;
    DELETE FROM fehler_ausnahme WHERE muster <> ALL (coalesce(p_muster, '{}'));
    INSERT INTO fehler_ausnahme (muster, notiz)
    SELECT DISTINCT m, 'aus Home Assistant' FROM unnest(coalesce(p_muster, '{}')) m
    ON CONFLICT (muster) DO NOTHING;
    SELECT count(*) INTO v_n FROM fehler_ausnahme;
    RETURN v_n;
END
$$;

DO $$
BEGIN
    EXECUTE format('ALTER FUNCTION fehler_ausnahmen_lesen() SET search_path = %I, public, pg_temp', current_schema());
    EXECUTE format('ALTER FUNCTION setze_fehler_ausnahmen(text[]) SET search_path = %I, public, pg_temp', current_schema());
END $$;
REVOKE ALL ON FUNCTION fehler_ausnahmen_lesen() FROM PUBLIC;
REVOKE ALL ON FUNCTION setze_fehler_ausnahmen(text[]) FROM PUBLIC;
DO $$
DECLARE
    w text := current_schema() || '_writer';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = w) THEN
        EXECUTE format('GRANT EXECUTE ON FUNCTION fehler_ausnahmen_lesen() TO %I', w);
        EXECUTE format('GRANT EXECUTE ON FUNCTION setze_fehler_ausnahmen(text[]) TO %I', w);
    END IF;
END $$;

COMMIT;

\echo
\echo '== 843 eingespielt. Ausnahmen jetzt (HA übernimmt sie beim nächsten Abgleich):'
SELECT fehler_ausnahmen_lesen();
