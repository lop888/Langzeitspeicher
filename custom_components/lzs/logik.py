"""Reine Entscheidungslogik ohne Home-Assistant-Abhängigkeiten.

Alles hier ist bewusst frei von HA-Importen, damit es ohne HA getestet werden kann
(siehe tests/test_logik.py).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from fnmatch import fnmatchcase, translate
from functools import lru_cache
import hashlib
import json
import math
import re
import unicodedata

ART_MITTEL = "mittel"
ART_LETZTER = "letzter"

MODE_DROP = "verwerfen"
MODE_NULL = "null"
MODE_MARK = "uebergang"

AKTION_SCHREIBEN = "schreiben"
AKTION_NULL = "null"
AKTION_VERWERFEN = "verwerfen"

BETA_MODE_LABEL = "nur_label"
BETA_MODE_WINDOW = "zeitfenster"
BETA_MODE_ALWAYS = "durchgehend"

_BOOL_WERTE = {"on": 1.0, "off": 0.0}
_ZAEHLER_KLASSEN = frozenset({"total", "total_increasing"})
_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


@dataclass(frozen=True)
class Fakten:
    """Was über eine Entität für die Filterentscheidung bekannt ist."""

    entity_id: str
    labels: frozenset[str] = frozenset()
    device_id: str | None = None
    area_id: str | None = None

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]


@dataclass
class Regeln:
    """Ein- und Ausschlussregeln aus den Optionen."""

    inc_entities: set[str] = field(default_factory=set)
    inc_labels: set[str] = field(default_factory=set)
    inc_devices: set[str] = field(default_factory=set)
    inc_areas: set[str] = field(default_factory=set)
    inc_domains: set[str] = field(default_factory=set)
    inc_globs: list[str] = field(default_factory=list)
    exc_entities: set[str] = field(default_factory=set)
    exc_labels: set[str] = field(default_factory=set)
    exc_devices: set[str] = field(default_factory=set)
    exc_areas: set[str] = field(default_factory=set)
    exc_domains: set[str] = field(default_factory=set)
    exc_globs: list[str] = field(default_factory=list)
    standard_alles: bool = True

    @classmethod
    def aus_optionen(cls, opt: dict) -> Regeln:
        def s(key: str) -> set[str]:
            return {str(v).strip() for v in opt.get(key) or [] if str(v).strip()}

        def g(key: str) -> list[str]:
            return [str(v).strip() for v in opt.get(key) or [] if str(v).strip()]

        return cls(
            inc_entities=s("inc_entities"), inc_labels=s("inc_labels"),
            inc_devices=s("inc_devices"), inc_areas=s("inc_areas"),
            inc_domains=s("inc_domains"), inc_globs=g("inc_globs"),
            exc_entities=s("exc_entities"), exc_labels=s("exc_labels"),
            exc_devices=s("exc_devices"), exc_areas=s("exc_areas"),
            exc_domains=s("exc_domains"), exc_globs=g("exc_globs"),
            standard_alles=opt.get("standard", "alles") != "nichts",
        )


def entscheide(regeln: Regeln, f: Fakten) -> bool:
    """Soll die Entität nach den Filterregeln gespeichert werden? (siehe entscheide_grund)"""
    return entscheide_grund(regeln, f)[0]


def entscheide_grund(regeln: Regeln, f: Fakten) -> tuple[bool, str]:
    """Entscheidung nach den Filterregeln plus die Regel, die gegriffen hat.

    Rangfolge (die erste zutreffende Regel gewinnt):
      1. Entität ausgeschlossen          -> nein
      2. Entität eingeschlossen          -> ja
      3. Label/Gerät/Bereich ausgeschl.  -> nein
      4. Label/Gerät/Bereich eingeschl.  -> ja
      5. Domain/Glob ausgeschlossen      -> nein
      6. Domain/Glob eingeschlossen      -> ja
      7. Standard
    """
    eid = f.entity_id
    if eid in regeln.exc_entities:
        return False, "Entität ausgeschlossen"
    if eid in regeln.inc_entities:
        return True, "Entität eingeschlossen"
    for ja, labels, geraete, bereiche, wort in (
        (False, regeln.exc_labels, regeln.exc_devices, regeln.exc_areas, "ausgeschlossen"),
        (True, regeln.inc_labels, regeln.inc_devices, regeln.inc_areas, "eingeschlossen"),
    ):
        treffer = sorted(f.labels & labels)
        if treffer:
            return ja, f"Label „{treffer[0]}“ {wort}"
        if f.device_id is not None and f.device_id in geraete:
            return ja, f"Gerät {wort}"
        if f.area_id is not None and f.area_id in bereiche:
            return ja, f"Bereich „{f.area_id}“ {wort}"
    for ja, domains, muster, wort in (
        (False, regeln.exc_domains, regeln.exc_globs, "ausgeschlossen"),
        (True, regeln.inc_domains, regeln.inc_globs, "eingeschlossen"),
    ):
        if f.domain in domains:
            return ja, f"Domain „{f.domain}“ {wort}"
        for p in muster:
            if fnmatchcase(eid, p):
                return ja, f"Muster „{p}“ {wort}"
    if regeln.standard_alles:
        return True, "Standard: alles speichern"
    return False, "Standard: nichts speichern"


def beta_erlaubt(aktiv: bool, modus: str | None, test_label: str | None, labels: frozenset[str],
                 minute: int | None, fenster_start: int, fenster_laenge: int,
                 nach_regeln: Callable[[], bool]) -> bool:
    """Beta-Entscheidung. Unbekannte Modi sind geschlossen (nichts schreiben).

    minute=None bedeutet: Zeitfenster nicht prüfen (für die Vorschau).
    nach_regeln wird nur ausgewertet, wenn der Modus die normalen Filter nutzt.
    """
    if not aktiv:
        return False
    if modus == BETA_MODE_LABEL:
        return bool(test_label) and test_label in labels
    if modus == BETA_MODE_WINDOW:
        if minute is not None and not im_fenster(minute, fenster_start, fenster_laenge):
            return False
        return nach_regeln()
    if modus == BETA_MODE_ALWAYS:
        return nach_regeln()
    return False


@dataclass
class AttributRegeln:
    """Für welche Entitäten Attribute gespeichert werden (Standard: für keine)."""

    entitaeten: set[str] = field(default_factory=set)
    labels: set[str] = field(default_factory=set)
    muster: list[str] = field(default_factory=list)

    @classmethod
    def aus_optionen(cls, opt: dict) -> AttributRegeln:
        if opt.get("attribute_speichern", True) is False:
            return cls()  # Hauptschalter aus: für niemanden
        return cls(
            entitaeten={str(v).strip() for v in opt.get("attribute_entitaeten") or [] if str(v).strip()},
            labels={str(v).strip() for v in opt.get("attribute_labels") or [] if str(v).strip()},
            muster=[str(v).strip() for v in opt.get("attribute_muster") or [] if str(v).strip()],
        )

    def erlaubt(self, f: Fakten) -> bool:
        # wie grund(), nur ohne den Text: läuft bei jeder Zustandsänderung
        return (f.entity_id in self.entitaeten or not self.labels.isdisjoint(f.labels)
                or any(fnmatchcase(f.entity_id, p) for p in self.muster))

    def grund(self, f: Fakten) -> tuple[bool, str]:
        if f.entity_id in self.entitaeten:
            return True, "Entität ausgewählt"
        treffer = sorted(f.labels & self.labels)
        if treffer:
            return True, f"Label „{treffer[0]}“ ausgewählt"
        for p in self.muster:
            if fnmatchcase(f.entity_id, p):
                return True, f"Muster „{p}“ ausgewählt"
        return False, "nicht ausgewählt (Standard: keine Attribute)"


@dataclass
class ModusRegeln:
    """Welcher Umgang mit ungültigen Werten gilt für welche Entität."""

    standard: str = MODE_DROP
    entitaeten: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)

    @classmethod
    def aus_optionen(cls, opt: dict) -> ModusRegeln:
        ent: dict[str, str] = {}
        lab: dict[str, str] = {}
        # Reihenfolge: bei Doppelnennung gewinnt die vorsichtigste Variante (markieren)
        for modus, ek, lk in (
            (MODE_DROP, "verwerfen_entitaeten", "verwerfen_labels"),
            (MODE_NULL, "null_entitaeten", "null_labels"),
            (MODE_MARK, "markieren_entitaeten", "markieren_labels"),
        ):
            for e in opt.get(ek) or []:
                ent[e] = modus
            for lb in opt.get(lk) or []:
                lab[lb] = modus
        return cls(standard=opt.get("ungueltig_modus", MODE_DROP), entitaeten=ent, labels=lab)

    def modus(self, f: Fakten) -> str:
        return self.modus_grund(f)[0]

    def modus_grund(self, f: Fakten) -> tuple[str, str]:
        if f.entity_id in self.entitaeten:
            return self.entitaeten[f.entity_id], "für die Entität festgelegt"
        for m in (MODE_MARK, MODE_NULL, MODE_DROP):
            treffer = sorted(lb for lb in f.labels if self.labels.get(lb) == m)
            if treffer:
                return m, f"Label „{treffer[0]}“"
        return self.standard, "Standard"


class AusfallVerfolger:
    """Merkt sich pro Entität, ob der letzte Wert ungültig war.

    Modus "uebergang": nur der erste ungültige Wert nach einem gültigen wird
    als NULL geschrieben, Wiederholungen werden verworfen. Ist der Vorzustand
    unbekannt (direkt nach dem Start, nach einer Aufzeichnungspause), wird
    nichts markiert.
    """

    def __init__(self) -> None:
        self._ungueltig: dict[str, bool] = {}

    def behandeln(self, entity_id: str, modus: str, ungueltig: bool) -> str:
        vorher = self._ungueltig.get(entity_id)
        self._ungueltig[entity_id] = ungueltig
        if not ungueltig:
            return AKTION_SCHREIBEN
        if modus == MODE_NULL:
            return AKTION_NULL
        if modus == MODE_MARK:
            return AKTION_NULL if vorher is False else AKTION_VERWERFEN
        return AKTION_VERWERFEN

    def gueltig_merken(self, entity_id: str) -> None:
        """Vorzustand als gültig bekannt machen (Startbestand)."""
        self._ungueltig[entity_id] = False

    def vergessen(self, entity_id: str) -> None:
        self._ungueltig.pop(entity_id, None)

    def __len__(self) -> int:
        return len(self._ungueltig)


FEHLER_KENNUNG = "#f1g"
FEHLER_OK = 0
_FEHLER_CODES = {"unknown": 1, "unavailable": 2}
FEHLER_SONSTIG = 3


def fehler_entitaet(entity_id: str) -> str:
    """Name der Fehler-Entität in der DB ("#" kommt in HA-Entity-IDs nie vor)."""
    return entity_id + FEHLER_KENNUNG


def ist_fehler_entitaet(name: str) -> bool:
    return name.endswith(FEHLER_KENNUNG)


_AUSNAHME_RE = re.compile(r"^[a-z_]+\.[a-z0-9_*]+$")


def ausnahme_gueltig(muster: str) -> bool:
    """Muster für die Ausfall-Ausnahmen: domain.objekt, nur * als Platzhalter (wie SQL 842)."""
    return bool(_AUSNAHME_RE.fullmatch(muster or ""))


def ausgeblendet(entity_id: str, muster: list[str] | None) -> bool:
    """Blendet eine Ausnahme die Entität in der Ausfall-Liste aus? (gleiche Regel wie in der DB)"""
    return any(ausnahme_gueltig(m) and fnmatchcase(entity_id, m) for m in muster or [])


def fehler_code(state: str) -> int:
    """Code eines ungültigen Zustands: 1 unknown, 2 unavailable, 3 alles andere."""
    return _FEHLER_CODES.get(state, FEHLER_SONSTIG)


class FehlerVerfolger:
    """Letzter geschriebener Fehlercode je Entität -> was in die Fehler-Entität muss.

    Geschrieben wird nur bei einem Wechsel: gültig -> Code, Code -> anderer Code,
    Code -> 0 (wieder gültig). Ist nichts bekannt (direkt nach dem Start) und der Wert
    gültig, wird nichts geschrieben und nichts gemerkt: Ob in der DB noch ein Ausfall
    offen ist, weiß erst der Startbestand (laden), der ihn dann mit 0 schließt.
    """

    def __init__(self) -> None:
        self._code: dict[str, int] = {}

    def uebergang(self, entity_id: str, code: int) -> int | None:
        vorher = self._code.get(entity_id)
        if vorher == code or (vorher is None and code == FEHLER_OK):
            return None
        self._code[entity_id] = code
        return code

    def laden(self, entity_id: str, code: int) -> None:
        """Stand aus der DB übernehmen, aber nie einen schon bekannten überschreiben."""
        self._code.setdefault(entity_id, code)

    def code(self, entity_id: str) -> int | None:
        return self._code.get(entity_id)

    def offen(self, entity_id: str) -> bool:
        """Steht für die Entität ein Ausfall in der DB, der noch nicht mit 0 geschlossen ist?"""
        return self._code.get(entity_id, FEHLER_OK) != FEHLER_OK

    def offene(self) -> list[str]:
        """Alle Entitäten mit offenem Ausfall (0.1.47)."""
        return [e for e, c in self._code.items() if c != FEHLER_OK]

    def alle(self) -> list[tuple[str, int]]:
        """Alle bekannten Entitäten mit ihrem Code (0.1.64)."""
        return list(self._code.items())

    def vergessen(self, entity_id: str) -> None:
        self._code.pop(entity_id, None)

    def __len__(self) -> int:
        return len(self._code)


def text_bereinigen(text: str) -> str:
    """Null-Zeichen entfernen (PostgreSQL lehnt sie in text und jsonb ab).

    0.1.57: dazu einzelne Ersatzzeichen (halbe Surrogat-Paare, entstehen bei falsch dekodierten Bytes)
    durch „?“ ersetzen. Sie lassen sich nicht als UTF-8 senden; ein Zustand damit hielt die ganze
    Lieferung an, und HA konnte den Puffer beim Beenden nicht sichern.
    """
    if "\x00" in text:
        text = text.replace("\x00", "")
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    return text


def merkmal_text(v) -> str | None:
    """Einheit, state_class oder device_class aus den Attributen als Text (0.1.57).

    Home Assistant prüft Attribute nicht: Skripte, die REST-API oder eigene Integrationen können eine
    Zahl, eine Liste oder Text mit Null-Zeichen setzen. Vorher ging der Wert ungeprüft an den
    db-server – eine Einheit 5 (Zahl) hielt die ganze Lieferung an, eine Liste brach das Ereignis ab.
    Zahlen werden zu Text, Text wird bereinigt, alles andere gilt als „nicht angegeben“.
    """
    if v is None:
        return None
    if isinstance(v, str):
        # 0.1.62: HA setzt auch Aufzählungen. Als solche standen sie im Log („<UnitOfDataRate.MEGABITS_PER_SECOND: 'Mbit/s'>“).
        # str.__str__ gibt immer den Inhalt, str() bei class X(str, Enum) dagegen „X.NAME“
        return text_bereinigen(str.__str__(v))
    if isinstance(v, (bool, int, float)):
        return str(v)
    return None


# 0.1.62: Andere Schreibweise derselben Einheit. Home Assistant vereinheitlicht seine Einheiten von Zeit zu Zeit (aus VAr wurde
# var), und Integrationen ziehen nach (Mbps → Mbit/s). Im Register steht dann noch die alte. Schlüssel in der Form nach NFKC
# (hochgestellte Zahlen werden normale); die ersten vier Zeilen behandelt auch HA selbst als gleich.
_EINHEIT_SCHREIBWEISE = {
    "VAr": "var", "mVAr": "mvar", "kVAr": "kvar", "VArh": "varh", "kVArh": "kvarh",
    "dBa": "dBA", "RPM": "rpm",
    "ft3/m": "ft3/min",
    "BTU/(h×ft2)": "BTU/(h⋅ft2)",
    "bps": "bit/s", "kbps": "kbit/s", "Mbps": "Mbit/s", "Gbps": "Gbit/s",
    "l": "L", "l/h": "L/h", "l/min": "L/min", "l/s": "L/s", "ml": "mL", "ml/s": "mL/s",
}


@lru_cache(maxsize=1024)
def _einheit_form(einheit: str) -> str:
    # NFKC: beide Mikrozeichen, m³ und m3, ℃ und °C
    form = unicodedata.normalize("NFKC", einheit).strip()
    return _EINHEIT_SCHREIBWEISE.get(form, form)


def einheit_gleich(a: str | None, b: str | None) -> bool:
    """Dieselbe Einheit, auch wenn sie anders geschrieben ist? Umgerechnet wird nie. Leer heißt: keine angegeben."""
    if (a or None) == (b or None):
        return True     # der Normalfall, bei jeder Meldung jedes Sensors
    a, b = merkmal_text(a) or None, merkmal_text(b) or None
    return a is not None and b is not None and _einheit_form(a) == _einheit_form(b)


def wert_aufteilen(domain: str, state: str, bool_domains: frozenset[str]) -> tuple[float | None, str | None]:
    """Zustand in (Zahl, Text) aufteilen. Genau eins von beiden ist gesetzt."""
    if domain in bool_domains:
        b = _BOOL_WERTE.get(state)
        if b is not None:
            return b, None
    try:
        z = float(state)
    except (TypeError, ValueError):
        return None, text_bereinigen(state)
    # 0.1.63: Python liest „2026_12“ als 202612 – für einen Text mit Unterstrich ist das falsch
    if not math.isfinite(z) or "_" in state:
        return None, text_bereinigen(state)
    return z, None


# Einheiten von Zähler-/Endwerten (Energie, Volumen). Gelten nur ohne state_class:
# "measurement" sagt ausdrücklich "Momentanwert" (z. B. Akku-Restenergie in kWh).
_ENDWERT_EINHEITEN = frozenset({
    "mWh", "Wh", "kWh", "MWh", "GWh", "TWh", "J", "kJ", "MJ", "GJ",
    "varh", "kvarh", "m³", "L", "mL", "gal", "ft³", "CCF", "MCF",
})
_ENDWERT_KLASSEN = frozenset({"energy", "gas", "water"})
# Speicherstände sind Momentanwerte, auch mit kWh/L
_SPEICHER_KLASSEN = frozenset({"energy_storage", "volume_storage"})


def art_ermitteln(domain: str, state_class: str | None, bool_domains: frozenset[str],
                  einheit: str | None = None, device_class: str | None = None,
                  entity_id: str = "") -> str:
    """Standard-Art (Verdichtung) wie bei LTSS: Zähler und Richtungen nur Endwerte.

    letzter: Zähler (total/total_increasing), Schalter/Binär, Winkel/Windrichtung
             (ein Mittel aus 350° und 10° wäre 180°), Energie/Volumen ohne state_class.
    mittel:  alles andere, insbesondere ausdrücklich "measurement".
    """
    if state_class in _ZAEHLER_KLASSEN or domain in bool_domains:
        return ART_LETZTER
    if state_class == "measurement_angle" or device_class == "wind_direction":
        return ART_LETZTER
    if einheit == "°" and "wind" in entity_id.lower():
        return ART_LETZTER
    if state_class is None and device_class not in _SPEICHER_KLASSEN and (
            einheit in _ENDWERT_EINHEITEN or device_class in _ENDWERT_KLASSEN):
        return ART_LETZTER
    return ART_MITTEL


def ist_zaehler(state_class: str | None) -> bool:
    """Zähler im Sinn der Pufferpriorität. Unabhängig von der Verdichtungsart."""
    return state_class in _ZAEHLER_KLASSEN


def im_fenster(minute: int, start: int, laenge: int) -> bool:
    """Liegt die Minute im stündlichen Fenster [start, start+laenge)? Mit Überlauf."""
    if laenge <= 0:
        return False
    if laenge >= 60:
        return True
    return (minute - start) % 60 < laenge


def spanne_aufnehmen(spannen: list[tuple[datetime, datetime]], von: datetime, bis: datetime,
                     abstand: timedelta) -> list[tuple[datetime, datetime]]:
    """Zeitspanne in eine Liste aufnehmen (0.1.61). Was sich überlappt oder höchstens abstand auseinander liegt,
    wird eine Spanne. Ergebnis zeitlich sortiert."""
    davor = [s for s in spannen if s[1] + abstand < von]
    danach = [s for s in spannen if s[0] - abstand > bis]
    mit = spannen[len(davor):len(spannen) - len(danach)]
    return [*davor, (min([von, *(s[0] for s in mit)]), max([bis, *(s[1] for s in mit)])), *danach]


def ohne_spannen(von: datetime, bis: datetime,
                 spannen: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Was von [von, bis] übrig bleibt, wenn man die (sortierten) Spannen herausnimmt (0.1.61)."""
    aus = []
    for a, b in spannen:
        if b <= von:
            continue
        if a >= bis:
            break
        if a > von:
            aus.append((von, a))
        von = b
    if von < bis:
        aus.append((von, bis))
    return aus


def puffer_kuerzen(zeilen: list, maximum: int, ist_wichtig: Callable) -> tuple[list, list]:
    """Puffer auf maximum kürzen. Zuerst älteste unwichtige Zeilen, wichtige zuletzt.

    zeilen ist nach Eingang sortiert (älteste vorne). ist_wichtig(zeile) -> bool.
    Gibt (behaltene_zeilen, verworfene_zeilen) zurück, beide in Originalreihenfolge.

    Bei wenigen Zeilen zu viel (der Normalfall bei vollem Puffer: eine neue Zeile,
    eine raus) wird die Liste direkt verändert, statt sie ganz neu aufzubauen
    (bei 200.000 Zeilen sonst ~9 ms je Meldung in der HA-Hauptschleife).
    """
    zuviel = len(zeilen) - maximum
    if zuviel <= 0:
        return zeilen, []
    if zuviel <= 64:
        idx: list[int] = []
        for i, z in enumerate(zeilen):
            if len(idx) >= zuviel:
                break
            if not ist_wichtig(z):
                idx.append(i)
        if len(idx) < zuviel:
            schon = set(idx)
            for i in range(len(zeilen)):
                if len(idx) >= zuviel:
                    break
                if i not in schon:
                    idx.append(i)
            idx.sort()
        verworfen = [zeilen[i] for i in idx]
        for i in reversed(idx):
            del zeilen[i]
        return zeilen, verworfen
    raus = [False] * len(zeilen)
    n = 0
    for i, z in enumerate(zeilen):
        if n >= zuviel:
            break
        if not ist_wichtig(z):
            raus[i] = True
            n += 1
    for i in range(len(zeilen)):
        if n >= zuviel:
            break
        if not raus[i]:
            raus[i] = True
            n += 1
    behalten = [z for z, r in zip(zeilen, raus, strict=True) if not r]
    verworfen = [z for z, r in zip(zeilen, raus, strict=True) if r]
    return behalten, verworfen


def _bereinigen(v):
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, str):
        return text_bereinigen(v)
    if isinstance(v, dict):
        return {text_bereinigen(str(k)): _bereinigen(x) for k, x in v.items()}
    if isinstance(v, (set, frozenset)):
        # Mengen haben keine feste Reihenfolge: sortieren, sonst ändert sich der Hash
        return [_bereinigen(x) for x in sorted(v, key=lambda x: (type(x).__name__, str(x)))]
    if isinstance(v, (list, tuple)):
        return [_bereinigen(x) for x in v]
    return v


def _rest(o):
    return text_bereinigen(str(o))


def attribute_json(attribute: dict) -> tuple[str, bytes]:
    """Attribute als stabiles JSON (sortiert, ohne NaN/Inf/Null-Zeichen) plus SHA-1-Hash."""
    text = json.dumps(_bereinigen(dict(attribute)), sort_keys=True, default=_rest,
                      ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text, hashlib.sha1(text.encode("utf-8")).digest()


def summe_stimmt(soll: float, ist: float) -> bool:
    """Summenvergleich mit Toleranz für Rundung bei Fließkommazahlen."""
    return math.isclose(soll, ist, rel_tol=1e-9, abs_tol=1e-6)


def plan_pruefen(plan: object, stand: dict[str, type]) -> None:
    """0.1.63: Hat ein gemerkter Plan (Im- oder Export) die Form, in der er geschrieben wurde? Sonst ValueError.

    Der Plan wird beim Laden der Integration gelesen. Stimmte er nicht (Datei von Hand geändert, von einer anderen Version),
    scheiterte daran das Laden, und lzs zeichnete gar nichts mehr auf. stand: was im Fortschritt stehen muss.
    """
    if not isinstance(plan, dict):
        raise ValueError("unbekannte Form")
    form = {"id": str, "zustand": str, "angaben": dict, "entitaeten": list, "zaehler": dict, "stand": dict, "hinweise": list}
    for feld, typ in form.items():
        if not isinstance(plan.get(feld), typ):
            raise ValueError(f"{feld} fehlt oder hat die falsche Form")
    for feld in ("explizit", "sperren", "protokoll", "zonen"):
        if not isinstance(plan.get(feld, []), list):
            raise ValueError(f"{feld} ist keine Liste")
    for feld in ("statistik", "uebersprungen"):
        if not isinstance(plan.get(feld, {}), dict):
            raise ValueError(f"{feld} hat die falsche Form")
    teil = plan.get("teil")
    if teil is not None and not (isinstance(teil, dict) and isinstance(teil.get("entitaet"), str) and type(teil.get("stunden")) is int):
        raise ValueError("teil hat die falsche Form")
    for feld in ("entitaeten", "explizit"):
        if not all(isinstance(e, str) for e in plan.get(feld, [])):
            raise ValueError(f"{feld} enthält etwas anderes als Namen")
    if not all(isinstance(s, (list, tuple)) and len(s) == 2 for s in plan.get("sperren", [])):
        raise ValueError("sperren hat die falsche Form")
    if not all(type(v) in (int, float) for v in plan["zaehler"].values()):
        raise ValueError("zaehler enthält etwas anderes als Zahlen")
    for feld, typ in stand.items():
        if type(plan["stand"].get(feld)) is not typ:
            raise ValueError(f"Fortschritt ({feld}) fehlt oder hat die falsche Form")


def wartezeit(fehler_in_folge: int, basis: float = 5.0, maximum: float = 300.0) -> float:
    """Wartezeit vor dem nächsten Versuch nach Fehlern in Folge (exponentiell, gedeckelt)."""
    if fehler_in_folge <= 0:
        return 0.0
    return min(maximum, basis * (2 ** min(fehler_in_folge - 1, 16)))


def schema_gueltig(name: str) -> bool:
    """Nur einfache PostgreSQL-Namen: klein, Ziffern, Unterstrich."""
    return bool(_SCHEMA_RE.fullmatch(name or ""))


def host_normalisieren(host: str) -> str:
    """Klein, ohne Leerraum und ohne Punkt am Ende. 0.1.64: auch in der Mischung („db-server .“ behielt das Leerzeichen)."""
    h = (host or "").strip().lower()
    while (kurz := h.rstrip(".").rstrip()) != h:
        h = kurz
    return h


# ---------------------------------------------------------------------------
# Profile (ab 0.1.29)
#
# Ein Profil hat Regeln und Ziele:
#   prio      1 = höchste, jede Prio nur einmal (1–99)
#   art       "sperre" | "freigabe"
#   was       "entitaet" (Werte) | "attribute" | "fehler" (Fehler-Entität #f1g)
#   wann      {"typ": "immer"} oder {"typ": "fenster", "beginn": P, "ende": P}
#             P = {"bezug": "uhr", "zeit": "HH:MM"} | {"bezug": "aufgang"|"untergang", "versatz": Minuten}
#   mindestdauer  Sekunden, nur bei Sperre + Fehler: Fehler erst weitergeben, wenn er so
#             lange am Stück besteht (dann mit dem ursprünglichen Zeitpunkt). 0 = gar nicht.
#   ziele     entity_ids und Muster (nur * als Platzhalter)
#
# Auflösung je Entität und Bereich ("was"): "Nie senden" vor "Immer senden" vor dem
# gerade aktiven Profil mit der kleinsten Prio-Zahl vor den bisherigen Regeln.
# ---------------------------------------------------------------------------

ART_SPERRE = "sperre"
ART_FREIGABE = "freigabe"
PROFIL_ARTEN = (ART_SPERRE, ART_FREIGABE)
WAS_ENTITAET = "entitaet"
WAS_ATTRIBUTE = "attribute"
WAS_FEHLER = "fehler"
PROFIL_WAS = (WAS_ENTITAET, WAS_ATTRIBUTE, WAS_FEHLER)
BEZUG_UHR = "uhr"
BEZUG_AUFGANG = "aufgang"
BEZUG_UNTERGANG = "untergang"
PRIO_MIN, PRIO_MAX = 1, 99
MINDESTDAUER_MAX = 3600
VERSATZ_MAX = 720

_ZIEL_RE = re.compile(r"^[a-z_]+\.[a-z0-9_*]+$")
_UHR_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")
_PROFIL_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")


def ziel_gueltig(ziel: str) -> bool:
    """entity_id oder Muster domain.objekt, Platzhalter nur *."""
    return bool(_ZIEL_RE.fullmatch(ziel or ""))


def ist_muster(ziel: str) -> bool:
    return "*" in ziel


def ziel_trifft(ziel: str, entity_id: str) -> bool:
    return fnmatchcase(entity_id, ziel) if ist_muster(ziel) else ziel == entity_id


def ziel_deckt(weit: str, eng: str) -> bool:
    """Deckt weit alles ab, was eng trifft? Exakt für Muster mit nur * als Platzhalter.

    weit trifft die Zeichenkette eng (deren * als Zeichen gelesen) genau dann, wenn jede
    Einsetzung in eng auch von weit getroffen wird: Die * von weit schlucken die * von eng.
    """
    if not ist_muster(weit):
        return weit == eng
    return fnmatchcase(eng, weit)


def profil_id_aus_name(name: str, vorhanden) -> str:
    basis = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()
                   .replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")).strip("_")[:30] or "profil"
    pid, n = basis, 2
    while pid in vorhanden:
        pid, n = f"{basis}_{n}", n + 1
    return pid


def ganzzahl(wert) -> int | None:
    """0.1.66: Die ganze Zahl, die dasteht (10, 10.0 oder der Text „10“), sonst None. Nie gerundet oder umgedeutet.

    int() allein machte aus 10.9 eine 10, aus true eine 1 und aus 0.9 eine 0. Bei der Mindestdauer heißt 0: gar keinen Fehler
    weitergeben. Aus „kurze Ausfälle weglassen“ wurde so „alle weglassen“.
    """
    if isinstance(wert, bool) or not isinstance(wert, (int, float, str)):
        return None
    if isinstance(wert, float) and not wert.is_integer():        # auch inf und nan
        return None
    try:
        return int(wert)
    except ValueError:
        return None


def profil_mindestdauer(p: dict) -> int | None:
    """Mindestdauer eines Profils in Sekunden. Nicht angegeben: 0. None: keine ganze Zahl."""
    wert = p.get("mindestdauer")
    return 0 if wert is None else ganzzahl(wert)


def profil_id_gueltig(pid) -> bool:
    return bool(_PROFIL_ID_RE.fullmatch(str(pid or "")))


def profil_ziele(p: dict) -> list[str]:
    """Ziele eines gespeicherten Profils als Liste von Texten, auch wenn dort etwas anderes steht (0.1.66)."""
    ziele = p.get("ziele")
    if isinstance(ziele, str):
        return [ziele]
    return [str(z) for z in ziele] if isinstance(ziele, (list, tuple)) else []


def profil_rang(p: dict) -> int:
    """0.1.66: Zum Sortieren gespeicherter Profile. Ohne brauchbare Prio ganz hinten (vorher brach das Speichern daran ab)."""
    prio = ganzzahl(p.get("prio"))
    return prio if prio is not None and PRIO_MIN <= prio <= PRIO_MAX else PRIO_MAX + 1


def _punkt_pruefen(p, wort: str) -> list[str]:
    if not isinstance(p, dict):
        return [f"{wort}: fehlt"]
    b = p.get("bezug")
    if b == BEZUG_UHR:
        return [] if _UHR_RE.fullmatch(str(p.get("zeit", ""))) else [f"{wort}: Uhrzeit als HH:MM"]
    if b in (BEZUG_AUFGANG, BEZUG_UNTERGANG):
        # 0.1.56: 1,9 wurde angenommen und beim Rechnen auf 1 gekürzt (die Karte rundet auf 2)
        v = ganzzahl(p.get("versatz", 0))
        if v is None:
            return [f"{wort}: Versatz in ganzen Minuten"]
        return [] if abs(v) <= VERSATZ_MAX else [f"{wort}: Versatz höchstens ±{VERSATZ_MAX} min"]
    return [f"{wort}: Bezug uhr, aufgang oder untergang"]


def profil_pruefen(p: dict, andere: list[dict]) -> list[str]:
    """Fehler eines Profils (leer = in Ordnung). andere = übrige Profile (für die Prio)."""
    f: list[str] = []
    if not str(p.get("name") or "").strip():
        f.append("Name fehlt")
    if not profil_id_gueltig(p.get("id")):
        f.append("ID ungültig")
    prio = ganzzahl(p.get("prio"))
    if prio is None or not PRIO_MIN <= prio <= PRIO_MAX:
        f.append(f"Prio {PRIO_MIN}–{PRIO_MAX}")
    else:
        # 0.1.66: Die übrigen sind gespeichert, aber nicht unbedingt gültig (siehe profile_laden). Ein Text als Prio brach hier ab
        for o in andere:
            if ganzzahl(o.get("prio")) == prio:
                f.append(f"Prio {prio} ist schon vergeben (Profil „{o.get('name') or o.get('id')}“)")
                break
    if p.get("art") not in PROFIL_ARTEN:
        f.append("Art: sperre oder freigabe")
    if p.get("was") not in PROFIL_WAS:
        f.append("Was: entitaet, attribute oder fehler")
    w = p.get("wann") or {}
    if not isinstance(w, dict):
        # 0.1.56: "wann: immer" (Text statt Angabe mit typ) brach mit einem internen Fehler ab
        f.append("Wann: als Angabe mit typ, z. B. {typ: immer}")
    elif w.get("typ") == "fenster":
        f += _punkt_pruefen(w.get("beginn"), "Beginn") + _punkt_pruefen(w.get("ende"), "Ende")
    elif w.get("typ") != "immer":
        f.append("Wann: immer oder fenster")
    md = profil_mindestdauer(p)
    if md is None or not 0 <= md <= MINDESTDAUER_MAX:
        f.append(f"Mindestdauer 0–{MINDESTDAUER_MAX} s")
    elif md and not (p.get("art") == ART_SPERRE and p.get("was") == WAS_FEHLER):
        f.append("Mindestdauer gibt es nur bei Sperre + Fehler")
    falsch = [z for z in p.get("ziele") or [] if not ziel_gueltig(z)]
    if falsch:
        f.append(f"Ungültige Ziele: {', '.join(falsch)} (Form domain.objekt, Platzhalter nur *)")
    return f


def _uhrzeit(p: dict) -> dtime:
    h, m = (int(x) for x in str(p["zeit"]).split(":"))
    return dtime(h, m)


def _an_dem_tag(uhr: dtime, tag, tz) -> datetime:
    """Zeitpunkt (UTC) einer Uhrzeit an einem Tag.

    0.1.64: Gibt es sie an dem Tag nicht (Beginn der Sommerzeit, 2 bis 3 Uhr), gilt der Augenblick der Umstellung. Vorher
    zählte Python mit der Winterzeit weiter: Ein Fenster von 02:00 bis 03:00 begann genau an seinem Ende und war deshalb
    bis zum nächsten Tag aktiv.
    """
    t = datetime.combine(tag, uhr, tzinfo=tz)
    danach = t.astimezone(timezone.utc)
    if danach.astimezone(tz).replace(tzinfo=None, fold=0) == t.replace(tzinfo=None):
        return danach
    davor = t.replace(fold=1).astimezone(timezone.utc)
    winter = davor.astimezone(tz).utcoffset()
    while danach - davor > timedelta(seconds=1):
        mitte = davor + (danach - davor) / 2
        if mitte.astimezone(tz).utcoffset() == winter:
            davor = mitte
        else:
            danach = mitte
    return danach.replace(second=0, microsecond=0)


def _zeitpunkt(p: dict, tag, tz, sonne: Callable) -> datetime | None:
    """In UTC. None: an diesem Tag gibt es das Sonnenereignis nicht (Polartag, Polarnacht)."""
    if p.get("bezug") == BEZUG_UHR:
        return _an_dem_tag(_uhrzeit(p), tag, tz)
    t = sonne("sunrise" if p.get("bezug") == BEZUG_AUFGANG else "sunset", tag)
    # 0.1.64: Der Versatz zählt in echten Minuten, auch über eine Zeitumstellung hinweg (vorher an der Uhr an der Wand)
    return None if t is None else t.astimezone(timezone.utc) + timedelta(minutes=int(p.get("versatz", 0)))


def fenster_aktiv(wann: dict | None, jetzt, sonne: Callable) -> bool:
    """Ist das Profil zum Zeitpunkt jetzt (mit Zeitzone) aktiv?

    sonne(ereignis, datum) -> datetime mit Zeitzone oder None. Zu jedem Tag gehört ein Beginn;
    das Fenster endet beim nächsten Erreichen des Endes danach (Ende vor Beginn = über Mitternacht).

    0.1.56: Mit Versatz kann der Beginn auf den Vortag fallen (Aufgang − 8 h = 22 Uhr am Abend davor)
    oder auf den Folgetag (Untergang + 4 h = nach Mitternacht). Vorher zählten nur die Beginne von
    gestern und heute, und als Ende galt das des Tages selbst oder des nächsten: Das Fenster „Aufgang
    − 8 h bis 01:00“ war deshalb von 22 Uhr bis Mitternacht nicht aktiv. Jetzt alle Beginne von
    vorgestern bis morgen, jeweils mit dem ersten Ende danach.

    0.1.58: Verglichen wird in UTC. Zwei Zeiten derselben Zeitzone vergleicht Python nach der Uhr an der Wand:
    In der doppelten Stunde am Ende der Sommerzeit begann ein Fenster „22:00 bis 02:30“ um 02:00 (Winterzeit)
    ein zweites Mal und lief noch einmal eine halbe Stunde.
    """
    if not wann or wann.get("typ") != "fenster":
        return True
    tz = jetzt.tzinfo
    heute = jetzt.date()
    jetzt = jetzt.astimezone(timezone.utc)
    beginn, ende = wann["beginn"], wann["ende"]
    if beginn.get("bezug") == ende.get("bezug") == BEZUG_UHR:
        # Zwei Uhrzeiten: Das Ende liegt am selben Tag oder, wenn es nicht nach dem Beginn kommt, am nächsten
        a, b = _uhrzeit(beginn), _uhrzeit(ende)
        return any(_an_dem_tag(a, tag, tz) <= jetzt < _an_dem_tag(b, tag if a < b else tag + timedelta(days=1), tz)
                   for tag in (heute, heute - timedelta(days=1)))
    for d in range(-2, 2):
        tag = heute + timedelta(days=d)
        start = _zeitpunkt(beginn, tag, tz, sonne)
        if start is None or start > jetzt:
            continue
        enden = [e for e in (_zeitpunkt(ende, tag + timedelta(days=k), tz, sonne) for k in range(-1, 3))
                 if e is not None and e > start]
        if enden and jetzt < min(enden):
            return True
    return False


def _punkt_text(p: dict) -> str:
    if p.get("bezug") == BEZUG_UHR:
        return f"{p.get('zeit')} Uhr"
    v = ganzzahl(p.get("versatz", 0)) or 0
    wort = "Sonnenaufgang" if p.get("bezug") == BEZUG_AUFGANG else "Sonnenuntergang"
    return wort + (f" {'+' if v > 0 else '−'}{abs(v)} min" if v else "")


def profil_kurztext(p: dict) -> str:
    """Kurzfassung für das Board, z. B. „Sperre · Fehler · Sonnenuntergang bis Sonnenaufgang +60 min“."""
    teile = ["Sperre" if p.get("art") == ART_SPERRE else "Freigabe",
             {WAS_ENTITAET: "Werte", WAS_ATTRIBUTE: "Attribute", WAS_FEHLER: "Fehler"}.get(p.get("was"), "?")]
    w = p.get("wann") or {}
    teile.append(f"{_punkt_text(w['beginn'])} bis {_punkt_text(w['ende'])}" if w.get("typ") == "fenster" else "immer")
    md = profil_mindestdauer(p)
    if md:
        teile.append(f"erst ab {md} s")
    return " · ".join(teile)


@dataclass(frozen=True)
class Profil:
    id: str
    name: str
    prio: int
    art: str
    was: str
    wann: dict
    mindestdauer: int
    ziele: tuple[str, ...]

    @classmethod
    def aus_dict(cls, d: dict) -> Profil:
        prio, dauer = ganzzahl(d["prio"]), profil_mindestdauer(d)
        if prio is None or dauer is None:
            raise ValueError("Prio und Mindestdauer sind ganze Zahlen")
        return cls(id=str(d["id"]), name=str(d.get("name") or d["id"]), prio=prio,
                   art=d["art"], was=d["was"], wann=dict(d.get("wann") or {"typ": "immer"}),
                   mindestdauer=dauer, ziele=tuple(str(z) for z in d.get("ziele") or []))

    @property
    def zeitabhaengig(self) -> bool:
        return self.wann.get("typ") == "fenster"

    def trifft(self, entity_id: str) -> bool:
        return any(ziel_trifft(z, entity_id) for z in self.ziele)


def profile_laden(liste: list | None) -> list[Profil]:
    """Gültige Profile nach Prio sortiert. Ungültige werden übersprungen (nie Absturz)."""
    aus: list[Profil] = []
    gesehen: set[int] = set()
    for d in liste if isinstance(liste, (list, tuple)) else ():
        try:
            if not isinstance(d, dict) or profil_pruefen(d, []):       # 0.1.65: Unsinn in der Liste hielt den Start auf
                continue
            p = Profil.aus_dict(d)
        except (KeyError, TypeError, ValueError):
            continue
        if p.prio in gesehen:
            continue
        gesehen.add(p.prio)
        aus.append(p)
    return sorted(aus, key=lambda p: p.prio)


@dataclass(frozen=True)
class Entscheid:
    """Ergebnis für eine Entität und einen Bereich. erlaubt=None: bisherige Regeln gelten."""

    erlaubt: bool | None
    grund: str
    profil: str | None = None
    mindestdauer: int = 0


KEIN_PROFIL = Entscheid(None, "kein Profil")


def profil_entscheiden(entity_id: str, was: str, immer: list[str], nie: list[str],
                       profile: list[Profil], aktiv: Callable[[Profil], bool]) -> Entscheid:
    """Die eine Regel: Nie > Immer > aktives Profil mit kleinster Prio > bisherige Regeln."""
    for z in nie:
        if ziel_trifft(z, entity_id):
            # Nie senden: keine Werte, also auch keine Attribute und keine Fehler
            return Entscheid(False, f"Nie senden ({z})")
    for z in immer:
        if ziel_trifft(z, entity_id):
            if was == WAS_ATTRIBUTE:
                return KEIN_PROFIL   # Immer senden betrifft Werte und Fehler, Attribute nach Regel
            return Entscheid(True, f"Immer senden ({z})")
    for p in profile:
        if p.was != was or not p.trifft(entity_id) or not aktiv(p):
            continue
        if p.art == ART_FREIGABE:
            return Entscheid(True, f"Profil „{p.name}“ (Prio {p.prio})", p.id)
        if p.was == WAS_FEHLER and p.mindestdauer > 0:
            return Entscheid(True, f"Profil „{p.name}“ (Prio {p.prio}): erst ab {p.mindestdauer} s", p.id,
                             p.mindestdauer)
        return Entscheid(False, f"Profil „{p.name}“ (Prio {p.prio})", p.id)
    return KEIN_PROFIL


def profil_hinweise(profile: list[Profil], immer: list[str], nie: list[str],
                    entitaeten: list[str]) -> dict:
    """Übersicht fürs Board: Treffer, Überdeckungen, Doppeltes.

    Ergebnis: {"profile": {id: {...}}, "listen": {...}, "konflikte": [...]}
    """
    aus: dict = {"profile": {}, "listen": {}, "konflikte": []}
    # 0.1.61: jedes Ziel einmal abgleichen, danach nur noch Mengen. Vorher lief jede Entität mehrfach gegen jedes
    # Ziel – alle 5 Minuten in der Hauptschleife, bei 1.700 Entitäten und vielen Zielen gut 90 ms am Stück.
    je_ziel = _treffer_je_ziel([*immer, *nie, *(z for p in profile for z in p.ziele)], entitaeten)

    def getroffen(ziele) -> frozenset[str]:
        return frozenset().union(*(je_ziel[z] for z in ziele))

    in_immer, in_nie = getroffen(immer), getroffen(nie)
    for name, liste, menge in (("immer_senden", immer, in_immer), ("nie_senden", nie, in_nie)):
        aus["listen"][name] = {"treffer": sum(1 for e in entitaeten if e in menge), "doppelt": _doppelte(liste)}
    beide = in_immer & in_nie
    for e in entitaeten if beide else ():
        if e in beide:
            aus["konflikte"].append({"entity_id": e, "immer": next(z for z in immer if e in je_ziel[z]),
                                     "nie": next(z for z in nie if e in je_ziel[z])})
    fest = in_immer | in_nie
    je_profil = [(q, getroffen(q.ziele)) for q in profile]
    for p, meine in je_profil:
        treffer, ueberdeckt, fest_getroffen = [e for e in entitaeten if e in meine], {}, []
        davor = []
        for q, menge in je_profil:
            if q.prio >= p.prio:
                break
            if q.was == p.was:
                davor.append((q.id, menge))
        for e in treffer:
            if e in fest:
                fest_getroffen.append(e)
                continue
            for qid, menge in davor:
                if e in menge:
                    ueberdeckt.setdefault(qid, []).append(e)
                    break
        aus["profile"][p.id] = {
            "treffer": len(treffer),
            "treffer_liste": treffer[:200],
            "ueberdeckt": {k: v[:50] for k, v in ueberdeckt.items()},
            "ueberdeckt_anzahl": sum(len(v) for v in ueberdeckt.values()),
            "feste_liste": fest_getroffen[:50],
            "doppelt": _doppelte(list(p.ziele)),
            "leer": [z for z in p.ziele if not je_ziel[z]],
        }
    return aus


def _treffer_je_ziel(ziele: list[str], entitaeten: list[str]) -> dict[str, frozenset[str]]:
    """Ziel -> getroffene Entitäten, dieselbe Entscheidung wie ziel_trifft."""
    alle = frozenset(entitaeten)
    aus: dict[str, frozenset[str]] = {}
    for z in ziele:
        if z in aus:
            continue
        if ist_muster(z):
            passt = re.compile(translate(z)).match
            aus[z] = frozenset(e for e in entitaeten if passt(e))
        else:
            aus[z] = alle & {z}
    return aus


def _doppelte(ziele: list[str]) -> list[str]:
    """Ziele, die ein anderes Ziel derselben Liste schon vollständig abdeckt."""
    aus = []
    # 0.1.61: Nur ein Muster oder ein mehrfach eingetragenes Ziel kann ein anderes abdecken
    mehrfach = {z for z in ziele if ziele.count(z) > 1} if len(set(ziele)) < len(ziele) else set()
    weite = [(j, w) for j, w in enumerate(ziele) if ist_muster(w) or w in mehrfach]
    for i, z in enumerate(ziele):
        for j, w in weite:
            if i != j and ziel_deckt(w, z) and (z != w or j < i):
                aus.append(f"{z} (schon durch {w})")
                break
    return aus


def ziel_pruefen(ziel: str, profil_id: str | None, profile: list[Profil], immer: list[str],
                 nie: list[str], entitaeten: list[str], liste: str | None = None) -> dict:
    """Vor dem Eintragen: was trifft das Ziel, und wo steckt es schon? (Dienst profil_pruefen)"""
    treffer = [e for e in entitaeten if ziel_trifft(ziel, e)] if ziel_gueltig(ziel) else []
    eigene = next((p for p in profile if p.id == profil_id), None)
    doppelt, andere = [], []
    if eigene is not None:
        doppelt = [z for z in eigene.ziele if ziel_deckt(z, ziel)]
    elif liste in ("immer_senden", "nie_senden"):
        doppelt = [z for z in (immer if liste == "immer_senden" else nie) if ziel_deckt(z, ziel)]
    for p in profile:
        if p.id == profil_id:
            continue
        geteilt = [e for e in treffer if p.trifft(e)]
        if geteilt:
            andere.append({"profil": p.id, "name": p.name, "prio": p.prio, "was": p.was,
                           "anzahl": len(geteilt), "beispiele": geteilt[:5]})
    gegen = nie if liste == "immer_senden" else immer if liste == "nie_senden" else []
    konflikt = [e for e in treffer if any(ziel_trifft(z, e) for z in gegen)]
    fest = [e for e in treffer if any(ziel_trifft(z, e) for z in immer + nie)] if liste is None else []
    return {"gueltig": ziel_gueltig(ziel), "treffer": len(treffer), "beispiele": treffer[:10],
            "doppelt": doppelt, "andere_profile": andere, "konflikt": konflikt[:10],
            "feste_liste": fest[:10]}


def ausduennen(zeilen: list, ist_wichtig: Callable, schluessel: Callable, zeit: Callable | None = None) -> tuple[list, list]:
    """Momentanwerte ausdünnen (0.1.31): je Schlüssel (Entität + Minute) nur die letzte Zeile.

    Wichtige Zeilen (Zähler, Ausfall-Markierungen, Fehler-Entitäten) bleiben immer.
    Rückgabe (behalten, verworfen), beide in Originalreihenfolge.
    Trägt eine verworfene Zeile einen Attributsatz und die behaltene derselben Minute keinen,
    wandert der jüngste davon auf die behaltene (der Satz ginge sonst verloren).
    zeit: Danach entscheidet sich, welche die letzte ist (bei gleicher Zeit und ohne zeit: die hinterste). 0.1.66: Was HA beim Beenden
    rettete, ist nicht ganz nach der Zeit sortiert, der letzte Stand verworfener Werte steht am Ende (_sichern). Vorher blieb dann
    dieser ältere Wert stehen, und die neueren derselben Minute fielen weg, ohne dass es als Lücke galt.
    """
    letzte: dict = {}
    for i, z in enumerate(zeilen):
        if not ist_wichtig(z):
            k = schluessel(z)
            if zeit is None or k not in letzte or zeit(z) >= zeit(zeilen[letzte[k]]):
                letzte[k] = i
    behalten: list = []
    verworfen: list = []
    for i, z in enumerate(zeilen):
        if ist_wichtig(z) or letzte.get(schluessel(z)) == i:
            behalten.append(z)
        else:
            verworfen.append(z)
    if verworfen:
        ziel = {schluessel(zeilen[i]): zeilen[i] for i in letzte.values()}
        juengste_zuerst = reversed(verworfen) if zeit is None else sorted(reversed(verworfen), key=zeit, reverse=True)
        for v in juengste_zuerst:
            if getattr(v, "attr_hash", None) is None:
                continue
            k = ziel.get(schluessel(v))
            if k is not None and k.attr_hash is None:
                k.attr_hash, k.attr_json = v.attr_hash, v.attr_json
    return behalten, verworfen
