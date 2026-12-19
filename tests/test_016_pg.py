"""0.1.45: SQL 016 (Import ins Archiv) über die Python-Seite (db.py) gegen PostgreSQL mit TimescaleDB.

Spielt 001–016 in eine Wegwerf-Datenbank lzs_test_016 ein und ruft die Import-Funktionen als
Writer auf (Rechte, Array-Typen von asyncpg, Rückfall ohne 016). Den SQL-Teil selbst prüft
996_selbsttest_016.sql (über 980).

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_016_pg.py
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
import pathlib
import subprocess

import asyncpg
import pytest

from custom_components.lzs.db import Datenbank, Lieferung, Verbindungsdaten

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB = "lzs_test_016"
PW = "pw_016_test"

pytestmark = [
    pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]

SKRIPTE_015 = ["001_grundschema", "002_stufen", "003_abfrage", "004_rechte", "005_ausfall", "006_aufraeumen_sicher",
               "007_meldung_sicher", "008_text_und_grenzen", "009_zeitmittel", "010_roh_behalten", "011_kuerzen_utc",
               "012_erstellt", "013_fehler_entitaeten", "014_werte_luecken", "015_luecken_schnell"]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


def _psql(sql: str | None = None, db: str = DB, datei: pathlib.Path | None = None, **var) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t",
           "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2000:]}")
    return r.stdout.strip()


def _timescale_da() -> bool:
    try:
        return _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres") == "1"
    except Exception:  # noqa: BLE001
        return False


def _schema(s: str, mit_016: bool) -> None:
    for f in SKRIPTE_015 + (["016_import"] if mit_016 else []):
        _psql(datei=SQL / f"{f}.sql", schema=s, writer_pw=PW, reader_pw=PW + "r")


@pytest.fixture(scope="module")
def datenbank():
    if not _timescale_da():
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _psql(f"DROP DATABASE IF EXISTS {DB}", db="postgres")
    for r in ("lzs16_writer", "lzs16_reader", "lzs15_writer", "lzs15_reader"):
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb")
    _schema("lzs16", True)
    _schema("lzs15", False)
    yield
    _psql(f"SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE proc_schema IN ('lzs16','lzs15') "
          "OR config->>'schema' IN ('lzs16','lzs15')")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("lzs16_writer", "lzs16_reader", "lzs15_writer", "lzs15_reader"):
        _psql(f"DROP ROLE IF EXISTS {r}", db="postgres")


async def _db(schema: str) -> Datenbank:
    d = Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{schema}_writer", PW, schema), "test")
    await d.verbinden()
    await d.schema_pruefen()
    return d


async def test_import_ueber_den_writer(datenbank) -> None:
    d = await _db("lzs16")
    try:
        assert d.version == 16 and d.mit_import
        start_neu, geloescht = await d.import_grenzen()
        assert start_neu is not None and geloescht is None
        reg = await d.entitaeten_registrieren([("sensor.imp", "W", "mittel")])
        nr = reg["sensor.imp"][0]
        h = (start_neu - timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
        zeilen = [
            (nr, h, 60.0, 3, 30.0, None),
            (nr, h + timedelta(hours=1), None, 0, None, "an"),
            (nr, h + timedelta(minutes=30), 1.0, 1, 1.0, None),            # nicht auf der Stunde: abgelehnt
            (nr, start_neu.replace(minute=0, second=0, microsecond=0), 1.0, 1, 1.0, None),   # nicht vor start_neu
            (nr + 999, h, 1.0, 1, 1.0, None),                               # unbekannte Entität
        ]
        assert await d.archiv_importieren(zeilen, "ha_import") == 2
        assert await d.archiv_importieren(zeilen, "ha_import") == 0       # schon vorhanden: unverändert
        assert await d.import_bestand([nr], h - timedelta(hours=1), h + timedelta(hours=5)) == (0, 2)
        # Rohzeilen: Lieferung, dann roh_zeiten/import_bestand
        t = datetime.now(UTC).replace(microsecond=123456) - timedelta(hours=2)
        await d.liefern(Lieferung(datensaetze=[(t, nr, 5.0, None, None)]))
        assert await d.roh_zeiten([nr], t - timedelta(seconds=1), t + timedelta(seconds=1)) == [(nr, t)]
        assert await d.roh_zeiten([], t, t) == []
        assert await d.roh_entitaeten([nr, nr + 999], t - timedelta(hours=1), t + timedelta(hours=1)) == [nr]
        assert await d.roh_entitaeten([nr], t + timedelta(hours=1), t + timedelta(hours=2)) == []
        roh, _a = await d.import_bestand([nr], t - timedelta(hours=1), t + timedelta(hours=1))
        assert roh == 1
        # Writer darf archiv_stunde nicht direkt beschreiben
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await d.pool.execute("INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl) VALUES (now(), 1, 1, 1)")
        # Tageswerte über den Job (wie stündlich auf dem Server)
        jid = _psql("SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'lzs_archiv_tag' "
                    "AND config->>'schema' = 'lzs16'")
        assert jid
        _psql(f"CALL run_job({jid})")
        n = _psql(f"SELECT count(*) FROM lzs16.archiv_tag WHERE entitaet_id = {nr}")
        assert int(n) >= 1
    finally:
        await d.schliessen()


async def test_ohne_016_rueckfall(datenbank) -> None:
    d = await _db("lzs15")
    try:
        assert d.version == 15 and not d.mit_import
        start_neu, geloescht = await d.import_grenzen()
        assert start_neu is not None and geloescht is None
        reg = await d.entitaeten_registrieren([("sensor.alt", None, "mittel")])
        assert await d.import_bestand([reg["sensor.alt"][0]], start_neu - timedelta(days=1), start_neu) == (0, None)
    finally:
        await d.schliessen()


async def test_016_zweimal_einspielen(datenbank) -> None:
    """016 erneut einspielen: keine Fehler, genau ein Job, Daten bleiben."""
    vorher = _psql("SELECT count(*) FROM lzs16.archiv_stunde")
    _psql(datei=SQL / "016_import.sql", schema="lzs16")
    assert _psql("SELECT count(*) FROM lzs16.archiv_stunde") == vorher
    assert _psql("SELECT count(*) FROM timescaledb_information.jobs WHERE proc_name = 'lzs_archiv_tag' "
                 "AND config->>'schema' = 'lzs16'") == "1"


async def test_997_alle_skripte(datenbank) -> None:
    """997 kennt für jede Funktion aus 001–016 genau die zuletzt eingespielte Fassung (beide Listen).

    0.1.49: Drei Funktionen stehen in 997 mit ihrer Fassung aus 017; in diesem Schema (ohne 017) gilt für
    sie noch die ältere. 0.1.50: Diese drei, lzs_aufraeumen und _lzs_pruefen_und_grenze stehen mit ihrer
    Fassung aus 018 in 997, dazu neu _marken_festschreiben (gibt es hier nicht). Den genauen Abgleich
    mit 018 prüft test_018_pg.py::test_997_alle_skripte_mit_018."""
    import re
    text = (SQL / "997_abgleich_skripte.sql").read_text(encoding="utf-8")
    voll = {n: (m, s) for n, m, s in
            re.findall(r"\('([a-z_0-9]+)',\s*'([0-9a-f]{32})',\s*'(0[0-9]{2}_[a-z_]+\.sql)'\)", text)}
    liste1 = {n: m for n, (m, s) in voll.items()}
    liste2 = dict(re.findall(r"\('([a-z_0-9]+)','([0-9a-f]{32})'\)", text))
    ist = dict(r.split("|") for r in _psql(
        "SELECT proname || '|' || md5(prosrc) FROM pg_proc WHERE pronamespace = 'lzs16'::regnamespace").splitlines())
    assert liste1, "keine Einträge für 0xx-Skripte gefunden"
    spaeter = {n for n, (m, s) in voll.items() if s.startswith(("017_", "018_"))}
    assert spaeter == {"werte", "_luecken", "_zeitmittel_rechnen", "lzs_aufraeumen", "_lzs_pruefen_und_grenze",
                       "_marken_festschreiben"}
    falsch = {n: (m, ist.get(n)) for n, m in liste1.items() if n not in spaeter and ist.get(n) != m}
    assert not falsch, falsch
    assert all(ist.get(n) != liste1[n] for n in spaeter), "ohne 017/018 müssen diese Funktionen abweichen oder fehlen"
    assert "_marken_festschreiben" not in ist
    assert {n: liste2.get(n) for n in liste1} == liste1, "Zusammenfassung in 997 weicht von der Liste ab"


async def test_rohzeilen_in_komprimierte_chunks(datenbank) -> None:
    """Import der Rohzone (bis 8 Tage alt) trifft komprimierte messung-Chunks: alles kommt an."""
    d = await _db("lzs16")
    try:
        reg = await d.entitaeten_registrieren([("sensor.komp", None, "mittel"), ("sensor.komp2", None, "mittel")])
        a, b = reg["sensor.komp"][0], reg["sensor.komp2"][0]
        alt = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(days=4)
        await d.liefern(Lieferung(datensaetze=[(alt + timedelta(minutes=i), a, float(i), None, None) for i in range(100)]))
        _psql("SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('lzs16.messung', "
              "older_than => now() - interval '2 days') c")
        assert _psql(f"SELECT count(*) FROM timescaledb_information.chunks WHERE hypertable_schema = 'lzs16' "
                     f"AND hypertable_name = 'messung' AND is_compressed AND range_start <= '{alt.isoformat()}' "
                     f"AND range_end > '{alt.isoformat()}'") == "1"
        neu = [(alt + timedelta(minutes=i, seconds=30), n, float(i), None, None) for i in range(100) for n in (a, b)]
        assert await d.liefern(Lieferung(datensaetze=neu)) == "ok"
        assert await d.roh_zeiten([a, b], alt, alt + timedelta(hours=3)) and \
            len(await d.roh_zeiten([a, b], alt, alt + timedelta(hours=3))) == 300
    finally:
        await d.schliessen()
