"""Tests der reinen Logik (ohne Home Assistant).

    python3 -m pytest tests/ -q
"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import sys

_PFAD = Path(__file__).resolve().parent.parent / "custom_components" / "lzs" / "logik.py"
_spec = importlib.util.spec_from_file_location("lzs_logik", _PFAD)
L = importlib.util.module_from_spec(_spec)
sys.modules["lzs_logik"] = L
_spec.loader.exec_module(L)

BOOL = frozenset({"binary_sensor", "switch"})


def F(eid, labels=(), device=None, area=None):
    return L.Fakten(entity_id=eid, labels=frozenset(labels), device_id=device, area_id=area)


# ----------------------------------------------------------------- Filter

def test_standard_alles_und_nichts():
    assert L.entscheide(L.Regeln.aus_optionen({}), F("sensor.a")) is True
    assert L.entscheide(L.Regeln.aus_optionen({"standard": "nichts"}), F("sensor.a")) is False


def test_entitaet_schlaegt_label():
    r = L.Regeln.aus_optionen({"inc_labels": ["ltss"], "exc_entities": ["sensor.xy"]})
    assert L.entscheide(r, F("sensor.xy", ["ltss"])) is False
    assert L.entscheide(r, F("sensor.andere", ["ltss"])) is True


def test_entitaet_holt_aus_domain_zurueck():
    r = L.Regeln.aus_optionen({"exc_domains": ["sensor"], "inc_entities": ["sensor.wichtig"]})
    assert L.entscheide(r, F("sensor.wichtig")) is True
    assert L.entscheide(r, F("sensor.egal")) is False
    assert L.entscheide(r, F("light.flur")) is True


def test_ausschluss_gewinnt_auf_gleicher_ebene():
    r = L.Regeln.aus_optionen({"inc_entities": ["sensor.a"], "exc_entities": ["sensor.a"]})
    assert L.entscheide(r, F("sensor.a")) is False
    r = L.Regeln.aus_optionen({"inc_labels": ["x"], "exc_labels": ["y"]})
    assert L.entscheide(r, F("sensor.a", ["x", "y"])) is False


def test_label_vor_domain():
    r = L.Regeln.aus_optionen({"exc_domains": ["sensor"], "inc_labels": ["ltss"]})
    assert L.entscheide(r, F("sensor.a", ["ltss"])) is True
    r = L.Regeln.aus_optionen({"inc_domains": ["sensor"], "exc_labels": ["laut"]})
    assert L.entscheide(r, F("sensor.a", ["laut"])) is False


def test_geraet_und_bereich():
    r = L.Regeln.aus_optionen({"standard": "nichts", "inc_devices": ["d1"], "exc_areas": ["keller"]})
    assert L.entscheide(r, F("sensor.a", device="d1")) is True
    assert L.entscheide(r, F("sensor.a", device="d1", area="keller")) is False
    assert L.entscheide(r, F("sensor.a")) is False


def test_glob():
    r = L.Regeln.aus_optionen({"exc_globs": ["sensor.*_rssi", "sensor.*_hka*"]})
    assert L.entscheide(r, F("sensor.shelly_rssi")) is False
    assert L.entscheide(r, F("sensor.hausverbrauch_heute_hka_2")) is False
    assert L.entscheide(r, F("sensor.shelly_power")) is True


def test_leere_eintraege_werden_ignoriert():
    r = L.Regeln.aus_optionen({"exc_globs": ["", "  "], "exc_domains": [""]})
    assert L.entscheide(r, F("sensor.a")) is True


# --------------------------------------------------------- Ungültige Werte

def test_modus_rangfolge():
    m = L.ModusRegeln.aus_optionen({
        "ungueltig_modus": "verwerfen",
        "markieren_labels": ["zaehler"],
        "null_labels": ["egal"],
        "verwerfen_entitaeten": ["sensor.z"],
    })
    assert m.modus(F("sensor.a")) == "verwerfen"
    assert m.modus(F("sensor.a", ["zaehler"])) == "uebergang"
    assert m.modus(F("sensor.a", ["zaehler", "egal"])) == "uebergang"  # vorsichtigste
    assert m.modus(F("sensor.a", ["egal"])) == "null"
    assert m.modus(F("sensor.z", ["zaehler"])) == "verwerfen"  # Entität vor Label


def test_uebergang_markieren():
    v = L.AusfallVerfolger()
    # Start im Ausfall: Vorzustand unbekannt -> nichts markieren
    assert v.behandeln("s", "uebergang", True) == "verwerfen"
    assert v.behandeln("s", "uebergang", False) == "schreiben"
    assert v.behandeln("s", "uebergang", True) == "null"        # erster Ausfall
    assert v.behandeln("s", "uebergang", True) == "verwerfen"   # Wiederholung
    assert v.behandeln("s", "uebergang", True) == "verwerfen"
    assert v.behandeln("s", "uebergang", False) == "schreiben"
    assert v.behandeln("s", "uebergang", True) == "null"


def test_null_und_verwerfen():
    v = L.AusfallVerfolger()
    assert v.behandeln("a", "null", True) == "null"
    assert v.behandeln("a", "null", True) == "null"
    assert v.behandeln("b", "verwerfen", True) == "verwerfen"
    assert v.behandeln("b", "verwerfen", False) == "schreiben"


def test_vergessen():
    v = L.AusfallVerfolger()
    v.behandeln("s", "uebergang", False)
    v.vergessen("s")
    assert v.behandeln("s", "uebergang", True) == "verwerfen"


# ------------------------------------------------------------------ Werte

def test_wert_aufteilen():
    assert L.wert_aufteilen("sensor", "12.5", BOOL) == (12.5, None)
    assert L.wert_aufteilen("sensor", "-3", BOOL) == (-3.0, None)
    assert L.wert_aufteilen("sensor", "Sonnig", BOOL) == (None, "Sonnig")
    assert L.wert_aufteilen("sensor", "nan", BOOL) == (None, "nan")
    assert L.wert_aufteilen("sensor", "inf", BOOL) == (None, "inf")
    assert L.wert_aufteilen("binary_sensor", "on", BOOL) == (1.0, None)
    assert L.wert_aufteilen("binary_sensor", "off", BOOL) == (0.0, None)
    assert L.wert_aufteilen("sensor", "on", BOOL) == (None, "on")
    assert L.wert_aufteilen("binary_sensor", "unknown", BOOL) == (None, "unknown")


def test_art():
    assert L.art_ermitteln("sensor", "total_increasing", BOOL) == "letzter"
    assert L.art_ermitteln("sensor", "total", BOOL) == "letzter"
    assert L.art_ermitteln("sensor", "measurement", BOOL) == "mittel"
    assert L.art_ermitteln("sensor", None, BOOL) == "mittel"
    assert L.art_ermitteln("binary_sensor", None, BOOL) == "letzter"
    # wie LTSS: Endwerte auch ohne state_class
    A = L.art_ermitteln
    assert A("sensor", None, BOOL, "kWh") == "letzter"
    assert A("sensor", None, BOOL, "Wh") == "letzter"
    assert A("sensor", None, BOOL, "m³") == "letzter"
    assert A("sensor", None, BOOL, None, "energy") == "letzter"
    assert A("sensor", None, BOOL, "L", "water") == "letzter"
    assert A("sensor", "measurement", BOOL, "kWh") == "mittel"     # ausdrücklich Momentanwert
    assert A("sensor", None, BOOL, "kWh", "energy_storage") == "mittel"
    assert A("sensor", None, BOOL, "L", "volume_storage") == "mittel"
    assert A("sensor", None, BOOL, "W") == "mittel"
    assert A("sensor", None, BOOL, "°C") == "mittel"
    # Richtungen: Mittel über 350°/10° wäre falsch
    assert A("sensor", "measurement_angle", BOOL, "°") == "letzter"
    assert A("sensor", "measurement", BOOL, "°", "wind_direction") == "letzter"
    assert A("sensor", "measurement", BOOL, "°", None, "sensor.Wind_Richtung") == "letzter"
    assert A("sensor", "measurement", BOOL, "°", None, "sensor.sonne_azimut") == "mittel"


# ---------------------------------------------------------------- Fenster

def test_fenster():
    assert L.im_fenster(7, 7, 5) and L.im_fenster(11, 7, 5)
    assert not L.im_fenster(12, 7, 5) and not L.im_fenster(6, 7, 5)
    # Überlauf über die volle Stunde
    assert L.im_fenster(58, 57, 5) and L.im_fenster(1, 57, 5)
    assert not L.im_fenster(2, 57, 5)
    assert L.im_fenster(33, 0, 60)
    assert not L.im_fenster(0, 0, 0)


# ----------------------------------------------------------------- Puffer

def test_puffer_kuerzen_zaehler_zuletzt():
    zeilen = [("m", 1), ("z", 2), ("m", 3), ("z", 4), ("m", 5)]
    neu, raus = L.puffer_kuerzen(zeilen, 3, lambda z: z[0] == "z")
    assert raus == [("m", 1), ("m", 3)]  # älteste Momentanwerte weg
    assert neu == [("z", 2), ("z", 4), ("m", 5)]


def test_puffer_kuerzen_auch_zaehler_wenn_noetig():
    zeilen = [("z", 1), ("z", 2), ("m", 3)]
    neu, raus = L.puffer_kuerzen(zeilen, 1, lambda z: z[0] == "z")
    assert raus == [("z", 1), ("m", 3)]
    assert neu == [("z", 2)]


def test_puffer_unter_grenze_unveraendert():
    zeilen = [1, 2, 3]
    neu, raus = L.puffer_kuerzen(zeilen, 5, lambda z: False)
    assert neu is zeilen and raus == []


def test_ist_zaehler_unabhaengig_von_art():
    assert L.ist_zaehler("total_increasing") and L.ist_zaehler("total")
    assert not L.ist_zaehler("measurement") and not L.ist_zaehler(None)
    # Schalter: Art "letzter", aber kein Zähler
    assert L.art_ermitteln("switch", None, frozenset({"switch"})) == "letzter"
    assert not L.ist_zaehler(None)


def test_beta_unbekannter_modus_geschlossen():
    ja = lambda: True  # noqa: E731
    assert not L.beta_erlaubt(True, "quatsch", "t", frozenset({"t"}), 7, 7, 5, ja)
    assert not L.beta_erlaubt(True, None, "t", frozenset({"t"}), 7, 7, 5, ja)
    assert not L.beta_erlaubt(False, "durchgehend", None, frozenset(), 7, 7, 5, ja)
    assert L.beta_erlaubt(True, "durchgehend", None, frozenset(), 7, 7, 5, ja)
    assert L.beta_erlaubt(True, "nur_label", "t", frozenset({"t"}), 7, 7, 5, ja)
    assert not L.beta_erlaubt(True, "nur_label", "", frozenset({""}), 7, 7, 5, ja)
    assert L.beta_erlaubt(True, "zeitfenster", None, frozenset(), 8, 7, 5, ja)
    assert not L.beta_erlaubt(True, "zeitfenster", None, frozenset(), 20, 7, 5, ja)
    assert L.beta_erlaubt(True, "zeitfenster", None, frozenset(), None, 7, 5, ja)  # Vorschau


def test_null_zeichen_werden_entfernt():
    assert L.wert_aufteilen("sensor", "a\x00b", BOOL) == (None, "ab")
    text, _ = L.attribute_json({"x\x00": "y\x00z", "l": ["\x00"]})
    assert "\\u0000" not in text and "\x00" not in text


def test_mengen_in_attributen_stabil():
    a, ha = L.attribute_json({"s": {"b", "a", "c", 3}})
    b, hb = L.attribute_json({"s": {3, "c", "a", "b"}})
    assert a == b and ha == hb


def test_wartezeit():
    assert L.wartezeit(0) == 0
    assert L.wartezeit(1) == 5 and L.wartezeit(2) == 10 and L.wartezeit(3) == 20
    assert L.wartezeit(50) == 300


def test_schema_und_host():
    assert L.schema_gueltig("lzs") and L.schema_gueltig("lzs_test")
    for falsch in ("", "LZS", "lzs-test", 'lzs"; drop', "1abc", "a" * 64, "lzs test"):
        assert not L.schema_gueltig(falsch), falsch
    assert L.host_normalisieren(" DB-Server.Local. ") == "db-server.local"


def test_verfolger_gueltig_merken():
    v = L.AusfallVerfolger()
    v.gueltig_merken("s")
    assert v.behandeln("s", "uebergang", True) == "null"


# -------------------------------------------------------------- Attribute

def test_attribute_stabil_und_ohne_nan():
    from datetime import datetime, timezone
    a, ha = L.attribute_json({"b": 1, "a": float("nan"), "z": datetime(2026, 1, 1, tzinfo=timezone.utc),
                              "l": (1, 2), "s": {"x": float("inf")}})
    b, hb = L.attribute_json({"z": datetime(2026, 1, 1, tzinfo=timezone.utc), "s": {"x": float("inf")},
                              "l": [1, 2], "a": float("nan"), "b": 1})
    assert a == b and ha == hb
    daten = json.loads(a)
    assert daten["a"] is None and daten["s"]["x"] is None
    assert len(ha) == 20


def test_summe():
    werte = [0.1] * 10
    assert L.summe_stimmt(sum(werte), 1.0)
    assert not L.summe_stimmt(1.0, 1.1)
    assert L.summe_stimmt(0.0, 0.0)
    assert math.isclose(sum(werte), 1.0)
