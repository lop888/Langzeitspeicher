"""Eine einzelne Entität im- oder exportieren, auch unter anderem Namen (seit 0.1.62): reine Logik ohne HA.

  quelle_entitaet  von hier kommen die Werte
  ziel_entitaet    dorthin werden sie geschrieben; weggelassen = dieselbe Entität (1:1)

1:1 ist nur eine kürzere Schreibweise für filter nur_auswahl mit einer Entität. Alles Weitere hier gilt für zwei
verschiedene Entitäten, z. B. nach einem Gerätetausch oder wenn eine neu eingerichtete Integration einen anderen
Namen vergibt. Grundsätze:

  nie mischen        Geschrieben wird nur, wo das Ziel keinen eigenen Wert hat. (Export: eigene HA-Stunden bleiben,
                     außer mit modus ueberschreiben. Import: überschreiben gibt es dort nicht.)
  nie raten          Art und Einheit müssen passen. Zählerstände zweier Zähler haben nichts miteinander zu tun: Passt
                     der Übergang nicht zu dem, was die Quelle sonst verbraucht, wird nichts geschrieben, bis
                     "uebergang" sagt, ob es derselbe Zähler ist.
  Lücken bleiben     Hat das Ziel nach dem übernommenen Stück keinen eigenen Wert, endet es mit einer Lücke. Sonst
                     führte lzs den letzten Wert der Quelle als gerade Linie weiter.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from difflib import get_close_matches
import re

STUNDE = timedelta(hours=1)
SEKUNDE = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
KURZZEIT = timedelta(minutes=5)     # so lang ist eine Kurzzeit-Zeile der HA-Statistik

UEBERGANG_PRUEFEN = "pruefen"
UEBERGANG_FORTLAUFEND = "fortlaufend"
UEBERGANG_NEU = "neuer_zaehler"
UEBERGAENGE = (UEBERGANG_PRUEFEN, UEBERGANG_FORTLAUFEND, UEBERGANG_NEU)
UNKLAR = "unklar"
GLEICHZEITIG = "gleichzeitig"       # beide Zähler liefen nebeneinander und zeigten denselben Stand

# Lücken des Ziels zwischen zwei eigenen Werten erst ab dieser Länge füllen: Ein kurzer Aussetzer gehört zum Ziel
LUECKE_MIN = STUNDE
# lzs gibt jede Minute ein Lebenszeichen. Bleibt es stehen, beginnt die Pause mit dem letzten davon: Was in den ersten beiden
# Minuten noch kam, stammt aus der Zeit davor
NACHZUEGLER = 2 * MINUTE
# So viel mehr als sonst in gleich langer Zeit darf am Übergang zweier Entitäten verbraucht worden sein
SPIELRAUM = 2.0
# So viele Punkte genügen, um den größten Verbrauch zu schätzen (sieben Tage: alle halbe Minute einer)
STUETZSTELLEN = 20_000

_ENTITAET = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
KEIN_WERT = (None, None)


# ------------------------------------------------------------------ Angaben

def paar_angaben(daten: dict, filter_: str, auswahl: list[str], ausschluss: list[str]) -> dict:
    """quelle_entitaet, ziel_entitaet, uebergang prüfen. Ergebnis ist leer, wenn keine Quelle angegeben ist, sonst
    ersetzt es filter und auswahl: Es geht um genau diese eine Entität."""
    def eine(feld: str) -> str | None:
        w = str(daten.get(feld) or "").strip().lower()
        if not w:
            return None
        if "*" in w:
            raise ValueError(f"{feld}: genau eine Entität angeben, keine Muster mit *")
        if not _ENTITAET.fullmatch(w):
            raise ValueError(f"{feld}: {w!r} ist kein Entitätsname (Form sensor.name)")
        return w

    quelle, ziel = eine("quelle_entitaet"), eine("ziel_entitaet")
    uebergang = daten.get("uebergang") or UEBERGANG_PRUEFEN
    if uebergang not in UEBERGAENGE:
        raise ValueError(f"Unbekannte Angabe uebergang {uebergang!r}, erlaubt: {', '.join(UEBERGAENGE)}")
    if quelle is None:
        if ziel is not None:
            raise ValueError("ziel_entitaet braucht auch quelle_entitaet (woher die Werte kommen)")
        if uebergang != UEBERGANG_PRUEFEN:
            raise ValueError("uebergang gilt nur mit quelle_entitaet und ziel_entitaet")
        return {}
    if auswahl or ausschluss or filter_ == "alle":
        raise ValueError("Mit quelle_entitaet geht es um genau eine Entität – filter, auswahl und ausschluss weglassen")
    ziel = ziel or quelle
    if ziel == quelle and uebergang != UEBERGANG_PRUEFEN:
        raise ValueError("uebergang gilt nur, wenn Quelle und Ziel verschieden sind")
    return {"quelle_entitaet": quelle, "ziel_entitaet": ziel, "uebergang": uebergang,
            "filter": "nur_auswahl", "auswahl": [quelle]}


def ist_paar(angaben: dict) -> bool:
    """Zwei verschiedene Entitäten?"""
    q = angaben.get("quelle_entitaet")
    return bool(q) and angaben.get("ziel_entitaet") not in (None, q)


def meinten_sie(name: str, kandidaten: Iterable[str]) -> str:
    """Bei Tippfehlern: ähnliche Namen vorschlagen (leer, wenn es keine gibt)."""
    nah = get_close_matches(name, sorted(set(kandidaten)), n=3, cutoff=0.75)
    return f" Ähnlich heißen: {', '.join(nah)}" if nah else ""


# ------------------------------------------------------------------ Zähler: Was ist am Übergang glaubhaft?

def rundung(a: float, b: float) -> float:
    """So weit liegen zwei Anzeigen desselben Zählers auseinander, wenn eine Integration ganze Einheiten meldet und die
    andere Nachkommastellen."""
    return min(1.0, 0.01 * max(abs(a), abs(b)))


class Verbrauch:
    """Wie viel hat die Quelle in einer gleich langen Zeit höchstens verbraucht?

    stand: (Zeit, aufgelaufener Zuwachs) aufsteigend. Der Zuwachs zählt hier ohne Vorzeichen, damit es auch für
    Bilanzen (total, darf fallen) passt.

    Von sehr vielen Punkten bleibt nur jeder n-te. Aufgelaufen ist an ihnen trotzdem alles, was dazwischen
    kam – ein Fenster kann höchstens um das zu klein ausfallen, was in einem Schritt verbraucht wird. Mit allen Punkten
    dauerte die Prüfung bei 600.000 Werten und 100 Übergängen eine Viertelminute.
    """

    def __init__(self, punkte: list[tuple[datetime, float]], steigend: bool,
                 delta: Callable[[float, float, bool], float]) -> None:
        self.zeiten = [t for t, _w in punkte]
        self.summe: list[float] = []
        s = 0.0
        for i, (_t, w) in enumerate(punkte):
            if i:
                s += abs(delta(punkte[i - 1][1], w, steigend))
            self.summe.append(s)
        n = len(punkte)
        if n > STUETZSTELLEN:
            wahl = [*range(0, n - 1, -(-n // STUETZSTELLEN)), n - 1]
            self.zeiten, self.summe = [self.zeiten[i] for i in wahl], [self.summe[i] for i in wahl]

    def hoechstens(self, dauer: timedelta) -> float:
        """Größter Zuwachs in einem Fenster dieser Länge (mindestens eine Stunde), mal SPIELRAUM."""
        if len(self.zeiten) < 2:
            return 0.0
        dauer = max(dauer, STUNDE)
        spanne = self.zeiten[-1] - self.zeiten[0]
        if spanne <= dauer:
            # kürzer beobachtet als gefragt: hochrechnen
            return SPIELRAUM * self.summe[-1] * (dauer / max(spanne, STUNDE))
        groesster = 0.0
        i = 0
        for j, t in enumerate(self.zeiten):
            while t - self.zeiten[i] > dauer:
                i += 1
            groesster = max(groesster, self.summe[j] - self.summe[i])
        return SPIELRAUM * groesster


@dataclass(frozen=True)
class Naht:
    """Übergang zwischen einem Wert der Quelle und einem eigenen Wert des Ziels (Zähler). Die Zeiten sagen, wann der Stand
    galt: Bei einer Stunde ist das ihr Ende."""

    art: str                    # UEBERGANG_FORTLAUFEND, UEBERGANG_NEU oder UNKLAR
    zuwachs: float              # was am Übergang als Verbrauch zählt
    quelle_zeit: datetime
    quelle_stand: float
    ziel_zeit: datetime
    ziel_stand: float
    zugleich: bool = False      # beide Stände stammen aus derselben Stunde: Die Zähler liefen nebeneinander

    def als_dict(self) -> dict:
        return {"art": self.art, "zuwachs": round(self.zuwachs, 6),
                "quelle_zeit": self.quelle_zeit.isoformat(), "quelle_stand": self.quelle_stand,
                "ziel_zeit": self.ziel_zeit.isoformat(), "ziel_stand": self.ziel_stand}


def naht_text(n: Naht, quelle: str, ziel: str, einheit: str | None, zeit: Callable[[datetime], str],
              zusatz: str = "") -> str:
    """Warum hier nicht geraten wird – und was der Nutzer angeben kann."""
    e = f" {einheit}" if einheit else ""
    q = f"{quelle} steht {zeit(n.quelle_zeit)} auf {n.quelle_stand:.10g}{e}"
    z = f"{ziel} {zeit(n.ziel_zeit)} auf {n.ziel_stand:.10g}{e}"
    if n.zugleich:
        return (f"Übergang unklar: {q}, {ziel} zur selben Zeit auf {n.ziel_stand:.10g}{e}. Das sind zwei verschiedene Zähler "
                f"– es wird nichts geschrieben. Ist es so gewollt, z. B. nach einem Zählertausch: uebergang {UEBERGANG_NEU}"
                f"{zusatz}")
    folge = f"{q}, {z}" if n.quelle_zeit <= n.ziel_zeit else f"{z}, {q}"
    return (f"Übergang unklar: {folge}. Das passt nicht zu dem, was {quelle} sonst in dieser Zeit verbraucht – es wird "
            f"nichts geschrieben. Derselbe Zähler unter neuem Namen: uebergang {UEBERGANG_FORTLAUFEND}. Ein anderer "
            f"Zähler: uebergang {UEBERGANG_NEU}{zusatz}")


# ------------------------------------------------------------------ Export: Summe über zwei Zähler hinweg

@dataclass
class Staende:
    """Mit welchem Stand rechnet plan_summe an einer vorhandenen HA-Zeile des Ziels?

    Die Summe des Exports folgt den Ständen der Quelle, die Zeilen des Ziels tragen Stände eines anderen Zählers.
    Damit die Rechnung über beide hinweg stimmt, bekommt jede HA-Zeile den Stand, den die Quelle dort hatte oder nach
    dem Übergang gehabt hätte. an: von den Stunden davor kommend, ab: für die Stunden danach.
    """

    an: dict[datetime, float] = field(default_factory=dict)
    ab: dict[datetime, float] = field(default_factory=dict)
    naehte: list[Naht] = field(default_factory=list)

    @property
    def unklar(self) -> Naht | None:
        return next((n for n in self.naehte if n.art == UNKLAR), None)


def staende_rechnen(reihe: dict[datetime, float], lebt_bis: datetime | None, schreiben: Iterable[datetime],
                    anker: list[tuple[datetime, float, float]], *, steigend: bool, uebergang: str,
                    delta: Callable[[float, float, bool], float],
                    zuwachs: dict[datetime, tuple[float, float, float]] | None = None,
                    kurz: datetime | None = None) -> Staende:
    """Stände der Quelle an den HA-Zeilen des Ziels (siehe Staende).

    reihe      letzter Stand der Quelle in jeder Stunde, in der er bekannt ist – auch über den exportierten Zeitraum
               hinaus
    lebt_bis   Stunde mit dem letzten Wert der Quelle. Für die Stunden davor steht fest, dass ihr Stand auch am Ende
               der Stunde noch galt. Läuft sie neben dem Ziel her, muss am Übergang nichts angenommen werden: Ihr
               eigener Zuwachs verbindet beide genau. In der letzten Stunde kann sie mittendrin geendet haben.
    schreiben  Stunden, die geschrieben werden sollen
    anker      vorhandene Zeilen des Ziels (Stunde, Stand, Summe), aufsteigend; die erste ist die erste überhaupt oder
               die letzte vor dem Zeitraum
    zuwachs    genauer Zuwachs je Stunde aus den Rohdaten, soweit bekannt (Stand vorher, Stand nachher, Zuwachs)
    kurz       Beginn der einen Zeile, die nur fünf Minuten lang ist (Ziel eben erst eingerichtet) – für die Zeitangaben
    """
    aus = Staende()
    zeiten = sorted(reihe)
    noch = sorted(set(schreiben))
    if not zeiten or not noch:
        return aus
    zw = zuwachs or {}
    kum: dict[datetime, float] = {}
    s = 0.0
    for i, t in enumerate(zeiten):
        if i:
            vor_t = zeiten[i - 1]
            g = zw.get(t)
            genau = g is not None and t - vor_t == STUNDE and _nah(g[0], reihe[vor_t]) and _nah(g[1], reihe[t])
            s += g[2] if genau else delta(reihe[vor_t], reihe[t], steigend)
        kum[t] = s
    verbrauch = Verbrauch([(t, reihe[t]) for t in zeiten], steigend, delta)

    def ende(t: datetime) -> datetime:
        return t + (KURZZEIT if t == kurz else STUNDE)

    def naht(t_q: datetime, t_z: datetime, stand_z: float, summe_z: float, ankunft: bool, erste: bool) -> float:
        a, b = (reihe[t_q], stand_z) if ankunft else (stand_z, reihe[t_q])
        g = delta(a, b, steigend)
        art = uebergang
        if uebergang == UEBERGANG_PRUEFEN:
            glaubhaft = max(verbrauch.hoechstens(abs(t_z - t_q)), rundung(a, b))
            art = UEBERGANG_FORTLAUFEND if abs(g) <= glaubhaft else UNKLAR
        elif uebergang == UEBERGANG_NEU:
            # Der Sprung zählt nicht. Ist es HAs allererste Zeile, hat sie schon den Zuwachs seit HAs erstem Wert in
            # der Summe: Der bleibt ihrer Stunde, die Quelle endet davor bei 0.
            frisch = ankunft and erste and 0 <= summe_z <= verbrauch.hoechstens(24 * STUNDE)
            g = summe_z if frisch else 0.0
        # Endete die Quelle in der Stunde, in der das Ziel beginnt, galt ihr Stand schon am Ende von dessen Zeile
        zeit_q = min(ende(t_q), ende(t_z)) if ankunft else ende(t_q)
        aus.naehte.append(Naht(art, 0.0 if art == UEBERGANG_NEU else g, zeit_q, reihe[t_q], ende(t_z), stand_z))
        return g

    # Liefen beide eine Zeit lang nebeneinander, zeigt ihr Stand in derselben Stunde, ob es derselbe Zähler ist. Es zählt
    # die Stunde, die am besten passt: In den anderen kann einer schon weiter gewesen sein als der andere.
    zugleich = [(t, stand) for t, stand, _s in anker if t in reihe and (lebt_bis is None or t < lebt_bis)]
    if zugleich:
        t, stand = min(zugleich, key=lambda x: abs(reihe[x[0]] - x[1]))
        passt = abs(reihe[t] - stand) <= max(verbrauch.hoechstens(STUNDE), rundung(reihe[t], stand))
        art = uebergang if uebergang != UEBERGANG_PRUEFEN else GLEICHZEITIG if passt else UNKLAR
        aus.naehte.append(Naht(art, 0.0, ende(t), reihe[t], ende(t), stand, True))

    for i, (t, stand, summe) in enumerate(anker):
        links = anker[i - 1][0] if i else None
        rechts = anker[i + 1][0] if i + 1 < len(anker) else None
        # Stunden zum Schreiben zwischen der vorigen Zeile und dieser: von dort kommt die Rechnung hier an
        k = bisect_left(noch, t) - 1
        if k >= 0 and (links is None or noch[k] > links):
            p = noch[k]
            e = zeiten[bisect_right(zeiten, t) - 1]      # letzter bekannter Stand der Quelle bis hier (p gehört dazu)
            g = kum[e] - kum[p]
            if e != t or lebt_bis is None or t >= lebt_bis:
                g += naht(e, t, stand, summe, True, links is None)
            aus.an[t] = reihe[p] + g
        # ... und danach geht sie von hier weiter
        k = bisect_right(noch, t)
        if k < len(noch) and (rechts is None or noch[k] < rechts):
            n = noch[k]
            f = zeiten[bisect_left(zeiten, t)]           # erster bekannter Stand der Quelle ab hier
            g = kum[n] - kum[f]
            if f != t:
                g += naht(f, t, stand, summe, False, False)
            aus.ab[t] = reihe[n] - g
    return aus


def _nah(a: float, b: float) -> bool:
    return abs(a - b) <= max(1e-6, 1e-9 * max(abs(a), abs(b)))


def gleich(a: tuple, b: tuple) -> bool:
    """Derselbe Wert (Zahl, Text)? Zahlen mit etwas Luft: Mittelwerte sind auf zwei Wegen gerechnet."""
    if a[1] != b[1] or (a[0] is None) != (b[0] is None):
        return False
    return a[0] is None or _nah(a[0], b[0])


# ------------------------------------------------------------------ Import: Wo hat das Ziel keinen eigenen Wert?

@dataclass(frozen=True)
class Gilt:
    """Zeit, in der in lzs ein Wert des Ziels galt."""

    von: datetime
    bis: datetime
    wert: tuple | None          # (Zahl, Text) zu Beginn, None = noch unterwegs, Wert hier nicht bekannt
    zeile: bool                 # beginnt mit einer Zeile (sonst: ein älterer Wert gilt wieder)


@dataclass
class Bestand:
    """Was in lzs vom Ziel schon da ist (siehe was_gilt)."""

    eigene: list[Gilt] = field(default_factory=list)       # hier galt ein eigener Wert
    kopien: list[Gilt] = field(default_factory=list)       # hier ein schon übernommener Wert der Quelle
    ausfaelle: list[datetime] = field(default_factory=list)    # hier meldete das Ziel einen Ausfall
    # ab hier der letzte gültige Wert, auch durch Pausen von lzs hindurch: (eigen?, (Zahl, Text)), None = keiner
    gemerkt: list[tuple[datetime, tuple | None]] = field(default_factory=list)
    pausen: list[tuple[datetime, datetime]] = field(default_factory=list)       # lzs lief nicht


@dataclass(frozen=True)
class Frei:
    """Zeit, in die Werte der Quelle dürfen."""

    von: datetime
    bis: datetime
    danach: tuple | None = None   # was am Ende stehen muss: None nichts (dort steht schon etwas), KEIN_WERT eine
    #                               Lücke, sonst der Wert des Ziels, der ab dort wieder gilt
    anfang: bool = True           # am Anfang den Wert schreiben, den die Quelle gerade hat
    wieder: tuple | None = None   # (Zeit, Zahl, Text): Dann gilt der eigene Wert von früher wieder (nach einer Pause)

    def als_liste(self) -> list:
        return [self.von.isoformat(), self.bis.isoformat(), list(self.danach) if self.danach else None, self.anfang,
                [self.wieder[0].isoformat(), *self.wieder[1:]] if self.wieder else None]

    @classmethod
    def aus_liste(cls, d: list) -> Frei:
        w = d[4]
        return cls(datetime.fromisoformat(d[0]), datetime.fromisoformat(d[1]), tuple(d[2]) if d[2] else None, bool(d[3]),
                   (datetime.fromisoformat(w[0]), w[1], w[2]) if w else None)


def was_gilt(zeilen: Iterable[tuple], ist_kopie: Callable[[datetime, float | None, str | None], bool],
             luecken: Iterable[tuple[datetime, datetime]] = (), ausstehend: Iterable[datetime] = (),
             gehalten: Iterable[tuple[datetime, float | None, str | None]] = (),
             bis: datetime | None = None) -> Bestand:
    """Wann galt in lzs ein Wert des Ziels? Getrennt nach eigenen Werten und schon übernommenen der Quelle.

    zeilen      Rohzeilen (zeit, zahl, text, status) wie von werte(..., 'roh'), dazu je Lücke eine an ihrem Beginn
    ist_kopie   stammt die Zeile aus einer früheren Übernahme derselben Quelle? Dann zählt sie nicht als eigen – sonst
                ließe sich ein abgebrochener Import nicht vervollständigen
    luecken     (Beginn, Ende) der Zeiten, in denen lzs selbst nicht lief: Danach gilt der alte Wert wieder
                (auch solche, die erst nach bis enden)
    ausstehend  Zeitpunkte eigener Werte, die noch auf dem Weg zum db-server sind
    gehalten    ganze Stunden, in denen laut lzs ein eigener Wert galt, ohne dass eine Rohzeile dafür da ist (Stunde,
                zahl, text): Ein älterer Wert gilt weiter, oder nur das Archiv hat dort etwas (dann ohne Zahl und Text)
    """
    b = Bestand(pausen=sorted(luecken))
    ereignisse: list[tuple] = []
    for zeit, zahl, text, status in zeilen:
        if status == "wert":
            ereignisse.append((zeit, 2, "kopie" if ist_kopie(zeit, zahl, text) else "eigen", (zahl, text)))
        else:
            ereignisse.append((zeit, 1, "aus" if status == "ausfall" else "luecke", None))
            if status == "ausfall" and not ist_kopie(zeit, None, None):
                b.ausfaelle.append(zeit)
    ereignisse += [(ende, 0, "weiter", None) for _beginn, ende in b.pausen if bis is None or ende < bis]
    eigene = sorted(e[0] for e in ereignisse if e[2] == "eigen")
    for beginn, ende in b.pausen:
        i = bisect_left(eigene, min(beginn + NACHZUEGLER, ende)) - 1
        if i >= 0 and eigene[i] >= beginn:
            ereignisse.append((eigene[i] + timedelta(microseconds=1), 1, "luecke", None))
    ereignisse += [(zeit, 2, "eigen", None) for zeit in ausstehend]
    for h, zahl, text in gehalten:
        ereignisse += [(h, 3, "haelt", (zahl, text)), (h + STUNDE, -1, "haelt_ende", None)]
    ereignisse.sort(key=lambda x: (x[0], x[1]))

    b.ausfaelle.sort()
    letzter: tuple | None = None            # (eigen?, Wert) der letzten gültigen Zeile, None nach einem Ausfall
    offen: tuple | None = None              # laufender Abschnitt: (eigen?, von, Wert, zeile)
    nur_gehalten = False                    # ... der nur auf der Auskunft "gilt weiter" beruht

    def wechseln(zeit: datetime, neu: tuple | None = None) -> None:
        nonlocal offen
        if offen is not None and zeit > offen[1]:
            liste = b.eigene if offen[0] else b.kopien
            if liste and liste[-1].bis == offen[1]:
                liste[-1] = Gilt(liste[-1].von, zeit, liste[-1].wert, liste[-1].zeile)     # schließt nahtlos an
            else:
                liste.append(Gilt(offen[1], zeit, offen[2], offen[3]))
        offen = neu

    for zeit, _rang, was, wert in ereignisse:
        if was in ("eigen", "kopie"):
            eigen = was == "eigen"
            if offen is None or offen[0] != eigen:
                wechseln(zeit, (eigen, zeit, wert, True))
            nur_gehalten = False
            letzter = (eigen, wert)
            b.gemerkt.append((zeit, letzter))
        elif was in ("aus", "luecke"):
            wechseln(zeit)
            nur_gehalten = False
            if was == "aus":
                letzter = None
                b.gemerkt.append((zeit, None))
        elif was == "weiter":
            if offen is None and letzter is not None:
                wechseln(zeit, (letzter[0], zeit, letzter[1], False))
        elif was == "haelt":
            if offen is None and (letzter is None or letzter[0]):
                wechseln(zeit, (True, zeit, wert, False))
                nur_gehalten = True
        elif nur_gehalten:      # haelt_ende
            wechseln(zeit)
            nur_gehalten = False
    if bis is not None:
        wechseln(bis)
    return b


def freie_zeiten(b: Bestand, von: datetime, bis: datetime, mindest: timedelta = LUECKE_MIN) -> list[Frei]:
    """Wo in [von, bis) kein eigener Wert des Ziels galt. Kurze Lücken zwischen zwei eigenen Werten bleiben."""
    def kopie_bei(t: datetime) -> bool:
        i = bisect_right(b.kopien, t, key=lambda k: k.von) - 1
        return i >= 0 and t < b.kopien[i].bis

    aus: list[Frei] = []

    def frei(x: datetime, y: datetime, danach: tuple | None, wieder: tuple | None = None) -> None:
        # An jeder Ausfall-Meldung des Ziels bräche auch der übernommene Wert ab: Dort beginnt ein neuer Abschnitt
        i, j = bisect_right(b.ausfaelle, x), bisect_left(b.ausfaelle, y)
        for t in sorted(set(b.ausfaelle[i:j])):
            aus.append(Frei(x, t, None, not kopie_bei(x)))
            x = t
        aus.append(Frei(x, y, danach, not kopie_bei(x), wieder))

    def rest(x: datetime) -> None:
        # Bis zum Ende des Zeitraums hat das Ziel nichts Eigenes. Danach?
        i = bisect_right(b.gemerkt, bis, key=lambda g: g[0]) - 1
        letzter = b.gemerkt[i][1] if i >= 0 else None
        if letzter is not None and not letzter[0]:
            frei(x, bis, None)          # Dort steht schon ein Wert der Quelle, er gilt weiter
            return
        wieder = None
        if letzter is not None and letzter[1] is not None:
            # Der Zeitraum endet, während lzs nicht lief: Danach gilt der eigene Wert von davor wieder
            ende = next((e for a, e in b.pausen if a <= bis < e), None)
            wieder = (ende, *letzter[1]) if ende is not None else None
        frei(x, bis, KEIN_WERT, wieder)

    a, links = von, False
    for e in b.eigene:
        if e.bis <= von:
            continue
        if e.von >= bis:
            break
        if e.von > a and not (links and e.von - a < mindest):
            frei(a, e.von, None if e.zeile else e.wert)
        a, links = max(a, e.bis), True
    if a < bis:
        rest(a)
    return aus


def volle_minute(t: datetime) -> datetime:
    """Erste volle Minute ab t."""
    m = t.replace(second=0, microsecond=0)
    return m if m == t else m + MINUTE


def zuschneiden(werte: list[tuple], letzter: tuple | None, frei: Iterable[Frei], a: datetime, b: datetime,
                erlaubt: Callable[[datetime], bool] = lambda _t: True) -> tuple[list[tuple], int]:
    """Zeilen der Quelle im Fenster [a, b) auf die freien Zeiten des Ziels zuschneiden.

    werte     (zeit, zahl, text, attr_json, attr_hash) der Quelle, aufsteigend; ohne Zahl und Text: ab hier kein Wert
    letzter   (zahl, text), der zu Beginn des Fensters bei der Quelle galt; None: keiner
    Rückgabe  (Zeilen für das Ziel, Zahl der Zeilen, für die dort kein Platz ist)

    Am Anfang einer freien Zeit steht der Wert, den die Quelle gerade hat – sonst fehlte er bis zu ihrer nächsten
    Änderung, bei einem ruhigen Sensor vielleicht für immer. Er bekommt die nächste volle Minute als Zeitpunkt; daran
    erkennt ihn ein zweiter Lauf wieder (Home Assistant liefert nie genau zur vollen Minute). Am Ende steht, was
    Frei.danach verlangt.
    """
    aus: list[tuple] = []
    alle, werte, gilt = werte, [], letzter is not None
    for w in alle:
        ist_wert = w[1:3] != KEIN_WERT
        if ist_wert or gilt:        # „kein Wert“ nach „kein Wert“ sagt nichts Neues
            werte.append(w)
        gilt = ist_wert
    zeiten = [w[0] for w in werte]
    genommen = 0

    def stand(t: datetime) -> tuple | None:
        """Wert der Quelle zum Zeitpunkt t."""
        i = bisect_right(zeiten, t) - 1
        if i < 0:
            return letzter
        w = werte[i][1:3]
        return w if w != KEIN_WERT else None

    for f in frei:
        if f.bis < a or f.von >= b:
            continue
        ende = f.bis - SEKUNDE if f.danach == KEIN_WERT else f.bis      # Platz für die Lücke am Ende
        i, j = bisect_left(zeiten, max(f.von, a)), bisect_left(zeiten, min(ende, b))
        genommen += max(0, j - i)
        aus += werte[i:j]
        m = volle_minute(f.von)
        if f.anfang and a <= m < b and m < ende and bisect_left(zeiten, f.von) == bisect_right(zeiten, m):
            w = stand(m)
            if w is not None and erlaubt(m):
                aus.append((m, *w, None, None))
        if f.danach is None:
            continue
        if f.danach == KEIN_WERT:
            if a <= ende < b and stand(ende) is not None:
                aus.append((ende, None, None, None, None))
            if a <= ende < b and f.wieder is not None:
                aus.append((*f.wieder, None, None))
        elif a < f.bis <= b:
            aus.append((f.bis, *f.danach, None, None))
    aus.sort(key=lambda w: w[0])
    return aus, len(werte) - genommen


# ------------------------------------------------------------------ Import ins Archiv: ganze Stunden

@dataclass
class ArchivPlan:
    stunden: list[datetime] = field(default_factory=list)     # hierhin kommen Werte der Quelle
    marken: list[datetime] = field(default_factory=list)      # hier steht statt eines Werts eine Lücke
    da: list[datetime] = field(default_factory=list)          # hier steht der Wert der Quelle schon
    belegt: int = 0                                           # Stunden der Quelle, in denen das Ziel eigene Werte hat
    eigene: list[tuple[datetime, float]] = field(default_factory=list)   # eigene Zahlwerte (Stunde, Wert)


def archiv_planen(ziel: dict[datetime, tuple], quelle: dict[datetime, tuple], von: datetime, bis: datetime,
                  grenze: datetime, weiter: bool = False) -> ArchivPlan:
    """In welche Stunden von [von, bis) Archivwerte der Quelle kommen, und wo danach eine Lücke stehen muss.

    ziel    Stunde -> (wert, text, status) wie von werte(..., '60'), eine Stunde über bis hinaus
    quelle  Stunde -> (Zahl, Text), wie sie das Archiv bekäme
    grenze  bis hierhin nimmt das Archiv Stunden an (start_neu)
    weiter  schließt an bis lückenlos ein weiteres Stück derselben Quelle an (Rohzone)?

    Die Lücke kommt in die erste Stunde nach einem Stück, wenn das Ziel dort nichts hat – auch, wo die Quelle selbst
    zwischendurch ausfiel. Nimmt das Archiv diese Stunde nicht mehr an, tritt sie an die Stelle der letzten.
    """
    p = ArchivPlan()
    eigen: bool | None = None       # Stammt der Wert, der gerade weiter gilt, vom Ziel? None: noch keiner gesehen
    platz: set[datetime] = set()
    da: set[datetime] = set()
    block: list[datetime] = []      # freie Stunden am Stück
    h = von
    while h <= bis:
        wert, text, status = ziel.get(h, (None, None, "keine_daten"))
        if status == "wert":
            w = quelle.get(h)
            eigen = w is None or not gleich(w, (wert, text))
            if not eigen:
                da.add(h)
            elif wert is not None and h < bis:
                p.eigene.append((h, wert))
            block = []
        elif status == "unveraendert" and eigen is not False:
            # Hier gilt ein älterer eigener Wert weiter. Kämen davor Werte der Quelle hinein, gälte ab hier deren letzter.
            eigen = True
            platz.difference_update(block)
            block = []
        else:
            platz.add(h)
            block.append(h)
        h += STUNDE
    for h in sorted(quelle):
        if von <= h < bis:
            if h in da:
                p.da.append(h)
            elif h in platz:
                p.stunden.append(h)
            else:
                p.belegt += 1
    letzte: set[datetime] = set()
    for h in sorted({*p.stunden, *(d for d in da if d < bis)}):
        n = h + STUNDE
        if (n in quelle and n < bis) or n not in platz or (n >= bis and weiter):
            continue
        if n < grenze:
            p.marken.append(n)
        elif h in platz:
            p.marken.append(h)
            letzte.add(h)
    p.stunden = [h for h in p.stunden if h not in letzte]
    return p


def bereiche(stunden: list[datetime]) -> list[tuple[datetime, datetime]]:
    """Aufsteigende Stunden zu Bereichen [von, bis) zusammenfassen."""
    aus: list[tuple[datetime, datetime]] = []
    for h in stunden:
        if aus and aus[-1][1] == h:
            aus[-1] = (aus[-1][0], h + STUNDE)
        else:
            aus.append((h, h + STUNDE))
    return aus


def in_bereichen(h: datetime, liste: list[tuple[datetime, datetime]]) -> bool:
    i = bisect_right(liste, h, key=lambda b: b[0]) - 1
    return i >= 0 and h < liste[i][1]


def naehte_import(quelle: list[tuple[datetime, float]], eigene: list[tuple[datetime, float]], verbrauch: Verbrauch, *,
                  steigend: bool, uebergang: str, delta: Callable[[float, float, bool], float]) -> list[Naht]:
    """Übergänge zwischen übernommenen Ständen und eigenen des Ziels (Zähler).

    quelle, eigene: (Zeit, Stand), aufsteigend. lzs speichert nur den Stand: Hier gibt es keine Summe, die den Sprung
    zwischen zwei Zählern herausrechnen könnte – darum wird gefragt, statt ihn stillschweigend zu speichern.
    """
    aus: list[Naht] = []
    folge = sorted([(t, 0, w) for t, w in quelle] + [(t, 1, w) for t, w in eigene])
    for (t_a, wer_a, a), (t_b, wer_b, b) in zip(folge, folge[1:]):
        if wer_a == wer_b:
            continue
        g = delta(a, b, steigend)
        art = uebergang
        if uebergang == UEBERGANG_PRUEFEN:
            art = UEBERGANG_FORTLAUFEND if abs(g) <= max(verbrauch.hoechstens(t_b - t_a), rundung(a, b)) else UNKLAR
        t_q, w_q, t_z, w_z = (t_a, a, t_b, b) if wer_a == 0 else (t_b, b, t_a, a)
        aus.append(Naht(art, 0.0 if art == UEBERGANG_NEU else g, t_q, w_q, t_z, w_z))
    return aus
