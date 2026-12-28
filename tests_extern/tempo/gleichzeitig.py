"""Lesen, schreiben und die Jobs des db-servers zur selben Zeit (Prüfung 26.12.2026, 0.1.65). Vorher gross_bauen.py laufen lassen.

    python3 gleichzeitig.py --port 55450 --db lzs_gross [--sekunden 30]

Drei Abschnitte: nur Alltag (95 Zeilen alle 0,5 s – zehnmal so viel wie in Wirklichkeit), dazu ein Rückstand von zwölf Stunden, dazu alle Jobs in
Schleife. In jedem laden drei Betrachter ein Board mit zwölf Verläufen nach dem anderen. Ausgegeben wird, wie lange Lieferungen und Boards
brauchen, und jeder Fehler (Sperren, Zeitgrenzen).
"""

from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import sys
import time
from datetime import UTC, datetime, timedelta

import asyncpg

from schreiben import HIER, laden

BOARDS = [" UNION ALL ".join(f"SELECT {i} AS k, * FROM werte('sensor.{art}_{i:03d}', now() - interval '{zeit}', now(), NULL, 400)" for i in range(ab, ab + 12))
          for art, zeit, ab in (("dicht", "1 day", 1), ("mess", "7 days", 20), ("zaehler", "30 days", 40), ("ruhig", "1 day", 100), ("text", "7 days", 3))]


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=55450)
    p.add_argument("--db", default="lzs_gross")
    p.add_argument("--sekunden", type=int, default=30)
    a = p.parse_args()
    m = laden(HIER.parent.parent / "custom_components" / "lzs")
    dsn = {"host": "127.0.0.1", "port": a.port, "user": "postgres", "database": a.db, "server_settings": {"search_path": "lzs, public"}}
    fehler: list[str] = []
    rng = random.Random(2)

    async def schreiber(ende: asyncio.Event, ids: list, zeiten: list, zeilen: int, pause: float, zurueck: float) -> None:
        db = m.Datenbank(m.Verbindungsdaten("127.0.0.1", a.port, a.db, "postgres", "", "lzs", "aus"), "tempo")
        await db.verbinden()
        n = 0
        while not ende.is_set():
            bis = datetime.now(UTC) - timedelta(seconds=max(0.0, zurueck - 60 * n))
            x = m.Lieferung(sorted(((bis - timedelta(seconds=rng.random() * (60 if zurueck else 5)), rng.choice(ids), round(rng.random() * 1000, 3), None, None) for _ in range(zeilen)),
                                   key=lambda r: r[0]))
            t = time.perf_counter()
            try:
                await db.liefern(x)
                zeiten.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                fehler.append(f"Schreiben: {type(e).__name__}: {str(e)[:120]}")
            n += 1
            await asyncio.sleep(pause)
        await db.schliessen()

    async def betrachter(ende: asyncio.Event, zeiten: list, nr: int) -> None:
        con = await asyncpg.connect(**dsn)
        i = nr
        while not ende.is_set():
            t = time.perf_counter()
            try:
                await con.fetch(BOARDS[i % len(BOARDS)])
                zeiten.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                fehler.append(f"Lesen: {type(e).__name__}: {str(e)[:120]}")
            i += 1
            await asyncio.sleep(0.3)
        await con.close()

    async def jobs(ende: asyncio.Event, zeiten: list) -> None:
        con = await asyncpg.connect(**dsn)
        ids = await con.fetch("SELECT job_id, proc_name FROM timescaledb_information.jobs WHERE job_id >= 1000 ORDER BY 1")
        while not ende.is_set():
            for j, name in ids:
                if ende.is_set():
                    break
                t = time.perf_counter()
                try:
                    await con.execute(f"CALL run_job({j})")
                    zeiten.append((time.perf_counter() - t) * 1000)
                except Exception as e:  # noqa: BLE001
                    fehler.append(f"Job {name}: {type(e).__name__}: {str(e)[:120]}")
        await con.close()

    con = await asyncpg.connect(**dsn)
    ids = [r[0] for r in await con.fetch("SELECT id FROM entitaet WHERE entity_id NOT LIKE '%#f1g' ORDER BY id LIMIT 500")]
    await con.close()

    def zeile(z: list) -> str:
        z = sorted(z)
        return f"{len(z):4d}-mal, mittel {statistics.median(z):7.1f} ms, 95 % unter {z[int(len(z) * 0.95) - 1]:7.1f}, längste {z[-1]:7.1f}" if len(z) > 2 else str(z)

    for name, mit_rueckstand, mit_jobs in (("Alltag", False, False), ("dazu zwölf Stunden Rückstand", True, False), ("dazu alle Jobs in Schleife", True, True)):
        ende, s1, s2, b, j = asyncio.Event(), [], [], [], []
        teile = [schreiber(ende, ids, s1, 95, 0.5, 0), *(betrachter(ende, b, k) for k in range(3))]
        teile += [schreiber(ende, ids, s2, 1150, 0.02, 12 * 3600)] if mit_rueckstand else []
        teile += [jobs(ende, j)] if mit_jobs else []
        lauf = asyncio.gather(*teile)
        await asyncio.sleep(a.sekunden)
        ende.set()
        await lauf
        print(f"== {name}\n   Lieferung  {zeile(s1)}\n   Board      {zeile(b)}" + (f"\n   Rückstand  {zeile(s2)}" if s2 else "") + (f"\n   Jobs       {zeile(j)}" if j else ""), flush=True)
    print("Fehler:", len(fehler), *sorted(set(fehler))[:10], sep="\n  ")
    sys.exit(bool(fehler))


if __name__ == "__main__":
    asyncio.run(main())
