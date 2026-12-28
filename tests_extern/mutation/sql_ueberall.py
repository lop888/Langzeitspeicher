"""Ein kleiner Fehler in jede Stelle der SQL-Funktionen: Fällt er auf? (Prüfung 26.12.2026, 0.1.65)

Wie fehler_ueberall.py für die Integration, hier für den db-server. Die Simulation (tests_extern/zufall) baut eine Datenbank mit allem,
was vorkommt: Ausfälle, Markierungen, Lücken, Nachzügler, behaltene Rohdaten, Altdaten, gestellte Uhr. Dann wird in eine Funktion ein
einzelner Fehler eingebaut (< statt <=, UND statt ODER, eine Bedingung weg, eine Anweisung weg …), und die zweite Rechnung
(pruefung.py, pruefung_board.py) muss ihn bemerken. Was sie nicht bemerkt, steht am Ende in der Liste: Entweder ändert der Fehler
nichts (gleichwertig), oder es fehlt ein Fall.

    LZS_ZUFALL_UHR_55440=/pfad/uhr python3 sql_ueberall.py --port 55440 --saat 1 [--nur werte,_luecken] [--aus ergebnis.json] [--jeder 1]

Lesende Funktionen: Fehler einbauen, prüfen, zurückrollen (eine Transaktion). Jobs: Kopie der Datenbank, ein paar simulierte Tage
weiterlaufen lassen, dann prüfen.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import pathlib
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone

HIER = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HIER.parent / "zufall"))
import asyncpg  # noqa: E402
import pruefung  # noqa: E402
import pruefung_board  # noqa: E402
import sim  # noqa: E402

LESEN = ["werte", "_luecken", "ltss_kompat", "_ausfaelle_alle", "ausfaelle", "ausfall_rangliste", "fehler_board_live", "_fehler_ausgenommen", "notfall_verlauf",
         "_kz_stand", "kz_wert", "_kz_da_schnell", "import_bestand", "entitaet_nummer", "tag_ende", "lieferung_24h"]
JOBS = ["_zeitmittel_rechnen", "lzs_zeitmittel", "_zm_raster", "_zm_ende", "lzs_aufraeumen", "_lzs_pruefen_und_grenze", "_marken_festschreiben", "_roh_behalten_sichern",
        "lieferung_aufraeumen", "_luecken_festschreiben", "archiv_importieren", "lzs_archiv_tag", "stufe_wasserstand", "register_entitaet"]


# ------------------------------------------------------------------ Fehler erzeugen

def zerlegen(text: str) -> list[tuple[str, int, int]]:
    """Wörter und Zeichen mit Position; Kommentare fallen weg, Zeichenketten bleiben ganz."""
    muster = re.compile(r"--[^\n]*|/\*.*?\*/|\$q\$|'(?:[^']|'')*'|\"[^\"]*\"|::|:=|=>|->>|->|<=|>=|<>|!=|\|\||\d+(?:\.\d+)?|[A-Za-z_][A-Za-z_0-9.]*|[^\s\w]", re.S)
    return [(m.group(0), m.start(), m.end()) for m in muster.finditer(text) if not m.group(0).startswith(("--", "/*"))]


ENDE_BEDINGUNG = {"AND", "OR", "GROUP", "ORDER", "UNION", "LIMIT", "WHERE", "THEN", "ELSE", "WHEN", "END", "HAVING", "WINDOW", "LOOP", "ON", "LEFT", "JOIN", "CROSS", "RETURNING", "OFFSET",
                  "RETURN", "SELECT", "EXCEPT"}


def fehler(text: str) -> list[tuple[int, str, str]]:
    """Alle Fassungen mit genau einem Fehler: (Zeile, was, neuer Text)."""
    t = zerlegen(text)
    aus: list[tuple[int, str, str]] = []

    def dazu(a: int, b: int, neu: str, was: str) -> None:
        zeile = text.count("\n", 0, a) + 1
        aus.append((zeile, was, text[:a] + neu + text[b:]))

    tausch = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "<>": "=", "least": "greatest", "greatest": "least", "min": "max", "max": "min", "lead": "lag", "lag": "lead", "DESC": "ASC",
              "ASC": "DESC", "bool_or": "bool_and", "true": "false", "false": "true", "OR": "AND", "sum": "max", "avg": "min"}
    klammer = 0
    for i, (w, a, b) in enumerate(t):
        vor, nach = (t[i - 1][0] if i else ""), (t[i + 1][0] if i + 1 < len(t) else "")
        um = text[max(0, a - 28):b + 28].replace("\n", " ")
        um = re.sub(r"\s+", " ", um)
        if w == "(":
            klammer += 1
        elif w == ")":
            klammer -= 1
        if w in tausch and not (w in ("min", "max", "sum", "avg", "least", "greatest", "lead", "lag", "bool_or") and nach != "("):
            dazu(a, b, tausch[w], f"{w} → {tausch[w]}: …{um}…")
        elif w == "=" and vor not in (":", "=") and nach != ">":
            dazu(a, b, "<>", f"= → <>: …{um}…")
        elif w in ("+", "-") and vor not in ("(", ",", "=", "<", ">", "<=", ">=", "THEN", "ELSE", "SELECT", "INTERVAL", "||", "*", "/", "") and nach != ">":
            dazu(a, b, "-" if w == "+" else "+", f"{w} umgedreht: …{um}…")
        elif w == "IS" and nach == "NOT" and t[i + 2][0] == "NULL":
            dazu(a, t[i + 2][2], "IS NULL", f"IS NOT NULL → IS NULL: …{um}…")
        elif w == "IS" and nach == "NULL":
            dazu(a, t[i + 1][2], "IS NOT NULL", f"IS NULL → IS NOT NULL: …{um}…")
        elif w == "EXISTS":
            if vor == "NOT":
                dazu(t[i - 1][1], b, "EXISTS", f"ohne NOT: …{um}…")
            else:
                dazu(a, b, "NOT EXISTS", f"NOT davor: …{um}…")
        elif w == "UNION":
            if nach == "ALL":
                dazu(a, t[i + 1][2], "UNION", f"UNION ALL → UNION: …{um}…")
            else:
                dazu(a, b, "UNION ALL", f"UNION → UNION ALL: …{um}…")
        elif w == "INTERVAL" and re.fullmatch(r"'\d+ \w+'", nach):
            n, einheit = nach.strip("'").split()
            dazu(t[i + 1][1], t[i + 1][2], f"'{int(n) + 1} {einheit}'", f"INTERVAL {nach} → {int(n) + 1}: …{um}…")
        elif re.fullmatch(r"\d+", w) and vor not in ("::",) and w not in ("8",):
            dazu(a, b, str(int(w) + 1), f"{w} → {int(w) + 1}: …{um}…")
        if w == "coalesce" and nach == "(":
            # auf die einzelnen Angaben verkürzen
            tiefe, teile, start, j = 0, [], t[i + 1][2], i + 1
            while j < len(t):
                x = t[j][0]
                tiefe += (x == "(") - (x == ")")
                if tiefe == 1 and x == ",":
                    teile.append((start, t[j][1]))
                    start = t[j][2]
                if tiefe == 0:
                    teile.append((start, t[j][1]))
                    break
                j += 1
            for k, (x, y) in enumerate(teile):
                dazu(a, t[j][2], f"({text[x:y].strip()})", f"coalesce nur Teil {k + 1}: …{um}…")
        if w in ("AND", "OR", "WHERE", "FILTER"):
            # Die Bedingung dahinter weglassen
            if w == "FILTER":
                tiefe, j = 0, i + 1
                while j < len(t):
                    tiefe += (t[j][0] == "(") - (t[j][0] == ")")
                    if tiefe == 0:
                        break
                    j += 1
                dazu(a, t[j][2], "", f"FILTER weg: …{um}…")
                continue
            tiefe, j, zwischen = 0, i + 1, False
            while j < len(t):
                x = t[j][0]
                if tiefe == 0 and (x == ")" or x == ";" or x.upper() in ENDE_BEDINGUNG and not (x == "AND" and zwischen)):
                    break
                if tiefe == 0 and x == "BETWEEN":
                    zwischen = True
                elif tiefe == 0 and x == "AND" and zwischen:
                    zwischen = False
                tiefe += (x == "(") - (x == ")")
                j += 1
            ende = t[j - 1][2] if j > i + 1 else b
            bed = re.sub(r"\s+", " ", text[t[i + 1][1]:ende])[:90] if i + 1 < len(t) else ""
            if w == "WHERE":
                dazu(t[i + 1][1], ende, "true", f"Bedingung weg: {bed}")
            else:
                dazu(a, ende, "", f"Bedingung weg: {bed}")
    # ganze Anweisungen (plpgsql) weglassen
    if re.search(r"^\s*(DECLARE|BEGIN)\b", text, re.M):
        rumpf = text.index("BEGIN")
        anw = [k for k, (w, a, _b) in enumerate(t) if a > rumpf]
        k, start = 0, None
        tiefe = 0
        for i in anw:
            w, a, b = t[i]
            tiefe += (w == "(") - (w == ")")
            vor = t[i - 1][0]
            if start is None and tiefe == 0 and vor in (";", "BEGIN", "THEN", "ELSE", "LOOP") and re.fullmatch(r"PERFORM|EXECUTE|DELETE|INSERT|UPDATE|CALL|COMMIT|v_\w+(\[.*)?|CONTINUE|EXIT|RETURN", w):
                start = a
                erstes = w
            elif start is not None and w == ";" and tiefe == 0:
                inhalt = re.sub(r"\s+", " ", text[start:a])[:100]
                if not inhalt.startswith("RETURN QUERY"):
                    aus.append((text.count("\n", 0, start) + 1, f"Anweisung weg: {inhalt}", text[:start] + "NULL" + text[a:]))
                start = None
    return aus


# ------------------------------------------------------------------ Welt

class Bemerkt(Exception):
    pass


class Lauf(sim.Lauf):
    """Die Simulation, schrittweise und mit Stand zum Zurückkehren."""

    streng = False

    def befund(self, art: str, was: str, **mehr) -> None:
        super().befund(art, was, **mehr)
        if self.streng:
            raise Bemerkt(f"{art}: {was[:200]}")

    async def schritte(self, n: int) -> None:
        for _ in range(n):
            self.jetzt_ += self.schritt
            self.nr += 1
            self.uhr.setze(self.jetzt_)
            await self.liefern(self.jetzt_)
            await self.jobs_laufen(self.jetzt_, self.nr)

    async def pruefen(self) -> None:
        await pruefung.pruefpunkt(self, self.jetzt_)
        await pruefung_board.pruefpunkt(self, getattr(self, "wahrheit_fest", None) or pruefung.Wahrheit(self), self.jetzt_)

    FELDER = ("zeiger", "geliefert", "lebend", "lebend_bis", "stau", "archiv", "archiv_offen", "spaet", "behalten", "zaehler", "f_offen", "jobs", "ids", "arten", "jetzt_", "nr",
              "start_neu", "vor_umstieg", "zm_alt", "punkte")

    def merken(self) -> dict:
        return {**{f: copy.copy(getattr(self, f)) for f in self.FELDER}, "rng": self.rng.getstate()}

    def zurueck(self, stand: dict) -> None:
        for f in self.FELDER:
            setattr(self, f, copy.copy(stand[f]))
        self.rng.setstate(stand["rng"])
        self.befunde, self.meldungen = [], []
        self.uhr.setze(self.jetzt_)


async def verbinden(lauf: Lauf, db: str) -> None:
    lauf.db = db
    for _ in range(40):
        try:
            lauf.con = await asyncpg.connect(host="127.0.0.1", port=lauf.a.port, user="postgres", database=db, server_settings={"search_path": f"{sim.SCHEMA},public"}, command_timeout=60)
            break
        except asyncpg.PostgresError:
            await asyncio.sleep(0.25)
    lauf.con.add_log_listener(lambda c, m: lauf.meldungen.append(f"{m.severity}: {m.message}"))


def kopie(port: int, neu: str, vorlage: str) -> None:
    sim.psql(port, "postgres", "-c", f"DROP DATABASE IF EXISTS {neu} WITH (FORCE)")
    for versuch in range(40):
        try:
            sim.psql(port, "postgres", "-c", f"ALTER DATABASE {vorlage} WITH ALLOW_CONNECTIONS false", "-c",
                     f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{vorlage}'", "-c", f"CREATE DATABASE {neu} TEMPLATE {vorlage}")
            return
        except RuntimeError:
            time.sleep(0.25)
    raise RuntimeError("Kopie der Datenbank gelingt nicht")


async def haupt(o) -> None:
    a = argparse.Namespace(seed=o.saat, port=o.port, uhr=o.uhr or os.environ.get(f"LZS_ZUFALL_UHR_{o.port}"), start=o.start, tage=o.tage + 8, schritt=60, sql_bis=999, zone="Europe/Berlin", abfragen=o.abfragen,
                           lang=False, gleichstand=True, umstieg=None, stabil=False, ohne_marker=False, nachzuegler=True, roh_behalten=True, gemischt=True, sql_aus=None, board=True,
                           schnell=True, echt=False, aus="", behalten=True, fortschritt=False)
    lauf = Lauf(a)
    lauf.jetzt_, lauf.nr = lauf.t0, 0
    beginn = time.monotonic()
    await lauf.start()
    await lauf.schritte(24 * o.tage)
    while lauf._in(lauf.jetzt_, lauf.welt["db_aus"]):
        await lauf.schritte(1)
    vor_jobs = lauf.merken()
    await lauf.con.close()
    kopie(o.port, "z_vorlage", lauf.db)
    kopie(o.port, "z_basis", "z_vorlage")
    await verbinden(lauf, "z_basis")
    await lauf.einschwingen()
    stand = lauf.merken()
    lauf.wahrheit_fest = pruefung.Wahrheit(lauf)
    await lauf.pruefen()
    if lauf.befunde:
        print("Schon ohne eingebauten Fehler Befunde:", json.dumps(lauf.befunde[:3], ensure_ascii=False)[:1500])
        return
    print(f"{time.monotonic() - beginn:.0f} s: Datenbank mit {len(lauf.geliefert)} Zeilen über {o.tage} Tage, {len(lauf.archiv)} Altdaten-Stunden, ohne Fehler kein Befund", flush=True)

    erg = {"gefangen": 0, "ungueltig": 0, "unbemerkt": [], "gesamt": 0, "je": {}}
    nur = [x for x in o.nur.split(",") if x]

    async def definition(name: str) -> tuple[str, str]:
        """(Text zum Verändern, Vorlage mit \x00 an seiner Stelle)"""
        sicht = await lauf.con.fetchval("SELECT pg_get_viewdef(c.oid) FROM pg_class c WHERE c.relkind = 'v' AND c.relname = $1 AND c.relnamespace = $2::regnamespace", name, sim.SCHEMA)
        if sicht:
            return sicht, f"CREATE OR REPLACE VIEW {sim.SCHEMA}.{name} AS \x00"
        zeilen = await lauf.con.fetch("SELECT p.prosrc, pg_get_functiondef(p.oid) AS d FROM pg_proc p WHERE p.proname = $1 AND p.pronamespace IN ($2::regnamespace, 'public'::regnamespace, ($2 || '_notfall')::regnamespace) "
                                      "ORDER BY length(p.prosrc) DESC LIMIT 1", name, sim.SCHEMA)
        return zeilen[0]["prosrc"], zeilen[0]["d"].replace(zeilen[0]["prosrc"], "\x00")

    async def lesend(name: str) -> None:
        text, vorlage = await definition(name)
        alle = [x for x in fehler(text) if x[0] >= o.ab_zeile][:: o.jeder]
        lauf.nur_abfragen = True
        for nr, (zeile, was, neu) in enumerate(alle, 1):
            lauf.zurueck(stand)
            lauf.rng = random.Random(o.saat * 1000 + 7)          # für jeden Fehler dieselben Abfragen
            erg["gesamt"] += 1
            tr = lauf.con.transaction()
            await tr.start()
            try:
                try:
                    await lauf.con.execute(vorlage.replace("\x00", neu))
                except asyncpg.PostgresError:
                    erg["ungueltig"] += 1
                    continue
                lauf.streng = True
                try:
                    # Kein statement_timeout: libfaketime verträgt die Zeitsignale dazu nicht, der Server stürzt damit ab (tests_extern/LIESMICH.txt).
                    # Hängt eine Abfrage, bricht asyncpg sie nach command_timeout ab
                    await lauf.pruefen()
                    # Bemerkt ihn wenigstens der Vergleich mit der Fassung aus 018? Dann fehlt der zweiten Rechnung etwas; sonst ändert er an
                    # diesen Daten nichts (gleichwertig, oder es fehlt ein Fall)
                    lauf.streng, art = False, "UNBEMERKT"
                    if name in ("werte", "_luecken", "ltss_kompat"):
                        for _ in range(2):
                            await pruefung_board.alt_gegen_neu(lauf, lauf.jetzt_)
                        art = "NUR IM VERGLEICH" if lauf.befunde else art
                    erg["unbemerkt"].append(f"{name}:{zeile}: {was}" + (" [nur im Vergleich]" if lauf.befunde else ""))
                    print(f"   {art} {name}:{zeile}: {was}"[:260], flush=True)
                except Exception:  # noqa: BLE001 – Befund oder Abbruch: beides fällt auf
                    erg["gefangen"] += 1
                finally:
                    lauf.streng = False
            finally:
                await tr.rollback()
            if nr % 50 == 0:
                print(f"{time.monotonic() - beginn:6.0f} s {name}: {nr} von {len(alle)}, {len(erg['unbemerkt'])} unbemerkt", flush=True)

    async def mit_jobs(name: str) -> None:
        text, vorlage = await definition(name)
        alle = fehler(text)[:: o.jeder]
        lauf.nur_abfragen, lauf.wahrheit_fest = False, None
        await lauf.con.close()
        for nr, (zeile, was, neu) in enumerate(alle, 1):
            kopie(o.port, "z_mut", "z_vorlage")
            lauf.zurueck(vor_jobs)
            await verbinden(lauf, "z_mut")
            erg["gesamt"] += 1
            try:
                try:
                    await lauf.con.execute(vorlage.replace("\x00", neu))
                except asyncpg.PostgresError:
                    erg["ungueltig"] += 1
                    continue
                lauf.streng = True
                try:
                    await lauf.schritte(o.weiter)
                    while lauf._in(lauf.jetzt_, lauf.welt["db_aus"]):
                        await lauf.schritte(1)
                    await lauf.einschwingen()
                    await lauf.pruefen()
                    erg["unbemerkt"].append(f"{name}:{zeile}: {was}")
                    print(f"   UNBEMERKT {name}:{zeile}: {was}"[:260], flush=True)
                except Exception:  # noqa: BLE001
                    erg["gefangen"] += 1
                finally:
                    lauf.streng = False
            finally:
                await lauf.con.close()
            if nr % 20 == 0:
                print(f"{time.monotonic() - beginn:6.0f} s {name}: {nr} von {len(alle)}, {len(erg['unbemerkt'])} unbemerkt", flush=True)
        await verbinden(lauf, "z_basis")

    for name, wie in [(n, lesend) for n in LESEN] + [(n, mit_jobs) for n in JOBS]:
        if nur and name not in nur:
            continue
        vorher = (erg["gesamt"], len(erg["unbemerkt"]))
        await wie(name)
        erg["je"][name] = {"eingebaut": erg["gesamt"] - vorher[0], "unbemerkt": len(erg["unbemerkt"]) - vorher[1]}
        print(f"{time.monotonic() - beginn:6.0f} s == {name}: {erg['je'][name]}", flush=True)
        if o.aus:
            pathlib.Path(o.aus).write_text(json.dumps(erg, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"FERTIG: {erg['gesamt']} Fehler eingebaut, {erg['ungueltig']} nicht lauffähig, {erg['gefangen']} bemerkt, {len(erg['unbemerkt'])} unbemerkt")
    await lauf.con.close()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=55440)
    p.add_argument("--uhr", default="")
    p.add_argument("--saat", type=int, default=1)
    p.add_argument("--start", default="2026-10-10T00:00:00")
    p.add_argument("--tage", type=int, default=14)
    p.add_argument("--weiter", type=int, default=60, help="Jobs: so viele Stunden nach dem Einbau weiterlaufen lassen")
    p.add_argument("--abfragen", type=int, default=120)
    p.add_argument("--nur", default="")
    p.add_argument("--jeder", type=int, default=1)
    p.add_argument("--ab-zeile", type=int, default=0, dest="ab_zeile", help="lesende Funktionen: erst ab dieser Zeile")
    p.add_argument("--aus", default="")
    p.add_argument("--zeigen", action="store_true", help="nur zählen, was eingebaut würde (Datei mit Funktionstext auf der Standardeingabe)")
    o = p.parse_args()
    if o.zeigen:
        for z, was, _ in fehler(sys.stdin.read()):
            print(z, was)
        return
    asyncio.run(haupt(o))


if __name__ == "__main__":
    main()
