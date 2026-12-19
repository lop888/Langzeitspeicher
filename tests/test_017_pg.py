"""0.1.49: SQL 017 (Korrekturen aus dem Zufallstest der Server-Funktionen) gegen PostgreSQL mit TimescaleDB.

Spielt 001–017 in eine Wegwerf-Datenbank lzs_test_017 ein, zweimal:
  lzs17     der Stand, wie er sein soll
  lzs17alt  danach 009, 010, 014 und 015 noch einmal – sie bringen die Fassungen von vor 017 zurück

Geprüft wird: die Integration arbeitet mit Schema-Version 17; die drei Funktionen aus 017 unterscheiden
sich von den älteren Fassungen; der Selbsttest 994 besteht mit 017 und schlägt ohne die Korrekturen an
jeder der drei Stellen fehl. Die Stellen selbst sind in sql/017_korrekturen.sql beschrieben; gefunden hat
sie tests_extern/zufall (simulierte Wochen mit gestellter Uhr).

0.1.50: Hier wird weiter nur 001–017 eingespielt. 997 nennt für die drei Funktionen inzwischen die
Fassung aus 018 – der genaue Abgleich aller Funktionen steht deshalb in test_018_pg.py.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_017_pg.py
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
DB = "lzs_test_017"
PW = "pw_017_test"
ROLLEN = ("lzs17_writer", "lzs17_reader", "lzs17alt_writer", "lzs17alt_reader")
SKRIPTE = sorted(f.name for f in SQL.glob("0*.sql") if f.name[:3] <= "017")
DREI = {"werte", "_luecken", "_zeitmittel_rechnen"}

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
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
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
    assert SKRIPTE[-1] == "017_korrekturen.sql" and len(SKRIPTE) == 17, SKRIPTE
    _einspielen("lzs17", SKRIPTE)
    _einspielen("lzs17alt", SKRIPTE)
    _einspielen("lzs17alt", ["009_zeitmittel.sql", "010_roh_behalten.sql", "014_werte_luecken.sql", "015_luecken_schnell.sql"])
    yield
    _psql("SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE proc_schema IN ('lzs17','lzs17alt') "
          "OR config->>'schema' IN ('lzs17','lzs17alt')")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ROLLEN:
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")


async def test_integration_arbeitet_mit_schema_17(datenbank) -> None:
    assert SCHEMA_VERSION_MAX >= 17
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, "lzs17_writer", PW, "lzs17"), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()
        assert d.version == 17 and d.mit_import
        reg = await d.entitaeten_registrieren([("sensor.s17", "W", "mittel")])
        assert reg["sensor.s17"][0] > 0
    finally:
        await d.schliessen()
    assert _psql("SELECT skript || ' ' || erstellt FROM lzs17.schema_version WHERE version = 17").stdout.strip() == \
        "017_korrekturen.sql 2026-12-19"


def test_997_alle_skripte_mit_017(datenbank) -> None:
    """997 kennt für jede Funktion aus 001–017 die zuletzt eingespielte Fassung – bis auf die, die
    seit 0.1.50 aus 018 kommen (darunter die drei aus 017); die weichen in diesem Schema ohne 018 ab."""
    liste = _liste_997()
    ist = _fassungen("lzs17")
    aus_018 = {n for n, (_m, s) in liste.items() if s.startswith("018_")}
    assert DREI < aus_018 and not {n for n, (_m, s) in liste.items() if s.startswith("017_")}
    falsch = {n: (m, ist.get(n)) for n, (m, _s) in liste.items() if n not in aus_018 and ist.get(n) != m}
    assert not falsch, falsch
    assert all(ist.get(n) != liste[n][0] for n in aus_018), "ohne 018 müssen diese Funktionen abweichen oder fehlen"


def test_994_besteht_mit_017(datenbank) -> None:
    r = _psql(datei=SQL / "994_selbsttest_017.sql", schema="lzs17")
    assert "SELBSTTEST 017 BESTANDEN" in r.stdout
    assert [n for n in ("50", "51", "52") if f"OK {n}:" in r.stderr] == ["50", "51", "52"], r.stderr[-800:]


def test_ohne_die_korrekturen_meldet_997_die_drei_und_994_scheitert_an_jeder_stelle(datenbank, tmp_path) -> None:
    """Die Gegenprobe im Schema mit den Fassungen von vor 017 (009/010/014/015 erneut eingespielt):
    genau die drei Funktionen unterscheiden sich vom Stand mit 017; 994 – als Warnungen gelesen –
    scheitert an jeder Prüfung. Danach 017 noch einmal: alles stimmt wieder."""
    mit = _fassungen("lzs17")
    ist = _fassungen("lzs17alt")
    assert set(mit) == set(ist) and {n for n in mit if mit[n] != ist[n]} == DREI

    assert _psql(datei=SQL / "994_selbsttest_017.sql", schema="lzs17alt", pruefen=False).returncode != 0   # bricht bei 50 ab
    warn = tmp_path / "994_warn.sql"
    warn.write_text((SQL / "994_selbsttest_017.sql").read_text(encoding="utf-8").replace("RAISE EXCEPTION '5", "RAISE WARNING '5"),
                    encoding="utf-8")
    r = _psql(datei=warn, schema="lzs17alt")
    assert re.findall(r"(?:WARNING|WARNUNG):\s+(5\d):", r.stderr) == ["50", "50", "51", "52", "52"], r.stderr[-1500:]

    _einspielen("lzs17alt", ["017_korrekturen.sql"])
    assert _fassungen("lzs17alt") == mit
