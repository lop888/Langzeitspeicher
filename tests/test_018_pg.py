"""0.1.50: SQL 018 (Ausfall-Markierungen festhalten, Tag von start_neu, zwei Werte in derselben
Mikrosekunde) gegen PostgreSQL mit TimescaleDB.

Wegwerf-Datenbank lzs_test_018 mit vier Schemas:
  lzs18         001–018 frisch – der Stand, wie er sein soll
  lzs18alt      001–018, danach 005–017 noch einmal – das bringt die Fassungen von vor 018 zurück
  lzs18wieder   wie lzs18alt, danach 018 noch einmal – so stellt man den Stand wieder her
  lzs18laufalt  wie lzs18alt, für den Ablauf mit dem echten Aufräumen ohne die Änderungen aus 018
  lzs18spaeter  zuerst nur 001–017; 018 kommt erst, wenn schon Daten da sind (wie auf einem laufenden Server)
  lzs18v50      001–018, darüber die drei Funktionen im Stand 0.1.50 (tests/018_fassungen_0150.sql) – Gegenprobe
  lzs18v50b     wie lzs18v50, danach 018 noch einmal – der Weg von 0.1.50 auf 0.1.51 auf einem bestehenden Server

Geprüft wird: die Integration arbeitet mit Schema-Version 18; 997 kennt die sechs Fassungen aus 018 und
meldet die alten als abweichend; der Selbsttest 993 besteht mit 018 und schlägt ohne 018 an jeder der
fünf Stellen fehl; 018 lässt sich erneut einspielen, ohne festgehaltene Ausfälle zu verlieren; und das
echte lzs_aufraeumen hält Ausfall-Markierungen fest, bevor es Rohdaten löscht – auch solche von vor dem
Einspielen von 018, solange ihre Rohdaten noch da sind; mit den alten Fassungen sind sie danach vergessen. Die Stellen selbst sind in sql/018_markierungen.sql beschrieben; gefunden hat
sie tests_extern/zufall (simulierte Wochen mit gestellter Uhr).

0.1.51: drei Korrekturen in 018 aus einer Gegenprüfung (verspäteter gültiger Wert vor einem festgehaltenen
Ausfall-Ende; doppelte Ausfallzeile bei „Rohdaten behalten“; gültiger Wert und Markierung in derselben
Mikrosekunde). 993 prüft sie als Tests 65–67; mit dem Stand 0.1.50 schlagen genau diese drei fehl, und ein
erneutes Einspielen von 018 stellt den Stand her (Schema-Version bleibt 18).

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_018_pg.py
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess

import pytest

from custom_components.lzs.const import SCHEMA_VERSION_MAX
from custom_components.lzs.db import Datenbank, Verbindungsdaten

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB = "lzs_test_018"
PW = "pw_018_test"
SCHEMAS = ("lzs18", "lzs18alt", "lzs18wieder", "lzs18laufalt", "lzs18v50", "lzs18v50b")
ROLLEN = tuple(f"{s}_{r}" for s in (*SCHEMAS, "lzs18spaeter") for r in ("writer", "reader"))
SKRIPTE = sorted(f.name for f in SQL.glob("0*.sql"))
VOR_018 = [f for f in SKRIPTE if "005" <= f[:3] <= "017"]
FUENF = {"lzs_aufraeumen", "_lzs_pruefen_und_grenze", "_zeitmittel_rechnen", "_luecken", "werte"}
SECHS = FUENF | {"_marken_festschreiben"}
# 0.1.51: die drei Funktionen, die gegenüber 0.1.50 korrigiert sind, und ihr Stand von 0.1.50 (nur für Tests)
DREI = {"_marken_festschreiben", "_luecken", "werte"}
STAND_0150 = pathlib.Path(__file__).resolve().parent / "018_fassungen_0150.sql"
OK_993 = ["60", "61", "62", "63", "64", "65", "66", "67"]

pytestmark = [
    pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


def _psql(sql: str | None = None, db: str = DB, datei: pathlib.Path | None = None, pruefen: bool = True,
          **var) -> subprocess.CompletedProcess:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t",
           "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if pruefen and r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2000:]}")
    return r


def _einspielen(schema: str, skripte: list[str]) -> None:
    for f in skripte:
        _psql(datei=SQL / f, schema=schema, writer_pw=PW, reader_pw=PW + "r")


def _fassungen(schema: str) -> dict[str, str]:
    return dict(z.split("|") for z in _psql(
        f"SELECT proname || '|' || md5(prosrc) FROM pg_proc WHERE pronamespace = '{schema}'::regnamespace"
    ).stdout.strip().splitlines())


def _liste_997() -> dict[str, tuple[str, str]]:
    text = (SQL / "997_abgleich_skripte.sql").read_text(encoding="utf-8")
    return {n: (m, s) for n, m, s in
            re.findall(r"\('([a-z_0-9]+)',\s*'([0-9a-f]{32})',\s*'(0[0-9]{2}_[a-z_]+\.sql)'\)", text)}


@pytest.fixture(scope="module")
def datenbank():
    try:
        da = _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres").stdout.strip() == "1"
    except Exception:  # noqa: BLE001
        da = False
    if not da:
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ROLLEN:
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb")
    assert SKRIPTE[-1] == "018_markierungen.sql" and len(SKRIPTE) == 18, SKRIPTE
    assert len(VOR_018) == 13 and VOR_018[-1] == "017_korrekturen.sql", VOR_018
    for s in SCHEMAS:
        _einspielen(s, SKRIPTE)
    for s in ("lzs18alt", "lzs18wieder", "lzs18laufalt"):
        _einspielen(s, VOR_018)
    _einspielen("lzs18wieder", ["018_markierungen.sql"])
    _einspielen("lzs18spaeter", SKRIPTE[:-1])
    for s in ("lzs18v50", "lzs18v50b"):
        _psql(datei=STAND_0150, schema=s)
    # Die Jobs laufen in diesen Tests nur von Hand
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    yield
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ROLLEN:
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")


async def test_integration_arbeitet_mit_schema_18(datenbank) -> None:
    assert SCHEMA_VERSION_MAX == 18
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, "lzs18_writer", PW, "lzs18"), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()
        assert d.version == 18 and d.mit_import
        reg = await d.entitaeten_registrieren([("sensor.s18", "W", "mittel")])
        assert reg["sensor.s18"][0] > 0
    finally:
        await d.schliessen()
    assert _psql("SELECT skript || ' ' || erstellt FROM lzs18.schema_version WHERE version = 18").stdout.strip() == \
        "018_markierungen.sql 2026-12-19"
    # Reader und Writer lesen über werte() – die Tabelle ausfall_marke selbst bekommen sie nicht
    for rolle in ("lzs18_reader", "lzs18_writer"):
        assert int(_psql(f"SET ROLE {rolle}; SELECT count(*) FROM lzs18.werte('sensor.s18', now() - interval '3 hours', now(), '60')"
                         ).stdout.strip()) >= 3
        assert _psql(f"SET ROLE {rolle}; SELECT count(*) FROM lzs18.ausfall_marke", pruefen=False).returncode != 0
        assert _psql(f"SET ROLE {rolle}; SELECT lzs18._marken_festschreiben(now())", pruefen=False).returncode != 0


def test_997_alle_skripte_mit_018(datenbank) -> None:
    """997 kennt für jede Funktion aus 001–018 genau die zuletzt eingespielte Fassung (beide Listen)."""
    text = (SQL / "997_abgleich_skripte.sql").read_text(encoding="utf-8")
    liste = _liste_997()
    liste2 = dict(re.findall(r"\('([a-z_0-9]+)','([0-9a-f]{32})'\)", text))
    ist = _fassungen("lzs18")
    assert {n for n, (_m, s) in liste.items() if s.startswith("018_")} == SECHS
    assert not {n for n, (_m, s) in liste.items() if s.startswith("017_")}, "die drei aus 017 kommen jetzt aus 018"
    falsch = {n: (m, ist.get(n)) for n, (m, _s) in liste.items() if ist.get(n) != m}
    assert not falsch, falsch
    # ausfaelle steht in 997 mit seiner letzten Fassung aus dem Board-Skript 842 (hier nicht eingespielt)
    assert set(ist) - set(liste) == {"ausfaelle"}, f"Funktion nicht in 997: {set(ist) - set(liste)}"
    assert {n: liste2.get(n) for n in liste} == {n: m for n, (m, _s) in liste.items()}, "Zusammenfassung in 997 weicht von der Liste ab"
    # ... und nach „ältere Skripte erneut, dann 018 erneut“ ist es derselbe Stand
    assert _fassungen("lzs18wieder") == ist


def test_993_besteht_nach_erneutem_einspielen(datenbank) -> None:
    """Im Schema, in dem zwischendurch die alten Fassungen lagen und 018 danach erneut eingespielt wurde."""
    r = _psql(datei=SQL / "993_selbsttest_018.sql", schema="lzs18wieder")
    assert "SELBSTTEST 018 BESTANDEN" in r.stdout
    assert [n for n in OK_993 if f"OK {n}:" in r.stderr] == OK_993, r.stderr[-800:]


def test_018_erneut_einspielen_behaelt_festgehaltene_ausfaelle(datenbank) -> None:
    vorher = _psql("SELECT count(*), count(ende) FROM lzs18wieder.ausfall_marke").stdout.strip()
    # aus 993: ein geschlossener und ein inzwischen geschlossener Ausfall (Test 60), dazu drei aus 65–67
    assert vorher == "5|5", vorher
    _einspielen("lzs18wieder", ["018_markierungen.sql"])
    assert _psql("SELECT count(*), count(ende) FROM lzs18wieder.ausfall_marke").stdout.strip() == vorher
    assert _psql("SELECT count(*) FROM lzs18wieder.schema_version WHERE version = 18").stdout.strip() == "1"
    assert _psql("SELECT count(*) FROM timescaledb_information.jobs WHERE proc_schema = 'lzs18wieder' "
                 "AND proc_name = 'lzs_aufraeumen'").stdout.strip() == "1"


def test_ohne_018_meldet_997_die_fuenf_und_993_scheitert_an_jeder_stelle(datenbank, tmp_path) -> None:
    """Die Gegenprobe im Schema mit den Fassungen von vor 018 (005–017 erneut eingespielt): 997 meldet genau
    die fünf Funktionen; 993 – als Warnungen gelesen – scheitert an jeder der fünf Prüfungen.
    Danach 018 noch einmal: alles stimmt wieder."""
    liste = _liste_997()
    ist = _fassungen("lzs18alt")
    assert {n for n, (m, _s) in liste.items() if ist.get(n) != m} == FUENF
    aus = _psql(datei=SQL / "997_abgleich_skripte.sql", schema="lzs18alt").stdout
    for n in FUENF:
        assert re.search(rf"^{n}\|018_markierungen\.sql\|abweichend\|", aus, re.M), aus[:600]

    original = (SQL / "993_selbsttest_018.sql").read_text(encoding="utf-8")
    assert original.count("RAISE EXCEPTION '6") >= 12
    warn = tmp_path / "993_warn.sql"
    warn.write_text(original.replace("RAISE EXCEPTION '6", "RAISE WARNING '6"), encoding="utf-8")
    r = _psql(datei=warn, schema="lzs18alt")
    gemeldet = re.findall(r"(?:WARNING|WARNUNG):\s+(6\d):", r.stderr)
    assert sorted(set(gemeldet)) == OK_993, r.stderr[-2500:]
    # 60–64 wie in 0.1.50; dazu (0.1.51) 67, 65 und 66: _luecken und werte von vor 018 kennen weder die Regel
    # „gültiger Wert vor Markierung“ noch die festgehaltenen Ausfälle
    assert gemeldet == ["60", "60", "60", "61", "62", "63", "63", "64", "64", "67", "65", "66"], r.stderr[-2500:]

    _einspielen("lzs18alt", ["018_markierungen.sql"])
    ist = _fassungen("lzs18alt")
    assert not {n for n, (m, _s) in liste.items() if ist.get(n) != m}


def test_0151_stand_0150_scheitert_an_65_bis_67(datenbank, tmp_path) -> None:
    """Gegenprobe zu 0.1.51: Mit den drei Funktionen im Stand 0.1.50 meldet 997 genau diese drei als abweichend, und
    993 – als Warnungen gelesen – scheitert an den Tests 65, 66 und 67, an keinem der älteren."""
    liste = _liste_997()
    ist = _fassungen("lzs18v50")
    assert {n for n, (m, _s) in liste.items() if ist.get(n) != m} == DREI
    assert "0.1.51" not in STAND_0150.read_text(encoding="utf-8").split("ON_ERROR_STOP", 1)[1]
    aus = _psql(datei=SQL / "997_abgleich_skripte.sql", schema="lzs18v50").stdout
    for n in DREI:
        assert re.search(rf"^{n}\|018_markierungen\.sql\|abweichend\|", aus, re.M), aus[:600]

    warn = tmp_path / "993_warn.sql"
    warn.write_text((SQL / "993_selbsttest_018.sql").read_text(encoding="utf-8").replace("RAISE EXCEPTION '6", "RAISE WARNING '6"),
                    encoding="utf-8")
    r = _psql(datei=warn, schema="lzs18v50")
    assert [n for n in OK_993[:5] if f"OK {n}:" in r.stderr] == OK_993[:5], r.stderr[-1500:]
    gemeldet = re.findall(r"(?:WARNING|WARNUNG):\s+(6\d):", r.stderr)
    # 67: Ausfall trotz gültigem Wert zur selben Zeit; 65: Ende bleibt stehen (zweimal: Tabelle und Anzeige);
    # 66: Markierung doppelt (zweimal: Rohansicht und Zählung für max_punkte)
    assert gemeldet == ["67", "65", "65", "66", "66"], r.stderr[-2500:]


def test_0151_018_erneut_stellt_den_stand_her(datenbank) -> None:
    """Der Weg von 0.1.50 auf 0.1.51 auf einem bestehenden Server: 018 erneut einspielen. Die Ausgabe meldet den
    Stand der drei Funktionen, die Schema-Version bleibt 18, alle Fassungen sind die des frischen Schemas, und
    993 besteht mit allen acht Tests."""
    def stand(schema: str) -> str:
        return _psql(f"SELECT count(*) FROM pg_proc WHERE pronamespace = '{schema}'::regnamespace "
                     f"AND proname IN ('_marken_festschreiben', '_luecken', 'werte') AND prosrc LIKE '%0.1.51%'").stdout.strip()

    assert stand("lzs18v50b") == "0" and stand("lzs18") == "3"
    eingespielt = _psql("SELECT eingespielt FROM lzs18v50b.schema_version WHERE version = 18").stdout.strip()
    r = _psql(datei=SQL / "018_markierungen.sql", schema="lzs18v50b", writer_pw=PW, reader_pw=PW + "r")
    assert r.stdout.strip().splitlines()[-1] == "3 von 3 Funktionen auf dem Stand 0.1.51", r.stdout[-400:]
    assert stand("lzs18v50b") == "3"
    assert _psql("SELECT max(version) || ' ' || count(*) FROM lzs18v50b.schema_version").stdout.strip() == "18 18"
    assert _psql("SELECT eingespielt FROM lzs18v50b.schema_version WHERE version = 18").stdout.strip() == eingespielt
    assert _fassungen("lzs18v50b") == _fassungen("lzs18")
    r = _psql(datei=SQL / "993_selbsttest_018.sql", schema="lzs18v50b")
    assert "SELBSTTEST 018 BESTANDEN" in r.stdout
    assert [n for n in OK_993 if f"OK {n}:" in r.stderr] == OK_993, r.stderr[-800:]
    # auch das frische Schema meldet seinen Stand, wenn 018 noch einmal läuft
    r = _psql(datei=SQL / "018_markierungen.sql", schema="lzs18", writer_pw=PW, reader_pw=PW + "r")
    assert r.stdout.strip().splitlines()[-1] == "3 von 3 Funktionen auf dem Stand 0.1.51", r.stdout[-400:]


ABLAUF = r"""
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET timezone TO 'UTC';
-- A = vor 12 Tagen, 06:00 UTC. Gelöscht wird alles vor "vor 10 Tagen, 00:00 UTC".
-- Die Markierung liegt jeweils in derselben Stunde wie ein gültiger Wert – genau dann war der Ausfall
-- nach dem Löschen der Rohdaten vergessen (eine Markierung allein in ihrer Stunde bleibt in der Stufe sichtbar).
--   _m  500 um A, 480 um A+2:05, Markierung um A+2:10, noch eine um A+5:00, Rückkehr mit 100 um A+26:20
--       (alles im gelöschten Teil)
--   _o  7 um A, Markierung um A+0:30, kommt erst nach dem Aufräumen zurück
--   _n  Nachbar, alle 6 Stunden ein Wert bis vor 3 Stunden
-- start_neu liegt in einem frisch eingespielten Schema bei "jetzt"; Rohdaten gibt es nur danach.
-- Für diesen Ablauf wird es von Hand 20 Tage zurückgesetzt (nur im Wegwerf-Schema).
UPDATE einstellung SET wert = (date_trunc('day', now(), 'UTC') - INTERVAL '20 days')::text WHERE name = 'start_neu';
DO $$
DECLARE
    v_a timestamptz := date_trunc('day', now(), 'UTC') - INTERVAL '12 days' + INTERVAL '6 hours';
    e_m int; e_o int; e_n int;
BEGIN
    SELECT e_id INTO e_m FROM register_entitaet('sensor.lauf18_m', 'W', 'mittel');
    SELECT e_id INTO e_o FROM register_entitaet('sensor.lauf18_o', 'W', 'mittel');
    SELECT e_id INTO e_n FROM register_entitaet('sensor.lauf18_n', 'W', 'mittel');
    INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES
        (v_a, e_m, 500), (v_a + INTERVAL '2 hours 5 minutes', e_m, 480),
        (v_a + INTERVAL '2 hours 10 minutes', e_m, NULL), (v_a + INTERVAL '5 hours', e_m, NULL),
        (v_a + INTERVAL '26 hours 20 minutes', e_m, 100),
        (v_a, e_o, 7), (v_a + INTERVAL '30 minutes', e_o, NULL);
    INSERT INTO messung (zeit, entitaet_id, wert_num)
    SELECT g, e_n, 20 FROM generate_series(v_a, now() - INTERVAL '3 hours', INTERVAL '6 hours') g;
END $$;
SELECT (date_trunc('day', now(), 'UTC') - INTERVAL '14 days') AS von,
       (date_trunc('hour', now()) - INTERVAL '1 hour') AS bis \gset
CALL refresh_continuous_aggregate('stufe_15', :'von'::timestamptz, :'bis'::timestamptz);
CALL refresh_continuous_aggregate('stufe_60', :'von'::timestamptz, :'bis'::timestamptz);
CALL refresh_continuous_aggregate('stufe_tag', :'von'::timestamptz, :'bis'::timestamptz);
"""

RUECKKEHR = r"""
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
SET timezone TO 'UTC';
-- _o kommt zurück: 8 um (volle Stunde vor 2 Stunden) + 12 Minuten
INSERT INTO messung (zeit, entitaet_id, wert_num)
VALUES (date_trunc('hour', now()) - INTERVAL '2 hours' + INTERVAL '12 minutes', entitaet_nummer('sensor.lauf18_o'), 8);
SELECT (date_trunc('hour', now()) - INTERVAL '2 hours') AS h \gset
CALL refresh_continuous_aggregate('stufe_15', :'h'::timestamptz, :'h'::timestamptz + INTERVAL '1 hour');
CALL refresh_continuous_aggregate('stufe_60', :'h'::timestamptz, :'h'::timestamptz + INTERVAL '1 hour');
SELECT _zeitmittel_rechnen('60', :'h'::timestamptz, :'h'::timestamptz + INTERVAL '1 hour');
"""


def _ablauf(schema: str, tmp_path: pathlib.Path, vor_dem_aufraeumen=None) -> dict:
    """Daten von vor 12 Tagen, verdichten, Zeitmittel, das echte lzs_aufraeumen, danach die Rückkehr."""
    a = tmp_path / f"ablauf_{schema}.sql"
    a.write_text(ABLAUF, encoding="utf-8")
    _psql(datei=a, schema=schema)

    def q(sql: str) -> str:
        return _psql(f"SET search_path TO {schema}, public; SET timezone TO 'UTC'; {sql}").stdout.strip()

    for _ in range(40):
        vor = q("SELECT string_agg(name || '=' || wert, ',' ORDER BY name) FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag')")
        _psql(f"CALL {schema}.lzs_zeitmittel(0, NULL)")
        if vor == q("SELECT string_agg(name || '=' || wert, ',' ORDER BY name) FROM einstellung WHERE name IN ('zm_15', 'zm_60', 'zm_tag')"):
            break
    else:
        raise AssertionError("lzs_zeitmittel kommt nicht zur Ruhe")
    A = "(date_trunc('day', now(), 'UTC') - INTERVAL '12 days' + INTERVAL '6 hours')"
    G = "(date_trunc('day', now(), 'UTC') - INTERVAL '10 days')"
    if vor_dem_aufraeumen:
        vor_dem_aufraeumen()
    erg = {"roh_vorher": q(f"SELECT count(*) FROM messung WHERE zeit < {G}")}
    r = _psql(f"CALL {schema}.lzs_aufraeumen(0, NULL)")
    erg["meldungen"] = r.stderr
    erg["geloescht_bis_ok"] = q(f"SELECT (SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis') = {G}")
    erg["roh_nachher"] = q(f"SELECT count(*) FROM messung WHERE zeit < {G}")
    erg["marken"] = q(
        "SELECT coalesce(string_agg(e.entity_id || ' ' || (extract(epoch FROM a.beginn - " + A + ") / 60)::int || ' ' || "
        "coalesce((extract(epoch FROM a.ende - " + A + ") / 60)::int::text, 'offen'), ',' ORDER BY e.entity_id, a.beginn), '') "
        "FROM ausfall_marke a JOIN entitaet e ON e.id = a.entitaet_id")
    # Stundenwerte von A bis A+28h: erste Stunde, die Stunden ganz im Ausfall (A+3h … A+25h), Stunde der Rückkehr
    erg["m"] = q(f"SELECT string_agg(status, ',' ORDER BY zeit) FROM werte('sensor.lauf18_m', {A}, {A} + INTERVAL '28 hours', '60')").split(",")
    erg["o"] = q(f"SELECT string_agg(DISTINCT status, ',') FROM werte('sensor.lauf18_o', {A} + INTERVAL '4 hours', {A} + INTERVAL '40 hours', '60')")
    erg["o_tag"] = q(f"SELECT string_agg(DISTINCT status, ',') FROM werte('sensor.lauf18_o', {A} + INTERVAL '2 days', {A} + INTERVAL '6 days', 'tag')")
    b = tmp_path / f"rueckkehr_{schema}.sql"
    b.write_text(RUECKKEHR, encoding="utf-8")
    _psql(datei=b, schema=schema)
    erg["rueckkehr"] = q("SELECT dauer || ' ' || round((integral / dauer)::numeric, 2) FROM zeitmittel_60 "
                         "WHERE entitaet_id = entitaet_nummer('sensor.lauf18_o') AND zeit = date_trunc('hour', now()) - INTERVAL '2 hours'")
    return erg


def test_echtes_aufraeumen_haelt_markierungen_fest(datenbank, tmp_path) -> None:
    """Der ganze Weg mit dem echten Job: Nach dem Löschen der Rohdaten bleibt der Ausfall ein Ausfall, und
    die Stunde der Rückkehr zählt den Wert von vor dem Ausfall nicht mit. Mit den Fassungen von vor 018 ist
    der Ausfall nach dem Löschen vergessen (Gegenprobe)."""
    neu = _ablauf("lzs18", tmp_path)
    assert neu["roh_vorher"] == "14" and neu["roh_nachher"] == "0" and neu["geloescht_bis_ok"] == "t", neu
    assert "WARN" not in neu["meldungen"], neu["meldungen"]
    # Minuten seit A: Markierung 2:10 bis Rückkehr 26:20; der zweite Sensor ist noch nicht zurück
    assert neu["marken"] == "sensor.lauf18_m 130 1580,sensor.lauf18_o 30 offen", neu["marken"]
    assert neu["m"][:3] == ["wert", "unveraendert", "wert"] and neu["m"][26:] == ["wert", "unveraendert"], neu["m"]
    assert neu["m"][3:26] == ["ausfall"] * 23, neu["m"]
    assert neu["o"] == "ausfall" and neu["o_tag"] == "ausfall", neu
    assert neu["rueckkehr"] == "2880 8.00", neu["rueckkehr"]      # 48 Minuten mit 8, davor Ausfall

    alt = _ablauf("lzs18laufalt", tmp_path)
    assert alt["roh_vorher"] == "14" and alt["roh_nachher"] == "0" and alt["geloescht_bis_ok"] == "t", alt
    assert alt["marken"] == "", alt["marken"]
    # bis zur zweiten Markierung (allein in ihrer Stunde) gilt der alte Wert als unverändert weiter
    assert alt["m"][:5] == ["wert", "unveraendert", "wert", "unveraendert", "unveraendert"], alt["m"]
    assert alt["o"] == "unveraendert" and alt["o_tag"] == "unveraendert", alt
    assert alt["rueckkehr"] == "3600 7.80", alt["rueckkehr"]      # 12 Minuten lang zählt die alte 7 mit


def test_018_auf_einem_schema_mit_daten(datenbank, tmp_path) -> None:
    """Wie auf einem laufenden Server: Die Daten (samt Markierungen) sind schon da, verdichtet und im Zeitmittel
    gerechnet, als 018 eingespielt wird. Das nächste Aufräumen hält die Ausfälle fest – das Ergebnis ist dasselbe
    wie im frisch eingespielten Schema."""
    assert _psql("SELECT max(version) FROM lzs18spaeter.schema_version").stdout.strip() == "17"

    def nachruesten() -> None:
        _einspielen("lzs18spaeter", ["018_markierungen.sql"])
        assert _psql("SELECT max(version) FROM lzs18spaeter.schema_version").stdout.strip() == "18"
        assert _psql("SELECT count(*) FROM lzs18spaeter.ausfall_marke").stdout.strip() == "0"

    spaeter = _ablauf("lzs18spaeter", tmp_path, vor_dem_aufraeumen=nachruesten)
    assert spaeter["roh_vorher"] == "14" and spaeter["roh_nachher"] == "0" and spaeter["geloescht_bis_ok"] == "t", spaeter
    assert "WARN" not in spaeter["meldungen"], spaeter["meldungen"]
    assert spaeter["marken"] == "sensor.lauf18_m 130 1580,sensor.lauf18_o 30 offen", spaeter["marken"]
    assert spaeter["m"][:3] == ["wert", "unveraendert", "wert"] and spaeter["m"][3:26] == ["ausfall"] * 23, spaeter["m"]
    assert spaeter["m"][26:] == ["wert", "unveraendert"], spaeter["m"]
    assert spaeter["o"] == "ausfall" and spaeter["o_tag"] == "ausfall", spaeter
    assert spaeter["rueckkehr"] == "2880 8.00", spaeter["rueckkehr"]
    assert _fassungen("lzs18spaeter") == _fassungen("lzs18")
