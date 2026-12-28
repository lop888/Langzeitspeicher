"""Rückweg lzs -> HA-Langzeitstatistik (Export): reine Logik ohne Home-Assistant-Abhängigkeiten.

Der Export schreibt Stundenwerte aus lzs in die Langzeitstatistik des HA-Recorders – das
Gegenstück zum Import (einlesen.py). Er dient dazu, eine verlorene oder lückenhafte HA-Statistik
aus lzs wieder zu füllen. Grundsätze:

  nur Stundenwerte   Die HA-Langzeitstatistik kennt genau eine Zeile je Stunde. Der Rohverlauf
                     (einzelne Zustände) lässt sich in HA nicht sauber zurückschreiben.
  Lücken bleiben     Stunden mit Ausfall oder ohne Daten werden nicht geschrieben. Stunden ohne
                     neuen Wert ("unveraendert": lzs führt den letzten Wert weiter) nur auf Wunsch –
                     ob der Sensor in dieser Zeit verfügbar war, weiß lzs nicht immer.
  nichts erfinden    lzs führt je Stunde Mittel und letzten Wert, kein Minimum/Maximum. Die gibt
                     es nur, wo sie sich exakt bestimmen lassen (Wert in der Stunde unverändert,
                     oder aus den noch vorhandenen Rohdaten). Sonst bleiben sie leer.
  Vorhandenes bleibt Standard ist "nur fehlende Stunden". Überschrieben wird nur auf ausdrücklichen
                     Wunsch.
  Zähler ohne Sprung Die fortlaufende Summe der HA-Statistik wird an vorhandene HA-Zeilen davor
                     oder danach angehängt; vorhandene Zeilen werden dafür nie verändert. Passt
                     eine gefüllte Lücke rechnerisch nicht an die nächste vorhandene Zeile, wird
                     sie gemeldet und (Standard) nicht geschrieben.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math

from .logik import einheit_gleich
from .paar_logik import Naht, Staende

STUNDE = timedelta(hours=1)
ANLAUF = timedelta(minutes=15)      # so lange nach einer Datenlücke können Sensoren noch anlaufen
ABSCHNITT = timedelta(minutes=5)    # in solchen Abschnitten rechnet HA seine Statistik

# Status einer Zeile aus werte() (SQL 014/017/018)
STATUS_WERT = "wert"
STATUS_UNVERAENDERT = "unveraendert"
STATUS_KEINE_DATEN = "keine_daten"
STATUS_GUELTIG = (STATUS_WERT, STATUS_UNVERAENDERT)

MODUS_FEHLENDE = "fehlende"
MODUS_UEBERSCHREIBEN = "ueberschreiben"
SCHREIBMODI = (MODUS_FEHLENDE, MODUS_UEBERSCHREIBEN)

ABWEICHUNG_UEBERSPRINGEN = "ueberspringen"
ABWEICHUNG_SCHREIBEN = "schreiben"
ABWEICHUNGEN = (ABWEICHUNG_UEBERSPRINGEN, ABWEICHUNG_SCHREIBEN)

ART_MITTEL = "mittel"
ART_SUMME = "summe"

# Woher die Art einer Statistik stammt, die HA noch nicht kennt
QUELLE_STATISTIK = "ha_statistik"     # HA führt die Statistik schon
QUELLE_ENTITAET = "ha_entitaet"       # state_class der Entität in HA
QUELLE_LOGBUCH = "lzs_logbuch"        # HA kennt die Entität nicht: state_class aus dem lzs-Logbuch (index_stand)
QUELLE_VORGABE = "vorgabe"            # ... und auch das Logbuch nicht: von Hand vorgegeben (art_unbekannt)

# Was mit Entitäten geschieht, deren Art weder HA noch das lzs-Logbuch kennt
VORGABE_UEBERSPRINGEN = "ueberspringen"
VORGABE_MESSWERT = "messwert"
VORGABE_ZAEHLER = "zaehler"
VORGABEN = (VORGABE_UEBERSPRINGEN, VORGABE_MESSWERT, VORGABE_ZAEHLER)

# Eine Langzeitstatistik der Quelle "recorder" rechnet HA nur für Sensoren (sensor/recorder.py).
STATISTIK_DOMAINS = frozenset({"sensor"})

# lzs-Arten (wie const.ART_MITTEL / ART_LETZTER, hier ohne Abhängigkeit wiederholt)
LZS_MITTEL = "mittel"
LZS_LETZTER = "letzter"

# Wie HA (sensor/recorder.py, reset_detected): fällt ein total_increasing-Zähler unter 90 % des
# vorigen Stands, beginnt ein neuer Zyklus bei 0. Kleinere Rückgänge zählen als negative Differenz.
RESET_ANTEIL = 0.9
# Zähler, die oft zurückspringen (z. B. stündliche Verbrauchszähler): Aus einem Stand je Stunde lässt
# sich ihre Summe nicht sicher nachrechnen – ein Rücksprung, nach dem der Zähler in derselben Stunde
# wieder über 90 % des vorigen Stands steigt, ist in den Stundenständen nicht zu sehen. Als "oft" gilt
# mehr als ein Rückgang je 12 Stunden (ein Tageszähler springt einmal in 24 Stunden), ab 3 Rückgängen.
# Gemessen wird an der vergangenen Zeit, nicht an der Zahl der Stunden mit neuem Wert: Ein PV-Tageszähler hat
# im Winter nur rund 8 Stunden am Tag einen neuen Wert, ein Rücksprung je Tag sähe sonst aus wie einer je 8
# Stunden (an echten Daten waren 29 von 37 so auffälligen Zählern Tageszähler).
RUECKSPRUNG_MIN = 3
RUECKSPRUNG_JE_STUNDEN = 12
# Ein echter Neubeginn landet nahe 0, ein sinkender Füllstand nicht. Der Akku-Inhalt (Wh) eines
# B2500 trägt total_increasing, sinkt beim Entladen aber stundenweise (1344 → 963 → 448). HA sieht die vielen
# kleinen Schritte und zieht sie ab; in den Stundenständen sieht 963 dagegen wie ein Neubeginn aus (+963 statt
# −381). Verdächtig ist deshalb ein Rückgang, nach dem mehr als die Hälfte, aber weniger als 90 % stehen bleibt.
# Machen solche mehr als ein Viertel der Rückgänge aus (Rückgänge unter 10 % mitgezählt als flach), gilt der
# Zähler als Füllstand: nichts schreiben. Rückgänge unter 10 % allein sind unbedenklich – die rechnet der Export
# wie HA als Abzug (ein Wechselrichter meldet seinen Gesamtertrag morgens gern ein paar Wh niedriger).
# Geprüft an 232 echten Zählern über 21 bis 51 Tage.
FLACH_ANTEIL = 0.5
FLACH_ANTEIL_RUECKGAENGE = 0.25
# state_class total mit last_reset (z. B. die Kosten-Sensoren des Energie-Dashboards): HA beginnt bei
# jeder Rücksetzung neu, lzs kennt last_reset nicht. Zu erkennen am Sprung auf höchstens ein Zehntel – ein
# total ohne last_reset (Bilanz, gespeicherte Energie) sinkt dagegen in Schritten.
NULL_ANTEIL = 0.1

# Warum ein Zähler unsicher ist (Plan.unsicher_grund)
UNSICHER_OFT = "oft"                    # springt zu oft zurück
UNSICHER_FUELLSTAND = "fuellstand"      # sinkt, statt neu zu beginnen
UNSICHER_LAST_RESET = "last_reset"      # total mit Rücksetzungen


def stunde_ab(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def stunde_auf(t: datetime) -> datetime:
    s = stunde_ab(t)
    return s if s == t else s + STUNDE


def exportgrenze(jetzt: datetime, abstand_h: int = 1) -> datetime:
    """Ende (ausschließlich) der exportierbaren Stunden: Stunden, die vor dieser Grenze beginnen.

    Die laufende Stunde und die davor bleiben HA selbst überlassen (HA schreibt die Statistik einer
    Stunde erst kurz nach ihrem Ende; lzs schließt seine Stundenstufe ebenfalls erst danach ab).
    """
    return stunde_ab(jetzt) - abstand_h * STUNDE


@dataclass(frozen=True)
class Stunde:
    """Eine Stunde aus lzs (werte(..., '60'))."""

    zeit: datetime
    wert: float | None
    status: str


@dataclass(frozen=True)
class Vorhanden:
    """Eine vorhandene Zeile der HA-Langzeitstatistik (gespeicherte Werte, nicht umgerechnet)."""

    mean: float | None = None
    min: float | None = None
    max: float | None = None
    state: float | None = None
    sum: float | None = None
    last_reset: datetime | None = None
    zeit: datetime | None = None    # Beginn der Stunde – nur bei der letzten Zeile vor dem Zeitraum gesetzt
    kurz: bool = False      # Kurzzeit-Zeile (5 Minuten) – nur bei der ersten Zeile nach dem Zeitraum

    @property
    def anker(self) -> bool:
        """Als Anker für die fortlaufende Summe brauchbar?"""
        return _zahl(self.sum) and _zahl(self.state)


def _zahl(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def brauchbar(s: Stunde) -> bool:
    return s.status in STATUS_GUELTIG and _zahl(s.wert)


def nah(a: float, b: float) -> bool:
    """Gleich bis auf Rechenungenauigkeit (Summen laufen über viele Additionen)."""
    return abs(a - b) <= max(1e-6, 1e-9 * max(abs(a), abs(b)))


@dataclass
class Plan:
    """Was für eine Entität geschrieben würde."""

    zeilen: list[dict] = field(default_factory=list)      # fertige Statistik-Zeilen (start + Werte)
    schon_da: int = 0          # Stunde hat in HA schon eine Zeile (Modus fehlende: bleibt)
    gleich: int = 0            # Überschreiben: Zeile hätte dieselben Werte – nicht geschrieben
    ueberschrieben: int = 0    # Überschreiben: vorhandene Zeile wird ersetzt
    luecken: int = 0           # Stunde in lzs ohne brauchbaren Wert (Ausfall, keine Daten, Text)
    negativ: int = 0           # total_increasing: negativer Stand, wie in HA ausgelassen
    ohne_minmax: int = 0       # Mittel geschrieben, Minimum/Maximum leer
    mit_minmax: int = 0
    abweichungen: list[dict] = field(default_factory=list)
    nicht_geschrieben: int = 0  # wegen Summen-Abweichung zurückgehaltene Stunden
    ruecksprunge: int = 0      # Zähler: Stunden, deren Stand unter dem der vorigen liegt
    unsicher: bool = False     # Summe nicht sicher nachzurechnen – nichts geschrieben (siehe RUECKSPRUNG_*, FLACH_*)
    unsicher_grund: str | None = None   # UNSICHER_*
    beginn_negativ: float | None = None  # Summe der neuen ersten Zeile der ganzen Statistik, falls unter 0
    ohne_anschluss: int = 0    # Zähler: Stunden am Ende ohne HA-Zeile danach, zurückgestellt (siehe plan_summe)
    unveraendert: int = 0      # Stunden ohne neuen Wert, nicht geschrieben (siehe ohne_unveraenderte)
    nachlauf: int = 0          # weggelassene "unveraendert"-Stunden einer Entität, die es in HA nicht mehr gibt
    ohne_daten: bool = False   # keine einzige brauchbare Stunde – die Zähler gelten trotzdem
    naehte: list[Naht] = field(default_factory=list)   # Übergänge zwischen zwei Zählern (siehe paar_logik)
    unklar: Naht | None = None   # ... einer davon ist nicht glaubhaft: nichts geschrieben


# ------------------------------------------------------------------ Einordnen

GRUND_LAST_RESET = ("Zähler mit last_reset (state_class total, z. B. Kosten im Energie-Dashboard): HA beginnt bei jeder "
                    "Rücksetzung neu, lzs kennt die Rücksetzungen nicht – die Summe wäre falsch")


@dataclass(frozen=True)
class Einordnung:
    art: str | None            # ART_MITTEL / ART_SUMME, None = nicht exportierbar
    steigend: bool = True      # Summe: wie total_increasing behandeln (Reset bei starkem Rückgang)
    neu: bool = False          # HA kennt die Statistik noch nicht (wird angelegt)
    einheit: str | None = None
    grund: str | None = None   # warum nicht exportierbar
    hinweis: str | None = None
    quelle: str | None = None  # QUELLE_*: woher die Art stammt
    kein_ziel: bool = False    # nicht statistikfähig (z. B. Automation, Schalter) – kein Mangel, nur gezählt
    device_class: str | None = None   # für die Einheitenklasse einer neuen Statistik (wie HA)


def einordnen(*, meta: dict | None, state_class: str | None, einheit_zustand: str | None,
              entitaet_vorhanden: bool, lzs_art: str, lzs_einheit: str | None,
              neu_anlegen: bool, domain: str = "sensor", gemerkt: dict | None = None,
              art_unbekannt: str = VORGABE_UEBERSPRINGEN, zustand_unklar: bool = False,
              device_class: str | None = None, last_reset: bool = False) -> Einordnung:
    """Welche Art Statistik für diese Entität geschrieben wird – oder warum keine.

    meta: vorhandene HA-Statistik als {"summe": bool, "mittel": bool, "kreis": bool, "einheit": str|None}
    oder None. state_class/einheit_zustand: vom aktuellen Zustand der Entität (falls vorhanden).

    HA kennt weder Statistik noch Entität (frisch aufgesetztes oder wiederhergestelltes HA,
    Gerät längst entfernt): Die Art stammt dann aus dem lzs-Logbuch.
      gemerkt        letzter bekannter Stand der Entität aus dem Logbuch (index_stand) als
                     {"state_class": ..., "einheit": ...} oder None, wenn das Logbuch sie nicht kennt.
      art_unbekannt  Vorgabe von Hand für Entitäten, deren state_class auch das Logbuch nicht kennt
                     (VORGABE_*). Geraten wird nie – auch nicht nach der Einheit.
      zustand_unklar Die Entität gibt es in HA, sie ist aber gerade nicht verfügbar und trägt deshalb
                     keine state_class: wie eine unbekannte behandelt (Logbuch, sonst Vorgabe).
      domain         Für andere als Sensoren führt HA keine Langzeitstatistik: kein_ziel.
      device_class   der Entität (sonst aus dem Logbuch) – HA wählt danach die Einheitenklasse (ppm bei
                     Kohlenmonoxid ist eine andere Klasse als ppm allgemein).

      last_reset     Die Entität trägt last_reset. Mit state_class total beginnt HA damit bei jeder
                     Rücksetzung neu, lzs kennt sie nicht: nicht exportierbar. (Bei total_increasing
                     übergeht HA last_reset, z. B. beim Verbrauchszähler-Helfer – dort ohne Bedeutung.)

    vorhandene Summen-Statistik, Entität fehlt: Ob der Zähler fallen darf (total) oder bei einem
    starken Rückgang neu beginnt (total_increasing), steht nicht in der HA-Statistik. Das Logbuch gilt dafür
    nur, wenn seine Einheit zur Statistik passt; widerspricht es, wird nicht entschieden (Ausnahme: Vorgabe
    art_unbekannt = zaehler, dann wie total_increasing).
    """
    if art_unbekannt not in VORGABEN:
        raise ValueError(f"Unbekannte Angabe art_unbekannt {art_unbekannt!r}, erlaubt: {', '.join(VORGABEN)}")
    hinweis = None
    if meta is not None:
        if meta.get("kreis"):
            return Einordnung(None, grund="Kreismittel (Winkel, z. B. Windrichtung) wird nicht unterstützt")
        if meta.get("summe"):
            art = ART_SUMME
        elif meta.get("mittel"):
            art = ART_MITTEL
        else:
            return Einordnung(None, grund="HA-Statistik führt weder Mittel noch Summe")
        einheit_ha = meta.get("einheit")
        neu = False
        quelle = QUELLE_STATISTIK
        if art == ART_SUMME and state_class is None and gemerkt is not None:
            # Entität fehlt (oder ist nicht verfügbar): ob der Zähler fallen darf, weiß nur noch das Logbuch
            sc = gemerkt.get("state_class")
            if sc in ("total", "total_increasing") and einheit_gleich(gemerkt.get("einheit"), einheit_ha):
                state_class = sc
            elif art_unbekannt == VORGABE_ZAEHLER:
                state_class = "total_increasing"
                hinweis = ("Zählerart nach der Vorgabe art_unbekannt (wie total_increasing) – das lzs-Logbuch "
                           "widerspricht der HA-Statistik")
            else:
                return Einordnung(None, grund=(
                    f"Zählerart widersprüchlich: Die HA-Statistik führt eine Summe in {einheit_ha or 'ohne Einheit'}, "
                    f"das lzs-Logbuch kennt die Entität mit state_class {sc or 'keine'} in "
                    f"{gemerkt.get('einheit') or 'ohne Einheit'}. Ob der Zähler fallen darf oder bei einem "
                    "Rückgang neu beginnt, ist damit offen (von Hand: art_unbekannt zaehler)"))
    else:
        if domain not in STATISTIK_DOMAINS:
            # Vor neu_anlegen – sonst zählten Schalter & Co. je nach Schalter mal so, mal so
            return Einordnung(None, kein_ziel=True,
                              grund=f"nicht statistikfähig – für {domain} führt HA keine Langzeitstatistik")
        if not neu_anlegen:
            return Einordnung(None, grund="keine Statistik in HA (neu_anlegen ist aus)")
        quelle = QUELLE_ENTITAET
        einheit_ha = einheit_zustand
        if not entitaet_vorhanden or (zustand_unklar and state_class is None):
            wo = "die Entität gibt es in HA nicht" if not entitaet_vorhanden else "die Entität ist in HA nicht verfügbar"
            sc = (gemerkt or {}).get("state_class")
            if sc in ("total", "total_increasing", "measurement", "measurement_angle"):
                state_class = sc
                einheit_ha = gemerkt.get("einheit")
                quelle = QUELLE_LOGBUCH
                device_class = device_class or gemerkt.get("device_class")
            elif art_unbekannt != VORGABE_UEBERSPRINGEN:
                state_class = "measurement" if art_unbekannt == VORGABE_MESSWERT else "total_increasing"
                einheit_ha = gemerkt.get("einheit") if gemerkt is not None else lzs_einheit
                quelle = QUELLE_VORGABE
                device_class = device_class or (gemerkt or {}).get("device_class")
            elif gemerkt is not None:
                return Einordnung(None, grund=f"keine Statistik in HA, {wo}, und laut lzs-Logbuch hatte sie "
                                              f"state_class {sc or 'keine'} – HA führte dafür keine Langzeitstatistik "
                                              "(von Hand: art_unbekannt)")
            else:
                return Einordnung(None, grund=f"keine Statistik in HA, {wo}, und das lzs-Logbuch kennt sie nicht "
                                              "– Art unbekannt (von Hand: art_unbekannt)")
            if not entitaet_vorhanden and state_class in ("total", "total_increasing"):
                # nur für Zähler ein Hinweis (der Messwert braucht keinen) und ohne „angelegt“ –
                # ob geschrieben wird, steht erst nach dem Rechnen fest
                woher = ("dem lzs-Logbuch" if quelle == QUELLE_LOGBUCH else "der Vorgabe art_unbekannt")
                hinweis = (f"Zähler ohne Entität in HA, Art nach {woher} (state_class {state_class}). Legt HA die "
                           "Entität später wieder an, zählt es die Summe ab 0 weiter: dann den Export für diese "
                           "Entität mit modus ueberschreiben wiederholen – vom ersten Wert bis vor HAs erste "
                           "eigene Stunde")
        if state_class in ("total", "total_increasing"):
            art = ART_SUMME
        elif state_class == "measurement":
            art = ART_MITTEL
        elif state_class == "measurement_angle":
            return Einordnung(None, grund="keine Statistik in HA und state_class measurement_angle – "
                                          "Kreismittel (Winkel, z. B. Windrichtung) wird nicht unterstützt")
        else:
            return Einordnung(None, grund=f"keine Statistik in HA und state_class {state_class or 'fehlt'} "
                                          "– HA führt dafür keine Langzeitstatistik")
        neu = True
    if not einheit_gleich(lzs_einheit, einheit_ha):
        return Einordnung(None, grund=f"Einheit in lzs ({lzs_einheit or 'keine'}) weicht von der "
                                      f"HA-Statistik ab ({einheit_ha or 'keine'})")
    if art == ART_SUMME and lzs_art != LZS_LETZTER:
        return Einordnung(None, grund="in lzs als Mittelwert geführt – der Zählerstand je Stunde fehlt")
    if art == ART_MITTEL and lzs_art != LZS_MITTEL:
        return Einordnung(None, grund="in lzs nur der letzte Wert je Stunde – kein Stundenmittel")
    if art == ART_SUMME and state_class == "total" and last_reset:
        return Einordnung(None, grund=GRUND_LAST_RESET)
    steigend = state_class != "total"
    if art == ART_SUMME and state_class not in ("total", "total_increasing"):
        hinweis = "Zählerart unbekannt (Entität ohne state_class) – wie total_increasing behandelt"
    elif art == ART_SUMME and state_class == "total":
        zusatz = ("state_class total: Rücksetzungen über last_reset kennt lzs nicht – die Summe folgt "
                  "allein den Differenzen der Stundenstände")
        hinweis = f"{hinweis}. {zusatz}" if hinweis else zusatz
    return Einordnung(art, steigend=steigend, neu=neu, einheit=einheit_ha, hinweis=hinweis, quelle=quelle,
                      device_class=device_class if neu else None)


# ------------------------------------------------------------------ Mittelwerte

def plan_mittel(stunden: Iterable[Stunde], vorhanden: dict[datetime, Vorhanden], modus: str,
                minmax: dict[datetime, tuple[float, float]] | None = None,
                mittel: dict[datetime, float] | None = None, fremd: bool = False) -> Plan:
    """Statistik-Zeilen für einen Messwert (Mittel je Stunde).

    Mittel: aus den Rohdaten, wo es sich dort bestimmen ließ (mittel, siehe RohLauf) – sonst das
    Stundenmittel aus lzs. Das führt den letzten Wert auch durch einen bekannten Ausfall weiter.
    Minimum/Maximum: bei "unveraendert" gleich dem Wert (in der Stunde gab es keinen anderen),
    sonst aus minmax (aus Rohdaten bestimmt), sonst leer. Beim Überschreiben bleibt ein vorhandenes
    Minimum/Maximum stehen, wenn lzs keines hat und das neue Mittel dazwischen liegt.
    fremd: Die lzs-Stunden gehören zu einer anderen Entität als die HA-Zeilen. Deren Minimum/Maximum gehört
    dann nicht zum neuen Mittel, auch wenn es zufällig dazwischen liegt – es bleibt nur, wo schon dasselbe Mittel steht (aus
    einem früheren Export derselben Quelle).
    """
    if modus not in SCHREIBMODI:
        raise ValueError(f"Unbekannter Schreibmodus {modus!r}, erlaubt: {', '.join(SCHREIBMODI)}")
    minmax = minmax or {}
    mittel = mittel or {}
    plan = Plan()
    for s in stunden:
        if not brauchbar(s):
            plan.luecken += 1
            continue
        alt = vorhanden.get(s.zeit)
        if alt is not None and modus == MODUS_FEHLENDE:
            plan.schon_da += 1
            continue
        w = float(s.wert if s.status == STATUS_UNVERAENDERT else mittel.get(s.zeit, s.wert))
        if s.status == STATUS_UNVERAENDERT:
            mn = mx = w
        elif s.zeit in minmax:
            mn, mx = minmax[s.zeit]
            # Das Mittel liegt nie außerhalb (Rundung beim Zeitmittel): Grenzen nötigenfalls weiten
            mn, mx = min(mn, w), max(mx, w)
        elif (alt is not None and _zahl(alt.min) and _zahl(alt.max) and alt.min <= w <= alt.max
              and (not fremd or (_zahl(alt.mean) and nah(alt.mean, w)))):
            mn, mx = alt.min, alt.max
        else:
            mn = mx = None
        if alt is not None:
            if _zahl(alt.mean) and nah(alt.mean, w) and _gleich(alt.min, mn) and _gleich(alt.max, mx):
                plan.gleich += 1
                continue
            plan.ueberschrieben += 1
        if mn is None:
            plan.ohne_minmax += 1
        else:
            plan.mit_minmax += 1
        plan.zeilen.append({"start": s.zeit, "mean": w, "min": mn, "max": mx})
    return plan


def _gleich(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return nah(a, b)


# ------------------------------------------------------------------ Mittel und Min/Max aus Rohdaten

def rohstrecken(noetig: list[datetime], mit_wert: Iterable[datetime], roh_ab: datetime, sprung: timedelta,
                ) -> list[tuple[datetime, datetime]]:
    """Welche Strecken [von, bis) der Rohdaten braucht RohLauf für diese Stunden eines Messwerts?

    Jede Stunde braucht den Wert, der zu ihrem Beginn galt: Er kam in der Stunde davor oder, war der Sensor länger
    still, in der letzten Stunde mit einem Wert. Von dort an muss die Kette lückenlos sein. Was zwischen zwei
    gesuchten Stunden darüber hinaus liegt, wird ausgelassen, wenn es länger ist als "sprung" – sonst würde für zwei
    fehlende Stunden im Abstand von neun Tagen alles dazwischen gelesen.
    noetig: aufsteigend, alle in mit_wert enthalten.
    """
    alle = sorted(mit_wert)
    menge = set(alle)
    aus: list[tuple[datetime, datetime]] = []
    for h in noetig:
        von = h - STUNDE
        if von not in menge:
            i = bisect_left(alle, von)
            if i and alle[i - 1] >= roh_ab:
                von = alle[i - 1]
        if aus and von - aus[-1][1] <= sprung:
            aus[-1] = (aus[-1][0], h + STUNDE)
        else:
            aus.append((von, h + STUNDE))
    return aus


class RohLauf:
    """Minimum/Maximum und Mittel je Stunde aus Rohzeilen, über mehrere Abfragefenster hinweg.

    Rohzeilen (zeit, wert, text, status) wie von werte(..., 'roh'), zeitlich aufsteigend und
    lückenlos aneinandergereiht (jedes Fenster schließt an das vorige an). Der Wert zu
    Stundenbeginn zählt mit (er galt in der Stunde, bis der nächste kam) – wie in HA. Ist er
    unbekannt (noch keine Rohzeile gesehen), gibt es für diese Stunde kein Ergebnis;
    ebenso für Stunden ohne eigene Rohzeile (dafür ist "unveraendert" in plan_mittel zuständig).

    Gerechnet wird wie in HA – je 5-Minuten-Abschnitt ein zeitgewichtetes Mittel, das
    Stundenmittel ist das Mittel der Abschnitte, in denen es einen Wert gab (self.mittel). Eine Zeile
    ohne Zahl (Ausfall, keine Daten, Text) übergeht HA innerhalb des Abschnitts; für die folgenden
    gilt danach kein Wert mehr, bis wieder eine Zahl kommt.

    Nach einer Datenlücke (lzs lief nicht) schreibt lzs nur Werte, die sich geändert haben. Fehlt eine
    neue Zeile, hat sich der Sensor also nicht geändert – oder er war danach selbst weg, ohne dass lzs das aufzeichnet
    (Startsperre, Sperr-Profil). Der alte Wert gilt weiter, außer die nächste Zeile kam in der Lücke oder kurz danach
    (HA lief an) oder bringt denselben Wert noch einmal (dann war der Sensor dazwischen weg).
    luecken: Beginn und Ende je Lücke; ohne Ende bleibt der Wert bis zur nächsten Rohzeile unbekannt.

    Diese nächste Zeile kann hinter dem Abfragefenster liegen (offene_luecke) – dann gibt der Aufrufer sie als
    "naechste" mit. Sonst fehlte dem Mittel der Stunde, in der die Lücke begann, die Zeit danach.
    """

    def __init__(self, luecken: Iterable[tuple[datetime, datetime]] = ()) -> None:
        self.luecken = list(luecken)
        self.vor_luecke: tuple[float, datetime] | None = None    # (Wert davor, Ende) einer noch offenen Entscheidung
        self.letzter: float | None = None
        self.bekannt = False      # Zustand zu Beginn der nächsten Stunde bekannt?
        self.mittel: dict[datetime, float] = {}    # Stundenmittel wie in HA, zu jeder Stunde des Ergebnisses

    def _nehmen(self, p: tuple) -> None:
        self.letzter = float(p[1]) if _zahl(p[1]) else None
        if p[3] != STATUS_KEINE_DATEN:
            self.bekannt = True     # Eine Lücke sagt nichts über den Zustand – war er unbekannt, bleibt er es

    def offene_luecke(self, punkte: list[tuple]) -> datetime | None:
        """Ist die letzte Zeile des Fensters eine Datenlücke, über die erst die Zeile danach entscheidet? Dann ihr Ende."""
        if not punkte or punkte[-1][3] != STATUS_KEINE_DATEN:
            return None
        return next((e for b, e in self.luecken if b <= punkte[-1][0] < e), None)

    def _luecken_schliessen(self, punkte: list[tuple], von: datetime, naechste: tuple | None = None) -> list[tuple]:
        """Entscheiden, ob der Wert von vor einer Datenlücke danach weiter galt (siehe Klasse)."""
        aus: list[tuple] = []
        stand = self.letzter
        for i, p in enumerate(punkte):
            if p[3] == STATUS_KEINE_DATEN and p[1] is None and p[2] is None:
                alt = stand if self.vor_luecke is None else self.vor_luecke[0]
                ende = next((e for b, e in self.luecken if b <= p[0] < e), None)
                self.vor_luecke = None if alt is None or ende is None else (alt, ende)
                danach = punkte[i + 1] if i + 1 < len(punkte) else naechste
                if (stand is not None and self.vor_luecke is not None and danach is not None
                        and self._galt_weiter(danach)):
                    self.vor_luecke = None
                    continue               # galt durchgehend: die Lückenzeile entfällt
            elif self.vor_luecke is not None:
                # erste Zeile nach der Lücke
                alt, ende = self.vor_luecke
                if self._galt_weiter(p):
                    aus.append((max(ende, von), alt, None, STATUS_WERT))
                self.vor_luecke = None
            stand = float(p[1]) if _zahl(p[1]) else None
            aus.append(p)
        return aus

    def _galt_weiter(self, naechste: tuple) -> bool:
        """Spricht die erste Zeile nach der Lücke dafür, dass der alte Wert bis zu ihr galt?"""
        alt, ende = self.vor_luecke
        if naechste[3] == STATUS_KEINE_DATEN or naechste[0] <= ende + ANLAUF:
            return False
        # derselbe Wert noch einmal: Eine Zeile gibt es nur, weil der Sensor dazwischen weg war
        return not (_zahl(naechste[1]) and float(naechste[1]) == alt)

    def stunden(self, punkte: list[tuple], von: datetime, bis: datetime, naechste: tuple | None = None,
                ) -> dict[datetime, tuple[float, float]]:
        """Minimum/Maximum aller ganzen Stunden in [von, bis) – von/bis auf der vollen Stunde.
        naechste: erste Rohzeile ab bis, nur nötig nach offene_luecke."""
        aus: dict[datetime, tuple[float, float]] = {}
        punkte = self._luecken_schliessen([p for p in punkte if p[0] < bis], von, naechste)
        i, n = 0, len(punkte)
        h = von
        while h < bis:
            ende = h + STUNDE
            while i < n and punkte[i][0] < h:
                self._nehmen(punkte[i])
                i += 1
            start_bekannt, start = self.bekannt, self.letzter
            j = i
            while i < n and punkte[i][0] < ende:
                self._nehmen(punkte[i])
                i += 1
            werte = [float(p[1]) for p in punkte[j:i] if _zahl(p[1])]
            # Nur mit mindestens einer Rohzeile in der Stunde: Fehlen sie (Rohdaten inzwischen
            # gelöscht), wäre der mitgeführte Wert allein kein Minimum/Maximum dieser Stunde.
            if start_bekannt and werte:
                if start is not None:
                    werte.append(start)
                mn, mx = min(werte), max(werte)
                aus[h] = (mn, mx)
                # Rundung: das Mittel gleicher Werte läge sonst um das letzte Bit daneben
                self.mittel[h] = min(max(_stundenmittel(start, punkte[j:i], h), mn), mx)
            h = ende
        return aus


def _stundenmittel(start: float | None, punkte: list[tuple], h: datetime) -> float:
    """Stundenmittel wie in HA: Mittel der zeitgewichteten Mittel aller 5-Minuten-Abschnitte mit einem Wert.

    start: Wert zu Stundenbeginn (None: da galt keiner). punkte: Rohzeilen der Stunde, darunter mindestens eine Zahl.
    """
    mittel: list[float] = []
    i, n = 0, len(punkte)
    stand = start
    a = h
    for _ in range(12):
        b = a + ABSCHNITT
        # wie HA (_time_weighted_arithmetic_mean): ab dem ersten Wert des Abschnitts bis zu seinem Ende
        wert, ab, beginn, summe = stand, a, a, 0.0
        while i < n and punkte[i][0] < b:
            zeit = punkte[i][0]
            if _zahl(punkte[i][1]):
                if wert is None:
                    beginn = zeit
                else:
                    summe += wert * (zeit - ab).total_seconds()
                stand = wert = float(punkte[i][1])
                ab = zeit
            else:
                stand = None      # Ausfall/Text: gilt erst für den nächsten Abschnitt
            i += 1
        if wert is not None:
            summe += wert * (b - ab).total_seconds()
            mittel.append(summe / (b - beginn).total_seconds())
        a = b
    return sum(mittel) / len(mittel)


class RohZuwachs:
    """Zuwachs eines Zählers je Stunde aus den Rohdaten – genau wie HA ihn rechnet.

    lzs führt je Stunde nur den letzten Stand. Springt ein Zähler mitten in der Stunde zurück und steigt bis
    zum Stundenende wieder über 90 % des vorigen Stands, ist der Rücksprung in den Stundenständen nicht zu
    sehen (100 → 0 → 30 → 105: Stundenstände 100 und 105, also +5 statt +105). Solange die Rohdaten noch da
    sind (rund zehn Tage), wird der Zuwachs deshalb aus jedem einzelnen Wert gerechnet, mit derselben
    Rücksprung-Regel wie HA (delta).

    Rohzeilen (zeit, wert, text, status) zeitlich aufsteigend und lückenlos aneinandergereiht (wie RohLauf).
    Ergebnis je Stunde h: (Stand vor h, Stand am Ende von h, Zuwachs in h) – nur wenn der Stand vor h bekannt
    ist und die Stunde keine Lücke (Ausfall, keine Daten) enthält. Textzeilen übergeht HA, hier ebenso;
    negative Stände eines total_increasing-Zählers ebenso (HA lässt sie aus).
    """

    def __init__(self, steigend: bool = True) -> None:
        self.steigend = steigend
        self.letzter: float | None = None
        self.auf_null: dict[datetime, int] = {}    # Sprünge auf nahe 0 je Stunde (siehe auf_null)

    def _wert(self, wert) -> float | None:
        if not _zahl(wert):
            return None
        w = float(wert)
        return None if self.steigend and w < 0 else w

    def stunden(self, punkte: list[tuple], von: datetime, bis: datetime) -> dict[datetime, tuple[float, float, float]]:
        aus: dict[datetime, tuple[float, float, float]] = {}
        punkte = [p for p in punkte if p[0] < bis]
        i, n = 0, len(punkte)
        h = von
        while h < bis:
            ende = h + STUNDE
            while i < n and punkte[i][0] < h:
                self._schritt(punkte[i])
                i += 1
            start = stand = self.letzter
            zuwachs = 0.0
            ok = start is not None
            while i < n and punkte[i][0] < ende:
                vorher = self.letzter
                if self._schritt(punkte[i]):
                    if vorher is not None:
                        zuwachs += delta(vorher, self.letzter, self.steigend)
                        if auf_null(vorher, self.letzter):
                            self.auf_null[h] = self.auf_null.get(h, 0) + 1
                    stand = self.letzter
                elif self.letzter is None:
                    ok = False          # Lücke in der Stunde: Zuwachs unbekannt
                i += 1
            if ok and stand is not None:
                aus[h] = (start, stand, zuwachs)
            h = ende
        return aus

    def _schritt(self, p) -> bool:
        """Rohzeile übernehmen; True, wenn sie einen neuen Stand brachte."""
        w = self._wert(p[1])
        if w is not None:
            self.letzter = w
            return True
        if p[1] is None and p[2] is None:
            self.letzter = None         # Ausfall/keine Daten: ab hier kein Stand
        return False


# ------------------------------------------------------------------ Zähler (Summe)

def delta(alt: float, neu: float, steigend: bool) -> float:
    """Zuwachs der Summe von einem Stand zum nächsten, wie HA ihn rechnet."""
    if steigend and neu < RESET_ANTEIL * alt:
        return neu          # neuer Zyklus: der Zähler begann wieder bei 0
    return neu - alt


def rohstunden(stunden: Iterable[datetime], vorhanden: dict[datetime, Vorhanden], modus: str,
               vor: Vorhanden | None = None, nach: tuple[datetime, Vorhanden] | None = None,
               ) -> tuple[list[datetime], datetime | None]:
    """Für welche Stunden eines Zählers braucht plan_summe die Rohdaten?

    Nur für die, die geschrieben werden, und für die jeweils folgende (an ihr wird der Anschluss geprüft oder
    rückwärts gerechnet). Beim Nachholen weniger Stunden entfallen damit fast alle Rohdaten-Abfragen – sonst
    läse jeder Lauf für jeden Zähler zehn Tage Rohdaten, auch wenn nichts zu schreiben ist.

    Dazu die Stunde des Stands vor der ersten dieser Stunden (oder None): Von dort an muss die Kette lückenlos
    sein. Hat der Zähler tagelang geruht, liegt sie weiter zurück als der feste Vorlauf.
    """
    eigene = set(stunden)
    alle = eigene | {t for t, v in vorhanden.items() if v.anker}
    if vor is not None and vor.anker and vor.zeit is not None:
        alle.add(vor.zeit)
    if nach is not None and nach[1].anker:
        alle.add(nach[0])
    aus: list[datetime] = []
    vorher = letzte = None
    davor = False
    for t in sorted(alle):
        schreiben = t in eigene and (modus == MODUS_UEBERSCHREIBEN or t not in vorhanden)
        if schreiben or davor:
            if not aus:
                vorher = letzte
            aus.append(t)
        davor = schreiben
        letzte = t
    return aus, vorher


def auf_null(alt: float, neu: float) -> bool:
    """Sprung auf nahe 0 – bei einem total-Zähler das Zeichen für eine Rücksetzung über last_reset."""
    return alt > 0 and 0 <= neu <= NULL_ANTEIL * alt


def plan_summe(stunden: Iterable[Stunde], vorhanden: dict[datetime, Vorhanden], modus: str, *,
               steigend: bool = True, vor: Vorhanden | None = None,
               nach: tuple[datetime, Vorhanden] | None = None,
               bei_abweichung: str = ABWEICHUNG_UEBERSPRINGEN, offenes_ende: bool = True,
               unsicher_erlaubt: bool = False,
               zuwachs: dict[datetime, tuple[float, float, float]] | None = None,
               roh_auf_null: int = 0, staende: Staende | None = None) -> Plan:
    """Statistik-Zeilen für einen Zähler: Stand ("state") und fortlaufende Summe ("sum").

    stunden: lzs-Stunden mit dem letzten Stand der Stunde. vorhanden: HA-Zeilen im Zeitraum.
    vor: letzte HA-Zeile vor dem Zeitraum, nach: (Zeit, erste HA-Zeile nach dem Zeitraum).

    Die Summe läuft von einem Anker (vorhandene HA-Zeile mit Summe und Stand) vorwärts. Gibt es
    davor keinen Anker, werden die Stunden rückwärts an den nächsten Anker gehängt (die Summen
    davor können dann negativ sein – für HA zählt nur die Differenz). Gibt es gar keinen Anker,
    beginnt die Summe bei 0 wie bei einer neuen HA-Statistik.

    Trifft eine vorwärts gerechnete Strecke auf die nächste vorhandene Zeile und passt nicht
    (anderer Zuwachs als in lzs, z. B. Zählertausch oder in lzs fehlende Werte), ist das eine
    Abweichung: gemeldet und je nach bei_abweichung nicht geschrieben oder trotzdem geschrieben.
    Vorhandene Zeilen werden nie angepasst.

    offenes_ende=False: Stunden am Ende, nach denen keine HA-Zeile mehr kommt (kein Anker im Zeitraum
    danach, kein "nach"), werden zurückgestellt (ohne_anschluss) statt geschrieben. Das gilt für
    Entitäten, deren Statistik HA selbst weiterführt: HA rechnet seine Summe nur von seiner eigenen
    letzten Kurzzeit-Zeile weiter und beginnt ohne eine solche wieder bei 0 – unabhängig davon, was in
    der Langzeitstatistik steht. Ohne Anschluss an eine HA-Zeile danach spränge die Summe an der
    Nahtstelle. Sobald HA die erste eigene Zeile geschrieben hat, hängt der Export rückwärts daran.

    Grenze des Verfahrens: lzs kennt je Stunde nur den letzten Stand. Springt ein Zähler mitten in
    einer Stunde zurück, fehlt der Zuwachs dieser Stunde bis zum Rücksprung (zwischen zwei HA-Zeilen
    fällt das als Abweichung auf). Springt er oft zurück (plan.unsicher), wird ohne
    unsicher_erlaubt gar nichts geschrieben.

    zuwachs (aus RohZuwachs): Für Stunden, deren Rohdaten noch da sind, gilt der genaue Zuwachs
    statt der Differenz der Stundenstände – aber nur, wenn er an genau diese beiden Stände anschließt
    (lückenlos von Stunde zu Stunde, Stände gleich). Solche Paare zählen auch nicht als Rücksprung.
    Dazwischen dürfen Stunden ohne neuen Wert liegen (die lässt der Export in der Vorgabe weg): Die
    Rohdaten decken auch die Ruhezeit ab.

    unsicher (nichts geschrieben, außer mit unsicher_erlaubt) ist ein Zähler auch, wenn er ein
    Füllstand ist (FLACH_*) oder ein total mit Rücksetzungen über last_reset (NULL_ANTEIL; roh_auf_null: solche
    Sprünge in den Rohdaten, die zwischen zwei Stundenständen liegen können; oder HA hat last_reset gespeichert).
    Gesperrt wird nur, wenn wirklich eine Stunde zu schreiben ist, deren Zuwachs die Rohdaten nicht
    klären. Die Vergangenheit eines Zählers sperrt keine neuen Stunden, die sich genau rechnen lassen.
    beginn_negativ: Werden Stunden vor die allererste HA-Zeile gehängt, beginnt die Reihe unter 0. HA nimmt vor
    der ersten Zeile 0 an und zeigt deshalb im ersten Zeitabschnitt einmal diese Summe als "Verbrauch".

    staende: Die HA-Zeilen gehören zu einem anderen Zähler als die lzs-Stunden (Export in eine andere
    Entität). Gerechnet wird an ihnen dann nicht mit ihrem eigenen Stand, sondern mit dem, den staende nennt. Ein
    Übergang, der nicht glaubhaft ist, sperrt alles (plan.unklar).
    """
    if modus not in SCHREIBMODI:
        raise ValueError(f"Unbekannter Schreibmodus {modus!r}, erlaubt: {', '.join(SCHREIBMODI)}")
    if bei_abweichung not in ABWEICHUNGEN:
        raise ValueError(f"Unbekannte Angabe bei_abweichung {bei_abweichung!r}, erlaubt: {', '.join(ABWEICHUNGEN)}")
    plan = Plan()
    if staende is not None:
        plan.naehte, plan.unklar = list(staende.naehte), staende.unklar

    def stand_an(t: datetime | None, v: Vorhanden) -> float:
        """Stand an einer HA-Zeile, wenn die Rechnung dort ankommt."""
        return float(v.state) if staende is None else staende.an.get(t, float(v.state))

    def stand_ab(t: datetime | None, v: Vorhanden) -> float:
        """... und wenn sie von dort weitergeht."""
        return float(v.state) if staende is None else staende.ab.get(t, float(v.state))

    lz: dict[datetime, float] = {}
    for s in stunden:
        if not brauchbar(s):
            plan.luecken += 1
        elif steigend and s.wert < 0:
            plan.negativ += 1      # HA lässt negative Stände eines total_increasing-Zählers aus
        else:
            lz[s.zeit] = float(s.wert)

    zw = zuwachs or {}

    def genau(t_a: datetime | None, a: float, t_b: datetime) -> float | None:
        """Genauer Zuwachs von Stand a (Ende der Stunde t_a) zum Ende der Stunde t_b, falls aus Rohdaten bekannt."""
        if t_a is None or t_b not in zw:
            return None
        summe, stand, t = 0.0, a, t_a + STUNDE
        while t <= t_b:
            z = zw.get(t)
            if z is None or not nah(z[0], stand):
                return None
            summe += z[2]
            stand = z[1]
            t += STUNDE
        return summe

    def d(t_a: datetime | None, a: float, t_b: datetime, b: float) -> float:
        z = zw.get(t_b)
        if z is not None and nah(z[1], b):
            g = genau(t_a, a, t_b)
            if g is not None:
                return g
        return delta(a, b, steigend)

    zeiten = sorted(lz)
    zu_schreiben = {t for t in zeiten if modus == MODUS_UEBERSCHREIBEN or t not in vorhanden}
    # Die ganze Kette der Stände, an der gerechnet wird: lzs-Stunden, dazu HA-Zeilen ohne lzs-Stunde und die
    # Zeilen davor und danach (auch der Übergang von und zu ihnen wird geprüft). Gehören die HA-Zeilen
    # zu einem anderen Zähler, zählen nur die lzs-Stunden: Den Übergang prüft staende.
    kette: dict[datetime, float] = {}
    if staende is None:
        kette = {t: float(v.state) for t, v in vorhanden.items() if v.anker}
        if vor is not None and vor.anker and vor.zeit is not None:
            kette[vor.zeit] = float(vor.state)
        if nach is not None and nach[1].anker:
            kette[nach[0]] = float(nach[1].state)
    kette.update(lz)
    kz = sorted(kette)

    def unklar(a: datetime, b: datetime) -> bool:
        """Zuwachs von a nach b nicht aus den Rohdaten bekannt?"""
        return not (b in zw and nah(zw[b][1], kette[b]) and genau(a, kette[a], b) is not None)

    if steigend:
        paare = [(a, b) for a, b in zip(zeiten, zeiten[1:]) if unklar(a, b)]
        plan.ruecksprunge = sum(1 for a, b in paare if lz[b] < lz[a])
        spanne_h = sum((b - a) / STUNDE for a, b in paare)
        offene = [(a, b) for a, b in zip(kz, kz[1:]) if unklar(a, b)]
        faellt = [(a, b) for a, b in offene if kette[b] < kette[a]]
        flach = [(a, b) for a, b in faellt if kette[b] > FLACH_ANTEIL * kette[a]]
        betroffen = any(a in zu_schreiben or b in zu_schreiben for a, b in offene)
        if (len(flach) > FLACH_ANTEIL_RUECKGAENGE * len(faellt)
                and any(kette[b] < RESET_ANTEIL * kette[a] for a, b in flach)):
            plan.unsicher_grund = UNSICHER_FUELLSTAND
        elif plan.ruecksprunge >= RUECKSPRUNG_MIN and plan.ruecksprunge * RUECKSPRUNG_JE_STUNDEN > spanne_h + 1:
            plan.unsicher_grund = UNSICHER_OFT
    else:
        paare = list(zip(kz, kz[1:]))
        betroffen = bool(zu_schreiben)
        plan.ruecksprunge = sum(1 for a, b in paare if kette[b] < kette[a])
        null = max(roh_auf_null, sum(1 for a, b in paare if auf_null(kette[a], kette[b])))
        gemerkt = any(v is not None and v.last_reset is not None
                      for v in (*vorhanden.values(), vor, nach[1] if nach is not None else None))
        if gemerkt or (null and null > FLACH_ANTEIL_RUECKGAENGE * plan.ruecksprunge):
            plan.unsicher_grund = UNSICHER_LAST_RESET
    if plan.unsicher_grund is not None and betroffen and not unsicher_erlaubt:
        plan.unsicher = True
        return plan
    if plan.unklar is not None:
        return plan

    # anker: (Summe, Stand, Stunde des Stands – None, wenn unbekannt)
    anker: tuple[float, float, datetime | None] | None = (
        (float(vor.sum), stand_ab(vor.zeit, vor), vor.zeit) if vor is not None and vor.anker else None)
    offen: list[tuple[datetime, float]] = []    # lzs-Stunden vor dem ersten Anker
    strecke: list[dict] = []                    # seit dem letzten Anker vorwärts gerechnet
    strecke_geprueft = anker is not None        # Strecke hängt an einem HA-Anker (sonst frei gewählter Beginn)

    def zeile(t: datetime, stand: float, summe: float) -> dict | None:
        """Fertige Zeile – oder None, wenn die vorhandene schon genau so aussieht."""
        alt = vorhanden.get(t)
        if alt is not None:
            if alt.anker and nah(alt.state, stand) and nah(alt.sum, summe):
                plan.gleich += 1
                return None
            plan.ueberschrieben += 1
        return {"start": t, "state": stand, "sum": summe}

    def rueckwaerts(summe_a: float, stand_a: float, t_a: datetime) -> None:
        nonlocal offen
        neu = []
        s, naechster, t_n = summe_a, stand_a, t_a
        for t, w in reversed(offen):
            s -= d(t, w, t_n, naechster)
            naechster, t_n = w, t
            z = zeile(t, w, s)
            if z is not None:
                neu.append(z)
        plan.zeilen.extend(reversed(neu))
        offen = []

    def strecke_abschliessen(ziel: tuple[datetime, Vorhanden] | None) -> None:
        """Strecke übernehmen; trifft sie auf eine vorhandene Zeile, vorher den Anschluss prüfen."""
        nonlocal strecke
        if not strecke:
            return
        ok = True
        if ziel is not None and anker is not None and strecke_geprueft:
            t, v = ziel
            erwartet = anker[0] + d(anker[2], anker[1], t, stand_an(t, v))
            if not nah(erwartet, float(v.sum)):
                ok = bei_abweichung == ABWEICHUNG_SCHREIBEN
                plan.abweichungen.append({
                    "von": strecke[0]["start"], "bis": strecke[-1]["start"] + STUNDE, "anschluss": t,
                    "stunden": len(strecke), "differenz": erwartet - float(v.sum), "geschrieben": ok})
        geschrieben = [z for z in (zeile(r["start"], r["state"], r["sum"]) for r in strecke) if z is not None]
        if ok:
            plan.zeilen.extend(geschrieben)
        else:
            plan.nicht_geschrieben += len(geschrieben)
            # was zurückgehalten wird, zählt weder als überschrieben noch als gleich
            plan.ueberschrieben -= sum(1 for z in geschrieben if z["start"] in vorhanden)
        strecke = []

    for t in sorted(set(lz) | {t for t, v in vorhanden.items() if v.anker}):
        alt = vorhanden.get(t)
        hat_lz = t in lz
        if hat_lz and (alt is None or modus == MODUS_UEBERSCHREIBEN):
            w = lz[t]
            if anker is None:
                offen.append((t, w))
            else:
                anker = (anker[0] + d(anker[2], anker[1], t, w), w, t)
                strecke.append({"start": t, "state": w, "sum": anker[0]})
            continue
        if hat_lz:
            plan.schon_da += 1
        if alt is not None and alt.anker:
            if offen:
                rueckwaerts(float(alt.sum), stand_an(t, alt), t)
            else:
                strecke_abschliessen((t, alt))
            anker = (float(alt.sum), stand_ab(t, alt), t)
            strecke_geprueft = True

    nach_anker = nach if nach is not None and nach[1].anker else None
    if nach_anker is None and not offenes_ende:
        plan.ohne_anschluss = len(offen) + len(strecke)
        offen, strecke = [], []
    if offen:
        if nach_anker is not None:
            rueckwaerts(float(nach_anker[1].sum), stand_an(*nach_anker), nach_anker[0])
        else:
            # Gar kein Anker: Beginn wie eine neue HA-Statistik bei 0 – beim Überschreiben bei der
            # bisherigen Summe der ersten Stunde, damit sich der Nullpunkt der Reihe nicht verschiebt
            t0, w0 = offen[0]
            alt0 = vorhanden.get(t0)
            s = float(alt0.sum) if alt0 is not None and _zahl(alt0.sum) else 0.0
            stand, t_s = w0, t0
            for t, w in offen:
                s += d(t_s, stand, t, w) if t != t0 else 0.0
                stand, t_s = w, t
                z = zeile(t, w, s)
                if z is not None:
                    plan.zeilen.append(z)
            offen = []
    else:
        strecke_abschliessen(nach_anker)
    plan.zeilen.sort(key=lambda z: z["start"])
    if plan.zeilen and vor is None:
        erste = plan.zeilen[0]
        if erste["sum"] < 0 and not nah(erste["sum"], 0.0) and not any(t <= erste["start"] for t in vorhanden):
            plan.beginn_negativ = erste["sum"]
    return plan


def ohne_nachlauf(stunden: list[Stunde]) -> tuple[list[Stunde], int]:
    """Die "unveraendert"-Stunden nach dem letzten echten Wert weglassen.

    lzs führt den letzten Wert weiter, solange HA läuft – auch für eine Entität, die es in HA nicht
    mehr gibt. HA selbst schreibt für eine verschwundene Entität keine Statistik mehr. Für solche
    Entitäten endet der Export deshalb mit der letzten Stunde, in der wirklich ein Wert kam.
    Rückgabe: (Stunden, Anzahl weggelassener).
    """
    ende = len(stunden)
    while ende > 0 and stunden[ende - 1].status != STATUS_WERT:
        ende -= 1
    weg = sum(1 for s in stunden[ende:] if s.status == STATUS_UNVERAENDERT)
    return stunden[:ende], weg


def ohne_unveraenderte(stunden: list[Stunde]) -> tuple[list[Stunde], int]:
    """Die "unveraendert"-Stunden weglassen (Vorgabe des Exports). Rückgabe: (Stunden, Anzahl weggelassener).

    In einer solchen Stunde kam kein neuer Wert; werte() führt den letzten bekannten weiter, solange
    kein Ausfall und keine Datenlücke bekannt ist. Einen Ausfall des Sensors kennt lzs aber nur, wenn
    Fehler-Entitäten oder Ausfall-Markierungen (Lücken-Modus null/übergang) für ihn aktiv waren, eine
    Auszeit von HA erst seit es Lebenszeichen gibt (0.1.35) – für ältere Zeit und für Altdaten gar
    nicht. Dort hieße "unveraendert" schreiben: für eine Zeit, in der der Sensor vielleicht gar nicht
    lief, einen Wert in die HA-Statistik setzen, den HA selbst nie geschrieben hätte.
    Für Zähler ändert das Weglassen nichts an Summe und Verbrauch; bei Messwerten bleibt die Stunde leer.
    """
    rest = [s for s in stunden if s.status != STATUS_UNVERAENDERT]
    return rest, len(stunden) - len(rest)
