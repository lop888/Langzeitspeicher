#!/usr/bin/env python3
"""Gezielte Fälle zu den Befunden des Zufallstests: jeder Fall ist eine kleine, feste Welt, die genau eine
Stelle trifft. Läuft wie sim.py gegen den Wegwerf-Cluster mit stellbarer Uhr und prüft mit derselben
zweiten Rechnung (pruefung.py). Aufruf: gezielt.py [--port 5434] [fall ...]

selten, neu, luecke_doppelt und altdaten_auto schlagen mit dem Stand vor 017 fehl (--sql-bis 16).
rueckkehr und rueckkehr_stunde halten die bekannte Grenze fest (Ausfall-Markierung älter als die Rohdaten)."""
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
    """Ein Sensor fällt aus (nur Markierung, keine Fehler-Entität), bleibt 12 Tage weg und kommt zurück. Die Stunde
    der Markierung enthält sonst nichts: Stunde und Tag der Rückkehr zählen den Wert von vor dem Ausfall nicht mit.
    Die Markierung selbst ist nach 10 Tagen gelöscht – wie werte() die Zeit dann zeigt, hängt vom Beginn der Abfrage
    ab (bekannte Grenze, wird gezählt, kein Fehler)."""
    ev = [(T0 + timedelta(minutes=5), "sensor.weg", 500.0, None),
          (T0 + timedelta(days=1, hours=3, minutes=20), "sensor.weg", None, None),
          (T0 + timedelta(days=13, hours=12, minutes=7), "sensor.weg", 100.0, None),
          (T0 + timedelta(days=13, hours=18), "sensor.weg", 120.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    return tage, {"ents": [ent("sensor.weg"), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": []}


def fall_rueckkehr_stunde(tage=17):
    """Wie rueckkehr, aber in der Stunde der Markierung liegt noch ein gültiger Wert. Hier greift die bekannte
    Grenze: Die Markierung ist nach 10 Tagen gelöscht, die Stufe weiß nichts von ihr (wird gezählt, kein Fehler).
    Der Fall hält fest, dass sich daran nichts unbemerkt ändert und dass nichts anderes abweicht."""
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


FAELLE = {"selten": fall_selten, "neu": fall_neu, "rueckkehr": fall_rueckkehr, "rueckkehr_stunde": fall_rueckkehr_stunde,
          "luecke_doppelt": fall_luecke_doppelt, "altdaten_auto": fall_altdaten_auto}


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
        asyncio.run(lauf.lauf())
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
