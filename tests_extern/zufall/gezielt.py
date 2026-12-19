#!/usr/bin/env python3
"""Gezielte Fälle zu den Befunden des Zufallstests: jeder Fall ist eine kleine, feste Welt, die genau eine
Stelle trifft. Läuft wie sim.py gegen den Wegwerf-Cluster mit stellbarer Uhr und prüft mit derselben
zweiten Rechnung (pruefung.py). Aufruf: gezielt.py [--port 5434] [fall ...]

selten, neu, luecke_doppelt und altdaten_auto schlagen mit dem Stand vor 017 fehl (--sql-bis 16),
rueckkehr, rueckkehr_stunde, markierung_wiederholt, starttag, zahl_gleichstand und text_gleichstand mit dem
Stand vor 018 (--sql-bis 17). nachzuegler, behalten_doppelt und marke_gleichstand (0.1.51, aus einer
Gegenprüfung von 0.1.50) schlagen mit dem Skript 018 aus 0.1.50 fehl (--sql-aus ORDNER_MIT_DEN_ALTEN_SKRIPTEN)."""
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


async def _stunden(lauf, name, von, bis):
    """Stundenwerte von werte() als [(Zeit, Wert, Status)]"""
    return [(r["zeit"].astimezone(UTC), r["wert"], r["status"])
            for r in await lauf.con.fetch("SELECT zeit, wert, status FROM werte($1, $2, $3, '60')", name, von, bis)]


async def _marken(lauf, name):
    return [(r["beginn"], r["ende"]) for r in await lauf.con.fetch(
        "SELECT a.beginn, a.ende FROM ausfall_marke a JOIN entitaet e ON e.id = a.entitaet_id WHERE e.entity_id = $1 ORDER BY 1", name)]


def fall_nachzuegler(tage=18):
    """Ausfall ab Tag 1 03:20 (Markierung), nächster gültiger Wert Tag 6 12:07. Am Tag 12 löscht lzs_aufraeumen die
    Rohdaten von Tag 1 und hält den Ausfall mit diesem Ende fest. Mittags kommt ein gültiger Wert (300) mit dem
    Zeitstempel Tag 5 18:10 nach – 6,7 Tage alt, so alt darf der Import Rohdaten liefern. Richtig ist: Ausfall nur
    bis Tag 5 18:10, danach gilt 300 – auch dann noch, wenn die Rohdaten von Tag 5 gelöscht sind (0.1.51: das
    festgehaltene Ende wird vorgezogen; vorher blieb es stehen, und die Stunden bis Tag 6 12:00 wurden zum Ausfall)."""
    n = "sensor.weg"
    a, t1, b = T0 + timedelta(days=1, hours=3, minutes=20), T0 + timedelta(days=5, hours=18, minutes=10), T0 + timedelta(days=6, hours=12, minutes=7)
    ev = [(T0 + timedelta(minutes=5), n, 500.0, None), (a, n, None, None), (b, n, 100.0, None),
          (T0 + timedelta(days=6, hours=18), n, 120.0, None), (T0 + timedelta(days=9), n, 130.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    fenster = (T0 + timedelta(days=5, hours=16), T0 + timedelta(days=6, hours=14))
    # 16:00 und 17:00 Ausfall, 18:00 Wert, 19:00 bis 11:00 (17 Stunden) unverändert 300, 12:00 Wert, 13:00 unverändert 100
    soll = ["ausfall"] * 2 + ["wert"] + ["unveraendert"] * 17 + ["wert", "unveraendert"]

    async def vorher(lauf):
        ist = await _marken(lauf, n)
        if ist != [(a, b)]:
            lauf.befund("nachzuegler_aufbau", f"vor dem Nachzügler festgehalten {[(str(x), str(y)) for x, y in ist]}, erwartet Ende {b} (sonst prüft der Fall nichts)")

    async def pruefen(lauf, wann):
        st = await _stunden(lauf, n, *fenster)
        if [s for _, _, s in st] != soll or any(w != 300.0 for _, w, s in st[3:20]):
            lauf.befund("nachzuegler", f"{wann}: Stunden {[(z.strftime('%d. %H'), w, s) for z, w, s in st if s != 'wert'][:6]} …, erwartet 17 Stunden unverändert 300 ab 19:00")

    async def roh_da(lauf):
        await pruefen(lauf, "Nachzügler da, seine Rohdaten noch da")

    async def nachher(lauf):
        await lauf.einschwingen()
        bis = await lauf.con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'")
        if bis is None or bis <= t1:
            lauf.befund("nachzuegler_aufbau", f"die Rohdaten des Nachzüglers sind am Ende nicht gelöscht (roh_geloescht_bis = {bis})")
        await pruefen(lauf, "nach dem Löschen der Rohdaten des Nachzüglers")
        ist = await _marken(lauf, n)
        if ist != [(a, t1)]:
            lauf.befund("nachzuegler", f"festgehalten {[(str(x), str(y)) for x, y in ist]}, erwartet Ende {t1}")
    return tage, {"ents": [ent(n), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": [], "nachher": nachher,
                  "spaet": [(T0 + timedelta(days=12, hours=12), (t1, n, 300.0, None))],
                  "punkte": [(T0 + timedelta(days=12, hours=11), vorher), (T0 + timedelta(days=12, hours=14), roh_da)]}


def fall_behalten_doppelt(tage=14):
    """Eine Entität mit „Rohdaten behalten“: 480 um Tag 1 03:05, Markierung 03:20 und noch eine am Tag 2 00:00,
    zurück am Tag 3 12:07. Nach dem Löschen der Rohdaten steht die Markierung in roh_behalten und der Ausfall in
    ausfall_marke: werte(..., 'roh') muss jede Markierung genau einmal zeigen (0.1.51; vorher kam die erste doppelt),
    auch bei automatischer Stufe mit max_punkte."""
    n = "sensor.beh"
    m1, m2 = T0 + timedelta(days=1, hours=3, minutes=20), T0 + timedelta(days=2)
    ev = [(T0 + timedelta(minutes=5), n, 500.0, None), (T0 + timedelta(days=1, hours=3, minutes=5), n, 480.0, None),
          (m1, n, None, None), (m2, n, None, None), (T0 + timedelta(days=3, hours=12, minutes=7), n, 100.0, None),
          (T0 + timedelta(days=3, hours=18), n, 120.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)

    async def roh(lauf, von, bis, mp=None):
        return [(r["zeit"].astimezone(UTC), r["wert"], r["status"]) for r in await lauf.con.fetch(
            "SELECT zeit, wert, status FROM werte($1, $2, $3, $4, $5)", n, von, bis, None if mp else "roh", mp)]

    async def nachher(lauf):
        d1, d2, d3 = T0 + timedelta(days=1), T0 + timedelta(days=2), T0 + timedelta(days=3)
        if await lauf.con.fetchval("SELECT count(*) FROM roh_behalten rb JOIN entitaet e ON e.id = rb.entitaet_id WHERE e.entity_id = $1", n) != 4 \
                or await _marken(lauf, n) != [(m1, T0 + timedelta(days=3, hours=12, minutes=7))]:
            lauf.befund("behalten_aufbau", "am Ende stehen nicht 4 behaltene Zeilen und ein festgehaltener Ausfall da (sonst prüft der Fall nichts)")
        for wo, ist, soll in (
                ("Tag 1", await roh(lauf, d1, d2), [(T0 + timedelta(days=1, hours=3, minutes=5), 480.0, "wert"), (m1, None, "ausfall")]),
                ("Tag 1 mit max_punkte 3", await roh(lauf, d1, d2, 3), [(T0 + timedelta(days=1, hours=3, minutes=5), 480.0, "wert"), (m1, None, "ausfall")]),
                ("Tag 2 (beginnt mit einer Markierung mitten im Ausfall)", await roh(lauf, d2, d3), [(m2, None, "ausfall")]),
                ("Tag 2 ab 06:00 (mitten im Ausfall, keine Zeile dort)", await roh(lauf, d2 + timedelta(hours=6), d3), [(d2 + timedelta(hours=6), None, "ausfall")])):
            if ist != soll:
                lauf.befund("behalten_doppelt", f"werte(roh) {wo}: {[(z.strftime('%d. %H:%M'), w, s) for z, w, s in ist]}, erwartet {len(soll)} Zeile(n)")
    return tage, {"ents": [ent(n), ent("sensor.nachbar")], "ereignisse": sorted(ev, key=lambda x: (x[0], x[1])),
                  "ha_aus": [], "db_aus": [], "archiv": [], "roh_behalten": [n], "nachher": nachher}


def fall_marke_gleichstand(tage=14):
    """Gültiger Wert (480) und Markierung in derselben Mikrosekunde (Tag 1 06:50), nächster Wert 09:10 – zwei
    Entitäten, in beiden Reihenfolgen geliefert. Es gilt der gültige Wert: kein Ausfall, die Stunden 07:00 und 08:00
    zeigen 480 als unverändert – vor und nach dem Löschen der Rohdaten gleich (0.1.51; vorher erst „ausfall“, nach
    dem Löschen „unveraendert“). Eine dritte Entität hat dort nur die Markierung: Ausfall, vorher wie nachher."""
    t = T0 + timedelta(days=1, hours=6, minutes=50)
    ev = []
    for n in ("sensor.mg_a", "sensor.mg_b", "sensor.mg_nur"):
        ev += [(T0 + timedelta(minutes=5), n, 500.0, None), (T0 + timedelta(days=1, hours=9, minutes=10), n, 100.0, None),
               (T0 + timedelta(days=1, hours=12), n, 110.0, None)]
    ev += takt("sensor.nachbar", T0, T0 + timedelta(days=tage), 600)
    ev = sorted(ev, key=lambda x: (x[0], x[1]))
    i = next(k for k, e in enumerate(ev) if e[0] > t)
    ev[i:i] = [(t, "sensor.mg_a", 480.0, None), (t, "sensor.mg_a", None, None), (t, "sensor.mg_b", None, None),
               (t, "sensor.mg_b", 480.0, None), (t, "sensor.mg_nur", None, None)]       # in genau dieser Reihenfolge geliefert
    fenster = (T0 + timedelta(days=1, hours=6), T0 + timedelta(days=1, hours=10))

    async def pruefen(lauf, wann):
        for n in ("sensor.mg_a", "sensor.mg_b"):
            st = await _stunden(lauf, n, *fenster)
            if [(w, s) for _, w, s in st[1:3]] != [(480.0, "unveraendert")] * 2 or await _marken(lauf, n):
                lauf.befund("marke_gleichstand", f"{wann}, {n}: 07:00/08:00 {[(w, s) for _, w, s in st[1:3]]}, erwartet unverändert 480 und kein festgehaltener Ausfall")
        st = await _stunden(lauf, "sensor.mg_nur", *fenster)
        if [s for _, _, s in st[1:3]] != ["ausfall"] * 2:
            lauf.befund("marke_gleichstand", f"{wann}, sensor.mg_nur (nur Markierung): 07:00/08:00 {[s for _, _, s in st[1:3]]}, erwartet Ausfall")

    async def roh_da(lauf):
        await pruefen(lauf, "Rohdaten noch da")

    async def nachher(lauf):
        await lauf.einschwingen()
        bis = await lauf.con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'")
        if bis is None or bis <= t:
            lauf.befund("marke_aufbau", f"die Rohdaten des Gleichstands sind am Ende nicht gelöscht (roh_geloescht_bis = {bis})")
        await pruefen(lauf, "nach dem Löschen der Rohdaten")
    return tage, {"ents": [ent("sensor.mg_a"), ent("sensor.mg_b"), ent("sensor.mg_nur"), ent("sensor.nachbar")], "ereignisse": ev,
                  "ha_aus": [], "db_aus": [], "archiv": [], "nachher": nachher, "punkte": [(T0 + timedelta(days=3), roh_da)]}


FAELLE = {"selten": fall_selten, "neu": fall_neu, "rueckkehr": fall_rueckkehr, "rueckkehr_stunde": fall_rueckkehr_stunde,
          "luecke_doppelt": fall_luecke_doppelt, "altdaten_auto": fall_altdaten_auto,
          "markierung_wiederholt": fall_markierung_wiederholt, "starttag": fall_starttag,
          "zahl_gleichstand": fall_zahl_gleichstand, "text_gleichstand": fall_text_gleichstand,
          "nachzuegler": fall_nachzuegler, "behalten_doppelt": fall_behalten_doppelt, "marke_gleichstand": fall_marke_gleichstand}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("faelle", nargs="*", default=list(FAELLE))
    p.add_argument("--port", type=int, default=5434)
    p.add_argument("--uhr", default=None)
    p.add_argument("--schritt", type=int, default=15)
    p.add_argument("--sql-bis", type=int, default=999, dest="sql_bis", help="Gegenprobe: nur SQL-Skripte bis zu dieser Nummer")
    p.add_argument("--sql-aus", default=None, dest="sql_aus",
                   help="Gegenprobe: SQL-Skripte aus diesem Ordner statt aus dem Projekt (z. B. der Stand 0.1.50)")
    p.add_argument("--aus", default=None)
    a = p.parse_args()
    if a.sql_aus:
        sim.SQL = Path(a.sql_aus).resolve()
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
