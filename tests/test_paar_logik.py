"""Eine einzelne Entität im- oder exportieren, auch unter anderem Namen (0.1.62): Rechenregeln ohne HA.

Die Zufallstests rechnen gegen ein einfaches Modell: Was hätte dagestanden, wäre es von Anfang an ein Zähler gewesen?
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

import pytest

from custom_components.lzs.ausgeben_logik import (
    ABWEICHUNG_SCHREIBEN,
    MODUS_FEHLENDE,
    MODUS_UEBERSCHREIBEN,
    Stunde,
    Vorhanden,
    delta,
    plan_summe,
)
from custom_components.lzs.paar_logik import (
    GLEICHZEITIG,
    KEIN_WERT,
    SPIELRAUM,
    STUETZSTELLEN,
    UEBERGANG_FORTLAUFEND,
    UEBERGANG_NEU,
    UEBERGANG_PRUEFEN,
    UNKLAR,
    Frei,
    Gilt,
    Verbrauch,
    archiv_planen,
    bereiche,
    freie_zeiten,
    gleich,
    in_bereichen,
    ist_paar,
    meinten_sie,
    naehte_import,
    naht_text,
    paar_angaben,
    rundung,
    staende_rechnen,
    volle_minute,
    was_gilt,
    zuschneiden,
)

T0 = datetime(2026, 12, 1, tzinfo=UTC)
H = timedelta(hours=1)
M = timedelta(minutes=1)


# ------------------------------------------------------------------ Angaben

def test_angaben() -> None:
    assert paar_angaben({}, "regeln", [], []) == {}
    # nur die Quelle: dieselbe Entität, 1:1
    p = paar_angaben({"quelle_entitaet": " Sensor.Strom1 "}, "regeln", [], [])
    assert p == {"quelle_entitaet": "sensor.strom1", "ziel_entitaet": "sensor.strom1", "uebergang": "pruefen",
                 "filter": "nur_auswahl", "auswahl": ["sensor.strom1"]}
    assert not ist_paar(p) and not ist_paar({})
    p = paar_angaben({"quelle_entitaet": "sensor.a", "ziel_entitaet": "sensor.b", "uebergang": "neuer_zaehler"},
                     "nur_auswahl", [], [])
    assert ist_paar(p) and p["uebergang"] == "neuer_zaehler" and p["auswahl"] == ["sensor.a"]


@pytest.mark.parametrize(("daten", "filter_", "auswahl", "meldung"), [
    ({"ziel_entitaet": "sensor.b"}, "regeln", [], "braucht auch quelle_entitaet"),
    ({"quelle_entitaet": "sensor.*"}, "regeln", [], "keine Muster"),
    ({"quelle_entitaet": "strom1"}, "regeln", [], "kein Entitätsname"),
    ({"quelle_entitaet": "sensor.a", "ziel_entitaet": "sensor.b c"}, "regeln", [], "kein Entitätsname"),
    ({"quelle_entitaet": "sensor.a"}, "alle", [], "weglassen"),
    ({"quelle_entitaet": "sensor.a"}, "regeln", ["sensor.x"], "weglassen"),
    ({"quelle_entitaet": "sensor.a", "uebergang": "fortlaufend"}, "regeln", [], "verschieden"),
    ({"quelle_entitaet": "sensor.a", "ziel_entitaet": "sensor.b", "uebergang": "egal"}, "regeln", [], "erlaubt"),
    ({"uebergang": "fortlaufend"}, "regeln", [], "nur mit quelle_entitaet"),
])
def test_angaben_abgelehnt(daten: dict, filter_: str, auswahl: list, meldung: str) -> None:
    with pytest.raises(ValueError, match=meldung):
        paar_angaben(daten, filter_, auswahl, [])


def test_vorschlag_bei_tippfehler() -> None:
    assert "sensor.strom_neu" in meinten_sie("sensor.strom_nue", ["sensor.strom_neu", "sensor.wasser", "light.a"])
    assert meinten_sie("sensor.xyz", ["sensor.strom_neu"]) == ""


# ------------------------------------------------------------------ Verbrauch

def test_verbrauch_groesstes_fenster() -> None:
    p = [(T0 + i * H, w) for i, w in enumerate((0, 1, 2, 7, 8, 8, 8))]
    v = Verbrauch(p, True, delta)
    assert v.hoechstens(H) == 2 * 5 and v.hoechstens(2 * H) == 2 * 6 and v.hoechstens(10 * M) == 2 * 5
    assert v.hoechstens(12 * H) == pytest.approx(2 * 8 * 2)        # länger als beobachtet: hochgerechnet
    assert Verbrauch(p[:1], True, delta).hoechstens(H) == 0
    # Rücksprung eines Tageszählers zählt wie in HA als Neubeginn
    assert Verbrauch([(T0, 10.0), (T0 + H, 1.0)], True, delta).hoechstens(H) == 2 * 1


# ------------------------------------------------------------------ Export: Summe über zwei Zähler

def _plan(quelle: dict, ziel: dict, von: int, bis: int, uebergang: str, modus: str = MODUS_FEHLENDE, steigend: bool = True,
          abweichung: str = "ueberspringen"):
    """plan_summe wie im Export aufrufen. quelle: Stunde -> Stand, ziel: Stunde -> (Stand, Summe)."""
    st = [Stunde(T0 + h * H, quelle.get(h), "wert" if h in quelle else "keine_daten") for h in range(von, bis)]
    da = {T0 + h * H: Vorhanden(state=w, sum=s) for h, (w, s) in ziel.items() if von <= h < bis}
    davor = max((h for h in ziel if h < von), default=None)
    danach = min((h for h in ziel if h >= bis), default=None)
    vor = Vorhanden(state=ziel[davor][0], sum=ziel[davor][1], zeit=T0 + davor * H) if davor is not None else None
    nach = (T0 + danach * H, Vorhanden(state=ziel[danach][0], sum=ziel[danach][1])) if danach is not None else None
    lz = {s.zeit for s in st if s.status == "wert"}
    schreiben = {t for t in lz if modus == MODUS_UEBERSCHREIBEN or t not in da}
    anker = [(t, v.state, v.sum) for t, v in sorted(da.items()) if not (modus == MODUS_UEBERSCHREIBEN and t in lz)]
    if vor is not None:
        anker.insert(0, (vor.zeit, vor.state, vor.sum))
    if nach is not None:
        anker.append((nach[0], nach[1].state, nach[1].sum))
    reihe = {T0 + h * H: float(w) for h, w in quelle.items()}
    s = staende_rechnen(reihe, max(reihe), schreiben, anker, steigend=steigend, uebergang=uebergang, delta=delta)
    return plan_summe(st, da, modus, steigend=steigend, vor=vor, nach=nach, staende=s, offenes_ende=nach is None and not da,
                      bei_abweichung=abweichung)


def _reihe(plan, ziel: dict, modus: str = MODUS_FEHLENDE) -> list[tuple[int, float, float]]:
    """Statistik des Ziels nach dem Schreiben: (Stunde, Stand, Summe)."""
    alles = {h: (w, s) for h, (w, s) in ziel.items()}
    for z in plan.zeilen:
        h = round((z["start"] - T0) / H)
        assert modus == MODUS_UEBERSCHREIBEN or h not in ziel, "eigene Stunde des Ziels überschrieben"
        alles[h] = (z["state"], z["sum"])
    return [(h, *alles[h]) for h in sorted(alles)]


def test_derselbe_zaehler_neuer_name() -> None:
    """Quelle endet bei 1005, das Ziel führt denselben Zähler nach einer Pause bei 1012 weiter."""
    a = {h: 1000 + h for h in range(6)}
    b = {12: (1012.5, 0.5), 13: (1013.5, 1.5)}          # HA zählt ab dem ersten Wert (1012) von 0
    p = _plan(a, b, 0, 14, UEBERGANG_PRUEFEN)
    assert p.unklar is None and len(p.zeilen) == 6 and p.naehte[0].art == UEBERGANG_FORTLAUFEND
    r = _reihe(p, b)
    assert r[-1][2] - r[0][2] == pytest.approx(1013.5 - 1000)           # nichts verloren, kein Sprung
    assert r[6][2] - r[5][2] == pytest.approx(1012.5 - 1005)            # Verbrauch der Pause an der Naht


def test_anderer_zaehler_wird_nicht_geraten() -> None:
    a = {h: 1000 + h for h in range(6)}
    for stand in (8000.0, 50.0, 1200.0):
        b = {7: (stand, 0.5)}
        p = _plan(a, b, 0, 8, UEBERGANG_PRUEFEN)
        assert p.unklar is not None and p.unklar.art == UNKLAR and p.zeilen == [], stand
        p = _plan(a, b, 0, 8, UEBERGANG_NEU)
        r = _reihe(p, b)
        assert r[-2][2] == pytest.approx(0) and r[-1][2] - r[-2][2] == pytest.approx(0.5), stand
        assert [y[2] - x[2] for x, y in zip(r[:6], r[1:6])] == pytest.approx([1.0] * 5)


def test_neues_geraet_beginnt_bei_null() -> None:
    """Ein neuer Zähler, der bei 0 beginnt, ist glaubhaft: Sein Stand ist der Verbrauch seit dem Tausch."""
    a = {h: 1000 + h for h in range(24)}
    b = {26: (1.5, 1.0)}
    p = _plan(a, b, 0, 27, UEBERGANG_PRUEFEN)
    r = _reihe(p, b)
    assert p.unklar is None and r[-1][2] - r[-2][2] == pytest.approx(1.5)


@pytest.mark.parametrize("beginn", [0, 5, 35, 55])
def test_uebergang_nennt_keine_zeit_in_der_zukunft(beginn: int) -> None:
    """Endet der alte Zähler in der Stunde, in der der neue beginnt, gilt sein Stand am Ende von dessen erster
    5-Minuten-Zeile. Vorher nannte die Meldung das Ende der Stunde – das lag oft noch vor uns, und der neue schien der ältere."""
    reihe = {T0 + h * H: 1000.0 + h for h in range(5)}
    t = T0 + 4 * H + beginn * timedelta(minutes=1)
    for stand, art in ((7.0, UNKLAR), (1004.2, UEBERGANG_FORTLAUFEND)):
        p = staende_rechnen(reihe, T0 + 4 * H, [T0 + h * H for h in range(4)], [(t, stand, 0.01)], steigend=True,
                            uebergang=UEBERGANG_PRUEFEN, delta=delta, kurz=t)
        assert [n.art for n in p.naehte] == [art]
        assert p.naehte[0].quelle_zeit == p.naehte[0].ziel_zeit == t + timedelta(minutes=5)
        text = naht_text(p.naehte[0], "sensor.alt", "sensor.neu", "kWh", lambda x: f"{x:%H:%M}")
        assert text.startswith("Übergang unklar: sensor.alt steht")
    # Endete er schon in einer Stunde davor, zählt weiter deren Ende
    p = staende_rechnen(reihe, T0 + 4 * H, [T0 + h * H for h in range(4)], [(t + H, 7.0, 0.01)], steigend=True,
                        uebergang=UEBERGANG_PRUEFEN, delta=delta, kurz=t + H)
    assert p.unklar.quelle_zeit == T0 + 5 * H and p.unklar.ziel_zeit == t + H + timedelta(minutes=5)


def test_nebeneinander_gelaufen_zwei_zaehler() -> None:
    """Beide Zähler liefen eine Zeit lang zugleich, mit ganz anderem Stand: Es sind zwei, also erst nachfragen. Dann verbindet
    der Zuwachs der Quelle beide genau."""
    a = {h: 5000 + 2 * h for h in range(20)}
    b = {h: (h - 9.0, 2.0 * (h - 10) + 0.7) for h in range(10, 20)}
    for bis in (20, 5):         # auch, wenn der gewählte Zeitraum vor dem Ziel endet
        p = _plan(a, b, 0, bis, UEBERGANG_PRUEFEN)
        assert p.zeilen == [] and p.unklar.art == UNKLAR and p.unklar.zugleich
        assert p.unklar.quelle_zeit == p.unklar.ziel_zeit and p.unklar.quelle_stand == 5000 + 2 * (
            round((p.unklar.quelle_zeit - T0) / H) - 1)
        text = naht_text(p.unklar, "sensor.a", "sensor.b", "kWh", lambda t: f"{t:%H:%M}")
        assert "zur selben Zeit" in text and "zwei verschiedene Zähler" in text and UEBERGANG_NEU in text
    p = _plan(a, b, 0, 20, UEBERGANG_NEU)
    assert p.unklar is None and [n.art for n in p.naehte] == [UEBERGANG_NEU] and p.schon_da == 10
    r = _reihe(p, b)
    assert [y[2] - x[2] for x, y in zip(r, r[1:])] == pytest.approx([2.0] * 19)
    p = _plan(a, b, 0, 5, UEBERGANG_NEU)
    r = _reihe(p, b)
    assert p.unklar is None and r[5][2] - r[4][2] == pytest.approx(2.0 * 6)      # Stunden 5 bis 10


def test_nebeneinander_gelaufen_derselbe_zaehler() -> None:
    """Zwei Integrationen lesen denselben Zähler. Eine rundet auf ganze kWh, und in einer Stunde hinkt sie hinterher."""
    a = {h: 5000.4 + 0.3 * h for h in range(20)}
    for anzeige in (lambda h: a[h], lambda h: float(int(a[h])), lambda h: a[h - 9] if h == 15 else a[h]):
        b = {h: (anzeige(h), 0.3 * (h - 10) + 0.1) for h in range(10, 20)}
        p = _plan(a, b, 0, 20, UEBERGANG_PRUEFEN)
        assert p.unklar is None and [n.art for n in p.naehte] == [GLEICHZEITIG] and len(p.zeilen) == 10
        r = _reihe(p, b)
        assert [y[2] - x[2] for x, y in zip(r, r[1:])] == pytest.approx([0.3] * 19)


def test_ganze_und_gerundete_anzeige_am_uebergang() -> None:
    """Der alte Zähler meldete 1700,8, die neue Integration rundet ab: 1700. Nachts, ohne Verbrauch."""
    a = {h: 1700.8 for h in range(10)}
    p = _plan(a, {12: (1700.0, 0.0)}, 0, 13, UEBERGANG_PRUEFEN)
    assert p.unklar is None and len(p.zeilen) == 10
    p = _plan(a, {12: (1702.5, 0.0)}, 0, 13, UEBERGANG_PRUEFEN)
    assert p.unklar is not None
    assert rundung(1700.8, 1700.0) == 1.0 and rundung(20.0, 21.0) == pytest.approx(0.21) and rundung(0.0, 0.0) == 0.0


def test_luecke_mitten_im_ziel() -> None:
    a = {h: 5000 + 2 * h for h in range(30)}
    b = {h: (100 + 2 * h, 2.0 * h) for h in (*range(10), *range(15, 30))}
    assert _plan(a, b, 0, 30, UEBERGANG_PRUEFEN).zeilen == []
    p = _plan(a, b, 0, 30, UEBERGANG_NEU)
    assert [round((z["start"] - T0) / H) for z in p.zeilen] == [10, 11, 12, 13, 14] and not p.abweichungen
    assert [z["sum"] for z in p.zeilen] == pytest.approx([20, 22, 24, 26, 28])
    # Verbraucht die Quelle in der Lücke etwas anderes, wird es gemeldet und nicht geschrieben
    a = {h: 5000 + (3 * h if h <= 12 else 36 + 2 * (h - 12)) for h in range(30)}
    p = _plan(a, b, 0, 30, UEBERGANG_NEU)
    assert p.zeilen == [] and p.nicht_geschrieben == 5 and len(p.abweichungen) == 1
    p = _plan(a, b, 0, 30, UEBERGANG_NEU, abweichung=ABWEICHUNG_SCHREIBEN)
    assert len(p.zeilen) == 5 and p.abweichungen[0]["geschrieben"]


def test_ueberschreiben_ersetzt_nur_den_zeitraum() -> None:
    a = {h: 5000 + 2 * h for h in range(30)}
    b = {h: (100 + 3 * h, 3.0 * h) for h in range(30)}
    assert _plan(a, b, 10, 20, UEBERGANG_PRUEFEN, MODUS_UEBERSCHREIBEN, abweichung=ABWEICHUNG_SCHREIBEN).zeilen == []
    p = _plan(a, b, 10, 20, UEBERGANG_NEU, MODUS_UEBERSCHREIBEN, abweichung=ABWEICHUNG_SCHREIBEN)
    r = _reihe(p, b, MODUS_UEBERSCHREIBEN)
    assert p.ueberschrieben == 10 and [x[1] for x in r[10:20]] == [5000 + 2 * h for h in range(10, 20)]
    assert [y[2] - x[2] for x, y in zip(r[9:19], r[10:20])] == pytest.approx([2.0] * 10)
    assert r[:10] == [(h, *b[h]) for h in range(10)] and r[20:] == [(h, *b[h]) for h in range(20, 30)]


@pytest.mark.parametrize("saat", range(400))
def test_zufall_ein_zaehler_zwei_namen(saat: int) -> None:
    """Ein Zähler (mit Rücksprüngen auf 0), dessen Name irgendwann wechselt. Nach dem Export muss jede Summe zum
    wirklichen Verbrauch passen – egal, wo der Zeitraum endet, ob beide Namen eine Zeit lang nebeneinander liefen und
    ob es am Übergang eine Pause gab."""
    z = random.Random(saat)
    n = 80
    # Verbrauch je Stunde und Stand (Tageszähler springt alle 24 Stunden auf 0)
    taeglich = z.random() < 0.5
    verbrauch = [round(z.choice((0, 0, z.uniform(0, 3))), 3) for _ in range(n)]
    stand, w = [], z.uniform(100, 900) if not taeglich else 0.0
    if taeglich:
        # Steigt ein Tageszähler in der ersten Stunde gleich wieder hoch, ist sein Rücksprung in Stundenständen nicht zu
        # sehen (bekannte Grenze, siehe EXPORT.md) – hier geht es um den Übergang
        for h in range(n):
            verbrauch[h] = {0: 0.01, 5: 2.0}.get(h % 24, verbrauch[h])
    for h in range(n):
        if taeglich and h % 24 == 0:
            w = 0.0
        w = round(w + verbrauch[h], 3)
        stand.append(w)
    ende_a = z.randint(25, 60)
    beginn_b = z.randint(max(1, ende_a - 15), min(n - 3, ende_a + 6))
    a = {h: stand[h] for h in range(ende_a) if not (h and stand[h] == stand[h - 1] and z.random() < 0.3)}
    summe, b = 0.0, {}
    for h in range(beginn_b, n):
        # HA beginnt in der ersten Stunde irgendwo: Ein Teil des Verbrauchs dieser Stunde fehlt
        summe = round(summe + (verbrauch[h] * z.random() if h == beginn_b else verbrauch[h]), 6)
        b[h] = (stand[h], summe)
    if taeglich and any(h % 24 == 0 for h in range(ende_a, beginn_b + 1)):
        return      # Rücksprung in der Pause: Was davor verbraucht wurde, kann niemand wissen
    von, bis = z.randint(0, 10), z.randint(beginn_b - 3, n)
    if not any(von <= h < min(bis, beginn_b) for h in a):
        return
    p = _plan(a, b, von, bis, UEBERGANG_FORTLAUFEND)
    r = _reihe(p, b)
    assert p.zeilen and not p.unsicher
    for (h1, _w1, s1), (h2, _w2, s2) in zip(r, r[1:]):
        if h2 > beginn_b:
            break
        assert s2 - s1 == pytest.approx(sum(verbrauch[h1 + 1:h2 + 1]), abs=1e-5), (h1, h2)


@pytest.mark.parametrize("saat", range(300))
def test_zufall_zwei_zaehler(saat: int) -> None:
    """Zwei Zähler, die nichts miteinander zu tun haben. Ohne Angabe wird nie ein Sprung als Verbrauch geschrieben, mit
    neuer_zaehler bleibt der Verbrauch jeder Stunde der des Zählers, der sie geliefert hat."""
    z = random.Random(10_000 + saat)
    ende_a = z.randint(5, 40)
    beginn_b = ende_a + z.randint(0, 5)
    v_a = [round(z.uniform(0.1, 3), 3) for _ in range(ende_a)]
    v_b = [round(z.uniform(0.1, 3), 3) for _ in range(60)]
    w, a = z.uniform(0, 9000), {}
    for h in range(ende_a):
        w = round(w + v_a[h], 3)
        a[h] = w
    w_b, s_b, b = z.uniform(0, 9000), 0.0, {}
    for i, h in enumerate(range(beginn_b, 60)):
        w_b = round(w_b + v_b[i], 3)
        s_b = round(s_b + v_b[i], 3)
        b[h] = (w_b, s_b)
    groesster = 2 * max(v_a) * (beginn_b - ende_a + 2)
    p = _plan(a, b, 0, 60, UEBERGANG_PRUEFEN)
    if p.unklar is None:
        assert abs(p.naehte[0].zuwachs) <= groesster        # zufällig passender Stand: höchstens üblicher Verbrauch
    else:
        assert p.zeilen == []
    p = _plan(a, b, 0, 60, UEBERGANG_NEU)
    r = _reihe(p, b)
    d = [y[2] - x[2] for x, y in zip(r, r[1:])]
    assert d == pytest.approx(v_a[1:] + v_b[:60 - beginn_b], abs=1e-6)


def test_bilanz_darf_fallen() -> None:
    """state_class total ohne Rücksetzungen: Der Zuwachs kann negativ sein."""
    a = {0: 10.0, 1: 8.0, 2: 9.0, 3: 5.0}
    b = {4: (4.5, -0.2)}
    p = _plan(a, b, 0, 5, UEBERGANG_PRUEFEN, steigend=False)
    r = _reihe(p, b)
    assert [round(y[2] - x[2], 6) for x, y in zip(r, r[1:])] == [-2.0, 1.0, -4.0, -0.5]


# ------------------------------------------------------------------ Import: freie Zeiten

def _nie(*_a) -> bool:
    return False


def test_vor_dem_ersten_eigenen_wert() -> None:
    b = was_gilt([(T0 + 5 * H, 1.0, None, "wert"), (T0 + 6 * H, 2.0, None, "wert")], _nie, bis=T0 + 8 * H)
    assert b.eigene == [Gilt(T0 + 5 * H, T0 + 8 * H, (1.0, None), True)] and b.kopien == []
    assert freie_zeiten(b, T0, T0 + 8 * H) == [Frei(T0, T0 + 5 * H, None)]
    # endet der Zeitraum vorher, muss dort eine Lücke stehen
    assert freie_zeiten(b, T0, T0 + 3 * H) == [Frei(T0, T0 + 3 * H, KEIN_WERT)]


def test_ausfall_des_ziels_ab_einer_stunde() -> None:
    z = [(T0, 1.0, None, "wert"), (T0 + 2 * H, None, None, "ausfall"), (T0 + 5 * H, 2.0, None, "wert"),
         (T0 + 7 * H, None, None, "ausfall"), (T0 + 7 * H + 10 * M, 3.0, None, "wert")]
    assert freie_zeiten(was_gilt(z, _nie, bis=T0 + 9 * H), T0, T0 + 9 * H) == [Frei(T0 + 2 * H, T0 + 5 * H, None)]
    # eine zweite Meldung mitten im Ausfall bräche den übernommenen Wert ab: dort beginnt ein neuer Abschnitt
    z.insert(2, (T0 + 3 * H, None, None, "ausfall"))
    assert freie_zeiten(was_gilt(z, _nie, bis=T0 + 9 * H), T0, T0 + 9 * H) == [
        Frei(T0 + 2 * H, T0 + 3 * H, None), Frei(T0 + 3 * H, T0 + 5 * H, None)]


def test_nach_einer_datenluecke_gilt_der_alte_wert_wieder() -> None:
    """lzs lief nicht: Danach gilt der Wert des Ziels von davor weiter – auch nach einer Übernahme in die Lücke."""
    z = [(T0, 7.0, None, "wert"), (T0 + 2 * H, None, None, "keine_daten")]
    b = was_gilt(z, _nie, luecken=[(T0 + 2 * H, T0 + 6 * H)], bis=T0 + 9 * H)
    assert freie_zeiten(b, T0, T0 + 9 * H) == [Frei(T0 + 2 * H, T0 + 6 * H, (7.0, None))]
    # Endet der Zeitraum schon in der Pause: dort eine Lücke, und am Ende der Pause wieder der eigene Wert
    f = freie_zeiten(b, T0, T0 + 4 * H)
    assert f == [Frei(T0 + 2 * H, T0 + 4 * H, KEIN_WERT, True, (T0 + 6 * H, 7.0, None))]
    assert Frei.aus_liste(f[0].als_liste()) == f[0]
    aus, _x = zuschneiden([], (1.0, None), f, T0 + 3 * H, T0 + 4 * H)
    assert aus == [(T0 + 4 * H - timedelta(seconds=1), None, None, None, None), (T0 + 6 * H, 7.0, None, None, None)]


def test_gehaltener_wert_ist_belegt() -> None:
    """Keine Rohzeile, aber laut lzs gilt ein älterer Wert weiter: nichts hineinschreiben."""
    b = was_gilt([], _nie, gehalten=[(T0 + i * H, 4.0, None) for i in range(3)], bis=T0 + 5 * H)
    assert freie_zeiten(b, T0, T0 + 5 * H) == [Frei(T0 + 3 * H, T0 + 5 * H, KEIN_WERT)]


def test_schon_uebernommenes_ist_nicht_eigen() -> None:
    zeilen = [(T0 + i * H, float(i), None, "wert") for i in range(4)] + [(T0 + 8 * H, 50.0, None, "wert")]
    b = was_gilt(zeilen, lambda t, *_w: t < T0 + 4 * H, bis=T0 + 9 * H,
                 gehalten=[(T0 + i * H, 3.0, None) for i in range(4, 8)])
    assert b.kopien == [Gilt(T0, T0 + 8 * H, (0.0, None), True)]
    # Rest nachholen: am Anfang steht schon etwas, darum kein zweiter Anfangswert
    assert freie_zeiten(b, T0, T0 + 9 * H) == [Frei(T0, T0 + 8 * H, None, anfang=False)]
    # Endet ein zweiter Lauf mitten im schon Übernommenen, kommt dort keine Lücke hinein
    assert freie_zeiten(b, T0 - 5 * H, T0 + 2 * H) == [Frei(T0 - 5 * H, T0 + 2 * H, None, anfang=True)]


def test_ausstehende_eigene_werte() -> None:
    b = was_gilt([], _nie, ausstehend=[T0 + 3 * H], bis=T0 + 5 * H)
    assert freie_zeiten(b, T0, T0 + 5 * H) == [Frei(T0, T0 + 3 * H, None)]


@pytest.mark.parametrize("saat", range(400))
def test_zufall_freie_zeiten(saat: int) -> None:
    """Gegen eine Rechnung Minute für Minute: Frei ist genau die Zeit ohne eigenen Wert (kurze Lücken ausgenommen)."""
    z = random.Random(saat)
    n = 600
    ereignisse, luecken, t = [], [], z.randint(0, 200)
    while t < n:
        was = z.choice(("wert", "wert", "kopie", "ausfall", "luecke"))
        if was == "luecke":
            ende = min(n + 50, t + z.randint(6, 150))
            luecken.append((T0 + t * M, T0 + ende * M))
            ereignisse.append((T0 + t * M, None, None, "keine_daten"))
            t = ende + z.randint(0, 60)
            continue
        ereignisse.append((T0 + t * M, None if was == "ausfall" else float(t), None,
                           "ausfall" if was == "ausfall" else "wert", was))
        t += z.randint(1, 90)
    kopien = {x[0] for x in ereignisse if len(x) > 4 and x[4] == "kopie"}
    b = was_gilt([x[:4] for x in ereignisse], lambda t, *_w: t in kopien, luecken, bis=T0 + n * M)
    von, bis = sorted(z.sample(range(n), 2))
    # Modell: letzter Stand je Minute
    eigen = [False] * n
    kopie = [False] * n
    gemerkt: list[float | None] = [None] * (n + 1)
    arten: list[str | None] = [None] * (n + 1)
    stand = zahl = None
    je_min = {round((x[0] - T0) / M): x for x in ereignisse}
    for m in range(n):
        x = je_min.get(m)
        if x is not None and x[3] == "wert":
            stand, zahl = ("kopie" if x[0] in kopien else "eigen"), x[1]
        elif x is not None and x[3] == "ausfall":
            stand = zahl = None
        gemerkt[m], arten[m] = zahl, stand
        in_luecke = any(a <= T0 + m * M < b for a, b in luecken)
        eigen[m] = stand == "eigen" and not in_luecke
        kopie[m] = stand == "kopie" and not in_luecke
    frei = freie_zeiten(b, T0 + von * M, T0 + bis * M)
    ist = [any(f.von <= T0 + m * M < f.bis for f in frei) for m in range(von, bis)]
    for m in range(von, bis):
        if eigen[m]:
            assert not ist[m - von], m
        elif not ist[m - von]:
            # nicht genommen: nur eine kurze Lücke zwischen zwei eigenen Werten
            x = y = m
            while x > von and not eigen[x - 1]:
                x -= 1
            while y < bis and not eigen[y]:
                y += 1
            assert y - x < 60 and x > von, (m, x, y)
    for f in frei:
        m = round((f.bis - T0) / M)
        x = je_min.get(m)
        if m == bis and (x is None or x[3] == "keine_daten"):
            # Ende des Zeitraums: Lücke, außer dort steht schon etwas. Nach einer Pause gilt der eigene Wert wieder
            assert f.danach == (None if arten[m] == "kopie" else KEIN_WERT)
            pause = next((q for p, q in luecken if p <= T0 + m * M < q), None)
            soll = (pause, gemerkt[m], None) if arten[m] == "eigen" and pause is not None else None
            assert f.wieder == soll
        elif m < bis and f.danach is not None:
            assert eigen[m] and f.danach == (gemerkt[m], None), "danach gilt wieder der eigene Wert"
        assert f.anfang != kopie[round((f.von - T0) / M)]


# ------------------------------------------------------------------ Import: zuschneiden

def _w(minute: float, zahl: float | None) -> tuple:
    return (T0 + minute * M, zahl, None, None, None)


def test_letzter_wert_vor_einer_pause() -> None:
    """lzs bleibt um 2:00:40 stehen, das letzte Lebenszeichen war um 2:00. Um 2:00:10 kam noch ein eigener Wert: Er macht die
    Pause nicht zu einer Zeit mit eigenen Werten – egal, ob der Zeitraum davor beginnt oder mitten darin."""
    p = (T0 + 2 * H, T0 + 6 * H)
    w = T0 + 2 * H + timedelta(seconds=10)
    zeilen = [(T0, 7.0, None, "wert"), (T0 + 2 * H, None, None, "keine_daten"), (w, 8.0, None, "wert")]
    b = was_gilt(zeilen, _nie, [p], bis=T0 + 9 * H)
    frei = Frei(w + timedelta(microseconds=1), T0 + 6 * H, (8.0, None))
    assert freie_zeiten(b, T0, T0 + 9 * H) == [frei]
    mitten = [(T0, 7.0, None, "wert"), (w, 8.0, None, "wert"), (T0 + 3 * H, None, None, "keine_daten")]
    b = was_gilt(mitten, _nie, [p], bis=T0 + 9 * H)
    assert freie_zeiten(b, T0 + 3 * H, T0 + 9 * H) == [Frei(T0 + 3 * H, T0 + 6 * H, (8.0, None))]
    # Ein eigener Wert mitten in der Pause (etwa durch einen Import 1:1) zählt dagegen
    zeilen = [(T0, 7.0, None, "wert"), (T0 + 2 * H, None, None, "keine_daten"), (T0 + 4 * H, 9.0, None, "wert")]
    b = was_gilt(zeilen, _nie, [p], bis=T0 + 9 * H)
    assert freie_zeiten(b, T0, T0 + 9 * H) == [Frei(T0 + 2 * H, T0 + 4 * H, None)]


def test_anfangswert_und_luecke_am_ende() -> None:
    werte = [_w(10.5, 1.0), _w(200.25, 2.0)]
    aus, weg = zuschneiden(werte, None, [Frei(T0 + 30.4 * M, T0 + 300 * M, KEIN_WERT)], T0, T0 + 400 * M)
    # Anfang: der Wert, der gerade gilt, zur nächsten vollen Minute; Ende: eine Lücke
    assert aus == [_w(31, 1.0), _w(200.25, 2.0), (T0 + 300 * M - timedelta(seconds=1), None, None, None, None)]
    assert weg == 1
    # beginnt ein eigener Wert des Ziels, steht dort nichts Zusätzliches
    aus, _x = zuschneiden(werte, None, [Frei(T0 + 30.4 * M, T0 + 300 * M, None)], T0, T0 + 400 * M)
    assert aus == [_w(31, 1.0), _w(200.25, 2.0)]
    # gilt danach ein älterer eigener Wert weiter, wird er wieder hingeschrieben
    aus, _x = zuschneiden(werte, None, [Frei(T0 + 30.4 * M, T0 + 300 * M, (7.0, None))], T0, T0 + 400 * M)
    assert aus[-1] == _w(300, 7.0)


def test_quelle_ohne_wert_am_anfang_und_ende() -> None:
    werte = [_w(5, None), _w(50, 3.0), _w(60, None), _w(70, None)]
    aus, _x = zuschneiden(werte, (9.0, None), [Frei(T0 + 10 * M, T0 + 100 * M, KEIN_WERT)], T0, T0 + 120 * M)
    assert aus == [_w(50, 3.0), _w(60, None)]        # kein Anfangswert, keine doppelte Lücke


def test_nicht_erlaubter_anfang() -> None:
    aus, _x = zuschneiden([], (9.0, None), [Frei(T0, T0 + 100 * M, None)], T0, T0 + 120 * M, lambda _t: False)
    assert aus == []


def test_volle_minute() -> None:
    assert volle_minute(T0) == T0 and volle_minute(T0 + timedelta(microseconds=1)) == T0 + M


@pytest.mark.parametrize("saat", range(400))
def test_zufall_fenster_aendern_nichts(saat: int) -> None:
    """In Fenstern gelesen kommt dasselbe heraus wie in einem Zug, und jede Minute stimmt mit dem Modell überein."""
    z = random.Random(saat)
    n = 500
    werte, t = [], z.uniform(0, 40)
    while t < n:
        werte.append(_w(t, z.choice((None, *[round(z.uniform(0, 9), 2)] * 3))))
        t += z.uniform(0.2, 60)
    letzter = z.choice((None, (4.0, None)))
    frei, t = [], z.uniform(0, 60)
    while t < n - 60:
        ende = min(n, t + z.uniform(3, 200))
        frei.append(Frei(T0 + t * M, T0 + ende * M, z.choice((None, (77.0, None)))))
        t = ende + z.uniform(3, 90)
    if frei and z.random() < 0.7:
        frei[-1] = Frei(frei[-1].von, frei[-1].bis, KEIN_WERT)
    ganz, weg = zuschneiden(werte, letzter, frei, T0, T0 + n * M)
    # in Fenstern
    stuecke, gilt, weg2, a = [], letzter, 0, 0.0
    while a < n:
        b = min(n, a + z.choice((7, 30, 120)))
        teil = [w for w in werte if T0 + a * M <= w[0] < T0 + b * M]
        x, y = zuschneiden(teil, gilt, frei, T0 + a * M, T0 + b * M)
        stuecke += x
        weg2 += y
        if teil:
            gilt = teil[-1][1:3] if teil[-1][1:3] != KEIN_WERT else None
        a = b

    def stand(reihe: list, t: datetime, ab: datetime = T0 - H) -> tuple | None:
        davor = [w for w in reihe if ab <= w[0] <= t]
        return davor[-1][1:3] if davor else None

    # Ein Anfangswert kann am Fensterrand zusätzlich kommen (gleicher Wert) – der Verlauf ist derselbe
    for i in range(0, n * 4):
        t = T0 + i * M / 4
        assert (stand(ganz, t) or KEIN_WERT) == (stand(stuecke, t) or KEIN_WERT), i
    # Modell: In freier Zeit gilt der Wert der Quelle, spätestens ab der ersten vollen Minute
    q = [] if letzter is None else [(T0 - M, *letzter, None, None)]
    for f in frei:
        ende = f.bis - timedelta(seconds=1) if f.danach == KEIN_WERT else f.bis
        for i in range(0, n * 4):
            t = T0 + i * M / 4
            if volle_minute(f.von) <= t < ende:
                # Am Beginn hat das Ziel keinen Wert (sonst wäre die Zeit nicht frei): Es zählt nur, was ab da kommt
                assert (stand(ganz, t, f.von) or KEIN_WERT) == (stand(q + werte, t) or KEIN_WERT), (i, f)
        if f.danach is not None:
            assert (stand(ganz, f.bis, f.von) or KEIN_WERT) == f.danach
    # Nichts außerhalb der freien Zeiten
    for w in ganz:
        assert any(f.von <= w[0] <= f.bis for f in frei)


# ------------------------------------------------------------------ Import ins Archiv

def _ziel(texte: str) -> dict:
    """E eigener Wert, u gilt weiter, K übernommen, - nichts, x Ausfall."""
    aus = {}
    for i, c in enumerate(texte):
        aus[T0 + i * H] = {"E": (500.0 + i, None, "wert"), "K": (float(i), None, "wert"), "u": (1.0, None, "unveraendert"),
                           "x": (None, None, "ausfall")}.get(c, (None, None, "keine_daten"))
    return aus


def _archiv(ziel: str, quelle: str, bis: int | None = None, grenze: int | None = None, weiter: bool = False) -> str:
    """Ergebnis als Text: Q Wert der Quelle, L Lücke, sonst wie vorher."""
    n = len(ziel)
    bis = n if bis is None else bis
    q = {T0 + i * H: (float(i), None) for i, c in enumerate(quelle) if c == "Q"}
    p = archiv_planen(_ziel(ziel), q, T0, T0 + bis * H, T0 + (n if grenze is None else grenze) * H, weiter)
    aus = list(ziel + "." * 3)
    for h in p.stunden:
        i = round((h - T0) / H)
        assert aus[i] in "-xu", "eigene Stunde überschrieben"
        aus[i] = "Q"
    for h in p.marken:
        aus[round((h - T0) / H)] = "L"
    return "".join(aus).rstrip(".")


@pytest.mark.parametrize(("ziel", "quelle", "soll"), [
    ("------EEuE", "QQQQQQQQQQ", "QQQQQQEEuE"),        # nur vor dem ersten eigenen Wert
    ("--------EE", "QQQQ------", "QQQQL---EE"),        # Quelle endet früher: ab dort eine Lücke
    ("--------EE", "QQ--QQ----", "QQL-QQL-EE"),        # Ausfall der Quelle bleibt sichtbar
    ("EEx---EEEE", "QQQQQQQQQQ", "EEQQQQEEEE"),        # Lücke des Ziels füllen
    ("EEuuuuEEEE", "QQQQQQQQQQ", "EEuuuuEEEE"),        # gilt weiter: belegt
    ("KKuuuuEE--", "QQQQQQ----", "KKQQQQEE--"),        # abgebrochener Lauf wird vervollständigt
    ("KKKKx---EE", "QQQQ------", "KKKKL---EE"),        # zweiter Lauf ändert nichts (die Lücke steht schon)
    ("EE--uuEE--", "QQQQQQ----", "EE--uuEE--"),        # danach gilt der alte Wert weiter: nichts hineinschreiben
])
def test_archiv(ziel: str, quelle: str, soll: str) -> None:
    assert _archiv(ziel, quelle) == soll


def test_archiv_ende() -> None:
    # Zeitraum endet mitten in der Quelle: Die Stunde danach wird zur Lücke
    assert _archiv("----------", "QQQQQQQQQQ", bis=5) == "QQQQQL----"
    # ... außer, dort steht schon etwas
    assert _archiv("-----KKK--", "QQQQQQQQQQ", bis=5) == "QQQQQKKK--"
    # Nimmt das Archiv die Stunde danach nicht mehr an, tritt die Lücke an die Stelle der letzten
    assert _archiv("----------", "QQQQQ-----", bis=5, grenze=5) == "QQQQL-----"
    # Geht es dort mit Rohdaten derselben Quelle weiter, braucht es keine
    assert _archiv("----------", "QQQQQ-----", bis=5, grenze=5, weiter=True) == "QQQQQ-----"
    # Beginnt dort ein eigener Wert, auch nicht
    assert _archiv("-----EEEE-", "QQQQQ-----", bis=5, grenze=5) == "QQQQQEEEE-"


def test_archiv_mit_texten() -> None:
    # Zustände wie „bereit“: Auch hier zählt derselbe Text als schon übernommen, ein anderer als eigen
    ziel = {T0: (None, "bereit", "wert"), T0 + H: (None, "fertig", "wert"), T0 + 2 * H: (1.0, None, "wert")}
    q = {T0 + i * H: (None, "bereit") for i in range(5)}
    p = archiv_planen(ziel, q, T0, T0 + 5 * H, T0 + 9 * H)
    assert p.da == [T0] and p.stunden == [T0 + 3 * H, T0 + 4 * H] and p.belegt == 2 and p.marken == [T0 + 5 * H]
    assert p.eigene == [(T0 + 2 * H, 1.0)]          # nur Zahlen, für den Übergang bei Zählern


def test_gleich() -> None:
    assert gleich((1.0, None), (1.0 + 1e-9, None)) and gleich((None, "a"), (None, "a")) and gleich((2.0, "a"), (2.0, "a"))
    for a, b in (((1.0, None), (1.1, None)), ((None, "a"), (None, "b")), ((1.0, None), (None, None)), ((1.0, None), (None, "1")),
                 ((None, None), (0.0, None))):
        assert not gleich(a, b) and not gleich(b, a)


def test_bereiche() -> None:
    b = bereiche([T0, T0 + H, T0 + 5 * H])
    assert b == [(T0, T0 + 2 * H), (T0 + 5 * H, T0 + 6 * H)]
    assert [in_bereichen(T0 + i * H, b) for i in range(-1, 7)] == [False, True, True, False, False, False, True, False]
    assert not in_bereichen(T0, [])


def test_uebergaenge_beim_import() -> None:
    q = [(T0 + i * H, 1000.0 + i) for i in range(5)]
    v = Verbrauch(q, True, delta)
    kw = dict(steigend=True, delta=delta)
    ok = naehte_import(q, [(T0 + 6 * H, 1005.5)], v, uebergang=UEBERGANG_PRUEFEN, **kw)
    assert [n.art for n in ok] == [UEBERGANG_FORTLAUFEND] and ok[0].zuwachs == 1.5
    fremd = naehte_import(q, [(T0 - H, 50.0), (T0 + 6 * H, 8000.0)], v, uebergang=UEBERGANG_PRUEFEN, **kw)
    assert [n.art for n in fremd] == [UNKLAR, UNKLAR]
    neu = naehte_import(q, [(T0 + 6 * H, 8000.0)], v, uebergang=UEBERGANG_NEU, **kw)
    assert [(n.art, n.zuwachs) for n in neu] == [(UEBERGANG_NEU, 0.0)]


def test_verbrauch_mit_sehr_vielen_punkten() -> None:
    """Ausgedünnt kommt dasselbe heraus wie aus allen Punkten, bis auf das, was in einem Schritt verbraucht wird."""
    z = random.Random(5)
    n = 70_000
    punkte, w = [], 100.0
    for i in range(n):
        if z.random() < 0.00005:
            w = 0.0         # Rücksprung
        w += z.uniform(0, 0.02) * (3 if 20_000 < i < 24_000 else 1)
        punkte.append((T0 + timedelta(seconds=7 * i), round(w, 4)))
    v = Verbrauch(punkte, True, delta)
    assert len(v.zeiten) <= STUETZSTELLEN + 1 and v.zeiten[0] == punkte[0][0] and v.zeiten[-1] == punkte[-1][0]
    s, summe = 0.0, [0.0]
    for (_a, x), (_b, y) in zip(punkte, punkte[1:]):
        s += y - x if y >= x else y
        summe.append(s)
    assert v.summe[-1] == pytest.approx(s)
    for stunden in (1, 3, 24, 100):
        k = stunden * 3600 // 7
        genau = SPIELRAUM * max(summe[i + k] - summe[i] for i in range(n - k))
        assert genau * 0.98 <= v.hoechstens(timedelta(hours=stunden)) <= genau * 1.0001
