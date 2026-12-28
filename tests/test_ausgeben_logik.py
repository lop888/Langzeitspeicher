"""Export in die HA-Langzeitstatistik: reine Logik (ausgeben_logik.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

import pytest

from custom_components.lzs.ausgeben_logik import (
    ABWEICHUNG_SCHREIBEN,
    ART_MITTEL,
    ART_SUMME,
    MODUS_FEHLENDE,
    MODUS_UEBERSCHREIBEN,
    RohLauf,
    Stunde,
    Vorhanden,
    delta,
    einordnen,
    exportgrenze,
    nah,
    ohne_nachlauf,
    plan_mittel,
    plan_summe,
)

H = timedelta(hours=1)
T0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)


def h(n: float) -> datetime:
    return T0 + n * H


def st(n: int, wert, status: str = "wert") -> Stunde:
    return Stunde(h(n), wert, status)


# ------------------------------------------------------------------ Grenze

def test_exportgrenze_laufende_und_vorige_stunde_bleiben() -> None:
    jetzt = datetime(2026, 12, 19, 18, 22, 5, tzinfo=UTC)
    g = exportgrenze(jetzt, 1)
    assert g == datetime(2026, 12, 19, 17, 0, tzinfo=UTC)
    # letzte exportierbare Stunde beginnt 16:00 und endet 17:00
    assert exportgrenze(datetime(2026, 12, 19, 18, 0, tzinfo=UTC), 1) == g


# ------------------------------------------------------------------ Einordnen

def _ein(**k):
    basis = dict(meta=None, state_class="measurement", einheit_zustand="W", entitaet_vorhanden=True,
                 lzs_art="mittel", lzs_einheit="W", neu_anlegen=True)
    return einordnen(**{**basis, **k})


def test_einordnen_vorhandene_statistik_bestimmt_die_art() -> None:
    m = {"summe": True, "mittel": False, "kreis": False, "einheit": "kWh"}
    e = _ein(meta=m, state_class="total_increasing", lzs_art="letzter", lzs_einheit="kWh")
    assert (e.art, e.steigend, e.neu, e.einheit) == (ART_SUMME, True, False, "kWh")
    e = _ein(meta=m, state_class="total", lzs_art="letzter", lzs_einheit="kWh")
    assert e.art == ART_SUMME and e.steigend is False and "last_reset" in e.hinweis
    e = _ein(meta={"summe": False, "mittel": True, "kreis": False, "einheit": "W"})
    assert (e.art, e.neu) == (ART_MITTEL, False)


def test_einordnen_neu_nach_state_class() -> None:
    assert _ein().art == ART_MITTEL and _ein().neu
    e = _ein(state_class="total_increasing", einheit_zustand="kWh", lzs_art="letzter", lzs_einheit="kWh")
    assert e.art == ART_SUMME and e.neu
    assert _ein(state_class=None).art is None
    assert _ein(neu_anlegen=False).art is None
    assert _ein(entitaet_vorhanden=False, state_class=None).art is None


def test_einordnen_ablehnungen_mit_grund() -> None:
    m = {"summe": True, "mittel": False, "kreis": False, "einheit": "kWh"}
    e = _ein(meta=m, lzs_art="letzter", lzs_einheit="Wh")
    assert e.art is None and "Einheit" in e.grund
    e = _ein(meta=m, lzs_art="mittel", lzs_einheit="kWh")
    assert e.art is None and "Zählerstand" in e.grund
    e = _ein(meta={"summe": False, "mittel": True, "kreis": False, "einheit": "W"}, lzs_art="letzter")
    assert e.art is None and "Stundenmittel" in e.grund
    e = _ein(meta={"summe": False, "mittel": False, "kreis": True, "einheit": "°"}, lzs_einheit="°")
    assert e.art is None and "Kreismittel" in e.grund
    e = _ein(meta={"summe": False, "mittel": False, "kreis": False, "einheit": "W"})
    assert e.art is None
    # Einheit None und leer gelten als gleich
    assert _ein(einheit_zustand=None, lzs_einheit="").art == ART_MITTEL


def test_einordnen_zaehler_ohne_state_class_hinweis() -> None:
    m = {"summe": True, "mittel": False, "kreis": False, "einheit": "kWh"}
    e = _ein(meta=m, state_class=None, entitaet_vorhanden=False, lzs_art="letzter", lzs_einheit="kWh")
    assert e.art == ART_SUMME and e.steigend and e.hinweis


# ------------------------------------------------------------------ Mittel

def test_mittel_nur_fehlende_und_luecken_bleiben() -> None:
    stunden = [st(0, 1.0), st(1, 2.0), st(2, None, "ausfall"), st(3, None, "keine_daten"), st(4, 2.0, "unveraendert"),
               st(5, 5.0)]
    vorhanden = {h(1): Vorhanden(mean=9.0, min=8.0, max=10.0)}
    p = plan_mittel(stunden, vorhanden, MODUS_FEHLENDE, {h(5): (4.0, 6.5)})
    assert [z["start"] for z in p.zeilen] == [h(0), h(4), h(5)]
    assert p.zeilen[0] == {"start": h(0), "mean": 1.0, "min": None, "max": None}
    assert p.zeilen[1] == {"start": h(4), "mean": 2.0, "min": 2.0, "max": 2.0}     # unverändert: exakt
    assert p.zeilen[2] == {"start": h(5), "mean": 5.0, "min": 4.0, "max": 6.5}     # aus Rohdaten
    assert (p.schon_da, p.luecken, p.ohne_minmax, p.mit_minmax, p.ueberschrieben) == (1, 2, 1, 2, 0)


def test_mittel_ueberschreiben_gleiches_bleibt_minmax_bleibt_wenn_passend() -> None:
    stunden = [st(0, 1.0), st(1, 2.0), st(2, 3.0), st(3, 4.0, "unveraendert")]
    vorhanden = {
        h(0): Vorhanden(mean=1.0),                       # gleich -> nicht schreiben
        h(1): Vorhanden(mean=7.0, min=1.0, max=9.0),     # neues Mittel liegt dazwischen -> Min/Max bleiben
        h(2): Vorhanden(mean=7.0, min=5.0, max=9.0),     # neues Mittel außerhalb -> Min/Max leer
        h(3): Vorhanden(mean=4.0, min=4.0, max=4.0),     # gleich
    }
    p = plan_mittel(stunden, vorhanden, MODUS_UEBERSCHREIBEN)
    assert p.zeilen == [{"start": h(1), "mean": 2.0, "min": 1.0, "max": 9.0},
                        {"start": h(2), "mean": 3.0, "min": None, "max": None}]
    assert (p.gleich, p.ueberschrieben, p.schon_da) == (2, 2, 0)


def test_mittel_minmax_umschliesst_das_mittel() -> None:
    p = plan_mittel([st(0, 5.0)], {}, MODUS_FEHLENDE, {h(0): (5.000001, 7.0)})
    assert p.zeilen[0]["min"] == 5.0 and p.zeilen[0]["max"] == 7.0


def test_mittel_unbrauchbare_werte() -> None:
    p = plan_mittel([st(0, float("nan")), st(1, float("inf")), st(2, None, "wert"), st(3, 1.0, "ausfall")],
                    {}, MODUS_FEHLENDE)
    assert p.zeilen == [] and p.luecken == 4
    with pytest.raises(ValueError):
        plan_mittel([], {}, "alles")


# ------------------------------------------------------------------ Min/Max aus Rohdaten

def roh(n: float, wert, text=None, status="wert"):
    return (h(n), wert, text, status)


def test_rohlauf_startwert_zaehlt_mit() -> None:
    lauf = RohLauf()
    punkte = [roh(-0.5, 10.0), roh(0.25, 12.0), roh(0.75, 8.0), roh(1.5, 9.0)]
    aus = lauf.stunden(punkte, h(-1), h(2))
    assert aus[h(0)] == (8.0, 12.0)      # 10 galt zu Stundenbeginn, liegt dazwischen
    assert aus[h(1)] == (8.0, 9.0)       # 8 galt zu Beginn der zweiten Stunde
    assert h(-1) not in aus              # Wert zu Beginn unbekannt


def test_rohlauf_startwert_bestimmt_minimum() -> None:
    aus = RohLauf().stunden([roh(-0.5, 1.0), roh(0.5, 5.0)], h(-1), h(1))
    assert aus[h(0)] == (1.0, 5.0)


def test_rohlauf_ausfall_beendet_den_wert_und_text_wird_uebergangen() -> None:
    lauf = RohLauf()
    punkte = [roh(-0.5, 10.0), roh(0.1, None, None, "ausfall"), roh(0.5, 3.0), roh(0.6, None, "abc"),
              roh(1.2, None, None, "keine_daten"), roh(1.5, 4.0), roh(2.5, 5.0)]
    aus = lauf.stunden(punkte, h(-1), h(3))
    assert aus[h(0)] == (3.0, 10.0)      # 10 galt bis zum Ausfall, danach 3
    assert aus[h(1)] == (4.0, 4.0)       # zu Beginn galt "abc", nicht mehr 3 (so rechnet auch HA), dann 4
    assert aus[h(2)] == (4.0, 5.0)


def test_rohlauf_stunde_ohne_eigene_rohzeile_kein_ergebnis() -> None:
    """Fehlen die Rohzeilen einer Stunde (gelöscht), ist der mitgeführte Wert kein Minimum/Maximum."""
    aus = RohLauf().stunden([roh(-0.5, 10.0), roh(2.5, 11.0)], h(-1), h(3))
    assert set(aus) == {h(2)}


def test_rohlauf_ueber_fenstergrenzen_wie_in_einem_stueck() -> None:
    zufall = random.Random(7)
    punkte = sorted((roh(zufall.uniform(-1, 30), zufall.choice([None, *range(20)])) for _ in range(300)),
                    key=lambda p: p[0])
    ganz = RohLauf().stunden(punkte, h(-1), h(30))
    lauf = RohLauf()
    stueck: dict = {}
    for a in range(-1, 30, 7):
        b = min(a + 7, 30)
        stueck.update(lauf.stunden([p for p in punkte if h(a) <= p[0] < h(b)], h(a), h(b)))
    assert stueck == ganz and len(ganz) > 20


def test_rohlauf_gegen_direkte_rechnung() -> None:
    zufall = random.Random(11)
    for _ in range(50):
        punkte = sorted((roh(zufall.uniform(0, 12), zufall.choice([None, None, *range(-5, 15)])) for _ in range(60)),
                        key=lambda p: p[0])
        aus = RohLauf().stunden(punkte, h(0), h(12))
        for n in range(12):
            davor = [p for p in punkte if p[0] < h(n)]
            drin = [p[1] for p in punkte if h(n) <= p[0] < h(n + 1) and p[1] is not None]
            werte = list(drin)
            if davor and davor[-1][1] is not None:
                werte.append(davor[-1][1])
            if davor and drin:
                assert aus[h(n)] == (min(werte), max(werte))
            else:
                assert h(n) not in aus


# ------------------------------------------------------------------ Zähler

def test_delta_wie_ha() -> None:
    assert delta(100.0, 105.0, True) == 5.0
    assert delta(100.0, 95.0, True) == -5.0          # Rückgang unter 10 %: negative Differenz
    assert delta(100.0, 89.9, True) == 89.9          # unter 90 %: neuer Zyklus ab 0
    assert delta(100.0, 2.0, False) == -98.0         # total: immer die Differenz
    assert delta(0.0, 0.0, True) == 0.0


def ha_reihe(staende: list[float], steigend: bool = True, start: float = 0.0) -> list[Vorhanden]:
    """Was HA selbst geschrieben hätte: Summe läuft mit den Stundenständen."""
    aus, s = [], start
    for i, w in enumerate(staende):
        if i:
            s += delta(staende[i - 1], w, steigend)
        aus.append(Vorhanden(state=w, sum=s))
    return aus


def test_summe_luecke_in_der_mitte_schliesst_ohne_abweichung() -> None:
    staende = [10.0, 11.0, 13.0, 13.0, 16.0, 20.0]
    ha = ha_reihe(staende, start=100.0)
    vorhanden = {h(0): ha[0], h(1): ha[1], h(5): ha[5]}          # Stunden 2–4 fehlen
    p = plan_summe([st(i, w) for i, w in enumerate(staende)], vorhanden, MODUS_FEHLENDE)
    assert p.abweichungen == []
    assert p.zeilen == [{"start": h(i), "state": staende[i], "sum": ha[i].sum} for i in (2, 3, 4)]
    assert p.schon_da == 3


def test_summe_vor_dem_ersten_ha_wert_rueckwaerts_verankert() -> None:
    """HA-DB neu aufgesetzt: HA zählt ab 0, die Historie davor hängt rückwärts daran (negative Summen)."""
    staende = [50.0, 52.0, 55.0, 60.0, 61.0]
    vorhanden = {h(3): Vorhanden(state=60.0, sum=0.0), h(4): Vorhanden(state=61.0, sum=1.0)}
    p = plan_summe([st(i, w) for i, w in enumerate(staende)], vorhanden, MODUS_FEHLENDE)
    assert [(z["start"], z["sum"]) for z in p.zeilen] == [(h(0), -10.0), (h(1), -8.0), (h(2), -5.0)]
    assert p.abweichungen == []


def test_summe_anker_ausserhalb_des_zeitraums() -> None:
    staende = [5.0, 6.0, 8.0]
    stunden = [st(i, w) for i, w in enumerate(staende)]
    p = plan_summe(stunden, {}, MODUS_FEHLENDE, vor=Vorhanden(state=4.0, sum=40.0))
    assert [z["sum"] for z in p.zeilen] == [41.0, 42.0, 44.0]
    p = plan_summe(stunden, {}, MODUS_FEHLENDE, nach=(h(3), Vorhanden(state=9.0, sum=0.5)))
    assert [z["sum"] for z in p.zeilen] == [-3.5, -2.5, -0.5]
    # beide Anker und sie passen zusammen
    p = plan_summe(stunden, {}, MODUS_FEHLENDE, vor=Vorhanden(state=4.0, sum=40.0),
                   nach=(h(3), Vorhanden(state=9.0, sum=45.0)))
    assert [z["sum"] for z in p.zeilen] == [41.0, 42.0, 44.0] and p.abweichungen == []


def test_summe_ohne_jeden_anker_beginnt_bei_null() -> None:
    p = plan_summe([st(0, 7.0), st(1, 9.0), st(2, None, "ausfall"), st(3, 12.0)], {}, MODUS_FEHLENDE)
    assert [(z["start"], z["state"], z["sum"]) for z in p.zeilen] == [(h(0), 7.0, 0.0), (h(1), 9.0, 2.0),
                                                                      (h(3), 12.0, 5.0)]
    assert p.luecken == 1


def test_summe_zaehler_reset_in_der_luecke() -> None:
    staende = [100.0, 104.0, 2.0, 5.0, 9.0]            # Reset zwischen Stunde 1 und 2
    ha = ha_reihe(staende)
    assert [v.sum for v in ha] == [0.0, 4.0, 6.0, 9.0, 13.0]
    vorhanden = {h(0): ha[0], h(4): ha[4]}
    p = plan_summe([st(i, w) for i, w in enumerate(staende)], vorhanden, MODUS_FEHLENDE)
    assert [z["sum"] for z in p.zeilen] == [4.0, 6.0, 9.0] and p.abweichungen == []
    # dasselbe rückwärts verankert
    p = plan_summe([st(i, w) for i, w in enumerate(staende)], {h(4): ha[4]}, MODUS_FEHLENDE)
    assert [z["sum"] for z in p.zeilen] == [0.0, 4.0, 6.0, 9.0]


def test_summe_abweichung_wird_gemeldet_und_nicht_geschrieben() -> None:
    """lzs kennt in der Lücke einen anderen Zuwachs als HA (z. B. Zählertausch): nur melden."""
    vorhanden = {h(0): Vorhanden(state=10.0, sum=0.0), h(3): Vorhanden(state=30.0, sum=5.0),
                 h(6): Vorhanden(state=33.0, sum=8.0)}
    stunden = [st(0, 10.0), st(1, 15.0), st(2, 25.0), st(3, 30.0), st(4, 31.0), st(5, 32.0), st(6, 33.0)]
    p = plan_summe(stunden, vorhanden, MODUS_FEHLENDE)
    assert len(p.abweichungen) == 1
    a = p.abweichungen[0]
    assert (a["von"], a["bis"], a["anschluss"], a["stunden"], a["geschrieben"]) == (h(1), h(3), h(3), 2, False)
    assert a["differenz"] == pytest.approx(15.0)
    # die zweite Lücke passt und wird geschrieben, die erste nicht
    assert [z["start"] for z in p.zeilen] == [h(4), h(5)]
    assert [z["sum"] for z in p.zeilen] == [6.0, 7.0]
    assert p.nicht_geschrieben == 2
    # auf Wunsch trotzdem schreiben
    p = plan_summe(stunden, vorhanden, MODUS_FEHLENDE, bei_abweichung=ABWEICHUNG_SCHREIBEN)
    assert [z["start"] for z in p.zeilen] == [h(1), h(2), h(4), h(5)]
    assert p.abweichungen[0]["geschrieben"] is True and p.nicht_geschrieben == 0


def test_summe_abweichung_am_anker_nach_dem_zeitraum() -> None:
    p = plan_summe([st(0, 11.0), st(1, 12.0)], {}, MODUS_FEHLENDE, vor=Vorhanden(state=10.0, sum=0.0),
                   nach=(h(2), Vorhanden(state=13.0, sum=99.0)))
    assert p.zeilen == [] and len(p.abweichungen) == 1 and p.nicht_geschrieben == 2


def test_summe_negative_staende_und_total() -> None:
    p = plan_summe([st(0, 5.0), st(1, -1.0), st(2, 6.0)], {}, MODUS_FEHLENDE)
    assert [z["start"] for z in p.zeilen] == [h(0), h(2)] and p.negativ == 1
    assert [z["sum"] for z in p.zeilen] == [0.0, 1.0]
    p = plan_summe([st(0, 5.0), st(1, -1.0), st(2, 6.0)], {}, MODUS_FEHLENDE, steigend=False)
    assert [z["sum"] for z in p.zeilen] == [0.0, -6.0, 1.0] and p.negativ == 0


def test_summe_vorhandene_zeile_ohne_summe_ist_kein_anker() -> None:
    vorhanden = {h(1): Vorhanden(mean=3.0)}
    p = plan_summe([st(0, 5.0), st(1, 6.0), st(2, 8.0)], vorhanden, MODUS_FEHLENDE)
    assert [(z["start"], z["sum"]) for z in p.zeilen] == [(h(0), 0.0), (h(2), 3.0)] and p.schon_da == 1


def test_summe_ueberschreiben_behaelt_nullpunkt_und_meldet_gleiches() -> None:
    staende = [10.0, 12.0, 15.0]
    ha = ha_reihe(staende, start=500.0)
    vorhanden = {h(i): v for i, v in enumerate(ha)}
    p = plan_summe([st(i, w) for i, w in enumerate(staende)], vorhanden, MODUS_UEBERSCHREIBEN)
    assert p.zeilen == [] and p.gleich == 3 and p.ueberschrieben == 0
    # ein abweichender Stand in lzs: nur diese Stunde und die Folgesummen ändern sich
    p = plan_summe([st(0, 10.0), st(1, 13.0), st(2, 15.0)], vorhanden, MODUS_UEBERSCHREIBEN)
    assert [(z["start"], z["state"], z["sum"]) for z in p.zeilen] == [(h(1), 13.0, 503.0)]
    assert p.gleich == 2 and p.ueberschrieben == 1


def test_summe_ueberschreiben_haengt_an_stehenbleibender_zeile() -> None:
    """Überschreiben mit HA-Zeile, für die lzs nichts hat: Sie bleibt und ist der Anker."""
    vorhanden = {h(0): Vorhanden(state=1.0, sum=70.0), h(1): Vorhanden(state=2.0, sum=71.0),
                 h(2): Vorhanden(state=4.0, sum=73.0)}
    stunden = [st(0, 1.5), st(1, 2.0), st(2, None, "ausfall")]
    p = plan_summe(stunden, vorhanden, MODUS_UEBERSCHREIBEN)
    assert [(z["start"], z["state"], z["sum"]) for z in p.zeilen] == [(h(0), 1.5, 70.5)]
    assert p.gleich == 1 and p.abweichungen == []


def test_summe_zufall_luecken_werden_exakt_gefuellt() -> None:
    """Aus einer vollständigen HA-Reihe beliebige Stunden entfernen: Der Export stellt sie exakt wieder her."""
    zufall = random.Random(2026)
    for lauf in range(300):
        steigend = zufall.random() < 0.7
        n = zufall.randint(1, 40)
        staende, w = [], zufall.uniform(0, 1000)
        for _ in range(n):
            r = zufall.random()
            if r < 0.08:
                w = zufall.uniform(0, 3)                 # Reset
            elif r < 0.15:
                w = w * zufall.uniform(0.92, 1.0)        # kleiner Rückgang
            elif r < 0.4:
                pass                                      # unverändert
            else:
                w += zufall.uniform(0, 20)
            staende.append(w)
        ha = ha_reihe(staende, steigend, start=zufall.uniform(-50, 5000))
        da = {i for i in range(n) if zufall.random() < 0.5}
        vor = nach = None
        if zufall.random() < 0.5:
            vor_stand = zufall.uniform(0, 1000)
            vor = Vorhanden(state=vor_stand, sum=ha[0].sum - delta(vor_stand, staende[0], steigend))
        if zufall.random() < 0.5:
            nach_stand = staende[-1] + zufall.uniform(0, 5)
            nach = (h(n), Vorhanden(state=nach_stand, sum=ha[-1].sum + delta(staende[-1], nach_stand, steigend)))
        vorhanden = {h(i): ha[i] for i in da}
        p = plan_summe([st(i, s) for i, s in enumerate(staende)], vorhanden, MODUS_FEHLENDE, steigend=steigend,
                       vor=vor, nach=nach, unsicher_erlaubt=True)
        assert p.abweichungen == [], lauf
        assert {z["start"] for z in p.zeilen} == {h(i) for i in range(n) if i not in da}, lauf
        if da or vor or nach:
            for z in p.zeilen:
                i = int((z["start"] - T0) / H)
                assert z["state"] == staende[i] and nah(z["sum"], ha[i].sum), (lauf, i)
        else:
            # ohne jeden Anker: gleiche Zuwächse, Nullpunkt 0
            assert p.zeilen[0]["sum"] == 0.0
            for a, b in zip(p.zeilen, p.zeilen[1:]):
                i = int((b["start"] - T0) / H)
                assert nah(b["sum"] - a["sum"], ha[i].sum - ha[i - 1].sum), (lauf, i)


def test_summe_zufall_zweiter_lauf_schreibt_nichts() -> None:
    """Nach dem Schreiben sind die Zeilen vorhanden: Ein zweiter Lauf (beide Modi) ändert nichts mehr."""
    zufall = random.Random(5)
    for lauf in range(200):
        n = zufall.randint(1, 30)
        staende, w = [], zufall.uniform(0, 100)
        for _ in range(n):
            w = zufall.uniform(0, 2) if zufall.random() < 0.1 else w + zufall.uniform(0, 9)
            staende.append(w)
        ha = ha_reihe(staende, start=12.5)
        vorhanden = {h(i): ha[i] for i in range(n) if zufall.random() < 0.4}
        stunden = [st(i, s) for i, s in enumerate(staende)]
        p = plan_summe(stunden, vorhanden, MODUS_FEHLENDE, unsicher_erlaubt=True)
        for z in p.zeilen:
            vorhanden[z["start"]] = Vorhanden(state=z["state"], sum=z["sum"])
        for modus in (MODUS_FEHLENDE, MODUS_UEBERSCHREIBEN):
            p2 = plan_summe(stunden, vorhanden, modus, unsicher_erlaubt=True)
            assert p2.zeilen == [] and p2.abweichungen == [], (lauf, modus)


def test_summe_haeufige_ruecksprunge_gelten_als_unsicher() -> None:
    """Stündlich zurückspringender Zähler: aus Stundenständen nicht nachzurechnen -> nichts schreiben."""
    stunden = [st(i, w) for i, w in enumerate([5.0, 4.0, 6.0, 3.0, 7.0, 2.0, 8.0])]
    p = plan_summe(stunden, {}, MODUS_FEHLENDE)
    assert p.unsicher and p.zeilen == [] and p.ruecksprunge == 3
    p = plan_summe(stunden, {}, MODUS_FEHLENDE, unsicher_erlaubt=True)
    assert not p.unsicher and len(p.zeilen) == 7
    # total (darf fallen) ist davon nicht betroffen
    assert len(plan_summe(stunden, {}, MODUS_FEHLENDE, steigend=False).zeilen) == 7
    # Tageszähler: ein Rücksprung je 24 Stunden ist in Ordnung, auch über viele Tage
    tage = [st(i, float(i % 24) + 1.0) for i in range(24 * 20)]
    p = plan_summe(tage, {}, MODUS_FEHLENDE)
    assert not p.unsicher and p.ruecksprunge == 19 and len(p.zeilen) == 480
    # zwei Rückgänge in kurzer Reihe: noch kein Muster
    p = plan_summe([st(i, w) for i, w in enumerate([5.0, 1.0, 2.0, 1.0, 3.0])], {}, MODUS_FEHLENDE)
    assert not p.unsicher and len(p.zeilen) == 5


def test_summe_offenes_ende_wird_zurueckgestellt() -> None:
    """HA führt den Zähler weiter, hat danach aber keine Zeile: Stunden am Ende nicht schreiben."""
    stunden = [st(0, 10.0), st(1, 11.0), st(2, 13.0), st(3, 14.0)]
    vorhanden = {h(1): Vorhanden(state=11.0, sum=1.0)}
    p = plan_summe(stunden, vorhanden, MODUS_FEHLENDE, offenes_ende=False)
    assert [(z["start"], z["sum"]) for z in p.zeilen] == [(h(0), 0.0)] and p.ohne_anschluss == 2
    # ganz ohne HA-Zeile: alles zurückgestellt
    p = plan_summe(stunden, {}, MODUS_FEHLENDE, offenes_ende=False)
    assert p.zeilen == [] and p.ohne_anschluss == 4
    # mit HA-Zeile danach: alles schließt an
    p = plan_summe(stunden, vorhanden, MODUS_FEHLENDE, offenes_ende=False,
                   nach=(h(4), Vorhanden(state=15.0, sum=5.0)))
    assert [z["sum"] for z in p.zeilen] == [0.0, 3.0, 4.0] and p.ohne_anschluss == 0


def test_summe_falsche_angaben() -> None:
    with pytest.raises(ValueError):
        plan_summe([], {}, "x")
    with pytest.raises(ValueError):
        plan_summe([], {}, MODUS_FEHLENDE, bei_abweichung="x")


# ------------------------------------------------------------------ Nachlauf

def test_ohne_nachlauf() -> None:
    stunden = [st(0, 1.0), st(1, 1.0, "unveraendert"), st(2, 2.0), st(3, 2.0, "unveraendert"),
               st(4, None, "keine_daten"), st(5, 2.0, "unveraendert")]
    rest, weg = ohne_nachlauf(stunden)
    assert rest == stunden[:3] and weg == 2
    assert ohne_nachlauf([st(0, 1.0, "unveraendert")]) == ([], 1)
    assert ohne_nachlauf(stunden[:3]) == (stunden[:3], 0)
