"""0.1.57: Import ins Archiv und der packende Job lzs_archiv_tag sperren sich nicht mehr gegenseitig.

Seit 0.1.55b packt der Job Blöcke neu, in die nach dem Komprimieren geschrieben wurde (öffnen, packen).
Trifft ein Import genau dieses Öffnen, hielt er den Block schon in einer schwachen Sperre (vom Prüfen
„Stunde schon da?“) und wollte für das Einfügen eine stärkere – während der Job seine Sperre auf
„ausschließlich“ anheben wollte. PostgreSQL bricht dann einen von beiden ab (deadlock detected):
entweder den Lauf des Jobs (Job-Fehler am Board, eine Stunde später neuer Versuch) oder das Paket des
Imports (Wiederholung nach 30 s). Daten gingen dabei nicht verloren.

Jetzt nimmt archiv_importieren die Sperre von Anfang an in der Stärke, die das Einfügen braucht
(LOCK TABLE archiv_stunde IN ROW EXCLUSIVE MODE): Der Import wartet, bis der Block gepackt ist.

Der Test stellt die Lage fest nach, ohne auf Zufall zu warten: Verbindung J hält den Block wie der Job
beim Öffnen (EXCLUSIVE), Verbindung S ruft archiv_importieren, dann hebt J die Sperre an
(ACCESS EXCLUSIVE) – wie decompress_chunk. Gegenprobe: mit dem 016 aus 0.1.56 bricht einer von beiden ab.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_016_sperren_pg.py
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import os
import pathlib

import asyncpg
import pytest

import test_016_pg as t16
from test_016_pg import _psql as _p16, pytestmark  # noqa: F401

DB = "lzs_test_016s"
S = "lzss"
SQL016 = pathlib.Path(os.environ.get("LZS_016_DATEI", t16.SQL / "016_import.sql"))
JOB = f"""CALL {S}.lzs_archiv_tag(0, '{{"schema": "{S}"}}')"""


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


@pytest.fixture(scope="module")
def datenbank():
    if not t16._timescale_da():
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    _p16(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in (f"{S}_writer", f"{S}_reader"):
        _p16(f"DROP ROLE IF EXISTS {r}", db="postgres")
    _p16(f"CREATE DATABASE {DB}", db="postgres")
    _p16("CREATE EXTENSION IF NOT EXISTS timescaledb", db=DB)
    for f in t16.SKRIPTE_015:
        _p16(datei=t16.SQL / f"{f}.sql", db=DB, schema=S, writer_pw=t16.PW, reader_pw=t16.PW + "r")
    _p16(datei=SQL016, db=DB, schema=S, writer_pw=t16.PW, reader_pw=t16.PW + "r")
    _p16("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000", db=DB)
    yield
    _p16(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in (f"{S}_writer", f"{S}_reader"):
        _p16(f"DROP ROLE IF EXISTS {r}", db="postgres")


async def _verbinden(rolle: str | None = None) -> asyncpg.Connection:
    c = await asyncpg.connect(host=t16.HOST, port=t16.PORT, user="postgres", database=DB,
                              server_settings={"search_path": f"{S},public"})
    if rolle:
        await c.execute(f"SET ROLE {rolle}")
    return c


async def _importieren(c: asyncpg.Connection, eid: int, stunden: list, wert: float) -> int:
    return await c.fetchval(
        "SELECT archiv_importieren($1::int[], $2::timestamptz[], $3::float8[], $4::bigint[], $5::float8[], $6::text[], 'test')",
        [eid] * len(stunden), stunden, [wert] * len(stunden), [1] * len(stunden), [wert] * len(stunden), [None] * len(stunden))


async def _wartet_auf_sperre(adm: asyncpg.Connection, pid: int, sekunden: float = 5.0) -> bool:
    for _ in range(int(sekunden / 0.02)):
        if await adm.fetchval("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = $1", pid):
            return True
        await asyncio.sleep(0.02)
    return False


async def test_import_und_packen_sperren_sich_nicht(datenbank) -> None:
    adm, j, s = await _verbinden(), await _verbinden(), await _verbinden(f"{S}_writer")
    try:
        eid = (await adm.fetchrow("SELECT * FROM register_entitaet('sensor.sperre', 'W', 'mittel')"))["e_id"]
        sn = await adm.fetchval("SELECT start_neu()")
        alt = [sn - timedelta(hours=k) for k in range(30, 60)]
        assert await _importieren(s, eid, alt, 1.0) == 30
        for _ in range(4):                      # nachrechnen, dann packen
            await adm.execute(JOB)
        block = await adm.fetchval(
            """SELECT format('%I.%I', chunk_schema, chunk_name) FROM timescaledb_information.chunks
               WHERE hypertable_schema = $1 AND hypertable_name = 'archiv_stunde' AND is_compressed
               ORDER BY range_end DESC LIMIT 1""", S)
        assert block, "kein komprimierter Block von archiv_stunde"

        neu = [sn - timedelta(hours=k) for k in range(2, 30)]     # derselbe Block, noch nicht vorhandene Stunden
        tr = j.transaction()
        await tr.start()
        await j.execute(f"LOCK TABLE {block} IN EXCLUSIVE MODE")           # der Job beginnt, den Block zu öffnen
        s_pid = await s.fetchval("SELECT pg_backend_pid()")
        auftrag = asyncio.create_task(_importieren(s, eid, neu, 2.0))
        assert await _wartet_auf_sperre(adm, s_pid), "der Import hätte hinter dem Job warten müssen"
        try:
            # … und hebt seine Sperre an (wie decompress_chunk). Darf weder hängen noch einen von beiden abbrechen.
            await asyncio.wait_for(j.execute(f"LOCK TABLE {block} IN ACCESS EXCLUSIVE MODE"), 15)
        except asyncpg.DeadlockDetectedError as err:
            await tr.rollback()
            await asyncio.wait_for(auftrag, 15)
            pytest.fail(f"Der Job wurde abgebrochen (Deadlock mit dem Import): {str(err).splitlines()[0]}")
        except TimeoutError:
            pytest.fail("Der Job bekommt seine Sperre nicht (hängt hinter dem Import)")
        assert not auftrag.done(), "der Import wartet, solange der Job den Block hält"
        await tr.commit()
        try:
            n = await asyncio.wait_for(auftrag, 15)
        except asyncpg.DeadlockDetectedError as err:
            pytest.fail(f"Der Import wurde abgebrochen (Deadlock mit dem Job): {str(err).splitlines()[0]}")
        assert n == len(neu)
        assert await adm.fetchval("SELECT count(*) FROM archiv_stunde WHERE entitaet_id = $1", eid) == 58
    finally:
        for c in (adm, j, s):
            await c.close(timeout=5)


async def test_job_packt_waehrend_importe_laufen(datenbank) -> None:
    """Der echte Ablauf, kurz: Importe in einen gepackten Block, der Job läuft dazwischen ohne Pause.
    Kein Aufruf scheitert, am Ende steht jede Stunde da und alles ist komprimiert."""
    adm, s = await _verbinden(), await _verbinden(f"{S}_writer")
    fehler: list[str] = []
    fertig = False

    async def jobs() -> None:
        c = await _verbinden()
        try:
            while not fertig:
                try:
                    await c.execute(JOB)
                except asyncpg.PostgresError as err:
                    fehler.append(f"Job: {type(err).__name__}: {str(err).splitlines()[0]}")
        finally:
            await c.close(timeout=5)

    try:
        eid = (await adm.fetchrow("SELECT * FROM register_entitaet('sensor.sperre2', 'W', 'mittel')"))["e_id"]
        sn = await adm.fetchval("SELECT start_neu()")
        lauf = asyncio.create_task(jobs())
        soll = 0
        for i in range(40):
            stunden = [sn - timedelta(hours=100 + i * 50 + k) for k in range(50)]
            try:
                soll += await _importieren(s, eid, stunden, float(i))
            except asyncpg.PostgresError as err:
                fehler.append(f"Import: {type(err).__name__}: {str(err).splitlines()[0]}")
            # warten, bis nichts mehr nachzurechnen ist: dann packt der Job – das nächste Paket trifft ihn dabei
            for _ in range(400):
                if not await adm.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\\_tag\\_%'"):
                    break
                await asyncio.sleep(0.005)
        fertig = True
        await lauf
        assert fehler == []
        assert soll == 2000
        for _ in range(60):
            await adm.execute(JOB)
            if not await adm.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\\_tag\\_%'"):
                break
        await adm.execute(JOB)
        assert await adm.fetchval("SELECT count(*) FROM archiv_stunde WHERE entitaet_id = $1", eid) == 2000
        assert await adm.fetchval(
            """SELECT count(*) FROM timescaledb_information.chunks
               WHERE hypertable_schema = $1 AND hypertable_name = 'archiv_stunde' AND NOT is_compressed""", S) == 0
    finally:
        fertig = True
        for c in (adm, s):
            await c.close(timeout=5)
