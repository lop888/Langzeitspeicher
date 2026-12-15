"""SQL 013 gegen echtes PostgreSQL (ohne TimescaleDB: messung ist hier eine normale Tabelle).

Prüft: Vorgaben für neue Fehler-Entitäten (roh behalten, Art letzter, fest),
ausfaelle() (Inseln, Doppelmeldungen, Grenze messung/roh_behalten, Zeitraum),
ausfall_rangliste(), Rechte und erneutes Einspielen.

    LZS_PG_SKRIPT=sql/013_fehler_entitaeten.sql python3 -m pytest tests/test_fehler_013_pg.py
"""

from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

from pg_schranke import lokal_moeglich

SKRIPT = pathlib.Path(os.environ.get("LZS_PG_SKRIPT", "sql/013_fehler_entitaeten.sql")).resolve()

# 0.1.36: nur mit ausdrücklicher Freigabe (LZS_PG_LOKAL=1) – vorher liefen diese Tests ohne
# LZS_PG_HOST einfach los und legten/löschten Datenbanken am lokalen Cluster (siehe pg_schranke)
pytestmark = pytest.mark.skipif(not lokal_moeglich(),
                                reason="LZS_PG_LOKAL=1 nicht gesetzt oder runuser/psql fehlen (Wegwerf-Cluster nötig)")
DB = "lzs_test_013"
S = "lzs_probe"


def psql(sql: str, db: str = DB, als: str = "postgres", check: bool = True, datei: pathlib.Path | None = None,
         variablen: dict | None = None) -> subprocess.CompletedProcess:
    cmd = ["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", db]
    for k, v in (variablen or {}).items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(["runuser", "-u", als, "--", *cmd], capture_output=True, text=True,
                       env={**os.environ, "PGTZ": "Europe/Berlin"})
    if check and r.returncode != 0:
        raise AssertionError(r.stderr)
    return r


def werte(sql: str) -> list[list[str]]:
    out = psql(f"SET search_path TO {S}, public; " + sql).stdout.strip()
    return [z.split("|") for z in out.splitlines() if z]


GRUND = f"""
CREATE SCHEMA {S};
SET search_path TO {S}, public;
CREATE TABLE schema_version (version int PRIMARY KEY, skript text NOT NULL,
    eingespielt timestamptz NOT NULL DEFAULT now(), erstellt date);
INSERT INTO schema_version (version, skript) SELECT g, 'x' FROM generate_series(1, 12) g;
CREATE TABLE entitaet (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, entity_id text NOT NULL UNIQUE,
    einheit text, art text NOT NULL DEFAULT 'mittel' CHECK (art IN ('mittel', 'letzter')),
    art_fest boolean NOT NULL DEFAULT false, langzeit boolean NOT NULL DEFAULT true,
    angelegt timestamptz NOT NULL DEFAULT now(), roh_behalten boolean NOT NULL DEFAULT false);
CREATE TABLE messung (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, wert_num double precision,
    wert_text text, attribut_id int);
CREATE TABLE roh_behalten (zeit timestamptz NOT NULL, entitaet_id int NOT NULL, wert_num double precision,
    wert_text text, attribut_id int);
CREATE TABLE einstellung (name text PRIMARY KEY, wert text);
-- wie 001: Anlegen über eine SECURITY-DEFINER-Funktion (der Writer darf nicht direkt einfügen)
CREATE FUNCTION register_entitaet(p_entity text, p_einheit text, p_art text)
RETURNS TABLE (e_id int, e_art text) LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE v_id int;
BEGIN
    INSERT INTO entitaet (entity_id, einheit, art) VALUES (p_entity, p_einheit, coalesce(p_art, 'mittel'))
    ON CONFLICT (entity_id) DO NOTHING;
    SELECT e.id INTO v_id FROM entitaet e WHERE e.entity_id = p_entity;
    RETURN QUERY SELECT e.id, e.art FROM entitaet e WHERE e.id = v_id;
END $$;
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{S}_reader') THEN CREATE ROLE {S}_reader LOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{S}_writer') THEN CREATE ROLE {S}_writer LOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fremd') THEN CREATE ROLE fremd LOGIN; END IF;
END $$;
GRANT USAGE ON SCHEMA {S} TO {S}_reader, {S}_writer, fremd;
GRANT EXECUTE ON FUNCTION register_entitaet(text, text, text) TO {S}_writer;
"""


def einspielen() -> subprocess.CompletedProcess:
    return psql("", datei=SKRIPT, variablen={"schema": S})


@pytest.fixture(autouse=True)
def datenbank():
    psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")
    psql(f"CREATE DATABASE {DB}", db="postgres")
    psql(GRUND)
    einspielen()
    yield
    psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")


def anlegen(name: str) -> int:
    return int(werte(f"SELECT e_id FROM register_entitaet('{name}', NULL, 'letzter')")[0][0])


def zeilen(tabelle: str, nr: int, liste: list[tuple[str, float]]) -> None:
    v = ", ".join(f"({z if z.startswith('now()') else repr(z)}, {nr}, {c})" for z, c in liste)
    psql(f"INSERT INTO {S}.{tabelle} (zeit, entitaet_id, wert_num) VALUES {v}")


T = "2026-12-01 10:00:{:02d}+00"


# ------------------------------------------------------------------ Vorgaben

def test_neue_fehler_entitaet_roh_behalten_letzter_fest() -> None:
    anlegen("sensor.a#f1g")
    anlegen("sensor.a")
    anlegen("sensor.a_error")   # echte Entität mit ähnlichem Namen: unberührt
    assert werte("SELECT entity_id, roh_behalten, art, art_fest FROM entitaet ORDER BY id") == [
        ["sensor.a#f1g", "t", "letzter", "t"],
        ["sensor.a", "f", "letzter", "f"],
        ["sensor.a_error", "f", "letzter", "f"],
    ]


def test_writer_legt_an_ueber_register() -> None:
    r = psql(f"SELECT {S}.register_entitaet('sensor.w#f1g', NULL, 'mittel')", als="postgres")
    assert r.returncode == 0
    assert werte("SELECT roh_behalten, art FROM entitaet WHERE entity_id = 'sensor.w#f1g'") == [["t", "letzter"]]


def test_erneutes_einspielen_und_vorhandene_nachziehen() -> None:
    psql(f"ALTER TABLE {S}.entitaet DISABLE TRIGGER fehler_entitaet_vorgaben")
    anlegen("sensor.alt#f1g")
    psql(f"ALTER TABLE {S}.entitaet ENABLE TRIGGER fehler_entitaet_vorgaben")
    assert werte("SELECT roh_behalten FROM entitaet WHERE entity_id = 'sensor.alt#f1g'") == [["f"]]
    einspielen()
    assert werte("SELECT roh_behalten, art, art_fest FROM entitaet WHERE entity_id = 'sensor.alt#f1g'") == [
        ["t", "letzter", "t"]]
    assert werte("SELECT version, skript, erstellt FROM schema_version WHERE version = 13") == [
        ["13", "013_fehler_entitaeten.sql", "2026-12-06"]]


def test_ohne_011_abbruch() -> None:
    psql(f"DELETE FROM {S}.schema_version WHERE version >= 11")
    psql(f"DROP FUNCTION {S}.ausfaelle(timestamptz, timestamptz) CASCADE")
    r = psql("", datei=SKRIPT, variablen={"schema": S}, check=False)
    assert r.returncode != 0 and "011 ist nicht eingespielt" in r.stderr
    assert werte("SELECT count(*) FROM pg_proc WHERE proname = 'ausfaelle'") == [["0"]]


# ------------------------------------------------------------------ Ausfälle

def test_inseln_und_doppelmeldungen() -> None:
    nr = anlegen("sensor.a#f1g")
    # 2, 2 (doppelt nach Neustart), 1 (Wechsel), 0 (zurück), 0 (doppelt), 3, offen
    zeilen("messung", nr, [(T.format(1), 2), (T.format(5), 2), (T.format(9), 1), (T.format(20), 0),
                           (T.format(25), 0), (T.format(30), 3)])
    a = werte("SELECT entity_id, beginn, ende, dauer, zustand, meldungen "
              "FROM ausfaelle('2026-12-01', '2026-12-02')")
    assert a == [
        ["sensor.a", "2026-12-01 11:00:01+01", "2026-12-01 11:00:20+01", "00:00:19", "unavailable", "3"],
        ["sensor.a", "2026-12-01 11:00:30+01", "", a[1][3], "ungültig", "1"],
    ]


def test_erster_eintrag_ohne_vorherige_null() -> None:
    nr = anlegen("sensor.b#f1g")
    zeilen("messung", nr, [(T.format(1), 1), (T.format(2), 0)])
    assert werte("SELECT entity_id, zustand, dauer FROM ausfaelle('2026-12-01', '2026-12-02')") == [
        ["sensor.b", "unknown", "00:00:01"]]


def test_grenze_messung_roh_behalten_nicht_doppelt() -> None:
    """Vor der Grenze gelten nur die behaltenen Zeilen (in messung können Kopien liegen)."""
    nr = anlegen("sensor.c#f1g")
    zeilen("roh_behalten", nr, [(T.format(1), 2), (T.format(3), 0)])
    zeilen("messung", nr, [(T.format(1), 2), (T.format(3), 0), (T.format(10), 2), (T.format(12), 0)])
    psql(f"INSERT INTO {S}.einstellung VALUES ('roh_behalten_bis', '{T.format(5)}')")
    assert werte("SELECT beginn, ende, meldungen FROM ausfaelle('2026-12-01', '2026-12-02')") == [
        ["2026-12-01 11:00:01+01", "2026-12-01 11:00:03+01", "1"],
        ["2026-12-01 11:00:10+01", "2026-12-01 11:00:12+01", "1"],
    ]
    # Ausfall über die Grenze hinweg: beginnt in roh_behalten, endet in messung
    nr2 = anlegen("sensor.d#f1g")
    zeilen("roh_behalten", nr2, [(T.format(2), 2)])
    zeilen("messung", nr2, [(T.format(2), 2), (T.format(8), 0)])
    assert werte("SELECT beginn, ende FROM ausfaelle('2026-12-01', '2026-12-02') WHERE entity_id = 'sensor.d'") == [
        ["2026-12-01 11:00:02+01", "2026-12-01 11:00:08+01"]]


def test_zeitraum_ueberlappung() -> None:
    nr = anlegen("sensor.e#f1g")
    zeilen("messung", nr, [("2026-11-01 10:00+00", 2), ("2026-11-01 11:00+00", 0),
                           ("2026-11-29 23:00+00", 2), ("2026-12-01 01:00+00", 0)])
    # nur der zweite reicht in den Dezember
    assert len(werte("SELECT 1 FROM ausfaelle('2026-12-01 00:00+00', '2026-12-31')")) == 1
    assert len(werte("SELECT 1 FROM ausfaelle('2026-10-01', '2026-11-15')")) == 1
    assert len(werte("SELECT 1 FROM ausfaelle('2026-11-02', '2026-11-29')")) == 0


def test_sensor_selbst_und_fremde_werte_zaehlen_nicht() -> None:
    nr = anlegen("sensor.f")
    zeilen("messung", nr, [(T.format(1), 2), (T.format(2), 0)])
    assert werte("SELECT * FROM ausfaelle('2026-12-01', '2026-12-02')") == []


def test_rangliste() -> None:
    a = anlegen("sensor.oft#f1g")
    b = anlegen("sensor.lang#f1g")
    c = anlegen("sensor.jetzt#f1g")
    zeilen("messung", a, [("now() - interval '3 days'", 2), ("now() - interval '3 days' + interval '1 minute'", 0),
                          ("now() - interval '2 days'", 1), ("now() - interval '2 days' + interval '1 minute'", 0),
                          ("now() - interval '40 days'", 2), ("now() - interval '40 days' + interval '1 minute'", 0)])
    zeilen("messung", b, [("now() - interval '5 days'", 2), ("now() - interval '4 days'", 0)])
    zeilen("messung", c, [("now() - interval '1 hour'", 2)])
    rand = anlegen("sensor.rand#f1g")   # begann vor dem Zeitraum: nur der Teil darin zählt
    zeilen("messung", rand, [("now() - interval '31 days'", 2), ("now() - interval '29 days'", 0)])
    r = werte("SELECT entity_id, anzahl, gesamt, laengster, laeuft FROM ausfall_rangliste(30)")
    rand_zeile = next(z for z in r if z[0] == "sensor.rand")
    # Einfügen und Abfrage haben verschiedene now(): Rest knapp unter 1 Tag statt 2 Tage
    assert rand_zeile[1] == "1" and rand_zeile[3] == "2 days"
    assert rand_zeile[2] == "1 day" or rand_zeile[2].startswith("23:59:")
    r = [z for z in r if z[0] != "sensor.rand"]
    assert [z[0] for z in r] == ["sensor.oft", "sensor.lang", "sensor.jetzt"]
    assert r[0][1:3] == ["2", "00:02:00"]            # der vor 40 Tagen zählt nicht
    assert r[1][1:4] == ["1", "1 day", "1 day"]
    assert r[2][4] == "t" and r[2][1] == "1"


def test_rechte() -> None:
    for rolle in (f"{S}_reader", f"{S}_writer"):
        r = psql(f"SET ROLE {rolle}; SELECT * FROM {S}.ausfall_rangliste(30); SELECT * FROM {S}.ausfaelle()",
                 check=False)
        assert r.returncode == 0, r.stderr
    r = psql(f"SET ROLE fremd; SELECT * FROM {S}.ausfaelle()", check=False)
    assert r.returncode != 0 and "permission denied" in r.stderr


def test_leere_schema_version_bricht_ab() -> None:
    """0.1.36: max(version) einer leeren Tabelle ist NULL – das galt vorher nicht als 'zu alt'."""
    psql(f"DELETE FROM {S}.schema_version")
    r = psql("", datei=SKRIPT, variablen={"schema": S}, check=False)
    assert r.returncode != 0 and "011 ist nicht eingespielt" in r.stderr
