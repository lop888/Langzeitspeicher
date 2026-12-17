"""0.1.47: Job lzs_archiv_tag (SQL 016) – ein Import, der während des Nachrechnens ankommt, bleibt vorgemerkt.

Vorher las der Job die Merker (archiv_tag_offen_von/bis), rechnete nach und löschte sie danach, wenn ihr
Text unverändert war. Ein Import in denselben Zeitraum ändert den Text aber nicht (least/greatest):
Kamen seine Stunden nach dem Nachrechnen und vor dem Löschen an (oder während das Nachrechnen lief),
waren die Merker weg und die Tageswerte (archiv_tag) blieben für diese Stunden dauerhaft unvollständig.
Wuchs nur das Ende, blieb ein einzelner Merker ohne Beginn liegen, den kein Lauf mehr anfasste.

Nachgestellt mit einer Zeilensperre auf den Merkern: Der Job wartet genau an der Stelle, an der er die
Merker anfasst; in dieser Zeit kommt der Import an.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_016_nachrechnen_pg.py
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import asyncpg
import pytest

from test_016_pg import DB, HOST, PORT, datenbank, pytestmark  # noqa: F401

JOB = """CALL lzs16.lzs_archiv_tag(0, '{"schema": "lzs16"}')"""
IMPORT = ("SELECT lzs16.archiv_importieren($1::int[], $2::timestamptz[], $3::float8[], $4::bigint[], $5::float8[], "
          "$6::text[], 'test')")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


async def _con():
    return await asyncpg.connect(host=HOST, port=PORT, user="postgres", database=DB)


async def _merker(c) -> list:
    return [tuple(r) for r in await c.fetch(
        "SELECT name, wert FROM lzs16.einstellung WHERE name LIKE 'archiv_tag_%' ORDER BY name")]


async def _laeufe(c, n: int = 5) -> None:
    """Weitere Läufe, wie sie stündlich auf dem Server kommen."""
    for _ in range(n):
        await c.execute(JOB)


async def _summen(c, nr: int) -> tuple:
    return (await c.fetchval("SELECT coalesce(sum(anzahl), 0) FROM lzs16.archiv_tag WHERE entitaet_id = $1", nr),
            await c.fetchval("SELECT coalesce(sum(anzahl), 0) FROM lzs16.archiv_stunde WHERE entitaet_id = $1", nr))


async def _wettlauf(name: str, erste: list[int], zweite: int) -> tuple:
    """Import einer weiteren Stunde genau dann, wenn der Job die Merker anfasst.
    erste/zweite: Stunden ab h1. Rückgabe (archiv_tag, archiv_stunde, übrige Merker)."""
    a, b, c = await _con(), await _con(), await _con()
    try:
        await c.execute("DELETE FROM lzs16.einstellung WHERE name LIKE 'archiv_tag_%'")
        nr = await c.fetchval("SELECT e_id FROM lzs16.register_entitaet($1, NULL, 'mittel')", name)
        sn = await c.fetchval("SELECT lzs16.start_neu()")
        h1 = (sn - timedelta(days=40)).replace(hour=8, minute=0, second=0, microsecond=0)
        n = len(erste)
        assert await c.fetchval(IMPORT, [nr] * n, [h1 + timedelta(hours=h) for h in erste], [1.0] * n, [1] * n,
                                [1.0] * n, [None] * n) == n
        # a hält die Merker fest – der Job (b) wartet dort, wo er sie anfasst
        tr = a.transaction()
        await tr.start()
        await a.fetch("SELECT name FROM lzs16.einstellung WHERE name LIKE 'archiv_tag_%' FOR UPDATE")
        pid = await b.fetchval("SELECT pg_backend_pid()")
        job = asyncio.create_task(b.execute(JOB))
        for _ in range(200):
            if await c.fetchval("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = $1", pid):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("Job wartet nicht an den Merkern")
        # jetzt kommt der Import an und wird bestätigt
        assert await a.fetchval(IMPORT, [nr], [h1 + timedelta(hours=zweite)], [1.0], [1], [1.0], [None]) == 1
        await tr.commit()
        await asyncio.wait_for(job, 60)
        await _laeufe(c)
        return (*await _summen(c, nr), await _merker(c))
    finally:
        for x in (a, b, c):
            await x.close()


async def test_import_im_selben_zeitraum_waehrend_des_nachrechnens(datenbank) -> None:  # noqa: F811
    """Stunde mitten im schon vorgemerkten Zeitraum: der Text der Merker ändert sich nicht."""
    tag, stunde, merker = await _wettlauf("sensor.wettlauf_gleich", [0, 5], 2)
    assert stunde == 3
    assert tag == 3, f"archiv_tag unvollständig: {tag} von {stunde} Stunden, Merker {merker}"
    assert merker == []


async def test_import_verlaengert_den_zeitraum_waehrend_des_nachrechnens(datenbank) -> None:  # noqa: F811
    """Nur das Ende wächst: vorher blieb archiv_tag_offen_bis allein liegen, kein Lauf fasste es mehr an."""
    tag, stunde, merker = await _wettlauf("sensor.wettlauf_spaeter", [0], 24 * 10)
    assert stunde == 2
    assert tag == 2, f"archiv_tag unvollständig: {tag} von {stunde} Stunden, Merker {merker}"
    assert merker == []


async def test_abgebrochener_lauf_wird_fortgesetzt(datenbank) -> None:  # noqa: F811
    """Stürzt der Job nach dem Übernehmen der Merker ab, rechnet der nächste Lauf den Zeitraum trotzdem."""
    c = await _con()
    try:
        await c.execute("DELETE FROM lzs16.einstellung WHERE name LIKE 'archiv_tag_%'")
        nr = await c.fetchval("SELECT e_id FROM lzs16.register_entitaet('sensor.abbruch', NULL, 'mittel')")
        sn = await c.fetchval("SELECT lzs16.start_neu()")
        h = (sn - timedelta(days=60)).replace(hour=10, minute=0, second=0, microsecond=0)
        assert await c.fetchval(IMPORT, [nr], [h], [1.0], [1], [1.0], [None]) == 1
        # Zustand wie nach einem Absturz mitten im Lauf: Merker schon übernommen, nichts gerechnet
        await c.execute("UPDATE lzs16.einstellung SET name = replace(name, '_offen_', '_arbeit_') "
                        "WHERE name LIKE 'archiv_tag_offen_%'")
        await _laeufe(c)
        assert await _summen(c, nr) == (1, 1)
        assert await _merker(c) == []
    finally:
        await c.close()
