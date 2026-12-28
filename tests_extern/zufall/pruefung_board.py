"""Zweite Rechnung für alles, was Boards und die Notfall-Seite lesen (Prüfung 26.12.2026, 0.1.65).

pruefung.py vergleicht die Stufen, werte(), die Ausfall-Liste und ltss_kompat. Hier kommen die Funktionen dazu, die darauf aufbauen:
Ausfall-Board mit Ausnahmen, Notfall-Seite, aktuelle Werte, Kennzahlen, Import-Vorschau und das Lieferprotokoll. Wie dort steht jede
Regel so da, wie README und CHANGELOG sie beschreiben, ohne Blick in den SQL-Code.
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import fmean
from zoneinfo import ZoneInfo

from pruefung import nah, us, zeit

TAG = 86_400_000_000
MUSTER = ["sensor.z1_*", "sensor.*_text", "sensor.z3_mess", "sensor.*zaehler", "sensor.z*", "sensor.gibt_es_nicht", "sensor.z_*", "sensor.*_misch*", "sensor.*1*_*", "sensor.*"]


def auf_minute(sek: float) -> float:
    """Minuten mit einer Nachkommastelle, kaufmännisch gerundet (wie round() für numeric)."""
    return math.floor(sek / 60 * 10 + 0.5) / 10


async def pruefpunkt(lauf, w, jetzt: datetime) -> None:
    con, rng, j = lauf.con, lauf.rng, us(jetzt)
    namen = [e["name"] for e in lauf.welt["ents"]]
    # „30 Tage“ sind Kalendertage: Über eine Zeitumstellung hinweg ist das eine Stunde mehr oder weniger. Die Grenzen sagt der Server
    d30, d7, h24, d14, d7_3, d14_3 = (us(x) for x in await con.fetchrow(
        "SELECT now() - INTERVAL '30 days', now() - INTERVAL '7 days', now() - INTERVAL '24 hours', now() - INTERVAL '14 days', "
        "now() - INTERVAL '7 days' - INTERVAL '3 days', now() - INTERVAL '14 days' - INTERVAL '3 days'"))
    f1g = [n for n in w.ids if n.endswith("#f1g")]

    # ---------------------------------------------------------------- B1 Ausfall-Board mit Ausnahmen
    muster = rng.sample(MUSTER, rng.choice([0, 1, 1, 2, 3]))
    await con.execute("DELETE FROM fehler_ausnahme")
    await con.executemany("INSERT INTO fehler_ausnahme (muster) VALUES ($1)", [(m,) for m in muster])

    def ausgenommen(name: str) -> bool:
        # Nur der Stern steht für Beliebiges, alles andere ist wörtlich gemeint
        return any(re.fullmatch(".*".join(re.escape(t) for t in m.split("*")), name) for m in muster)

    alle = w.ausfaelle_soll(d30, j)
    a = [x for x in alle if not ausgenommen(x[0])]
    r = await con.fetchrow("SELECT * FROM fehler_board_live()")
    je = defaultdict(list)
    for n, b, e, _z, _m in a:
        je[n].append((b, e))
    rang = sorted(((n, len(v), sum(min(e or j, j) - max(b, d30) for b, e in v) / 1e6, max((e or j) - b for b, e in v) / 1e6,
                    max(b for b, _ in v), any(e is None for _, e in v)) for n, v in je.items()), key=lambda x: (-x[1], -x[2], x[0]))[:10]
    soll = {"ausfaelle_30d": len(a), "ausfaelle_7d": sum((e or j + 1) > d7 for _, _, e, _, _ in a), "ausfaelle_24h": sum((e or j + 1) > h24 for _, _, e, _, _ in a),
            "laufend": sum(e is None for _, _, e, _, _ in a), "betroffen_30d": len(je), "letzter_beginn": max((b for _, b, _, _, _ in a), default=None),
            "fehler_entitaeten": len(f1g), "fehler_zeilen": sum(len(w.je.get(n, [])) for n in f1g), "ausgeblendet_30d": len(alle) - len(a),
            "ausnahmen": sorted(muster), "rangliste": [(n, c, auf_minute(g), auf_minute(l), b, o) for n, c, g, l, b, o in rang]}
    ist = {k: r[k] for k in soll if k not in ("letzter_beginn", "ausnahmen", "rangliste")}
    ist["letzter_beginn"] = us(r["letzter_beginn"]) if r["letzter_beginn"] else None
    ist["ausnahmen"] = sorted(x["muster"] for x in json.loads(r["ausnahmen"]))
    ist["rangliste"] = [(x["entity_id"], x["anzahl"], x["gesamt_min"], x["laengster_min"], us(datetime.fromisoformat(x["letzter_beginn"])), x["laeuft"]) for x in json.loads(r["rangliste"])]
    lauf.zaehler["abfragen"] += 1
    for k in soll:
        gl = ist[k] == soll[k]
        if k == "rangliste" and not gl:      # gleiche Anzahl und auf die Zehntelminute gleiche Dauer: die Reihenfolge darf dann anders sein, ebenso die letzte Stelle
            gl = len(ist[k]) == len(soll[k]) and all(x[1] == y[1] and abs(x[2] - y[2]) < 0.11 and abs(x[3] - y[3]) < 0.11 and x[4:] == y[4:] for x, y in zip(sorted(ist[k]), sorted(soll[k])))
        if not gl:
            lauf.befund("board", f"fehler_board_live() {k}: Server {ist[k]}, Soll {soll[k]} (Ausnahmen {muster})")
    await con.execute("DELETE FROM fehler_ausnahme")          # sonst fehlten sie beim nächsten Mal auch in ausfaelle() und der Rangliste

    # ---------------------------------------------------------------- B2 Notfall-Seite: höchstens 400 Punkte, Lücken bleiben sichtbar
    a0 = min([us(lauf.t0)] + [v[0][0] for v in w.arch.values() if v])
    for _ in range(max(4, lauf.a.abfragen // 20)):
        name = rng.choice(namen)
        von = rng.choice([a0 - TAG, j - int(rng.random() * 40 * TAG), j - int(rng.random() * 3 * TAG)])
        bis = rng.choice([j, j + TAG, von + int(rng.random() * (j - von)) + 1])
        ist_v = [(us(x["zeit"]), x["wert"], x["text_wert"], x["status"]) for x in await con.fetch(
            f"SELECT * FROM {lauf.schema}_notfall.notfall_verlauf($1, $2, $3)", name, zeit(von), zeit(bis))]
        grund = [(us(x["zeit"]), x["wert"], x["text_wert"], x["status"]) for x in await con.fetch(
            "SELECT * FROM werte($1, $2, $3, NULL, 400) ORDER BY zeit", name, zeit(von), zeit(min(bis, j)))]
        je_block = max(1, math.ceil(len(grund) / 400))
        soll_v = []
        for i in range(0, len(grund), je_block):
            b = grund[i:i + je_block]
            zahlen, texte = [x[1] for x in b if x[1] is not None], [x[2] for x in b if x[2] is not None]
            leer = sum(x[1] is None and x[2] is None for x in b)
            zs = {b[0][3]} if len(b) == 1 else {s for s in {x[3] for x in b} if sum(x[3] == s for x in b) == max(sum(x[3] == t for x in b) for t in {x[3] for x in b})} \
                if leer == len(b) else {"teilweise"} if leer else {"wert"}
            soll_v.append((b[0][0], (zahlen[-1] if w.arten.get(name, "letzter") == "letzter" else fmean(zahlen)) if zahlen else None, texte[-1] if texte else None, zs))
        lauf.zaehler["abfragen"] += 1
        if len(ist_v) > 400 or len(ist_v) != len(soll_v) or any(x[0] != y[0] or not nah(x[1], y[1]) or x[2] != y[2] or x[3] not in y[3] for x, y in zip(ist_v, soll_v)):
            ab = next(((x, y) for x, y in zip(ist_v, soll_v) if x[0] != y[0] or not nah(x[1], y[1]) or x[2] != y[2] or x[3] not in y[3]), "")
            lauf.befund("notfall_verlauf", f"notfall_verlauf('{name}', '{zeit(von).isoformat()}', '{zeit(bis).isoformat()}'): {len(ist_v)} Zeilen, Soll {len(soll_v)}; {ab}")

    # ---------------------------------------------------------------- B3 Kennzahlen: Zuwachs eines Zählers seit Mitternacht, 7/14 Tagen, Monatsbeginn
    h10, h30 = (us(x) for x in await con.fetchrow("SELECT date_trunc('hour', now() - INTERVAL '10 days'), date_trunc('hour', now() - INTERVAL '30 days')"))
    marken = {r_["name"][3:]: us(r_["wert"]) for r_ in await con.fetch("SELECT name, wert::timestamptz AS wert FROM einstellung WHERE name IN ('zm_15','zm_60','zm_tag')")}
    st = {"15": w.stufe("15"), "60": w.stufe("60")}

    def reihe(name: str) -> list:
        """Zählerstände, wie sie ltss_kompat zeigt: Rohdaten, davor letzter Stand je Viertelstunde, davor je Stunde, davor Altdaten."""
        eid, aus = w.ids[name], []
        aus += [(u, {z}) for u, z, _t in w.je.get(name, []) if u >= h10 and z is not None]
        aus += [(r_, x["lz"]) for (e, r_), x in st["15"].items() if e == eid and h30 <= r_ < h10 and x["lz"]]
        aus += [(r_, x["lz"]) for (e, r_), x in st["60"].items() if e == eid and r_ < h30 and r_ + 3_600_000_000 > w.start_neu and x["lz"]]
        aus += [(x[0], {x[3]}) for x in w.arch.get(eid, []) if x[3] is not None and x[0] + 3_600_000_000 <= w.start_neu]
        return sorted(aus, key=lambda x: x[0])

    zone = ZoneInfo(await con.fetchval("SHOW timezone"))
    lok = jetzt.astimezone(zone)
    m0, m1 = lok.replace(hour=0, minute=0, second=0, microsecond=0), lok.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Beginn des Fensters und drei Kalendertage davor
    ab = {"tag": (us(m0), us(m0 - timedelta(days=3))), "7d": (d7, d7_3), "14d": (d14, d14_3), "monat": (us(m1), us(m1 - timedelta(days=3)))}
    kennzahlen = await con.fetchval("SELECT count(*) FROM pg_proc WHERE proname = 'kz_wert'")       # nur mit dem Skript 831
    for name in [n for n in namen if kennzahlen and n.endswith("_zaehler")]:
        ri = reihe(name)
        gleichst = w.gleichstand_zahlen(name)
        fenster = rng.choice(list(ab))
        v, v3 = ab[fenster]
        # Zählerstände sind hier nie negativ und immer Zahlen ohne Exponent (kleinere als 0,0001 schreibt PostgreSQL mit Exponent: dann nicht vergleichen)
        if any(x is not None and x != 0 and (abs(x) < 1e-4 or abs(x) >= 1e15) for _u, zs in ri for x in zs):
            continue
        drin, davor = [x for x in ri if x[0] >= v], [x for x in ri if v3 <= x[0] < v]
        ist_k = await con.fetchval("SELECT public.kz_wert($1, $2, 1)", name, fenster)
        lauf.zaehler["abfragen"] += 1
        if drin:
            basis = davor[-1][1] if davor else drin[0][1]
            erlaubt = {a_ - b_ for a_ in drin[-1][1] for b_ in basis}       # der Server rundet auf zwei Stellen, genau bei 5 nach oben
            ok = ist_k is not None and any(abs(float(ist_k) - x) < 0.0051 for x in erlaubt)
        else:
            irgendwas = any(v3 <= u < v for u, _z, _t in w.je.get(name, [])) or bool(davor)
            erlaubt = {0 if irgendwas else None}
            ok = (ist_k is None) == (None in erlaubt) and (ist_k is None or float(ist_k) == 0)
            if not ok and not davor and irgendwas:     # nur Ausfall-Markierungen davor, an den Grenzen der Stufen: nicht festgelegt
                ok = True
        if not ok and not (gleichst and any(x[0] in gleichst for x in ri)):
            lauf.befund("kennzahl", f"kz_wert('{name}', '{fenster}'): Server {ist_k}, Soll {erlaubt}")

    # ---------------------------------------------------------------- B4 Import-Vorschau
    ids = rng.sample(sorted(w.ids.values()), min(5, len(w.ids)))
    von, bis = sorted((rng.randint(max(a0, us(lauf.t0)), j), rng.randint(us(lauf.t0), j)))
    von = max(von, j - 9 * TAG)
    if bis > von:
        ist_b = await con.fetchrow("SELECT * FROM import_bestand($1::int[], $2, $3)", ids, zeit(von), zeit(bis))
        nv = {v_: k for k, v_ in w.ids.items()}
        soll_b = (sum(sum(von <= u < bis for u, _z, _t in w.je.get(nv[i], [])) for i in ids), sum(sum(von <= x[0] < bis for x in w.arch.get(i, [])) for i in ids))
        lauf.zaehler["abfragen"] += 1
        if (ist_b["roh"], ist_b["archiv"]) != soll_b:
            lauf.befund("import_bestand", f"import_bestand({ids}, {zeit(von).isoformat()}, {zeit(bis).isoformat()}): {tuple(ist_b)}, Soll {soll_b}")

    # ---------------------------------------------------------------- B5 Lieferprotokoll der letzten 24 Stunden, Größe der behaltenen Rohdaten
    l24 = await con.fetchrow("SELECT * FROM lieferung_24h")
    ist_l = await con.fetchrow("SELECT count(*) FILTER (WHERE zeilen_soll > 0) AS n, coalesce(sum(zeilen_soll), 0) AS z FROM lieferung WHERE empfangen > now() - INTERVAL '24 hours'")
    if (l24["lieferungen"], l24["zeilen"] or 0) != (ist_l["n"], ist_l["z"]) or l24["abweichungen"]:
        lauf.befund("lieferung_24h", f"lieferung_24h: {dict(l24)}, gezählt {dict(ist_l)}")

    # ---------------------------------------------------------------- B6 Aktuelle Werte (nur wenn die Integration selbst geliefert hat, --echt)
    if getattr(lauf, "echt", None):
        akt = {x["entity_id"]: x for x in await con.fetch("SELECT * FROM aktuell")}
        for name, ev in w.je.items():
            x = akt.get(name)
            gueltig = [e for e in ev if e[1] is not None or e[2] is not None]
            letzte = {(e[1], e[2]) for e in gueltig if e[0] == gueltig[-1][0]} if gueltig else set()
            zuletzt = max(e[0] for e in ev)
            markiert = all(e[1] is None and e[2] is None for e in ev if e[0] == zuletzt)
            seit = None
            if markiert:
                nach = gueltig[-1][0] if gueltig else -1
                seit = min(e[0] for e in ev if e[0] > nach)
            lauf.zaehler["vergleiche"] += 1
            if x is None:
                lauf.befund("aktuell_fehlt", f"aktuell: {name} fehlt ({len(ev)} Einträge)")
            elif gueltig and (us(x["zeit"]) != gueltig[-1][0] or not any(nah(x["wert_num"], z) and x["wert_text"] == t for z, t in letzte)):
                lauf.befund("aktuell_wert", f"aktuell {name}: {x['zeit']} {x['wert_num']} {x['wert_text']!r}, Soll {zeit(gueltig[-1][0])} {letzte}")
            elif (x["ausfall_seit"] is None) != (seit is None):
                lauf.befund("aktuell_ausfall", f"aktuell {name}: ausfall_seit {x['ausfall_seit']}, Soll {zeit(seit) if seit else None}")
            elif seit is not None and us(x["ausfall_seit"]) != seit:
                lauf.befund("aktuell_seit", f"aktuell {name}: ausfall_seit {x['ausfall_seit']}, Soll {zeit(seit)}")


async def _nur_gleichstand(lauf, name: str, von: datetime, bis: datetime, stufe: str | None, mp: int | None) -> bool:
    """Unterscheiden sich alt und neu nur dort, wo der letzte Eintrag eines Rasters in derselben Mikrosekunde zweimal steht, mit verschiedenen Werten?
    Welcher davon gilt, ist nicht festgelegt, solange das Raster noch aus den Rohdaten gerechnet wird: Es hängt an der Reihenfolge, in der sie gelesen werden."""
    alt = [tuple(r) for r in await lauf.con.fetch("SELECT * FROM werte_018($1, $2, $3, $4, $5)", name, von, bis, stufe, mp)]
    neu = [tuple(r) for r in await lauf.con.fetch("SELECT * FROM werte($1, $2, $3, $4, $5)", name, von, bis, stufe, mp)]
    if [r[0] for r in alt] != [r[0] for r in neu]:
        return False
    ev = sorted(((z, n, t) for z, e, n, t in lauf.geliefert if e == name and (n is not None or t is not None)), key=lambda x: x[0])
    zeiten = [r[0] for r in alt]
    for i, (a, b) in enumerate(zip(alt, neu)):
        if a == b:
            continue
        ende = zeiten[i + 1] if i + 1 < len(zeiten) else bis + timedelta(days=1)
        drin = [x for x in ev if x[0] < ende]
        letzte = {x[1:] for x in drin if x[0] == drin[-1][0]} if drin else set()
        if a[3] != b[3] or len(letzte) < 2 or not all(any(nah(r[1], n) and r[2] == t or nah(r[1], n) and r[1] is not None or r[2] == t and t is not None for n, t in letzte) for r in (a, b)):
            return False
    return True


async def alt_gegen_neu(lauf, jetzt: datetime) -> None:
    """--schnell: _luecken(), werte() und ltss_kompat aus 862 gegen die Fassungen aus 018 und 009, Zeile für Zeile."""
    con, rng, j = lauf.con, lauf.rng, us(jetzt)
    t0, namen = us(lauf.t0), list(lauf.ids)
    unterschied = "SELECT string_agg(d::text, ' // ') FROM (SELECT * FROM ((SELECT 'nur alt' AS wer, a.* FROM a EXCEPT ALL SELECT 'nur alt', b.* FROM b) UNION ALL " \
                  "(SELECT 'nur neu', b.* FROM b EXCEPT ALL SELECT 'nur neu', a.* FROM a)) d1 LIMIT 6) d"
    for _ in range(60):
        name = rng.choice(namen)
        von = rng.choice([j - int(rng.random() ** 2 * (j - t0 + 2 * TAG)), j - int(rng.random() * 2 * TAG), rng.randint(t0 - TAG, j)])
        bis = rng.choice([j, j + TAG, von + int(rng.random() * (j - von)) + 1, von + int(rng.random() * 3 * TAG) + 1])
        if rng.random() < 0.3 and lauf.geliefert:       # genau auf einem Eintrag beginnen oder enden
            von = us(rng.choice(lauf.geliefert)[0]) + rng.choice([-1, 0, 1])
        if bis <= von:
            continue
        d = await con.fetchval("WITH a AS MATERIALIZED (SELECT * FROM _luecken_018(entitaet_nummer($1), $1, $2, $3)), "
                               "b AS MATERIALIZED (SELECT * FROM _luecken(entitaet_nummer($1), $1, $2, $3)) " + unterschied, name, zeit(von), zeit(bis))
        lauf.zaehler["alt_neu"] = lauf.zaehler.get("alt_neu", 0) + 1
        if d:
            lauf.befund("luecken_862", f"_luecken('{name}', '{zeit(von).isoformat()}', '{zeit(bis).isoformat()}'): {d}")
    # werte(): alle Stufen und die Automatik, auch weit vor dem Start (Altdaten) und lange nach dem letzten Wert eines ruhigen Sensors
    a0 = min([t0] + [us(z) for _eid, z in lauf.archiv]) if lauf.archiv else t0
    for _ in range(40):
        name = rng.choice(namen)
        stufe, mp = rng.choice([("roh", None), ("15", None), ("60", None), ("60", None), ("tag", None), (None, None), (None, 400), (None, 20)])
        von = rng.choice([rng.randint(a0 - TAG, j), rng.randint(t0 - TAG, j), j - int(rng.random() * 3 * TAG)])
        bis = min(von + int(rng.random() ** 2 * {"roh": 3, "15": 6, "60": 40}.get(stufe, 90) * TAG) + 60_000_000, j + TAG)
        if bis <= von:
            continue
        d = await con.fetchval("WITH a AS MATERIALIZED (SELECT * FROM werte_018($1, $2, $3, $4, $5)), b AS MATERIALIZED (SELECT * FROM werte($1, $2, $3, $4, $5)) " + unterschied,
                               name, zeit(von), zeit(bis), stufe, mp)
        lauf.zaehler["alt_neu"] += 1
        if d and await _nur_gleichstand(lauf, name, zeit(von), zeit(bis), stufe, mp):
            lauf.zaehler["gleichstand_alt_neu"] = lauf.zaehler.get("gleichstand_alt_neu", 0) + 1
        elif d:
            lauf.befund("werte_862", f"werte('{name}', '{zeit(von).isoformat()}', '{zeit(bis).isoformat()}', {stufe!r}, {mp}): {d}")
    for _ in range(2):
        von = rng.randint(t0 - 30 * TAG, j)
        bis = von + int(rng.random() * 12 * TAG) + 1
        d = await con.fetchval("WITH a AS MATERIALIZED (SELECT x.time, x.entity_id, x.state, x.attributes FROM ltss_kompat_018 x WHERE x.time >= $1 AND x.time < $2), "
                               "b AS MATERIALIZED (SELECT x.time, x.entity_id, x.state, x.attributes FROM ltss_kompat x WHERE x.time >= $1 AND x.time < $2) " + unterschied, zeit(von), zeit(bis))
        lauf.zaehler["alt_neu"] += 1
        if d:
            lauf.befund("ltss_kompat_862", f"ltss_kompat von {zeit(von).isoformat()} bis {zeit(bis).isoformat()}: {d}")
