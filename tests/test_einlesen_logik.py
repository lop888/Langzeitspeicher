"""0.1.45: Import aus dem HA-Recorder – reine Logik (Zonen, Zeitraum, Auswahl, Zustände -> Zeilen)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.lzs.einlesen_logik import (
    ZONE_ARCHIV, ZONE_GESPERRT, ZONE_ROH, Punkt, Strom, auswaehlen, fehler_abschliessen, fenster,
    schluessel, schon_da, statistik_stunde, stunden, verarbeiten, zeitraum, zonen,
)
from custom_components.lzs.logik import fehler_code, wert_aufteilen

J = datetime(2026, 12, 16, 22, 0, tzinfo=UTC)
UNG = frozenset({"unknown", "unavailable", "", "None"})


def t(minuten: float) -> datetime:
    return J + timedelta(minutes=minuten)


# ------------------------------------------------------------------------- Zonen

def _z(zs):
    return [(z.art, z.von, z.bis) for z in zs]


def test_zonen_laufender_betrieb():
    """start_neu vor 30 Tagen: Archiv bis start_neu, gesperrt bis jetzt-7 Tage, danach roh."""
    sn = J - timedelta(days=30, minutes=20)       # nicht auf voller Stunde
    zs = zonen(J - timedelta(days=60, minutes=30), J, J, sn, 7)
    assert _z(zs) == [
        (ZONE_ARCHIV, J - timedelta(days=60), J - timedelta(days=30, hours=1)),   # nur ganze Stunden davor
        (ZONE_GESPERRT, J - timedelta(days=30, hours=1), J - timedelta(days=7)),
        (ZONE_ROH, J - timedelta(days=7), J),
    ]


def test_zonen_frische_einrichtung_ueberlappen():
    """start_neu vor 2 Tagen: Archiv bis start_neu UND roh ab jetzt-7 Tage (überlappend), nichts gesperrt."""
    sn = J - timedelta(days=2)
    zs = zonen(J - timedelta(days=20), J, J, sn, 7)
    assert _z(zs) == [(ZONE_ARCHIV, J - timedelta(days=20), sn), (ZONE_ROH, J - timedelta(days=7), J)]


def test_zonen_nur_nachfuellen_drei_tage():
    zs = zonen(J - timedelta(days=3), J, J, J - timedelta(days=40), 7)
    assert _z(zs) == [(ZONE_ROH, J - timedelta(days=3), J)]


def test_zonen_roh_nie_vor_geloeschten_rohdaten():
    zs = zonen(J - timedelta(days=9), J, J, J - timedelta(days=40), 9, roh_geloescht_bis=J - timedelta(days=8))
    assert _z(zs)[-1] == (ZONE_ROH, J - timedelta(days=8), J)


def test_zeitraum_modi():
    alt = J - timedelta(days=100)
    assert zeitraum("alles", None, None, J, alt) == (alt, J)
    assert zeitraum("seit", t(-60), None, J, alt) == (t(-60), J)
    assert zeitraum("bis", None, t(-60), J, alt) == (alt, t(-60))
    assert zeitraum("von_bis", t(-120), t(+60), J, alt) == (t(-120), J)      # nie in der Zukunft
    assert zeitraum("von_bis", J - timedelta(days=500), t(-60), J, alt) == (alt, t(-60))
    with pytest.raises(ValueError):
        zeitraum("seit", None, None, J, alt)
    with pytest.raises(ValueError):
        zeitraum("von_bis", t(-10), t(-20), J, alt)
    with pytest.raises(ValueError):
        zeitraum("irgendwas", None, None, J, alt)


@pytest.mark.parametrize(("modus", "von", "bis", "passt"), [
    ("alles", -120, None, "seit"), ("alles", None, -60, "bis"), ("alles", -120, -60, "von_bis"),
    ("seit", -120, -60, "von_bis"), ("bis", -120, -60, "von_bis")])
def test_zeitangabe_die_nicht_gilt(modus, von, bis, passt):
    """0.1.62: Ein Datum, das der gewählte Zeitraum nicht beachtet, wird abgelehnt statt übergangen."""
    a, b = (None if x is None else t(x) for x in (von, bis))
    with pytest.raises(ValueError, match=f"zeitraum {modus} beachtet .* nicht – dafür zeitraum {passt} wählen"):
        zeitraum(modus, a, b, J, J - timedelta(days=100))
    zeitraum(passt, a, b, J, J - timedelta(days=100))       # der Vorschlag passt


def test_fenster_fortsetzen():
    f = list(fenster(t(0), t(150), timedelta(hours=1)))
    assert f == [(t(0), t(60)), (t(60), t(120)), (t(120), t(150))]
    assert list(fenster(t(0), t(150), timedelta(hours=1), ab=t(60)))[0] == (t(60), t(120))


def test_auswahl():
    k = ["sensor.a", "sensor.b", "sensor.gas_1", "switch.x", "sensor.lzs_puffer"]
    regel = lambda e: e in ("sensor.a", "switch.x")   # noqa: E731
    eigen = lambda e: e == "sensor.lzs_puffer"        # noqa: E731
    assert auswaehlen(k, "regeln", regel, [], [], eigen) == ["sensor.a", "switch.x"]
    assert auswaehlen(k, "regeln", regel, ["sensor.gas_*"], ["switch.*"], eigen) == ["sensor.a", "sensor.gas_1"]
    assert auswaehlen(k, "alle", regel, [], [], eigen) == ["sensor.a", "sensor.b", "sensor.gas_1", "switch.x"]
    assert auswaehlen(k, "nur_auswahl", regel, ["sensor.gas_*"], [], eigen) == ["sensor.gas_1"]
    with pytest.raises(ValueError):
        auswaehlen(k, "nur_auswahl", regel, [], [], eigen)


# --------------------------------------------------------------- Zustände -> Zeilen

def _v(punkte, strom=None, **kw):
    opt = dict(ungueltig=UNG, modus="verwerfen", wert_aufteilen=lambda s: wert_aufteilen("sensor", s, frozenset()),
               nur_attribute_ignorieren=True, attribute=None, werte_erlaubt=lambda z: True, fehler=None,
               fehler_code=fehler_code)
    opt.update(kw)
    return verarbeiten(punkte, strom or Strom(), **opt)


def test_werte_und_attributaenderungen():
    p = [Punkt(t(0), "1"), Punkt(t(1), "1"), Punkt(t(2), "2.5"), Punkt(t(3), "Sonnig")]
    a = _v(p)
    assert [(w[0], w[1], w[2]) for w in a.werte] == [(t(0), 1.0, None), (t(2), 2.5, None), (t(3), None, "Sonnig")]
    assert a.nur_attribute == 1
    # Option aus: jede Aktualisierung wird geschrieben
    assert len(_v(p, nur_attribute_ignorieren=False).werte) == 4


def test_strom_ueber_fenstergrenzen():
    s = Strom()
    _v([Punkt(t(0), "1")], s)
    assert _v([Punkt(t(61), "1")], s).werte == []          # gleicher Zustand im nächsten Fenster
    assert len(_v([Punkt(t(62), "2")], s).werte) == 1


@pytest.mark.parametrize("modus,erwartet", [
    ("verwerfen", [1.0, 2.0]),
    ("null", [1.0, None, None, 2.0]),
    ("uebergang", [1.0, None, 2.0]),
])
def test_luecken_modus(modus, erwartet):
    p = [Punkt(t(0), "1"), Punkt(t(1), "unavailable"), Punkt(t(2), "unknown"), Punkt(t(3), "2")]
    assert [w[1] for w in _v(p, modus=modus).werte] == erwartet


def test_uebergang_ohne_bekannten_vorzustand_markiert_nicht():
    assert _v([Punkt(t(0), "unavailable"), Punkt(t(1), "3")], modus="uebergang").werte[0][1] == 3.0


def test_profil_sperre_zu_bestimmten_zeiten():
    p = [Punkt(t(0), "1"), Punkt(t(30), "2"), Punkt(t(90), "3")]
    a = _v(p, werte_erlaubt=lambda z: not (t(20) <= z < t(60)))
    # wie im Betrieb: zum Fensterende (minütlich geprüft) wird der aktuelle Wert nachgeholt
    assert [(w[0], w[1]) for w in a.werte] == [(t(0), 1.0), (t(60), 2.0), (t(90), 3.0)]
    assert a.gesperrt == 1 and a.nachgeholt == 1
    # "Nie senden" (immer gesperrt): nichts nachgeholt
    b = _v(p, werte_erlaubt=lambda z: z < t(20))
    assert [w[1] for w in b.werte] == [1.0] and b.nachgeholt == 0


def test_fensterende_ueber_fenstergrenze_und_ungueltig():
    """Sperre über das Ende eines Import-Fensters hinaus; am Fensterende ungültig -> nur Fehlercode."""
    s = Strom()
    erlaubt = lambda z: not (t(10) <= z < t(100))   # noqa: E731
    a = _v([Punkt(t(0), "1"), Punkt(t(30), "unavailable")], s, werte_erlaubt=erlaubt,
           fehler=lambda z: (None, 0), bis=t(60))
    assert [w[1] for w in a.werte] == [1.0] and a.fehler == [] and s.werte_gesperrt_ab == t(30)
    b = _v([Punkt(t(120), "5")], s, werte_erlaubt=erlaubt, fehler=lambda z: (None, 0), bis=t(180))
    assert b.fehler == [(t(100), 2), (t(120), 0)]
    assert [(w[0], w[1]) for w in b.werte] == [(t(120), 5.0)]


def test_startsperre_kein_ausfall_beim_neustart():
    sp = [(t(100), t(103))]
    # kurz ungültig in der Startsperre, danach gültig: nichts
    a = _v([Punkt(t(0), "1"), Punkt(t(100.5), "unavailable"), Punkt(t(102), "1")], modus="null",
           fehler=lambda z: (None, 0), sperren=sp, bis=t(200))
    assert [w[1] for w in a.werte] == [1.0, 1.0] and a.fehler == [] and a.verworfen_start == 1
    # bleibt über das Ende der Sperre ungültig: Ausfall ab Sperrende (Fehlercode + Markierung bei "null")
    b = _v([Punkt(t(0), "1"), Punkt(t(100.5), "unavailable"), Punkt(t(150), "2")], modus="null",
           fehler=lambda z: (None, 0), sperren=sp, bis=t(200))
    assert b.fehler == [(t(103), 2), (t(150), 0)]
    assert [(w[0], w[1]) for w in b.werte] == [(t(0), 1.0), (t(103), None), (t(150), 2.0)]
    # Modus "uebergang": Vorzustand nach der Sperre unbekannt -> keine Markierung (wie der Schreiber)
    c = _v([Punkt(t(0), "1"), Punkt(t(100.5), "unavailable")], modus="uebergang",
           fehler=lambda z: (None, 0), sperren=sp, bis=t(200))
    assert c.fehler == [(t(103), 2)] and [w[1] for w in c.werte] == [1.0]


def test_fehler_im_fenster_unterdrueckt_und_nachgeholt():
    f = lambda z: (False, 0) if t(10) <= z < t(50) else (None, 0)   # noqa: E731
    a = _v([Punkt(t(0), "1"), Punkt(t(20), "unavailable"), Punkt(t(80), "1")], fehler=f, bis=t(100))
    assert a.fehler == [(t(50), 2), (t(80), 0)]
    # vor dem Fensterende wieder gültig: kein Ausfall
    b = _v([Punkt(t(0), "1"), Punkt(t(20), "unavailable"), Punkt(t(30), "1")], fehler=f, bis=t(100))
    assert b.fehler == []


def test_attribute_nur_bei_neuem_satz():
    attr = lambda _z, a: (str(sorted(a.items())), str(sorted(a.items())).encode())   # noqa: E731
    p = [Punkt(t(0), "heat", {"soll": 20}), Punkt(t(1), "heat", {"soll": 20}),
         Punkt(t(2), "heat", {"soll": 21}), Punkt(t(3), "heat", {"soll": 21})]
    a = _v(p, attribute=attr)
    assert [(w[0], w[3] is not None) for w in a.werte] == [(t(0), True), (t(2), True)]


def test_fehler_codes_und_mindestdauer():
    p = [Punkt(t(0), "1"), Punkt(t(1), "unavailable"), Punkt(t(1.5), "1"),      # 30 s: zu kurz
         Punkt(t(5), "unknown"), Punkt(t(5.5), "unavailable"), Punkt(t(8), "2")]  # 3 min: zählt
    a = _v(p, fehler=lambda z: (True, 60))
    assert a.fehler == [(t(5), 2), (t(8), 0)]          # Beginn bleibt, Code der letzte
    b = _v(p, fehler=lambda z: (None, 0))
    assert b.fehler == [(t(1), 2), (t(1.5), 0), (t(5), 1), (t(5.5), 2), (t(8), 0)]
    c = _v(p, fehler=lambda z: (False, 0))             # Sperre / ausgenommen
    assert c.fehler == []


def test_fehler_bis_zum_ende_offen():
    s = Strom()
    a = _v([Punkt(t(0), "1"), Punkt(t(10), "unavailable")], s, fehler=lambda z: (True, 300))
    assert a.fehler == []
    fehler_abschliessen(s, t(20), a)
    assert a.fehler == [(t(10), 2)]


def test_stunden_wie_die_stufen():
    w = [(t(5), 2.0, None), (t(10), None, None), (t(50), 4.0, None), (t(55), None, "x"), (t(70), 1.0, None)]
    h = stunden(w)
    assert h[J][:4] == [6.0, 2, 4.0, "x"] and h[J + timedelta(hours=1)][:4] == [1.0, 1, 1.0, None]
    assert stunden([(t(5), None, "nur text")])[J][:4] == [None, 0, None, "nur text"]


def test_statistik_stunde():
    assert statistik_stunde({"mean": 5.0, "state": 100.0}, letzter_art=True) == (100.0, 1, 100.0)
    assert statistik_stunde({"mean": 5.0, "state": 100.0}, letzter_art=False) == (5.0, 1, 5.0)
    assert statistik_stunde({"mean": None, "state": None}, letzter_art=False) is None
    assert statistik_stunde({"mean": float("nan")}, letzter_art=False) is None


def test_abgleich_toleranz():
    us = 1_797_451_325_404_123
    vorhanden = {schluessel(us): [us]}
    assert schon_da(us + 3, vorhanden) and schon_da(us - 900, vorhanden)
    assert not schon_da(us + 5000, vorhanden)
