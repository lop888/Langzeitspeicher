"""Schreibtempo auf einer Datenbank in echter Größe messen (Prüfung 26.12.2026, 0.1.65). Vorher gross_bauen.py laufen lassen.

    python3 schreiben.py --port 55450 --db lzs_gross [--lzs ORDNER_DER_INTEGRATION] [--teil groessen,alltag,rueckstand,alt]

Nimmt den Lieferweg der Integration selbst (db.py, mit Kontrollrechnung und Bestätigung), nicht nur COPY.
  groessen    Zeilen je Sekunde bei 1 bis 20.000 Zeilen je Lieferung
  alltag      1.000 gewöhnliche Lieferungen zu 95 Zeilen: mittel, die langsamsten 5 % und 1 %, die langsamste
  rueckstand  zwölf Stunden Ausfall: 720 Pakete zu 1.150 Zeilen von heute
  alt         dieselbe Menge von vor drei Tagen, also in schon gepackte Tage
Die geschriebenen Zeilen tragen die Quelle „tempo“ und werden am Ende wieder gelöscht.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import pathlib
import random
import statistics
import sys
import time
from datetime import UTC, datetime, timedelta

HIER = pathlib.Path(__file__).resolve().parent


def laden(ordner: pathlib.Path):
    """db.py einer Fassung der Integration laden (Ordner custom_components/lzs)."""
    sys.path.insert(0, str(ordner.parent.parent if ordner.parent.name == "custom_components" else ordner.parent))
    name = f"custom_components.{ordner.name}.db" if ordner.parent.name == "custom_components" else f"{ordner.name}.db"
    return importlib.import_module(name)


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=55450)
    p.add_argument("--db", default="lzs_gross")
    p.add_argument("--lzs", default=str(HIER.parent.parent / "custom_components" / "lzs"))
    p.add_argument("--teil", default="groessen,alltag,rueckstand,alt")
    p.add_argument("--aus", default="")
    a = p.parse_args()
    m = laden(pathlib.Path(a.lzs).resolve())
    db = m.Datenbank(m.Verbindungsdaten("127.0.0.1", a.port, a.db, "postgres", "", "lzs", "aus"), "tempo")
    await db.verbinden()
    await db.schema_pruefen()
    ids = [r[0] for r in await db.pool.fetch("SELECT id FROM entitaet WHERE entity_id NOT LIKE '%#f1g' ORDER BY id")]
    rng, erg = random.Random(1), {}

    def lieferung(n: int, bis: datetime, spanne: float):
        return m.Lieferung(sorted(((bis - timedelta(seconds=rng.random() * spanne), rng.choice(ids[:460]) if rng.random() < 0.9 else rng.choice(ids),
                                    round(rng.random() * 1000, 3), None, None) for _ in range(n)), key=lambda r: r[0]))

    async def lauf(name: str, pakete: list) -> None:
        zeiten = []
        t0 = time.perf_counter()
        for x in pakete:
            t = time.perf_counter()
            assert await db.liefern(x) == "ok"
            zeiten.append((time.perf_counter() - t) * 1000)
        ges = time.perf_counter() - t0
        zeiten.sort()
        z = sum(x.zeilen for x in pakete)
        erg[name] = {"pakete": len(pakete), "zeilen": z, "s": round(ges, 2), "zeilen_je_s": round(z / ges), "mittel_ms": round(statistics.median(zeiten), 1),
                     "p95_ms": round(zeiten[int(len(zeiten) * .95)], 1), "p99_ms": round(zeiten[int(len(zeiten) * .99)], 1), "max_ms": round(zeiten[-1], 1)}
        print(f"{name:36s} {len(pakete):5d} Lieferungen, {z:8d} Zeilen in {ges:7.2f} s = {z / ges:9.0f} Zeilen/s | je Lieferung mittel {erg[name]['mittel_ms']:7.1f} ms, "
              f"95 % unter {erg[name]['p95_ms']:7.1f}, 99 % unter {erg[name]['p99_ms']:7.1f}, längste {erg[name]['max_ms']:7.1f}", flush=True)

    try:
        jetzt = datetime.now(UTC)
        await lauf("(aufwärmen)", [lieferung(100, jetzt, 5) for _ in range(20)])
        if "groessen" in a.teil:
            for n, k in ((1, 100), (10, 100), (100, 100), (1000, 40), (5000, 12), (20000, 4)):
                await lauf(f"{n} Zeilen je Lieferung", [lieferung(n, jetzt, 60) for _ in range(k)])
        if "alltag" in a.teil:
            await lauf("Alltag: 95 Zeilen", [lieferung(95, jetzt, 5) for _ in range(1000)])
        if "rueckstand" in a.teil:
            await lauf("12 h Ausfall nachliefern", [lieferung(1150, jetzt - timedelta(minutes=i), 60) for i in range(720, 0, -1)])
        if "alt" in a.teil:
            await lauf("12 h von vor 3 Tagen", [lieferung(1150, jetzt - timedelta(days=3, minutes=i), 60) for i in range(720, 0, -1)])
    finally:
        await db.schliessen()
    if a.aus:
        pathlib.Path(a.aus).write_text(json.dumps(erg, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
