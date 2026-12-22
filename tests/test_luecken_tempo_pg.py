"""0.1.54: _luecken() (SQL 018) – Tempo bei vielen Rohzeilen und gleiches Ergebnis wie vorher.

Anlass (db-server 20.12.2026): werte() brauchte für eine Stunde 46 s. _luecken() suchte den jüngsten
Eintrag der Fehler-Entität über einen Join und las dabei alle Rohzeilen aller Entitäten. Hatte die
Fehler-Entität keinen Eintrag, endete die Suche nie früh.

Nachgestellt: 300 Entitäten, ~2,3 Mio. Rohzeilen über 8 Tage, komprimiert wie am db-server. Die alte
Fassung (Stand 0.1.53) liegt als _luecken_alt daneben – für den Vergleich und als Gegenprobe.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import time

import pytest

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB = "lzs_test_luecken"
S = "lzsl"
PW = "pw_luecken"

pytestmark = pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt")

# Stand 0.1.53 der Funktion (nur für Vergleich und Gegenprobe)
_ALT = pathlib.Path(__file__).resolve().parent / "018_luecken_0153.sql"


def _psql(sql: str | None = None, db: str = DB, datei: pathlib.Path | None = None, **var) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(datei)] if datei else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1200, env={**os.environ, "PGTZ": "UTC"})
    if r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2000:]}")
    return r.stdout.strip()


def q(sql: str) -> str:
    return _psql(f"SET search_path TO {S}, public; {sql}")


def _dauer(sql: str) -> float:
    t = time.perf_counter()
    q(sql)
    return time.perf_counter() - t


@pytest.fixture(scope="module")
def grund():
    if _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres") != "1":
        pytest.skip("TimescaleDB fehlt")
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    _psql("CREATE EXTENSION IF NOT EXISTS timescaledb")
    for f in sorted(x.name for x in SQL.glob("0*.sql")):
        _psql(datei=SQL / f, schema=S, writer_pw=PW, reader_pw=PW + "r")
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    _psql(datei=_ALT, schema=S)
    q(f"""
      SELECT register_entitaet('sensor.e' || i, 'W', 'mittel') FROM generate_series(1, 300) i;
      SELECT register_entitaet('sensor.zaehler', 'kWh', 'letzter');
      SELECT register_entitaet('sensor.zaehler#f1g', NULL, 'letzter');
      SELECT register_entitaet('sensor.wackel', 'W', 'mittel');
      SELECT register_entitaet('sensor.wackel#f1g', NULL, 'letzter');
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.e' || (1 + (extract(epoch FROM t)::bigint % 300))), random() * 1000
      FROM generate_series(now() - interval '8 days', now() - interval '1 minute', interval '300 milliseconds') t;
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.zaehler'), extract(epoch FROM t) / 3600
      FROM generate_series(now() - interval '8 days', now(), interval '20 seconds') t;
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT t, entitaet_nummer('sensor.wackel'), 5 FROM generate_series(now() - interval '8 days', now(), interval '1 minute') t;
      -- sensor.wackel: Ausfälle über die Fehler-Entität (1 = unknown, 0 = wieder gültig)
      INSERT INTO messung (zeit, entitaet_id, wert_num)
      SELECT now() - (k * interval '7 hours') + (j * interval '25 minutes'), entitaet_nummer('sensor.wackel#f1g'), 1 - j
      FROM generate_series(1, 26) k, generate_series(0, 1) j;
      -- und eine Ausfall-Markierung im Sensor selbst
      INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text)
      VALUES (now() - interval '3 hours 10 minutes', entitaet_nummer('sensor.wackel'), NULL, NULL);
      ANALYZE messung;""")
    # komprimieren wie am db-server (alles außer dem jüngsten Tag)
    _psql(f"SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('{S}.messung', older_than => now() - interval '1 day') c")
    yield
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")


def _aufruf(fn: str, eid: str, von: str, bis: str) -> str:
    return (f"SELECT count(*) FROM {fn}(entitaet_nummer('{eid}'), '{eid}', {von}, {bis})")


def test_viele_rohzeilen_eine_stunde_schnell(grund) -> None:
    n = int(q("SELECT count(*) FROM messung"))
    assert n > 2_000_000, n
    q(_aufruf("_luecken", "sensor.zaehler", "now() - interval '1 hour'", "now()"))      # warm
    neu = min(_dauer(_aufruf("_luecken", "sensor.zaehler", "now() - interval '1 hour'", "now()")) for _ in range(3))
    tag = min(_dauer(_aufruf("_luecken", "sensor.zaehler", "now() - interval '1 day'", "now()")) for _ in range(3))
    alt = _dauer(_aufruf("_luecken_alt", "sensor.zaehler", "now() - interval '1 hour'", "now()"))
    print(f"\n_luecken 1 h: neu {neu * 1000:.0f} ms, alt {alt * 1000:.0f} ms; 1 Tag neu {tag * 1000:.0f} ms ({n} Zeilen)")
    # psql-Start zählt mit (~20–40 ms)
    assert neu < 0.5 and tag < 0.5, (neu, tag)
    assert alt > 5 * neu, "die alte Fassung war nicht langsamer – Test zeigt das Problem nicht"


def test_werte_eine_stunde_und_ein_tag_schnell(grund) -> None:
    for spanne in ("1 hour", "1 day"):
        d = min(_dauer(f"SELECT count(*) FROM werte('sensor.zaehler', now() - interval '{spanne}', now(), NULL, 400)")
                for _ in range(2))
        assert d < 1.5, (spanne, d)


@pytest.mark.parametrize("eid", ["sensor.zaehler", "sensor.wackel", "sensor.e7", "sensor.gibt_es_nicht"])
@pytest.mark.parametrize("von,bis", [
    ("now() - interval '1 hour'", "now()"),
    ("now() - interval '1 day'", "now()"),
    ("now() - interval '3 days'", "now() - interval '1 day'"),
    ("now() - interval '30 days'", "now()"),
    ("now() - interval '5 hours'", "now() - interval '2 hours'"),
])
def test_gleiches_ergebnis_wie_vorher(grund, eid, von, bis) -> None:
    def zeilen(fn: str) -> str:
        return q(f"SELECT coalesce(string_agg(coalesce(beginn::text, '-') || '|' || coalesce(ende::text, '-') || '|' || status, "
                 f"',' ORDER BY beginn, ende, status), '') FROM {fn}(entitaet_nummer('{eid}'), '{eid}', {von}, {bis})")
    alt, neu = zeilen("_luecken_alt"), zeilen("_luecken")
    assert alt == neu
    if eid == "sensor.wackel" and "1 day" in von and bis == "now()":
        assert neu.count("ausfall") >= 3, neu     # der Vergleich prüft wirklich Ausfälle


def test_018_meldet_den_stand(grund) -> None:
    aus = _psql(datei=SQL / "018_markierungen.sql", schema=S)
    assert "2 von 2 Funktionen auf dem Stand 0.1.54b" in aus and "3 von 3 Funktionen auf dem Stand 0.1.51" in aus


def test_alte_fassung_ist_wirklich_die_alte() -> None:
    text = _ALT.read_text(encoding="utf-8")
    assert "0.1.54" not in text and re.search(r"FUNCTION _luecken_alt\(", text)
