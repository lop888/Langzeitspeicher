#!/usr/bin/env python3
"""Import ins Archiv, Job lzs_archiv_tag (Nachrechnen + Komprimieren) und Leser gleichzeitig.

Bisher ungeprüft (Prüfbericht 0.1.55b, „Grenzen“): ein Import, der genau dann schreibt, wenn der Job packt.
Drei Verbindungen arbeiten gegeneinander:
  S  Schreiber: archiv_importieren in Paketen, zufällige Reihenfolge über mehrere Jahresblöcke, ein Teil doppelt
  J  Job: lzs_archiv_tag in kurzen, zufälligen Abständen (rechnet Tageswerte nach, öffnet und packt Blöcke)
  L  Leser: werte() über Archiv-Zeiträume (Stunde und Tag)
Danach, wenn alles zur Ruhe gekommen ist:
  - jede bestätigte Stunde steht genau einmal da, mit den zuerst gesendeten Werten,
  - die Tageswerte sind gleich einer frischen Rechnung aus archiv_stunde,
  - alle Blöcke sind komprimiert, keine Merker übrig,
  - keine Verbindung hat einen Fehler gesehen (Deadlocks zählen eigens).

Nur gegen einen Wegwerf-Cluster:  python3 archiv_gleichzeitig.py --port 55433 --sql <projekt>/sql [--seed 1]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import subprocess
import time
from datetime import timedelta, timezone
from pathlib import Path

import asyncpg

UTC = timezone.utc
S = "lzs_g"
DB = "lzs_test_gleich"


def psql(port, db, *args):
    r = subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres",
                        "-d", db, *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"psql {args[:2]}: {r.stderr[-800:]}")
    return r.stdout


async def main(a) -> dict:
    rnd = random.Random(a.seed)
    sql = Path(a.sql)
    psql(a.port, "postgres", "-c", f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
    for rolle in (f"{S}_writer", f"{S}_reader"):
        psql(a.port, "postgres", "-c", f"DROP ROLE IF EXISTS {rolle}")
    psql(a.port, "postgres", "-c", f"CREATE DATABASE {DB}")
    psql(a.port, DB, "-c", "CREATE EXTENSION IF NOT EXISTS timescaledb")
    for f in sorted(sql.glob("0*.sql")):
        psql(a.port, DB, "-v", f"schema={S}", "-v", "writer_pw=pw1", "-v", "reader_pw=pw2", "-f", str(f))

    async def verbinden(rolle=None):
        c = await asyncpg.connect(host="127.0.0.1", port=a.port, user="postgres", database=DB,
                                  server_settings={"search_path": f"{S},public"})
        if rolle:
            await c.execute(f"SET ROLE {rolle}")
        return c

    adm = await verbinden()
    ids = []
    for i in range(a.entitaeten):
        ids.append((await adm.fetchrow("SELECT * FROM register_entitaet($1, 'W', 'mittel')", f"sensor.g{i}"))["e_id"])
    sn = await adm.fetchval("SELECT start_neu()")
    h1 = sn - timedelta(hours=2)
    stunden = [h1 - timedelta(hours=k) for k in range(a.stunden)]
    # Wahrheit: zuerst gesendete Werte je (Entität, Stunde)
    wahr: dict = {}
    pakete = []
    for eid in ids:
        for i in range(0, len(stunden), a.paket):
            pakete.append((eid, stunden[i:i + a.paket]))
    rnd.shuffle(pakete)
    doppelt = rnd.sample(pakete, max(1, len(pakete) // 7))
    plan = [(p, False) for p in pakete]
    for p in doppelt:                                    # dieselben Stunden später noch einmal, mit anderen Werten
        plan.insert(rnd.randrange(len(plan) // 2, len(plan) + 1), (p, True))

    fehler = {"S": [], "J": [], "L": []}
    stand = {"fertig": False, "bestaetigt": 0, "jobs": 0, "leser": 0, "s_max": 0.0, "l_max": 0.0, "j_max": 0.0,
             "deadlock": 0, "gesendet": 0, "schuebe": 0, "s_ueber_100ms": 0, "sperre_gesehen": 0, "packen_gesehen": 0}

    async def waechter():
        """Zählt, wie oft der Schreiber wirklich hinter dem Job wartete und wie oft gerade gepackt wurde."""
        c = await verbinden()
        try:
            while not stand["fertig"]:
                r = await c.fetch("""SELECT wait_event_type, left(query, 60) AS q FROM pg_stat_activity
                                     WHERE datname = current_database() AND pid <> pg_backend_pid() AND state = 'active'""")
                if any(x["wait_event_type"] == "Lock" and "archiv_importieren" in x["q"] for x in r):
                    stand["sperre_gesehen"] += 1
                if any("lzs_archiv_tag" in x["q"] for x in r) and not await c.fetchval(
                        "SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\\_tag\\_%'"):
                    stand["packen_gesehen"] += 1
                await asyncio.sleep(0.01)
        finally:
            await c.close()

    async def ruhig_abwarten(c2):
        """Schub-Modus: warten, bis nichts mehr nachzurechnen ist – genau dann beginnt der Job zu packen."""
        for _ in range(3000):
            if not await c2.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\\_tag\\_%'"):
                return
            await asyncio.sleep(0.01)

    async def schreiber():
        c = await verbinden(f"{S}_writer")
        c2 = await verbinden()
        rest_im_schub = 0
        try:
            for (eid, hs), wieder in plan:
                if a.schub:
                    if rest_im_schub <= 0:
                        await ruhig_abwarten(c2)
                        await asyncio.sleep(rnd.uniform(0, a.schub_warten))
                        rest_im_schub = rnd.randint(1, 3)
                        stand["schuebe"] += 1
                    rest_im_schub -= 1
                werte = [round(rnd.uniform(-100, 5000), 3) for _ in hs]
                n = [rnd.randint(1, 40) for _ in hs]
                if wieder and all((eid, h) in wahr for h in hs):
                    soll = 0
                else:
                    soll = sum((eid, h) not in wahr for h in hs)
                t = time.time()
                for versuch in range(6):
                    try:
                        ist = await c.fetchval(
                            "SELECT archiv_importieren($1::int[], $2::timestamptz[], $3::float8[], $4::bigint[], $5::float8[], $6::text[], 'g')",
                            [eid] * len(hs), hs, [w * k for w, k in zip(werte, n)], n, werte, [None] * len(hs))
                        break
                    except asyncpg.DeadlockDetectedError as e:
                        stand["deadlock"] += 1
                        fehler["S"].append(f"Deadlock (Versuch {versuch + 1}): {str(e)[:200]}")
                        await asyncio.sleep(0.2)
                    except asyncpg.PostgresError as e:
                        fehler["S"].append(f"{type(e).__name__}: {str(e)[:300]}")
                        ist = None
                        break
                else:
                    ist = None
                stand["s_max"] = max(stand["s_max"], time.time() - t)
                stand["s_ueber_100ms"] += (time.time() - t) > 0.1
                stand["gesendet"] += len(hs)
                if ist is None:
                    continue
                if ist != soll:
                    fehler["S"].append(f"archiv_importieren nahm {ist} an, erwartet {soll} (Entität {eid}, {len(hs)} Stunden, wieder={wieder})")
                for h, w, k in zip(hs, werte, n):
                    wahr.setdefault((eid, h), (w * k, k, w))
                stand["bestaetigt"] += ist
                if not a.schub and rnd.random() < 0.3:
                    await asyncio.sleep(rnd.uniform(0, 0.15))
        finally:
            stand["fertig"] = True
            await c.close()
            await c2.close()

    async def job():
        c = await verbinden()
        try:
            while not stand["fertig"]:
                t = time.time()
                try:
                    await c.execute(f"""CALL {S}.lzs_archiv_tag(0, '{{"schema": "{S}"}}')""")
                    stand["jobs"] += 1
                except asyncpg.DeadlockDetectedError as e:
                    stand["deadlock"] += 1
                    fehler["J"].append(f"Deadlock: {str(e)[:200]}")
                except asyncpg.PostgresError as e:
                    fehler["J"].append(f"{type(e).__name__}: {str(e)[:300]}")
                stand["j_max"] = max(stand["j_max"], time.time() - t)
                await asyncio.sleep(rnd.uniform(0.0, a.job_pause))
        finally:
            await c.close()

    async def leser():
        c = await verbinden(f"{S}_reader")
        try:
            while not stand["fertig"]:
                name = f"sensor.g{rnd.randrange(a.entitaeten)}"
                von = h1 - timedelta(hours=rnd.randrange(a.stunden))
                bis = von + timedelta(days=rnd.choice([1, 7, 40, 400]))
                t = time.time()
                try:
                    await c.fetch("SELECT * FROM werte($1, $2, $3, $4)", name, von, bis, rnd.choice(["60", "tag", None]))
                    stand["leser"] += 1
                except asyncpg.PostgresError as e:
                    fehler["L"].append(f"{type(e).__name__}: {str(e)[:300]}")
                stand["l_max"] = max(stand["l_max"], time.time() - t)
                await asyncio.sleep(rnd.uniform(0.0, 0.1))
        finally:
            await c.close()

    t0 = time.time()
    await asyncio.gather(schreiber(), job(), leser(), waechter())
    dauer = time.time() - t0

    # zur Ruhe kommen lassen
    laeufe = 0
    for laeufe in range(1, 200):
        await adm.execute(f"""CALL {S}.lzs_archiv_tag(0, '{{"schema": "{S}"}}')""")
        merker = await adm.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\\_tag\\_%'")
        offen = await adm.fetchval(f"""
            SELECT count(*) FROM timescaledb_information.chunks b
            WHERE ((b.hypertable_schema = '{S}' AND b.hypertable_name = 'archiv_stunde')
                OR (b.hypertable_schema, b.hypertable_name) IN (
                    SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
                    FROM timescaledb_information.continuous_aggregates c WHERE c.view_schema = '{S}' AND c.view_name = 'archiv_tag'))
              AND (NOT b.is_compressed OR pg_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) > 0
                   OR pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) > 1048576)""")
        if not merker and not offen:
            break
    befunde = []
    if merker or offen:
        befunde.append(f"kommt nicht zur Ruhe: {merker} Merker, {offen} Blöcke offen nach {laeufe} Läufen")

    # 1) jede Stunde genau einmal, mit den zuerst gesendeten Werten
    ist = {(r["entitaet_id"], r["zeit"]): (r["summe"], r["anzahl"], r["letzter"])
           for r in await adm.fetch("SELECT entitaet_id, zeit, summe, anzahl, letzter FROM archiv_stunde")}
    n_ist = await adm.fetchval("SELECT count(*) FROM archiv_stunde")
    if n_ist != len(ist):
        befunde.append(f"doppelte Stunden: {n_ist} Zeilen, {len(ist)} verschiedene")
    fehlt = [k for k in wahr if k not in ist]
    zuviel = [k for k in ist if k not in wahr]
    anders = [k for k in wahr if k in ist and (abs(ist[k][0] - wahr[k][0]) > 1e-6 or ist[k][1] != wahr[k][1] or abs(ist[k][2] - wahr[k][2]) > 1e-9)]
    if fehlt or zuviel or anders:
        befunde.append(f"archiv_stunde: {len(fehlt)} fehlen, {len(zuviel)} zu viel, {len(anders)} mit anderem Wert; Beispiel {(fehlt or zuviel or anders)[0]}")
    if stand["bestaetigt"] != len(wahr):
        befunde.append(f"bestätigt {stand['bestaetigt']}, Wahrheit {len(wahr)}")
    # 2) Tageswerte gegen frische Rechnung
    tag_ab = await adm.fetchval("""
        WITH frisch AS (
            SELECT time_bucket(INTERVAL '1 day', zeit, 'Europe/Berlin') AS zeit, entitaet_id,
                   sum(summe) AS summe, sum(anzahl)::bigint AS anzahl,
                   last(letzter, zeit) FILTER (WHERE letzter IS NOT NULL) AS letzter
            FROM archiv_stunde GROUP BY 1, 2)
        SELECT count(*) FROM frisch f FULL JOIN archiv_tag t USING (zeit, entitaet_id)
        WHERE f.entitaet_id IS NULL OR t.entitaet_id IS NULL OR f.anzahl <> t.anzahl
           OR abs(f.summe - t.summe) > 1e-6 * greatest(1, abs(f.summe)) OR f.letzter IS DISTINCT FROM t.letzter""")
    n_tag = await adm.fetchval("SELECT count(*) FROM archiv_tag")
    if tag_ab:
        befunde.append(f"archiv_tag weicht in {tag_ab} von {n_tag} Tageszeilen von der frischen Rechnung ab")
    bloecke = [dict(r) for r in await adm.fetch(f"""
        SELECT CASE WHEN b.hypertable_name = 'archiv_stunde' THEN 'stunde' ELSE 'tag' END AS t, b.chunk_name AS block,
               b.range_start::date::text AS von, b.is_compressed AS k,
               pg_total_relation_size(format('%I.%I', b.chunk_schema, b.chunk_name)::regclass) AS rest
        FROM timescaledb_information.chunks b
        WHERE (b.hypertable_schema = '{S}' AND b.hypertable_name = 'archiv_stunde')
           OR (b.hypertable_schema, b.hypertable_name) IN (
                SELECT c.materialization_hypertable_schema, c.materialization_hypertable_name
                FROM timescaledb_information.continuous_aggregates c WHERE c.view_schema = '{S}' AND c.view_name = 'archiv_tag')
        ORDER BY 1, 3""")]
    jobfehler = await adm.fetchval("SELECT count(*) FROM timescaledb_information.job_errors") if await adm.fetchval(
        "SELECT to_regclass('timescaledb_information.job_errors') IS NOT NULL") else None
    for k, v in fehler.items():
        if v:
            befunde.append(f"Verbindung {k}: {len(v)} Fehler, erster: {v[0]}")
    await adm.close()
    erg = {"seed": a.seed, "entitaeten": a.entitaeten, "stunden": a.stunden, "pakete": len(plan), "doppelt": len(doppelt),
           "schub": a.schub, "dauer_s": round(dauer, 1), "zeilen_wahr": len(wahr), "zeilen_ist": n_ist, "tageszeilen": n_tag,
           "ruhe_nach_laeufen": laeufe, "bloecke": bloecke, "job_errors": jobfehler,
           **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in stand.items()},
           "fehler": {k: v[:5] for k, v in fehler.items()}, "befunde": befunde}
    if not befunde and not a.behalten:
        psql(a.port, "postgres", "-c", f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        for rolle in (f"{S}_writer", f"{S}_reader"):
            psql(a.port, "postgres", "-c", f"DROP ROLE IF EXISTS {rolle}")
    return erg


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--sql", required=True)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--entitaeten", type=int, default=24)
    p.add_argument("--stunden", type=int, default=27000, help="Stunden zurück ab start_neu (27000 = gut 3 Jahre, 4 Jahresblöcke)")
    p.add_argument("--paket", type=int, default=3000)
    p.add_argument("--job-pause", type=float, default=0.4, dest="job_pause")
    p.add_argument("--schub", action="store_true",
                   help="Schreiber wartet nach jedem Schub, bis nichts mehr nachzurechnen ist, und schreibt dann – "
                        "genau in das Packen des Jobs hinein")
    p.add_argument("--schub-warten", type=float, default=0.3, dest="schub_warten")
    p.add_argument("--behalten", action="store_true")
    p.add_argument("--aus", default=None)
    a = p.parse_args()
    erg = asyncio.run(main(a))
    if a.aus:
        Path(a.aus).write_text(json.dumps(erg, indent=1, ensure_ascii=False, default=str))
    print(json.dumps(erg, ensure_ascii=False, default=str))
    raise SystemExit(1 if erg["befunde"] else 0)
