"""0.1.65: Die Rechnung des Imports gegen eine zweite, einfache (Lücken gefunden mit tests_extern/mutation).

Was aus den Zuständen wird, vergleicht test_import_wie_betrieb_0164 mit dem Betrieb. Hier geht es um das Drumherum: Zeitraum,
Zonen, Auswahl, Stundenwerte und den Abgleich mit dem, was schon da ist.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import product
import random

import pytest

from custom_components.lzs import einlesen_logik as X

T0 = datetime(2026, 12, 25, tzinfo=timezone.utc)
H, MIN = timedelta(hours=1), timedelta(minutes=1)


# ------------------------------------------------------------------ Zeitraum

@pytest.mark.parametrize(("modus", "braucht"), [("von_bis", {"von", "bis"}), ("bis", {"bis"}), ("seit", {"von"}), ("alles", set())])
def test_zeitangaben(modus: str, braucht: set) -> None:
    for mit_von, mit_bis in product((False, True), repeat=2):
        da = {n for n, x in (("von", mit_von), ("bis", mit_bis)) if x}
        von, bis = T0 if mit_von else None, T0 + H if mit_bis else None
        if da == braucht:
            X.zeitangaben_pruefen(modus, von, bis)
            continue
        with pytest.raises(ValueError) as e:
            X.zeitangaben_pruefen(modus, von, bis)
        fehlt = [n for n in ("von", "bis") if n in braucht - da]
        if fehlt:
            assert str(e.value) == f"Modus {modus} braucht '{fehlt[0]}'"
        else:
            richtig = {("von", "bis"): "von_bis", ("bis",): "bis", ("von",): "seit"}[tuple(n for n in ("von", "bis") if n in da)]
            zu_viel = " und ".join(f"'{n}'" for n in ("von", "bis") if n in da - braucht)
            assert f"beachtet {zu_viel} nicht" in str(e.value) and f"zeitraum {richtig} wählen" in str(e.value)
    with pytest.raises(ValueError, match="Unbekannter Zeitraum-Modus"):
        X.zeitangaben_pruefen("immer", None, None)


def test_zeitraum() -> None:
    """Gerechnet mit ganzen Zahlen: Welche Stunden liegen drin?"""
    jetzt = 5
    for modus, von, bis, aeltester in product(X.MODI, (None, 1, 3, 5, 7), (None, 1, 4, 5, 7), (None, 1, 2, 4, 6)):
        mit_von, mit_bis = modus in ("von_bis", "seit"), modus in ("von_bis", "bis")
        if (von is not None) != mit_von or (bis is not None) != mit_bis:
            continue
        soll = [x for x in range(9) if x < jetzt and (not mit_von or x >= von) and (not mit_bis or x < bis) and (aeltester is None or x >= aeltester)
                and (mit_von or aeltester is not None)]
        if not soll:
            with pytest.raises(ValueError, match="Zeitraum ist leer"):
                X.zeitraum(modus, von, bis, jetzt, aeltester)
        else:
            assert X.zeitraum(modus, von, bis, jetzt, aeltester) == (soll[0], soll[-1] + 1), (modus, von, bis, aeltester)


def test_stunden_grenzen() -> None:
    for t, ab, auf in ((T0, T0, T0), (T0 + MIN, T0, T0 + H), (T0 + timedelta(microseconds=1), T0, T0 + H), (T0 + 59 * MIN + timedelta(seconds=59), T0, T0 + H)):
        assert X.stunde_ab(t) == ab and X.stunde_auf(t) == auf


def test_zonen() -> None:
    """Jede Viertelstunde einzeln: Wohin darf sie?"""
    viertel = 15 * MIN
    jetzt = T0 + 10 * H
    for von, bis, start_neu, geloescht in product((0, 1, 4, 13), (2, 9, 20, 40), (None, 0, 6, 17, 30), (None, 0, 11, 25)):
        if von >= bis:
            continue
        a, b = T0 + von * viertel, T0 + bis * viertel
        neu, weg = None if start_neu is None else T0 + start_neu * viertel, None if geloescht is None else T0 + geloescht * viertel
        roh_ab = max(x for x in (jetzt - 5 * H, weg) if x is not None)
        aus = X.zonen(a, b, jetzt, neu, 5 / 24, weg)
        je_art = {z.art: (z.von, z.bis) for z in aus}
        assert len(je_art) == len(aus) and not any(z.leer for z in aus) and [z.art for z in aus] == [x for x in ("archiv", "gesperrt", "roh") if x in je_art]
        in_art = lambda art, t: art in je_art and je_art[art][0] <= t < je_art[art][1]  # noqa: E731
        grenze = X.stunde_ab(neu) if neu else None
        t = T0 - H
        while t < T0 + 12 * H:
            drin, stunde = a <= t < b, X.stunde_ab(t)
            ganze = drin and stunde >= a and stunde + H <= b
            assert in_art("roh", t) is (drin and t >= roh_ab), (von, bis, start_neu, geloescht, t)
            assert in_art("archiv", t) is (ganze and grenze is not None and stunde + H <= grenze), (von, bis, start_neu, geloescht, t)
            assert in_art("gesperrt", t) is (drin and t < roh_ab and (grenze is None or t >= grenze)), (von, bis, start_neu, geloescht, t)
            t += viertel
    assert X.Zone("roh", T0, T0).leer and X.Zone("roh", T0 + H, T0).leer and not X.Zone("roh", T0, T0 + H).leer


def test_fenster() -> None:
    for von, bis, schritt, ab in product((0, 3), (0, 3, 4, 10), (1, 3, 7), (None, 0, 3, 5, 12)):
        aus = list(X.fenster(von, bis, schritt, ab))
        anfang = von if ab is None else max(von, ab)
        assert [x for a, b in aus for x in range(a, b)] == list(range(anfang, bis)) and all(b - a == schritt for a, b in aus[:-1]) and all(0 < b - a <= schritt for a, b in aus)


# ------------------------------------------------------------------ Auswahl

def test_auswahl() -> None:
    alle = ["sensor.a", "sensor.b", "light.a", "sensor.lzs_puffer"]
    for art, auswahl, ausschluss, regeln in product(X.FILTER, ([], ["sensor.a"], ["*.a"]), ([], ["sensor.*"], ["light.a"]), (set(), {"sensor.b"}, set(alle))):
        ruf = lambda: X.auswaehlen([*reversed(alle), "sensor.a"], art, regeln.__contains__, auswahl, ausschluss, lambda e: "lzs" in e)  # noqa: E731
        if art == "nur_auswahl" and not auswahl:
            with pytest.raises(ValueError, match="braucht eine Auswahl"):
                ruf()
            continue
        gewaehlt = {e for e in alle if auswahl == ["*.a"] and e.endswith(".a") or e in auswahl}
        drin = set(alle) if art == "alle" else gewaehlt if art == "nur_auswahl" else gewaehlt | regeln
        weg = {e for e in alle if ausschluss == ["sensor.*"] and e.startswith("sensor.") or e in ausschluss or "lzs" in e}
        assert ruf() == sorted(drin - weg), (art, auswahl, ausschluss, regeln)
    with pytest.raises(ValueError, match="Unbekannter Filter"):
        X.auswaehlen([], "sonst", bool, [], [], bool)
    assert X.passt("sensor.[a]", ["sensor.[a]"]) and not X.passt("sensor.a", ["sensor.[a]"]) and not X.passt("sensor.a", [])


# ------------------------------------------------------------------ Suche nach dem Ende einer Sperre

def test_erste_minute() -> None:
    """Der Betrieb prüft zu jeder vollen Minute. Weitergesucht wird, wo der vorige Aufruf aufhörte, und nichts wird übersprungen."""
    for sekunde, laenge, frei in product((0, 1, 59), (0, 30, 60, 61, 200, 600), (None, 0, 1, 2, 5, 9, 20)):
        ab = T0 + timedelta(seconds=sekunde)
        ok = lambda m, f=frei: f is not None and m >= T0 + f * MIN  # noqa: E731
        minuten = [T0 + i * MIN for i in range(1, 30)]
        for teile in (1, 2, 3):
            gesucht, treffer, gefragt = None, None, []
            for k in range(1, teile + 1):
                bis = ab + timedelta(seconds=laenge * k / teile)
                treffer, gesucht = X._erste_minute(ab, bis, lambda m: gefragt.append(m) or ok(m), gesucht)
                if treffer is not None:
                    break
            assert treffer == next((m for m in minuten if m > T0 and m < bis and ok(m)), None), (sekunde, laenge, frei, teile)
            assert len(gefragt) == len(set(gefragt)), "keine Minute zweimal"


# ------------------------------------------------------------------ Mindestdauer am Ende

@pytest.mark.parametrize(("wartet", "vorher", "soll"), [(None, None, []), (59, None, []), (60, None, [(T0, 2)]), (61, 0, [(T0, 2)]), (61, 2, [])])
def test_abschliessen(wartet, vorher, soll) -> None:
    strom, aus = X.Strom(fehler_code=vorher), X.Ausgabe()
    if wartet is not None:
        strom.fehler_wartet = (2, T0, 60)
    X.fehler_abschliessen(strom, T0 + timedelta(seconds=wartet or 0), aus)
    assert aus.fehler == soll and (strom.fehler_wartet is None) is (wartet != 59)
    assert (strom.fehler_code, strom.fehler_zeit) == ((2, T0) if soll else (vorher, None))


def test_code_setzen() -> None:
    for vorher, code in product((None, 0, 1, 2), (0, 1, 2)):
        strom, aus = X.Strom(fehler_code=vorher), X.Ausgabe()
        X._code_setzen(strom, code, T0, aus)
        neu = code != vorher and not (vorher is None and code == 0)
        assert aus.fehler == ([(T0, code)] if neu else []) and strom.fehler_code == (code if neu else vorher) and strom.fehler_zeit == (T0 if neu else None)


# ------------------------------------------------------------------ Stundenwerte und Abgleich

def test_stundenwerte() -> None:
    zufall = random.Random(3)
    for _ in range(400):
        zeilen = []
        for _ in range(zufall.randint(0, 7)):
            t = T0 + timedelta(minutes=zufall.choice((0, 5, 30, 59, 60, 61, 119)))
            zeilen.append(zufall.choice([(t, float(zufall.randint(0, 9)), None, "x"), (t, None, zufall.choice("ab")), (t, None, None)]))
        aus = X.stunden(zeilen)
        gueltig = [z for z in zeilen if z[1] is not None or z[2] is not None]
        assert set(aus) == {X.stunde_ab(z[0]) for z in gueltig}
        for h, (summe, anzahl, letzter, text, zeit_num, zeit_text) in aus.items():
            hier = [z for z in gueltig if h <= z[0] < h + H]
            zahlen, texte = [z for z in hier if z[1] is not None], [z for z in hier if z[1] is None]
            juengste = lambda liste: [z for z in liste if z[0] == max(x[0] for x in liste)][-1] if liste else (None, None, None)  # noqa: E731
            assert (summe, anzahl) == ((sum(z[1] for z in zahlen), len(zahlen)) if zahlen else (None, 0))
            assert (letzter, zeit_num, text, zeit_text) == (juengste(zahlen)[1], juengste(zahlen)[0], juengste(texte)[2], juengste(texte)[0]), "bei gleicher Zeit gilt die spätere Zeile"


@pytest.mark.parametrize(("mean", "state", "zaehler", "mittel"), [
    (1.5, 7.0, 7.0, 1.5), (1.5, None, 1.5, 1.5), (None, 7.0, 7.0, 7.0), (None, None, None, None), (float("nan"), 7.0, 7.0, None), (1.5, float("inf"), None, 1.5), (0.0, 0, 0.0, 0.0), ("1", 7, 7.0, None)])
def test_statistik(mean, state, zaehler, mittel) -> None:
    for letzter, soll in ((True, zaehler), (False, mittel)):
        aus = X.statistik_stunde({"mean": mean, "state": state}, letzter)
        assert aus == (None if soll is None else (soll, 1, soll)) and (aus is None or all(type(x) is t for x, t in zip(aus, (float, int, float))))
    assert X.statistik_stunde({}, True) is None


def test_schon_da() -> None:
    """Höchstens eine Millisekunde Abstand, egal, wie die Fächer liegen."""
    for basis in (0, 1, 999, 1000, 5_000_500):
        da: dict = {}
        X.merken(da, basis)
        X.merken(da, basis + 50_000)
        assert {k for k in da} == {X.schluessel(basis), X.schluessel(basis + 50_000)}
        for d in (-2001, -1999, -1001, -1000, -999, -1, 0, 1, 999, 1000, 1001, 1999, 2001, 49_000, 48_999, 51_001):
            assert X.schon_da(basis + d, da) is (abs(d) <= 1000 or abs(d - 50_000) <= 1000), (basis, d)
    assert not X.schon_da(5, {})


# ------------------------------------------------------------------ Zustände, Zeitfenster und Neustarts

T = datetime(2026, 12, 1, 12, 0, 7, tzinfo=timezone.utc)       # sieben Sekunden nach der vollen Minute
WEG, UNBEKANNT = "unavailable", "unknown"


def _in(minute: float, fenster) -> bool:
    return any(a <= minute < b for a, b in fenster)


def _rechnen(punkte, *, zu=(), fzu=(), neustart=(), md=0, modus="null", ausfaelle=True, bis=200, schnitte=(), attribute=None):
    """Minuten statt Zeiten. zu: Werte gesperrt, fzu: nur Ausfälle gesperrt. Rückgabe: Werte, Ausfälle, Zähler."""
    wann = lambda t: (t - T) / MIN  # noqa: E731
    strom, werte, fehler, zaehler = X.Strom(), [], [], {}
    grenzen = [0, *schnitte, bis]
    for a, b in zip(grenzen, grenzen[1:]):
        aus = X.verarbeiten([X.Punkt(T + m * MIN, w, *rest) for m, w, *rest in punkte if a <= m < b], strom, ungueltig=frozenset({WEG, UNBEKANNT}), modus=modus,
                            wert_aufteilen=lambda s: (float(s), None), nur_attribute_ignorieren=True, attribute=attribute,
                            werte_erlaubt=lambda t: not _in(wann(t), zu), fehler=(lambda t: (False if _in(wann(t), fzu) else md > 0 or None, 0 if _in(wann(t), fzu) else md)) if ausfaelle else None,
                            fehler_code={UNBEKANNT: 1, WEG: 2}.__getitem__, sperren=[(T + x * MIN, T + y * MIN) for x, y in neustart if x < b and y >= a], bis=T + b * MIN)
        werte += [(round(wann(z[0]), 2), z[1]) for z in aus.werte]
        fehler += [(round(wann(z), 2), c) for z, c in aus.fehler]
        for k in ("verworfen_ungueltig", "verworfen_start", "nur_attribute", "gesperrt", "nachgeholt"):
            zaehler[k] = zaehler.get(k, 0) + getattr(aus, k)
    return werte, fehler, {k: v for k, v in zaehler.items() if v}


N = [(100, 103)]
ENDE = 0.88         # ein Fenster endet zur nächsten vollen Minute, 53 Sekunden nach der krummen


@pytest.mark.parametrize(("fall", "punkte", "optionen", "werte", "fehler", "zaehler"), [
    ("Neustart, bleibt weg", [(100.5, WEG)], {"neustart": N}, [(103, None)], [(103, 2)], {"verworfen_start": 1}),
    ("Neustart, bleibt weg, ohne Markierung", [(100.5, WEG)], {"neustart": N, "modus": "verwerfen"}, [], [(103, 2)], {"verworfen_start": 1, "verworfen_ungueltig": 1}),
    ("Neustart, bleibt weg, Vorzustand unbekannt", [(100.5, WEG)], {"neustart": N, "modus": "uebergang"}, [], [(103, 2)], {"verworfen_start": 1, "verworfen_ungueltig": 1}),
    ("Neustart, bleibt weg, Ausfälle aus", [(100.5, WEG)], {"neustart": N, "ausfaelle": False}, [(103, None)], [], {"verworfen_start": 1}),
    ("Neustart, darin wieder da", [(100.5, WEG), (102, "1")], {"neustart": N}, [(102, 1.0)], [], {"verworfen_start": 1}),
    ("Neustart, genau zum Ende weg", [(103, WEG)], {"neustart": N}, [(103, None)], [(103, 2)], {}),
    ("war schon vorher weg", [(50, WEG), (100.5, UNBEKANNT), (101, WEG)], {"neustart": N}, [(50, None), (103, None)], [(50, 2)], {"verworfen_start": 2}),
    ("war schon vorher weg, ohne neues Ereignis", [(50, WEG)], {"neustart": N}, [(50, None)], [(50, 2)], {}),
    ("anderer Code nach dem Neustart", [(50, WEG), (101, UNBEKANNT)], {"neustart": N}, [(50, None), (103, None)], [(50, 2), (103, 1)], {"verworfen_start": 1}),
    ("zwei Neustarts, durchgehend weg", [(100.5, WEG), (105, UNBEKANNT), (105.5, WEG)], {"neustart": [(104, 107), *N]}, [(103, None), (107, None)], [(103, 2)], {"verworfen_start": 3}),

    ("Fenster endet im Neustart, ist weg", [(95, WEG)], {"neustart": N, "zu": [(90, 102)]}, [(103, None)], [(103, 2)], {"gesperrt": 1}),
    ("Fenster endet im Neustart, ist da", [(95, "2")], {"neustart": N, "zu": [(90, 102)]}, [(102 + ENDE, 2.0)], [], {"gesperrt": 1, "nachgeholt": 1}),
    ("Fenster endet im Neustart, kommt danach wieder", [(95, WEG), (110, "2")], {"neustart": N, "zu": [(90, 102)]}, [(103, None), (110, 2.0)], [(103, 2), (110, 0)], {"gesperrt": 1}),
    ("Fenster beginnt im Neustart", [(100.5, WEG)], {"neustart": N, "zu": [(101, 110)]}, [(110 + ENDE, None)], [(110 + ENDE, 2)], {"verworfen_start": 1}),
    ("Fenster beginnt im Neustart, kommt darin wieder", [(100.5, WEG), (105, "2")], {"neustart": N, "zu": [(101, 110)]}, [(110 + ENDE, 2.0)], [], {"verworfen_start": 1, "gesperrt": 1, "nachgeholt": 1}),
    ("Fenster beginnt im Neustart, vorher schon weg", [(50, WEG), (101.5, WEG)], {"neustart": N, "zu": [(101, 110)]}, [(50, None), (110 + ENDE, None)], [(50, 2)], {"gesperrt": 1}),
    ("Fenster beginnt im Neustart, ist die ganze Zeit da", [], {"neustart": N, "zu": [(101, 110)]}, [], [], {}),
    ("Fenster vorbei, vor der vollen Minute ein neuer Wert", [(95, "2"), (110.5, "3")], {"zu": [(90, 110)]}, [(110.5, 3.0)], [], {"gesperrt": 1}),
    ("Fenster über den ganzen Neustart", [(95, WEG)], {"neustart": N, "zu": [(90, 110)]}, [(110 + ENDE, None)], [(110 + ENDE, 2)], {"gesperrt": 1}),
    ("Fenster über den ganzen Neustart, ist da", [(95, "2")], {"neustart": N, "zu": [(90, 110)]}, [(110 + ENDE, 2.0)], [], {"gesperrt": 1, "nachgeholt": 1}),
    ("Fenster ohne Ende", [(95, WEG)], {"neustart": N, "zu": [(90, 999)]}, [], [], {"gesperrt": 1}),
    ("Fenster ohne Neustart, Ausfälle aus", [(95, WEG)], {"zu": [(90, 110)], "ausfaelle": False}, [(110 + ENDE, None)], [], {"gesperrt": 1}),
    ("Fenster, kommt darin wieder: die 0 geht durch", [(85, WEG), (95, "2")], {"zu": [(90, 110)]}, [(85, None), (110 + ENDE, 2.0)], [(85, 2), (95, 0)], {"gesperrt": 1, "nachgeholt": 1}),
    ("Fenster, danach derselbe Wert", [(95, "1"), (120, "1")], {"zu": [(90, 110)]}, [(110 + ENDE, 1.0)], [], {"gesperrt": 1, "nachgeholt": 1, "nur_attribute": 1}),

    ("Ausfall-Fenster endet im Neustart", [(95, WEG)], {"neustart": N, "fzu": [(90, 102)]}, [(95, None)], [(103, 2)], {}),
    ("Ausfall-Fenster endet im Neustart, dann Mindestdauer", [(95, WEG), (110, "1")], {"neustart": N, "fzu": [(90, 102)], "md": 300}, [(95, None), (110, 1.0)], [(103, 2), (110, 0)], {}),
    ("Ausfall-Fenster über den Neustart, der Ausfall lief schon", [(50, WEG), (100.5, UNBEKANNT), (101, WEG)], {"neustart": N, "fzu": [(90, 110)]}, [(50, None), (103, None)], [(50, 2)], {"verworfen_start": 2}),
    ("Ausfall-Fenster über den Neustart", [(95, WEG)], {"neustart": N, "fzu": [(90, 110)]}, [(95, None)], [(110 + ENDE, 2)], {"nachgeholt": 1}),
    ("Ausfall-Fenster beginnt im Neustart", [(100.5, WEG)], {"neustart": N, "fzu": [(101, 110)]}, [(103, None)], [(110 + ENDE, 2)], {"verworfen_start": 1, "nachgeholt": 1}),
    ("Ausfall-Fenster, kommt vorher wieder", [(95, WEG), (105, "2")], {"neustart": N, "fzu": [(90, 110)]}, [(95, None), (105, 2.0)], [], {}),
    ("Ausfall-Fenster ohne Ende", [(95, WEG)], {"neustart": N, "fzu": [(90, 999)]}, [(95, None)], [], {}),
    ("Ausfall-Fenster und Werte-Fenster, das zweite endet später", [(95, WEG)], {"zu": [(90, 120)], "fzu": [(90, 110)]}, [(120 + ENDE, None)], [(120 + ENDE, 2)], {"gesperrt": 1}),
    ("Ausfall-Fenster endet später als das für Werte", [(95, WEG)], {"zu": [(90, 110)], "fzu": [(90, 120)]}, [(110 + ENDE, None)], [(120 + ENDE, 2)], {"gesperrt": 1, "nachgeholt": 1}),

    ("Mindestdauer ab dem Ende des Neustarts, zu kurz", [(100.5, WEG), (107, "1")], {"neustart": N, "md": 300}, [(103, None), (107, 1.0)], [], {"verworfen_start": 1}),
    ("Mindestdauer ab dem Ende des Neustarts, erreicht", [(100.5, WEG), (108, "1")], {"neustart": N, "md": 300}, [(103, None), (108, 1.0)], [(103, 2), (108, 0)], {"verworfen_start": 1}),
    ("Mindestdauer läuft über den Neustart", [(99, WEG), (101, UNBEKANNT), (110, "1")], {"neustart": N, "md": 300}, [(99, None), (103, None), (110, 1.0)], [(99, 1), (110, 0)], {"verworfen_start": 1}),
    ("Mindestdauer: der erste Code gilt, sobald sie erreicht ist", [(50, UNBEKANNT), (56, WEG), (60, "1")], {"md": 300}, [(50, None), (56, None), (60, 1.0)], [(50, 1), (56, 2), (60, 0)], {}),
    ("Mindestdauer, im Fenster wieder da", [(85, WEG), (95, "2")], {"zu": [(90, 110)], "md": 300}, [(85, None), (110 + ENDE, 2.0)], [(85, 2), (95, 0)], {"gesperrt": 1, "nachgeholt": 1}),
])
@pytest.mark.parametrize("geteilt", [False, True])
def test_fenster_und_neustarts(fall, punkte, optionen, werte, fehler, zaehler, geteilt: bool) -> None:
    """Auch wenn der Import mitten darin einen neuen Abschnitt beginnt, kommt dasselbe heraus."""
    schnitte = [97, 100, 101.5, 102.9, 103, 104.5, 111] if geteilt else []
    aus = _rechnen([(0, "1"), *punkte], schnitte=schnitte, **optionen)
    assert aus == ([(0, 1.0), *werte], fehler, zaehler), fall


def test_egal_wo_geschnitten_wird() -> None:
    """Zufällige Verläufe, einmal am Stück und einmal in Abschnitten gerechnet, wie sie der Import bildet."""
    zufall = random.Random(17)
    for nr in range(1500):
        zeiten = sorted(zufall.sample(range(1, 400), zufall.randint(1, 8)))
        punkte = [(0, "1"), *((m / 2 + zufall.choice((0, 0.1)), zufall.choice(("1", "2", WEG, UNBEKANNT))) for m in zeiten)]
        spanne = lambda: (lambda a: [(a, a + zufall.choice((3, 20, 60)))])(zufall.randint(0, 180)) if zufall.random() < 0.6 else []  # noqa: E731
        opt = {"zu": spanne(), "fzu": spanne(), "neustart": spanne(), "md": zufall.choice((0, 0, 300)), "modus": zufall.choice(("null", "uebergang", "verwerfen"))}
        ganz = _rechnen(punkte, **opt)
        assert ganz == _rechnen(punkte, schnitte=sorted(zufall.sample(range(1, 200), zufall.randint(1, 6))), **opt), (nr, punkte, opt)


def test_attribute_im_import() -> None:
    """Ein Satz geht mit, wenn er neu ist, auch bei gleichem Wert. Ungültige Zustände tragen keinen."""
    satz = lambda _t, a: (str(a), str(a).encode()) if a else None  # noqa: E731
    punkte = [(0, "1", {"a": 1}), (1, "1", {"a": 1}), (2, "1", {"a": 2}), (3, WEG, {"a": 3}), (3.5, WEG, {"a": 9}), (4, "1", {"a": 2}), (5, "2", {"a": 2}), (6, "2", {}), (7, "2", None), (8, "3", {"a": 4})]
    for mit in (True, False):
        roh = []
        strom = X.Strom()
        aus = X.verarbeiten([X.Punkt(T + m * MIN, w, a) for m, w, a in punkte], strom, ungueltig=frozenset({WEG}), modus="null", wert_aufteilen=lambda s: (float(s), None),
                            nur_attribute_ignorieren=True, attribute=satz if mit else None, werte_erlaubt=lambda _t: True, fehler=None, fehler_code=len)
        roh = [((z[0] - T) / MIN, z[1], z[3]) for z in aus.werte]
        assert roh == ([(0, 1.0, "{'a': 1}"), (2, 1.0, "{'a': 2}"), (3, None, None), (4, 1.0, None), (5, 2.0, None), (8, 3.0, "{'a': 4}")] if mit else
                       [(0, 1.0, None), (3, None, None), (4, 1.0, None), (5, 2.0, None), (8, 3.0, None)])
        assert aus.nur_attribute == (4 if mit else 5) and all((z[3] is None) == (z[4] is None) for z in aus.werte)
