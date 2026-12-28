"""Lesetempo auf einer Datenbank in echter Größe messen (Prüfung 26.12.2026, 0.1.65). Vorher gross_bauen.py laufen lassen.

    python3 lesen.py --port 55450 --db lzs_gross [--gegen lzs_jahre] [--runden 5] [--aus ergebnis.json] [--nur werte]

Je Aufruf: erste Antwort in einer frischen Verbindung (Kataloge leer), danach der mittlere Wert der Wiederholungen, dazu die gelesenen
8-kB-Seiten (hängen nicht vom Rechner ab). Mit --gegen dieselben Aufrufe auf einer zweiten Datenbank daneben, etwa mit fünf Jahren mehr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import statistics
import time

import asyncpg

H, T, W, M, J = "now() - interval '1 hour'", "now() - interval '1 day'", "now() - interval '7 days'", "now() - interval '30 days'", "now() - interval '1 year'"
ENT = {"dicht": "sensor.dicht_007", "messwert": "sensor.mess_042", "zähler": "sensor.zaehler_033", "ruhig": "sensor.ruhig_300",
       "text": "sensor.text_011", "schalter": "sensor.bool_020", "selten": "sensor.selten_400"}


def aufrufe() -> list[tuple[str, str]]:
    a = []
    for k, e in ENT.items():
        for f, von in (("1 h", H), ("1 Tag", T), ("7 Tage", W), ("30 Tage", M), ("1 Jahr", J), ("5 Jahre", "now() - interval '5 years'")):
            a.append((f"werte auto {k} {f}", f"SELECT * FROM werte('{e}', {von}, now(), NULL, 400)"))
    for k in ("dicht", "zähler", "text"):
        e = ENT[k]
        a += [(f"werte ohne Grenze {k} 1 Tag", f"SELECT * FROM werte('{e}', {T}, now())"),
              (f"werte ohne Grenze {k} 30 Tage", f"SELECT * FROM werte('{e}', {M}, now())"),
              (f"werte ohne Grenze {k} 1 Jahr", f"SELECT * FROM werte('{e}', {J}, now())"),
              (f"werte roh {k} 9 Tage", f"SELECT * FROM werte('{e}', now() - interval '9 days', now(), 'roh')"),
              (f"werte alt {k} 1 Tag vor 25 Tagen", f"SELECT * FROM werte('{e}', now() - interval '25 days', now() - interval '24 days', NULL, 400)"),
              (f"werte alt {k} 1 Monat vor 11 Monaten", f"SELECT * FROM werte('{e}', now() - interval '12 months', now() - interval '11 months', NULL, 1000)"),
              (f"werte alt {k} 1 Woche vor 4 Jahren", f"SELECT * FROM werte('{e}', now() - interval '4 years', now() - interval '4 years' + interval '7 days', NULL, 400)"),
              (f"werte alt {k} 1 Jahr vor 3 Jahren", f"SELECT * FROM werte('{e}', now() - interval '3 years', now() - interval '2 years', NULL, 400)"),
              (f"ltss_kompat {k} 1 h", f"SELECT time, state FROM ltss_kompat WHERE entity_id = '{e}' AND time > {H}"),
              (f"ltss_kompat {k} 1 Tag", f"SELECT time, state FROM ltss_kompat WHERE entity_id = '{e}' AND time > {T}"),
              (f"ltss_kompat {k} 30 Tage", f"SELECT time, state FROM ltss_kompat WHERE entity_id = '{e}' AND time > {M}"),
              (f"ltss_kompat {k} 1 Jahr", f"SELECT time, state FROM ltss_kompat WHERE entity_id = '{e}' AND time > {J}"),
              (f"ltss_kompat {k} letzter Wert heute", f"SELECT state FROM ltss_kompat WHERE entity_id = '{e}' AND time > {T} ORDER BY time DESC LIMIT 1"),
              (f"_luecken {k} 30 Tage", f"SELECT * FROM _luecken(entitaet_nummer('{e}'), '{e}', {M}, now())"),
              (f"aktuell {k}", f"SELECT * FROM aktuell WHERE entity_id = '{e}'")]
    a += [
        ("aktuell alle", "SELECT * FROM aktuell"),
        ("Board: 12 Verläufe zu 7 Tagen", " UNION ALL ".join(f"SELECT {i} AS k, * FROM werte('sensor.dicht_{i:03d}', {W}, now(), NULL, 400)" for i in range(1, 13))),
        ("Board: 12 Verläufe zu 1 Tag", " UNION ALL ".join(f"SELECT {i} AS k, * FROM werte('sensor.mess_{i:03d}', {T}, now(), NULL, 400)" for i in range(1, 13))),
        ("Verbrauch je Tag, 10 Zähler, 30 Tage", "SELECT e.entity_id, s.zeit, s.letzter - lag(s.letzter) OVER (PARTITION BY e.id ORDER BY s.zeit) FROM stufe_tag s JOIN entitaet e ON e.id = s.entitaet_id "
                                                 f"WHERE e.entity_id = ANY (ARRAY(SELECT 'sensor.zaehler_' || lpad(i::text, 3, '0') FROM generate_series(1, 10) i)) AND s.zeit > {M}"),
        ("Verbrauch je Monat, 1 Zähler, 1 Jahr", f"SELECT date_trunc('month', s.zeit) AS m, max(s.letzter) - min(s.letzter) FROM stufe_tag s WHERE s.entitaet_id = entitaet_nummer('{ENT['zähler']}') AND s.zeit > {J} GROUP BY 1"),
        ("Stundenprofil, 1 Sensor, 1 Jahr", f"SELECT extract(hour FROM zeit AT TIME ZONE 'Europe/Berlin') AS h, sum(integral) / sum(dauer) FROM zeitmittel_60 WHERE entitaet_id = entitaet_nummer('{ENT['dicht']}') AND zeit > {J} GROUP BY 1"),
        ("groessen", "SELECT * FROM groessen()"), ("groessen_mb", "SELECT * FROM groessen_mb()"), ("archiv_groessen", "SELECT * FROM archiv_groessen()"),
        ("system_zustand", "SELECT * FROM system_zustand"), ("lieferung_24h", "SELECT * FROM lieferung_24h"), ("verdichtung_rueckstand", "SELECT * FROM verdichtung_rueckstand"),
        ("roh_behalten_stand", "SELECT * FROM roh_behalten_stand"),
        ("ausfaelle 30 Tage", "SELECT * FROM ausfaelle()"), ("ausfaelle 1 Tag", f"SELECT * FROM ausfaelle({T}, now())"), ("ausfall_rangliste", "SELECT * FROM ausfall_rangliste(30)"),
        ("fehler_board", "SELECT * FROM fehler_board()"), ("fehler_board_live", "SELECT * FROM fehler_board_live()"),
        ("notfall_suche", "SELECT * FROM lzs_notfall.notfall_suche('dicht 01')"), ("notfall_wert", f"SELECT * FROM lzs_notfall.notfall_wert('{ENT['dicht']}')"),
        ("notfall_verlauf 7 Tage", f"SELECT * FROM lzs_notfall.notfall_verlauf('{ENT['dicht']}', {W}, now())"),
        ("import_bestand 50 Entitäten, 30 Tage", f"SELECT * FROM import_bestand(ARRAY(SELECT id FROM entitaet ORDER BY id LIMIT 50), {M}, now())"),
        ("import_grenzen", "SELECT * FROM import_grenzen()"),
        # Was die Integration beim Start liest
        ("Start: Register", "SELECT id, entity_id, art, einheit FROM entitaet"), ("Start: letzte Werte", "SELECT * FROM letzter_wert"),
    ]
    return a


async def messen(dsn: dict, sql: str, runden: int) -> dict:
    con = await asyncpg.connect(**dsn)
    try:
        t = time.perf_counter()
        n = len(await con.fetch(sql))
        erste = (time.perf_counter() - t) * 1000
        zeiten = []
        for _ in range(runden):
            t = time.perf_counter()
            await con.fetch(sql)
            zeiten.append((time.perf_counter() - t) * 1000)
            if sum(zeiten) > 20000:
                break
        plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql))[0]
        p = plan["Plan"]
        return {"erste": erste, "mittel": statistics.median(zeiten), "beste": min(zeiten), "zeilen": n, "planen": plan["Planning Time"],
                "seiten": p["Shared Hit Blocks"] + p["Shared Read Blocks"], "gelesen": p["Shared Read Blocks"], "temp": p["Temp Written Blocks"]}
    finally:
        await con.close()


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=55450)
    p.add_argument("--db", default="lzs_gross")
    p.add_argument("--gegen", default="")
    p.add_argument("--runden", type=int, default=5)
    p.add_argument("--nur", default="")
    p.add_argument("--aus", default="")
    a = p.parse_args()
    aus = {}
    dbs = [a.db] + ([a.gegen] if a.gegen else [])
    print(f"{'Aufruf':44s}" + "".join(f" | {d[:12]:>12s} erste  mittel  Seiten Zeilen" for d in dbs))
    for name, sql in aufrufe():
        if a.nur and a.nur not in name:
            continue
        zeile, aus[name] = f"{name:44s}", {}
        for d in dbs:
            try:
                r = await messen({"host": "127.0.0.1", "port": a.port, "user": "postgres", "database": d, "server_settings": {"search_path": "lzs, public"}}, sql, a.runden)
                zeile += f" | {r['erste']:18.1f} {r['mittel']:7.1f} {r['seiten']:7d} {r['zeilen']:6d}"
            except asyncpg.PostgresError as e:
                r = {"fehler": str(e)}
                zeile += f" | FEHLER {e}"[:120]
            aus[name][d] = r
        print(zeile, flush=True)
    if a.aus:
        pathlib.Path(a.aus).write_text(json.dumps(aus, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
