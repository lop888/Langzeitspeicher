#!/usr/bin/env python3
"""Zufallstest der Server-Funktionen von lzs gegen eine zweite, unabhängige Rechnung.

Ein eigener PostgreSQL-Cluster mit TimescaleDB läuft unter libfaketime; seine Uhr steht in einer Datei
und wird von hier gestellt. Die Simulation geht Schritt für Schritt durch simulierte Wochen:

  * Zufallsdaten entstehen (Messwerte, Zähler, Texte; dicht, selten, auf Rastergrenzen, doppelte Zeitstempel),
    dazu Ausfälle (Fehler-Entität #f1g, wahlweise NULL-Markierung), Zeiten ohne Home Assistant (keine
    Lebenszeichen) und Zeiten ohne db-server (alles kommt verspätet in einem Stück, auch in komprimierte Chunks).
  * Wahlweise (0.1.51): Nachzügler – einzelne Einträge kommen erst Stunden bis Tage später an, obwohl
    spätere Einträge derselben Entität schon da sind (--nachzuegler, wie beim Import aus dem Recorder);
    Entitäten mit „Rohdaten behalten“ (--roh-behalten); gültiger Eintrag und Markierung in derselben
    Mikrosekunde (mit --gleichstand).
  * Die Jobs laufen wie auf dem Server geplant, nur von Hand: Verdichten 15/60/Tag, lzs_zeitmittel,
    lzs_aufraeumen, lzs_archiv_tag, lieferung_aufraeumen, Komprimierung.
  * An Prüfpunkten wird verglichen, was der Server liefert, mit dem, was aus der vollständigen Liste aller
    je gelieferten Werte herauskommen muss (zweite Rechnung in Python, pruefung.py).

Nur gegen den Wegwerf-Cluster, nie gegen den db-server. Anleitung: tests_extern/LIESMICH.txt.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncpg

sys.path.insert(0, str(Path(__file__).parent))
import pruefung  # noqa: E402
import pruefung_board  # noqa: E402

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
SCHEMA = "lzs_z"
PROJEKT_SQL = Path(__file__).resolve().parents[2] / "sql"
SQL = PROJEKT_SQL                       # --sql-aus stellt das für die Gegenprobe auf einen älteren Stand um


class Uhr:
    """Stellt die Uhr des Clusters (Datei, die libfaketime bei jedem Zeitaufruf liest)."""

    def __init__(self, datei: str):
        self.datei = Path(datei)
        self.jetzt: datetime | None = None

    def setze(self, t: datetime) -> None:
        tmp = self.datei.with_suffix(".neu")
        tmp.write_text(t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S\n"))
        os.replace(tmp, self.datei)
        self.jetzt = t


def psql(port: int, db: str, *args: str) -> str:
    r = subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(port),
                        "-U", "postgres", "-d", db, *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"psql {args[:2]}: {r.stderr[-600:]}")
    return r.stdout


def einrichten(port: int, db: str, zone: str, sql_bis: int = 999) -> None:
    # Rollen gelten für den ganzen Cluster: erst alle früheren Lauf-Datenbanken weg, dann die Rollen
    for alt in psql(port, "postgres", "-tAc", "SELECT datname FROM pg_database WHERE datname LIKE 'z\\_%'").split():
        psql(port, "postgres", "-c", f"DROP DATABASE IF EXISTS {alt} WITH (FORCE)")
    for rolle in (f"{SCHEMA}_writer", f"{SCHEMA}_reader"):
        psql(port, "postgres", "-c", f"DROP ROLE IF EXISTS {rolle}")
    psql(port, "postgres", "-c", f"CREATE DATABASE {db}")
    psql(port, "postgres", "-c", f"ALTER DATABASE {db} SET timezone = '{zone}'")
    psql(port, db, "-c", "CREATE EXTENSION timescaledb")
    for f in sorted(SQL.glob("0*.sql")):
        if int(f.name[:3]) > sql_bis:          # Gegenprobe: Stand vor einem Korrektur-Skript
            continue
        psql(port, db, "-v", f"schema={SCHEMA}", "-v", "writer_pw=pw1", "-v", "reader_pw=pw2", "-f", str(f))


def schnell_einrichten(port: int, db: str) -> None:
    """--schnell (0.1.65): 862 einspielen und die Fassungen von vorher daneben stehen lassen (_luecken_018, werte_018, ltss_kompat_018)."""
    psql(port, db, "-c", f"""SET search_path TO {SCHEMA}, public;
        DO $$ BEGIN
            EXECUTE regexp_replace(pg_get_functiondef('_luecken(int, text, timestamptz, timestamptz)'::regprocedure), 'FUNCTION [^(]*\\(', 'FUNCTION {SCHEMA}._luecken_018(');
            EXECUTE regexp_replace(replace(pg_get_functiondef('werte(text, timestamptz, timestamptz, text, int)'::regprocedure), '_luecken(', '_luecken_018('),
                                   'FUNCTION [^(]*\\(', 'FUNCTION {SCHEMA}.werte_018(');
            EXECUTE 'CREATE VIEW {SCHEMA}.ltss_kompat_018 AS ' || pg_get_viewdef('ltss_kompat'::regclass);
        END $$""")
    psql(port, db, "-v", f"schema={SCHEMA}", "-f", str(next(PROJEKT_SQL.glob("862_*.sql"))))


def board_einrichten(port: int, db: str) -> None:
    """--board (0.1.65): dazu die Skripte für Ausfall-Board, falsche Uhr, Notfall-Seite und die Rechnung der Kennzahlen."""
    psql(port, "postgres", "-c", "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN CREATE ROLE yaml LOGIN; END IF; END $$")
    for n in ("842", "843", "844", "845", "861", "880"):
        psql(port, db, "-v", f"schema={SCHEMA}", "-f", str(next(PROJEKT_SQL.glob(f"{n}_*.sql"))))
    psql(port, db, "-c", f"SELECT {SCHEMA}_notfall.notfall_sperre_setzen(true, 'zufall')")
    # 831 rechnet fest im Schema lzs der stabilen Datenbank; von dort nur die Funktionen, auf das Schema der Simulation umgeschrieben
    if (skript := next(PROJEKT_SQL.glob("831_*.sql"), None)) is None:
        return                                      # gehört nicht zum öffentlichen Projekt, dann ohne die Kennzahlen
    text = skript.read_text(encoding="utf-8").replace("lzs.", SCHEMA + ".").replace("public, lzs", f"public, {SCHEMA}")
    funktionen = text[text.index("CREATE OR REPLACE FUNCTION public._kz_reihe"):text.index("-- Vergleich: alte Rechnung")]
    r = subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", "-d", db, "-f", "-"],
                       input=funktionen, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"831: {r.stderr[-600:]}")


def nachspielen(port: int, db: str, nach: int, protokoll: dict | None = None) -> list[str]:
    """Umstieg auf einem laufenden Schema: alle SQL-Skripte mit einer Nummer über `nach`, der Reihe nach.
    protokoll (wenn angegeben): je Skript Dauer in Sekunden und die Warnungen des Servers."""
    da = []
    for f in sorted(SQL.glob("0*.sql")):
        if int(f.name[:3]) > nach:
            t = time.time()
            r = subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres",
                                "-d", db, "-v", f"schema={SCHEMA}", "-v", "writer_pw=pw1", "-v", "reader_pw=pw2", "-f", str(f)],
                               capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(f"Umstieg: {f.name} bricht ab: {r.stderr[-900:]}")
            if protokoll is not None:
                protokoll[f.name] = {"s": round(time.time() - t, 2),
                                     "warnungen": [z for z in r.stderr.splitlines() if "WARNING" in z or "WARNUNG" in z][:20]}
            da.append(f.name)
    return da


# ------------------------------------------------------------------------------------------ Zufallsdaten
def nachzuegler_waehlen(rs: random.Random, welt: dict, t1: datetime) -> None:
    """Nimmt Einträge aus dem Strom und liefert sie verspätet (welt["spaet"] = [(Lieferzeit, Eintrag)]), obwohl
    spätere Einträge derselben Entität schon da sind – wie beim Import aus dem Recorder oder einer Nachlieferung.
    Höchstens 6,5 Tage alt (der Import liefert Rohdaten bis 7 Tage zurück; die Stufen holen 9 Tage nach) und nur
    zu Zeiten, in denen HA und db-server laufen."""
    ev = welt["ereignisse"]

    def frei(t):
        return (t < t1 - timedelta(hours=3)
                and not any(a - timedelta(hours=2) <= t < b for a, b in welt["db_aus"])
                and not any(a - timedelta(hours=2) <= t < b for a, b in welt["ha_aus"]))

    stellen = {}
    for i, x in enumerate(ev):
        stellen.setdefault((x[0], x[1]), []).append(i)
    wahl = {}                                       # Index im Strom -> Lieferzeit
    # Gezielt: Die Rückkehr aus einem langen Markierungs-Ausfall kommt erst an, wenn dessen Beginn schon (oder
    # fast schon) gelöscht und der Ausfall mit dem nächsten gültigen Eintrag als Ende festgehalten ist.
    for e in welt["ents"]:
        if not e["marker"]:
            continue
        for a, b in e["ausfaelle"]:
            if rs.random() < 0.6:
                liefer = a + timedelta(days=10 + rs.uniform(0.3, 1.6))
                kand = [i for i in stellen.get((b, e["name"]), []) if ev[i][2] is not None or ev[i][3] is not None]
                if kand and b + timedelta(hours=1) < liefer <= b + timedelta(days=6.5) and frei(liefer):
                    wahl[kand[0]] = liefer
    # Zufällig: beliebige Einträge (Werte, Texte, Markierungen, Meldungen der Fehler-Entität)
    for i in rs.sample(range(len(ev)), min(len(ev), rs.randint(5, 40))):
        liefer = ev[i][0] + timedelta(seconds=rs.uniform(3600, 6.5 * 86400))
        if i not in wahl and frei(liefer):
            wahl[i] = liefer
    welt["spaet"] = sorted(((t, ev[i]) for i, t in wahl.items()), key=lambda x: (x[0], x[1][0], x[1][1]))
    welt["ereignisse"] = [x for i, x in enumerate(ev) if i not in wahl]


def erzeuge(rng: random.Random, t0: datetime, t1: datetime, lang: bool, gleichstand: bool = False,
            ohne_marker: bool = False, nachzuegler: bool = False, roh_behalten: bool = False, gemischt: bool = False) -> dict:
    """Die ganze Wahrheit eines Laufs: Entitäten, Ereignisse, Ausfälle, Zeiten ohne HA und ohne db-server."""
    dauer = (t1 - t0).total_seconds()

    def fenster(anzahl, kurz, lang_s):
        out = []
        for _ in range(anzahl):
            l = rng.choice([kurz, kurz * 6, lang_s / 20, lang_s]) * rng.uniform(0.3, 1.0)
            a = t0 + timedelta(seconds=rng.uniform(0.05, 0.93) * dauer)
            out.append((a, min(a + timedelta(seconds=l), t1 - timedelta(hours=2))))
        out.sort()
        zus = []                                   # überlappende zusammenlegen
        for a, b in out:
            if b <= a:
                continue
            if zus and a <= zus[-1][1]:
                zus[-1] = (zus[-1][0], max(zus[-1][1], b))
            else:
                zus.append((a, b))
        return zus

    ha_aus = fenster(rng.randint(0, 3), 600, 2 * 86400)           # HA läuft nicht: nichts wird erfasst
    db_aus = fenster(rng.randint(1, 5), 300, (12 if lang else 6) * 86400)   # db-server weg: alles kommt später
    if lang:                                    # außerhalb der Auslegung: sicher einmal länger als 9 Tage
        a = t0 + timedelta(seconds=rng.uniform(0.1, 0.5) * dauer)
        db_aus = fenster(0, 0, 0) + sorted(db_aus + [(a, min(a + timedelta(days=rng.uniform(9.5, 12)), t1 - timedelta(hours=2)))])
        zus = []
        for x, y in db_aus:
            if zus and x <= zus[-1][1]:
                zus[-1] = (zus[-1][0], max(zus[-1][1], y))
            else:
                zus.append((x, y))
        db_aus = zus

    def in_fenster(t, fs):
        return any(a <= t < b for a, b in fs)

    def raster_nah(t):
        """Ab und zu genau auf eine Rastergrenze (oder 1 µs davor) legen."""
        x = rng.random()
        if x < 0.03 or x < 0.05:
            sek = 900 if rng.random() < 0.7 else 3600
            g = datetime.fromtimestamp(round(t.timestamp() / sek) * sek, UTC)
            return g if x < 0.03 else g - timedelta(microseconds=1)
        if x < 0.055:                               # Berliner Mitternacht
            lok = t.astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
            return lok.astimezone(UTC)
        return t

    ents, ereignisse = [], []                       # ereignisse: (zeit, name, zahl, text)
    anzahl = rng.randint(7, 11)
    for i in range(anzahl + (4 if gemischt else 0)):
        typ = rng.choice(["mess", "mess", "mess", "zaehler", "text"])
        if i >= anzahl:
            typ = "misch"                           # 0.1.63: meldet abwechselnd Zahlen und Texte (z. B. „12.5“ und „low“)
        art = "letzter" if typ in ("zaehler", "text") or rng.random() < 0.15 else "mittel"
        if typ == "text" and rng.random() < 0.25:
            art = "mittel"
        e = {"name": f"sensor.z{i}_{typ}", "typ": typ, "art": art,
             "takt": rng.choice([20, 90, 400, 1800, 7200, 43200, 200000]),
             "fehler": rng.random() < 0.6, "marker": rng.random() < 0.5}
        # Ausfälle nur über die Markierung im Sensor selbst (Lücken-Modus NULL/markieren ohne Fehler-Entität)
        e["nur_marker"] = not e["fehler"] and rng.random() < 0.4
        e["marker"] = e["marker"] or e["nur_marker"]
        ents.append(e)
        aus = (fenster(rng.randint(1, 6), 120, (14 if lang or rng.random() < 0.3 else 3) * 86400)
               if e["fehler"] or e["nur_marker"] else [])
        e["ausfaelle"] = aus
        t = t0 + timedelta(seconds=rng.uniform(0, e["takt"]))
        wert = rng.uniform(-50, 3000)
        belegt = set()                              # Zeitstempel dieser Entität (für Texte)
        while t < t1:
            tt = raster_nah(t)
            # Zwei VERSCHIEDENE Texte in derselben Mikrosekunde kann Home Assistant nicht liefern;
            # sie entstehen hier nur durch das Verschieben auf Rastergrenzen (nur mit --gleichstand).
            doppelt = typ in ("text", "misch") and not gleichstand and tt in belegt
            if t0 <= tt < t1 and not in_fenster(tt, ha_aus) and not in_fenster(tt, aus) and not doppelt:
                belegt.add(tt)
                if typ == "misch" and rng.random() < 0.35:
                    ereignisse.append((tt, e["name"], None, rng.choice(["low", "Fehler 7", "aus"])))
                elif typ in ("mess", "misch"):
                    wert = round(wert + rng.gauss(0, 30), 3)
                    if rng.random() < 0.01:
                        wert = rng.choice([0.0, -0.0, 1e9, -12345.678, 1e-7])
                    ereignisse.append((tt, e["name"], wert, None))
                elif typ == "zaehler":
                    wert = 0.0 if rng.random() < 0.003 else round(abs(wert) + rng.uniform(0, 2), 3)
                    ereignisse.append((tt, e["name"], wert, None))
                else:
                    ereignisse.append((tt, e["name"], None, rng.choice(["on", "off", "heat", "idle", "Störung <b>"])))
                if rng.random() < 0.004:            # zweiter Eintrag zum selben Zeitstempel (bei Text: dieselbe Zeile doppelt)
                    ereignisse.append((tt, e["name"], round(rng.uniform(-5, 5), 3), None) if typ not in ("text", "misch") else ereignisse[-1])
            t += timedelta(seconds=max(0.001, rng.expovariate(1 / e["takt"])))
        for a, b in aus:                            # Ausfall: Fehler-Entität, wahlweise Markierung, Rückkehr mit Wert
            if in_fenster(a, ha_aus) or in_fenster(b, ha_aus):
                continue
            if e["fehler"]:
                ereignisse.append((a, e["name"] + "#f1g", float(rng.choice([1, 2, 3])), None))
                if rng.random() < 0.3 and (b - a).total_seconds() > 60:   # Zustand wechselt im Ausfall
                    ereignisse.append((a + (b - a) * rng.uniform(0.1, 0.9), e["name"] + "#f1g", float(rng.choice([1, 2, 3])), None))
                ereignisse.append((b, e["name"] + "#f1g", 0.0, None))
            if e["marker"]:
                ereignisse.append((a, e["name"], None, None))
                # 0.1.51, nur mit --gleichstand: gültiger Eintrag in derselben Mikrosekunde wie die Markierung
                # (kann HA nicht liefern, ein eigener Import schon) – dann gilt der gültige Eintrag
                if gleichstand and rng.random() < 0.3:
                    ereignisse.append((a, e["name"], None, "idle") if typ == "text" else (a, e["name"], round(rng.uniform(0, 500), 3), None))
                # Lücken-Modus „NULL“: jede weitere ungültige Meldung im Ausfall ist wieder eine Markierung
                for _ in range(rng.choice([0, 0, 1, 3])):
                    tm = a + (b - a) * rng.uniform(0.05, 0.95)
                    ereignisse.append((tm, e["name"], None, None))
                    # Mitten im Ausfall nur ohne Fehler-Entität: Die Integration setzt die Fehler-Entität mit
                    # jedem gültigen Wert zurück – ein gültiger Wert, während sie weiter einen Ausfall meldet,
                    # kommt von ihr nicht (und ist eine bekannte Grenze, siehe README).
                    if gleichstand and not e["fehler"] and rng.random() < 0.15:
                        ereignisse.append((tm, e["name"], None, "idle") if typ == "text" else (tm, e["name"], round(rng.uniform(0, 500), 3), None))
            if typ == "text" or typ == "misch" and rng.random() < 0.3:
                if gleichstand or b not in belegt:
                    ereignisse.append((b, e["name"], None, "on"))
            else:
                ereignisse.append((b, e["name"], round(rng.uniform(0, 500), 3), None))
    if ohne_marker:                                 # Lücken-Modus „verwerfen“: ungültige Meldungen kommen gar nicht an
        ereignisse = [x for x in ereignisse if x[2] is not None or x[3] is not None]
        for e in ents:
            e["marker"] = e["nur_marker"] = False
    ereignisse.sort(key=lambda x: (x[0], x[1]))
    welt = {"ents": ents, "ereignisse": ereignisse, "ha_aus": ha_aus, "db_aus": db_aus,
            "archiv": erzeuge_archiv(rng, ents, t0, dauer)}
    if nachzuegler or roh_behalten:
        # Eigener Zufallsstrom für die Zusätze (0.1.51): ohne sie bleibt der Lauf eines Seeds, wie er war
        rs = random.Random(rng.getrandbits(64))
        if roh_behalten:
            # „Rohdaten behalten“ für einige Entitäten, bevorzugt solche mit Markierungen
            wahl = [e["name"] for e in ents if rs.random() < (0.6 if e["marker"] else 0.25)]
            welt["roh_behalten"] = wahl or [ents[0]["name"]]
        if nachzuegler:
            nachzuegler_waehlen(rs, welt, t1)
    return welt


def erzeuge_archiv(rng: random.Random, ents: list, t0: datetime, dauer: float) -> list:
    """Altdaten vor dem Start: Stundenwerte je Entität, in mehreren Importen (auch später, auch doppelt,
    auch mit Zeilen, die der Server ablehnen muss). Liste von (Anteil der Laufzeit, Zeilen);
    Zeile = (name_oder_None, zeit, summe, anzahl, letzter, text)."""
    tage = rng.choice([0, 20, 60, 200, 420])
    if not tage:
        return []
    h0 = datetime.fromtimestamp((t0.timestamp() // 3600) * 3600, UTC)      # volle Stunde <= Start
    n_imp = rng.randint(1, 4)
    importe = [[] for _ in range(n_imp)]
    for e in ents:
        if rng.random() < 0.25:
            continue
        dichte = rng.choice([1.0, 0.9, 0.5, 0.1])
        beginn = rng.uniform(0.0, 0.7) * tage * 24                         # Entität gibt es erst später
        ende = 0 if rng.random() < 0.8 else rng.uniform(1, 72)             # ... oder sie endet vor dem Start
        wert = rng.uniform(-50, 3000)
        for k in range(tage * 24, 0, -1):                                  # k Stunden vor h0
            if k > tage * 24 - beginn or k <= ende or rng.random() > dichte:
                continue
            z = h0 - timedelta(hours=k)
            if e["typ"] == "text" or e["typ"] == "misch" and rng.random() < 0.3:
                zeile = (e["name"], z, None, 0, None, rng.choice(["on", "off", "heat", "idle"]))
            else:
                n = rng.randint(1, 40)
                wert = round(abs(wert) + rng.uniform(0, 5), 3) if e["typ"] == "zaehler" else round(wert + rng.gauss(0, 30), 3)
                zeile = (e["name"], z, round(wert * n + rng.uniform(-n, n), 3), n, wert,
                         rng.choice(["low", "aus"]) if e["typ"] == "misch" and rng.random() < 0.4 else None)
            importe[rng.randrange(n_imp)].append(zeile)
    out = []
    frueher: list = []
    for i, zeilen in enumerate(importe):
        rng.shuffle(zeilen)
        extra = []
        for z in rng.sample(frueher, min(len(frueher), 40)):               # schon Vorhandenes noch einmal, mit anderem Wert
            # (Zahl bleibt Zahl, Text bleibt Text: Entitäten, die beides mischen, sind hier nicht Gegenstand)
            extra.append((z[0], z[1], 777.0, 3, 259.0, None) if z[5] is None else (z[0], z[1], None, 0, None, "anders"))
        for z in rng.sample(zeilen, min(len(zeilen), 15)):
            extra.append(z)                                                # dieselbe Zeile doppelt im selben Import
            extra.append((z[0], z[1] + timedelta(minutes=17), 1.0, 1, 1.0, None))      # keine ganze Stunde
            extra.append((None, z[1], 1.0, 1, 1.0, None))                  # unbekannte Entität
        if ents:
            name = ents[0]["name"]
            extra += [(name, h0, 5.0, 1, 5.0, None),                        # Stunde reicht über den Start hinaus
                      (name, h0 + timedelta(hours=30), 5.0, 1, 5.0, None),  # liegt ganz nach dem Start
                      (name, h0 - timedelta(hours=tage * 24 + 5), None, None, None, None)]   # ganz leer
        frueher += zeilen
        zeilen = zeilen + extra
        rng.shuffle(zeilen)
        out.append((0.0 if i == 0 else rng.uniform(0.02, 0.7), zeilen))
    out.sort(key=lambda x: x[0])
    return out


# ------------------------------------------------------------------------------------------ Lauf
class Lauf:
    def __init__(self, a, welt: dict | None = None):
        self.a = a
        self.welt_fest = welt                # gezielte Fälle (gezielt.py) bringen ihre Welt mit
        self.nachher = None                  # gezielte Fälle: eigene Prüfung am Ende (async, bekommt den Lauf)
        self.rng = random.Random(a.seed)
        self.uhr = Uhr(a.uhr)
        self.t0 = datetime.fromisoformat(a.start).replace(tzinfo=UTC)
        self.t1 = self.t0 + timedelta(days=a.tage)
        self.schritt = timedelta(minutes=a.schritt)
        self.db = f"z_{a.seed}"
        self.befunde: list[dict] = []
        self.meldungen: list[str] = []
        self.zaehler = {"schritte": 0, "zeilen": 0, "lieferungen": 0, "pruefpunkte": 0, "vergleiche": 0, "abfragen": 0}
        self.zm_alt: dict[str, datetime] = {}  # Umstieg: bis hierhin sind die Zeitmittel mit den alten Fassungen gerechnet

    def befund(self, art: str, was: str, **mehr) -> None:
        if len(self.befunde) < 400:
            self.befunde.append({"art": art, "zeit": self.uhr.jetzt.isoformat() if self.uhr.jetzt else None, "was": was[:900], **mehr})

    async def job(self, name: str) -> None:
        """Einen Job laufen lassen; Abbrüche und Warnungen sind Befunde (zu klären, nicht zu verschlucken)."""
        vorher = len(self.meldungen)
        try:
            if name in self.jobs:
                await self.con.execute(f"CALL run_job({self.jobs[name]})")
            else:
                await self.con.execute(f"CALL {SCHEMA}.{name}(0, '{{\"schema\": \"{SCHEMA}\"}}'::jsonb)")
        except asyncpg.PostgresError as e:
            self.befund("job_abbruch", f"{name}: {e}", job=name)
        zuletzt = self.geliefert[-1][0] if getattr(self, "geliefert", None) else None
        for m in self.meldungen[vorher:]:
            if "Der jüngste Wert ist von" in m and zuletzt is not None and zuletzt < self.uhr.jetzt - timedelta(days=1):
                self.zaehler["aufraeumen_wartet"] = self.zaehler.get("aufraeumen_wartet", 0) + 1       # 861: genau dafür gedacht
                continue
            if "WARNING" in m and "noch leer" not in m and "noch nicht berechnet" not in m:
                self.befund("job_warnung", f"{name}: {m}", job=name)

    async def start(self) -> None:
        a = self.a
        self.uhr.setze(self.t0)
        einrichten(a.port, self.db, a.zone, a.sql_bis)
        self.schema = SCHEMA
        if getattr(a, "board", False):
            board_einrichten(a.port, self.db)
        if getattr(a, "schnell", False):
            schnell_einrichten(a.port, self.db)
        self.con = await asyncpg.connect(host="127.0.0.1", port=a.port, user="postgres", database=self.db,
                                         server_settings={"search_path": f"{SCHEMA},public"})
        self.con.add_log_listener(lambda c, m: self.meldungen.append(f"{m.severity}: {m.message}"))
        jetzt = await self.con.fetchval("SELECT now()")
        if abs((jetzt - self.t0).total_seconds()) > 1:
            raise RuntimeError(f"Die Uhr des Clusters lässt sich nicht stellen: now() = {jetzt}, erwartet {self.t0}")
        self.stabil = bool(getattr(a, "stabil", False))
        self.vor_umstieg = self.stabil       # bis zum Umstieg liefert die Simulation wie die stabile 0.1.22
        self.f_offen: dict[str, float] = {}  # stabil: Ausfälle, die vor dem Umstieg begannen und noch laufen
        await self.jobs_lesen()
        fehlt = {"refresh_stufe_15", "refresh_stufe_60", "refresh_stufe_tag", "lzs_zeitmittel", "lzs_aufraeumen", "lzs_archiv_tag", "lieferung_aufraeumen"} - set(self.jobs)
        if self.stabil:
            fehlt.discard("lzs_archiv_tag")  # kommt erst mit 016
        if fehlt or sum(k.startswith("kompr_") for k in self.jobs) < 5:
            raise RuntimeError(f"Jobs nicht gefunden: {sorted(fehlt)} (vorhanden {sorted(self.jobs)})")
        self.welt = self.welt_fest or erzeuge(self.rng, self.t0, self.t1, a.lang, a.gleichstand,
                                              getattr(a, "ohne_marker", False) or self.stabil, getattr(a, "nachzuegler", False),
                                              getattr(a, "roh_behalten", False), getattr(a, "gemischt", False))
        self.ids = {}
        for e in self.welt["ents"]:
            self.ids[e["name"]] = (await self.con.fetchrow("SELECT * FROM register_entitaet($1, $2, $3)", e["name"], "W", e["art"]))["e_id"]
            if e["fehler"] and not self.stabil:   # stabil: Fehler-Entitäten gibt es erst nach dem Umstieg
                self.ids[e["name"] + "#f1g"] = (await self.con.fetchrow("SELECT * FROM register_entitaet($1, NULL, NULL)", e["name"] + "#f1g"))["e_id"]
        self.echt = None
        if getattr(a, "echt", False):
            # 0.1.65: liefern wie die Integration (db.py: Anmelden, Kontrolle, letzter_wert, Ausfall-Beginn) statt mit COPY
            sys.path.insert(0, str(PROJEKT_SQL.parent))
            from custom_components.lzs import db as lzs_db
            self.lzs_db = lzs_db
            self.echt = lzs_db.Datenbank(lzs_db.Verbindungsdaten("127.0.0.1", a.port, self.db, "postgres", "", SCHEMA, "aus"), "zufall")
            await self.echt.verbinden()
            await self.echt.schema_pruefen()
        await self._start_rest()

    async def jobs_lesen(self) -> None:
        """Jobs nicht vom Planer starten lassen – sie laufen hier von Hand zu ihren Zeiten.
        Nach einem Umstieg noch einmal: neue Jobs (lzs_archiv_tag aus 016) kommen dazu."""
        self.jobs = {}
        for r in await self.con.fetch(
                """SELECT j.id AS job_id, j.proc_name,
                          coalesce(ca.user_view_name, h.table_name) AS ziel
                   FROM _timescaledb_config.bgw_job j
                   LEFT JOIN _timescaledb_catalog.continuous_agg ca
                          ON ca.mat_hypertable_id = coalesce((j.config ->> 'mat_hypertable_id')::int, (j.config ->> 'hypertable_id')::int)
                   LEFT JOIN _timescaledb_catalog.hypertable h
                          ON h.id = coalesce((j.config ->> 'mat_hypertable_id')::int, (j.config ->> 'hypertable_id')::int)
                   WHERE j.id >= 1000"""):
            await self.con.execute("SELECT alter_job($1, scheduled => false)", r["job_id"])
            if r["proc_name"] == "policy_refresh_continuous_aggregate":
                self.jobs["refresh_" + r["ziel"]] = r["job_id"]
            elif r["proc_name"] == "policy_compression":
                self.jobs["kompr_" + r["ziel"]] = r["job_id"]
            else:
                self.jobs[r["proc_name"]] = r["job_id"]

    async def _start_rest(self) -> None:
        self.arten = {e["name"]: e["art"] for e in self.welt["ents"]}
        self.start_neu = await self.con.fetchval("SELECT start_neu()")
        self.zeiger = 0                      # nächstes noch nicht geliefertes Ereignis
        self.geliefert: list[tuple] = []     # alles, was der Server je bekommen hat (die Wahrheit für die zweite Rechnung)
        self.lebend: list[tuple] = []        # Lebenszeichen (von, bis)
        self.lebend_bis = self.t0
        self.stau: list[tuple] = []
        self.archiv: dict = {}               # (e_id, stunde) -> (summe, anzahl, letzter, text): was im Archiv stehen muss
        self.archiv_offen = list(self.welt["archiv"])
        # 0.1.51: Nachzügler (Lieferzeit, Eintrag) und Entitäten mit „Rohdaten behalten“
        self.spaet = sorted(self.welt.get("spaet", []), key=lambda x: x[0])
        self.behalten = set(self.welt.get("roh_behalten", []))
        if self.behalten:
            await self.con.execute("SELECT setze_roh_behalten($1::text[], true)", sorted(self.behalten))
        self.zaehler["nachzuegler"] = 0
        self.zaehler["behalten"] = len(self.behalten)
        self.punkte = sorted(self.welt.get("punkte", []), key=lambda x: x[0])

    async def archiv_importe(self, jetzt: datetime) -> None:
        """Fällige Altdaten-Importe einspielen und mitschreiben, was der Server davon annehmen muss."""
        anteil = (jetzt - self.t0) / (self.t1 - self.t0)
        if self.vor_umstieg:
            # stabil, Schema 12: archiv_importieren gibt es noch nicht. Der erste Import (Anteil 0) steht für die
            # Übernahme der Altdaten beim Einrichten (800 schreibt direkt in archiv_stunde und rechnet die
            # Tageswerte einmal ganz); alle späteren warten auf den Umstieg.
            if self.archiv_offen and self.archiv_offen[0][0] == 0.0:
                _, zeilen = self.archiv_offen.pop(0)
                rein = []
                for name, z, su, n, lz, tx in zeilen:
                    eid = self.ids.get(name) if name else None
                    if (eid is None or z.minute or z.second or z.microsecond or z + timedelta(hours=1) > self.start_neu
                            or (su is None and lz is None and tx is None) or (eid, z) in self.archiv):
                        continue
                    self.archiv[(eid, z)] = (su, n or 0, lz, tx)
                    rein.append((z, eid, su, n or 0, lz, tx, "ltss_60"))
                if rein:
                    await self.con.copy_records_to_table("archiv_stunde", schema_name=SCHEMA, records=rein,
                                                         columns=["zeit", "entitaet_id", "summe", "anzahl", "letzter", "letzter_text", "quelle"])
                    await self.con.execute("CALL refresh_continuous_aggregate('archiv_tag', NULL, NULL)")
                self.zaehler["archiv"] = self.zaehler.get("archiv", 0) + len(rein)
                self.zaehler["archiv_direkt"] = len(rein)
            return
        while self.archiv_offen and self.archiv_offen[0][0] <= anteil:
            _, zeilen = self.archiv_offen.pop(0)
            soll = 0
            for name, z, su, n, lz, tx in zeilen:
                eid = self.ids.get(name) if name else None
                if (eid is None or z.minute or z.second or z.microsecond or z + timedelta(hours=1) > self.start_neu
                        or (su is None and lz is None and tx is None) or (eid, z) in self.archiv):
                    continue
                self.archiv[(eid, z)] = (su, n or 0, lz, tx)
                soll += 1
            ist = await self.con.fetchval(
                "SELECT archiv_importieren($1::int[], $2::timestamptz[], $3::float8[], $4::bigint[], $5::float8[], $6::text[], 'zufall')",
                [self.ids.get(x[0], 999999) if x[0] else 999999 for x in zeilen], [x[1] for x in zeilen],
                [x[2] for x in zeilen], [x[3] for x in zeilen], [x[4] for x in zeilen], [x[5] for x in zeilen])
            self.zaehler["archiv"] = self.zaehler.get("archiv", 0) + soll
            if ist != soll:
                self.befund("archiv_anzahl", f"archiv_importieren nahm {ist} Zeilen an, erwartet {soll} (von {len(zeilen)})")

    def _in(self, t, fs):
        return any(a <= t < b for a, b in fs)

    async def liefern(self, jetzt: datetime) -> None:
        """Was HA bis jetzt erfasst hat, geht an den Server – außer der db-server ist gerade weg (dann Stau)."""
        ev = self.welt["ereignisse"]
        neu = []
        while self.zeiger < len(ev) and ev[self.zeiger][0] < jetzt:
            x = ev[self.zeiger]
            self.zeiger += 1
            if self.vor_umstieg and x[1].endswith("#f1g"):
                # 0.1.22 schreibt keine Fehler-Entitäten; gemerkt wird nur, ob der Ausfall beim Umstieg noch läuft
                if x[2] and x[2] > 0:
                    self.f_offen[x[1]] = x[2]
                else:
                    self.f_offen.pop(x[1], None)
                self.zaehler["f1g_vor_umstieg"] = self.zaehler.get("f1g_vor_umstieg", 0) + 1
                continue
            neu.append(x)
        while self.spaet and self.spaet[0][0] < jetzt:      # Nachzügler: erst jetzt fällig, Zeitstempel von früher
            neu.append(self.spaet.pop(0)[1])
            self.zaehler["nachzuegler"] += 1
        self.stau.extend(neu)
        if self._in(jetzt, self.welt["db_aus"]):
            return
        await self.archiv_importe(jetzt)
        ha_laeuft = not self._in(jetzt, self.welt["ha_aus"])
        if self.stau:
            zeilen = [(t, self.ids[n], z, tx, None) for t, n, z, tx in self.stau]
            if self.echt is not None:
                # in Stücken wie aus der Warteschlange (dort je Minute ein Paket), zeitlich sortiert
                zeilen.sort(key=lambda z: z[0])
                stueck = self.rng.choice([50, 400, 3000, 20000])
                for i in range(0, len(zeilen), stueck):
                    await self.echt.liefern(self.lzs_db.Lieferung(zeilen[i:i + stueck], id=uuid.UUID(int=self.rng.getrandbits(128))))
            else:
                async with self.con.transaction():
                    await self.con.execute(
                        "INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) VALUES ($1,$2,$3,$4,$5,$4,$5,'zufall')",
                        uuid.UUID(int=self.rng.getrandbits(128)), min(z[0] for z in zeilen), max(z[0] for z in zeilen), len(zeilen),
                        float(sum(z[2] or 0 for z in zeilen)))
                    await self.con.copy_records_to_table("messung", schema_name=SCHEMA, records=zeilen,
                                                         columns=["zeit", "entitaet_id", "wert_num", "wert_text", "attribut_id"])
            self.geliefert.extend(self.stau)
            self.zaehler["zeilen"] += len(zeilen)
            self.zaehler["lieferungen"] += 1
            self.stau = []
        if ha_laeuft and not self.vor_umstieg:     # stabil: 0.1.22 sendet keine Lebenszeichen
            # Lebenszeichen: HA lief seit dem letzten bis jetzt. Nach einer Zeit ohne HA beginnt es beim Start von HA.
            von = self.lebend_bis
            for a, b in self.welt["ha_aus"]:
                if von <= a < jetzt or a <= von < b:
                    von = max(von, b)
            if von < jetzt:
                await self.con.execute(
                    "INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) VALUES ($1,$2,$3,0,0,0,0,'zufall')",
                    uuid.UUID(int=self.rng.getrandbits(128)), von, jetzt)
                self.lebend.append((von, jetzt))
                self.lebend_bis = jetzt

    async def jobs_laufen(self, jetzt: datetime, n: int) -> None:
        """Die Jobs dieses Schritts in zufälliger Reihenfolge – wie beim Planer, der keine feste Reihenfolge kennt."""
        faellig = ["refresh_stufe_15", "lzs_zeitmittel"]
        je_h = max(1, round(3600 / self.schritt.total_seconds()))
        if n % je_h == 0:
            faellig += ["refresh_stufe_60"] + ([] if self.vor_umstieg else ["lzs_archiv_tag"])
        if n % (je_h * 12) == 3:
            faellig += [k for k in self.jobs if k.startswith("kompr_")]
        if n % (je_h * 24) == 5:
            faellig += ["refresh_stufe_tag", "lzs_aufraeumen", "lieferung_aufraeumen"]
        self.rng.shuffle(faellig)
        for j in faellig:
            await self.job(j)

    async def einschwingen(self) -> None:
        """Vor einem Prüfpunkt: verdichten und Zeitmittel nachziehen, bis nichts mehr aussteht."""
        for j in ("refresh_stufe_15", "refresh_stufe_60", "refresh_stufe_tag"):
            await self.job(j)
        for _ in range(40):
            vor = await self.con.fetch("SELECT name, wert FROM einstellung WHERE name LIKE 'zm\\_%' ORDER BY 1")
            await self.job("lzs_zeitmittel")
            if vor == await self.con.fetch("SELECT name, wert FROM einstellung WHERE name LIKE 'zm\\_%' ORDER BY 1"):
                break
        else:
            self.befund("zeitmittel_holt_nicht_auf", "lzs_zeitmittel kommt nach 40 Läufen nicht zur Ruhe")
        for _ in range(40):                  # Tageswerte des Archivs (Etappen von 31 Tagen)
            if not await self.con.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'archiv\\_tag\\_%'"):
                break
            await self.job("lzs_archiv_tag")
        else:
            self.befund("archiv_tag_holt_nicht_auf", "lzs_archiv_tag kommt nach 40 Läufen nicht zur Ruhe")

    async def umstieg(self, jetzt: datetime) -> None:
        """Die fehlenden SQL-Skripte auf dem laufenden Schema nachspielen – wie auf einem Server, der schon Daten hat.
        Zeitmittel, die bis hierhin gerechnet sind, stammen aus den alten Fassungen und bleiben, wie sie sind.
        Mit --sql-aus (älterer Stand der Skripte) kommen ab hier die Skripte des Projekts: ohne --sql-bis wird 018
        erneut eingespielt – so steigt eine Installation mit dem 018 aus 0.1.50 auf das korrigierte um."""
        nach = self.a.sql_bis
        if getattr(self.a, "sql_aus", None):
            global SQL
            SQL = PROJEKT_SQL
            nach = min(nach, 17)
        protokoll: dict = {}
        da = nachspielen(self.a.port, self.db, nach, protokoll)
        self.zaehler["umstieg_skripte"] = protokoll
        for name, pr in protokoll.items():
            for wz in pr["warnungen"]:
                self.befund("umstieg_warnung", f"{name}: {wz}")
        if not da:
            raise RuntimeError("Umstieg ohne nachzuspielende Skripte (--sql-bis fehlt?)")
        for r in await self.con.fetch("SELECT id FROM _timescaledb_config.bgw_job WHERE id >= 1000"):
            await self.con.execute("SELECT alter_job($1, scheduled => false)", r["id"])
        if self.stabil:
            await self.jobs_lesen()
            if "lzs_archiv_tag" not in self.jobs:
                raise RuntimeError("Umstieg: Job lzs_archiv_tag fehlt nach 016")
            self.zaehler["umstieg_version"] = await self.con.fetchval("SELECT max(version) FROM schema_version")
            # ab jetzt die neue Integration: Fehler-Entitäten, Lebenszeichen, Importe über archiv_importieren
            for e in self.welt["ents"]:
                if e["fehler"]:
                    self.ids[e["name"] + "#f1g"] = (await self.con.fetchrow("SELECT * FROM register_entitaet($1, NULL, NULL)", e["name"] + "#f1g"))["e_id"]
            for name, code in sorted(self.f_offen.items()):
                self.stau.append((jetzt, name, code, None))      # beim Start steht der Sensor noch im Ausfall
            self.zaehler["f1g_offen_beim_umstieg"] = len(self.f_offen)
            self.f_offen = {}
            self.lebend_bis = jetzt
            self.vor_umstieg = False
        for r in await self.con.fetch("SELECT name, wert::timestamptz AS wert FROM einstellung WHERE name IN ('zm_15','zm_60','zm_tag')"):
            self.zm_alt[r["name"][3:]] = r["wert"]
        self.zaehler["umstieg"] = f"{jetzt.isoformat()}: {', '.join(da)}"

    async def lauf(self) -> None:
        await self.start()
        je_tag = int(86400 / self.schritt.total_seconds())
        naechster = self.rng.randint(je_tag, 4 * je_tag)
        jetzt, n = self.t0, 0
        t_real = time.time()
        um = getattr(self.a, "umstieg", None)
        um_n = max(1, int(um * je_tag)) if um is not None else None     # Schritt, ab dem umgestiegen wird
        while jetzt < self.t1:
            jetzt += self.schritt
            n += 1
            self.uhr.setze(jetzt)
            await self.liefern(jetzt)
            await self.jobs_laufen(jetzt, n)
            self.zaehler["schritte"] = n
            if um_n is not None and n >= um_n and not self._in(jetzt, self.welt["db_aus"]):
                await self.umstieg(jetzt)
                um_n = None
            if n >= naechster or jetzt >= self.t1:
                naechster = n + self.rng.randint(je_tag, 6 * je_tag)
                if um_n is not None:
                    pass                         # vor dem Umstieg gilt der alte Stand: geprüft wird danach
                elif not self._in(jetzt, self.welt["db_aus"]):
                    await self.einschwingen()
                    await pruefung.pruefpunkt(self, jetzt)
                    if getattr(self.a, "board", False):
                        await pruefung_board.pruefpunkt(self, pruefung.Wahrheit(self), jetzt)
                    if getattr(self.a, "schnell", False):
                        await pruefung_board.alt_gegen_neu(self, jetzt)
                    self.zaehler["pruefpunkte"] += 1
            # gezielte Fälle: eigene Prüfung mitten im Lauf (welt["punkte"] = [(Zeit, async Funktion(lauf))])
            while self.punkte and self.punkte[0][0] <= jetzt and not self._in(jetzt, self.welt["db_aus"]):
                await self.einschwingen()
                await self.punkte.pop(0)[1](self)
            if self.a.fortschritt and n % (je_tag * 5) == 0:
                Path(self.a.aus + ".stand").write_text(
                    f"Tag {n // je_tag}/{self.a.tage}, {self.zaehler}, {len(self.befunde)} Befunde, {int(time.time() - t_real)} s\n")
        try:
            if self.nachher:
                await self.nachher(self)
        finally:
            await self.con.close()
            if self.echt is not None:
                await self.echt.schliessen()
        if not self.a.behalten and not self.befunde:
            psql(self.a.port, "postgres", "-c", f"DROP DATABASE IF EXISTS {self.db}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--start", default="2026-10-08T00:00:00", help="Beginn der simulierten Zeit (UTC)")
    p.add_argument("--tage", type=int, default=45)
    p.add_argument("--schritt", type=int, default=60, help="Minuten je Schritt (15 oder 60)")
    p.add_argument("--port", type=int, default=5434)
    p.add_argument("--uhr", default=None, help="Uhr-Datei des Clusters (FAKETIME_TIMESTAMP_FILE); ohne Angabe $LZS_ZUFALL_UHR_<port>")
    p.add_argument("--zone", default="Europe/Berlin", help="Zeitzone des Servers (ALTER DATABASE SET timezone)")
    p.add_argument("--abfragen", type=int, default=40, help="Zufallsabfragen an werte() je Prüfpunkt")
    p.add_argument("--lang", action="store_true", help="auch Ausfälle des db-servers über 9 Tage (außerhalb der Auslegung)")
    p.add_argument("--gleichstand", action="store_true",
                   help="auch zwei verschiedene Texte in derselben Mikrosekunde (kann HA nicht liefern)")
    p.add_argument("--sql-bis", type=int, default=999, dest="sql_bis",
                   help="nur SQL-Skripte bis zu dieser Nummer einspielen (Gegenprobe gegen den Stand davor)")
    p.add_argument("--umstieg", type=float, default=None,
                   help="Tag (ab Start), an dem die Skripte nach --sql-bis auf dem laufenden Schema nachgespielt werden")
    p.add_argument("--stabil", action="store_true",
                   help="Umstieg der stabilen DB nachstellen (mit --sql-bis 12 --umstieg N): bis zum Umstieg wie die "
                        "Integration 0.1.22 – keine Fehler-Entitäten, keine Lebenszeichen, keine Markierungen, "
                        "Altdaten direkt ins Archiv (wie 800); danach der volle Stand")
    p.add_argument("--ohne-marker", action="store_true", dest="ohne_marker",
                   help="keine Ausfall-Markierungen im Sensor (Lücken-Modus „verwerfen“)")
    p.add_argument("--nachzuegler", action="store_true",
                   help="einzelne Einträge kommen Stunden bis Tage verspätet an (wie beim Import aus dem Recorder)")
    p.add_argument("--roh-behalten", action="store_true", dest="roh_behalten",
                   help="einige Entitäten mit „Rohdaten behalten“; ihre Rohansicht wird über die ganze Laufzeit geprüft")
    p.add_argument("--gemischt", action="store_true", help="dazu vier Entitäten, die abwechselnd Zahlen und Texte liefern")
    p.add_argument("--sql-aus", default=None, dest="sql_aus",
                   help="SQL-Skripte aus diesem Ordner statt aus dem Projekt (Gegenprobe gegen einen älteren Stand)")
    p.add_argument("--board", action="store_true", help="0.1.65: dazu Ausfall-Board, Notfall-Seite, Kennzahlen, Import-Vorschau (pruefung_board.py)")
    p.add_argument("--schnell", action="store_true", help="0.1.65: mit 862 (schneller lesen); an jedem Prüfpunkt zusätzlich alt gegen neu")
    p.add_argument("--echt", action="store_true", help="0.1.65: liefern über db.py der Integration statt mit COPY; dann wird auch „aktuell“ geprüft")
    p.add_argument("--aus", default="zufall.json")
    p.add_argument("--behalten", action="store_true", help="Datenbank nach dem Lauf nicht löschen")
    p.add_argument("--fortschritt", action="store_true")
    a = p.parse_args()
    if a.sql_aus:
        global SQL
        SQL = Path(a.sql_aus).resolve()
        if not (SQL / "018_markierungen.sql").exists() and a.sql_bis >= 18:
            p.error(f"--sql-aus: in {SQL} fehlt 018_markierungen.sql")
    if a.stabil and (a.umstieg is None or a.sql_bis >= 16 or a.nachzuegler or a.roh_behalten or a.gleichstand):
        p.error("--stabil: nur zusammen mit --sql-bis (unter 16) und --umstieg, ohne --nachzuegler/--roh-behalten/--gleichstand")
    a.uhr = a.uhr or os.environ.get(f"LZS_ZUFALL_UHR_{a.port}")
    if not a.uhr:
        p.error(f"--uhr fehlt (oder die Umgebungsvariable LZS_ZUFALL_UHR_{a.port})")
    l = Lauf(a)
    t = time.time()
    try:
        asyncio.run(l.lauf())
        abbruch = None
    except Exception as e:  # noqa: BLE001 - der Lauf selbst ist gescheitert: als Ergebnis festhalten
        abbruch = f"{type(e).__name__}: {e}"
    erg = {"seed": a.seed, "start": a.start, "tage": a.tage, "schritt": a.schritt, "zone": a.zone, "lang": a.lang,
           "gleichstand": a.gleichstand, "sql_bis": a.sql_bis, "umstieg": a.umstieg, "stabil": a.stabil, "ohne_marker": a.ohne_marker,
           "nachzuegler": a.nachzuegler, "roh_behalten": a.roh_behalten, "sql_aus": a.sql_aus, "board": a.board, "echt": a.echt, "schnell": a.schnell,
           "zaehler": l.zaehler, "abbruch": abbruch, "dauer_s": int(time.time() - t), "befunde": l.befunde}
    Path(a.aus).write_text(json.dumps(erg, indent=1, ensure_ascii=False, default=str))
    arten = {}
    for b in l.befunde:
        arten[b["art"]] = arten.get(b["art"], 0) + 1
    print(json.dumps({"seed": a.seed, "zaehler": l.zaehler, "abbruch": abbruch, "befunde": arten, "dauer_s": erg["dauer_s"]}, ensure_ascii=False))
    sys.exit(1 if (abbruch or l.befunde) else 0)


if __name__ == "__main__":
    main()
