"""SQL 880 (0.1.54): Notfall-API – Sperre und Abfragen, gegen PostgreSQL mit TimescaleDB.

Läuft nur mit LZS_PG_HOST (Wegwerf-Instanz, siehe pg_schranke.py). Die Rollen melden sich über
TCP an; der Test-Cluster muss dafür "trust" erlauben (wie die anderen *_pg.py-Tests).

    LZS_PG_HOST=127.0.0.1 python3 -m pytest tests/test_880_pg.py
"""

from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

from custom_components.lzs.db import Datenbank, Verbindungsdaten

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB = "lzs_test_notfall"
S = "lzsn"
S2 = "lzsn2"
S3 = "lzsn3"   # ohne 880
NS = S + "_notfall"
API = "lzs_notfall_api"
PW = "pw_notfall_test"

pytestmark = pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt")


def _psql(sql: str | None = None, db: str = DB, als: str = "postgres", datei: pathlib.Path | None = None,
          pruefen: bool = True, **var) -> subprocess.CompletedProcess:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", als, "-d", db, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env={**os.environ, "PGTZ": "UTC"})
    if pruefen and r.returncode != 0:
        raise AssertionError(f"psql ({als}): {r.stderr[-2000:]}")
    return r


def q(sql: str, als: str = "postgres") -> str:
    return _psql(sql, als=als).stdout.strip()


def fehler(sql: str, als: str) -> str:
    r = _psql(sql, als=als, pruefen=False)
    assert r.returncode != 0, f"hätte scheitern müssen: {sql} → {r.stdout}"
    return r.stderr


def _schema(s: str) -> None:
    for f in sorted(x.name for x in SQL.glob("0*.sql")):
        _psql(datei=SQL / f, schema=s, writer_pw=PW, reader_pw=PW + "r")


def _880(s: str = S, **kw) -> subprocess.CompletedProcess:
    return _psql(datei=SQL / "880_notfall_api.sql", schema=s, **kw)


def _rollen_weg() -> None:
    for s in (S, S2, S3):
        for r in ("writer", "reader"):
            _psql(f"DROP ROLE IF EXISTS {s}_{r}", db="postgres")
    _psql(f"DROP ROLE IF EXISTS {API}", db="postgres")


@pytest.fixture(scope="module")
def grund():
    try:
        da = _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'",
                   db="postgres").stdout.strip() == "1"
    except Exception:  # noqa: BLE001
        da = False
    if not da:
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    _rollen_weg()
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb")
    _schema(S)
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    q(f"UPDATE {S}.einstellung SET wert = (now() - INTERVAL '40 days')::text WHERE name = 'start_neu'")
    # Daten: ein Leistungssensor mit vielen Rohwerten (3 Tage, alle 30 s), ein Zähler, eine Fehler-Entität
    q(f"""SET search_path TO {S}, public;
        SELECT register_entitaet('sensor.wp_leistung', 'W', 'mittel');
        SELECT register_entitaet('sensor.wp_energie_gesamt', 'kWh', 'letzter');
        SELECT register_entitaet('sensor.wp_leistung#f1g', NULL, 'letzter');
        SELECT register_entitaet('sensor.kueche_temp', '°C', 'mittel');
        INSERT INTO entitaet_alias (alias, entitaet_id) VALUES ('sensor.wp_leistung_alt', entitaet_nummer('sensor.wp_leistung'));
        INSERT INTO messung (zeit, entitaet_id, wert_num)
        SELECT t, entitaet_nummer('sensor.wp_leistung'), 1000 + extract(epoch FROM t)::bigint % 500
        FROM generate_series(now() - INTERVAL '3 days', now() - INTERVAL '2 hours', INTERVAL '30 seconds') t;
        INSERT INTO letzter_wert (entitaet_id, zeit, wert_num)
        VALUES (entitaet_nummer('sensor.wp_leistung'), now() - INTERVAL '2 hours', 1234.5),
               (entitaet_nummer('sensor.wp_energie_gesamt'), now() - INTERVAL '5 minutes', 8123.25);""")
    _880(S)
    yield
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    _rollen_weg()


def _setzen(frei: bool, s: str = S) -> str:
    return q(f"SELECT {s}_notfall.notfall_sperre_setzen({str(frei).lower()})", als=f"{s}_writer")


# ------------------------------------------------------------------ Sperre

def test_ohne_zeile_gesperrt(grund) -> None:
    q(f"DELETE FROM {NS}.notfall_sperre")
    assert q(f"SELECT frei FROM {NS}.notfall_status()", als=API) == "f"
    for sql in (f"SELECT * FROM {NS}.notfall_suche('leistung')",
                f"SELECT * FROM {NS}.notfall_wert('sensor.wp_leistung')",
                f"SELECT count(*) FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '1 hour', now())"):
        assert "Abfrage gesperrt" in fehler(sql, API)


def test_freigeben_und_wieder_sperren(grund) -> None:
    assert _setzen(True) == "t"
    assert q(f"SELECT frei FROM {NS}.notfall_status()", als=API) == "t"
    assert q(f"SELECT entity_id FROM {NS}.notfall_suche('leistung')", als=API) == "sensor.wp_leistung"
    _setzen(False)
    assert "Abfrage gesperrt" in fehler(f"SELECT * FROM {NS}.notfall_suche('leistung')", API)
    # der Fehlercode ist LZ001 (die API erkennt die Sperre daran)
    r = _psql(f"SELECT * FROM {NS}.notfall_wert('sensor.wp_leistung')", als=API, pruefen=False, VERBOSITY="verbose")
    assert "LZ001" in r.stderr


def test_geaendert_nur_bei_wechsel(grund) -> None:
    _setzen(False)
    q(f"UPDATE {NS}.notfall_sperre SET geaendert = '2026-01-01', quelle = 'alt'")
    _setzen(False)          # HA setzt beim Verbinden denselben Wert noch einmal
    assert q(f"SELECT geaendert::date || ' ' || quelle FROM {NS}.notfall_sperre") == "2026-01-01 alt"
    _setzen(True)
    assert q(f"SELECT geaendert > now() - interval '1 minute' AND quelle = 'Home Assistant' FROM {NS}.notfall_sperre") == "t"
    _setzen(False)


def test_leerer_wert_wird_abgelehnt(grund) -> None:
    assert "darf nicht leer sein" in fehler(f"SELECT {NS}.notfall_sperre_setzen(NULL)", f"{S}_writer")


# ------------------------------------------------------------------ Rechte

def test_api_rolle_kommt_an_nichts_anderes(grund) -> None:
    _setzen(True)
    try:
        # das lzs-Schema selbst ist für die API unsichtbar – auch werte() (für PUBLIC ausführbar) nicht
        assert "permission denied for schema" in fehler(
            f"SELECT count(*) FROM {S}.werte('sensor.wp_leistung', now() - interval '1 hour', now())", API)
        assert "permission denied for schema" in fehler(f"SELECT count(*) FROM {S}.messung", API)
        assert "permission denied" in fehler(f"SELECT * FROM {NS}.notfall_sperre", API)
        assert "permission denied" in fehler(f"SELECT {NS}.notfall_sperre_setzen(true)", API)
        assert "permission denied" in fehler(f"SELECT {NS}._notfall_pruefen()", API)
        # Schreiben geht nirgends (nur lesende Transaktionen)
        assert "read-only" in fehler("CREATE TEMP TABLE t (i int)", API)
        # die Integration darf setzen und lesen, aber nicht abfragen
        assert "permission denied" in fehler(f"SELECT * FROM {NS}.notfall_suche('leistung')", f"{S}_writer")
    finally:
        _setzen(False)


def test_public_kommt_nicht_dran(grund) -> None:
    q("DROP ROLE IF EXISTS lzs_fremd; CREATE ROLE lzs_fremd LOGIN")
    try:
        _setzen(True)
        assert "permission denied" in fehler(f"SELECT * FROM {NS}.notfall_status()", "lzs_fremd")
        assert "permission denied" in fehler(f"SELECT * FROM {NS}.notfall_suche('leistung')", "lzs_fremd")
    finally:
        _setzen(False)
        q("DROP ROLE lzs_fremd")


# ------------------------------------------------------------------ Abfragen

@pytest.fixture
def frei(grund):
    _setzen(True)
    yield
    _setzen(False)


def test_suche(frei) -> None:
    alle = lambda t: q(f"SELECT string_agg(entity_id, ',' ORDER BY entity_id) FROM {NS}.notfall_suche('{t}')", als=API)  # noqa: E731
    assert alle("wp") == ""                                   # unter 3 Zeichen: nichts, ohne Fehler
    assert alle("  wp  ") == ""
    assert alle("wp_") == "sensor.wp_energie_gesamt,sensor.wp_leistung"     # ohne Fehler-Entität (#)
    assert alle("WP LEIST") == "sensor.wp_leistung"           # mehrere Wörter, Groß/klein egal
    assert alle("wp%") == ""                                  # keine Platzhalter
    assert alle("kue temp") == "sensor.kueche_temp"
    einheit = q(f"SELECT einheit FROM {NS}.notfall_suche('wp_leistung')", als=API)
    assert einheit == "W"
    # Reihenfolge: Treffer am Anfang des Namens zuerst
    assert q(f"SELECT entity_id FROM {NS}.notfall_suche('leistung') LIMIT 1", als=API) == "sensor.wp_leistung"
    assert q(f"SELECT count(*) FROM {NS}.notfall_suche('sensor', 1000)", als=API) == "3"


def test_wert(frei) -> None:
    z = q(f"SELECT entity_id || '|' || einheit || '|' || wert FROM {NS}.notfall_wert('sensor.wp_leistung')", als=API)
    assert z == "sensor.wp_leistung|W|1234.5"
    # über den alten Namen (Alias) dieselbe Entität
    assert q(f"SELECT entity_id FROM {NS}.notfall_wert('sensor.wp_leistung_alt')", als=API) == "sensor.wp_leistung"
    assert q(f"SELECT count(*) FROM {NS}.notfall_wert('sensor.gibt_es_nicht')", als=API) == "0"
    # ohne letzten Wert: Zeile mit leerem Wert
    assert q(f"SELECT coalesce(wert::text, 'leer') FROM {NS}.notfall_wert('sensor.kueche_temp')", als=API) == "leer"


def test_verlauf_hoechstens_400_punkte_und_echte_werte(frei) -> None:
    for spanne, mind in (("1 hour", 1), ("1 day", 20), ("3 days", 20), ("30 days", 1), ("20 years", 1)):
        n = int(q(f"SELECT count(*) FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '{spanne}', now())",
                  als=API))
        assert n <= 400, (spanne, n)
    # eine Stunde mit Rohdaten: genau die Rohwerte (120 Stück alle 30 s), so wie werte() sie liefert
    von = "now() - interval '3 hours'"
    bis = "now() - interval '2 hours 30 minutes'"
    ueber_api = q(f"SELECT string_agg(zeit::text || '=' || coalesce(wert::text, '-'), ',' ORDER BY zeit) "
                  f"FROM {NS}.notfall_verlauf('sensor.wp_leistung', {von}, {bis})", als=API)
    direkt = q(f"SELECT string_agg(zeit::text || '=' || coalesce(wert::text, '-'), ',' ORDER BY zeit) "
               f"FROM {S}.werte('sensor.wp_leistung', {von}, {bis}, NULL, 400)")
    assert ueber_api == direkt and ueber_api.count(",") >= 50


def test_verlauf_luecken_bleiben_luecken(frei) -> None:
    # In den letzten 2 Stunden kam nichts mehr: kein Wert wird erfunden
    z = q(f"SELECT count(*) FILTER (WHERE wert IS NOT NULL AND zeit > now() - interval '110 minutes') "
          f"FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '3 hours', now())", als=API)
    unveraendert = q(f"SELECT count(*) FILTER (WHERE status = 'wert' AND zeit > now() - interval '110 minutes') "
                     f"FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '3 hours', now())", als=API)
    assert unveraendert == "0", z


def test_verlauf_ueber_jahre_zusammengefasst_luecken_bleiben(frei) -> None:
    """20 Jahre: werte() liefert über 7000 Tageswerte, die API höchstens 400. Die Tage ohne Daten
    (alles vor den 3 Tagen) bleiben leer, der Block mit den 3 Tagen ist „teilweise“."""
    z = q(f"SELECT count(*) || '|' || count(wert) || '|' || count(*) FILTER (WHERE status = 'teilweise') "
          f"FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '20 years', now())", als=API)
    n, mit_wert, teilweise = (int(x) for x in z.split("|"))
    assert 300 < n <= 400 and 1 <= mit_wert <= 2 and teilweise >= 1, z
    assert q(f"SELECT count(*) = count(DISTINCT zeit) "
             f"FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '20 years', now())", als=API) == "t"


def test_verlauf_nie_in_die_zukunft_und_leere_angaben(frei) -> None:
    assert q(f"SELECT count(*) FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() + interval '1 hour', now() + interval '2 hours')", als=API) == "0"
    assert q(f"SELECT count(*) FROM {NS}.notfall_verlauf('sensor.wp_leistung', NULL, now())", als=API) == "0"
    assert q(f"SELECT coalesce(max(zeit) <= now(), true) FROM {NS}.notfall_verlauf('sensor.wp_leistung', now() - interval '1 hour', now() + interval '1 day')", als=API) == "t"


# ------------------------------------------------------------------ Skript

def test_zweimal_einspielen_aendert_den_stand_nicht(grund) -> None:
    _setzen(True)
    try:
        _880(S)
        assert q(f"SELECT frei FROM {NS}.notfall_status()", als=API) == "t"
        assert q(f"SELECT count(*) FROM {NS}.notfall_sperre") == "1"
    finally:
        _setzen(False)


def test_zweite_quelle_hat_eigene_sperre(grund) -> None:
    """Beta und stabil: jede Integration gibt nur ihre eigene Quelle frei."""
    _schema(S2)
    _880(S2)
    _setzen(True, S)
    try:
        assert q(f"SELECT frei FROM {S2}_notfall.notfall_status()", als=API) == "f"
        assert "Abfrage gesperrt" in fehler(f"SELECT * FROM {S2}_notfall.notfall_suche('leistung')", API)
        # der Writer der einen Quelle kann die andere nicht freigeben
        assert "permission denied" in fehler(f"SELECT {S2}_notfall.notfall_sperre_setzen(true)", f"{S}_writer")
    finally:
        _setzen(False, S)


def test_abbruch_ohne_schema_oder_ohne_014(grund) -> None:
    r = _psql(datei=SQL / "880_notfall_api.sql", schema="gibt_es_nicht", pruefen=False)
    assert r.returncode != 0 and "fehlt – Abbruch" in r.stderr
    assert q("SELECT count(*) FROM pg_namespace WHERE nspname = 'gibt_es_nicht_notfall'") == "0"
    q("CREATE SCHEMA alt_s; CREATE TABLE alt_s.schema_version (version int, skript text); "
      "INSERT INTO alt_s.schema_version VALUES (13, '013')")
    try:
        r = _psql(datei=SQL / "880_notfall_api.sql", schema="alt_s", pruefen=False)
        assert r.returncode != 0 and "014 ist nicht eingespielt" in r.stderr
        assert q("SELECT count(*) FROM pg_namespace WHERE nspname = 'alt_s_notfall'") == "0"
    finally:
        q("DROP SCHEMA alt_s CASCADE")


# ------------------------------------------------------------------ Integration (db.py) gegen echtes 880

@pytest.mark.usefixtures("socket_enabled")
async def test_integration_erkennt_880_und_setzt(grund) -> None:
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{S}_writer", PW, S), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()
        assert d.mit_notfall is True and d.notfall_schema == NS
        assert await d.notfall_setzen(True) is True
        assert q(f"SELECT frei::text || ' ' || quelle FROM {NS}.notfall_status()", als=API) == "true Home Assistant"
        assert await d.notfall_setzen(False) is False
        assert q(f"SELECT frei FROM {NS}.notfall_status()", als=API) == "f"
    finally:
        await d.schliessen()


@pytest.mark.usefixtures("socket_enabled")
async def test_integration_ohne_880(grund) -> None:
    _schema(S3)
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{S3}_writer", PW, S3), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()          # die Schema-Prüfung selbst scheitert nicht
        assert d.mit_notfall is False
        # Writer einer anderen Quelle: Schema da, aber keine Rechte – gilt ebenfalls als fehlend
        d2 = Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{S3}_writer", PW, S), "test")
        await d2.verbinden()
        try:
            try:
                await d2.schema_pruefen()
            except Exception:  # noqa: BLE001 – fremdes Schema: andere Prüfungen dürfen scheitern
                pass
            assert await d2._notfall_vorhanden() is False
        finally:
            await d2.schliessen()
    finally:
        await d.schliessen()
