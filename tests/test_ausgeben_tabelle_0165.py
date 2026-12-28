"""Rechenteil des Exports, Fall für Fall (0.1.65).

Die Fehlerprobe (tests_extern/mutation) baute in jede Zeile von ausgeben_logik.py einen Fehler ein: Knapp jeder fünfte fiel keinem Test
auf, meist in Bedingungen aus mehreren Teilen. Hier steht deshalb je Teil ein Fall, in dem es genau auf ihn ankommt.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import math

import pytest

from custom_components.lzs import ausgeben_logik as al
from custom_components.lzs.ausgeben_logik import (
    MODUS_FEHLENDE,
    MODUS_UEBERSCHREIBEN,
    RohLauf,
    RohZuwachs,
    Stunde,
    Vorhanden,
    einordnen,
    plan_mittel,
    plan_summe,
)

T0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
NAN, INF = math.nan, math.inf


def h(n: float) -> datetime:
    return T0 + n * timedelta(hours=1)


# ------------------------------------------------------------------ Kleinteile

def test_stundengrenzen() -> None:
    assert al.stunde_auf(h(10)) == h(10), "eine volle Stunde bleibt, wo sie ist"
    assert al.stunde_auf(h(10) + timedelta(microseconds=1)) == al.stunde_auf(h(10.999)) == h(11)
    assert al.stunde_ab(h(11) - timedelta(microseconds=1)) == al.stunde_ab(h(10)) == h(10)


@pytest.mark.parametrize("summe, stand, gut", [(1.0, 2.0, True), (0, 0, True), (None, 2.0, False), (1.0, None, False), (NAN, 2.0, False), (1.0, NAN, False),
                                               (INF, 2.0, False), (1.0, -INF, False), (True, 2.0, False), (1.0, False, False), ("1", 2.0, False)])
def test_anker_braucht_summe_und_stand(summe, stand, gut) -> None:
    assert Vorhanden(sum=summe, state=stand).anker is gut


@pytest.mark.parametrize("wert, status, gut", [
    (1.5, "wert", True), (0, "wert", True), (1.5, "unveraendert", True), (1.5, "ausfall", False), (1.5, "keine_daten", False), (None, "wert", False),
    (None, "unveraendert", False), (NAN, "wert", False), (INF, "unveraendert", False), (True, "wert", False), ("1.5", "wert", False)])
def test_brauchbar_ist_eine_stunde_nur_mit_zahl_und_gueltigem_status(wert, status, gut) -> None:
    assert al.brauchbar(Stunde(h(0), wert, status)) is gut


@pytest.mark.parametrize("a, b, gleich", [(0.0, 1e-6, True), (0.0, 1.1e-6, False), (1e6, 1e6 + 9e-4, True), (1e6, 1e6 + 1.1e-3, False), (-1e6, -1e6 - 9e-4, True),
                                          (5.0, -5.0, False), (5.0, 5.0, True), (3, 3.0000005, True)])
def test_nah_erlaubt_nur_rechenungenauigkeit(a, b, gleich) -> None:
    assert al.nah(a, b) is al.nah(b, a) is gleich


@pytest.mark.parametrize("a, b, gleich", [(None, None, True), (None, 1.0, False), (1.0, None, False), (0.0, None, False), (None, 0.0, False), (1.0, 1.0, True), (1.0, 2.0, False)])
def test_gleich_unterscheidet_leer_von_null(a, b, gleich) -> None:
    assert al._gleich(a, b) is gleich


# ------------------------------------------------------------------ Einordnen

SUMME, MITTEL = {"summe": True, "mittel": False, "kreis": False, "einheit": "kWh"}, {"summe": False, "mittel": True, "kreis": False, "einheit": "W"}


def ein(**k):
    return einordnen(**{**dict(meta=None, state_class="measurement", einheit_zustand="W", entitaet_vorhanden=True, lzs_art="mittel", lzs_einheit="W", neu_anlegen=True), **k})


def zaehler(**k):
    return ein(**{**dict(lzs_art="letzter", lzs_einheit="kWh", einheit_zustand="kWh", state_class="total_increasing"), **k})


def logbuch(sc, einheit="kWh", **k) -> dict:
    return {"state_class": sc, "einheit": einheit, **k}


def test_was_die_entitaet_selbst_sagt_geht_vor_dem_logbuch() -> None:
    """Das Logbuch springt nur ein, wenn die Entität fehlt: Es kann älter sein als ihr heutiger Stand."""
    e = zaehler(meta=SUMME, gemerkt=logbuch("total"))
    assert (e.art, e.steigend, e.quelle, e.hinweis) == ("summe", True, "ha_statistik", None)
    e = zaehler(meta=SUMME, state_class="total", gemerkt=logbuch("total_increasing"))
    assert (e.art, e.steigend) == ("summe", False)
    # Zustand gerade unklar, die state_class steht aber da
    e = ein(zustand_unklar=True, gemerkt=logbuch("total", "W"))
    assert (e.art, e.quelle, e.neu) == ("mittel", "ha_entitaet", True)
    e = ein(meta=MITTEL, state_class=None, gemerkt=logbuch("total", "W"))
    assert (e.art, e.quelle, e.hinweis) == ("mittel", "ha_statistik", None), "für Messwerte ist die Zählerart ohne Bedeutung"


def test_vorhandene_summe_ohne_entitaet_nimmt_die_zaehlerart_aus_dem_logbuch() -> None:
    def z(**k):
        return zaehler(meta=SUMME, state_class=None, entitaet_vorhanden=False, **k)

    assert (z(gemerkt=logbuch("total")).steigend, z(gemerkt=logbuch("total_increasing")).steigend) == (False, True)
    assert z(gemerkt=logbuch("total_increasing")).hinweis is None
    for falsch in (logbuch("total", "m³"), logbuch("measurement"), logbuch(None)):
        e = z(gemerkt=falsch)
        assert e.art is None and "widersprüchlich" in e.grund and (falsch["einheit"] in e.grund) and (falsch["state_class"] or "keine") in e.grund
        assert z(gemerkt=falsch, art_unbekannt="messwert").art is None, "nur die Vorgabe zaehler entscheidet das"
        e = z(gemerkt=falsch, art_unbekannt="zaehler")
        assert (e.art, e.steigend, e.neu) == ("summe", True, False) and "Vorgabe" in e.hinweis
    e = z(gemerkt=None)
    assert (e.art, e.steigend) == ("summe", True) and "Zählerart unbekannt" in e.hinweis


@pytest.mark.parametrize("vorhanden, wo", [(False, "gibt es in HA nicht"), (True, "nicht verfügbar")])
def test_neue_statistik_nach_dem_logbuch_oder_der_vorgabe(vorhanden, wo) -> None:
    def n(**k):
        return ein(**{**dict(state_class=None, einheit_zustand=None, entitaet_vorhanden=vorhanden, zustand_unklar=True), **k})

    e = n(gemerkt=logbuch("measurement", "W", device_class="power"))
    assert (e.art, e.neu, e.einheit, e.quelle, e.device_class, e.hinweis) == ("mittel", True, "W", "lzs_logbuch", "power", None)
    assert n(gemerkt=logbuch("measurement", "W", device_class="power"), device_class="energy").device_class == "energy", "die Entität geht vor"
    assert n(gemerkt=logbuch("measurement", "W")).device_class is None
    e = n(gemerkt=logbuch("total_increasing", "kWh"), lzs_art="letzter", lzs_einheit="kWh")
    assert (e.art, e.steigend, e.quelle) == ("summe", True, "lzs_logbuch")
    assert (e.hinweis is None) is vorhanden, "der Hinweis zur Summe ab 0 gilt nur, wenn HA die Entität gar nicht kennt"
    e = n(gemerkt=logbuch("total", "kWh"), lzs_art="letzter", lzs_einheit="kWh")
    assert not e.steigend and "Rücksetzungen über last_reset" in e.hinweis and ("lzs-Logbuch" in e.hinweis) is (not vorhanden)
    assert e.hinweis.startswith("Zähler ohne Entität") is (not vorhanden) and ("weiter: dann" in e.hinweis) is (not vorhanden)
    e = n(gemerkt=logbuch("measurement_angle", "°"), lzs_einheit="°")
    assert e.art is None and "Kreismittel" in e.grund
    # ohne Art: überspringen, mit Begründung – oder die Vorgabe
    e = n(gemerkt=logbuch(None, "W"))
    assert e.art is None and wo in e.grund and "laut lzs-Logbuch hatte sie" in e.grund and "keine" in e.grund
    e = n(gemerkt=None)
    assert e.art is None and wo in e.grund and "kennt sie nicht" in e.grund
    e = n(gemerkt=logbuch(None, "W", device_class="power"), art_unbekannt="messwert", lzs_einheit="W")
    assert (e.art, e.einheit, e.quelle, e.device_class) == ("mittel", "W", "vorgabe", "power")
    assert n(gemerkt=logbuch(None, "W", device_class="power"), art_unbekannt="messwert", device_class="energy").device_class == "energy"
    e = n(gemerkt=logbuch(None, "MW"), art_unbekannt="messwert", lzs_einheit="W")
    assert e.art is None and "MW" in e.grund, "die Einheit des Logbuchs zählt, nicht die von lzs"
    e = n(gemerkt=None, art_unbekannt="zaehler", lzs_art="letzter", lzs_einheit="kWh")
    assert (e.art, e.steigend, e.einheit, e.quelle, e.device_class) == ("summe", True, "kWh", "vorgabe", None)
    assert ("Vorgabe art_unbekannt" in (e.hinweis or "")) is (not vorhanden)


def test_nicht_exportierbar_mit_dem_richtigen_grund() -> None:
    assert "Kreismittel" in ein(meta={**MITTEL, "kreis": True}).grund
    assert "weder Mittel noch Summe" in ein(meta={**MITTEL, "mittel": False}).grund
    assert ein(meta={**SUMME, "mittel": True}, lzs_art="letzter", lzs_einheit="kWh").art == "summe"
    for neu in (True, False):
        e = ein(domain="switch", neu_anlegen=neu)
        assert e.kein_ziel and e.art is None and "switch" in e.grund
    e = ein(neu_anlegen=False)
    assert not e.kein_ziel and "neu_anlegen" in e.grund
    assert "state_class fehlt" in ein(state_class=None).grund and "Kreismittel" in ein(state_class="measurement_angle").grund
    e = ein(lzs_einheit=None)
    assert "(keine)" in e.grund and "(W)" in e.grund
    assert "Zählerstand je Stunde fehlt" in zaehler(lzs_art="mittel").grund and "kein Stundenmittel" in ein(lzs_art="letzter").grund
    with pytest.raises(ValueError, match="art_unbekannt"):
        ein(art_unbekannt="raten")


def test_last_reset_sperrt_nur_die_summe_eines_total() -> None:
    assert zaehler(state_class="total", last_reset=True).grund == al.GRUND_LAST_RESET
    assert zaehler(state_class="total", last_reset=False).art == "summe"
    assert zaehler(state_class="total_increasing", last_reset=True).art == "summe"
    e = ein(meta=MITTEL, state_class="total", last_reset=True)
    assert (e.art, e.hinweis) == ("mittel", None), "geschrieben wird das Mittel, dafür ist last_reset ohne Bedeutung"


def test_einheitenklasse_nur_fuer_neue_statistik() -> None:
    assert ein(device_class="power").device_class == "power" and ein(meta=MITTEL, device_class="power").device_class is None


# ------------------------------------------------------------------ Messwerte

def mittel(alt: Vorhanden | None, wert: float = 3.0, status: str = "wert", **k):
    p = plan_mittel([Stunde(h(1), wert, status)], {} if alt is None else {h(1): alt}, k.pop("modus", MODUS_UEBERSCHREIBEN), **k)
    z = p.zeilen[0] if p.zeilen else None
    return p, None if z is None else (z["mean"], z["min"], z["max"])


@pytest.mark.parametrize("alt, k, soll", [
    # Minimum und Maximum von HA bleiben, wenn das neue Mittel dazwischen liegt (Grenzen eingeschlossen)
    (Vorhanden(mean=9.0, min=1.0, max=5.0), {}, (3.0, 1.0, 5.0)), (Vorhanden(mean=9.0, min=3.0, max=5.0), {}, (3.0, 3.0, 5.0)),
    (Vorhanden(mean=9.0, min=1.0, max=3.0), {}, (3.0, 1.0, 3.0)), (Vorhanden(mean=9.0, min=3.1, max=5.0), {}, (3.0, None, None)),
    (Vorhanden(mean=9.0, min=1.0, max=2.9), {}, (3.0, None, None)), (Vorhanden(mean=9.0, min=None, max=5.0), {}, (3.0, None, None)),
    (Vorhanden(mean=9.0, min=1.0, max=None), {}, (3.0, None, None)), (Vorhanden(mean=9.0, min=NAN, max=5.0), {}, (3.0, None, None)),
    # ... einer anderen Entität nur, wenn dort schon dasselbe Mittel steht
    (Vorhanden(mean=9.0, min=1.0, max=5.0), {"fremd": True}, (3.0, None, None)), (Vorhanden(mean=None, min=1.0, max=5.0), {"fremd": True}, (3.0, None, None)),
    (Vorhanden(mean=None, min=1.0, max=5.0), {}, (3.0, 1.0, 5.0)),
    # aus Rohdaten: zählt vor den alten Grenzen und wird nötigenfalls geweitet
    (Vorhanden(mean=9.0, min=1.0, max=5.0), {"minmax": {h(1): (2.0, 4.0)}}, (3.0, 2.0, 4.0)), (None, {"minmax": {h(1): (3.5, 4.0)}}, (3.0, 3.0, 4.0)),
    (None, {"minmax": {h(1): (2.0, 2.5)}}, (3.0, 2.0, 3.0)), (None, {"minmax": {h(2): (2.0, 4.0)}}, (3.0, None, None)),
    (None, {"minmax": {h(1): (2.0, 4.0)}, "mittel": {h(1): 2.5}}, (2.5, 2.0, 4.0)),
    # ohne neuen Wert in der Stunde gab es keinen anderen
    (None, {"status": "unveraendert"}, (3.0, 3.0, 3.0)), (Vorhanden(mean=9.0, min=1.0, max=5.0), {"status": "unveraendert", "mittel": {h(1): 2.5}}, (3.0, 3.0, 3.0)),
])
def test_minimum_und_maximum(alt, k, soll) -> None:
    p, ist = mittel(alt, **k)
    assert ist == soll and (p.ueberschrieben, p.gleich) == (int(alt is not None), 0)
    assert (p.ohne_minmax, p.mit_minmax) == ((1, 0) if soll[1] is None else (0, 1))


@pytest.mark.parametrize("alt, k, gleich", [
    (Vorhanden(mean=3.0, min=1.0, max=5.0), {}, True), (Vorhanden(mean=3.0, min=1.0, max=5.0), {"fremd": True}, True), (Vorhanden(mean=3.0, min=None, max=None), {}, True),
    (Vorhanden(mean=3.0, min=2.0, max=4.0), {"minmax": {h(1): (2.0, 4.0)}}, True), (Vorhanden(mean=3.0, min=1.0, max=4.0), {"minmax": {h(1): (2.0, 4.0)}}, False),
    (Vorhanden(mean=3.0, min=2.0, max=5.0), {"minmax": {h(1): (2.0, 4.0)}}, False), (Vorhanden(mean=3.0, min=None, max=4.0), {"minmax": {h(1): (2.0, 4.0)}}, False),
    (Vorhanden(mean=3.0, min=2.0, max=None), {"minmax": {h(1): (2.0, 4.0)}}, False), (Vorhanden(mean=None, min=1.0, max=5.0), {}, False),
    (Vorhanden(mean=3.1, min=1.0, max=5.0), {}, False), (Vorhanden(mean=3.0, min=None, max=5.0), {}, False), (Vorhanden(mean=3.0, min=3.0, max=3.0), {"status": "unveraendert"}, True)])
def test_gleiche_zeilen_werden_nicht_noch_einmal_geschrieben(alt, k, gleich) -> None:
    p, ist = mittel(alt, **k)
    assert (p.gleich, p.ueberschrieben, ist is None) == ((1, 0, True) if gleich else (0, 1, False))


def test_vorhandenes_bleibt_im_modus_fehlende() -> None:
    p, ist = mittel(Vorhanden(mean=9.0), modus=MODUS_FEHLENDE)
    assert ist is None and (p.schon_da, p.gleich, p.ueberschrieben) == (1, 0, 0)
    p, ist = mittel(None, modus=MODUS_FEHLENDE)
    assert ist == (3.0, None, None) and (p.schon_da, p.ueberschrieben) == (0, 0)
    p, ist = mittel(None, wert=None)
    assert ist is None and p.luecken == 1


# ------------------------------------------------------------------ Rohdaten: welche Strecken, was galt über eine Lücke hinweg?

def test_rohstrecken_reichen_bis_zum_letzten_wert_davor() -> None:
    def r(noetig, mit, ab=0.0, sprung=2):
        return [((a - T0) / timedelta(hours=1), (b - T0) / timedelta(hours=1)) for a, b in
                al.rohstrecken([h(x) for x in noetig], [h(x) for x in mit], h(ab), timedelta(hours=sprung))]

    assert r([10], [9, 10]) == [(9, 11)] and r([10], [4, 10]) == [(4, 11)], "der Wert zu Stundenbeginn stammt aus der letzten Stunde mit einem Wert"
    assert r([10], [4, 10], ab=5) == [(9, 11)], "davor sind die Rohdaten schon gelöscht: von dort kommt nichts mehr"
    assert r([10], [4, 10], ab=4) == [(4, 11)] and r([10], [10]) == [(9, 11)]
    assert r([10, 12], [10, 12]) == [(9, 13)] and r([10, 20], [9, 10, 19, 20]) == [(9, 11), (19, 21)]
    assert r([10, 14], [9, 10, 13, 14], sprung=2) == [(9, 15)] and r([10, 15], [9, 10, 14, 15], sprung=2) == [(9, 11), (14, 16)]


W, K = "wert", "keine_daten"


def lauf(luecken, *fenster):
    """Mehrere Abfragefenster hintereinander; je Fenster (von, bis, Zeilen, nächste Zeile). Ergebnis: Stunde -> (Mittel, Minimum, Maximum)."""
    r, aus = RohLauf([(h(a), h(b)) for a, b in luecken]), {}
    for von, bis, zeilen, naechste in fenster:
        punkte = [(h(t), w, None, s) for t, w, s in zeilen]
        aus.update(r.stunden(punkte, h(von), h(bis), None if naechste is None else (h(naechste[0]), naechste[1], None, naechste[2])))
    return {round((t - T0) / timedelta(hours=1)): (round(r.mittel[t], 6), *mm) for t, mm in aus.items()}


def test_wert_gilt_ueber_eine_luecke_weiter_nur_ab_ihrem_ende() -> None:
    """Die Lücke beginnt in einem Fenster und endet im nächsten: Dort gilt der alte Wert ab dem Ende der Lücke, nicht ab dem Beginn des Fensters."""
    erst = (0, 6, [(0.5, 10.0, W), (5.5, None, K)], None)
    ist = lauf([(5.5, 7.5)], erst, (6, 12, [(8.5, 20.0, W)], None))
    assert ist == {7: (10.0, 10.0, 10.0), 8: (15.0, 10.0, 20.0)}, "Stunde 6 liegt ganz in der Lücke, in Stunde 7 galt der alte Wert ab halb"
    # die Zeile danach kam gleich beim Anlaufen, brachte denselben Wert oder ist wieder eine Lücke: dann gilt der alte Wert nicht weiter
    assert lauf([(5.5, 7.5)], erst, (6, 12, [(7.75, 20.0, W)], None)) == {7: (20.0, 20.0, 20.0)}
    assert lauf([(5.5, 7.5)], erst, (6, 12, [(7.76, 20.0, W)], None))[7][1:] == (10.0, 20.0)
    assert lauf([(5.5, 7.5)], erst, (6, 12, [(8.5, 10.0, W)], None)) == {8: (10.0, 10.0, 10.0)}
    assert lauf([(5.5, 7.5), (8.5, 9.0)], erst, (6, 12, [(8.5, None, K), (10.5, 20.0, W)], None)).get(7) is None


def test_luecke_ganz_im_fenster() -> None:
    zeilen = [(0.5, 10.0, W), (2.25, None, K), (4.5, 20.0, W)]
    ist = lauf([(2.25, 2.75)], (0, 6, zeilen, None))
    assert ist == {4: (15.0, 10.0, 20.0)}, "galt durchgehend: In Stunde 2 kam keine eigene Zeile, sie bleibt „unverändert“"
    assert lauf([], (0, 6, zeilen, None)) == {4: (20.0, 20.0, 20.0)}, "ohne bekanntes Ende der Lücke gilt der alte Wert danach nicht mehr"


def test_offene_luecke_fragt_nur_nach_wenn_die_letzte_zeile_eine_luecke_ist() -> None:
    r = RohLauf([(h(2), h(5))])
    def zeile(t, w, s):
        return (h(t), w, None, s)
    assert r.offene_luecke([]) is None and r.offene_luecke([zeile(1, 5.0, W), zeile(2, None, K)]) == h(5)
    assert r.offene_luecke([zeile(2, None, K), zeile(3, 5.0, W)]) is None, "nach der Lücke kam schon ein Wert"
    assert r.offene_luecke([zeile(1.9, None, K)]) is None and r.offene_luecke([zeile(5, None, K)]) is None and r.offene_luecke([zeile(4.9, None, K)]) == h(5)
    # die nächste Zeile hinter dem Fenster entscheidet
    zeilen = [(0.5, 10.0, W), (1.5, 12.0, W), (1.7, None, K)]
    assert lauf([(1.7, 1.9)], (0, 2, zeilen, (4.0, 20.0, W)))[1] == (11.0, 10.0, 12.0), "galt weiter: die Stunde zählt bis zu ihrem Ende"
    assert lauf([(1.7, 1.9)], (0, 2, zeilen, (4.0, 12.0, W)))[1][0] == pytest.approx((10.0 * 6 + 12.0 * 3) / 9), "galt nicht weiter: nur bis zur Lücke"


# ------------------------------------------------------------------ Zähler: Zuwachs, Rücksprung

@pytest.mark.parametrize("alt, neu, steigend, soll", [
    (100.0, 105.0, True, 5.0), (100.0, 95.0, True, -5.0), (100.0, 90.0, True, -10.0), (100.0, 89.9, True, 89.9), (100.0, 0.0, True, 0.0),
    (100.0, 89.9, False, -10.1), (100.0, 0.0, False, -100.0), (-10.0, -20.0, False, -10.0), (0.0, 3.0, True, 3.0)])
def test_zuwachs_wie_ha(alt, neu, steigend, soll) -> None:
    assert al.delta(alt, neu, steigend) == pytest.approx(soll)


@pytest.mark.parametrize("alt, neu, soll", [(10.0, 0.0, True), (10.0, 1.0, True), (10.0, 1.01, False), (10.0, -0.1, False), (0.0, 0.0, False), (-5.0, 0.0, False), (-5.0, -0.2, False)])
def test_sprung_auf_nahe_null(alt, neu, soll) -> None:
    """Ein Zähler, der bei 0 ruht, wird nicht laufend zurückgesetzt."""
    assert al.auf_null(alt, neu) is soll


def zuwachs(zeilen, von=0, bis=4, steigend=True, r=None):
    r = r or RohZuwachs(steigend)
    aus = r.stunden([(h(t), w, x, s) for t, w, x, s in zeilen], h(von), h(bis))
    return {round((t - T0) / timedelta(hours=1)): z for t, z in aus.items()}, {round((t - T0) / timedelta(hours=1)): n for t, n in r.auf_null.items()}


def test_zuwachs_aus_jedem_einzelnen_wert() -> None:
    erst = [(0.2, 100.0, None, W), (1.2, 0.0, None, W), (1.5, 30.0, None, W), (1.9, 105.0, None, W)]
    assert zuwachs(erst) == ({1: (100.0, 105.0, 105.0), 2: (105.0, 105.0, 0.0), 3: (105.0, 105.0, 0.0)}, {1: 1}), "Stunde 0: der Stand davor ist unbekannt"
    # Text und negative Stände übergeht HA, der Stand gilt weiter
    dazu = [(1.3, None, "Störung", W), (2.5, -3.0, None, W), (3.5, None, "aus", W)]
    assert zuwachs(sorted(erst + dazu)) == zuwachs(erst)
    # ... ein total darf dagegen unter 0 liegen
    assert zuwachs([(0.2, 5.0, None, W), (1.5, -3.0, None, W)], steigend=False)[0][1] == (5.0, -3.0, -8.0)
    # Ausfall und fehlende Daten: für diese Stunde weiß niemand den Zuwachs, danach erst wieder ab dem nächsten Stand
    for status in ("ausfall", K):
        ist, _ = zuwachs(sorted(erst + [(2.5, None, None, status), (2.6, 107.0, None, W)]))
        assert ist == {1: (100.0, 105.0, 105.0), 3: (107.0, 107.0, 0.0)}


def test_zuwachs_ueber_fenster_hinweg() -> None:
    zeilen = [(0.2, 100.0, None, W), (1.2, 104.0, None, W), (2.7, 110.0, None, W), (3.5, 111.0, None, W)]
    ganz, _ = zuwachs(zeilen)
    r = RohZuwachs()
    teile = {}
    for von in range(4):
        teile.update(zuwachs([z for z in zeilen if von <= z[0] < von + 1], von, von + 1, r=r)[0])
    assert teile == ganz == {1: (100.0, 104.0, 4.0), 2: (104.0, 110.0, 6.0), 3: (110.0, 111.0, 1.0)}
    # Zeilen aus der Zeit vor dem Fenster zählen als Stand davor, nicht als Zuwachs
    assert zuwachs(zeilen, 2, 4)[0] == {2: (104.0, 110.0, 6.0), 3: (110.0, 111.0, 1.0)}


def test_fuer_welche_stunden_die_rohdaten_noetig_sind() -> None:
    def r(stunden, da=(), modus=MODUS_FEHLENDE, vor=None, nach=None):
        aus, vorher = al.rohstunden([h(x) for x in stunden], {h(x): v for x, v in dict(da).items()}, modus, vor, None if nach is None else (h(nach[0]), nach[1]))
        return [round((x - T0) / timedelta(hours=1)) for x in aus], None if vorher is None else round((vorher - T0) / timedelta(hours=1))

    a, ohne = Vorhanden(sum=1.0, state=1.0), Vorhanden(mean=1.0)
    assert r([1, 2, 3, 4]) == ([1, 2, 3, 4], None)
    assert r([1, 2, 3, 4], {2: a, 3: a, 4: a}) == ([1, 2], None), "die geschriebene Stunde und die danach"
    assert r([1, 2, 3, 4], {1: a, 2: a, 4: a}) == ([3, 4], 2), "dazu die Stunde des Stands davor"
    assert r([1, 2], {1: a, 2: a}) == ([], None) and r([1, 2], {1: a, 2: a}, MODUS_UEBERSCHREIBEN) == ([1, 2], None)
    assert r([5], {}, vor=Vorhanden(sum=1.0, state=1.0, zeit=h(1))) == ([5], 1)
    assert r([5], {}, vor=Vorhanden(mean=1.0, zeit=h(1))) == ([5], None), "ohne Summe und Stand ist sie kein Anker"
    assert r([5], {}, vor=a) == ([5], None), "ohne Zeit auch nicht"
    assert r([5], {}, nach=(9, a)) == ([5, 9], None) and r([5], {}, nach=(9, ohne)) == ([5], None)
    assert r([5], {3: ohne, 7: ohne}) == ([5], None)


# ------------------------------------------------------------------ Zähler: die fortlaufende Summe

def summe(lzs: dict, ha: dict | None = None, modus: str = MODUS_FEHLENDE, **k):
    """lzs: Stunde -> Stand, ha: Stunde -> (Stand, Summe) oder fertige Zeile. Ergebnis: Plan und Stunde -> (Stand, Summe)."""
    def zeile(v):
        return v if isinstance(v, Vorhanden) else Vorhanden(state=v[0], sum=v[1])
    if k.get("nach") is not None:
        k["nach"] = (h(k["nach"][0]), zeile(k["nach"][1]))
    if k.get("zuwachs") is not None:
        k["zuwachs"] = {h(t): z for t, z in k["zuwachs"].items()}
    p = plan_summe([Stunde(h(t), s, "wert") for t, s in sorted(lzs.items())], {h(t): zeile(v) for t, v in (ha or {}).items()}, modus, **k)
    return p, {round((z["start"] - T0) / timedelta(hours=1)): (z["state"], round(z["sum"], 6)) for z in p.zeilen}


def vor(stand, summe_, t=None) -> Vorhanden:
    return Vorhanden(state=stand, sum=summe_, zeit=None if t is None else h(t))


def test_genauer_zuwachs_aus_den_rohdaten_nur_wenn_er_genau_passt() -> None:
    """100 → 0 → 30 → 105 in einer Stunde: Die Stundenstände sagen +5, die Rohdaten +105."""
    def neu(zuwachs, lzs=None, vorher=vor(100.0, 10.0, 0)):
        return summe(lzs or {1: 105.0}, vor=vorher, zuwachs=zuwachs)[1]

    assert neu(None) == {1: (105.0, 15.0)} and neu({1: (100.0, 105.0, 105.0)}) == {1: (105.0, 115.0)}
    assert neu({1: (100.0, 104.0, 104.0)}) == {1: (105.0, 15.0)}, "die Rohdaten enden bei einem anderen Stand"
    assert neu({1: (99.0, 105.0, 105.0)}) == {1: (105.0, 15.0)}, "... oder beginnen bei einem anderen"
    assert neu({2: (100.0, 105.0, 105.0)}) == {1: (105.0, 15.0)}, "... oder gehören zu einer anderen Stunde"
    assert neu({1: (100.0, 105.0, 105.0)}, vorher=vor(100.0, 10.0)) == {1: (105.0, 15.0)}, "die Zeit des Stands davor ist unbekannt"
    # dazwischen Stunden ohne neuen Wert: Die Kette der Rohdaten muss lückenlos sein
    kette = {1: (100.0, 100.0, 0.0), 2: (100.0, 100.0, 0.0), 3: (100.0, 105.0, 105.0)}
    assert neu(kette, {3: 105.0}) == {3: (105.0, 115.0)}
    assert neu({t: z for t, z in kette.items() if t != 2}, {3: 105.0}) == {3: (105.0, 15.0)}
    assert neu({**kette, 2: (100.0, 101.0, 1.0)}, {3: 105.0}) == {3: (105.0, 15.0)}


def saege(n: int, je: int, hoehe: float = 100.0) -> dict:
    """Ein Zähler, der alle je Stunden wieder bei 0 beginnt."""
    return {t: round((t % je) * hoehe / je + 1.0, 3) for t in range(n)}


def test_zaehler_mit_vielen_ruecksprungen_ist_unsicher() -> None:
    # drei Rücksprünge in 35 Stunden sind gerade noch in Ordnung (einer je zwölf Stunden), in 34 nicht mehr
    lzs = {0: 50.0, 8: 1.0, 9: 50.0, 17: 1.0, 18: 50.0, 26: 1.0}
    p, neu = summe({**lzs, 35: 60.0})
    assert (p.ruecksprunge, p.unsicher, p.unsicher_grund) == (3, False, None) and len(neu) == 7
    p, neu = summe({**lzs, 34: 60.0})
    assert (p.ruecksprunge, p.unsicher, p.unsicher_grund) == (3, True, "oft") and neu == {}
    assert summe({**lzs, 34: 60.0}, unsicher_erlaubt=True)[1] != {}
    # zwei sind nie zu viele
    assert not summe({0: 50.0, 1: 1.0, 2: 50.0, 3: 1.0, 4: 2.0})[0].unsicher


def test_unsicher_sperrt_nur_wenn_wirklich_etwas_zu_schreiben_ist() -> None:
    lzs, ha, s = saege(24, 4), {}, 0.0
    for t in lzs:
        s += al.delta(lzs[t - 1], lzs[t], True) if t else 0.0
        ha[t] = (lzs[t], s)
    p, neu = summe(lzs, ha)
    assert (p.unsicher, p.schon_da, neu) == (False, 24, {}), "es fehlt nichts, also ist nichts zu entscheiden"
    p, neu = summe(lzs, ha, MODUS_UEBERSCHREIBEN)
    assert (p.unsicher, p.unsicher_grund, neu) == (True, "oft", {})
    # Eine Stunde fehlt: Unklar ist nur der Übergang zur nächsten. Davor ist der Zuwachs aus Rohdaten bekannt
    ohne = {t: v for t, v in ha.items() if t != 21}
    genau = {t: (lzs[t - 1], lzs[t], al.delta(lzs[t - 1], lzs[t], True)) for t in range(1, 24)}
    assert summe(lzs, ohne)[0].unsicher
    p, neu = summe(lzs, ohne, zuwachs={21: genau[21]})
    assert p.unsicher, "der Übergang danach ist noch offen"
    p, neu = summe(lzs, ohne, zuwachs={22: genau[22]})
    assert p.unsicher, "der Übergang davor ist noch offen"
    p, neu = summe(lzs, ohne, zuwachs={21: genau[21], 22: genau[22]})
    assert not p.unsicher and neu == {21: (ha[21][0], round(ha[21][1], 6))}, "beide Seiten geklärt: Die Vergangenheit des Zählers sperrt nichts"
    # passen die Rohdaten nicht zu den Stundenständen, klären sie nichts
    p, neu = summe(lzs, ohne, zuwachs={21: genau[21], 22: (genau[22][0], genau[22][1] + 1, 1.0)})
    assert p.unsicher
    p, neu = summe(lzs, ohne, zuwachs={21: genau[21], 22: (genau[22][0] - 1, genau[22][1], 1.0)})
    assert p.unsicher


def test_fuellstand_ist_kein_zaehler() -> None:
    sinkt = {0: 1000.0, 1: 760.0, 2: 560.0, 3: 400.0, 4: 900.0}
    p, neu = summe(sinkt)
    assert (p.unsicher, p.unsicher_grund, neu) == (True, "fuellstand", {})
    assert summe({0: 1000.0, 1: 760.0, 2: 10.0, 3: 20.0, 4: 5.0, 5: 8.0, 6: 2.0, 7: 3.0, 30: 9.0, 60: 12.0})[0].unsicher_grund is None, "ein Viertel der Rückgänge ist erlaubt"
    # Rückgänge unter 10 % rechnet HA als Abzug: unbedenklich, auch wenn es viele sind
    p, neu = summe({0: 1000.0, 1: 999.0, 2: 1005.0}, vor=vor(1000.0, 5.0, -1))
    assert not p.unsicher and neu == {0: (1000.0, 5.0), 1: (999.0, 4.0), 2: (1005.0, 10.0)}
    # Der Rückgang liegt zwischen der letzten HA-Zeile und der ersten Stunde (oder danach): auch das zählt
    assert summe({1: 700.0}, vor=vor(1000.0, 5.0, 0))[0].unsicher_grund == "fuellstand"
    assert summe({1: 1000.0}, vor=vor(900.0, 5.0, 0), nach=(2, (700.0, 105.0)))[0].unsicher_grund == "fuellstand"
    assert summe({1: 1000.0}, {2: (700.0, 105.0)}, vor=vor(900.0, 5.0, 0))[0].unsicher_grund == "fuellstand"


def test_total_mit_ruecksetzungen() -> None:
    def t(lzs, ha=None, **k):
        return summe(lzs, ha, steigend=False, **k)

    assert t({0: 5.0, 1: 3.0, 2: -4.0})[1] == {0: (5.0, 0.0), 1: (3.0, -2.0), 2: (-4.0, -9.0)}, "ein total darf fallen, auch unter 0"
    for k in ({"lzs": {1: 50.0, 2: 2.0, 3: 5.0}}, {"lzs": {1: 2.0}, "vor": vor(50.0, 7.0, 0)}, {"lzs": {1: 50.0}, "nach": (2, (2.0, 9.0))}, {"lzs": {1: 50.0}, "ha": {2: (2.0, 9.0)}},
              {"lzs": {1: 5.0, 2: 6.0}, "roh_auf_null": 1}, {"lzs": {1: 5.0}, "vor": Vorhanden(state=4.0, sum=1.0, zeit=h(0), last_reset=h(-5))},
              {"lzs": {1: 5.0}, "nach": (2, Vorhanden(state=6.0, sum=3.0, last_reset=h(-5)))}, {"lzs": {1: 5.0}, "ha": {2: Vorhanden(state=6.0, sum=3.0, last_reset=h(-5))}}):
        p, neu = t(**k)
        assert (p.unsicher, p.unsicher_grund, neu) == (True, "last_reset", {}), k
    # sinkt in Schritten und fiel dabei einmal auf nahe 0: einer von fünf Rückgängen ist keine Rücksetzung
    p, neu = t({0: 50.0, 1: 40.0, 2: 30.0, 3: 20.0, 4: 15.0, 5: 1.0, 6: 2.0})
    assert not p.unsicher and p.ruecksprunge == 5 and len(neu) == 7
    p, neu = t({1: 50.0}, {1: (50.0, 3.0), 2: (2.0, 9.0)})
    assert not p.unsicher and neu == {}, "nichts zu schreiben, nichts zu sperren"
    # HA-Zeilen ohne Summe und Stand sind kein Teil der Kette
    p, neu = t({1: 5.0, 2: 6.0}, vor=Vorhanden(mean=1.0, zeit=h(0)), nach=(3, Vorhanden(mean=1.0)))
    assert not p.unsicher and neu == {1: (5.0, 0.0), 2: (6.0, 1.0)}


def test_summe_haengt_an_den_zeilen_von_ha() -> None:
    assert summe({1: 105.0, 2: 107.0}, vor=vor(100.0, 10.0, 0))[1] == {1: (105.0, 15.0), 2: (107.0, 17.0)}
    # ohne Zeile davor rückwärts an die nächste; ohne Summe oder Stand ist eine Zeile kein Anker
    assert summe({1: 105.0, 2: 107.0}, {3: (110.0, 50.0)})[1] == {1: (105.0, 45.0), 2: (107.0, 47.0)}
    assert summe({1: 105.0, 2: 107.0}, nach=(3, (110.0, 50.0)))[1] == {1: (105.0, 45.0), 2: (107.0, 47.0)}
    assert summe({1: 105.0, 2: 107.0}, nach=(3, Vorhanden(state=110.0)))[1] == {1: (105.0, 0.0), 2: (107.0, 2.0)}
    assert summe({1: 105.0, 2: 107.0}, vor=Vorhanden(sum=10.0, zeit=h(0)))[1] == {1: (105.0, 0.0), 2: (107.0, 2.0)}
    p, neu = summe({1: 105.0, 2: 107.0, 3: 108.0}, {2: Vorhanden(state=107.0)}, vor=vor(100.0, 10.0, 0))
    assert neu == {1: (105.0, 15.0), 3: (108.0, 18.0)} and p.schon_da == 1, "die Zeile ohne Summe bleibt, gerechnet wird an ihr vorbei"


def test_ueberschreiben_nur_was_sich_wirklich_aendert() -> None:
    def u(ha, lzs=None, **k):
        p, neu = summe(lzs or {1: 105.0, 2: 107.0}, ha, MODUS_UEBERSCHREIBEN, vor=vor(100.0, 10.0, 0), **k)
        return neu, p.ueberschrieben, p.gleich

    assert u({1: (105.0, 15.0), 2: (107.0, 17.0)}) == ({}, 0, 2)
    assert u({1: (105.0, 15.0), 2: (107.0, 18.0)}) == ({2: (107.0, 17.0)}, 1, 1), "andere Summe"
    assert u({1: (106.0, 15.0), 2: (107.0, 17.0)}) == ({1: (105.0, 15.0)}, 1, 1), "anderer Stand"
    assert u({1: Vorhanden(state=105.0), 2: Vorhanden(sum=17.0)}) == ({1: (105.0, 15.0), 2: (107.0, 17.0)}, 2, 0)
    # ohne jeden Anker beginnt die Reihe bei der bisherigen Summe der ersten Stunde, sonst bei 0
    assert summe({1: 5.0, 2: 7.0}, {1: (5.0, 90.0)}, MODUS_UEBERSCHREIBEN)[1] == {2: (7.0, 92.0)}
    assert summe({1: 5.0, 2: 7.0}, {1: Vorhanden(state=5.0)}, MODUS_UEBERSCHREIBEN)[1] == {1: (5.0, 0.0), 2: (7.0, 2.0)}


def test_zurueckgehaltenes_zaehlt_nicht_als_ueberschrieben() -> None:
    """Stunde 3 steht nur in HA und passt nicht zu dem, was lzs für 1 und 2 rechnet."""
    ha = {1: (105.0, 1.0), 2: (107.0, 2.0), 3: (110.0, 99.0)}
    p, neu = summe({1: 105.0, 2: 107.0}, ha, MODUS_UEBERSCHREIBEN, vor=vor(100.0, 10.0, 0))
    assert neu == {} and (p.nicht_geschrieben, p.ueberschrieben, len(p.abweichungen)) == (2, 0, 1) and p.abweichungen[0]["differenz"] == pytest.approx(20.0 - 99.0)
    p, neu = summe({1: 105.0, 2: 107.0}, ha, MODUS_UEBERSCHREIBEN, vor=vor(100.0, 10.0, 0), bei_abweichung="schreiben")
    assert neu == {1: (105.0, 15.0), 2: (107.0, 17.0)} and (p.nicht_geschrieben, p.ueberschrieben, len(p.abweichungen)) == (0, 2, 1)
    p, neu = summe({1: 105.0, 2: 107.0}, {3: (110.0, 99.0)}, vor=vor(100.0, 10.0, 0))
    assert neu == {} and (p.nicht_geschrieben, p.ueberschrieben) == (2, 0)


def test_beginn_unter_null_wird_nur_vor_der_allerersten_zeile_gemeldet() -> None:
    """HA nimmt vor der ersten Zeile 0 an und zeigte die negative Summe einmal als Verbrauch."""
    lzs = {1: 100.0, 2: 105.0}
    p, neu = summe(lzs, {3: (110.0, 2.0)})
    assert neu == {1: (100.0, -8.0), 2: (105.0, -3.0)} and p.beginn_negativ == -8.0
    assert summe(lzs, {3: (110.0, 10.0)})[0].beginn_negativ is None, "beginnt genau bei 0"
    assert summe(lzs, {3: (110.0, 10.0 - 5e-7)})[0].beginn_negativ is None, "Rechenungenauigkeit"
    assert summe(lzs, {3: (110.0, 20.0)})[0].beginn_negativ is None
    assert summe(lzs, {0: Vorhanden(mean=1.0), 3: (110.0, 2.0)})[0].beginn_negativ is None, "davor steht schon eine Zeile"
    assert summe(lzs, {3: (110.0, 2.0), 9: Vorhanden(mean=1.0)})[0].beginn_negativ == -8.0
    assert summe(lzs, {3: (110.0, 2.0)}, vor=Vorhanden(mean=1.0, zeit=h(-9)))[0].beginn_negativ is None, "vor dem Zeitraum gibt es schon etwas"


def test_offenes_ende_wird_zurueckgestellt() -> None:
    k = dict(vor=vor(100.0, 10.0, 0), offenes_ende=False)
    p, neu = summe({1: 105.0, 2: 107.0}, **k)
    assert neu == {} and p.ohne_anschluss == 2
    p, neu = summe({1: 105.0, 2: 107.0}, **k, nach=(3, Vorhanden(state=110.0)))
    assert neu == {} and p.ohne_anschluss == 2, "eine Zeile ohne Summe ist kein Anschluss"
    p, neu = summe({1: 105.0, 2: 107.0}, **k, nach=(3, (110.0, 20.0)))
    assert neu == {1: (105.0, 15.0), 2: (107.0, 17.0)} and p.ohne_anschluss == 0
