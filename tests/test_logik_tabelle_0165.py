"""0.1.65: Die reine Logik gegen eine zweite, einfache Rechnung (Lücken gefunden mit tests_extern/mutation).

Wo es geht, werden alle Kombinationen durchprobiert und mit dem verglichen, was die Beschreibung der Funktion sagt.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from enum import Enum, StrEnum
import hashlib
from itertools import combinations, permutations, product
import json
import random
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.lzs import logik as L

BERLIN = ZoneInfo("Europe/Berlin")
E = "sensor.wind_a"


# ------------------------------------------------------------------ Regeln

def test_regeln_rangfolge() -> None:
    """Alle Kombinationen aus zehn Regeln. Es gilt die erste zutreffende der Rangfolge, sonst der Standard."""
    f = L.Fakten(E, frozenset({"l2", "l1"}), "g", "b")
    stufen = [("exc_entities", E, False, "Entität ausgeschlossen"), ("inc_entities", E, True, "Entität eingeschlossen"),
              ("exc_labels", "l1", False, "Label „l1“ ausgeschlossen"), ("exc_devices", "g", False, "Gerät ausgeschlossen"), ("exc_areas", "b", False, "Bereich „b“ ausgeschlossen"),
              ("inc_labels", "l1", True, "Label „l1“ eingeschlossen"), ("inc_devices", "g", True, "Gerät eingeschlossen"), ("inc_areas", "b", True, "Bereich „b“ eingeschlossen"),
              ("exc_domains", "sensor", False, "Domain „sensor“ ausgeschlossen"), ("exc_globs", "sensor.w*", False, "Muster „sensor.w*“ ausgeschlossen"),
              ("inc_domains", "sensor", True, "Domain „sensor“ eingeschlossen"), ("inc_globs", "*_a", True, "Muster „*_a“ eingeschlossen")]
    for an in product((False, True), repeat=len(stufen)):
        for standard in ("alles", "nichts"):
            opt = {name: [" ", "sonst.*" if "globs" in name else "sonst", *([f" {wert} "] if da else [])] for (name, wert, *_), da in zip(stufen, an)}
            soll = next(((ja, grund) for (_n, _w, ja, grund), da in zip(stufen, an) if da),
                        (True, "Standard: alles speichern") if standard == "alles" else (False, "Standard: nichts speichern"))
            regeln = L.Regeln.aus_optionen({**opt, "standard": standard})
            assert L.entscheide_grund(regeln, f) == soll and L.entscheide(regeln, f) is soll[0]
    alle = L.Regeln.aus_optionen({n: ["l2", "l1"] if "labels" in n else [w] for n, w, *_ in stufen[2:]})
    assert L.entscheide_grund(alle, f)[1] == "Label „l1“ ausgeschlossen", "das erste nach dem Alphabet"
    ohne = L.Fakten("light.x")
    assert ohne.domain == "light" and L.Fakten("ohne_punkt").domain == "ohne_punkt" and L.entscheide(alle, ohne) is True
    assert L.entscheide(L.Regeln.aus_optionen({}), ohne) is True and L.Regeln.aus_optionen({"inc_labels": None}).inc_labels == set() and L.Regeln.aus_optionen({"exc_globs": None}).exc_globs == []


@pytest.mark.parametrize(("aktiv", "modus", "label", "minute", "regeln", "soll"), [
    (False, "durchgehend", "t", 0, True, False), (True, "durchgehend", None, 30, True, True), (True, "durchgehend", None, 30, False, False),
    (True, "nur_label", "t", 30, False, True), (True, "nur_label", "x", 0, True, False), (True, "nur_label", None, 0, True, False), (True, "nur_label", "", 0, True, False),
    (True, "zeitfenster", None, 12, True, True), (True, "zeitfenster", None, 12, False, False), (True, "zeitfenster", None, 15, True, False),
    (True, "zeitfenster", None, None, True, True), (True, "zeitfenster", None, None, False, False), (True, "anders", "t", 12, True, False), (True, None, "t", 12, True, False),
])
def test_beta(aktiv, modus, label, minute, regeln, soll) -> None:
    gefragt = []
    assert L.beta_erlaubt(aktiv, modus, label, frozenset({"t", ""}), minute, 10, 5, lambda: gefragt.append(1) or regeln) is soll
    assert not gefragt or modus in ("durchgehend", "zeitfenster")


def test_attribute_regeln() -> None:
    f = L.Fakten(E, frozenset({"l2", "l1"}))
    for ent, lab, mus in product((False, True), repeat=3):
        opt = {"attribute_entitaeten": [" ", f" {E} "] if ent else [], "attribute_labels": ["l1 ", "l2", ""] if lab else None, "attribute_muster": ["x*", " *_a ", " "] if mus else []}
        r = L.AttributRegeln.aus_optionen(opt)
        soll = "Entität ausgewählt" if ent else "Label „l1“ ausgewählt" if lab else "Muster „*_a“ ausgewählt" if mus else None
        assert r.grund(f) == ((True, soll) if soll else (False, "nicht ausgewählt (Standard: keine Attribute)")) and r.erlaubt(f) is bool(soll)
        aus = L.AttributRegeln.aus_optionen({**opt, "attribute_speichern": False})
        assert not aus.erlaubt(f) and not aus.grund(f)[0], "Hauptschalter"
        assert L.AttributRegeln.aus_optionen({**opt, "attribute_speichern": True}).erlaubt(f) is bool(soll)
        assert r.muster == (["x*", "*_a"] if mus else []) and "" not in r.labels | r.entitaeten
    leer = L.AttributRegeln.aus_optionen({"attribute_entitaeten": None, "attribute_labels": None, "attribute_muster": None})
    assert (leer.entitaeten, leer.labels, leer.muster) == (set(), set(), [])


def test_modus_regeln() -> None:
    """Die Entität geht vor. Bei mehreren Labels und bei Doppelnennung gewinnt markieren vor null vor verwerfen."""
    namen = {"verwerfen": "verwerfen", "null": "null", "uebergang": "markieren"}
    rang = ["uebergang", "null", "verwerfen"]
    for je_label in product((None, *rang), repeat=2):
        for eigene in (None, *rang):
            opt: dict = {"ungueltig_modus": "null"}
            for label, m in zip(("a", "b"), je_label):
                if m:
                    opt.setdefault(f"{namen[m]}_labels", []).append(label)
            if eigene:
                opt[f"{namen[eigene]}_entitaeten"] = [E]
            r = L.ModusRegeln.aus_optionen(opt)
            soll = next((m for m in rang if m in je_label), None)
            f = L.Fakten(E, frozenset({"b", "a"}))
            assert r.modus_grund(f) == ((eigene, "für die Entität festgelegt") if eigene else (soll, f"Label „{'a' if je_label[0] == soll else 'b'}“") if soll else ("null", "Standard"))
            assert r.modus(f) == r.modus_grund(f)[0]
    alle = L.ModusRegeln.aus_optionen({f"{n}_{was}": [E] for n in namen.values() for was in ("entitaeten", "labels")})
    assert alle.modus(L.Fakten(E)) == "uebergang" and alle.labels == {E: "uebergang"} and L.ModusRegeln.aus_optionen({}).standard == "verwerfen"


# ------------------------------------------------------------------ Verfolger

def test_ausfall_verfolger() -> None:
    """Alle Folgen aus gültig, ungültig, vergessen und gemerkt bis Länge 4."""
    for modus in ("verwerfen", "null", "uebergang"):
        for folge in product("guvm", repeat=4):
            v, vorher = L.AusfallVerfolger(), None
            for schritt in folge:
                if schritt == "v":
                    v.vergessen("a")
                    v.vergessen("gibt es nicht")
                    vorher = None
                elif schritt == "m":
                    v.gueltig_merken("a")
                    vorher = "g"
                else:
                    soll = "schreiben" if schritt == "g" else "null" if modus == "null" or modus == "uebergang" and vorher == "g" else "verwerfen"
                    assert v.behandeln("a", modus, schritt == "u") == soll, (modus, folge)
                    vorher = schritt
                assert len(v) == (vorher is not None)
            assert v.behandeln("b", "uebergang", True) == "verwerfen", "jede Entität für sich"


def test_fehler_verfolger() -> None:
    for folge in product((0, 1, 2, "vergessen", "laden0", "laden2"), repeat=3):
        v, stand = L.FehlerVerfolger(), None
        for s in folge:
            if s == "vergessen":
                v.vergessen("a")
                stand = None
            elif isinstance(s, str):
                v.laden("a", int(s[-1]))
                stand = int(s[-1]) if stand is None else stand
            else:
                neu = s != stand and not (stand is None and s == 0)
                assert v.uebergang("a", s) == (s if neu else None), folge
                stand = s if neu else stand
            assert (v.code("a"), v.offen("a"), v.offene(), v.alle(), len(v)) == (
                stand, bool(stand), ["a"] if stand else [], [] if stand is None else [("a", stand)], int(stand is not None)), folge


def test_namen_der_ausfaelle() -> None:
    assert L.fehler_entitaet("sensor.a") == "sensor.a#f1g" and L.ist_fehler_entitaet("sensor.a#f1g") and not L.ist_fehler_entitaet("sensor.a")
    assert [L.fehler_code(x) for x in ("unknown", "unavailable", "", "sonst")] == [1, 2, 3, 3]
    for muster, ok in (("sensor.*", True), ("sensor.a_1", True), ("*.a", False), ("sensor.A", False), ("sensor.a?", False), ("sensor", False), ("", False), (None, False), ("a.b\n", False)):
        assert L.ausnahme_gueltig(muster) is ok and L.ziel_gueltig(muster) is ok, muster
    assert L.ausgeblendet("sensor.ab", ["light.*", "sensor.a*"]) and not L.ausgeblendet("sensor.ab", ["*.ab", "sensor.b*"]) and not L.ausgeblendet("sensor.ab", None)


# ------------------------------------------------------------------ Text, Einheit, Wert, Art

def test_text_und_merkmale() -> None:
    class Alt(str, Enum):
        W = "W"

    class Neu(StrEnum):
        M = "Mbit/s"

    assert [L.text_bereinigen(x) for x in ("a\x00b", "ü", "\x00ü\x00", "a\ud800b", "\ud83d\ude00", "")] == ["ab", "ü", "ü", "a?b", "??", ""]
    assert [L.merkmal_text(x) for x in (None, "W\x00", Alt.W, Neu.M, 5, 1.5, True, [1], {"a": 1})] == [None, "W", "W", "Mbit/s", "5", "1.5", "True", None, None]
    assert type(L.merkmal_text(Alt.W)) is str


@pytest.mark.parametrize(("a", "b", "gleich"), [
    ("W", "W", True), ("W", "kW", False), (None, None, True), (None, "", True), ("", None, True), ("W", None, False), (None, "W", False), ("", "W", False),
    ("Mbps", "Mbit/s", True), ("m³", "m3", True), ("µg", "μg", True), ("°C", "℃", True), ("l", "L", True), (" W", "W", True), ("VAr", "var", True), ("MW", "mW", False),
    (5, "5", True), ([1], "W", False), ([1], None, False), ([1], [2], False), ("\x00", None, False), ("\x00", "W", False),
])
def test_einheiten(a, b, gleich) -> None:
    assert L.einheit_gleich(a, b) is gleich and L.einheit_gleich(b, a) is gleich


def test_wert_aufteilen() -> None:
    ja = frozenset({"switch"})
    for domain, state, soll in (("switch", "on", (1.0, None)), ("switch", "off", (0.0, None)), ("switch", "5", (5.0, None)), ("switch", "auto", (None, "auto")),
                                ("sensor", "on", (None, "on")), ("sensor", "5", (5.0, None)), ("sensor", " 5 ", (5.0, None)), ("sensor", "1e3", (1000.0, None)), ("sensor", "-0", (0.0, None)),
                                ("sensor", "nan", (None, "nan")), ("sensor", "inf", (None, "inf")), ("sensor", "1e999", (None, "1e999")), ("sensor", "2026_12", (None, "2026_12")),
                                ("sensor", "", (None, "")), ("sensor", "a\x00", (None, "a")), ("sensor", "5,0", (None, "5,0"))):
        assert L.wert_aufteilen(domain, state, ja) == soll, (domain, state)


@pytest.mark.parametrize(("domain", "state_class", "einheit", "device_class", "eid", "art"), [
    ("sensor", None, "W", "power", E, "mittel"), ("sensor", "total", "W", None, E, "letzter"), ("sensor", "total_increasing", None, None, E, "letzter"),
    ("switch", "measurement", None, None, E, "letzter"), ("sensor", "measurement_angle", None, None, "sensor.x", "letzter"), ("sensor", "measurement", None, "wind_direction", "sensor.x", "letzter"),
    ("sensor", "measurement", "°", None, "sensor.WIND_x", "letzter"), ("sensor", "measurement", "°", None, "sensor.x", "mittel"), ("sensor", "measurement", "W", None, E, "mittel"),
    ("sensor", None, "kWh", None, "sensor.x", "letzter"), ("sensor", None, None, "gas", "sensor.x", "letzter"), ("sensor", "measurement", "kWh", "energy", "sensor.x", "mittel"),
    ("sensor", None, "kWh", "energy_storage", "sensor.x", "mittel"), ("sensor", None, "L", "volume_storage", "sensor.x", "mittel"), ("sensor", None, "°C", None, "sensor.x", "mittel"),
])
def test_art(domain, state_class, einheit, device_class, eid, art) -> None:
    assert L.art_ermitteln(domain, state_class, frozenset({"switch"}), einheit, device_class, eid) == art
    assert L.ist_zaehler(state_class) is (state_class in ("total", "total_increasing"))


# ------------------------------------------------------------------ Fenster, Spannen, Kürzen

def test_im_fenster() -> None:
    for start in (0, 1, 30, 58, 59):
        for laenge in (-1, 0, 1, 2, 5, 59, 60, 61):
            offen = {(start + i) % 60 for i in range(max(0, laenge))}
            assert [L.im_fenster(m, start, laenge) for m in range(60)] == [m in offen for m in range(60)], (start, laenge)


def test_spannen() -> None:
    """Gerechnet mit ganzen Zahlen statt Zeiten: jede Lage zweier Spannen zu einer dritten."""
    paare = [(a, b) for a in range(0, 12, 2) for b in range(a, 12, 2)]
    for abstand in (0, 1, 2):
        for eins, zwei, neu in product(paare, paare, paare[::2]):
            liste = L.spanne_aufnehmen(L.spanne_aufnehmen([], *eins, abstand), *zwei, abstand)
            aus = L.spanne_aufnehmen(liste, *neu, abstand)
            assert aus == sorted(aus) and all(b[0] - a[1] > abstand for a, b in zip(aus, aus[1:])), "getrennt nur mit mehr Abstand"
            alle = [eins, zwei, neu]
            assert min(a for a, _ in aus) == min(a for a, _ in alle) and max(b for _, b in aus) == max(b for _, b in alle)
            assert all(any(a <= x and y <= b for a, b in aus) for x, y in alle), "keine geht verloren"
            assert {a for a, _ in aus} <= {a for a, _ in alle} and {b for _, b in aus} <= {b for _, b in alle}, "und nichts kommt dazu"


def test_ohne_spannen() -> None:
    strecken = [(a, b) for a in range(7) for b in range(a + 1, 7)]
    for von, bis in [*strecken, (3, 3)]:
        for weg in [[], *[[s] for s in strecken], *[[a, b] for a, b in combinations(strecken, 2) if a[1] <= b[0]], [(1, 4), (2, 3)]]:
            frei = {x for x in range(von, bis) if not any(a <= x < b for a, b in weg)}
            aus = L.ohne_spannen(von, bis, weg)
            assert {x for a, b in aus for x in range(a, b)} == frei and all(a < b for a, b in aus) and aus == sorted(aus), (von, bis, weg)
            assert all(a[1] < b[0] for a, b in zip(aus, aus[1:]))


@pytest.mark.parametrize("laenge", [6, 80, 200])
def test_puffer_kuerzen(laenge: int) -> None:
    """Zuerst die ältesten unwichtigen, dann die ältesten wichtigen. Bei wenigen und bei vielen Zeilen zu viel."""
    zufall = random.Random(laenge)
    for _ in range(60):
        wichtig = {i for i in range(laenge) if zufall.random() < zufall.choice((0.1, 0.5, 0.95))}
        for maximum in (0, 1, laenge // 2, laenge - 65, laenge - 64, laenge - 1, laenge, laenge + 5):
            maximum = max(0, maximum)
            reihe = [*(i for i in range(laenge) if i not in wichtig), *sorted(wichtig)]
            weg = set(reihe[:max(0, laenge - maximum)])
            aus = L.puffer_kuerzen(list(range(laenge)), maximum, wichtig.__contains__)
            assert aus == ([i for i in range(laenge) if i not in weg], sorted(weg)), (maximum, wichtig)


def test_ausduennen() -> None:
    """Je Schlüssel bleibt die letzte unwichtige Zeile. Der jüngste Attributsatz des Schlüssels geht auf sie über, wenn sie keinen trägt."""
    for arten in product(("a", "b", "W"), repeat=4):
        for saetze in product((None, "s"), repeat=4):
            zeilen = [SimpleNamespace(nr=i, k=k, attr_hash=s and f"{s}{i}", attr_json=s and f"j{i}") for i, (k, s) in enumerate(zip(arten, saetze))]
            letzte = {z.k: z for z in zeilen if z.k != "W"}
            soll = {}
            for k, ziel in letzte.items():
                eigene = [z.attr_hash for z in zeilen if z.k == k and z.attr_hash]
                soll[k] = eigene[-1] if eigene else None
            behalten, weg = L.ausduennen(zeilen, lambda z: z.k == "W", lambda z: z.k)
            assert [z.nr for z in behalten] == [z.nr for z in zeilen if z.k == "W" or letzte[z.k] is z]
            assert sorted([*behalten, *weg], key=lambda z: z.nr) == zeilen and [z.nr for z in weg] == sorted(z.nr for z in weg)
            assert {k: z.attr_hash for k, z in letzte.items()} == soll and all((z.attr_hash is None) == (z.attr_json is None) for z in zeilen)


# ------------------------------------------------------------------ Attribute, Plan, Kleinkram

def test_attribute_json() -> None:
    text, h = L.attribute_json({"b": float("nan"), "a": {3, 1, 2}, "ü": ("x\x00", [float("inf"), 1.5]), "d": {5: {"z": None, "y": date(2026, 12, 25)}}, "e": frozenset({"b", 1, "a"})})
    assert json.loads(text) == {"a": [1, 2, 3], "b": None, "d": {"5": {"y": "2026-12-25", "z": None}}, "e": [1, "a", "b"], "ü": ["x", [None, 1.5]]}
    assert text.startswith('{"a":[1,2,3],"b":null,') and '"ü":' in text and h == hashlib.sha1(text.encode()).digest()
    assert L.attribute_json({"a": 1, "b": 2}) == L.attribute_json({"b": 2, "a": 1}) and L.attribute_json({}) [0] == "{}"


def test_summe() -> None:
    assert L.summe_stimmt(1e9, 1e9 + 0.5) and not L.summe_stimmt(1e9, 1e9 + 2) and L.summe_stimmt(0.0, 5e-7) and not L.summe_stimmt(0.0, 2e-6)


PLAN = {"id": "x", "zustand": "laeuft", "angaben": {}, "entitaeten": ["sensor.a"], "zaehler": {"a": 1, "b": 1.5}, "stand": {"nr": 3}, "hinweise": []}


@pytest.mark.parametrize(("aenderung", "ok"), [
    ({}, True), *[({k: None}, False) for k in PLAN], *[({k: 5}, False) for k in PLAN],
    *[({k: v}, ok) for k in ("explizit", "sperren", "protokoll", "zonen") for v, ok in (([], True), ({}, False), (None, False))],
    *[({k: v}, ok) for k in ("statistik", "uebersprungen") for v, ok in (({}, True), ([], False), (None, False))],
    ({"teil": None}, True), ({"teil": {"entitaet": "a", "stunden": 5}}, True), ({"teil": 5}, False), ({"teil": {"entitaet": 1, "stunden": 5}}, False),
    ({"teil": {"entitaet": "a", "stunden": True}}, False), ({"teil": {"entitaet": "a"}}, False),
    ({"entitaeten": ["a", 5]}, False), ({"explizit": [5]}, False), ({"explizit": ["a"]}, True),
    ({"sperren": [[1, 2], (3, 4)]}, True), ({"sperren": [[1]]}, False), ({"sperren": ["ab"]}, False), ({"sperren": [5]}, False),
    ({"zaehler": {"a": True}}, False), ({"zaehler": {"a": "1"}}, False), ({"zaehler": {"a": 1, "b": "1"}}, False), ({"zaehler": {}}, True), ({"stand": {"nr": True}}, False), ({"stand": {"nr": "3"}}, False), ({"stand": {}}, False), ({"stand": {"nr": 3, "x": 1}}, True),
])
def test_plan(aenderung: dict, ok: bool) -> None:
    if ok:
        L.plan_pruefen({**PLAN, **aenderung}, {"nr": int})
    else:
        with pytest.raises(ValueError):
            L.plan_pruefen({**PLAN, **aenderung}, {"nr": int})


def test_plan_ohne_form() -> None:
    for kaputt in (None, [], "x", 5):
        with pytest.raises(ValueError, match="unbekannte Form"):
            L.plan_pruefen(kaputt, {})


def test_wartezeit() -> None:
    assert [L.wartezeit(n) for n in (-1, 0, 1, 2, 3, 6, 7, 8, 1000)] == [0.0, 0.0, 5.0, 10.0, 20.0, 160.0, 300.0, 300.0, 300.0]
    assert L.wartezeit(1000, basis=1.0, maximum=1e9) == 65536.0 and L.wartezeit(3, basis=2.0, maximum=7.0) == 7.0


def test_namen() -> None:
    assert [L.schema_gueltig(x) for x in ("lzs", "_a1", "a" * 63, "a" * 64, "1a", "Lzs", "a-b", "", None, "a\n")] == [True, True, True, False, False, False, False, False, False, False]
    assert [L.host_normalisieren(x) for x in (" DB.fritz.box. ", "a . . ", "a", "", None, "a..", ". a")] == ["db.fritz.box", "a", "a", "", "", "a", ". a"]
    assert [L.profil_id_aus_name(n, v) for n, v in (("Nachts Über-Öl ß!", ()), ("", ()), (None, ()), ("a", {"a"}), ("a", {"a", "a_2", "a_3"}), ("x" * 50, ()), ("Ä", ()), ("–", {"profil"}))] == [
        "nachts_ueber_oel_ss", "profil", "profil", "a_2", "a_4", "x" * 30, "ae", "profil_2"]


# ------------------------------------------------------------------ Profile

def test_ziel_deckt() -> None:
    """Deckt ein Muster ein anderes ab, trifft es alles, was dieses trifft."""
    namen = ["s." + "".join(x) for n in (1, 2, 3) for x in product("ab", repeat=n)]
    ziele = ["s." + "".join(x) for n in (1, 2, 3) for x in product("ab*", repeat=n) if "**" not in "".join(x)]
    for weit, eng in product(ziele, ziele):
        trifft = {z: {n for n in namen if L.ziel_trifft(z, n)} for z in (weit, eng)}
        if L.ziel_deckt(weit, eng):
            assert trifft[eng] <= trifft[weit], (weit, eng)
        elif "*" not in eng:
            assert eng not in trifft[weit]
    assert L.ziel_deckt("s.a*", "s.a*b") and L.ziel_deckt("s.*", "s.a*") and not L.ziel_deckt("s.a*", "s.*") and not L.ziel_deckt("s.a", "s.a*") and L.ziel_deckt("s.a", "s.a")
    assert not L.ist_muster("s.a") and L.ziel_trifft("s.[ab]", "s.[ab]") and not L.ziel_trifft("s.[ab]", "s.a")


UHR = {"bezug": "uhr", "zeit": "22:00"}
GUT = {"id": "p", "name": "P", "prio": 5, "art": "sperre", "was": "fehler", "wann": {"typ": "immer"}, "ziele": ["sensor.a"]}


@pytest.mark.parametrize(("aenderung", "fehler"), [
    ({}, []), ({"name": " "}, ["Name fehlt"]), ({"name": None}, ["Name fehlt"]), ({"id": "P"}, ["ID ungültig"]), ({"id": None}, ["ID ungültig"]), ({"id": "a" * 41}, ["ID ungültig"]),
    ({"prio": 0}, ["Prio 1–99"]), ({"prio": 100}, ["Prio 1–99"]), ({"prio": 1}, []), ({"prio": 99}, []), ({"prio": None}, ["Prio 1–99"]), ({"prio": "x"}, ["Prio 1–99"]),
    ({"prio": 7}, ["Prio 7 ist schon vergeben (Profil „Q“)"]), ({"art": "x"}, ["Art: sperre oder freigabe"]), ({"was": "x"}, ["Was: entitaet, attribute oder fehler"]),
    ({"wann": "immer"}, ["Wann: als Angabe mit typ, z. B. {typ: immer}"]), ({"wann": {}}, ["Wann: immer oder fenster"]), ({"wann": None}, ["Wann: immer oder fenster"]), ({"wann": {"typ": "x"}}, ["Wann: immer oder fenster"]),
    ({"wann": {"typ": "fenster", "beginn": UHR, "ende": UHR}}, []), ({"wann": {"typ": "fenster", "beginn": UHR}}, ["Ende: fehlt"]), ({"wann": {"typ": "fenster", "ende": UHR}}, ["Beginn: fehlt"]),
    ({"mindestdauer": -1}, ["Mindestdauer 0–3600 s"]), ({"mindestdauer": 3601}, ["Mindestdauer 0–3600 s"]), ({"mindestdauer": "x"}, ["Mindestdauer 0–3600 s"]), ({"mindestdauer": 3600}, []),
    ({"mindestdauer": 0, "was": "entitaet"}, []), ({"mindestdauer": 5, "was": "entitaet"}, ["Mindestdauer gibt es nur bei Sperre + Fehler"]), ({"mindestdauer": 5, "art": "freigabe"}, ["Mindestdauer gibt es nur bei Sperre + Fehler"]),
    ({"ziele": ["sensor.a", "x", "Y.z"]}, ["Ungültige Ziele: x, Y.z (Form domain.objekt, Platzhalter nur *)"]), ({"ziele": None}, []),
])
def test_profil_pruefen(aenderung: dict, fehler: list) -> None:
    assert L.profil_pruefen({**GUT, **aenderung}, [{"prio": 7, "name": "Q"}, {"name": "ohne Prio"}]) == fehler


@pytest.mark.parametrize(("punkt", "text"), [
    (None, "X: fehlt"), ("uhr", "X: fehlt"), (UHR, None), ({"bezug": "uhr", "zeit": "24:00"}, "X: Uhrzeit als HH:MM"), ({"bezug": "uhr", "zeit": "7:00"}, "X: Uhrzeit als HH:MM"), ({"bezug": "uhr"}, "X: Uhrzeit als HH:MM"),
    ({"bezug": "aufgang"}, None), ({"bezug": "untergang", "versatz": -720}, None), ({"bezug": "untergang", "versatz": 720}, None), ({"bezug": "aufgang", "versatz": 721}, "X: Versatz höchstens ±720 min"),
    ({"bezug": "aufgang", "versatz": -721}, "X: Versatz höchstens ±720 min"), ({"bezug": "aufgang", "versatz": 1.5}, "X: Versatz in ganzen Minuten"), ({"bezug": "aufgang", "versatz": True}, "X: Versatz in ganzen Minuten"),
    ({"bezug": "aufgang", "versatz": None}, "X: Versatz in ganzen Minuten"), ({"bezug": "aufgang", "versatz": float("inf")}, "X: Versatz in ganzen Minuten"), ({"bezug": "aufgang", "versatz": "30"}, None), ({"bezug": "mond"}, "X: Bezug uhr, aufgang oder untergang"),
])
def test_zeitpunkt_pruefen(punkt, text) -> None:
    assert L._punkt_pruefen(punkt, "X") == ([] if text is None else [text])


def test_profile_laden() -> None:
    p = [{**GUT, "id": "f", "prio": 2, "ziele": [5]}, {**GUT, "id": "a", "prio": 9}, {**GUT, "id": "b", "prio": "3", "name": "B", "mindestdauer": "60"}, {**GUT, "id": "c", "prio": 9}, {**GUT, "id": "D"}, "Unsinn", None, {**GUT, "id": "e", "prio": 1, "ziele": None, "wann": None}]
    assert [x.id for x in L.profile_laden(p)] == ["b", "a"] and L.profile_laden(None) == [], "ohne wann ungültig, bei gleicher Prio gilt das erste"
    b = L.profile_laden(p)[0]
    assert b == L.Profil("b", "B", 3, "sperre", "fehler", {"typ": "immer"}, 60, ("sensor.a",)) and not b.zeitabhaengig and b.trifft("sensor.a") and not b.trifft("sensor.b")
    assert L.Profil.aus_dict({**GUT, "wann": None, "name": ""}).wann == {"typ": "immer"} and L.Profil.aus_dict({**GUT, "name": ""}).name == "p"
    assert L.Profil.aus_dict({**GUT, "wann": {"typ": "fenster"}}).zeitabhaengig and L.Profil.aus_dict({**GUT, "ziele": None}).ziele == ()


def test_profil_kurztext() -> None:
    fenster = {"typ": "fenster", "beginn": UHR, "ende": {"bezug": "aufgang", "versatz": 60}}
    assert L.profil_kurztext({**GUT, "mindestdauer": 60}) == "Sperre · Fehler · immer · erst ab 60 s"
    assert L.profil_kurztext({**GUT, "art": "freigabe", "was": "entitaet", "wann": fenster}) == "Freigabe · Werte · 22:00 Uhr bis Sonnenaufgang +60 min"
    assert L.profil_kurztext({"wann": {"typ": "fenster", "beginn": {"bezug": "untergang", "versatz": -5}, "ende": {"bezug": "untergang"}}, "was": "attribute"}) == (
        "Freigabe · Attribute · Sonnenuntergang −5 min bis Sonnenuntergang")
    assert L.profil_kurztext({}) == "Freigabe · ? · immer"


def _p(pid: str, prio: int, art: str = "sperre", was: str = "fehler", md: int = 0, ziele=("s.*",), wann=None) -> L.Profil:
    return L.Profil(pid, pid.upper(), prio, art, was, wann or {"typ": "immer"}, md, tuple(ziele))


def test_profil_entscheiden() -> None:
    """Nie vor Immer vor dem ersten aktiven Profil für diesen Bereich, das die Entität trifft."""
    profile = [_p("a", 1, ziele=("s.b",)), _p("b", 2, "freigabe", "entitaet"), _p("c", 3, md=60), _p("d", 4), _p("e", 5, "freigabe")]
    for anzahl in range(len(profile) + 1):
        for wahl in combinations(profile, anzahl):
            for aktiv in ({p.id for p in wahl}, {"d", "e"}, set()):
                for was, nie, immer in product(("fehler", "entitaet", "attribute"), ([], ["s.a"], ["s.x"]), ([], ["s.*"], ["s.x"])):
                    e = L.profil_entscheiden("s.a", was, immer, nie, list(wahl), lambda p, a=aktiv: p.id in a)
                    p = next((p for p in wahl if p.was == was and p.trifft("s.a") and p.id in aktiv), None)
                    if nie == ["s.a"]:
                        soll = (False, None, 0)
                    elif immer == ["s.*"]:
                        soll = (None if was == "attribute" else True, None, 0)
                    else:
                        soll = (None, None, 0) if p is None else (p.art == "freigabe" or p.mindestdauer > 0, p.id, p.mindestdauer)
                    assert (e.erlaubt, e.profil, e.mindestdauer) == soll, (wahl, aktiv, was, nie, immer)
    assert L.profil_entscheiden("s.a", "fehler", [], [], profile[2:3], lambda _p: True).grund == "Profil „C“ (Prio 3): erst ab 60 s"
    assert L.profil_entscheiden("s.a", "fehler", [], [], profile[3:4], lambda _p: True).grund == "Profil „D“ (Prio 4)"
    assert L.profil_entscheiden("s.a", "fehler", ["s.*"], [], [], lambda _p: True).grund == "Immer senden (s.*)" and L.KEIN_PROFIL.grund == "kein Profil"


def test_profil_hinweise() -> None:
    """Gegen eine Rechnung, die jede Entität gegen jedes Ziel hält."""
    zufall = random.Random(5)
    namen = [f"s.{a}{b}" for a in "abc" for b in "xyz"]
    ziele = [*namen, "s.*", "s.a*", "s.*x", "s.gibt_es_nicht", "s.b*"]
    for _ in range(150):
        immer, nie = ([zufall.choice(ziele) for _ in range(zufall.randint(0, 3))] for _ in range(2))
        profile = [_p(f"p{i}", i + 1, zufall.choice(("sperre", "freigabe")), zufall.choice(("fehler", "entitaet")), ziele=[zufall.choice(ziele) for _ in range(zufall.randint(0, 4))]) for i in range(4)]
        aus = L.profil_hinweise(profile, immer, nie, namen)
        tr = lambda liste, e: any(L.ziel_trifft(z, e) for z in liste)  # noqa: E731
        assert aus["listen"] == {n: {"treffer": sum(tr(l, e) for e in namen), "doppelt": _doppelt(l)} for n, l in (("immer_senden", immer), ("nie_senden", nie))}
        assert aus["konflikte"] == [{"entity_id": e, "immer": next(z for z in immer if L.ziel_trifft(z, e)), "nie": next(z for z in nie if L.ziel_trifft(z, e))} for e in namen if tr(immer, e) and tr(nie, e)]
        for i, p in enumerate(profile):
            treffer = [e for e in namen if p.trifft(e)]
            fest = [e for e in treffer if tr(immer, e) or tr(nie, e)]
            ueber: dict = {}
            for e in treffer:
                q = next((q for q in profile[:i] if q.was == p.was and q.trifft(e)), None)
                if e not in fest and q is not None:
                    ueber.setdefault(q.id, []).append(e)
            assert aus["profile"][p.id] == {"treffer": len(treffer), "treffer_liste": treffer, "ueberdeckt": ueber, "ueberdeckt_anzahl": sum(map(len, ueber.values())), "feste_liste": fest,
                                            "doppelt": _doppelt(p.ziele), "leer": [z for z in p.ziele if not any(L.ziel_trifft(z, e) for e in namen)]}


def _doppelt(ziele) -> list[str]:
    aus = []
    for i, z in enumerate(ziele):
        w = next((w for j, w in enumerate(ziele) if i != j and L.ziel_deckt(w, z) and (w != z or j < i)), None)
        if w is not None:
            aus.append(f"{z} (schon durch {w})")
    return aus


def test_hinweise_sind_begrenzt() -> None:
    viele = [f"s.n{i}" for i in range(500)]
    aus = L.profil_hinweise([_p("a", 1), _p("b", 2), _p("c", 3, was="entitaet")], viele[:100], [], viele)["profile"]
    assert (aus["b"]["treffer"], len(aus["b"]["treffer_liste"]), len(aus["b"]["ueberdeckt"]["a"]), aus["b"]["ueberdeckt_anzahl"], len(aus["b"]["feste_liste"])) == (500, 200, 50, 400, 50)


def test_ziel_pruefen() -> None:
    namen = [f"s.a{i}" for i in range(12)] + ["s.b"]
    profile = [_p("p", 1, ziele=("s.a*", "s.b")), _p("q", 2, ziele=("s.a1", "s.a2")), _p("r", 3, ziele=("s.c",))]
    z = L.ziel_pruefen("s.a*", "p", profile, ["s.a1"], ["s.*"], namen)
    assert z == {"gueltig": True, "treffer": 12, "beispiele": namen[:10], "doppelt": ["s.a*"], "konflikt": [], "feste_liste": namen[:10],
                 "andere_profile": [{"profil": "q", "name": "Q", "prio": 2, "was": "fehler", "anzahl": 2, "beispiele": ["s.a1", "s.a2"]}]}
    z = L.ziel_pruefen("s.a1", None, profile, ["s.a*", "s.x"], ["s.a1"], namen, liste="immer_senden")
    assert (z["doppelt"], z["konflikt"], z["feste_liste"], [p["profil"] for p in z["andere_profile"]]) == (["s.a*"], ["s.a1"], [], ["p", "q"])
    z = L.ziel_pruefen("s.a1", None, profile, ["s.a*", "s.x"], ["s.a1"], namen, liste="nie_senden")
    assert (z["doppelt"], z["konflikt"]) == (["s.a1"], ["s.a1"])
    z = L.ziel_pruefen("s.a*", None, profile, [], ["s.*"], namen, liste="immer_senden")
    assert z["konflikt"] == namen[:10] and len(z["andere_profile"][0]["beispiele"]) == 5 and z["andere_profile"][0]["anzahl"] == 12
    z = L.ziel_pruefen("Unsinn", "gibt es nicht", profile, [], [], namen)
    assert (z["gueltig"], z["treffer"], z["doppelt"], z["andere_profile"]) == (False, 0, [], [])


# ------------------------------------------------------------------ Zeitfenster

def _sonne(ereignis: str, tag: date) -> datetime | None:
    """Kein Aufgang am 24., kein Untergang am 26. (Polarnacht im Kleinen)."""
    if (ereignis, tag.day) in (("sunrise", 24), ("sunset", 26)):
        return None
    return datetime.combine(tag, time(8, 11) if ereignis == "sunrise" else time(16, 27), tzinfo=BERLIN)


PUNKTE = [{"bezug": "uhr", "zeit": z} for z in ("00:00", "02:30", "08:00", "22:00", "23:59")] + [
    {"bezug": b, "versatz": v} for b in ("aufgang", "untergang") for v in (-600, 0, 30, 600)]


@pytest.mark.parametrize("tag", [date(2026, 12, 24), date(2026, 3, 29), date(2026, 10, 25)])
def test_fenster_gegen_alle_beginne_und_enden(tag: date) -> None:
    """Aktiv heißt: Es gab einen Beginn, und das nächste Ende danach steht noch aus."""
    tage = [tag + timedelta(days=d) for d in range(-4, 5)]

    def zeiten(p: dict) -> list[datetime]:
        if p["bezug"] == "uhr":
            h, m = map(int, p["zeit"].split(":"))
            aus = []
            for t in tage:
                z = datetime.combine(t, time(h, m), tzinfo=BERLIN).astimezone(timezone.utc)
                if z.astimezone(BERLIN).time() != time(h, m):       # gibt es am Tag der Umstellung nicht
                    z = datetime(2026, 3, 29, 1, tzinfo=timezone.utc)
                aus.append(z)
            return aus
        s = [_sonne("sunrise" if p["bezug"] == "aufgang" else "sunset", t) for t in tage]
        return [x.astimezone(timezone.utc) + timedelta(minutes=p["versatz"]) for x in s if x is not None]

    anfang = datetime.combine(tag, time(0), tzinfo=BERLIN).astimezone(timezone.utc)
    for beginn, ende in product(PUNKTE, PUNKTE):
        starts, enden = zeiten(beginn), zeiten(ende)
        wann = {"typ": "fenster", "beginn": beginn, "ende": ende}
        for m in [*range(0, 1500, 47), 60, 61, 119, 120, 1319, 1320]:
            jetzt = anfang + timedelta(minutes=m)
            offen = [s for s in starts if s <= jetzt and not any(s < e <= jetzt for e in enden)]
            ist = L.fenster_aktiv(wann, jetzt.astimezone(BERLIN), _sonne)
            if any(min(e for e in enden if e > s) - s > timedelta(days=1, hours=1) for s in offen):
                assert ist in (True, False)      # das Ende fiel aus (kein Aufgang an dem Tag): wie weit es dann läuft, ist nicht festgelegt
            else:
                assert ist is bool(offen), (beginn, ende, jetzt)


def test_fenster_ohne_angabe() -> None:
    jetzt = datetime(2026, 12, 25, tzinfo=timezone.utc)
    assert L.fenster_aktiv(None, jetzt, _sonne) and L.fenster_aktiv({}, jetzt, _sonne) and L.fenster_aktiv({"typ": "immer"}, jetzt, _sonne)


def test_uhrzeit_die_es_nicht_gibt() -> None:
    umstellung = datetime(2026, 3, 29, 1, tzinfo=timezone.utc)
    assert [L._an_dem_tag(time(h, m), date(2026, 3, 29), BERLIN) - umstellung for h, m in ((1, 59), (2, 0), (2, 30), (2, 59), (3, 0), (3, 1))] == [
        timedelta(minutes=m) for m in (-1, 0, 0, 0, 0, 1)]
    assert L._an_dem_tag(time(2, 30), date(2026, 10, 25), BERLIN) == datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc), "die erste von beiden"


def test_reihenfolge_ist_egal() -> None:
    for r in permutations([(1, 2), (4, 5), (7, 9)]):
        s: list = []
        for x in r:
            s = L.spanne_aufnehmen(s, *x, 0)
        assert s == [(1, 2), (4, 5), (7, 9)]
