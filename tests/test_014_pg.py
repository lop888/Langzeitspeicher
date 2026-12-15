"""SQL 014 (werte() mit max_punkte und Lücken-Status) gegen echtes PostgreSQL.

Ohne TimescaleDB: Die Stufen sind hier normale Views über messung (wie die Continuous
Aggregates mit Echtzeit-Anteil), time_bucket und last() sind nachgebildet. Geprüft wird die
echte Funktion aus sql/014_werte_luecken.sql. Auf dem db-server prüft 990 (Test 19) dasselbe
mit TimescaleDB.

    python3 -m pytest tests/test_014_pg.py
"""

from __future__ import annotations

import pathlib

import pytest

import test_fehler_013_pg as t
from test_fehler_013_pg import psql
from test_fehler_013_pg import pytestmark  # noqa: F401  (0.1.36: Freigabe LZS_PG_LOKAL=1)

D = pathlib.Path(t.SKRIPT).parent
DB = "lzs_test_014"
S = "lzs_w14"

GRUND = f"""
CREATE OR REPLACE FUNCTION public.time_bucket(i interval, ts timestamptz) RETURNS timestamptz
LANGUAGE sql IMMUTABLE AS $$
    SELECT to_timestamp(floor(extract(epoch FROM ts) / extract(epoch FROM i)) * extract(epoch FROM i)) $$;
CREATE OR REPLACE FUNCTION public.time_bucket(i interval, ts timestamptz, tz text) RETURNS timestamptz
LANGUAGE sql IMMUTABLE AS $$ SELECT date_trunc('day', ts AT TIME ZONE tz) AT TIME ZONE tz $$;
CREATE SCHEMA {S};
SET search_path TO {S}, public;
CREATE TABLE schema_version (version int PRIMARY KEY, skript text NOT NULL,
    eingespielt timestamptz NOT NULL DEFAULT now(), erstellt date);
INSERT INTO schema_version (version, skript) SELECT g, 'x' FROM generate_series(1, 13) g;
CREATE TABLE entitaet (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, entity_id text NOT NULL UNIQUE,
    einheit text, art text NOT NULL DEFAULT 'mittel', roh_behalten boolean NOT NULL DEFAULT false);
CREATE TABLE entitaet_alias (alias text PRIMARY KEY, entitaet_id int NOT NULL);
CREATE TABLE messung (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, wert_num double precision,
    wert_text text, attribut_id int);
CREATE TABLE roh_behalten (LIKE messung);
CREATE TABLE einstellung (name text PRIMARY KEY, wert text NOT NULL);
INSERT INTO einstellung VALUES ('start_neu', '2020-01-01 00:00+00');
CREATE TABLE lieferung (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), empfangen timestamptz DEFAULT now(),
    von timestamptz, bis timestamptz, zeilen_soll int NOT NULL DEFAULT 1, summe_soll double precision NOT NULL DEFAULT 0,
    zeilen_ist int, summe_ist double precision, quelle text);
CREATE TABLE archiv_stunde (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, summe double precision,
    anzahl bigint NOT NULL DEFAULT 1, letzter double precision, letzter_text text, quelle text);
CREATE TABLE archiv_tag (LIKE archiv_stunde);
CREATE TABLE zeitmittel_15 (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, integral double precision, dauer double precision);
CREATE TABLE zeitmittel_60 (LIKE zeitmittel_15);
CREATE TABLE zeitmittel_tag (LIKE zeitmittel_15);
CREATE VIEW stufe_15 AS
    SELECT time_bucket(INTERVAL '15 minutes', zeit) AS zeit, entitaet_id, sum(wert_num) AS summe,
           count(wert_num) AS anzahl,
           (array_agg(wert_num ORDER BY zeit DESC) FILTER (WHERE wert_num IS NOT NULL))[1] AS letzter,
           (array_agg(wert_text ORDER BY zeit DESC) FILTER (WHERE wert_text IS NOT NULL))[1] AS letzter_text
    FROM messung GROUP BY 1, 2;
CREATE VIEW stufe_60 AS
    SELECT time_bucket(INTERVAL '1 hour', zeit) AS zeit, entitaet_id, sum(summe) AS summe,
           sum(anzahl)::bigint AS anzahl,
           (array_agg(letzter ORDER BY zeit DESC) FILTER (WHERE letzter IS NOT NULL))[1] AS letzter,
           (array_agg(letzter_text ORDER BY zeit DESC) FILTER (WHERE letzter_text IS NOT NULL))[1] AS letzter_text
    FROM stufe_15 GROUP BY 1, 2;
CREATE VIEW stufe_tag AS
    SELECT time_bucket(INTERVAL '1 day', zeit, 'Europe/Berlin') AS zeit, entitaet_id, sum(summe) AS summe,
           sum(anzahl)::bigint AS anzahl,
           (array_agg(letzter ORDER BY zeit DESC) FILTER (WHERE letzter IS NOT NULL))[1] AS letzter,
           (array_agg(letzter_text ORDER BY zeit DESC) FILTER (WHERE letzter_text IS NOT NULL))[1] AS letzter_text
    FROM stufe_60 GROUP BY 1, 2;
CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE SET search_path FROM CURRENT
    AS $$ SELECT wert::timestamptz FROM einstellung WHERE name = 'start_neu' $$;
CREATE FUNCTION tag_ende(ts timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE
    AS $$ SELECT ((ts AT TIME ZONE 'Europe/Berlin') + INTERVAL '1 day') AT TIME ZONE 'Europe/Berlin' $$;
CREATE FUNCTION entitaet_nummer(p_entity text) RETURNS int LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
    SELECT coalesce((SELECT a.entitaet_id FROM entitaet_alias a WHERE a.alias = p_entity),
                    (SELECT e.id FROM entitaet e WHERE e.entity_id = p_entity)) $$;
INSERT INTO entitaet (entity_id, art) VALUES ('sensor.m', 'mittel'), ('sensor.z', 'letzter'),
    ('sensor.m#f1g', 'letzter'), ('sensor.t', 'mittel');
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{S}_reader') THEN CREATE ROLE {S}_reader LOGIN; END IF;
END $$;
GRANT USAGE ON SCHEMA {S} TO {S}_reader;
"""

# Basis: eine volle Stunde vor 3 Tagen (UTC), damit alles in der Vergangenheit liegt
B = "(date_trunc('hour', now()) - INTERVAL '3 days')"


def q(sql: str) -> list[list[str]]:
    out = psql(f"SET search_path TO {S}, public; SET timezone TO 'UTC'; " + sql, db=DB).stdout.strip()
    return [z.split("|") for z in out.splitlines() if z]


def einspielen() -> None:
    psql("", db=DB, datei=(D / "014_werte_luecken.sql").resolve(), variablen={"schema": S})


@pytest.fixture(autouse=True)
def datenbank():
    psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")
    psql(f"CREATE DATABASE {DB}", db="postgres")
    psql(GRUND, db=DB)
    einspielen()
    yield
    psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")


def mess(eid: str, minuten: list[int], wert: float | None = 1.0) -> None:
    werte = "NULL" if wert is None else str(wert)
    q(f"INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT {B} + m * INTERVAL '1 minute', "
      f"(SELECT id FROM entitaet WHERE entity_id = '{eid}'), {werte} FROM unnest(ARRAY{minuten}::int[]) m")


def liefern(von_min: int, bis_min: int) -> None:
    """Lieferprotokoll mit Lebenszeichen (ab 0.1.35): jede Minute eine Zeile ohne Datensätze,
    von = Ende der vorigen – so schreibt es die Integration."""
    q(f"INSERT INTO lieferung (von, bis, zeilen_soll, zeilen_ist, summe_ist) "
      f"SELECT {B} + m * INTERVAL '1 minute', {B} + (m + 1) * INTERVAL '1 minute', 0, 0, 0 "
      f"FROM generate_series({von_min}, {bis_min} - 1) m")


def datenlieferung(minute: int) -> None:
    """Lieferung mit Datensätzen (von = bis = Zeit der Zeile), wie bei jeder Zustandsänderung."""
    q(f"INSERT INTO lieferung (von, bis, zeilen_soll, zeilen_ist) "
      f"VALUES ({B} + INTERVAL '{minute} minutes', {B} + INTERVAL '{minute} minutes', 1, 1)")


def werte(args: str) -> list[list[str]]:
    return q(f"SELECT extract(epoch FROM zeit - {B})::int / 60, wert, status FROM werte({args}) ORDER BY zeit")


# ----------------------------------------------------------------- Stufen

def test_unveraendert_traegt_letzten_wert() -> None:
    mess("sensor.m", [10, 20], 5.0)          # Stunde 0
    mess("sensor.m", [190], 7.0)             # Stunde 3
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert r == [["0", "5", "wert"], ["60", "5", "unveraendert"], ["120", "5", "unveraendert"],
                 ["180", "7", "wert"]]


def test_ausfall_aus_fehler_entitaet() -> None:
    mess("sensor.m", [10], 5.0)
    q(f"INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES "
      f"({B} + INTERVAL '50 minutes', (SELECT id FROM entitaet WHERE entity_id = 'sensor.m#f1g'), 2), "
      f"({B} + INTERVAL '185 minutes', (SELECT id FROM entitaet WHERE entity_id = 'sensor.m#f1g'), 0)")
    mess("sensor.m", [185], 6.0)
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in r] == ["wert", "ausfall", "ausfall", "wert"]
    assert r[1][1] == "" and r[2][1] == ""


def test_ausfall_ueber_alias_wie_ueber_kanonischen_namen() -> None:
    """0.1.39 (Prüfrunde 7): Über einen Alias kam "unveraendert" statt "ausfall"."""
    mess("sensor.m", [10], 5.0)
    q(f"INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES "
      f"({B} + INTERVAL '50 minutes', (SELECT id FROM entitaet WHERE entity_id = 'sensor.m#f1g'), 2), "
      f"({B} + INTERVAL '185 minutes', (SELECT id FROM entitaet WHERE entity_id = 'sensor.m#f1g'), 0)")
    mess("sensor.m", [185], 6.0)
    q("INSERT INTO entitaet_alias (alias, entitaet_id) "
      "SELECT 'sensor.m_alt', id FROM entitaet WHERE entity_id = 'sensor.m'")
    kanonisch = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    alias = werte(f"'sensor.m_alt', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in alias] == ["wert", "ausfall", "ausfall", "wert"]
    assert alias == kanonisch


def test_ausfall_aus_markierung() -> None:
    mess("sensor.m", [10], 5.0)
    mess("sensor.m", [40], None)             # Ausfall-Markierung in Stunde 0
    mess("sensor.m", [130], 6.0)
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '3 hours', '60'")
    assert [z[2] for z in r] == ["wert", "ausfall", "wert"]


def test_keine_daten_aus_lieferprotokoll() -> None:
    mess("sensor.m", [10], 5.0)
    mess("sensor.m", [190], 7.0)
    liefern(0, 115)                          # HA bis ca. 2 h, dann weg bis 3 h
    liefern(180, 240)
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in r] == ["wert", "unveraendert", "keine_daten", "wert"]
    assert r[2][1] == ""


def test_raster_nur_ausfall_dann_unbekannt() -> None:
    mess("sensor.m", [70], None)             # Stunde 1 nur Ausfall, vorher nie ein Wert
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '3 hours', '60'")
    # vorher nichts bekannt; danach kein gültiger Wert mehr: der Ausfall läuft weiter
    assert [z[2] for z in r] == ["keine_daten", "ausfall", "ausfall"]


def test_zaehler_letzter_wert_und_15_min() -> None:
    mess("sensor.z", [1], 100.0)
    mess("sensor.z", [14], 101.0)
    mess("sensor.z", [50], 103.0)
    r = werte(f"'sensor.z', {B}, {B} + INTERVAL '1 hour', '15'")
    assert r == [["0", "101", "wert"], ["15", "101", "unveraendert"], ["30", "101", "unveraendert"],
                 ["45", "103", "wert"]]


def test_nur_raster_ab_von_und_nicht_in_zukunft() -> None:
    mess("sensor.m", [0], 1.0)
    r = q(f"SELECT count(*) FROM werte('sensor.m', {B} + INTERVAL '10 minutes', now() + INTERVAL '2 days', '60')")
    stunden = q(f"SELECT floor(extract(epoch FROM now() - ({B} + INTERVAL '1 hour')) / 3600)::int + 1")[0][0]
    assert r == [[stunden]]


def test_tagesraster_berliner_zeit_ueber_zeitumstellung() -> None:
    # 24.–27.10.2026: Ende der Sommerzeit am 25.10. (Tag mit 25 Stunden)
    q("INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT g, (SELECT id FROM entitaet WHERE entity_id = 'sensor.m'), 1 "
      "FROM generate_series('2026-10-24 00:00+02'::timestamptz, '2026-10-26 23:00+01', INTERVAL '1 hour') g")
    # Sitzung in UTC: die Funktion muss selbst in Berliner Tagen rechnen
    r = q("SELECT zeit::text, status FROM werte('sensor.m', "
          "'2026-10-24 00:00+02', '2026-10-27 00:00+01', 'tag') ORDER BY zeit")
    assert r == [["2026-10-23 22:00:00+00", "wert"], ["2026-10-24 22:00:00+00", "wert"],
                 ["2026-10-25 23:00:00+00", "wert"]]


def test_ruhezeit_ohne_lebenszeichen_ist_unveraendert() -> None:
    """Befund 0.1.34: eine Messung, eine Lieferung, dann 4 h keine Änderung. Vorher
    wert, keine_daten, keine_daten, keine_daten – ohne Lebenszeichen gibt es keinen Beleg
    für eine Lücke, der letzte Wert gilt weiter."""
    mess("sensor.m", [5], 5.0)
    datenlieferung(5)
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert r == [["0", "5", "wert"], ["60", "5", "unveraendert"], ["120", "5", "unveraendert"],
                 ["180", "5", "unveraendert"]]
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', 'roh'")
    assert r == [["5", "5", "wert"]]                     # kein Abriss im Graphen


def test_ruhezeit_mit_lebenszeichen_ist_unveraendert() -> None:
    mess("sensor.m", [5], 5.0)
    datenlieferung(5)
    liefern(0, 240)
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in r] == ["wert", "unveraendert", "unveraendert", "unveraendert"]


def test_offene_luecke_nur_mit_lebenszeichen() -> None:
    mess("sensor.m", [5], 5.0)
    datenlieferung(5)
    datenlieferung(65)                                  # alte Integration: nur Daten, dann nichts
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in r] == ["wert", "unveraendert", "unveraendert", "unveraendert"]
    liefern(0, 65)                                      # neue Integration: Lebenszeichen bis 1:05
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in r] == ["wert", "unveraendert", "keine_daten", "keine_daten"]


def test_ausfall_vor_dem_zeitraum_begonnen() -> None:
    """0.1.35: _luecken() liest nur den Zustand vor p_von und die Ereignisse im Zeitraum."""
    mess("sensor.m", list(range(-600, -100, 10)), 5.0)  # viele alte Rohzeilen
    q(f"INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES "
      f"({B} - INTERVAL '90 minutes', (SELECT id FROM entitaet WHERE entity_id = 'sensor.m#f1g'), 3), "
      f"({B} + INTERVAL '150 minutes', (SELECT id FROM entitaet WHERE entity_id = 'sensor.m#f1g'), 0)")
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '4 hours', '60'")
    assert [z[2] for z in r] == ["ausfall", "ausfall", "ausfall", "unveraendert"]


def test_lieferung_24h_ohne_lebenszeichen() -> None:
    q("INSERT INTO lieferung (zeilen_soll, zeilen_ist) VALUES (3, 3), (1, 1)")
    q("INSERT INTO lieferung (von, bis, zeilen_soll, zeilen_ist, summe_ist) "
      "SELECT now(), now(), 0, 0, 0 FROM generate_series(1, 50)")
    assert q("SELECT lieferungen, zeilen, abweichungen FROM lieferung_24h") == [["2", "4", "0"]]


# ----------------------------------------------------------------- Rohdaten

def test_roh_luecken_als_null_zeile() -> None:
    mess("sensor.m", [10, 20], 5.0)
    mess("sensor.m", [30], None)
    mess("sensor.m", [40], 6.0)
    liefern(0, 45)
    liefern(120, 180)                        # Lücke ab 45 min (Ende des letzten Lebenszeichens)
    r = werte(f"'sensor.m', {B}, {B} + INTERVAL '3 hours', 'roh'")
    assert [z[2] for z in r] == ["wert", "wert", "ausfall", "wert", "keine_daten"]
    assert r[4][0] == "45" and r[4][1] == ""


# ----------------------------------------------------------------- max_punkte

def test_max_punkte_waehlt_feinste_passende_stufe() -> None:
    mess("sensor.m", list(range(0, 2880, 5)), 1.0)        # 2 Tage, alle 5 min = 576 Rohzeilen
    def schritt(maxp: int) -> int:
        r = q(f"SELECT extract(epoch FROM zeit) FROM werte('sensor.m', {B}, {B} + INTERVAL '2 days', NULL, {maxp}) "
              "ORDER BY zeit LIMIT 2")
        return int(float(r[1][0]) - float(r[0][0]))
    assert schritt(1000) == 300           # roh (576 Zeilen passen)
    assert schritt(200) == 900            # 15 min: 192 Raster
    assert schritt(60) == 3600            # 60 min: 48 Raster
    assert schritt(10) == 86400           # Tag (auch wenn mehr als 10)
    r = q(f"SELECT count(*) FROM werte('sensor.m', {B}, {B} + INTERVAL '2 days', NULL, 200)")
    assert int(r[0][0]) <= 200


def test_max_punkte_zaehlt_lueckenzeilen_mit() -> None:
    """0.1.36: Rohpfad gibt zusätzlich je Lücke eine Zeile aus – die zählt bei max_punkte mit."""
    mess("sensor.m", [10, 20], 5.0)
    mess("sensor.m", [30], None)
    mess("sensor.m", [40], 6.0)
    liefern(0, 45)
    liefern(120, 180)                        # eine Lücke ab 45 min -> Rohpfad liefert 5 Zeilen
    def n(maxp: int) -> int:
        return int(q(f"SELECT count(*) FROM werte('sensor.m', {B}, {B} + INTERVAL '3 hours', NULL, {maxp})")[0][0])
    assert n(5) == 5                         # roh passt genau
    assert n(4) <= 4                         # vorher: roh mit 5 Zeilen (4 Messungen <= 4)


def test_leere_schema_version_bricht_ab() -> None:
    """0.1.36: max(version) einer leeren Tabelle ist NULL – das galt vorher nicht als 'zu alt'."""
    q("DELETE FROM schema_version")
    r = psql("", db=DB, datei=(D / "014_werte_luecken.sql").resolve(), variablen={"schema": S}, check=False)
    assert r.returncode != 0 and "013 ist nicht eingespielt" in r.stderr


def test_alte_aufrufe_und_fehler() -> None:
    mess("sensor.m", [10], 5.0)
    assert q(f"SELECT count(*) FROM werte('sensor.m', {B}, {B} + INTERVAL '1 hour')")[0][0] == "1"
    assert q(f"SELECT status FROM werte('sensor.m', {B}, {B} + INTERVAL '2 hours', '60') LIMIT 1") == [["wert"]]
    assert q(f"SELECT count(*) FROM werte('sensor.gibt_es_nicht', {B}, {B} + INTERVAL '1 hour')") == [["0"]]
    r = psql(f"SET search_path TO {S}, public; SELECT * FROM werte('sensor.m', now() - interval '1 day', now(), 'woche')",
             db=DB, check=False)
    assert r.returncode != 0 and "Unbekannte Stufe" in r.stderr
    r = psql(f"SET search_path TO {S}, public; SELECT * FROM werte('sensor.m', now() - interval '1 day', now(), NULL, 0)",
             db=DB, check=False)
    assert r.returncode != 0 and "max_punkte" in r.stderr


def test_erneut_einspielen_und_rechte() -> None:
    einspielen()
    assert q("SELECT max(version) FROM schema_version") == [["14"]]
    assert q("SELECT count(*) FROM pg_proc WHERE proname = 'werte' "
             f"AND pronamespace = '{S}'::regnamespace") == [["1"]]
    r = psql(f"SET ROLE {S}_reader; SELECT count(*) FROM {S}.werte('sensor.m', now() - interval '1 hour', now())",
             db=DB, check=False)
    assert r.returncode == 0, r.stderr
    r = psql(f"SET ROLE {S}_reader; SELECT * FROM {S}._luecken(1, 'sensor.m', now() - interval '1 hour', now())",
             db=DB, check=False)
    assert r.returncode != 0 and "permission denied" in r.stderr
