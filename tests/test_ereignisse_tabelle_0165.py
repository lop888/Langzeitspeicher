"""0.1.65: Vom Ereignis zur Zeile als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation): nur Attribute geändert,
Einheit gewechselt, Puffer voll, wohin der Attributsatz einer verworfenen Zeile gehört, was das Lebenszeichen auslässt.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import OPT_BUFFER_MAX, OPT_IGNORE_ATTR_ONLY
from custom_components.lzs.schreiber_zeile import Zeile, _rest_id, _rest_id_039

from test_integration import ALLE_ATTRIBUTE, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_profile_0129 import P, _db
from test_profile_0129 import _einrichten as _profil_einrichten

E = "sensor.a"


def _zeile(vor: float, wert: float | None = 1.0, eid: str = E, satz: bytes | None = None, ab: datetime | None = None, **mehr) -> Zeile:
    return Zeile(zeit=dt_util.utcnow() - timedelta(seconds=vor), entity_id=eid, wert_num=wert, wert_text=None, attr_hash=satz,
                 attr_json=f'{{"satz": "{satz.decode()}"}}' if satz else None, art="mittel", einheit=None, attr_ab=ab, **mehr)


async def _s(hass, db, **optionen):
    entry = await _einrichten(hass, db, **optionen)
    return entry, entry.runtime_data.schreiber


# ------------------------------------------------------------------ nur Attribute geändert

@pytest.mark.parametrize(("optionen", "attribute", "soll"), [
    ({}, [{"x": 1}, {"x": 2}], 1),
    ({OPT_IGNORE_ATTR_ONLY: True}, [{"x": 1}, {"x": 2}], 1),
    ({OPT_IGNORE_ATTR_ONLY: False}, [{"x": 1}, {"x": 2}], 2),
    ({"attribute_muster": ALLE_ATTRIBUTE}, [{"x": 1}, {"x": 2}], 2),
    ({"attribute_muster": ALLE_ATTRIBUTE}, [{"x": 1}, {}], 1),              # nichts mehr da: kein neuer Satz
    ({"attribute_muster": ALLE_ATTRIBUTE}, [{"x": 1}, {"x": 2}, {"x": 1}], 3),
    ({"attribute_muster": ["sensor.b"]}, [{"x": 1}, {"x": 2}], 1),
])
async def test_gleicher_wert_andere_attribute(hass: HomeAssistant, db, optionen: dict, attribute: list, soll: int) -> None:  # noqa: F811
    entry, s = await _s(hass, db)
    ohne = {k: v for k, v in entry.options.items() if k != OPT_IGNORE_ATTR_ONLY}
    hass.config_entries.async_update_entry(entry, options={**ohne, **optionen})         # Vorgabe: Schalter nie angefasst
    await hass.async_block_till_done()
    for a in attribute:
        hass.states.async_set(E, "5", a)
    await hass.async_block_till_done()
    assert [z.wert_num for z in entry.runtime_data.schreiber.puffer] == [5.0] * soll


async def test_entfernt_und_ungueltig_ohne_fehler_im_log(hass: HomeAssistant, db, caplog) -> None:  # noqa: F811
    entry, s = await _s(hass, db)
    hass.states.async_set(E, "5")
    hass.states.async_set(E, "unavailable")
    await hass.async_block_till_done()
    assert s.stats["verworfen_ungueltig"] == 1 and s.stats["null_markiert"] == 0
    hass.states.async_remove(E)
    await hass.async_block_till_done()
    assert "Exception" not in caplog.text and "Traceback" not in caplog.text
    assert [z.wert_num for z in s.puffer] == [5.0]


async def test_ausfall_markierung_ohne_attribute(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Was ein ungültiger Zustand an Attributen trägt, gehört nicht zu einem Wert – und gilt danach nicht als schon gesendet."""
    entry, s = await _s(hass, db, ungueltig_modus="null", attribute_muster=ALLE_ATTRIBUTE)
    for w, a in (("5", {"x": 1}), ("unavailable", {"x": 2}), ("6", {"x": 2})):
        hass.states.async_set(E, w, a)
    await hass.async_block_till_done()
    zeilen = [z for z in s.puffer if z.entity_id == E]
    assert [(z.wert_num, z.attr_json) for z in zeilen] == [(5.0, '{"x":1}'), (None, None), (6.0, '{"x":2}')]


# ------------------------------------------------------------------ Einheit und Art

@pytest.mark.parametrize(("register", "einheit", "meldet"), [
    (None, "W", False),
    ((1, "mittel", None), "W", False),
    ((1, "mittel", "W"), None, False),
    ((1, "mittel", "W"), "W", False),
    ((1, "mittel", "Mbps"), "Mbit/s", False),       # nur anders geschrieben
    ((1, "mittel", "W"), "kW", True),
])
async def test_einheit_gewechselt(hass: HomeAssistant, db, caplog, register, einheit, meldet: bool) -> None:  # noqa: F811
    _entry, s = await _s(hass, db)
    s._register.pop(E, None)
    if register:
        s._register[E] = register
    for _ in range(3):
        s._einheit_pruefen(E, einheit)
    assert caplog.text.count("Einheit von sensor.a ist jetzt") == (1 if meldet else 0), "höchstens einmal"
    assert (E in s._einheit_gewarnt) is meldet
    assert s.stats.get("einheit_abweichend") == ([E] if meldet else s.stats.get("einheit_abweichend"))


@pytest.mark.parametrize(("in_db", "fest", "einheit", "art", "hoch"), [
    ("mittel", False, "kWh", "mittel", True),        # heute wäre es ein Zähler: hochstufen
    ("mittel", True, "kWh", "mittel", False),        # vom Nutzer festgelegt
    ("letzter", False, "kWh", "letzter", False),     # ist es schon
    ("letzter", False, "W", "letzter", False),       # nie automatisch zurück
    ("mittel", False, "W", "mittel", False),
    (None, False, "kWh", "letzter", False),
])
async def test_art_wird_nur_hochgestuft(hass: HomeAssistant, db, in_db, fest, einheit, art, hoch) -> None:  # noqa: F811
    _entry, s = await _s(hass, db)
    s._register.pop(E, None)
    s._art_fest = {E} if fest else set()
    if in_db:
        s._register[E] = (1, in_db, einheit)
    assert s._art_fuer(E, "sensor", None, einheit) == art
    assert s._art_hoch == ({E} if hoch else set())


# ------------------------------------------------------------------ Puffer voll

@pytest.mark.parametrize(("offen", "drin", "bleiben"), [(0, 10, 10), (0, 11, 10), (4, 6, 6), (4, 7, 6), (12, 3, 0)])
async def test_puffer_zaehlt_die_offene_lieferung_mit(hass: HomeAssistant, db, offen, drin, bleiben) -> None:  # noqa: F811
    _entry, s = await _s(hass, db, **{OPT_BUFFER_MAX: 10})
    s.offen = SimpleNamespace(zeilen=offen) if offen else None
    s.puffer = [_zeile(100 - i, float(i)) for i in range(drin)]
    vorher = list(s.puffer)
    s._puffer_begrenzen()
    rest, s.offen, s.puffer = s.puffer, None, []
    assert rest == vorher[drin - bleiben:], "die ältesten fallen weg"
    assert bool(s._verworfen_zeiten) is (bleiben < drin), "nur was wegfällt, ist eine Lücke"


# ------------------------------------------------------------------ Attributsatz einer verworfenen Zeile

async def test_satz_geht_auf_die_naechste_gueltige_zeile(hass: HomeAssistant, db) -> None:  # noqa: F811
    _entry, s = await _s(hass, db)
    fremd, markierung, gueltig, danach = _zeile(90, eid="sensor.b"), _zeile(80, None), _zeile(70), _zeile(60)
    s.puffer = [fremd, markierung, gueltig, danach]
    s._letzter_attr[E] = (b"A", None, dt_util.utcnow() - timedelta(seconds=100))
    s._attribute_retten([_zeile(100, satz=b"A")])
    assert [z.attr_hash for z in s.puffer] == [None, None, b"A", None], "nicht an die Ausfall-Markierung, nicht an eine andere Entität"
    assert E in s._letzter_attr
    s.puffer = [fremd, markierung]
    s._attribute_retten([_zeile(100, satz=b"A")])
    assert E not in s._letzter_attr, "keine Zeile, die ihn tragen kann: beim nächsten Ereignis neu senden"
    s._letzter_attr[E] = (b"B", None, dt_util.utcnow())
    s._attribute_retten([_zeile(100, satz=b"A")])
    assert s._letzter_attr[E][0] == b"B", "inzwischen gilt ein anderer Satz"
    s._attribute_retten([_zeile(100)])
    s.puffer = []


@pytest.mark.parametrize(("merker", "satz", "bleibt"), [
    (b"A", b"A", False), (b"B", b"A", True), (b"A", None, True), (None, b"A", False),
])
async def test_merker_vergessen(hass: HomeAssistant, db, merker, satz, bleibt) -> None:  # noqa: F811
    _entry, s = await _s(hass, db)
    s._letzter_attr.clear()
    if merker:
        s._letzter_attr[E] = (merker, None, dt_util.utcnow())
    s._letzter_attr["sensor.b"] = (b"A", None, dt_util.utcnow())
    s._attr_merker_vergessen([_zeile(10, satz=satz)])
    assert (E in s._letzter_attr) is bleibt and "sensor.b" in s._letzter_attr


@pytest.mark.parametrize(("fall", "ab", "merker", "sonst", "soll"), [
    ("bekannt: genau diese Zeile trägt ihn", 100, None, False, True),
    ("bekannt: eine andere trägt ihn", 50, None, True, False),
    ("unbekannt, kein Merker", None, None, True, True),
    ("unbekannt, kein Merker, unsicher", None, None, False, False),
    ("unbekannt, zuletzt derselbe Satz", None, (b"A", 20), True, True),
    ("unbekannt, zuletzt ein anderer Satz, davor gesendet", None, (b"B", 20), True, False),
    ("unbekannt, zuletzt ein anderer Satz, erst danach gesendet", None, (b"B", 5), True, True),
])
async def test_gilt_der_satz_weiter(hass: HomeAssistant, db, fall, ab, merker, sonst, soll) -> None:  # noqa: F811
    _entry, s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    aelter = _zeile(100, satz=b"A", ab=jetzt - timedelta(seconds=100))
    neuer = _zeile(10, ab=None if ab is None else jetzt - timedelta(seconds=ab))
    neuer.zeit, aelter.zeit = jetzt - timedelta(seconds=10), jetzt - timedelta(seconds=100)
    if ab == 100:
        neuer.attr_ab = aelter.attr_ab
    elif ab is not None:
        neuer.attr_ab = jetzt - timedelta(seconds=ab)
    s._letzter_attr.pop(E, None)
    if merker:
        s._letzter_attr[E] = (merker[0], None, jetzt - timedelta(seconds=merker[1]))
    assert s._satz_gilt_weiter(aelter, neuer, sonst) is soll, fall


async def test_verworfene_markierung_bekommt_keinen_satz(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Eine Ausfall-Markierung trägt nie Attribute, auch nicht die der Zeile davor."""
    _entry, s = await _s(hass, db)
    s._letzter_attr.pop(E, None)
    a, b = _zeile(100, satz=b"A"), _zeile(50, None)
    assert s._verwerfen([a, b]) == 1 and s._verworfen_stand[E] is b and b.attr_hash is None
    s._verworfen_stand.clear()
    a, b = _zeile(100, satz=b"A"), _zeile(50)
    assert s._verwerfen([a, b]) == 1 and s._verworfen_stand[E] is b and b.attr_hash == b"A"


# ------------------------------------------------------------------ Was das Lebenszeichen auslässt

@pytest.mark.parametrize(("fall", "von", "bis", "bleibt"), [
    ("mitten drin", 70, 50, [(100, 70), (50, 0)]),
    ("alles", 100, 0, []),
    ("am Anfang", 120, 80, [(80, 0)]),
    ("am Ende", 20, -20, [(100, 20)]),
    ("davor", 200, 150, None),
    ("bis genau an den Anfang", 200, 100, None),
    ("danach", -10, -20, None),
    ("ab genau dem Ende", 0, -20, None),
])
async def test_luecke_aus_der_zeit_vor_dem_start(hass: HomeAssistant, db, freezer, fall, von, bis, bleibt) -> None:  # noqa: F811
    entry, s = await _s(hass, db)
    jetzt = dt_util.utcnow() - timedelta(hours=1)
    um = lambda m: jetzt - timedelta(minutes=m)  # noqa: E731
    fremd = (um(1000), um(900))
    s._lebend_frueher = [fremd, (um(100), um(0))]
    s._sicherung_offen = False
    assert s._luecke_merken(um(von), um(bis)) is (bleibt is not None), fall
    assert s._lebend_frueher == [fremd, *((um(a), um(b)) for a, b in (bleibt if bleibt is not None else [(100, 0)]))]
    assert s._sicherung_offen is (bleibt is not None), "gekürzt gehört es auf die Platte"
    assert any(a <= um(von) and b >= um(bis) for a, b in s._verworfen_zeiten), "das nächste Lebenszeichen lässt die Zeit aus"
    s._lebend_frueher = []
    await _liefern(hass, entry)


# ------------------------------------------------------------------ Kennung und Prüfung einer gesicherten Zeile

def test_kennung_des_rests_bleibt_ueber_versionen_gleich() -> None:
    """An ihr erkennt der db-server nach einem Absturz, was schon da ist – auch wenn dazwischen ein Update lag. Feste Werte: Ändert
    sich die Rechnung, kommt der letzte Rest vor dem Update doppelt."""
    zeit = datetime(2026, 12, 25, 12, 0, 1, 500000, tzinfo=dt_util.UTC)
    zeilen = [Zeile(zeit, E, 1.5, None, b"\x01", '{"b": 1, "a": 2}', "mittel", "W"), Zeile(zeit, "sensor.ü", None, "an", None, None, "letzter", None, True)]
    assert str(_rest_id_039(zeilen)) == "8344dfa9-30c9-5d24-947c-c4e9b1e52838"
    assert str(_rest_id(zeilen, "eintrag")) == "0771bcd0-2099-5037-8f65-d0d97d6b158d"
    assert len({_rest_id(zeilen, "eintrag"), _rest_id(zeilen, "anderer"), _rest_id(zeilen[:1], "eintrag"), _rest_id(zeilen[::-1], "eintrag")}) == 4


GUT = ["2026-12-25T12:00:00+00:00", E, 1.0, None, "01", "{}", "mittel", "W", False]


@pytest.mark.parametrize("kaputt", [None, {}, "x", 5, [], [0] * 8, *([*GUT[:i], w, *GUT[i + 1:]] for i, w in (
    (0, 5), (0, "2026-12-25T12:00:00"), (0, "gestern"), (1, 5), (1, ""), (1, "sensor.\x00"), (2, "1"), (2, [1]), (2, True), (2, float("nan")),
    (3, 5), (4, 5), (4, None), (5, 5), (5, None), (5, "[]"), (5, "kein JSON"), (6, "anders"), (7, ["W"]), (8, 1)))])
def test_kaputte_zeile_faellt_als_solche_auf(kaputt) -> None:
    assert Zeile.aus_json_geprueft(GUT).als_json() == GUT
    with pytest.raises(ValueError):
        Zeile.aus_json_geprueft(kaputt)


def test_unbrauchbare_einheit_bleibt_erkennbar() -> None:
    """In der Sicherung einer alten Fassung: nicht zu einem Text machen, der dann als Einheit gilt."""
    assert Zeile.aus_json([*GUT[:7], ["W"], False]).einheit == ["W"] and Zeile.aus_json([*GUT[:7], 5, False]).einheit == "5"


async def test_index_ohne_ausfall_entitaeten(hass: HomeAssistant, db) -> None:  # noqa: F811
    _entry, s = await _s(hass, db)
    s._register = {E: (1, "mittel", None), E + "#f1g": (2, "letzter", None)}
    index = s.index_entitaeten()
    assert list(index) == [E] and E in index and E + "#f1g" not in index and "sensor.gibtsnicht" not in index


def test_ausfall_markierung_ist_nur_ohne_beides() -> None:
    assert [_zeile(0, w).ist_null for w in (None, 0.0)] == [True, False]
    z = _zeile(0, None)
    z.wert_text = ""
    assert not z.ist_null


async def test_wartender_ausfall_endet_in_der_pause(hass: HomeAssistant, freezer) -> None:
    """Die Mindestdauer ist um, aber seit dem Beginn einer Sperre für alles wird nichts mehr aufgezeichnet. Kommt der Sensor darin
    zurück, gab es den Ausfall für lzs nicht."""
    db = _db()
    entry = await _profil_einrichten(hass, db, profile=[P(id="kurz", mindestdauer=60, ziele=[E])])
    s = entry.runtime_data.schreiber
    hass.states.async_set(E, "unavailable")
    await hass.async_block_till_done()
    assert E in s._fehler_wartet
    with patch.object(s, "wird_geschrieben", return_value=False):
        freezer.tick(300)
        hass.states.async_set(E, "5")
        await hass.async_block_till_done()
    assert E not in s._fehler_wartet and [z for z in s.puffer if "#" in z.entity_id] == [] and s.stats["fehler_kurz_verworfen"] == 1
