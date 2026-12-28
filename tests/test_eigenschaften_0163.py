"""0.1.63: Eigenschaften der reinen Funktionen, von hypothesis mit gezielt gesuchten Gegenbeispielen geprüft.

Statt einzelner Beispiele steht hier, was immer gelten muss – oft als zweite, viel einfachere Rechnung.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from fnmatch import fnmatchcase
import json
import math
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import assume, example, given, settings, strategies as st  # noqa: E402

from custom_components.lzs.const import BOOL_DOMAINS  # noqa: E402
from custom_components.lzs.logik import (  # noqa: E402
    attribute_json,
    ausduennen,
    ausnahme_gueltig,
    einheit_gleich,
    fenster_aktiv,
    host_normalisieren,
    im_fenster,
    merkmal_text,
    ohne_spannen,
    profil_id_aus_name,
    profil_pruefen,
    profile_laden,
    puffer_kuerzen,
    spanne_aufnehmen,
    text_bereinigen,
    wartezeit,
    wert_aufteilen,
    ziel_deckt,
    ziel_gueltig,
    ziel_trifft,
)

T0 = datetime(2027, 3, 27, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
viele = settings(max_examples=400, deadline=None)
spannen = st.lists(st.tuples(st.integers(0, 60), st.integers(0, 20)), max_size=12)
text = st.text(max_size=30)


def _sek(liste) -> set[int]:
    """Spannen als Menge von Minuten [a, b)."""
    return {m for a, b in liste for m in range(int((a - T0) / MIN), int((b - T0) / MIN))}


@viele
@given(spannen, st.integers(0, 4))
def test_spannen_sammeln(roh, abstand) -> None:
    liste: list = []
    for a, d in roh:
        liste = spanne_aufnehmen(liste, T0 + a * MIN, T0 + (a + d) * MIN, abstand * MIN)
    assert liste == sorted(liste)
    assert all(x[1] + abstand * MIN < y[0] for x, y in zip(liste, liste[1:]))        # getrennt und mit genug Abstand
    eingabe = [(T0 + a * MIN, T0 + (a + d) * MIN) for a, d in roh]
    assert _sek(eingabe) <= _sek(liste)                                               # nichts geht verloren
    if liste:
        assert liste[0][0] == min(x[0] for x in eingabe) and liste[-1][1] == max(x[1] for x in eingabe)


@viele
@given(spannen, st.integers(0, 60), st.integers(0, 40))
def test_spannen_herausnehmen(roh, von, dauer) -> None:
    weg = sorted((T0 + a * MIN, T0 + (a + d) * MIN) for a, d in roh)
    a, b = T0 + von * MIN, T0 + (von + dauer) * MIN
    rest = ohne_spannen(a, b, weg)
    assert _sek(rest) == _sek([(a, b)]) - _sek(weg)
    assert all(x < y for x, y in rest) and rest == sorted(rest)
    assert all(x[1] <= y[0] for x, y in zip(rest, rest[1:]))


@viele
@given(st.lists(st.booleans(), max_size=200), st.integers(0, 210))
def test_puffer_kuerzen(wichtig, maximum) -> None:
    zeilen = [SimpleNamespace(i=i, w=w) for i, w in enumerate(wichtig)]
    alle = list(zeilen)
    behalten, weg = puffer_kuerzen(list(zeilen), maximum, lambda z: z.w)
    assert len(behalten) == min(len(alle), maximum)
    assert sorted([z.i for z in behalten] + [z.i for z in weg]) == [z.i for z in alle]
    assert [z.i for z in behalten] == sorted(z.i for z in behalten) and [z.i for z in weg] == sorted(z.i for z in weg)
    # einfache Rechnung: erst die ältesten unwichtigen, dann die ältesten wichtigen
    n = max(0, len(alle) - maximum)
    reihe = [z.i for z in alle if not z.w] + [z.i for z in alle if z.w]
    assert sorted(z.i for z in weg) == sorted(reihe[:n])


@viele
@given(st.lists(st.tuples(st.sampled_from("abc"), st.integers(0, 4), st.booleans(), st.one_of(st.none(), st.integers(0, 3))), max_size=40))
def test_ausduennen(roh) -> None:
    zeilen = [SimpleNamespace(e=e, m=m, w=w, attr_hash=h, attr_json=h, i=i) for i, (e, m, w, h) in enumerate(sorted(roh, key=lambda r: r[1]))]
    vorher = {z.i: z.attr_hash for z in zeilen}
    behalten, weg = ausduennen(zeilen, lambda z: z.w, lambda z: (z.e, z.m))
    assert sorted(z.i for z in behalten + weg) == list(range(len(zeilen)))
    assert all(z in behalten for z in zeilen if z.w)
    for k in {(z.e, z.m) for z in zeilen if not z.w}:
        dabei = [z for z in zeilen if not z.w and (z.e, z.m) == k]
        assert [z.i for z in behalten if not z.w and (z.e, z.m) == k] == [dabei[-1].i]     # genau die letzte
        saetze = [vorher[z.i] for z in dabei if vorher[z.i] is not None]
        assert dabei[-1].attr_hash == (saetze[-1] if saetze else None)                     # mit dem jüngsten Attributsatz


muster = st.from_regex(r"\A[a-b*]{1,6}\Z").map(lambda s: "x." + s)
namen = st.from_regex(r"\A[a-b]{1,7}\Z").map(lambda s: "x." + s)


@settings(max_examples=3000, deadline=None)
@given(muster, muster, namen)
def test_ein_muster_deckt_das_andere(weit, eng, name) -> None:
    if ziel_deckt(weit, eng) and ziel_trifft(eng, name):
        assert ziel_trifft(weit, name)


def test_deckt_genau_dann_wenn_jede_einsetzung_passt() -> None:
    """Alle Muster bis Länge 4 über {a, b, *} gegen alle Namen bis Länge 6: „deckt“ stimmt in beide Richtungen."""
    from itertools import product
    m = ["x." + "".join(p) for n in range(1, 4) for p in product("ab*", repeat=n)]
    n_ = ["x." + "".join(p) for n in range(1, 7) for p in product("ab", repeat=n)]
    trifft = {k: frozenset(x for x in n_ if ziel_trifft(k, x)) for k in m}
    for w in m:
        for e in m:
            assert ziel_deckt(w, e) == (trifft[e] <= trifft[w]), (w, e)


@viele
@given(text)
@example("db-server .")           # 0.1.64: Leerzeichen vor dem Punkt am Ende
@example("0\x85. .\n..")
def test_texte(t) -> None:
    b = text_bereinigen(t)
    assert "\x00" not in b and text_bereinigen(b) == b
    b.encode("utf-8")
    assert host_normalisieren(host_normalisieren(t)) == host_normalisieren(t)
    pid = profil_id_aus_name(t, {"profil"})
    assert pid not in {"profil"} and len(pid) <= 40 and pid.replace("_", "a").isalnum() and pid == pid.lower()


@viele
@given(st.text(alphabet=st.characters(blacklist_categories=()), max_size=20))
def test_text_mit_halben_zeichen(t) -> None:
    text_bereinigen(t).encode("utf-8")
    num, tx = wert_aufteilen("sensor", t, BOOL_DOMAINS)
    assert (num is None) != (tx is None)
    if num is not None:
        assert math.isfinite(num) and "_" not in t
    else:
        tx.encode("utf-8")


@viele
@given(st.floats(allow_nan=False, allow_infinity=False))
def test_zahlen_bleiben_genau(x) -> None:
    assert wert_aufteilen("sensor", repr(x), BOOL_DOMAINS) == (x, None)


@pytest.mark.parametrize("t", ["2026_12", "1_000", "10_5", "nan", "inf", "-Infinity", "1e999", "0x10", "", " ", "1,5", "12:30"])
def test_kein_zahlwert(t) -> None:
    assert wert_aufteilen("sensor", t, BOOL_DOMAINS) == (None, t)


jsonartig = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), text, st.binary(max_size=5), st.dates(), st.datetimes(), st.timedeltas()),
    lambda k: st.one_of(st.lists(k, max_size=4), st.dictionaries(st.one_of(text, st.integers(), st.none(), st.booleans()), k, max_size=4),
                        st.sets(st.integers(), max_size=4), st.tuples(k, k)), max_leaves=15)


@viele
@given(st.dictionaries(text, jsonartig, max_size=6))
def test_attribute_als_json(attr) -> None:
    j, h = attribute_json(attr)
    json.loads(j, parse_constant=lambda c: pytest.fail(c))                  # gültiges JSON ohne NaN und Unendlich
    assert "\\u0000" not in j and "\x00" not in j
    j.encode("utf-8")
    umgekehrt = dict(reversed(list(attr.items())))
    assume(len({text_bereinigen(k) for k in attr}) == len(attr))
    assert attribute_json(umgekehrt) == (j, h)                              # die Reihenfolge ist egal


einheiten = st.sampled_from(["W", "kW", "m³", "m3", "ft³/m", "ft3/min", "µg", "μg", "l", "L", "Mbps", "Mbit/s", "VAr", "var", "", None, " W", "℃", "°C", "%", "dBa", "dBA"])


@viele
@given(einheiten, einheiten, einheiten)
def test_einheiten_vergleich(a, b, c) -> None:
    assert einheit_gleich(a, a) and einheit_gleich(a, b) == einheit_gleich(b, a)
    if einheit_gleich(a, b) and einheit_gleich(b, c):
        assert einheit_gleich(a, c)


@viele
@given(st.integers(0, 59), st.integers(-5, 70), st.integers(-3, 65))
def test_stuendliches_fenster(minute, start, laenge) -> None:
    assert im_fenster(minute, start, laenge) == (laenge > 0 and any((start + i) % 60 == minute for i in range(min(laenge, 60))))


@viele
@given(st.integers(1, 400), st.floats(1, 60), st.floats(60, 900))
def test_wartezeit(n, basis, maximum) -> None:
    w = wartezeit(n, basis, maximum)
    assert 0 < w <= maximum and wartezeit(n + 1, basis, maximum) >= w


@viele
@given(text)
def test_muster_pruefung(t) -> None:
    for gueltig in (ziel_gueltig(t), ausnahme_gueltig(t)):
        if gueltig:
            assert t == t.strip() and "\n" not in t and fnmatchcase(t.replace("*", "a"), t)


punkt = st.one_of(
    st.builds(lambda h, m: {"bezug": "uhr", "zeit": f"{h:02d}:{m:02d}"}, st.integers(0, 23), st.integers(0, 59)),
    st.builds(lambda b, v: {"bezug": b, "versatz": v}, st.sampled_from(["aufgang", "untergang"]), st.integers(-720, 720)))
BERLIN = ZoneInfo("Europe/Berlin")


def _sonne(ereignis: str, tag: date) -> datetime:
    """Vereinfachter Sonnenlauf in UTC: Aufgang 3–7 Uhr, Untergang 15–20 Uhr, je Tag etwas verschoben."""
    n = (tag - date(2027, 1, 1)).days
    minuten = 300 - 100 * math.cos(n / 58) if ereignis == "sunrise" else 1050 + 120 * math.cos((n - 180) / 58)
    return datetime(tag.year, tag.month, tag.day, tzinfo=timezone.utc) + timedelta(minutes=round(minuten))


@settings(max_examples=1500, deadline=None)
@given(punkt, punkt, st.sampled_from([date(2027, 3, 27), date(2027, 3, 28), date(2027, 10, 30), date(2027, 10, 31), date(2027, 6, 15), date(2027, 12, 31)]),
       st.integers(0, 2880))
@example({"bezug": "uhr", "zeit": "00:00"}, {"bezug": "uhr", "zeit": "02:01"}, date(2027, 3, 28), 60)
@example({"bezug": "uhr", "zeit": "02:00"}, {"bezug": "uhr", "zeit": "02:01"}, date(2027, 3, 28), 60)
def test_profil_fenster(beginn, ende, tag, minute) -> None:
    """Gegen die einfache Rechnung: alle Beginne und Enden der Umgebung aufschreiben, das Fenster läuft bis zum nächsten Ende."""
    jetzt = datetime(tag.year, tag.month, tag.day, tzinfo=timezone.utc) + minute * MIN

    def zeitpunkt(p, d):
        if p["bezug"] == "uhr":
            h, m = map(int, p["zeit"].split(":"))
            if d == date(2027, 3, 28) and h == 2:       # gibt es an dem Tag nicht: der Augenblick der Umstellung (0.1.64)
                return datetime(2027, 3, 28, 1, tzinfo=timezone.utc)
            return datetime(d.year, d.month, d.day, h, m, tzinfo=BERLIN).astimezone(timezone.utc)
        return _sonne("sunrise" if p["bezug"] == "aufgang" else "sunset", d) + p["versatz"] * MIN
    tage = [tag + timedelta(days=i) for i in range(-5, 7)]
    enden = sorted(zeitpunkt(ende, d) for d in tage)
    soll = False
    for d in tage[1:-1]:
        b = zeitpunkt(beginn, d)
        e = next((x for x in enden if x > b), None)
        if beginn["bezug"] == ende["bezug"] == "uhr" and beginn["zeit"] < ende["zeit"]:
            e = zeitpunkt(ende, d)      # 0.1.65: liegt beides in der Stunde, die es nicht gibt, fällt das Fenster aus
        soll = soll or (e is not None and b <= jetzt < e)
    ist = fenster_aktiv({"typ": "fenster", "beginn": beginn, "ende": ende}, jetzt.astimezone(BERLIN), _sonne)
    assert ist == soll, (jetzt.astimezone(BERLIN), beginn, ende)


beliebig = st.recursive(st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), text), lambda k: st.one_of(st.lists(k, max_size=3), st.dictionaries(text, k, max_size=3)), max_leaves=6)
profil = st.fixed_dictionaries({}, optional={k: st.one_of(beliebig, v) for k, v in {
    "id": st.just("p1"), "name": text, "prio": st.integers(0, 101), "art": st.sampled_from(["sperre", "freigabe"]), "was": st.sampled_from(["entitaet", "attribute", "fehler"]),
    "wann": st.fixed_dictionaries({"typ": st.sampled_from(["immer", "fenster"])}, optional={"beginn": punkt, "ende": punkt}),
    "mindestdauer": st.integers(-1, 4000), "ziele": st.lists(st.one_of(text, st.just("sensor.a")), max_size=3)}.items()})


@settings(max_examples=2000, deadline=None)
@given(st.lists(profil, max_size=4))
def test_gespeicherte_profile_laden_nie_abstuerzen(liste) -> None:
    geladen = profile_laden(liste)
    assert [p.prio for p in geladen] == sorted({p.prio for p in geladen})
    for p in geladen:
        fenster_aktiv(p.wann, datetime(2027, 3, 28, 12, tzinfo=BERLIN), _sonne)
        p.trifft("sensor.a")


@viele
@given(st.one_of(beliebig, einheiten))
def test_merkmal_text(v) -> None:
    m = merkmal_text(v)
    assert m is None or (isinstance(m, str) and "\x00" not in m)
