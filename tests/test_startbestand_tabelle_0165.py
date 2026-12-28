"""0.1.65: Der Abgleich beim Start als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation).

Was stand zuletzt in der Datenbank, was zeigt Home Assistant beim Start – und was muss nachgetragen werden?
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.lzs.db import Lieferung
from custom_components.lzs.schreiber_zeile import Zeile

from test_integration import FalscheDB, _einrichten, _liefern

E = "sensor.a"
TAG = 86400


def _db(vor: float | None = None, num=None, text=None, ausfall_vor: float | None = None) -> FalscheDB:
    """Datenbank, in der E zuletzt vor so vielen Sekunden diesen Wert hatte."""
    d = FalscheDB()
    if vor is not None:
        jetzt = dt_util.utcnow()
        d.register[E] = (1, "mittel", None)
        d.messung.append((jetzt - timedelta(seconds=vor), 1, num, text, None))
        d.letzte[E] = (jetzt - timedelta(seconds=vor), num, text, None if ausfall_vor is None else jetzt - timedelta(seconds=ausfall_vor))
    return d


def _zeile(vor: float, wert: float, eid: str = E) -> Zeile:
    return Zeile(zeit=dt_util.utcnow() - timedelta(seconds=vor), entity_id=eid, wert_num=wert, wert_text=None, attr_hash=None, attr_json=None,
                 art="mittel", einheit=None)


@pytest.mark.parametrize(("fall", "in_db", "wert", "vor", "soll"), [
    ("neu in der Datenbank", {}, "5", 60, (5.0, None)),
    ("unverändert", {"vor": 3600, "num": 5.0}, "5", 60, None),
    ("geändert, während HA aus war", {"vor": 3600, "num": 4.0}, "5", 60, (5.0, None)),
    ("in der Datenbank steht schon etwas Neueres", {"vor": 60, "num": 4.0}, "5", 3600, None),
    ("genau dieser Zeitpunkt steht schon da", {"vor": 60, "num": 4.0}, "5", 60, None),
    ("Text geändert", {"vor": 3600, "text": "aus"}, "an sich", 60, (None, "an sich")),
    ("Text unverändert", {"vor": 3600, "text": "aus"}, "aus", 60, None),
    ("aus Text wird Zahl", {"vor": 3600, "text": "aus"}, "5", 60, (5.0, None)),
    ("aus Zahl wird Text", {"vor": 3600, "num": 5.0}, "aus", 60, (None, "aus")),
    ("wieder da, mit demselben Wert wie vor dem Ausfall", {"vor": 3600, "num": 5.0, "ausfall_vor": 1800}, "5", 60, (5.0, None)),
    ("Zustand ist älter als der Ausfall", {"vor": 3600, "num": 5.0, "ausfall_vor": 1800}, "6", 2400, None),
    ("Zustand vom Beginn des Ausfalls", {"vor": 3600, "num": 5.0, "ausfall_vor": 1800}, "6", 1800, None),
    ("ungültig", {"vor": 3600, "num": 5.0}, "unavailable", 60, None),
])
async def test_was_beim_start_nachgetragen_wird(hass: HomeAssistant, freezer, fall, in_db, wert, vor, soll) -> None:
    db = _db(**in_db)
    alt = len(db.messung)
    zeit = dt_util.utcnow() - timedelta(seconds=vor)
    hass.states.async_set(E, wert, timestamp=zeit.timestamp())
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert [(r[0], r[2], r[3]) for r in db.messung[alt:]] == ([] if soll is None else [(zeit, *soll)]), fall


async def test_seit_acht_tagen_unveraendert_zaehlt_ab_jetzt(hass: HomeAssistant, freezer) -> None:
    """Älter als sieben Tage läge die Zeile in der Quarantäne. Gültig ist der Wert nachweislich jetzt."""
    db = FalscheDB()
    hass.states.async_set(E, "5", timestamp=(dt_util.utcnow() - timedelta(days=8)).timestamp())
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert [(r[0], r[2]) for r in db.messung] == [(dt_util.utcnow(), 5.0)]
    assert entry.runtime_data.schreiber.stats["startbestand_beobachtet"] == 1


@pytest.mark.parametrize(("im_puffer_vor", "soll"), [(120, 1), (60, 0), (30, 0)])
async def test_noch_nicht_gelieferte_zeile_zaehlt_mit(hass: HomeAssistant, freezer, im_puffer_vor: int, soll: int) -> None:
    db = _db(3600, 4.0)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    jetzt = dt_util.utcnow()
    hass.states.async_set(E, "5", timestamp=(jetzt - timedelta(seconds=60)).timestamp())
    await hass.async_block_till_done()
    s.puffer = [_zeile(im_puffer_vor, 4.5)]
    await s.startbestand()
    assert len(s.puffer) == 1 + soll


# ------------------------------------------------------------------ Stand vom Start, der sich schon wieder geändert hat

async def _mit_stand(hass, freezer, db, vor: float, wert: str = "5", **optionen):
    """Beim Start stand E auf wert (seit so vielen Sekunden), inzwischen steht dort etwas anderes."""
    entry = await _einrichten(hass, db, **optionen)
    s = entry.runtime_data.schreiber
    zeit = dt_util.utcnow() - timedelta(seconds=vor)
    s._start_staende = {E: State(E, wert, {}, last_changed=zeit, last_updated=zeit)}
    hass.states.async_set(E, "99")
    await hass.async_block_till_done()
    s.puffer.clear()
    return s, zeit


@pytest.mark.parametrize(("fall", "in_db", "puffer", "vor", "soll"), [
    ("davor stand etwas anderes", {"vor": 3600, "num": 4.0}, [], 600, 1),
    ("davor stand dasselbe", {"vor": 3600, "num": 5.0}, [], 600, 0),
    ("genau diese Zeile ist schon da, mit gerundetem Wert", {"vor": 600, "num": 5.01}, [], 600, 0),
    ("im Puffer steht dazwischen dasselbe", {"vor": 3600, "num": 4.0}, [(700, 5.0)], 600, 0),
    ("im Puffer steht danach dasselbe: zählt nicht als davor", {"vor": 3600, "num": 4.0}, [(300, 5.0)], 600, 1),
    ("im Puffer zählt die jüngste davor", {"vor": 3600, "num": 4.0}, [(700, 4.5), (800, 5.0)], 600, 1),
    ("im Puffer zählt die jüngste davor, andersherum", {"vor": 3600, "num": 4.0}, [(800, 4.5), (700, 5.0)], 600, 0),
    ("die Zeile im Puffer ist älter als die in der Datenbank", {"vor": 3600, "num": 5.0}, [(7200, 4.0)], 600, 0),
    ("älter als sieben Tage", {"vor": 9 * TAG, "num": 4.0}, [], 8 * TAG, 0),
    ("noch nie gespeichert", {}, [], 600, 1),
])
async def test_startwert_schon_wieder_geaendert(hass: HomeAssistant, freezer, fall, in_db, puffer, vor, soll) -> None:
    s, zeit = await _mit_stand(hass, freezer, _db(**in_db), vor)
    s.puffer = [_zeile(v, w) for v, w in puffer] + [_zeile(10, 1.0, "sensor.fremd")]
    vorher = len(s.puffer)
    letzte: dict = {}
    assert await s._startwerte_nachtragen(letzte) == soll, fall
    neu = s.puffer[vorher:]
    assert [(z.zeit, z.wert_num) for z in neu] == [(zeit, 5.0)] * soll
    assert letzte == ({E: (zeit, 5.0, None, None)} if soll else {})
    s.puffer = [_zeile(v, w) for v, w in puffer]
    letzte = {E: (zeit - timedelta(1), 3.0, None, None)}
    await s._startwerte_nachtragen(letzte)
    assert letzte[E][1] == (5.0 if soll else 3.0), "Älteres aus der Datenbank gilt danach nicht mehr"


async def test_startwert_aelter_als_das_letzte_in_der_db(hass: HomeAssistant, freezer) -> None:
    """Der Vergleich danach darf nicht hinter das zurückfallen, was die Datenbank schon weiß."""
    s, _zeit = await _mit_stand(hass, freezer, _db(3600, 4.0), 600)
    neuer: tuple[datetime, float, None, None] = (dt_util.utcnow() - timedelta(seconds=100), 7.0, None, None)
    letzte = {E: neuer}
    assert await s._startwerte_nachtragen(letzte) == 1 and letzte == {E: neuer}


async def test_startwert_nicht_mehr_gespeichert(hass: HomeAssistant, freezer) -> None:
    s, _zeit = await _mit_stand(hass, freezer, _db(3600, 4.0), 600, exc_entities=[E])
    assert await s._startwerte_nachtragen({}) == 0 and s.puffer == []


async def test_startwert_laesst_den_attributmerker_stehen(hass: HomeAssistant, freezer) -> None:
    """Die nachgetragene Zeile liegt vor allem, was schon unterwegs ist: Was dort zuletzt an Attributen galt, gilt weiter."""
    s, zeit = await _mit_stand(hass, freezer, _db(3600, 4.0), 600, attribute_muster=["*"])
    merker = (b"spaeter", None, dt_util.utcnow())
    s._letzter_attr[E] = merker
    s._start_staende[E] = State(E, "5", {"x": 1}, last_changed=zeit, last_updated=zeit)
    assert await s._startwerte_nachtragen({}) == 1
    assert s._letzter_attr[E] is merker and '"x"' in (s.puffer[-1].attr_json or "")
    s._letzter_attr.pop(E)
    s._start_staende[E] = State(E, "6", {"x": 1}, last_changed=zeit, last_updated=zeit)
    s.puffer.clear()
    assert await s._startwerte_nachtragen({}) == 1 and s._letzter_attr.get(E, (None,))[0] != b"spaeter"


# ------------------------------------------------------------------ Home Assistant startet noch

async def test_ha_startet_noch(hass: HomeAssistant, freezer) -> None:
    """lzs ist schon eingerichtet, HA aber noch nicht fertig gestartet: Werte zählen, Ausfälle erst nach der Startsperre."""
    db = FalscheDB()
    db.mit_fehler = True
    hass.set_state(CoreState.starting)
    entry = await _einrichten(hass, db, startsperre=60, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    assert s._in_startsperre() and not s._gestartet and s._lebend_bis is None
    for eid, w in ((E, "unavailable"), ("sensor.b", "5"), ("sensor.c", "unavailable")):
        hass.states.async_set(eid, w)
    await hass.async_block_till_done()
    assert [(z.entity_id, z.wert_num) for z in s.puffer] == [("sensor.b", 5.0)] and s.stats["verworfen_start"] == 2
    freezer.tick(30)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert s._gestartet and s._in_startsperre(), "ab jetzt läuft die Startsperre"
    hass.states.async_set("sensor.c", "7")
    ende = s._start_bis
    freezer.tick(60)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not s._in_startsperre() and s.fehler.offene() == [E], "nur wer dann noch weg ist"
    await _liefern(hass, entry)
    assert [(r[0], r[2]) for r in db.messung if r[1] == db.nr(E + "#f1g")] == [(ende, 2.0)]


async def test_startsperre_neu_gesetzt(hass: HomeAssistant, freezer) -> None:
    """Meldet HA den Start ein zweites Mal, gilt nur das neue Ende der Startsperre."""
    db = FalscheDB()
    db.mit_fehler = True
    entry = await _einrichten(hass, db, startsperre=60, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    enden, echt = [], s._startsperre_ende
    s._startsperre_ende = lambda jetzt: (enden.append(jetzt), echt(jetzt))
    await s._ha_gestartet(hass)
    freezer.tick(30)
    await s._ha_gestartet(hass)
    for schritt, soll in ((30, 0), (30, 1), (60, 1)):
        freezer.tick(schritt)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert len(enden) == soll, schritt


# ------------------------------------------------------------------ Offene Ausfälle beim Start

@pytest.mark.parametrize(("fall", "aendern", "geht"), [
    ("alles bereit", {}, True), ("nichts verpasst", {"_fehler_verpasst": False}, False), ("Startsperre läuft", {"_sperre_vorbei": None}, False),
    ("Stand noch unbekannt", {"_startbestand_offen": True}, False), ("beendet", {"_beendet": True}, False),
])
async def test_verpasste_ausfaelle_erst_wenn_alles_bekannt_ist(hass: HomeAssistant, freezer, fall, aendern, geht) -> None:
    db = FalscheDB()
    db.mit_fehler = True
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    hass.states.async_set(E, "unavailable")
    hass.states.async_set("sensor.vorgemerkt", "unavailable")
    await hass.async_block_till_done()
    s.fehler.vergessen(E)
    s.fehler.vergessen("sensor.vorgemerkt")
    s.puffer.clear()
    s._fehler_unterdrueckt["sensor.vorgemerkt"] = None          # Sperre eben entfernt: _profil_minute kümmert sich
    s._fehler_verpasst = True
    vorher = {k: getattr(s, k) for k in aendern}
    for k, v in aendern.items():
        setattr(s, k, v)
    s._fehler_nachpruefen()
    assert [z.entity_id for z in s.puffer] == ([E + "#f1g"] if geht else []), fall
    assert s._fehler_verpasst is (not geht and fall != "nichts verpasst"), "sonst später"
    for k, v in vorher.items():
        setattr(s, k, v)
    if not geht:
        hass.set_state(CoreState.stopping)
        s._fehler_verpasst = True
        s._fehler_nachpruefen()
        hass.set_state(CoreState.running)
        assert s.puffer == [], "beim Herunterfahren zählt nichts"
        db.mit_fehler = False
        s._fehler_nachpruefen()
        assert s.puffer == [] and s._fehler_verpasst, "der db-server kennt noch keine Ausfälle"
        merker = s._verpasst_ab = {E: dt_util.utcnow() - timedelta(hours=1)}
        s._fehler_nachpruefen()
        assert s._verpasst_ab is merker and s._verpasst_ab == {E: merker[E]}, "ab wann er zählt, bleibt gemerkt"


@pytest.mark.parametrize(("fall", "in_db", "im_puffer", "bekannt", "zustand", "soll"), [
    ("läuft, und die Datenbank weiß es", 2, False, None, "unavailable", []),
    ("in der Datenbank steht nichts", None, False, 2, "unavailable", [2.0]),
    ("steht noch im Puffer", None, True, 2, "unavailable", []),
    ("in der Datenbank läuft er, hier ist er beendet", 2, False, 0, "unavailable", [0.0]),
    ("wieder da, die Datenbank weiß es nicht", 2, False, None, "5", [0.0]),
    ("wieder da, nur hier bekannt", None, True, 2, "5", [0.0]),
    ("Zeile ohne Code", "leer", False, None, "5", []),
])
async def test_ausfall_stand_aus_der_datenbank(hass: HomeAssistant, freezer, fall, in_db, im_puffer, bekannt, zustand, soll) -> None:
    db = FalscheDB()
    db.mit_fehler = True
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    s.opt = {**s.opt, "startsperre": 0}
    seit = dt_util.utcnow() - timedelta(minutes=30)
    hass.states.async_set(E, zustand, timestamp=(seit + timedelta(minutes=10)).timestamp())
    await hass.async_block_till_done()
    s.puffer.clear()
    s.fehler.vergessen(E)
    name = E + "#f1g"
    if in_db is not None:
        db.register[name] = (90, "letzter", None)
        db.letzte[name] = (seit, None if in_db == "leer" else float(in_db), None, None)
    if im_puffer:
        s.puffer.append(_zeile(1800, 2.0, name))
    if bekannt is not None:
        s.fehler.laden(E, bekannt)
    vorher = len(s.puffer)
    await s.startbestand()
    assert [z.wert_num for z in s.puffer[vorher:] if z.entity_id == name] == soll, fall


async def test_offene_lieferung_zaehlt_wie_der_puffer(hass: HomeAssistant, freezer) -> None:
    """Was gerade unterwegs ist, steht noch nicht in der Datenbank, kommt aber: nicht noch einmal nachtragen."""
    db = _db(3600, 4.0)
    s, zeit = await _mit_stand(hass, freezer, db, 600)
    s.offen = Lieferung([(zeit - timedelta(seconds=30), 1, 5.0, None, None), (zeit - timedelta(seconds=40), 1, 4.0, None, None)])
    assert await s._startwerte_nachtragen({}) == 0, "derselbe Wert kam kurz davor"
    s.offen = Lieferung([(zeit + timedelta(seconds=30), 1, 5.0, None, None)])
    assert await s._startwerte_nachtragen({}) == 1
    s.puffer.clear()
    s._start_staende = {}
    jetzt = dt_util.utcnow()
    for vor, soll in ((0, 0), (5, 1)):
        s.offen = Lieferung([(jetzt - timedelta(seconds=vor), 1, 98.0, None, None), (jetzt - timedelta(seconds=900), 1, 97.0, None, None),
                             (jetzt, 77, 1.0, None, None)])
        await s.startbestand()
        assert len(s.puffer) == soll, vor
        s.puffer.clear()
    s.offen = None
