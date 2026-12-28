"""Die zweite Rechnung: Was muss der Server liefern, wenn man nur die Liste aller je gelieferten Werte kennt?

Bewusst einfach und ohne Blick in den SQL-Code geschrieben – jede Regel steht so da, wie sie in README und
CHANGELOG beschrieben ist. Weicht der Server ab, ist einer von beiden falsch; das klärt der Mensch.
"""
from __future__ import annotations

import bisect
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
EPOCHE = datetime(1970, 1, 1, tzinfo=UTC)
US = timedelta(microseconds=1)


def us(t: datetime) -> int:
    return (t - EPOCHE) // US


def zeit(u: int) -> datetime:
    return EPOCHE + timedelta(microseconds=u)


def raster(u: int, stufe: str) -> int:
    """Beginn des Rasters, in dem der Zeitpunkt liegt (15 min, Stunde, Berliner Tag)."""
    if stufe == "15":
        return u - u % 900_000_000
    if stufe == "60":
        return u - u % 3_600_000_000
    lok = zeit(u).astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    return us(lok)


def raster_ende(r: int, stufe: str) -> int:
    if stufe == "15":
        return r + 900_000_000
    if stufe == "60":
        return r + 3_600_000_000
    lok = zeit(r).astimezone(BERLIN).replace(tzinfo=None) + timedelta(days=1)   # Wanduhr + 1 Tag (23, 24 oder 25 h)
    return us(lok.replace(tzinfo=BERLIN))


def nah(a, b, rel=1e-9, ab=1e-6) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if math.isnan(a) or math.isnan(b):
        return math.isnan(a) and math.isnan(b)
    return abs(a - b) <= max(ab, rel * max(abs(a), abs(b)))


def gleich(a: list, b: list) -> bool:
    """Zwei Ergebnisse von werte() (zeit, wert, text, status): gleich bis auf die letzte Stelle einer Summe."""
    return len(a) == len(b) and all(x[0] == y[0] and x[2:] == y[2:] and nah(x[1], y[1], rel=1e-12, ab=1e-9) for x, y in zip(a, b))


class Wahrheit:
    """Alles, was der Server bis jetzt bekommen hat, je Entität nach Zeit sortiert."""

    def __init__(self, lauf):
        self.ids = lauf.ids
        self.arten = lauf.arten
        self.je = defaultdict(list)              # name -> [(us, zahl, text)]
        for t, n, z, tx in lauf.geliefert:
            self.je[n].append((us(t), z, tx))
        for v in self.je.values():
            v.sort(key=lambda x: x[0])
        self.lebend = sorted((us(a), us(b)) for a, b in lauf.lebend)
        self.start_neu = us(lauf.start_neu)
        # Umstieg mitten im Lauf (sim.py --umstieg): Zeitmittel vor diesen Marken sind mit den alten Fassungen
        # gerechnet und bleiben so – sie werden nicht streng verglichen.
        self.zm_alt = {st: us(t) for st, t in getattr(lauf, "zm_alt", {}).items()}
        # Mehrere verschiedene Zahlen in derselben Mikrosekunde: Solange die Rohdaten da sind, gilt als Anfangswert
        # des nächsten Rasters die größte. Sind sie gelöscht (nach 10 Tagen), kommt der Anfangswert aus stufe_60 –
        # dort steht als letzter Wert eine der Zahlen, welche, ist nicht festgelegt (last() der Stufe). Raster, deren
        # Anfangswert an einem so alten Gleichstand hängt, werden gezählt statt streng verglichen.
        self.jetzt = us(lauf.uhr.jetzt) if getattr(lauf.uhr, "jetzt", None) else 0
        self.unsicher: set = set()
        # Seit 018 hält der Server Ausfall-Markierungen fest, bevor er die Rohdaten löscht: Ein Ausfall bleibt
        # bekannt, ob er über die Fehler-Entität oder nur über die Markierung im Sensor gemeldet wurde.
        self.arch = defaultdict(list)            # e_id -> [(us, summe, anzahl, letzter, text)] – Altdaten vor dem Start
        for (eid, z), (su, n, lz, tx) in lauf.archiv.items():
            self.arch[eid].append((us(z), su, n, lz, tx))
        for v in self.arch.values():
            v.sort()

    # ---- Archiv: Tageswerte aus den Stundenwerten (Berliner Tag)
    def archiv_tag(self) -> dict:
        out = {}
        for eid, zeilen in self.arch.items():
            for u, su, n, lz, tx in zeilen:
                a = out.setdefault((eid, raster(u, "tag")), {"summe": None, "anzahl": 0, "letzter": None, "text": None})
                if su is not None:
                    a["summe"] = (a["summe"] or 0.0) + su
                a["anzahl"] += n
                if lz is not None:
                    a["letzter"] = lz
                if tx is not None:
                    a["text"] = tx
        return out

    def archiv_stand(self, eid: int, vor: int):
        """Letzte Zahl und letzter Text aus Archiv-Stunden, die bis `vor` zu Ende sind."""
        zeilen = self.arch.get(eid, [])
        j = bisect.bisect_right([a[0] for a in zeilen], vor - 3_600_000_000)
        lz = next((a[3] for a in reversed(zeilen[:j]) if a[3] is not None), None)
        lt = next((a[4] for a in reversed(zeilen[:j]) if a[4] is not None), None)
        return lz, lt

    # ---- Stufen: Summe, Anzahl, letzter Wert, letzter Text je Raster
    def stufe(self, stufe: str) -> dict:
        out = {}
        for name, ev in self.je.items():
            eid = self.ids[name]
            for u, z, tx in ev:
                k = (eid, raster(u, stufe))
                a = out.get(k)
                if a is None:
                    a = out[k] = {"summe": None, "anzahl": 0, "lz_t": None, "lz": set(), "lt_t": None, "lt": set()}
                if z is not None:
                    a["summe"] = (a["summe"] or 0.0) + z
                    a["anzahl"] += 1
                    if a["lz_t"] is None or u > a["lz_t"]:
                        a["lz_t"], a["lz"] = u, {z}
                    elif u == a["lz_t"]:
                        a["lz"].add(z)             # gleicher Zeitstempel: jeder der Werte ist als „letzter“ zulässig
                if tx is not None:
                    if a["lt_t"] is None or u > a["lt_t"]:
                        a["lt_t"], a["lt"] = u, {tx}
                    elif u == a["lt_t"]:
                        a["lt"].add(tx)
        return out

    # ---- Verlauf des gültigen Werts: gilt bis zum nächsten Eintrag; Markierung (kein Wert) beendet ihn
    def verlauf(self, name: str):
        """[(us, wert_oder_None)] – je Zeitstempel ein Eintrag; bei mehreren zum selben Zeitpunkt gilt ein gültiger."""
        out = []
        for u, z, _tx in self.je.get(name, []):
            if out and out[-1][0] == u:
                alt = out[-1][1]
                out[-1] = (u, z if alt is None else (alt if z is None else max(alt, z)))
            else:
                out.append((u, z))
        return out

    def gleichstand_zahlen(self, name: str) -> set:
        """Zeitstempel, zu denen mehrere verschiedene Zahlen vorliegen."""
        je_zeit = defaultdict(set)
        for u, z, _tx in self.je.get(name, []):
            if z is not None:
                je_zeit[u].add(z)
        return {u for u, zs in je_zeit.items() if len(zs) > 1}

    def stunden_mit_beidem(self, name: str) -> set:
        """Stunden, in denen eine Zahl und ein Text kamen. Bekannte Grenze (README, 26.12.2026, Saat 72002): stufe_60 hält beide fest,
        aber nicht, welcher zuletzt kam. Sind die Rohdaten gelöscht (zehn Tage ohne neuen Wert), gilt die Zahl als Anfangswert."""
        je = defaultdict(set)
        for u, z, tx in self.je.get(name, []):
            if z is not None or tx is not None:
                je[raster(u, "60")].add(z is None)
        return {r for r, arten in je.items() if len(arten) > 1}

    def zeitmittel(self, stufe: str, bis_us: int) -> dict:
        """(eid, raster) -> (integral, dauer) für jedes Raster mit mindestens einem Eintrag, das bis bis_us endet.
        Mehrere Einträge zum selben Zeitpunkt: es gilt ein gültiger Wert, unter mehreren der größte (verlauf).
        self.unsicher sammelt die Raster, deren Anfangswert an einem Gleichstand hängt, der älter ist als die Rohdaten."""
        out = {}
        alt = self.jetzt - 9 * 86_400_000_000    # davor können die Rohzeilen des Gleichstands schon gelöscht sein
        for name in self.je:
            v = self.verlauf(name)
            if not v:
                continue
            eid = self.ids[name]
            gl = self.gleichstand_zahlen(name)
            beides = self.stunden_mit_beidem(name)
            belegt = sorted({raster(u, stufe) for u, _ in v})
            zeiten = [u for u, _ in v]
            for r in belegt:
                e = raster_ende(r, stufe)
                if e > bis_us:
                    continue
                i = max(0, bisect.bisect_right(zeiten, r) - 1)
                # (ein Nachzügler lässt bis zu sieben Tage später noch einmal rechnen: Ab drei Tagen Abstand können die Rohdaten dann weg sein)
                if v[i][0] < r and v[i][0] < alt and (v[i][0] in gl or v[i][0] < r - 3 * 86_400_000_000 and raster(v[i][0], "60") in beides):
                    self.unsicher.add((stufe, eid, r))
                integral = dauer = 0.0
                while i < len(v) and v[i][0] < e:
                    a = max(v[i][0], r)
                    b = min(v[i + 1][0] if i + 1 < len(v) else e, e)
                    if v[i][1] is not None and b > a and v[i][0] <= a:
                        sek = (b - a) / 1e6
                        integral += v[i][1] * sek
                        dauer += sek
                    i += 1
                if dauer > 0:
                    out[(eid, r)] = (integral, dauer)
        return out


    # ---- Ausfälle und Lücken
    def ausfall_intervalle(self, name: str) -> list:
        """[(beginn, ende_oder_None)] – Sensor ungültig laut Fehler-Entität oder eigener Markierung; zum selben
        Zeitpunkt gewinnt zwischen den beiden Quellen „ungültig“. Innerhalb der eigenen Einträge des Sensors gilt
        (0.1.51, wie beim Zeitmittel in verlauf()): Steht zum selben Zeitpunkt auch ein gültiger Eintrag, zählt die
        Markierung nicht."""
        ev = [(u, z is not None and z > 0) for u, z, _ in self.je.get(name + "#f1g", []) if z is not None]
        eigen = {}
        for u, z, tx in self.je.get(name, []):
            eigen[u] = eigen.get(u, True) and z is None and tx is None
        ev += list(eigen.items())
        ev.sort()
        out, zustand, i = [], False, 0
        while i < len(ev):
            u = ev[i][0]
            neu = False
            while i < len(ev) and ev[i][0] == u:
                neu = neu or ev[i][1]
                i += 1
            if neu and not zustand:
                out.append([u, None])
            elif zustand and not neu:
                out[-1][1] = u
            zustand = neu
        return out

    def marken_intervalle(self, name: str) -> list:
        """[(beginn, ende_oder_None)] – Ausfälle nur über die eigene Markierung des Sensors (ohne Fehler-Entität), so
        wie der Server sie festhält: Beginn = erste Markierung nach einem gültigen Eintrag (oder als erster Eintrag
        überhaupt), Ende = nächster gültiger Eintrag. Zum selben Zeitpunkt gilt der gültige Eintrag."""
        eigen = {}
        for u, z, tx in self.je.get(name, []):
            eigen[u] = eigen.get(u, True) and z is None and tx is None
        out, zustand = [], False
        for u in sorted(eigen):
            if eigen[u] and not zustand:
                out.append([u, None])
            elif zustand and not eigen[u]:
                out[-1][1] = u
            zustand = eigen[u]
        return [(a, b) for a, b in out]

    def lebens_luecken(self) -> list:
        """[(beginn, ende)] – zwischen zwei Lebenszeichen liegen mehr als 5 Minuten: HA hat nachweislich nichts geliefert."""
        out, bis = [], None
        for a, b in self.lebend:
            if bis is not None and a > bis + 300_000_000:
                out.append((bis, a))
            bis = b if bis is None else max(bis, b)
        return out

    def ausfaelle_soll(self, von: int, bis: int) -> list:
        """Liste der Ausfälle wie in der Ausfall-Liste: je Fehler-Entität Beginn, Ende, erster Zustand, Zahl der Meldungen."""
        out = []
        for name, ev in self.je.items():
            if not name.endswith("#f1g"):
                continue
            ev = sorted((u, int(z)) for u, z, _ in ev if z is not None)
            offen = None
            for u, code in ev:
                if code > 0:
                    if offen is None:
                        offen = [u, None, code, 0]
                    offen[3] += 1
                elif offen is not None:
                    offen[1] = u
                    out.append(offen)
                    offen = None
            if offen is not None:
                out.append(offen)
            for o in out:
                if len(o) == 4:
                    o.insert(0, name[:-4])
        return sorted((o[0], o[1], o[2], {1: "unknown", 2: "unavailable"}.get(o[3], "ungültig"), o[4])
                      for o in out if o[1] < bis and (o[2] is None or o[2] > von))

    def werte_soll(self, name: str, von: int, bis: int, stufe: str, jetzt: int, zm_bis: int):
        """Erwartete Zeilen von werte() als Liste (zeit, {zulässige werte}, {zulässige texte}, status).
        Ein None in der Wertemenge heißt „kein Wert“. Für Raster mit unklarem Anfangswert steht "?" in der Menge."""
        ev = self.je.get(name, [])
        zeiten = [u for u, _, _ in ev]
        aus = self.ausfall_intervalle(name)
        luecken = self.lebens_luecken()
        ende = min(bis, jetzt)
        # noch offene Lücke: das letzte Lebenszeichen ist länger als 5 Minuten her (HA ist gerade aus)
        if self.lebend and max(b for _, b in self.lebend) < ende - 300_000_000:
            luecken = luecken + [(max(b for _, b in self.lebend), None)]
        if stufe == "roh":
            out = [(u, z, tx, "ausfall" if z is None and tx is None else "wert") for u, z, tx in ev if von <= u < bis]
            marker = {u for u, z, tx in ev if z is None and tx is None}
            alle = [(a, b, "ausfall") for a, b in aus] + [(a, b, "keine_daten") for a, b in luecken]
            for a, b, st in alle:
                if a < bis and (b is None or b > von) and max(a, von) not in marker:
                    out.append((max(a, von), None, None, st))
            return sorted(out, key=lambda x: (x[0], x[3], repr(x[1]), repr(x[2])))
        art = self.arten.get(name, "letzter")
        misch = name.endswith("_misch")
        zm = self.zeitmittel(stufe, zm_bis) if art == "mittel" else {}
        eid = self.ids[name]
        arch = self.arch.get(eid, [])
        azeiten = [a[0] for a in arch]
        sn = self.start_neu
        starttag = raster(sn, "tag")             # der Tag, in dem der Start liegt (Altdaten bis sn, neue Daten ab sn)
        out = []
        r = raster(von, stufe)
        if r < von:
            r = raster_ende(r, stufe)
        while r < ende:
            e = raster_ende(r, stufe)
            if stufe == "tag" and r == starttag and starttag < sn:
                ah = arch[bisect.bisect_left(azeiten, r):bisect.bisect_left(azeiten, sn)]
                drin = ev[bisect.bisect_left(zeiten, r):bisect.bisect_left(zeiten, e)]
                if ah or drin:
                    zahlen = [(u, z) for u, z, _ in drin if z is not None]
                    texte = [(u, tx) for u, _, tx in drin if tx is not None]
                    alt_lz = [a[3] for a in ah if a[3] is not None]
                    alt_lt = [a[4] for a in ah if a[4] is not None]
                    tset = {tx for u, tx in texte if u == texte[-1][0]} if texte else {alt_lt[-1] if alt_lt else None}
                    if sum(a[2] for a in ah) + len(zahlen) == 0 and tset == {None}:
                        out.append((r, {None}, {None}, "ausfall"))
                    elif art == "letzter":
                        out.append((r, {z for u, z in zahlen if u == zahlen[-1][0]} if zahlen else {alt_lz[-1] if alt_lz else None},
                                    tset, "wert"))
                    else:
                        # zeitgewichtet: jede Altdaten-Stunde eine Stunde mit ihrem Stundenmittel, der neue Teil mit seinem Zeitmittel
                        mit = [a for a in ah if a[2] > 0 and a[1] is not None]
                        a_int, a_dur = sum(a[1] / a[2] * 3600 for a in mit), 3600.0 * len(mit)
                        if r < self.zm_alt.get("tag", 0) or ("tag", eid, r) in self.unsicher:
                            wset = {"?"}             # Zeitmittel dieses Tages: von vor dem Umstieg oder alter Gleichstand
                        elif (eid, r) in zm and e <= zm_bis:
                            wset = {(a_int + zm[(eid, r)][0]) / (a_dur + zm[(eid, r)][1])}
                        elif zahlen:
                            wset = {"?"}             # Zeitmittel des neuen Teils steht noch aus: Wechsel-Mittel über die Zeit seit dem Start
                        else:
                            wset = {a_int / a_dur if a_dur else None}
                        out.append((r, wset, tset, "wert"))
                    r = e
                    continue
            if stufe in ("60", "tag") and e <= sn:
                # Archivzone: ein Raster, das vor dem Start endet, kommt aus den Altdaten
                drin = arch[bisect.bisect_left(azeiten, r):bisect.bisect_left(azeiten, e)]
                n = sum(a[2] for a in drin)
                su = [a[1] for a in drin if a[1] is not None]
                lz = [a[3] for a in drin if a[3] is not None]
                lt = [a[4] for a in drin if a[4] is not None]
                if drin and (n > 0 or lt):
                    wv = (lz[-1] if lz else None) if art == "letzter" else (sum(su) / n if n and su else None)
                    out.append((r, {wv}, {lt[-1] if lt else None}, "wert"))
                elif drin:
                    out.append((r, {None}, {None}, "ausfall"))
                else:
                    z0, t0_ = self.archiv_stand(eid, r)
                    auch = {None} if misch else set()      # bekannte Grenze, siehe unten
                    out.append((r, {z0} | auch, {t0_} | auch, "keine_daten" if z0 is None and t0_ is None else "unveraendert"))
                r = e
                continue
            i0, i1 = bisect.bisect_left(zeiten, r), bisect.bisect_left(zeiten, e)
            drin = ev[i0:i1]
            if drin:
                out.append((r, *self.rasterwert(name, drin, r, e, stufe, zm, zm_bis)))
            elif any(a <= r and (b is None or b > r) for a, b in aus):
                out.append((r, {None}, {None}, "ausfall"))
            elif any(a <= r and (b is None or r < b) for a, b in luecken):
                out.append((r, {None}, {None}, "keine_daten"))
            else:
                lz = [(u, z) for u, z, _ in ev[:i0] if z is not None]
                lt = [(u, tx) for u, _, tx in ev[:i0] if tx is not None]
                wset = {z for u, z in lz if u == lz[-1][0]} if lz else set()
                tset = {tx for u, tx in lt if u == lt[-1][0]} if lt else set()
                if not lz or not lt:
                    # nichts Neues bekannt: der letzte Stand der Altdaten gilt weiter
                    az, at = self.archiv_stand(eid, min(r, sn))
                    if not lz:
                        wset.add(az)
                    if not lt:
                        tset.add(at)
                if misch and (lz or lt):
                    # Bekannte Grenze (README): Bei Entitäten, die Zahlen und Texte mischen, steht der letzte Eintrag immer
                    # da; ob daneben auch der ältere Eintrag der anderen Art steht, hängt vom Beginn der Abfrage ab.
                    (tset if lz and (not lt or lz[-1][0] > lt[-1][0]) else wset).add(None)
                elif misch:
                    wset.add(None)
                    tset.add(None)
                if wset == {None} and tset == {None}:
                    out.append((r, {None}, {None}, "keine_daten"))
                else:
                    out.append((r, wset, tset, "unveraendert"))
            r = e
        return out

    def rasterwert(self, name: str, drin: list, r: int, e: int, stufe: str, zm: dict, zm_bis: int):
        """(zulässige Werte, zulässige Texte, Status) für ein Raster mit den Einträgen `drin`."""
        art = self.arten.get(name, "letzter")
        eid = self.ids[name]
        zahlen = [(u, z) for u, z, _ in drin if z is not None]
        texte = [(u, tx) for u, _, tx in drin if tx is not None]
        if not zahlen and not texte:
            return {None}, {None}, "ausfall"
        tset = {tx for u, tx in texte if u == texte[-1][0]} if texte else {None}
        if not zahlen:
            wset = {None}
            if texte and art == "mittel" and name.endswith("_misch"):
                # zu Beginn des Rasters galt noch eine Zahl, der Text beendet sie: Mittel über diesen Teil
                wset |= {zm[(eid, r)][0] / zm[(eid, r)][1]} if (eid, r) in zm else set()
                wset |= {"?"} if e > zm_bis or r < self.zm_alt.get(stufe, 0) or (stufe, eid, r) in self.unsicher else set()
        elif art == "letzter":
            wset = {z for u, z in zahlen if u == zahlen[-1][0]}
        else:
            wset = {sum(z for _, z in zahlen) / len(zahlen)} if (eid, r) not in zm or e > zm_bis else set()
            if (eid, r) in zm:
                wset.add(zm[(eid, r)][0] / zm[(eid, r)][1])
            if e > zm_bis or r < self.zm_alt.get(stufe, 0) or (stufe, eid, r) in self.unsicher:
                wset.add("?")                    # noch nicht berechnet (bis dahin das Wechsel-Mittel), von vor dem Umstieg
                #                                  oder Anfangswert an einem Gleichstand, der älter ist als die Rohdaten
        return wset, tset, "wert"


async def pruefpunkt(lauf, jetzt: datetime) -> None:
    # sql_ueberall.py prüft dieselben Daten viele Hundert Mal: Wahrheit nur einmal bilden, und wenn nur eine lesende Funktion verändert ist, auch
    # nur die Abfragen prüfen
    w = getattr(lauf, "wahrheit_fest", None) or Wahrheit(lauf)
    nur_abfragen = getattr(lauf, "nur_abfragen", False)
    con = lauf.con
    j_us = us(jetzt)
    name_von = {v: k for k, v in lauf.ids.items()}
    alt_15 = us(jetzt - timedelta(days=30))          # davor darf stufe_15 / zeitmittel_15 gelöscht sein
    grenzen = {"15": 9, "60": 29, "tag": 60}         # Tage, über die die Verdichtung nachrechnet (Auslegung)

    def spaet(stufe, r):
        """Liegt das Raster außerhalb des Nachrechen-Fensters? Dann darf verspätete Lieferung (--lang) fehlen."""
        return lauf.a.lang and r < us(jetzt - timedelta(days=grenzen[stufe]))

    # ---------------------------------------------------------------- P1 Stufen
    for stufe in () if nur_abfragen else ("15", "60", "tag"):
        soll = w.stufe(stufe)
        ist = {(r["entitaet_id"], us(r["zeit"])): r for r in await con.fetch(
            f"SELECT zeit, entitaet_id, summe, anzahl, letzter, letzter_text FROM stufe_{stufe}")}
        lauf.zaehler["vergleiche"] += len(soll)
        for k, s in soll.items():
            i = ist.get(k)
            wo = f"stufe_{stufe} {name_von[k[0]]} {zeit(k[1]).isoformat()}"
            if i is None:
                if not (stufe == "15" and k[1] < alt_15) and not spaet(stufe, k[1]):
                    lauf.befund("stufe_fehlt", f"{wo}: Raster fehlt (Soll: Anzahl {s['anzahl']})", stufe=stufe)
                continue
            if spaet(stufe, k[1]):
                continue
            if i["anzahl"] != s["anzahl"] or not nah(i["summe"], s["summe"]):
                lauf.befund("stufe_falsch", f"{wo}: Anzahl {i['anzahl']} (Soll {s['anzahl']}), Summe {i['summe']} (Soll {s['summe']})", stufe=stufe)
            elif (i["letzter"] is None) != (not s["lz"]) or (s["lz"] and not any(nah(i["letzter"], x) for x in s["lz"])):
                lauf.befund("stufe_letzter", f"{wo}: letzter {i['letzter']}, zulässig {sorted(s['lz'])}", stufe=stufe)
            elif (i["letzter_text"] is None) != (not s["lt"]) or (s["lt"] and i["letzter_text"] not in s["lt"]):
                lauf.befund("stufe_text", f"{wo}: letzter_text {i['letzter_text']!r}, zulässig {sorted(s['lt'])}", stufe=stufe)
        for k in ist.keys() - soll.keys():
            lauf.befund("stufe_zuviel", f"stufe_{stufe} {name_von.get(k[0], k[0])} {zeit(k[1]).isoformat()}: Raster ohne gelieferte Werte", stufe=stufe)

    # ---------------------------------------------------------------- P2 zeitgewichtete Mittel
    marken = {r["name"]: r["wert"] for r in await con.fetch("SELECT name, wert::timestamptz AS wert FROM einstellung WHERE name IN ('zm_15','zm_60','zm_tag')")}
    for stufe in ("15", "60", "tag"):
        if f"zm_{stufe}" not in marken or nur_abfragen:
            continue
        soll = w.zeitmittel(stufe, us(marken[f"zm_{stufe}"]))
        ist = {(r["entitaet_id"], us(r["zeit"])): (r["integral"], r["dauer"]) for r in await con.fetch(
            f"SELECT zeit, entitaet_id, integral, dauer FROM zeitmittel_{stufe}")}
        lauf.zaehler["vergleiche"] += len(soll)
        for k, (si, sd) in soll.items():
            wo = f"zeitmittel_{stufe} {name_von[k[0]]} {zeit(k[1]).isoformat()}"
            i = ist.get(k)
            if k[1] < w.zm_alt.get(stufe, 0):
                continue                         # von vor dem Umstieg (alte Fassung der Rechnung)
            if (stufe, k[0], k[1]) in w.unsicher:
                lauf.zaehler["gleichstand_alt"] = lauf.zaehler.get("gleichstand_alt", 0) + 1
                continue
            if i is None:
                if not (stufe == "15" and k[1] < alt_15) and not spaet(stufe, k[1]):
                    lauf.befund("zm_fehlt", f"{wo}: fehlt (Soll: Mittel {si / sd:.6g} über {sd:.3f} s)", stufe=stufe)
            elif spaet(stufe, k[1]):
                continue
            elif not nah(i[1], sd, ab=2e-3) or not nah(i[0] / i[1], si / sd, rel=1e-7, ab=1e-6):
                lauf.befund("zm_falsch", f"{wo}: Mittel {i[0] / i[1]:.9g} über {i[1]:.3f} s, Soll {si / sd:.9g} über {sd:.3f} s", stufe=stufe)
        for k in ist.keys() - soll.keys():
            if k[1] < us(marken[f"zm_{stufe}"]) and not spaet(stufe, k[1]) and k[1] >= w.zm_alt.get(stufe, 0) and (stufe, *k) not in w.unsicher:
                lauf.befund("zm_zuviel", f"zeitmittel_{stufe} {name_von.get(k[0], k[0])} {zeit(k[1]).isoformat()}: {ist[k]} ohne Soll", stufe=stufe)

    # ---------------------------------------------------------------- P3 werte(): Zufallsabfragen
    rng = lauf.rng
    zm_bis = {st: us(marken[f"zm_{st}"]) if f"zm_{st}" in marken else 0 for st in ("15", "60", "tag")}
    t0 = us(lauf.t0)
    namen = [e["name"] for e in lauf.welt["ents"]]
    TAG = 86_400_000_000
    a0 = min([t0] + [v[0][0] for v in w.arch.values() if v])       # Beginn der Altdaten

    def zufallszeit(a, b):
        u = rng.randint(a, max(a, b))
        x = rng.random()
        if x < 0.35:
            u -= u % 900_000_000                     # auf einer Rastergrenze
        elif x < 0.5:
            u = raster(u, "tag")                     # Berliner Mitternacht
        return max(a, u)

    async def frage(name, von, bis, stufe, mp=None, zone=None):
        lauf.zaehler["abfragen"] += 1
        async with con.transaction():
            if zone:
                await con.execute(f"SET LOCAL timezone = '{zone}'")
            return [(us(r["zeit"]), r["wert"], r["text_wert"], r["status"]) for r in await con.fetch(
                "SELECT zeit, wert, text_wert, status FROM werte($1, $2, $3, $4, $5)", name, zeit(von), zeit(bis), stufe, mp)]

    for _ in range(lauf.a.abfragen):
        name = rng.choice(namen)
        stufe = rng.choice(["roh", "15", "15", "60", "60", "tag"])
        fruehest = {"roh": max(t0 - 2 * TAG, j_us - 9 * TAG), "15": max(t0 - 2 * TAG, j_us - 28 * TAG),
                    "60": a0 - 2 * TAG, "tag": a0 - 5 * TAG}[stufe]
        if stufe == "roh" and name in getattr(lauf, "behalten", ()):
            fruehest = t0 - 2 * TAG                  # 0.1.51: „Rohdaten behalten“ – die Rohansicht reicht über die ganze Laufzeit
        if stufe in ("60", "tag") and rng.random() < 0.3:
            von = zufallszeit(w.start_neu - 6 * TAG, w.start_neu + 3 * TAG)     # rund um die Grenze Altdaten/neu
        else:
            von = zufallszeit(fruehest, j_us - 60_000_000)
        spanne = int({"roh": 2, "15": 3, "60": 10, "tag": 80}[stufe] * TAG * rng.random() ** 2) + 60_000_000
        bis = min(von + spanne, j_us + (TAG if rng.random() < 0.2 else 0))
        if bis <= von:
            continue
        wo = f"werte('{name}', '{zeit(von).isoformat()}', '{zeit(bis).isoformat()}', '{stufe}')"
        try:
            ist = await frage(name, von, bis, stufe)
        except Exception as e:  # noqa: BLE001
            lauf.befund("werte_abbruch", f"{wo}: {e}", stufe=stufe)
            continue
        soll = w.werte_soll(name, von, bis, stufe, j_us, zm_bis.get(stufe, 0))
        if stufe == "roh":
            ist_s = sorted(ist, key=lambda x: (x[0], x[3], repr(x[1]), repr(x[2])))
            einmal = [x for i, x in enumerate(ist_s)
                      if not (i and x == ist_s[i - 1] and x[1] is None and x[2] is None and x[3] == "keine_daten")]
            if len(einmal) != len(ist_s):
                lauf.befund("werte_luecke_doppelt", f"{wo}: Lückenzeile {zeit(ist_s[0][0]).isoformat()} kommt {len(ist_s) - len(einmal) + 1}-mal", stufe=stufe)
                ist_s = einmal
            if len(ist_s) != len(soll) or any(a[0] != b[0] or a[3] != b[3] or a[2] != b[2] or not nah(a[1], b[1]) for a, b in zip(ist_s, soll)):
                ab = next((f"Ist {a} / Soll {b}" for a, b in zip(ist_s, soll) if a[0] != b[0] or a[3] != b[3] or a[2] != b[2] or not nah(a[1], b[1])), "")
                lauf.befund("werte_roh", f"{wo}: {len(ist_s)} Zeilen, Soll {len(soll)}; erste Abweichung {ab}"[:700], stufe=stufe)
        else:
            if [x[0] for x in ist] != [x[0] for x in soll]:
                lauf.befund("werte_raster", f"{wo}: {len(ist)} Raster, Soll {len(soll)}; Ist beginnt {zeit(ist[0][0]).isoformat() if ist else '-'}, Soll {zeit(soll[0][0]).isoformat() if soll else '-'}", stufe=stufe)
            else:
                alt15 = False
                eigene = w.je.get(name) or []
                erster = eigene[0][0] if eigene else None
                if eigene and name.endswith("_misch") and von < w.start_neu:       # je Art: erste Zahl und erster Text
                    erste = [next((x[0] for x in eigene if x[k] is not None), None) for k in (1, 2)]
                    erster = None if None in erste else max(erste)
                for (u, wv, tx, st), (_u, wset, tset, sst) in zip(ist, soll):
                    if stufe == "15" and (u < w.start_neu or erster is None or u <= erster):
                        # 15-Minuten-Stufe vor dem Start: der Server kennt dort keine Altdaten (eigener Befund, einmal je Abfrage)
                        # (ausdrücklich verlangte 15-Minuten-Stufe vor dem Start: bekannte Grenze, wird gezählt)
                        if not alt15 and (st != sst or tx not in tset or not any(nah(wv, x, rel=1e-7) for x in wset if x != "?")):
                            alt15 = True
                            lauf.zaehler["alt15"] = lauf.zaehler.get("alt15", 0) + 1
                        continue
                    if st != sst:
                        lauf.befund("werte_status", f"{wo}: Raster {zeit(u).isoformat()} Status {st}, Soll {sst}", stufe=stufe)
                        break
                    if tx not in tset:
                        lauf.befund("werte_text", f"{wo}: Raster {zeit(u).isoformat()} ({st}) Text {tx!r}, zulässig {sorted(map(repr, tset))}", stufe=stufe)
                        break
                    if "?" not in wset and not any(nah(wv, x, rel=1e-7) for x in wset):
                        lauf.befund("werte_wert", f"{wo}: Raster {zeit(u).isoformat()} ({st}) Wert {wv}, zulässig {sorted(map(repr, wset))}", stufe=stufe)
                        break
        # dieselbe Abfrage in einer anderen Zeitzone der Sitzung: muss dasselbe liefern
        if rng.random() < 0.25:
            zone = rng.choice(["UTC", "Pacific/Kiritimati", "America/Los_Angeles", "Asia/Kolkata"])
            try:
                if not gleich(await frage(name, von, bis, stufe, None, zone), ist):
                    lauf.befund("werte_zeitzone", f"{wo}: anderes Ergebnis mit Sitzungs-Zeitzone {zone}", stufe=stufe)
            except Exception as e:  # noqa: BLE001
                lauf.befund("werte_abbruch", f"{wo} (Zeitzone {zone}): {e}", stufe=stufe)
        # ohne Stufe und mit max_punkte: das Ergebnis muss dem einer der festen Stufen gleichen und darf max_punkte nicht überschreiten
        if rng.random() < 0.3:
            mp = rng.choice([None, 1, 5, 50, 300, 2000])
            try:
                auto = await frage(name, von, bis, None, mp)
            except Exception as e:  # noqa: BLE001
                lauf.befund("werte_abbruch", f"{wo} (ohne Stufe, max_punkte {mp}): {e}")
                continue
            if mp is not None and len(auto) > mp and (bis - von) / TAG <= mp:
                lauf.befund("werte_max_punkte", f"{wo} ohne Stufe: {len(auto)} Zeilen bei max_punkte {mp}")
            fest = [await frage(name, von, bis, s2) for s2 in ("roh", "15", "60", "tag")]
            if not any(gleich(auto, f) for f in fest):
                lauf.befund("werte_auto", f"{wo} ohne Stufe (max_punkte {mp}): Ergebnis gleicht keiner festen Stufe ({len(auto)} Zeilen; fest {[len(f) for f in fest]})")
            elif von < w.start_neu and not any(gleich(auto, f) for f in fest[2:]):
                # vor dem Start gibt es weder Rohdaten noch die 15-Minuten-Stufe: die Automatik muss Stunde oder Tag nehmen
                lauf.befund("werte_auto_altdaten", f"{wo} ohne Stufe (max_punkte {mp}): beginnt vor dem Start, nimmt aber {'roh' if gleich(auto, fest[0]) else '15 min'}")
        # P4: dieselben Raster müssen dasselbe liefern, auch wenn die Abfrage früher beginnt
        if stufe != "roh" and ist and rng.random() < 0.35:
            von2 = ist[0][0]
            for _k in range(rng.randint(1, 60)):
                von2 = raster(von2 - 1, stufe)
            if not (stufe == "15" and von2 < w.start_neu):
                try:
                    frueher = [x for x in await frage(name, von2, bis, stufe) if x[0] >= ist[0][0]]
                except Exception as e:  # noqa: BLE001
                    lauf.befund("werte_abbruch", f"{wo} (früherer Beginn): {e}", stufe=stufe)
                    continue
                if name.endswith("_misch"):      # siehe oben: Fortgeschriebenes darf sich hier unterscheiden
                    frueher, ist = ([(x[0], None, None, x[3]) if x[3] == "unveraendert" else x for x in l_] for l_ in (frueher, ist))
                if not gleich(frueher, ist):
                    ab = next(((a, b) for a, b in zip(frueher, ist) if not gleich([a], [b])), (None, None))
                    lauf.befund("werte_beginn", f"{wo}: mit Beginn {zeit(von2).isoformat()} anders – {ab[0]} statt {ab[1]}", stufe=stufe)

    # ---------------------------------------------------------------- P5 Ausfall-Liste
    for _ in range(max(3, lauf.a.abfragen // 10)):
        von = zufallszeit(t0, j_us)
        bis = von + int(rng.random() * 60 * TAG) + 1
        ist = sorted((r["entity_id"], us(r["beginn"]), us(r["ende"]) if r["ende"] else None, r["zustand"], r["meldungen"])
                     for r in await con.fetch("SELECT entity_id, beginn, ende, zustand, meldungen FROM ausfaelle($1, $2)", zeit(von), zeit(bis)))
        soll = w.ausfaelle_soll(von, bis)
        lauf.zaehler["abfragen"] += 1
        if ist != soll:
            nur_ist = [x for x in ist if x not in soll][:2]
            nur_soll = [x for x in soll if x not in ist][:2]
            lauf.befund("ausfaelle", f"ausfaelle('{zeit(von).isoformat()}', '{zeit(bis).isoformat()}'): {len(ist)} Zeilen, Soll {len(soll)}; nur Server {nur_ist}; nur Soll {nur_soll}")

    # Rangliste der Ausfälle der letzten Tage
    tage = rng.choice([1, 7, 30, 90])
    ab = us(await con.fetchval("SELECT now() - make_interval(days => $1)", tage))
    gruppen = defaultdict(list)
    for n_, b_, e_, _z, _m in w.ausfaelle_soll(ab, j_us):
        gruppen[n_].append((b_, e_))
    soll = {n_: (len(v), sum(min(e_ or j_us, j_us) - max(b_, ab) for b_, e_ in v) / 1e6,
                 max((e_ or j_us) - b_ for b_, e_ in v) / 1e6, max(b_ for b_, _ in v), any(e_ is None for _, e_ in v))
            for n_, v in gruppen.items()}
    ist = {r["entity_id"]: (r["anzahl"], r["gesamt"].total_seconds(), r["laengster"].total_seconds(), us(r["letzter_beginn"]), r["laeuft"])
           for r in await con.fetch("SELECT * FROM ausfall_rangliste($1)", tage)}
    lauf.zaehler["abfragen"] += 1
    for n_ in soll.keys() | ist.keys():
        a_, b_ = ist.get(n_), soll.get(n_)
        if a_ is None or b_ is None or a_[0] != b_[0] or not nah(a_[1], b_[1], ab=1e-3) or not nah(a_[2], b_[2], ab=1e-3) or a_[3:] != b_[3:]:
            lauf.befund("rangliste", f"ausfall_rangliste({tage}) {n_}: Server {a_}, Soll {b_}")

    # ---------------------------------------------------------------- P7 Altdaten: Stunden und Tageswerte
    if w.arch:
        soll = {(eid, a[0]): a[1:] for eid, v in w.arch.items() for a in v}
        ist = {(r["entitaet_id"], us(r["zeit"])): (r["summe"], r["anzahl"], r["letzter"], r["letzter_text"])
               for r in await con.fetch("SELECT zeit, entitaet_id, summe, anzahl, letzter, letzter_text FROM archiv_stunde")}
        lauf.zaehler["vergleiche"] += len(soll)
        for k in soll.keys() | ist.keys():
            a_, b_ = ist.get(k), soll.get(k)
            if a_ is None or b_ is None or not nah(a_[0], b_[0]) or a_[1] != b_[1] or not nah(a_[2], b_[2]) or a_[3] != b_[3]:
                lauf.befund("archiv_stunde", f"archiv_stunde {name_von.get(k[0], k[0])} {zeit(k[1]).isoformat()}: Server {a_}, Soll {b_}")
        soll = w.archiv_tag()
        ist = {(r["entitaet_id"], us(r["zeit"])): (r["summe"], r["anzahl"], r["letzter"], r["letzter_text"])
               for r in await con.fetch("SELECT zeit, entitaet_id, summe, anzahl, letzter, letzter_text FROM archiv_tag")}
        lauf.zaehler["vergleiche"] += len(soll)
        for k in soll.keys() | ist.keys():
            a_, b_ = ist.get(k), soll.get(k)
            if (a_ is None or b_ is None or not nah(a_[0], b_["summe"], rel=1e-9, ab=1e-5) or a_[1] != b_["anzahl"]
                    or not nah(a_[2], b_["letzter"]) or a_[3] != b_["text"]):
                lauf.befund("archiv_tag", f"archiv_tag {name_von.get(k[0], k[0])} {zeit(k[1]).isoformat()}: Server {a_}, Soll {b_}")

    # ---------------------------------------------------------------- P8 ltss_kompat: lückenlos und ohne Doppelung
    h10, h30 = (us(x) for x in await con.fetchrow(
        "SELECT date_trunc('hour', now() - INTERVAL '10 days'), date_trunc('hour', now() - INTERVAL '30 days')"))
    st15, st60 = w.stufe("15"), w.stufe("60")
    soll_n = defaultdict(int)
    for name, ev in w.je.items():
        soll_n[name] += sum(1 for u, _z, _t in ev if u >= h10)
    for (eid, r), _ in st15.items():
        if h30 <= r < h10:
            soll_n[name_von[eid]] += 1
    for (eid, r), _ in st60.items():
        if r < h30 and r + 3_600_000_000 > w.start_neu:
            soll_n[name_von[eid]] += 1
    for eid, v in w.arch.items():
        soll_n[name_von[eid]] += len(v)
    ist_n = {r["entity_id"]: r["n"] for r in await con.fetch("SELECT entity_id, count(*) AS n FROM ltss_kompat GROUP BY 1")}
    lauf.zaehler["vergleiche"] += len(soll_n)
    for name in soll_n.keys() | ist_n.keys():
        if soll_n.get(name, 0) != ist_n.get(name, 0):
            lauf.befund("ltss_kompat_anzahl", f"ltss_kompat {name}: {ist_n.get(name, 0)} Zeilen, Soll {soll_n.get(name, 0)} (Grenzen: roh ab {zeit(h10).isoformat()}, 15 min ab {zeit(h30).isoformat()})")
    # Stichprobe der Werte rund um eine der Grenzen
    name = rng.choice(namen)
    mitte = rng.choice([h10, h30, w.start_neu, zufallszeit(a0, j_us)])
    von, bis = mitte - int(rng.random() * 2 * TAG), mitte + int(rng.random() * 2 * TAG) + 1
    ist = sorted(((us(r["time"]), r["state"]) for r in await con.fetch(
        'SELECT "time", state FROM ltss_kompat WHERE entity_id = $1 AND "time" >= $2 AND "time" < $3', name, zeit(von), zeit(bis))),
        key=lambda x: (x[0], repr(x[1])))
    soll = []                                     # (zeit, zulässige Zahlen, zulässige Texte)
    eid, art = lauf.ids[name], w.arten.get(name, "letzter")
    ev = w.je.get(name, [])
    zeiten = [u for u, _, _ in ev]
    for u, z, tx in ev:
        if u >= h10 and von <= u < bis:
            soll.append((u, {z}, {tx}))
    for stufe, tab, lo, hi in (("15", st15, h30, h10), ("60", st60, None, h30)):
        zm = w.zeitmittel(stufe, zm_bis[stufe]) if art == "mittel" else {}
        for (e2, r) in tab:
            if e2 != eid or not (von <= r < bis) or r >= hi or (lo is not None and r < lo):
                continue
            e = raster_ende(r, stufe)
            if lo is None and e <= w.start_neu:
                continue
            ws, ts, _st = w.rasterwert(name, ev[bisect.bisect_left(zeiten, r):bisect.bisect_left(zeiten, e)], r, e, stufe, zm, zm_bis[stufe])
            if art == "mittel" and ws == {None} and ts == {None}:
                # ltss_kompat kennt keinen Status. Steht im Raster nur eine Ausfall-Markierung, war der Sensor aber zu
                # Beginn noch gültig, zeigt die Sicht das Zeitmittel dieses Anfangs (werte() meldet dafür „ausfall“).
                if (eid, r) in zm and zm[(eid, r)][1] > 0:
                    ws = {zm[(eid, r)][0] / zm[(eid, r)][1]}
                if e > zm_bis[stufe] or r < w.zm_alt.get(stufe, 0) or (stufe, eid, r) in w.unsicher:
                    ws = ws | {"?"}
            soll.append((r, ws, ts))
    for a in w.arch.get(eid, []):
        if von <= a[0] < bis:
            soll.append((a[0], {a[3] if art == "letzter" else (a[1] / a[2] if a[2] and a[1] is not None else None)}, {a[4]}))
    soll.sort(key=lambda x: x[0])
    lauf.zaehler["abfragen"] += 1
    wo = f"ltss_kompat {name} von {zeit(von).isoformat()} bis {zeit(bis).isoformat()}"
    if sorted(x[0] for x in ist) != [x[0] for x in soll]:
        lauf.befund("ltss_kompat_zeilen", f"{wo}: {len(ist)} Zeilen, Soll {len(soll)}")
    else:
        offen = list(ist)

        def zahl_von(state):
            try:
                return float(state) if state is not None else None
            except ValueError:
                return None

        for u, ws, ts in soll:                    # je Soll-Zeile eine passende Server-Zeile mit derselben Zeit
            # mehrere Zeilen zum selben Zeitpunkt: erst die genau gleiche Zahl suchen, dann mit Toleranz
            for genau in (True, False):
                treffer = None
                for k, (u2, state) in enumerate(offen):
                    if u2 != u:
                        continue
                    zahl = zahl_von(state)
                    if genau:
                        ok = zahl is not None and any(x is not None and x != "?" and zahl == x for x in ws)
                    else:
                        ok = ("?" in ws or (state is None and None in ws and None in ts) or (state is not None and state in ts and None in ws)
                              or (zahl is not None and any(x is not None and x != "?" and nah(zahl, x, rel=1e-7) for x in ws)))
                    if ok:
                        treffer = k
                        break
                if treffer is not None:
                    break
            if treffer is not None:
                offen.pop(treffer)
            else:
                lauf.befund("ltss_kompat_wert", f"{wo}: {zeit(u).isoformat()} zulässig {sorted(map(repr, ws))} / {sorted(map(repr, ts))}, Server {[x[1] for x in ist if x[0] == u]}")
                break

    # ---------------------------------------------------------------- P6 nichts zu früh gelöscht
    jung = us(jetzt - timedelta(days=10))
    soll_n = defaultdict(int)
    soll_f = defaultdict(int)
    for name, ev in w.je.items():
        for u, _z, _tx in ev:
            if u >= jung:
                soll_n[lauf.ids[name]] += 1
            if name.endswith("#f1g"):
                soll_f[lauf.ids[name]] += 1
    ist_n = {r["entitaet_id"]: r["n"] for r in await con.fetch("SELECT entitaet_id, count(*) AS n FROM messung WHERE zeit >= $1 GROUP BY 1", zeit(jung))}
    for eid, n in soll_n.items():
        if ist_n.get(eid, 0) != n:
            lauf.befund("roh_fehlt", f"{name_von[eid]}: {ist_n.get(eid, 0)} Rohzeilen der letzten 10 Tage, Soll {n}")
    ist_f = {r["entitaet_id"]: r["n"] for r in await con.fetch(
        """SELECT entitaet_id, count(*) AS n FROM (
               SELECT entitaet_id FROM messung m WHERE zeit >= coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_behalten_bis'), '-infinity')
               UNION ALL SELECT entitaet_id FROM roh_behalten) x GROUP BY 1""")}
    for eid, n in soll_f.items():
        if ist_f.get(eid, 0) != n:
            lauf.befund("fehler_roh_fehlt", f"{name_von[eid]}: {ist_f.get(eid, 0)} Zeilen der Fehler-Entität (roh + behalten), Soll {n}")

    # ---------------------------------------------------------------- P9 festgehaltene Ausfälle (0.1.51)
    # Die Tabelle ausfall_marke gegen die Wahrheit: Für jeden Ausfall über die eigene Markierung, dessen Beginn in
    # schon gelöschten Rohdaten liegt, steht genau eine Zeile da – und liegt auch sein Ende (der nächste gültige
    # Eintrag) in gelöschten Rohdaten, stimmt es. Ein Ende, dessen Rohzeile noch da ist, darf vorläufig sein: Ein
    # Nachzügler zieht es erst beim nächsten Lauf von lzs_aufraeumen vor. Nicht bei einem Umstieg mitten im Lauf
    # (dort fehlen die Ausfälle, deren Rohdaten vor dem Einspielen von 018 schon gelöscht waren).
    if getattr(lauf.a, "umstieg", None) is None and lauf.a.sql_bis >= 18:
        grenze = await con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'")
        if grenze is not None:
            g = us(grenze)
            ist_m = defaultdict(dict)
            for r in await con.fetch("SELECT entitaet_id, beginn, ende FROM ausfall_marke"):
                ist_m[r["entitaet_id"]][us(r["beginn"])] = us(r["ende"]) if r["ende"] is not None else None
            for e in lauf.welt["ents"]:
                soll_m = {a: b for a, b in w.marken_intervalle(e["name"]) if a < g}
                da = ist_m.get(lauf.ids[e["name"]], {})
                lauf.zaehler["vergleiche"] += len(soll_m)
                if set(da) != set(soll_m):
                    zuviel, fehlt = sorted(set(da) - set(soll_m)), sorted(set(soll_m) - set(da))
                    lauf.befund("marken_beginn", f"ausfall_marke {e['name']}: {len(da)} festgehalten, Soll {len(soll_m)}; "
                                                 f"zu viel {[zeit(x).isoformat() for x in zuviel[:3]]}, fehlt {[zeit(x).isoformat() for x in fehlt[:3]]}")
                    continue
                for a, b in soll_m.items():
                    if b is not None and b < g and da[a] != b:
                        lauf.befund("marken_ende", f"ausfall_marke {e['name']}: Ausfall ab {zeit(a).isoformat()} endet am "
                                                   f"{zeit(da[a]).isoformat() if da[a] is not None else 'offen'}, Soll {zeit(b).isoformat()}")
