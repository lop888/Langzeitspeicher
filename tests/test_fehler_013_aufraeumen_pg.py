"""013 zusammen mit dem echten lzs_aufraeumen aus 010/011: Fehler-Entitäten überleben das
Löschen der Rohdaten, ausfaelle() sieht danach weiter jeden Ausfall (auch 20 Sekunden).

Aufbau wie test_roh_behalten_pg (Stufen/Timescale ersetzt), dazu 011 und 013.
"""

from __future__ import annotations

from datetime import timedelta
import subprocess

import pytest

from test_db_pg import HOST, PORT, SQL
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401
from test_roh_behalten_pg import SCHEMA, _anlegen, _einspielen, _grenze

import asyncpg


def _skript(name: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q",
         "-v", f"schema={SCHEMA}", "-f", str(SQL / name)],
        text=True, capture_output=True, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"},
    )


@pytest.fixture
async def con():
    _anlegen()
    assert _einspielen().returncode == 0
    c = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                              server_settings={"search_path": f"{SCHEMA}, public", "timezone": "UTC"})
    # wie in 001: art_fest gibt es auf dem Server
    await c.execute("ALTER TABLE entitaet ADD COLUMN art_fest boolean NOT NULL DEFAULT false")
    for name in ("011_kuerzen_utc.sql", "013_fehler_entitaeten.sql"):
        r = _skript(name)
        assert r.returncode == 0, r.stderr
    yield c
    await c.close()


async def test_ausfaelle_ueberleben_das_loeschen(con) -> None:
    await con.execute("INSERT INTO entitaet (id, entity_id, art) VALUES (9, 'sensor.p#f1g', 'mittel')")
    assert tuple(await con.fetchrow("SELECT roh_behalten, art, art_fest FROM entitaet WHERE id = 9")) == (
        True, "letzter", True)
    jetzt = await con.fetchval("SELECT now()")
    alt = jetzt - timedelta(days=12)
    neu = jetzt - timedelta(days=2)
    zeilen = [(alt, 9, 2.0), (alt + timedelta(seconds=20), 9, 0.0),          # 20 s, vor 12 Tagen
              (neu, 9, 1.0), (neu + timedelta(minutes=5), 9, 0.0),             # 5 min, vor 2 Tagen
              (alt, 3, 1.0), (neu, 3, 2.0)]                                    # normaler Sensor
    await con.executemany("INSERT INTO messung VALUES ($1, $2, $3, NULL, NULL)", zeilen)
    g = await _grenze(con, 10)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    # Rohdaten vor der Grenze sind gelöscht ...
    assert await con.fetchval("SELECT count(*) FROM messung WHERE zeit < $1", g) == 0
    # ... die Fehler-Entität ist behalten, der normale Sensor nicht
    assert await con.fetchval("SELECT count(*) FROM roh_behalten WHERE entitaet_id = 9") == 2
    assert await con.fetchval("SELECT count(*) FROM roh_behalten WHERE entitaet_id = 3") == 0
    a = await con.fetch("SELECT entity_id, dauer, zustand FROM ausfaelle(now() - interval '30 days', now())")
    assert [tuple(r) for r in a] == [("sensor.p", timedelta(seconds=20), "unavailable"),
                                     ("sensor.p", timedelta(minutes=5), "unknown")]
    r = await con.fetchrow("SELECT anzahl, gesamt, laeuft FROM ausfall_rangliste(30)")
    assert tuple(r) == (2, timedelta(minutes=5, seconds=20), False)
    # werte() roh zeigt den alten Ausfall weiter (Stufe "roh" über roh_behalten)
    w = await con.fetch("SELECT wert FROM werte('sensor.p#f1g', $1, $2, 'roh')",
                        alt - timedelta(seconds=1), alt + timedelta(minutes=1))
    assert [r["wert"] for r in w] == [2.0, 0.0]
