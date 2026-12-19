#!/usr/bin/env python3
"""Gezielte Fälle zu den Befunden des Zufallstests: jeder Fall ist eine kleine, feste Welt, die genau eine
Stelle trifft. Läuft wie sim.py gegen den Wegwerf-Cluster mit stellbarer Uhr und prüft mit derselben
zweiten Rechnung (pruefung.py). Aufruf: gezielt.py [--port 5434] [fall ...]

selten, neu, luecke_doppelt und altdaten_auto schlagen mit dem Stand vor 017 fehl (--sql-bis 16),
rueckkehr, rueckkehr_stunde, markierung_wiederholt, starttag, zahl_gleichstand und text_gleichstand mit dem
Stand vor 018 (--sql-bis 17)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import sim  # noqa: E402

UTC = timezone.utc
T0 = datetime(2026, 10, 8, 0, 0, tzinfo=UTC)


def ent(name, typ="mess", art="mittel", fehler=False):
    return {"name": name, "typ": typ, "art": art, "takt": 0, "fehler": fehler, "marker": False, "nur_marker": False, "ausfaelle": []}


def takt(name, von, bis, sek, wert=1.0):
    """Ein lebhafter Nachbar, damit Verdichten und Aufräumen etwas zu tun haben."""
    out, t, i = [], von, 0
    while t < bis:
        out.append((t, name, wert + i % 7, None))
        t += timedelta(seconds=sek)
        i += 1
    return out


def fall_selten(tage=16):
    """Ein Wert, der 12 Tage lang gleich bleibt, ändert sich um 06:50: das 15-Minuten-Mittel 06:45 muss
    5 Minuten den alten und 10 Minuten den neuen Wert enthalten."""
    ev = [(T0 + timedelta(minutes=5), "sensor.selten", 20.0, None),
          (T0 + timedelta(days=12, hours=6, minutes=50), "sensor.selten", 21.0, None),
          (T0 + timedelta(days=12, hours=6, minutes=58), "sensor.selten", 23.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    return tage, {"ents": [ent("sensor.selten"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": []}


def fall_neu(tage=3):
    """Eine neue Entität liefert ihren ersten Wert um 06:50: davor gab es keinen Wert, das 15-Minuten-Mittel
    06:45 darf nur die 10 Minuten ab dem ersten Wert abdecken."""
    ev = [(T0 + timedelta(days=1, hours=6, minutes=50), "sensor.neu", 5.0, None),
          (T0 + timedelta(days=1, hours=6, minutes=58), "sensor.neu", 9.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    return tage, {"ents": [ent("sensor.neu"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": []}


def fall_rueckkehr(tage=17):
    """Ein Sensor fällt aus (nur Markierung, keine Fehler-Entität), bleibt 12 Tage weg und kommt zurück. Die
    Markierung ist nach 10 Tagen aus den Rohdaten gelöscht; werte() muss die ganze Zeit trotzdem als Ausfall zeigen,
    gleich, wo die Abfrage beginnt (seit 018: der Server hält Markierungen fest)."""
    ev = [(T0 + timedelta(minutes=5), "sensor.weg", 500.0, None),
          (T0 + timedelta(days=1, hours=3, minutes=20), "sensor.weg", None, None),
          (T0 + timedelta(days=13, hours=12, minutes=7), "sensor.weg", 100.0, None),
          (T0 + timedelta(days=13, hours=18), "sensor.weg", 120.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    return tage, {"ents": [ent("sensor.weg"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": []}


def fall_rueckkehr_stunde(tage=17):
    """Wie rueckkehr, aber in der Stunde der Markierung liegt noch ein gültiger Wert. Vor 018 zählte das Zeitmittel
    in Stunde und Tag der Rückkehr diesen alten Wert bis zur Rückkehr mit, und werte() zeigte ihn als unverändert."""
    tage, welt = fall_rueckkehr(tage)
    welt["ereignisse"] = sorted(welt["ereignisse"] + [(T0 + timedelta(days=1, hours=3, minutes=5), "sensor.weg", 480.0, None)],
                                key=lambda x: (x[0], x[1]))
    return tage, welt


def fall_luecke_doppelt(tage=6):
    """HA ist 30 Stunden aus. Sobald die Lücke festgehalten ist, darf werte(..., 'roh') für einen Zeitraum,
    der mitten in ihr endet, genau eine Lückenzeile liefern."""
    aus = (T0 + timedelta(days=1, hours=2, minutes=7), T0 + timedelta(days=2, hours=8, minutes=11))
    ev = [(T0 + timedelta(minutes=5), "sensor.ruhig", 7.0, None), (T0 + timedelta(days=4), "sensor.ruhig", 8.0, None)]
    ev += [x for x in takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600) if not aus[0] <= x[0] < aus[1]]

    async def nachher(lauf):
        zeilen = await lauf.con.fetch("SELECT zeit, status FROM werte('sensor.ruhig', $1, $2, 'roh')",
                                      aus[0] + timedelta(hours=3), aus[0] + timedelta(hours=9))
        n = await lauf.con.fetchval("SELECT count(*) FROM luecke")
        if n != 1 or [r["status"] for r in zeilen] != ["keine_daten"]:
            lauf.befund("luecke_doppelt", f"{n} festgehaltene Lücke(n); werte(roh) mitten in der Lücke: {[(str(r['zeit']), r['status']) for r in zeilen]}")
    return tage, {"ents": [ent("sensor.ruhig"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [aus], "db_aus": [], "archiv": [], "nachher": nachher}


def fall_altdaten_auto(tage=4):
    """Altdaten bis zum Start, danach neue Werte: eine Abfrage ohne Stufe, die vor dem Start beginnt, muss die
    Stundenstufe nehmen (dort schließen Altdaten und neue Daten an) – nicht Rohdaten oder 15 Minuten."""
    ev = takt("sensor.alt", T0 + timedelta(minutes=3), T0 + timedelta(days=tage), 420, 100.0)
    archiv = [(0.0, [("sensor.alt", T0 - timedelta(hours=k), 50.0 * 4 + k, 4, 50.0 + k, None) for k in range(1, 73)])]

    async def nachher(lauf):
        von, bis = T0 - timedelta(hours=30), T0 + timedelta(hours=12)
        for mp in (None, 200, 5000):
            auto = await lauf.con.fetch("SELECT * FROM werte('sensor.alt', $1, $2, NULL, $3)", von, bis, mp)
            std = await lauf.con.fetch("SELECT * FROM werte('sensor.alt', $1, $2, '60')", von, bis)
            if auto != std or len(std) != 42 or [r["status"] for r in std].count("wert") != 42:
                lauf.befund("altdaten_auto", f"ohne Stufe (max_punkte {mp}): {len(auto)} Zeilen, Stundenstufe {len(std)}; "
                                             f"Status {sorted({r['status'] for r in auto})}")
    return tage, {"ents": [ent("sensor.alt")], "ereignisse": ev, "ha_aus": [], "db_aus": [], "archiv": archiv, "nachher": nachher}


def fall_markierung_wiederholt(tage=30):
    """Lücken-Modus „NULL“: im Ausfall kommen weitere Markierungen, auch noch nach 10 Tagen; danach ein zweiter,
    kurzer Ausfall. Festgehalten sein müssen genau zwei Ausfälle mit dem richtigen Beginn und Ende."""
    a1, b1 = T0 + timedelta(days=1, hours=3, minutes=20), T0 + timedelta(days=14, hours=9, minutes=2)
    a2, b2 = T0 + timedelta(days=15, hours=1), T0 + timedelta(days=15, hours=1, minutes=40)
    ev = [(T0 + timedelta(minutes=5), "sensor.null", 500.0, None), (a1 - timedelta(minutes=10), "sensor.null", 480.0, None),
          (a1, "sensor.null", None, None)]
    ev += [(a1 + timedelta(days=d, hours=7), "sensor.null", None, None) for d in (0, 2, 5, 9, 11, 12)]
    ev += [(b1, "sensor.null", 100.0, None), (a2, "sensor.null", None, None), (a2 + timedelta(minutes=5), "sensor.null", None, None),
           (b2, "sensor.null", 110.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)

    async def nachher(lauf):
        ist = [(r["beginn"], r["ende"]) for r in await lauf.con.fetch(
            "SELECT a.beginn, a.ende FROM ausfall_marke a JOIN entitaet e ON e.id = a.entitaet_id "
            "WHERE e.entity_id = 'sensor.null' ORDER BY 1")]
        if ist != [(a1, b1), (a2, b2)]:
            lauf.befund("marken", f"festgehalten {[(str(x), str(y)) for x, y in ist]}, erwartet {[(str(a1), str(b1)), (str(a2), str(b2))]}")
    return tage, {"ents": [ent("sensor.null"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": [], "nachher": nachher}


def fall_starttag(tage=3):
    """Der Tag, in dem der Start liegt: zwei Altdaten-Stunden (00–02 Uhr Berlin), danach neue Werte. Der Tageswert
    muss beides enthalten – als Mittel (zeitgewichtet) und als letzter Wert."""
    ev = takt("sensor.mittel", T0 + timedelta(minutes=3), T0 + timedelta(days=tage), 900, 100.0)
    ev += [(T0 + timedelta(hours=30), "sensor.stand", 77.0, None)]            # Zähler: am Starttag selbst nichts Neues
    archiv = [(0.0, [("sensor.mittel", T0 - timedelta(hours=k), 10.0 * 4, 4, 12.0, None) for k in range(1, 30)]
                    + [("sensor.stand", T0 - timedelta(hours=k), 50.0 - k, 1, 50.0 - k, None) for k in range(1, 30)])]

    async def nachher(lauf):
        import pruefung
        w = pruefung.Wahrheit(lauf)
        tag = T0 - timedelta(hours=2)                                         # 08.10. 00:00 Berlin
        for name in ("sensor.mittel", "sensor.stand"):
            ist = await lauf.con.fetch("SELECT zeit, wert, status FROM werte($1, $2, $3, 'tag')", name, tag, tag + timedelta(days=1))
            zm_bis = pruefung.us(await lauf.con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'zm_tag'"))
            soll = w.werte_soll(name, pruefung.us(tag), pruefung.us(tag + timedelta(days=1)), "tag", pruefung.us(lauf.uhr.jetzt), zm_bis)
            if len(ist) != 1 or ist[0]["status"] != "wert" or not any(pruefung.nah(ist[0]["wert"], x, rel=1e-7) for x in soll[0][1]):
                lauf.befund("starttag", f"{name}: Tageswert {[(str(r['zeit']), r['wert'], r['status']) for r in ist]}, erwartet {soll[0][1]}")
        # das Mittel des Starttags liegt zwischen Altdaten (10) und neuen Werten (100 bis 106): beides zählt
        m = await lauf.con.fetchval("SELECT wert FROM werte('sensor.mittel', $1, $2, 'tag')", tag, tag + timedelta(days=1))
        if m is None or not 80 < m < 100:
            lauf.befund("starttag", f"sensor.mittel: Tagesmittel {m}, erwartet zwischen 80 und 100 (2 Stunden mit 10, 22 Stunden mit etwa 103)")
        s_ = await lauf.con.fetchval("SELECT wert FROM werte('sensor.stand', $1, $2, 'tag')", tag, tag + timedelta(days=1))
        if s_ != 49.0:
            lauf.befund("starttag", f"sensor.stand: Tageswert {s_}, erwartet 49 (letzte Altdaten-Stunde des Tages)")
    return tage, {"ents": [ent("sensor.mittel"), ent("sensor.stand", "zaehler", "letzter")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": archiv, "nachher": nachher}


def fall_zahl_gleichstand(tage=2):
    """Zwei verschiedene Zahlen in derselben Mikrosekunde, danach 40 Minuten nichts: Bis zum nächsten Wert gilt die
    größere – auch über die Grenze des Rechenfensters hinweg (zwei Entitäten, in beiden Reihenfolgen geliefert)."""
    t = T0 + timedelta(days=1, hours=6, minutes=50)
    ev = [(T0 + timedelta(minutes=5), "sensor.gl_a", 1.0, None), (T0 + timedelta(minutes=5), "sensor.gl_b", 1.0, None),
          (t, "sensor.gl_a", 5.0, None), (t, "sensor.gl_a", 9.0, None), (t, "sensor.gl_b", 9.0, None), (t, "sensor.gl_b", 5.0, None),
          (t + timedelta(minutes=40), "sensor.gl_a", 2.0, None), (t + timedelta(minutes=40), "sensor.gl_b", 2.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    return tage, {"ents": [ent("sensor.gl_a"), ent("sensor.gl_b"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: x[0]),
                  "ha_aus": [], "db_aus": [], "archiv": []}


def fall_text_gleichstand(tage=14):
    """Zwei verschiedene Texte in derselben Mikrosekunde als letzte Texte eines Rasters (zwei Entitäten, in beiden
    Reihenfolgen geliefert): lzs_aufraeumen darf deswegen nicht anhalten – die Rohdaten müssen nach 10 Tagen weg sein."""
    t = T0 + timedelta(days=1, hours=6, minutes=50)
    ev = [(T0 + timedelta(minutes=5), "sensor.tx_a", None, "off"), (T0 + timedelta(minutes=5), "sensor.tx_b", None, "off"),
          (t, "sensor.tx_a", None, "heat"), (t, "sensor.tx_a", None, "idle"), (t, "sensor.tx_b", None, "idle"), (t, "sensor.tx_b", None, "heat"),
          (t + timedelta(hours=3), "sensor.tx_a", None, "off"), (t + timedelta(hours=3), "sensor.tx_b", None, "off")]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)

    async def nachher(lauf):
        bis = await lauf.con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'")
        if bis is None or bis < T0 + timedelta(days=2):
            lauf.befund("text_gleichstand", f"Rohdaten des Tages mit den zwei Texten sind nicht gelöscht (roh_geloescht_bis = {bis})")
    return tage, {"ents": [ent("sensor.tx_a", "text", "letzter"), ent("sensor.tx_b", "text", "letzter"), ent("sensor.nachbar")],
                  "ereignisse": sorted(ev, key=lambda x: x[0]), "ha_aus": [], "db_aus": [], "archiv": [], "nachher": nachher}


FAELLE = {"selten": fall_selten, "neu": fall_neu, "rueckkehr": fall_rueckkehr, "rueckkehr_stunde": fall_rueckkehr_stunde,
          "luecke_doppelt": fall_luecke_doppelt, "altdaten_auto": fall_altdaten_auto,
          "markierung_wiederholt": fall_markierung_wiederholt, "starttag": fall_starttag,
          "zahl_gleichstand": fall_zahl_gleichstand, "text_gleichstand": fall_text_gleichstand}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("faelle", nargs="*", default=list(FAELLE))
    p.add_argument("--port", type=int, default=5434)
    p.add_argument("--uhr", default=None)
    p.add_argument("--schritt", type=int, default=15)
    p.add_argument("--sql-bis", type=int, default=999, dest="sql_bis", help="Gegenprobe: nur SQL-Skripte bis zu dieser Nummer")
    p.add_argument("--aus", default=None)
    a = p.parse_args()
    uhr = a.uhr or os.environ.get(f"LZS_ZUFALL_UHR_{a.port}")
    if not uhr:
        p.error(f"--uhr fehlt (oder die Umgebungsvariable LZS_ZUFALL_UHR_{a.port})")
    erg, schlecht = {}, 0
    for i, name in enumerate(a.faelle):
        tage, welt = FAELLE[name]()
        arg = argparse.Namespace(seed=9000 + i, start=T0.replace(tzinfo=None).isoformat(), tage=tage, schritt=a.schritt, port=a.port,
                                 uhr=uhr, zone="Europe/Berlin", abfragen=25, lang=False, gleichstand=False, sql_bis=a.sql_bis, aus="", behalten=True, fortschritt=False)
        lauf = sim.Lauf(arg, welt)
        lauf.nachher = welt.pop("nachher", None)
        try:
            asyncio.run(lauf.lauf())
        except Exception as e:  # noqa: BLE001 – z. B. eine Tabelle, die es im älteren Stand noch nicht gibt
            lauf.befunde.append({"art": "abbruch", "zeit": None, "was": f"{type(e).__name__}: {e}"[:300]})
        arten = {}
        for b in lauf.befunde:
            arten[b["art"]] = arten.get(b["art"], 0) + 1
        erg[name] = {"befunde": arten, "erste": [b["was"] for b in lauf.befunde[:6]], "zaehler": lauf.zaehler}
        schlecht += bool(lauf.befunde)
        print(f"{'FEHLER' if lauf.befunde else 'ok    '} {name}: {arten or ''}")
        for b in lauf.befunde[:6]:
            print("        ", b["was"][:300])
    if a.aus:
        Path(a.aus).write_text(json.dumps(erg, indent=1, ensure_ascii=False, default=str))
    sys.exit(1 if schlecht else 0)


if __name__ == "__main__":
    main()
