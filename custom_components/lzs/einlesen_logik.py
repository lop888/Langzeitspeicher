"""Import aus dem HA-Recorder (0.1.45): reine Logik ohne Home-Assistant-Abhängigkeiten.

Zonen – wohin Daten aus der Vergangenheit dürfen, ohne Bestehendes zu gefährden:

  roh      jünger als ROH_IMPORT_TAGE: als Rohdaten in messung, über das normale
           Lieferprotokoll. Die Stufen holen das über ihre Aktualisierungsfenster
           (stufe_15: 9 Tage) selbst nach, wie bei einer Nachlieferung.
  archiv   ganze Stunden vor start_neu: als Stundenwerte in archiv_stunde (SQL 016).
           Das Archiv wird nie gelöscht und nie aus Rohdaten nachgerechnet; schon
           vorhandene Stunden bleiben unverändert.
  gesperrt dazwischen: Die Stufen sind dort schon aus Rohdaten gebildet, deren Rohdaten
           gelöscht sind. Neue Rohdaten dort würden beim Nachrechnen die Stufenwerte
           aller anderen Entitäten löschen (siehe 002, 006–008) – darum nie.

Liegt start_neu weniger als ROH_IMPORT_TAGE zurück (frische Einrichtung), überlappen roh
und archiv: Dann gehen die Stunden vor start_neu ins Archiv (für Stunden-/Tageswerte) und
zusätzlich als Rohdaten in messung (für die Rohansicht) – genau wie bei der Übernahme 800.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
import math

ZONE_ROH = "roh"
ZONE_ARCHIV = "archiv"
ZONE_GESPERRT = "gesperrt"

MODUS_VON_BIS = "von_bis"
MODUS_BIS = "bis"
MODUS_SEIT = "seit"
MODUS_ALLES = "alles"
MODI = (MODUS_VON_BIS, MODUS_BIS, MODUS_SEIT, MODUS_ALLES)

FILTER_REGELN = "regeln"
FILTER_ALLE = "alle"
FILTER_NUR_AUSWAHL = "nur_auswahl"
FILTER = (FILTER_REGELN, FILTER_ALLE, FILTER_NUR_AUSWAHL)

QUELLE_AUTO = "auto"
QUELLE_ZUSTAENDE = "zustaende"
QUELLE_STATISTIK = "statistik"
QUELLEN = (QUELLE_AUTO, QUELLE_ZUSTAENDE, QUELLE_STATISTIK)

STUNDE = timedelta(hours=1)
# Toleranz beim Abgleich mit schon vorhandenen Rohzeilen: Der Recorder speichert Zeitpunkte
# als Fließkommazahl (Sekunden), lzs exakt – Abweichung höchstens wenige Mikrosekunden.
# In Mikrosekunden; gilt als höchster Abstand (einschließlich), siehe schon_da.
ABGLEICH_TOLERANZ_US = 1000


def stunde_ab(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def stunde_auf(t: datetime) -> datetime:
    s = stunde_ab(t)
    return s if s == t else s + STUNDE


@dataclass(frozen=True)
class Zone:
    art: str
    von: datetime
    bis: datetime

    @property
    def leer(self) -> bool:
        return self.bis <= self.von


def zeitangaben_pruefen(modus: str, von: datetime | None, bis: datetime | None) -> None:
    """Passen "von" und "bis" zum gewählten Zeitraum?

    0.1.62: Auch eine Angabe zu viel wird abgelehnt. In der Oberfläche ist "alles" schon angehakt: Wer dort nur „Von“
    ausfüllte, dessen Datum galt nicht, und ohne jeden Hinweis lief der ganze Bestand.
    """
    if modus not in MODI:
        raise ValueError(f"Unbekannter Zeitraum-Modus {modus!r}, erlaubt: {', '.join(MODI)}")
    mit_von, mit_bis = modus in (MODUS_VON_BIS, MODUS_SEIT), modus in (MODUS_VON_BIS, MODUS_BIS)
    if mit_von and von is None:
        raise ValueError(f"Modus {modus} braucht 'von'")
    if mit_bis and bis is None:
        raise ValueError(f"Modus {modus} braucht 'bis'")
    zu_viel = [name for name, wert, gilt in (("'von'", von, mit_von), ("'bis'", bis, mit_bis)) if wert is not None and not gilt]
    if zu_viel:
        passt = MODUS_BIS if von is None else MODUS_SEIT if bis is None else MODUS_VON_BIS
        raise ValueError(f"zeitraum {modus} beachtet {' und '.join(zu_viel)} nicht – dafür zeitraum {passt} wählen (oder die "
                         "Angabe weglassen)")


def zeitraum(modus: str, von: datetime | None, bis: datetime | None, jetzt: datetime,
             aeltester: datetime | None) -> tuple[datetime, datetime]:
    """Gewünschter Zeitraum [von, bis), nie in der Zukunft.

    von_bis: beide Angaben; bis: alles bis "bis"; seit: von "von" bis jetzt; alles: alles.
    "aeltester" = ältester Zeitpunkt, den der Recorder kennt (Zustände oder Statistik).
    """
    zeitangaben_pruefen(modus, von, bis)
    start = von if modus in (MODUS_VON_BIS, MODUS_SEIT) else (aeltester or jetzt)
    ende = bis if modus in (MODUS_VON_BIS, MODUS_BIS) else jetzt
    ende = min(ende, jetzt)
    if aeltester is not None:
        start = max(start, aeltester)
    if ende <= start:
        raise ValueError("Zeitraum ist leer (Ende nicht nach dem Beginn, oder keine Daten im Recorder)")
    return start, ende


def zonen(von: datetime, bis: datetime, jetzt: datetime, start_neu: datetime | None,
          roh_tage: float, roh_geloescht_bis: datetime | None = None) -> list[Zone]:
    """Aufteilung von [von, bis) in roh / archiv / gesperrt (siehe Modulbeschreibung).

    Die Archivgrenze ist die volle Stunde von start_neu (nur ganze Stunden davor), die
    Rohgrenze jetzt - roh_tage (nie vor dem Tag, bis zu dem Rohdaten schon gelöscht sind).
    Ergebnis in zeitlicher Reihenfolge, ohne leere Zonen. roh und archiv dürfen überlappen.
    """
    roh_ab = jetzt - timedelta(days=roh_tage)
    if roh_geloescht_bis is not None:
        roh_ab = max(roh_ab, roh_geloescht_bis)
    archiv_bis = stunde_ab(start_neu) if start_neu is not None else von   # ohne start_neu kein Archiv
    aus: list[Zone] = []
    a = Zone(ZONE_ARCHIV, stunde_auf(von), min(stunde_ab(bis), archiv_bis))
    if not a.leer:
        aus.append(a)
    g = Zone(ZONE_GESPERRT, max(von, archiv_bis), min(bis, roh_ab))
    if not g.leer:
        aus.append(g)
    r = Zone(ZONE_ROH, max(von, roh_ab), bis)
    if not r.leer:
        aus.append(r)
    return aus


def fenster(von: datetime, bis: datetime, schritt: timedelta, ab: datetime | None = None):
    """Zeitfenster [a, b) von "von" bis "bis" in Schritten; "ab" = Fortsetzen ab diesem Beginn."""
    a = von if ab is None or ab < von else ab
    while a < bis:
        b = min(a + schritt, bis)
        yield a, b
        a = b


def passt(entity_id: str, ziele: Iterable[str]) -> bool:
    return any(fnmatchcase(entity_id, z) if "*" in z else z == entity_id for z in ziele)


def auswaehlen(kandidaten: Iterable[str], filter_art: str, nach_regeln: Callable[[str], bool],
               auswahl: list[str], ausschluss: list[str], eigene: Callable[[str], bool]) -> list[str]:
    """Welche Entitäten importiert werden.

    regeln       was lzs nach den Filterregeln speichert, plus "auswahl" zusätzlich
    alle         alles, was der Recorder kennt
    nur_auswahl  nur "auswahl" (Entitäten und Muster mit *)
    "ausschluss" gilt immer zuletzt, eigene Entitäten der Integration nie.
    """
    if filter_art not in FILTER:
        raise ValueError(f"Unbekannter Filter {filter_art!r}, erlaubt: {', '.join(FILTER)}")
    if filter_art == FILTER_NUR_AUSWAHL and not auswahl:
        raise ValueError("Filter nur_auswahl braucht eine Auswahl")
    aus = []
    for eid in sorted(set(kandidaten)):
        if eigene(eid) or passt(eid, ausschluss):
            continue
        if filter_art == FILTER_ALLE:
            ok = True
        elif filter_art == FILTER_NUR_AUSWAHL:
            ok = passt(eid, auswahl)
        else:
            ok = passt(eid, auswahl) or nach_regeln(eid)
        if ok:
            aus.append(eid)
    return aus


# ------------------------------------------------------------------ Zustände -> Zeilen

@dataclass
class Strom:
    """Was je Entität über Fenstergrenzen hinweg bekannt sein muss."""

    zustand: str | None = None        # letzter gesehener Zustand (für "nur Attribute geändert")
    gueltig: bool | None = None       # war der letzte Zustand gültig? (Lücken-Modus "uebergang")
    attr_hash: bytes | None = None    # letzter mitgeschickter Attributsatz
    fehler_code: int | None = None    # letzter geschriebener Fehlercode
    fehler_wartet: tuple | None = None  # (Code, Beginn, Mindestdauer) – Ausfall in der Mindestdauer
    # wie im Betrieb (Schreiber): in der Startsperre verworfener Ausfall, durch ein Zeitfenster
    # gesperrte Werte bzw. unterdrückte Fehler – zum Ende der Sperre / des Fensters nachholen
    sperre_offen: bool = False
    werte_gesperrt_ab: datetime | None = None
    fehler_unterdrueckt_ab: datetime | None = None
    fehler_zeit: datetime | None = None   # Zeitpunkt des letzten geschriebenen Fehlercodes
    # 0.1.47: bis zu welcher Minute das Ende der Sperre schon gesucht wurde (nur im Speicher, nicht
    # im gesicherten Stand – nach einem Neustart wird einmal neu gesucht)
    werte_gesucht_bis: datetime | None = None
    fehler_gesucht_bis: datetime | None = None


@dataclass(frozen=True)
class Punkt:
    """Ein Zustand aus dem Recorder, auf das Nötige reduziert."""

    zeit: datetime
    state: str
    attribute: dict | None = None


@dataclass
class Ausgabe:
    werte: list = field(default_factory=list)    # (zeit, wert_num, wert_text, attr_json|None, attr_hash|None)
    fehler: list = field(default_factory=list)   # (zeit, code)
    verworfen_ungueltig: int = 0
    verworfen_start: int = 0
    nur_attribute: int = 0
    gesperrt: int = 0
    nachgeholt: int = 0


MINUTE = timedelta(minutes=1)


def _erste_minute(ab: datetime, bis: datetime, ok: Callable[[datetime], bool],
                  gesucht_bis: datetime | None = None) -> tuple[datetime | None, datetime | None]:
    """Erste volle Minute nach "ab" und vor "bis", zu der ok() gilt (der Betrieb prüft minütlich).

    Rückgabe (Treffer oder None, letzte ohne Treffer geprüfte Minute). gesucht_bis (0.1.47) = diese
    Minute aus dem vorigen Aufruf: Dort geht die Suche weiter. Vorher begann sie bei jedem Zustand
    wieder bei "ab" – bei einer Sperre über Stunden (oder für immer) je Zustand hunderte bis
    tausende Prüfungen, in der HA-Hauptschleife.
    """
    m = ab.replace(second=0, microsecond=0) + MINUTE
    if gesucht_bis is not None and gesucht_bis >= m:
        m = gesucht_bis + MINUTE
    while m < bis:
        if ok(m):
            return m, gesucht_bis
        gesucht_bis = m
        m += MINUTE
    return None, gesucht_bis


def verarbeiten(punkte: list[Punkt], strom: Strom, *, ungueltig: frozenset[str], modus: str,
                wert_aufteilen: Callable[[str], tuple], nur_attribute_ignorieren: bool,
                attribute: Callable[[datetime, dict], tuple | None] | None, werte_erlaubt: Callable[[datetime], bool],
                fehler: Callable[[datetime], tuple] | None, fehler_code: Callable[[str], int],
                sperren: Iterable[tuple[datetime, datetime]] = (), bis: datetime | None = None) -> Ausgabe:
    """Zustände einer Entität (zeitlich sortiert) in Zeilen umsetzen – wie der Live-Betrieb.

    - werte_erlaubt(zeit): Profile/"Nie senden"/Filter zu diesem Zeitpunkt. Gesperrt heißt wie im
      Betrieb: weder Wert noch Fehler; endet die Sperre (minütlich geprüft), wird der aktuelle
      Zustand zum Fensterende nachgeholt (gültig: Wert, ungültig: Fehlercode)
    - gleicher Zustand wie vorher: nur Attribute geändert -> weglassen (wie Option
      "nur_attribute_ignorieren"), außer der Attributsatz wird gespeichert und ist neu
    - ungültige Zustände nach Lücken-Modus: verwerfen / null (jedes Mal) / uebergang (nur der
      erste nach einem gültigen)
    - sperren: Neustarts von HA [Herunterfahren, Ende der Startsperre). Ungültiges darin zählt nicht (kein
      Ausfall bei jedem Neustart); ist der Sensor am Ende der Sperre noch ungültig, gilt das wie
      ein Ausfall zu diesem Zeitpunkt (wie Schreiber._startsperre_ende) – auch, wenn darin ein Zeitfenster endete
    - attribute(zeit, attrs) -> (json, hash) oder None: nur für Entitäten mit Attributauswahl
    - fehler(zeit) -> (erlaubt, mindestdauer_s) oder None (Fehler-Entitäten aus): Codes wie
      die Fehler-Entität (nur Wechsel, 0 = wieder gültig), Ausfälle kürzer als die
      Mindestdauer fallen weg, Sperre = kein Ausfall (zum Fensterende nachgeholt)
    - bis: Ende des bearbeiteten Zeitfensters (Nachholen bis dahin; danach im nächsten Fenster)
    """
    aus = Ausgabe()
    sperren = sorted(sperren)
    enden = sorted(e for _s, e in sperren)

    def in_sperre(z: datetime) -> bool:
        return any(s <= z < e for s, e in sperren)

    def ungueltig_schreiben(zeit: datetime) -> None:
        vorher = strom.gueltig
        strom.gueltig = False
        if modus == "null" or (modus == "uebergang" and vorher is True):
            aus.werte.append((zeit, None, None, None, None))
        else:
            aus.verworfen_ungueltig += 1

    def nachholen(grenze: datetime) -> None:
        """Was im Betrieb zwischen zwei Events geschieht: Ende einer Startsperre, Ende eines Fensters."""
        while enden and enden[0] <= grenze:
            e = enden.pop(0)
            fensterende(e)
            offen, strom.sperre_offen = strom.sperre_offen or strom.werte_gesperrt_ab is not None, False
            if strom.zustand not in ungueltig:
                continue
            if not werte_erlaubt(e):
                if strom.werte_gesperrt_ab is None:     # während des Neustarts begann ein Fenster
                    strom.werte_gesperrt_ab, strom.werte_gesucht_bis = e, None
                continue
            strom.werte_gesperrt_ab = strom.werte_gesucht_bis = None
            if fehler is not None and (offen or strom.fehler_unterdrueckt_ab is not None):
                if fehler(e)[0] is not False:
                    strom.fehler_unterdrueckt_ab = strom.fehler_gesucht_bis = None
                _fehler_schritt(Punkt(e, strom.zustand), strom, True, fehler, fehler_code, aus)
            if offen:
                ungueltig_schreiben(e)
        fensterende(grenze)

    def fensterende(grenze: datetime) -> None:
        # 0.1.64: Ungültiges zählt während eines Neustarts auch dann nicht, wenn darin das Fenster endet. Vorher trug der
        # Import dort einen Ausfall ein, den es nur wegen des Neustarts gab
        def frei(z: datetime) -> bool:
            return strom.zustand not in ungueltig or not in_sperre(z)

        if strom.werte_gesperrt_ab is not None:
            m, strom.werte_gesucht_bis = _erste_minute(strom.werte_gesperrt_ab, grenze, lambda z: werte_erlaubt(z) and frei(z),
                                                       strom.werte_gesucht_bis)
            if m is not None:
                strom.werte_gesperrt_ab = strom.werte_gesucht_bis = None
                if strom.zustand is not None and strom.zustand in ungueltig:
                    if fehler is not None:
                        _fehler_schritt(Punkt(m, strom.zustand), strom, True, fehler, fehler_code, aus)
                    ungueltig_schreiben(m)
                elif strom.zustand is not None:
                    strom.gueltig = True
                    num, text = wert_aufteilen(strom.zustand)
                    aus.werte.append((m, num, text, None, None))
                    aus.nachgeholt += 1
        if strom.fehler_unterdrueckt_ab is None:
            strom.fehler_gesucht_bis = None
        elif fehler is not None:
            m, strom.fehler_gesucht_bis = _erste_minute(
                strom.fehler_unterdrueckt_ab, grenze,
                lambda z: fehler(z)[0] is not False and werte_erlaubt(z) and frei(z), strom.fehler_gesucht_bis)
            if m is not None:
                strom.fehler_unterdrueckt_ab = strom.fehler_gesucht_bis = None
                if strom.zustand in ungueltig:
                    _fehler_schritt(Punkt(m, strom.zustand), strom, True, fehler, fehler_code, aus)
                    aus.nachgeholt += 1

    for p in punkte:
        nachholen(p.zeit)
        gleich = strom.zustand is not None and p.state == strom.zustand
        ist_ungueltig = p.state in ungueltig
        if not werte_erlaubt(p.zeit):
            # wie Schreiber._ereignis: nicht geschrieben -> Vorzustand unbekannt, zum Fensterende nachholen
            aus.gesperrt += 1
            if (fehler is not None and not ist_ungueltig and (
                    strom.fehler_code not in (None, 0) or strom.fehler_wartet is not None
                    or strom.fehler_unterdrueckt_ab is not None)):
                # 0.1.47, wie Schreiber._ereignis: "eine 0 geht immer durch" – ein Ausfall von vor der
                # Sperre endet mit der Rückkehr des Sensors, nicht erst mit dem nächsten Wert danach
                _fehler_schritt(p, strom, False, fehler, fehler_code, aus)
            strom.zustand = p.state
            strom.gueltig = None
            if strom.werte_gesperrt_ab is None:
                strom.werte_gesperrt_ab = p.zeit
                strom.werte_gesucht_bis = None
            continue
        strom.werte_gesperrt_ab = strom.werte_gesucht_bis = None
        attr = None
        if gleich and nur_attribute_ignorieren:
            attr = attribute(p.zeit, p.attribute) if (attribute and p.attribute and not ist_ungueltig) else None
            if attr is None or attr[1] == strom.attr_hash:
                aus.nur_attribute += 1
                continue
        if ist_ungueltig and in_sperre(p.zeit):
            # Startsperre: verworfen, Fehler-Stand unverändert, Vorzustand vergessen
            aus.verworfen_start += 1
            strom.zustand = p.state
            strom.gueltig = None
            strom.sperre_offen = True
            continue
        if fehler is not None and not gleich:
            _fehler_schritt(p, strom, ist_ungueltig, fehler, fehler_code, aus)
        strom.zustand = p.state
        if ist_ungueltig:
            ungueltig_schreiben(p.zeit)
            continue
        strom.sperre_offen = False
        strom.gueltig = True
        num, text = wert_aufteilen(p.state)
        if attr is None and attribute and p.attribute:
            attr = attribute(p.zeit, p.attribute)
        if attr is not None and attr[1] == strom.attr_hash:
            attr = None
        if attr is not None:
            strom.attr_hash = attr[1]
        aus.werte.append((p.zeit, num, text, attr[0] if attr else None, attr[1] if attr else None))
    if bis is not None:
        nachholen(bis)
    return aus


def _fehler_schritt(p: Punkt, strom: Strom, ist_ungueltig: bool, fehler: Callable, fehler_code: Callable,
                    aus: Ausgabe) -> None:
    erlaubt, mindestdauer = fehler(p.zeit)
    code = fehler_code(p.state) if ist_ungueltig else 0
    w = strom.fehler_wartet
    if code == 0:
        strom.fehler_unterdrueckt_ab = None
        if w is not None and (p.zeit - w[1]).total_seconds() >= w[2]:
            # Ausfall dauerte lange genug: mit seinem Beginn nachtragen, dann schließen
            _code_setzen(strom, w[0], w[1], aus)
        strom.fehler_wartet = None
        if strom.fehler_code not in (None, 0):
            _code_setzen(strom, 0, p.zeit, aus)
        return
    if w is not None and (p.zeit - w[1]).total_seconds() >= w[2]:
        # 0.1.64: Mindestdauer schon vorbei, der Betrieb hat ihn da geschrieben. Vorher bekam der ganze Ausfall den Code
        # des letzten Zustands: „nicht verfügbar“ statt erst „unbekannt“ und dann „nicht verfügbar“
        _code_setzen(strom, w[0], w[1], aus)
        w = strom.fehler_wartet = None
    if erlaubt is False:
        # gesperrt: kein Ausfall; ist er zum Fensterende noch da, wird er dann erfasst. 0.1.65, wie der Betrieb: auch, wenn einer
        # läuft und hier nur von „unbekannt“ zu „nicht verfügbar“ wechselt
        if strom.fehler_code != code and strom.fehler_unterdrueckt_ab is None:
            strom.fehler_unterdrueckt_ab = p.zeit
        return
    if mindestdauer and strom.fehler_code in (None, 0):
        if w is None:
            strom.fehler_wartet = (code, p.zeit, mindestdauer)
        else:
            strom.fehler_wartet = (code, w[1], w[2])
        return
    _code_setzen(strom, code, p.zeit, aus)


def _code_setzen(strom: Strom, code: int, zeit: datetime, aus: Ausgabe) -> None:
    if strom.fehler_code == code or (strom.fehler_code is None and code == 0):
        return
    strom.fehler_code = code
    strom.fehler_zeit = zeit
    aus.fehler.append((zeit, code))


def fehler_abschliessen(strom: Strom, bis: datetime, aus: Ausgabe) -> None:
    """Am Ende des Imports: ein noch wartender Ausfall, der bis zum Ende lange genug lief, zählt."""
    w = strom.fehler_wartet
    if w is not None and (bis - w[1]).total_seconds() >= w[2]:
        _code_setzen(strom, w[0], w[1], aus)
        strom.fehler_wartet = None


def stunden(werte: Iterable[tuple]) -> dict[datetime, list]:
    """Rohzeilen (zeit, num, text, ...) einer Entität zu Stundenwerten wie die Stufen:
    summe, anzahl (nur Zahlen), letzter Zahlwert, letzter Text. Ausfälle zählen nicht.
    Ergebnis: Stundenbeginn -> [summe, anzahl, letzter, letzter_text, letzte_zeit_num, letzte_zeit_text]."""
    aus: dict[datetime, list] = {}
    for zeit, num, text, *_ in werte:
        if num is None and text is None:
            continue
        h = stunde_ab(zeit)
        s = aus.setdefault(h, [0.0, 0, None, None, None, None])
        if num is not None:
            s[0] += num
            s[1] += 1
            if s[4] is None or zeit >= s[4]:
                s[2], s[4] = num, zeit
        else:
            if s[5] is None or zeit >= s[5]:
                s[3], s[5] = text, zeit
    for s in aus.values():
        if s[1] == 0:
            s[0] = None
    return aus


def statistik_stunde(zeile: dict, letzter_art: bool) -> tuple | None:
    """Eine Stunde der HA-Langzeitstatistik als (summe, anzahl, letzter) für das Archiv.

    Zähler (Art "letzter"): Zustand am Ende der Stunde ("state"), sonst Mittel.
    Messwerte (Art "mittel"): Mittel der Stunde ("mean"), sonst Zustand.
    Ein Wert je Stunde (anzahl 1), wie die Übernahme aus ltss_60.
    """
    mean, state = zeile.get("mean"), zeile.get("state")
    w = (state if state is not None else mean) if letzter_art else (mean if mean is not None else state)
    if w is None or not isinstance(w, (int, float)) or not math.isfinite(w):
        return None
    return float(w), 1, float(w)


def schon_da(zeit_us: int, vorhanden: dict[int, list[int]]) -> bool:
    """Gibt es in lzs schon eine Zeile dieser Entität zu diesem Zeitpunkt (± Toleranz)?

    vorhanden: Zeitpunkte in Mikrosekunden, nach Millisekunden-Fach abgelegt (siehe merken). 0.1.53: Es
    zählt der tatsächliche Abstand. Vorher reichte ein Treffer im Fach oder einem Nachbarfach – bis zu
    1,999 ms Abstand galten als derselbe Zeitpunkt.
    """
    k = zeit_us // ABGLEICH_TOLERANZ_US
    return any(abs(zeit_us - t) <= ABGLEICH_TOLERANZ_US
               for n in (k - 1, k, k + 1) for t in vorhanden.get(n, ()))


def merken(vorhanden: dict[int, list[int]], zeit_us: int) -> None:
    """Einen vorhandenen Zeitpunkt für schon_da ablegen."""
    vorhanden.setdefault(zeit_us // ABGLEICH_TOLERANZ_US, []).append(zeit_us)


def schluessel(zeit_us: int) -> int:
    return zeit_us // ABGLEICH_TOLERANZ_US
