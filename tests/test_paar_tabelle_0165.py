"""Eine Entität in eine andere übernehmen: die Rechnung am Übergang gegen eine zweite, einfachere (seit 0.1.65).

staende_rechnen entscheidet, welchen Stand die Quelle an den HA-Zeilen des Ziels gehabt hätte. Daran hängt die ganze Summe.
Hier geht dieselbe Frage Stunde für Stunde von Hand durch, ohne aufgelaufene Summen und ohne Suche mit bisect.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import random

import pytest

from custom_components.lzs.ausgeben_logik import delta
from custom_components.lzs.paar_logik import (
    GLEICHZEITIG,
    KEIN_WERT,
    SPIELRAUM,
    UEBERGANG_FORTLAUFEND,
    UEBERGANG_NEU,
    UEBERGANG_PRUEFEN,
    UNKLAR,
    Frei,
    Naht,
    Verbrauch,
    archiv_planen,
    freie_zeiten,
    ist_paar,
    naehte_import,
    naht_text,
    paar_angaben,
    staende_rechnen,
    was_gilt,
    zuschneiden,
)

T0 = datetime(2026, 12, 1, tzinfo=UTC)
H = timedelta(hours=1)
FUENF = timedelta(minutes=5)


# ------------------------------------------------------------------ Angaben und Texte

@pytest.mark.parametrize(("filter_", "auswahl", "ausschluss"), [
    ("regeln", ["sensor.x"], []), ("regeln", [], ["sensor.x"]), ("alle", [], []), ("nur_auswahl", ["sensor.a"], ["sensor.b"]),
])
def test_neben_quelle_entitaet_gibt_es_keine_auswahl(filter_: str, auswahl: list, ausschluss: list) -> None:
    with pytest.raises(ValueError, match="genau eine Entität – filter, auswahl und ausschluss weglassen"):
        paar_angaben({"quelle_entitaet": "sensor.a"}, filter_, auswahl, ausschluss)


@pytest.mark.parametrize(("angaben", "soll"), [
    ({}, False), ({"quelle_entitaet": None, "ziel_entitaet": "sensor.b"}, False),
    ({"quelle_entitaet": "", "ziel_entitaet": "sensor.b"}, False), ({"quelle_entitaet": "sensor.a"}, False),
    ({"quelle_entitaet": "sensor.a", "ziel_entitaet": "sensor.a"}, False),
    ({"quelle_entitaet": "sensor.a", "ziel_entitaet": "sensor.b"}, True),
])
def test_ist_paar(angaben: dict, soll: bool) -> None:
    assert ist_paar(angaben) is soll


@pytest.mark.parametrize("einheit", ["kWh", None])
@pytest.mark.parametrize("quelle_zuerst", [True, False])
def test_text_nennt_beide_staende_in_zeitlicher_folge(einheit: str | None, quelle_zuerst: bool) -> None:
    frueh, spaet = T0 + H, T0 + 3 * H
    q, z = (frueh, spaet) if quelle_zuerst else (spaet, frueh)
    n = Naht(UNKLAR, 5.0, q, 1000.5, z, 7.25)
    text = naht_text(n, "sensor.alt", "sensor.neu", einheit, lambda t: f"um {t:%H:%M}", " (Zusatz)")
    e = " kWh" if einheit else ""
    alt = f"sensor.alt steht um {q:%H:%M} auf 1000.5{e}"
    neu = f"sensor.neu um {z:%H:%M} auf 7.25{e}"
    assert text.startswith("Übergang unklar: " + (f"{alt}, {neu}. " if quelle_zuerst else f"{neu}, {alt}. "))
    assert text.endswith(f"Ein anderer Zähler: uebergang {UEBERGANG_NEU} (Zusatz)") and "None" not in text
    beide = naht_text(Naht(UNKLAR, 0.0, q, 1000.5, q, 7.25, True), "sensor.alt", "sensor.neu", einheit, lambda t: f"um {t:%H:%M}")
    assert beide.startswith(f"Übergang unklar: {alt}, sensor.neu zur selben Zeit auf 7.25{e}. ") and "None" not in beide


# ------------------------------------------------------------------ zweite Rechnung

def _zuwachs_quelle(reihe: dict, von: datetime, bis: datetime, steigend: bool, genau: dict) -> float:
    """Was die Quelle von der Stunde von bis zur Stunde bis verbraucht hat, Schritt für Schritt."""
    summe, hier = 0.0, von
    while hier < bis:
        weiter = min(t for t in reihe if t > hier)
        g = genau.get(weiter)
        if g and weiter == hier + H and abs(g[0] - reihe[hier]) < 1e-6 and abs(g[1] - reihe[weiter]) < 1e-6:
            summe += g[2]
        else:
            summe += delta(reihe[hier], reihe[weiter], steigend)
        hier = weiter
    return summe


def _hoechstens(reihe: dict, steigend: bool, dauer: timedelta) -> float:
    """Größter Zuwachs in irgendeinem Fenster dieser Länge: alle Paare durchprobiert."""
    zeiten = sorted(reihe)
    if len(zeiten) < 2:
        return 0.0
    dauer = max(dauer, H)

    def betrag(i: int, j: int) -> float:
        return sum(abs(delta(reihe[zeiten[k]], reihe[zeiten[k + 1]], steigend)) for k in range(i, j))

    spanne = zeiten[-1] - zeiten[0]
    if spanne <= dauer:
        return SPIELRAUM * betrag(0, len(zeiten) - 1) * (dauer / max(spanne, H))
    return SPIELRAUM * max(betrag(i, j) for i in range(len(zeiten)) for j in range(i, len(zeiten))
                           if zeiten[j] - zeiten[i] <= dauer)


def _zweite(reihe: dict, lebt_bis: datetime | None, schreiben: list, anker: list, steigend: bool, uebergang: str,
            genau: dict, kurz: datetime | None) -> tuple[dict, dict, list[Naht]]:
    an, ab, naehte = {}, {}, []
    if not reihe or not schreiben:
        return an, ab, naehte

    def ende(t: datetime) -> datetime:
        return t + FUENF if t == kurz else t + H

    def luft(a: float, b: float, dauer: timedelta) -> float:
        return max(_hoechstens(reihe, steigend, dauer), min(1.0, max(abs(a), abs(b)) / 100))

    neben = [(abs(reihe[t] - w), i, t, w) for i, (t, w, _s) in enumerate(anker)
             if t in reihe and (lebt_bis is None or t < lebt_bis)]
    if neben:
        abstand, _i, t, w = min(neben)
        art = uebergang
        if uebergang == UEBERGANG_PRUEFEN:
            art = GLEICHZEITIG if abstand <= luft(reihe[t], w, H) else UNKLAR
        naehte.append(Naht(art, 0.0, ende(t), reihe[t], ende(t), w, True))
    for i, (t, w, s) in enumerate(anker):
        davor = [p for p in schreiben if p < t and (i == 0 or p > anker[i - 1][0])]
        danach = [n for n in schreiben if n > t and (i == len(anker) - 1 or n < anker[i + 1][0])]
        if davor:
            p = max(davor)
            letzte = max(x for x in reihe if x <= t)
            weg = _zuwachs_quelle(reihe, p, letzte, steigend, genau)
            if not (letzte == t and lebt_bis is not None and t < lebt_bis):
                sprung = delta(reihe[letzte], w, steigend)
                art = uebergang
                if uebergang == UEBERGANG_PRUEFEN:
                    art = UEBERGANG_FORTLAUFEND if abs(sprung) <= luft(reihe[letzte], w, t - letzte) else UNKLAR
                if uebergang == UEBERGANG_NEU:
                    weg += s if i == 0 and 0 <= s <= _hoechstens(reihe, steigend, 24 * H) else 0.0
                else:
                    weg += sprung
                naehte.append(Naht(art, 0.0 if uebergang == UEBERGANG_NEU else sprung, min(ende(letzte), ende(t)), reihe[letzte],
                                   ende(t), w))
            an[t] = reihe[p] + weg
        if danach:
            n = min(danach)
            erste = min(x for x in reihe if x >= t)
            weg = _zuwachs_quelle(reihe, erste, n, steigend, genau)
            if erste != t:
                sprung = delta(w, reihe[erste], steigend)
                art = uebergang
                if uebergang == UEBERGANG_PRUEFEN:
                    art = UEBERGANG_FORTLAUFEND if abs(sprung) <= luft(w, reihe[erste], erste - t) else UNKLAR
                if uebergang != UEBERGANG_NEU:
                    weg += sprung
                naehte.append(Naht(art, 0.0 if uebergang == UEBERGANG_NEU else sprung, ende(erste), reihe[erste], ende(t), w))
            ab[t] = reihe[n] - weg
    return an, ab, naehte


def _vergleichen(reihe: dict, lebt_bis: datetime | None, schreiben: list, anker: list, steigend: bool, uebergang: str,
                 genau: dict | None, kurz: datetime | None) -> None:
    ist = staende_rechnen(reihe, lebt_bis, schreiben, anker, steigend=steigend, uebergang=uebergang, delta=delta, zuwachs=genau,
                          kurz=kurz)
    an, ab, naehte = _zweite(reihe, lebt_bis, schreiben, anker, steigend, uebergang, genau or {}, kurz)
    assert ist.an == pytest.approx(an) and ist.ab == pytest.approx(ab)
    assert [(n.art, n.quelle_zeit, n.quelle_stand, n.ziel_zeit, n.ziel_stand, n.zugleich) for n in ist.naehte] == [
        (n.art, n.quelle_zeit, n.quelle_stand, n.ziel_zeit, n.ziel_stand, n.zugleich) for n in naehte]
    assert [n.zuwachs for n in ist.naehte] == pytest.approx([n.zuwachs for n in naehte])
    assert ist.unklar == next((n for n in ist.naehte if n.art == UNKLAR), None)


def _fall(rng: random.Random) -> tuple:
    """Zwei Zähler, mal derselbe, mal zwei verschiedene; mit Pausen, Zurücksetzen und Stunden, in denen beide liefen."""
    steigend = rng.random() < 0.75
    stunden = rng.randint(1, 30)
    stand, reihe, genau = rng.choice([0.0, 3.0, 480.0, 25000.0]), {}, {}
    tempo = rng.choice([0.2, 1.5, 40.0])
    dicht = rng.choice([1.0, 0.8, 0.3])
    letzte = None
    for h in range(stunden):
        neu = stand + (rng.random() * tempo if steigend or rng.random() < 0.6 else -rng.random() * tempo)
        dazu = neu - stand
        if steigend and rng.random() < 0.06:
            neu = rng.random() * tempo * 0.5     # auf 0 gesetzt und weitergelaufen
            dazu = neu + rng.random()            # davor kam noch etwas: weiß nur, wer die Rohdaten kennt
        t = T0 + h * H
        if rng.random() < dicht:
            reihe[t] = round(neu, 3)
            if letzte is not None and rng.random() < 0.5:
                genau[t] = (reihe[letzte], reihe[t], dazu)
                if rng.random() < 0.2:           # passt nicht zu den Ständen (z. B. alter Wert kam später an): gilt nicht
                    genau[t] = rng.choice([(reihe[letzte] + 1, reihe[t], 99.0), (reihe[letzte], reihe[t] - 1, 99.0)])
            letzte = t
        stand = neu
    if not reihe:
        reihe[T0] = stand
    selber = rng.random() < 0.5
    zeiten = sorted(rng.sample(range(-3, stunden + 6), rng.randint(0, 6)))
    anker, summe = [], rng.choice([0.0, 0.4, 700.0, -5.0])
    for h in zeiten:
        t = T0 + h * H
        bekannt = [x for x in reihe if x <= t]
        w = (reihe[max(bekannt)] if bekannt else min(reihe.values())) + rng.random() * tempo if selber else rng.random() * 90
        summe += rng.random() * tempo
        anker.append((t, round(w, 3), round(summe, 3)))
    kurz = None
    if anker and rng.random() < 0.3:             # das Ziel ist eben erst eingerichtet: Seine letzte Zeile ist fünf Minuten lang
        t = anker[-1][0] + rng.choice([0, 7, 55]) * timedelta(minutes=1)
        anker[-1] = (t, *anker[-1][1:])
        kurz = t
    frei = [t for t in reihe if t not in {a[0] for a in anker}]
    schreiben = [t for t in frei if rng.random() < rng.choice([0.3, 1.0])]
    lebt_bis = rng.choice([None, max(reihe), max(reihe), rng.choice(sorted(reihe)), max(reihe) + H])
    return reihe, lebt_bis, schreiben, anker, steigend, rng.choice([UEBERGANG_PRUEFEN, UEBERGANG_FORTLAUFEND, UEBERGANG_NEU]), \
        rng.choice([None, genau]), kurz


@pytest.mark.parametrize("saat", range(60))
def test_staende_gegen_zweite_rechnung(saat: int) -> None:
    rng = random.Random(saat)
    for _ in range(40):
        _vergleichen(*_fall(rng))


# ------------------------------------------------------------------ einzelne Fälle, von Hand gerechnet

def _h(*stunden: float) -> list:
    return [T0 + h * H for h in stunden]


def _rechnen(reihe: dict, schreiben: list, anker: list, uebergang: str = UEBERGANG_FORTLAUFEND, lebt_bis: float | None = None,
             **mehr):
    return staende_rechnen({T0 + h * H: w for h, w in reihe.items()}, None if lebt_bis is None else T0 + lebt_bis * H,
                           _h(*schreiben), [(T0 + h * H, w, s) for h, w, s in anker], steigend=True, uebergang=uebergang,
                           delta=delta, **mehr)


@pytest.mark.parametrize(("reihe", "schreiben"), [({}, [1.0]), ({1: 5.0}, []), ({}, [])])
def test_ohne_quelle_oder_ohne_stunden_nichts_zu_rechnen(reihe: dict, schreiben: list) -> None:
    s = _rechnen(reihe, schreiben, [(3, 7.0, 1.0)])
    assert (s.an, s.ab, s.naehte, s.unklar) == ({}, {}, [], None)


def test_genauer_zuwachs_nur_bei_passenden_staenden() -> None:
    """Der Zähler sprang mitten in Stunde 2 auf 0: Die Stände allein zeigen 0,5, die Rohdaten 3,5."""
    reihe = {0: 100.0, 1: 101.0, 2: 0.5, 4: 2.5, 5: 3.0}
    t = [T0 + h * H for h in range(6)]
    genau = {t[2]: (101.0, 0.5, 3.5)}
    assert _rechnen(reihe, [1], [(5, 3.0, 9.0)], lebt_bis=9, zuwachs=genau).an[t[5]] == pytest.approx(101 + 3.5 + 2 + 0.5)
    ohne = pytest.approx(101 + 0.5 + 2 + 0.5)
    assert _rechnen(reihe, [1], [(5, 3.0, 9.0)], lebt_bis=9).an[t[5]] == ohne
    for g in ((100.0, 0.5, 3.5), (101.0, 0.7, 3.5)):        # gehört zu anderen Ständen: gilt nicht
        assert _rechnen(reihe, [1], [(5, 3.0, 9.0)], lebt_bis=9, zuwachs={t[2]: g}).an[t[5]] == ohne
    # Zwischen Stunde 2 und 4 fehlt eine: Der Zuwachs einer Stunde reicht nicht über beide
    assert _rechnen(reihe, [1], [(5, 3.0, 9.0)], lebt_bis=9, zuwachs={t[4]: (0.5, 2.5, 50.0)}).an[t[5]] == ohne


@pytest.mark.parametrize(("summe", "ankunft"), [(0.0, 0.0), (0.7, 0.7), (48.0, 48.0), (48.1, 0.0), (-0.1, 0.0)])
def test_neuer_zaehler_erste_zeile_von_ha(summe: float, ankunft: float) -> None:
    """Die Quelle verbraucht 1 je Stunde, also höchstens 24 am Tag, mit Spielraum 48. Nur eine glaubhafte erste Summe gehört in
    HAs erste Stunde; eine größere stammt von früher."""
    reihe = {h: 1000.0 + h for h in range(40)}
    s = _rechnen(reihe, range(40), [(45, 3.0, summe)], UEBERGANG_NEU)
    assert s.an[T0 + 45 * H] == pytest.approx(1039 + ankunft) and s.naehte[0].zuwachs == 0.0
    assert s.naehte[0].art == UEBERGANG_NEU and not s.ab


def test_neuer_zaehler_nur_die_erste_zeile_traegt_ihren_anfang() -> None:
    """Zwischen zwei Zeilen des Ziels geschrieben: Die zweite ist nicht HAs erste, ihre Summe sagt nichts über ihre Stunde."""
    reihe = {h: 1000.0 + h for h in range(10)}
    s = _rechnen(reihe, [3, 4], [(1.5, 2.0, 0.2), (12, 3.0, 0.9)], UEBERGANG_NEU)
    assert s.an == {T0 + 12 * H: pytest.approx(1009.0)}
    # ... und danach geht es von der ersten Zeile ohne Sprung weiter (kein Anfang, der noch dazukäme)
    assert s.ab == {T0 + 1.5 * H: pytest.approx(1002.0)}
    assert [(n.art, n.zuwachs) for n in s.naehte] == [(UEBERGANG_NEU, 0.0)] * 2


def test_naht_nennt_zuwachs_nur_beim_selben_zaehler() -> None:
    reihe = {0: 50.0, 1: 51.0}
    assert [n.zuwachs for n in _rechnen(reihe, [0, 1], [(3, 53.5, 1.0)]).naehte] == [2.5]
    assert [n.zuwachs for n in _rechnen(reihe, [0, 1], [(3, 53.5, 1.0)], UEBERGANG_NEU).naehte] == [0.0]
    assert [n.zuwachs for n in _rechnen(reihe, [0, 1], [(-2, 48.0, 1.0)]).naehte] == [2.0]
    vor = _rechnen(reihe, [0, 1], [(-2, 48.0, 1.0)])
    assert vor.ab == {T0 - 2 * H: pytest.approx(48.0)} and vor.an == {}
    assert (vor.naehte[0].quelle_zeit, vor.naehte[0].ziel_zeit) == (T0 + H, T0 - H)


def test_zugleich_zaehlt_die_stunde_die_am_besten_passt() -> None:
    reihe = {h: 100.0 + h for h in range(6)}
    s = _rechnen(reihe, [0], [(2, 90.0, 1.0), (3, 104.0, 1.0), (4, 150.0, 1.0)], UEBERGANG_PRUEFEN, lebt_bis=5)
    assert [(n.art, n.quelle_stand, n.ziel_stand, n.quelle_zeit, n.zugleich) for n in s.naehte] == [
        (GLEICHZEITIG, 103.0, 104.0, T0 + 4 * H, True)]
    # In der letzten Stunde der Quelle steht nicht fest, ob sie noch lief: Das zählt nicht als nebeneinander
    s = _rechnen(reihe, [0], [(5, 105.0, 1.0)], UEBERGANG_PRUEFEN, lebt_bis=5)
    assert [(n.art, n.zugleich) for n in s.naehte] == [(UEBERGANG_FORTLAUFEND, False)]
    # Ist unbekannt, wie lange die Quelle lebte (None), zählt es dagegen
    s = _rechnen(reihe, [0], [(5, 105.0, 1.0)], UEBERGANG_PRUEFEN)
    assert [(n.art, n.zugleich) for n in s.naehte] == [(GLEICHZEITIG, True), (UEBERGANG_FORTLAUFEND, False)]


@pytest.mark.parametrize(("stand", "art"), [(105.5, GLEICHZEITIG), (102.0, GLEICHZEITIG), (106.1, UNKLAR), (99.9, UNKLAR)])
def test_zugleich_mit_spielraum(stand: float, art: str) -> None:
    """Je Stunde kommt 1 dazu, mit Spielraum 2: So weit dürfen zwei Anzeigen desselben Zählers auseinanderliegen."""
    s = _rechnen({h: 100.0 + h for h in range(6)}, [0], [(4, stand, 1.0)], UEBERGANG_PRUEFEN, lebt_bis=5)
    assert [n.art for n in s.naehte] == [art]


def test_zugleich_bei_stillstand_nur_rundung() -> None:
    """Der Zähler steht still: Dann darf nur die Rundung auf ganze Einheiten trennen (höchstens 1, bei kleinen Ständen 1 %)."""
    for grund, stand, art in ((500.0, 501.0, GLEICHZEITIG), (500.0, 501.1, UNKLAR), (20.0, 20.2, GLEICHZEITIG),
                              (20.0, 20.3, UNKLAR)):
        s = _rechnen(dict.fromkeys(range(6), grund), [0], [(4, stand, 1.0)], UEBERGANG_PRUEFEN, lebt_bis=5)
        assert [n.art for n in s.naehte] == [art], (grund, stand)


def test_nur_stunden_bis_zur_naechsten_zeile() -> None:
    """Zwischen zwei Zeilen des Ziels zählt jeweils nur, was dazwischen geschrieben wird."""
    reihe = {h: 10.0 * h for h in range(12)}
    s = _rechnen(reihe, [1, 8], [(3, 35.0, 1.0), (5, 55.0, 2.0)], lebt_bis=20)
    # an 3 kommt es von Stunde 1, an 5 von nichts (dazwischen wird nichts geschrieben); weiter geht es nur von 5 zu 8
    assert s.an == {T0 + 3 * H: pytest.approx(30.0)} and s.ab == {T0 + 5 * H: pytest.approx(50.0)}


# ------------------------------------------------------------------ Import: Was galt beim Ziel, wenn die alten Zeilen schon fehlen?

M = timedelta(minutes=1)


def _wahrheit(rng: random.Random, n: int) -> tuple[list, list, list]:
    """Verlauf eines Ziels: Ereignisse (Minute, Art, Zahl), Pausen von lzs und je Minute, wessen Wert galt."""
    ereignisse, pausen, t = [], [], rng.randint(0, 90)
    while t < n:
        was = rng.choice(["eigen", "eigen", "eigen", "kopie", "ausfall", "ausfall_kopie", "pause"])
        if was == "pause":
            ende = min(n - 1, t + rng.randint(3, 260))
            pausen.append((t, ende))
            t = ende + rng.randint(1, 40)
            continue
        ereignisse.append((t, was, float(t)))
        t += rng.choice([rng.randint(1, 30), rng.randint(30, 700)])
    stand, galt, je = None, [], {t: (w, z) for t, w, z in ereignisse}
    for m in range(n):
        if m in je:
            stand = None if je[m][0].startswith("ausfall") else je[m][0]
        galt.append(None if any(a <= m < b for a, b in pausen) else stand)
    return ereignisse, pausen, galt


@pytest.mark.parametrize("saat", range(300))
def test_was_gilt_ohne_die_alten_zeilen(saat: int) -> None:
    """Rohdaten vor ab sind gelöscht: Dann weiß lzs nur noch je voller Stunde, dass ein älterer Wert weiter gilt. Daraus muss
    dasselbe herauskommen wie aus dem ganzen Verlauf – sonst schriebe der Import über eigene Werte."""
    rng = random.Random(saat)
    n = 1800
    ereignisse, pausen, galt = _wahrheit(rng, n)
    ab, bis = 60 * rng.randint(0, 12), 60 * rng.randint(13, 30)
    unterwegs = {t for t, was, _z in ereignisse if was == "eigen" and t >= ab and rng.random() < 0.1}
    zeilen = [(T0 + t * M, None if was.startswith("ausfall") else z, None, "ausfall" if was.startswith("ausfall") else "wert")
              for t, was, z in ereignisse if ab <= t < bis and t not in unterwegs]
    # Pausen: eine Zeile an ihrem Beginn (oder am Anfang des Zeitraums, wenn sie da schon lief)
    zeilen += [(T0 + max(a, ab) * M, None, None, "keine_daten") for a, b in pausen if b > ab and a < bis]
    zeilen.sort(key=lambda x: x[0])
    von_quelle = {T0 + t * M for t, was, _z in ereignisse if "kopie" in was}
    # ganze Stunden, in denen nichts geschah und ein Wert weiter galt
    gehalten = [(T0 + h * M, 7.0, None) for h in range(ab, bis, 60)
                if galt[h] and len(set(galt[h:h + 60])) == 1 and not any(h <= t < h + 60 for t, *_x in ereignisse)]
    b = was_gilt(zeilen, lambda t, *_w: t in von_quelle, [(T0 + a * M, T0 + e * M) for a, e in pausen if e > ab],
                 [T0 + t * M for t in unterwegs if t < bis], gehalten, T0 + bis * M)

    def in_(liste: list, m: int) -> bool:
        return any(g.von <= T0 + m * M < g.bis for g in liste)

    bekannt = [m for m in (*(t for t, *_x in ereignisse), *(e for p in pausen for e in p)) if m >= ab]
    erstes = min(bekannt, default=bis)
    frueher_kopie = galt[ab] == "kopie"
    for m in range(ab, bis):
        eigen, kopie = in_(b.eigene, m), in_(b.kopien, m)
        assert not (eigen and kopie), m
        if m >= erstes:
            alt = max((t for t, *_x in ereignisse if t <= m), default=-1) < ab     # der Wert selbst stammt von vor ab
            if alt:
                # Nach einer Pause gilt ein Wert von vor ab wieder: Den kennen nur die vollen Stunden
                assert not kopie and (eigen <= (galt[m] is not None)), m
            else:
                assert (eigen, kopie) == (galt[m] == "eigen", galt[m] == "kopie"), (m, galt[m])
        elif galt[m] is None:
            assert not eigen and not kopie, m
        elif m // 60 < erstes // 60:
            assert eigen, (m, frueher_kopie)            # in ganzen Stunden bekannt; im Zweifel gilt es als eigen
    # Ausfall-Meldungen des Ziels: nur die eigenen, der Reihe nach
    assert b.ausfaelle == sorted(T0 + t * M for t, was, _z in ereignisse if was == "ausfall" and ab <= t < bis)


def test_was_gilt_offenes_ende_und_pausen_danach() -> None:
    """Ohne bis bleibt der letzte Abschnitt offen (steht nicht in der Liste); eine Pause, die erst nach bis endet, weckt nichts."""
    zeilen = [(T0, 1.0, None, "wert"), (T0 + 2 * H, None, None, "keine_daten")]
    pause = [(T0 + 2 * H, T0 + 6 * H)]
    assert [(g.von, g.bis) for g in was_gilt(zeilen, lambda *_a: False, pause).eigene] == [(T0, T0 + 2 * H)]
    mit = was_gilt(zeilen, lambda *_a: False, pause, bis=T0 + 8 * H)
    assert [(g.von, g.bis, g.wert, g.zeile) for g in mit.eigene] == [
        (T0, T0 + 2 * H, (1.0, None), True), (T0 + 6 * H, T0 + 8 * H, (1.0, None), False)]
    kurz = was_gilt(zeilen, lambda *_a: False, pause, bis=T0 + 5 * H)
    assert [(g.von, g.bis) for g in kurz.eigene] == [(T0, T0 + 2 * H)] and kurz.pausen == pause


def test_was_gilt_ausfall_der_quelle_ist_keiner_des_ziels() -> None:
    """Die Quelle hatte zur selben Zeit einen Ausfall, der schon übernommen ist: Er teilt keinen Abschnitt."""
    zeilen = [(T0 + 2 * H, None, None, "ausfall"), (T0 + H, None, None, "ausfall"), (T0 + 3 * H, None, None, "keine_daten")]
    b = was_gilt(zeilen, lambda t, *_w: t == T0 + H, bis=T0 + 5 * H)
    assert b.ausfaelle == [T0 + 2 * H] and b.eigene == [] == b.kopien
    assert b.gemerkt == [(T0 + H, None), (T0 + 2 * H, None)]
    assert freie_zeiten(b, T0, T0 + 5 * H) == [Frei(T0, T0 + 2 * H, None), Frei(T0 + 2 * H, T0 + 5 * H, KEIN_WERT)]


@pytest.mark.parametrize("danach", [None, KEIN_WERT, (7.0, None), (None, "Ein")])
@pytest.mark.parametrize("wieder", [None, (T0 + 9 * H, 7.0, None), (T0 + 9 * H, None, "Ein")])
@pytest.mark.parametrize("anfang", [True, False])
def test_freie_zeit_ueberlebt_das_speichern(danach: tuple | None, wieder: tuple | None, anfang: bool) -> None:
    """Der Plan liegt zwischen Schätzen und Schreiben als JSON auf der Platte."""
    f = Frei(T0, T0 + 3 * H, danach, anfang, wieder)
    assert Frei.aus_liste(json.loads(json.dumps(f.als_liste()))) == f


def test_was_gilt_zur_selben_zeit() -> None:
    """Übernommener und eigener Wert zum selben Zeitpunkt: Der eigene gilt, ein leerer Abschnitt entsteht nicht. Ausfälle stehen der
    Reihe nach da, auch wenn sie anders hereinkommen."""
    t = T0 + H
    kopie = iter([True, False])
    b = was_gilt([(t, 1.0, None, "wert"), (t, 2.0, None, "wert")], lambda *_a: next(kopie), bis=T0 + 3 * H)
    assert b.kopien == [] and [(g.von, g.bis) for g in b.eigene] == [(t, T0 + 3 * H)]
    b = was_gilt([(T0 + 3 * H, None, None, "ausfall"), (T0 + H, None, None, "ausfall")], lambda *_a: False, bis=T0 + 5 * H)
    assert b.ausfaelle == [T0 + H, T0 + 3 * H]


def test_eigener_wert_noch_unterwegs_und_dann_eine_pause() -> None:
    """Der letzte eigene Wert ist noch nicht am db-server (Zahl unbekannt), und der Zeitraum endet, während lzs nicht lief: Was nach der
    Pause gilt, steht dann nicht fest. Es wird nichts geraten."""
    b = was_gilt([(T0 + 2 * H, None, None, "keine_daten")], lambda *_a: False, [(T0 + 2 * H, T0 + 6 * H)], [T0 + H], bis=T0 + 4 * H)
    assert freie_zeiten(b, T0, T0 + 4 * H) == [Frei(T0, T0 + H, None), Frei(T0 + 2 * H, T0 + 4 * H, KEIN_WERT)]


# ------------------------------------------------------------------ Import: Zeilen zuschneiden

def _z(minute: float, zahl: float | None) -> tuple:
    return (T0 + minute * M, zahl, None, None, None)


SEK = timedelta(seconds=1)
LEER = (None, None, None, None)


@pytest.mark.parametrize(("frei", "werte", "letzter", "soll"), [
    # bis zum eigenen Wert zählt auch die letzte Sekunde; nur vor einer Lücke am Ende ist sie für diese da
    (Frei(T0, T0 + 60 * M, None), [_z(59.99, 5.0)], None, [_z(59.99, 5.0)]),
    (Frei(T0, T0 + 60 * M, KEIN_WERT), [_z(30, 4.0), _z(59.99, 5.0)], None, [_z(30, 4.0), (T0 + 60 * M - SEK, *LEER)]),
    # am Anfang steht schon ein übernommener Wert: kein zweiter
    (Frei(T0 + 10.5 * M, T0 + 60 * M, None, anfang=False), [_z(20, 5.0)], (3.0, None), [_z(20, 5.0)]),
    (Frei(T0 + 10.5 * M, T0 + 60 * M, None), [_z(20, 5.0)], (3.0, None), [_z(11, 3.0), _z(20, 5.0)]),
    # die freie Zeit endet vor der nächsten vollen Minute: kein Anfangswert, er stünde im eigenen
    (Frei(T0 + 10.2 * M, T0 + 10.9 * M, None), [], (3.0, None), []),
    (Frei(T0 + 10.2 * M, T0 + 11 * M, None), [], (3.0, None), []),
    # die Quelle meldet sich selbst noch vor der vollen Minute, oder genau zu ihr: ihr Wert genügt
    (Frei(T0 + 10.2 * M, T0 + 60 * M, None), [_z(10.5, 5.0)], (3.0, None), [_z(10.5, 5.0)]),
    (Frei(T0 + 10.2 * M, T0 + 60 * M, None), [_z(11, 5.0)], (3.0, None), [_z(11, 5.0)]),
])
def test_zuschneiden(frei: Frei, werte: list, letzter: tuple | None, soll: list) -> None:
    assert zuschneiden(werte, letzter, [frei], T0, T0 + 100 * M)[0] == soll


def test_zuschneiden_in_fenstern_jede_zeile_einmal() -> None:
    """Gelesen wird in Fenstern. Anfang, Lücke am Ende und der eigene Wert danach gehören je in genau eines davon."""
    frei = [Frei(T0 + 10.5 * M, T0 + 70 * M, KEIN_WERT, True, (T0 + 90 * M, 7.0, None)), Frei(T0 + 120 * M, T0 + 150 * M, (8.0, None))]
    werte = [_z(m, float(m)) for m in (5, 25, 40, 130)]

    def fenster(breite: int) -> tuple[list, int]:
        alle, weg, letzter = [], 0, None
        for a in range(0, 200, breite):
            teil = [w for w in werte if T0 + a * M <= w[0] < T0 + (a + breite) * M]
            x, y = zuschneiden(teil, letzter, frei, T0 + a * M, T0 + (a + breite) * M)
            alle, weg = alle + x, weg + y
            letzter = teil[-1][1:3] if teil else letzter
        return alle, weg

    ganz = fenster(200)
    assert ganz == ([_z(11, 5.0), _z(25, 25.0), _z(40, 40.0), (T0 + 70 * M - SEK, *LEER), _z(90, 7.0), _z(120, 40.0), _z(130, 130.0), _z(150, 8.0)], 1)
    for breite in (100, 50, 40, 25, 20, 10):
        assert fenster(breite) == ganz, breite


# ------------------------------------------------------------------ Import ins Archiv und Übergänge

def _archiv(ziel: str, quelle: str, bis: int, grenze: int, weiter: bool = False):
    """Ziel: E eigener Wert, - nichts; Quelle: Q Wert."""
    return archiv_planen({T0 + i * H: (500.0 + i, None, "wert") for i, c in enumerate(ziel) if c == "E"},
                         {T0 + i * H: (float(i), None) for i, c in enumerate(quelle) if c == "Q"}, T0, T0 + bis * H, T0 + grenze * H, weiter)


def test_archiv_luecke_an_stelle_der_letzten_stunde() -> None:
    """Nimmt das Archiv die Stunde nach dem Ende nicht mehr an, steht die Lücke in der letzten – und deren Wert dann nicht."""
    p = _archiv("----------", "QQQQQ-----", 5, 5)
    assert p.stunden == _h(0, 1, 2, 3) and p.marken == _h(4)


def test_archiv_ausfall_der_quelle_auch_wenn_es_danach_weitergeht() -> None:
    p = _archiv("----------", "QQ--Q-----", 5, 5, weiter=True)
    assert p.stunden == _h(0, 1, 4) and p.marken == _h(2)


def test_archiv_eigener_wert_genau_am_ende_zaehlt_nicht_dazu() -> None:
    p = _archiv("---E-EEEE-", "Q---------", 5, 9)
    assert p.eigene == [(T0 + 3 * H, 503.0)] and p.stunden == _h(0) and p.marken == _h(1)


def test_uebergang_beim_import_nennt_quelle_und_ziel_richtig_herum() -> None:
    v = Verbrauch([(T0, 100.0), (T0 + 5 * H, 110.0)], True, delta)
    n = naehte_import([(T0 + 2 * H, 104.0), (T0 + 3 * H, 106.0)], [(T0 + H, 101.0), (T0 + 4 * H, 107.0)], v, steigend=True,
                      uebergang=UEBERGANG_PRUEFEN, delta=delta)
    assert [(x.quelle_zeit, x.quelle_stand, x.ziel_zeit, x.ziel_stand, x.zuwachs) for x in n] == [
        (T0 + 2 * H, 104.0, T0 + H, 101.0, 3.0), (T0 + 3 * H, 106.0, T0 + 4 * H, 107.0, 1.0)]
