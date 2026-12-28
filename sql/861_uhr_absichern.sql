-- Langzeitspeicher (lzs) – 861: wenn die Uhr des db-servers falsch ging (0.1.65)
--   sudo -u postgres psql -X -d lzs           -P pager=off -v schema=lzs      -f 861_uhr_absichern.sql
--   sudo -u postgres psql -X -d homeassistant -P pager=off -v schema=lzs_test -f 861_uhr_absichern.sql
--
-- Freiwillig und ohne neue Versionsnummer: Die Integration läuft mit und ohne. Kann mehrfach laufen, setzt 018 voraus und
-- ändert keine Messdaten.
--
-- 1. Schutz. Läuft die Uhr des db-servers um Tage vor, löschten die nächtlichen Jobs Rohdaten, 15-Minuten-Werte und das
--    Lieferprotokoll zu früh (Stunden- und Tageswerte blieben). Jetzt zählt zusätzlich die Uhr von Home Assistant: der jüngste
--    Wert. Lief sie um mehr als 30 Tage nach (leere Batterie, kein Zeitserver), verschwanden Lebenszeichen am Tag darauf, und in
--    der Nacht danach wurde daraus eine Lücke, wo keine war.
-- 2. Reparatur, nachdem die Uhr wieder stimmt: noch einmal ausführen. Jobs, die erst zum falschen Datum wieder liefen, starten
--    sofort, und die Zeitmittel rechnen sich aus den Rohdaten neu.
--    Zu erkennen am Sensor „DB-Jobs mit Fehler“ (ab 0.1.65): „steht bis …“.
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
    IF coalesce((SELECT max(version) FROM schema_version), 0) < 18 THEN
        RAISE EXCEPTION '018 ist nicht eingespielt – Abbruch, nichts geändert';
    END IF;
END $$;

BEGIN;

-- lieferung_aufraeumen: Stand 015, dazu zählen beide Uhren – wann der db-server die Lieferung empfing und bis wann sie reicht
CREATE OR REPLACE PROCEDURE lieferung_aufraeumen(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
BEGIN
    PERFORM _luecken_festschreiben();
    DELETE FROM lieferung
    WHERE greatest(empfangen, bis) < least(now(), (SELECT max(bis) FROM lieferung) + INTERVAL '1 day') - INTERVAL '30 days';
END
$$;

-- lzs_aufraeumen: Stand 018, dazu die Prüfung am Anfang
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
    -- 861: Zwei Uhren müssen dasselbe sagen. Ist der jüngste Wert über einen Tag alt, geht die des db-servers womöglich vor
    -- (oder Home Assistant war lange aus). Dann heute nichts löschen: Rohdaten kämen nicht wieder.
    IF now() > (SELECT max(zeit) FROM messung) + INTERVAL '1 day' THEN
        RAISE WARNING 'lzs_aufraeumen: Der jüngste Wert ist von %, die Uhr des db-servers sagt % – nichts gelöscht',
            (SELECT max(zeit) FROM messung), now();
        RETURN;
    END IF;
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

-- lzs_zeitmittel: Stand 009, dazu die Erholung nach einer vorgehenden Uhr
CREATE OR REPLACE PROCEDURE lzs_zeitmittel(job_id int, config jsonb)
LANGUAGE plpgsql
SET search_path FROM CURRENT
AS $$
DECLARE
    v_jetzt timestamptz := now();
    v_seit  timestamptz := (SELECT wert::timestamptz FROM einstellung WHERE name = 'zm_lieferung_seit');
    v_nach  timestamptz;
    v_roh   timestamptz;
    v_stufe text;
    v_wm    timestamptz;
    v_bis   timestamptz;
    v_ende  timestamptz;
    i       int;
BEGIN
    -- Nie zwei Läufe gleichzeitig (Job und Handaufruf)
    IF NOT pg_try_advisory_xact_lock(hashtext(current_schema() || '.lzs_zeitmittel')) THEN
        RAISE NOTICE 'lzs_zeitmittel läuft schon – übersprungen';
        RETURN;
    END IF;
    -- Nachlieferungen: frühester Zeitpunkt aller Lieferungen seit dem letzten Lauf
    -- (10 min Überlappung für Lieferungen, die während des letzten Laufs liefen)
    SELECT min(von) INTO v_nach FROM lieferung
    WHERE von IS NOT NULL AND empfangen > coalesce(v_seit, '-infinity'::timestamptz) - INTERVAL '10 minutes';
    -- 861: Der letzte Lauf liegt in der Zukunft – die Uhr des db-servers ging vor. Was danach kam, ist noch nicht
    -- eingerechnet und würde es erst, wenn dieses Datum erreicht ist: alles aus den vorhandenen Rohdaten neu rechnen.
    IF v_seit > v_jetzt THEN
        v_nach := least(v_nach, v_jetzt - INTERVAL '10 days');
    END IF;
    -- Bis hier sind Rohdaten gelöscht (lzs_aufraeumen merkt es sich; gelöscht wird nach
    -- ganzen UTC-Tagen). Ein Raster, das davor beginnt (Berliner Tag: 1–2 Stunden), behält
    -- seinen Wert aus vollständigen Rohdaten, statt aus dem Rest neu gerechnet zu werden.
    v_roh := coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'),
                      '-infinity'::timestamptz);

    FOREACH v_stufe IN ARRAY ARRAY['15', '60', 'tag'] LOOP
        v_wm := (SELECT wert::timestamptz FROM einstellung WHERE name = 'zm_' || v_stufe);
        IF v_wm IS NULL THEN
            v_wm := _zm_raster('tag', (SELECT min(zeit) FROM messung));
            CONTINUE WHEN v_wm IS NULL;   -- noch keine Daten
        END IF;
        IF v_nach IS NOT NULL AND v_nach < v_wm THEN
            v_wm := _zm_raster(v_stufe, greatest(v_nach, v_roh));
            IF v_wm < v_roh THEN
                v_wm := _zm_ende(v_stufe, v_wm);
            END IF;
        END IF;
        -- nur abgeschlossene Raster (2 min Abstand für Daten unterwegs)
        v_bis := _zm_raster(v_stufe, v_jetzt - INTERVAL '2 minutes');
        FOR i IN 1..3 LOOP
            EXIT WHEN v_wm >= v_bis;
            v_ende := least(v_bis, tag_ende(_zm_raster('tag', v_wm)));
            v_ende := _zm_raster(v_stufe, v_ende);   -- Tagesende liegt auf jedem Raster
            PERFORM _zeitmittel_rechnen(v_stufe, v_wm, v_ende);
            v_wm := v_ende;
        END LOOP;
        INSERT INTO einstellung (name, wert) VALUES ('zm_' || v_stufe, v_wm::text)
        ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
    END LOOP;
    INSERT INTO einstellung (name, wert) VALUES ('zm_lieferung_seit', v_jetzt::text)
    ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert;
END
$$;

COMMIT;

\echo
\echo '== 861 eingespielt. Jobs, die erst viel später wieder gelaufen wären (leer = alles in Ordnung):'
SELECT j.job_id, j.proc_name, s.next_start AS haette_gewartet_bis,
       (SELECT a.next_start FROM alter_job(j.job_id, next_start => now() + INTERVAL '1 minute') a) AS laeuft_jetzt_um
FROM timescaledb_information.jobs j
JOIN timescaledb_information.job_stats s USING (job_id)
WHERE j.scheduled AND s.next_start > now() + j.schedule_interval + INTERVAL '1 hour'
ORDER BY 1;
