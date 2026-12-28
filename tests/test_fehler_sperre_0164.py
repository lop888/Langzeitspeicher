"""0.1.64: Gesperrte Ausfälle bleiben draußen – beim Herunterfahren, beim Verschieben einer Sperre und nach dem Start.

Anlass (25.12.2026): Nach einem HA-Neustart standen gesperrte Entitäten als „läuft“ in der Ausfall-Liste.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er, label_registry as lr
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.lzs.const import SPERRE_KARENZ_S, VERSCHWUNDEN_S
from schreiber_teile import im_schreiber
from test_integration import _liefern
from test_profile_0129 import FENSTER_JETZT, FENSTER_VORBEI, P, _db, _einrichten, _optionen, _uhr, _zeilen
from test_pruefung_0148 import DB as OfflineDB, _offline, _sperre_abwarten


def _codes(db, eid) -> list[float]:
    return [w for _, w in _zeilen(db, eid + "#f1g")] if eid + "#f1g" in db.register else []


def _weg(hass, *eids) -> None:
    for e in eids:
        hass.states.async_set(e, "on")
        hass.states.async_set(e, "unavailable")


async def _spaeter(hass, entry, sekunden: float) -> None:
    """Minutentakt nach so vielen Sekunden, dann liefern."""
    s = entry.runtime_data.schreiber
    s._karenz = {e: t - sekunden for e, t in s._karenz.items()}
    s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)


async def _neustart(hass, entry, db, zwischendurch=None) -> None:
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        if zwischendurch:
            zwischendurch()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)


# ------------------------------------------------------------------ HA fährt herunter

@pytest.mark.parametrize("stand", [CoreState.stopping, CoreState.final_write])
@pytest.mark.parametrize("optionen", [{}, {"ungueltig_modus": "null"}, {"profile": [P(mindestdauer=1, ziele=["switch.*"])]}])
async def test_herunterfahren_ist_kein_ausfall(hass: HomeAssistant, stand, optionen) -> None:
    db = _db()
    entry = await _einrichten(hass, db, **optionen)
    s = entry.runtime_data.schreiber
    hass.states.async_set("switch.a", "on")
    hass.states.async_set("sensor.wert", "1")
    await hass.async_block_till_done()
    hass.set_state(stand)
    hass.states.async_set("switch.a", "unavailable")      # die Integration trennt sich von ihrem Gerät
    hass.states.async_set("sensor.wert", "2")             # Werte zählen bis zum Schluss
    await hass.async_block_till_done()
    await s._beim_beenden(None)
    assert _codes(db, "switch.a") == []
    assert [w for _, w in _zeilen(db, "sensor.wert")] == [1.0, 2.0]
    assert [r[2:4] for r in db.messung if r[1] == db.nr("switch.a")] == [(1.0, None)]      # keine Ausfall-Markierung


async def test_echter_ausfall_vor_dem_herunterfahren_bleibt(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    hass.set_state(CoreState.stopping)
    hass.states.async_set("switch.a", "unknown")
    await hass.async_block_till_done()
    await entry.runtime_data.schreiber._beim_beenden(None)
    assert _codes(db, "switch.a") == [2.0]


async def test_herunterfahren_haelt_auch_die_takte_an(hass: HomeAssistant) -> None:
    """Startsperre oder Zeitfenster enden genau, während HA herunterfährt."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(wann=FENSTER_JETZT(), ziele=["switch.b"])])
    s = entry.runtime_data.schreiber
    _weg(hass, "switch.b")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[P(wann=FENSTER_VORBEI(), ziele=["switch.b"])])
    s._karenz.clear()
    hass.set_state(CoreState.stopping)
    hass.states.async_set("switch.a", "unavailable")
    await hass.async_block_till_done()
    s._startsperre_ende(dt_util.utcnow())
    s._profil_minute(dt_util.utcnow())
    await s._beim_beenden(None)
    assert _codes(db, "switch.a") == _codes(db, "switch.b") == []


async def test_beenden_schreibt_was_die_mindestdauer_erreicht_hat(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(mindestdauer=10, ziele=["switch.*"])])
    s = entry.runtime_data.schreiber
    _weg(hass, "switch.kurz", "switch.lang")
    await hass.async_block_till_done()
    s._fehler_wartet["switch.lang"][2] = dt_util.utcnow() - timedelta(seconds=1)
    await s._beim_beenden(None)
    assert _codes(db, "switch.lang") == [2.0] and _codes(db, "switch.kurz") == []


# ------------------------------------------------------------------ Sperre verschieben

def A(ziele) -> dict:
    return P(id="a", name="Philips TV aus", prio=40, ziele=["x.y", *ziele])


def B(ziele) -> dict:
    return P(id="b", name="pv daten", prio=54, ziele=["sensor.z", *ziele])


@pytest.mark.parametrize("ereignis_dazwischen", [False, True])
async def test_sperre_in_ein_anderes_profil_verschoben(hass: HomeAssistant, ereignis_dazwischen) -> None:
    """25.12., 10:51:18 aus dem einen Profil entfernt, 10:52:00,5 im anderen eingetragen. Der Minutentakt lief dazwischen."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[A(["switch.inverter*"]), B([])])
    _weg(hass, "switch.inverter_3")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[A([]), B([])])
    await _spaeter(hass, entry, 42)
    if ereignis_dazwischen:
        hass.states.async_set("switch.inverter_3", "unknown")
        await hass.async_block_till_done()
        await _spaeter(hass, entry, 0)
    await _optionen(hass, entry, profile=[A([]), B(["switch.inverter*"])])
    await _spaeter(hass, entry, SPERRE_KARENZ_S + 60)
    assert _codes(db, "switch.inverter_3") == []
    # und sie ist wirklich gesperrt
    await _neustart(hass, entry, db)
    assert _codes(db, "switch.inverter_3") == []


async def test_sperre_endgueltig_entfernt(hass: HomeAssistant) -> None:
    """Bleibt sie weg, zählt der laufende Ausfall nach der Wartezeit – ab da, nicht rückwirkend."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[A(["switch.a"])])
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[A([])])
    await _spaeter(hass, entry, SPERRE_KARENZ_S - 5)
    assert _codes(db, "switch.a") == []
    vorher = dt_util.utcnow()
    await _spaeter(hass, entry, 10)
    assert _codes(db, "switch.a") == [2.0] and _zeilen(db, "switch.a#f1g")[0][0] >= vorher
    hass.states.async_set("switch.a", "on")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, "switch.a") == [2.0, 0.0]


async def test_wieder_gueltig_waehrend_der_wartezeit(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, profile=[A(["switch.a"])])
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[A([])])
    hass.states.async_set("switch.a", "on")
    await hass.async_block_till_done()
    await _spaeter(hass, entry, SPERRE_KARENZ_S + 60)
    assert _codes(db, "switch.a") == []
    # Was nie gesperrt war, zählt auch in der Wartezeit sofort
    await _optionen(hass, entry, profile=[A(["x.z"])])
    _weg(hass, "switch.b")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, "switch.b") == [2.0]


# ------------------------------------------------------------------ Sperre auf einen laufenden Ausfall

LAUFEND = [2.0]
ZU = [2.0, 0.0]


@pytest.mark.parametrize(("optionen", "soll"), [
    (lambda: {"profile": [P(ziele=["switch.a"])]}, ZU),
    (lambda: {"profile": [P(ziele=["switch.*"]), P(id="n", name="N", prio=5, wann=FENSTER_JETZT(), ziele=["switch.a"])]}, ZU),
    (lambda: {"fehler_ausnahmen": ["switch.a"]}, ZU),
    (lambda: {"nie_senden": ["switch.a"]}, ZU),
    (lambda: {"profile": [P(was="entitaet", ziele=["switch.a"])]}, ZU),
    (lambda: {"profile": [P(wann=FENSTER_JETZT(), ziele=["switch.a"])]}, LAUFEND),            # nur zeitweise gesperrt
    (lambda: {"profile": [P(was="entitaet", wann=FENSTER_JETZT(), ziele=["switch.a"])]}, LAUFEND),
    # zeitweise gesperrt, sonst durch einen Filter ausgeschlossen: nie (Zufallstest, Saat 24)
    (lambda: {"profile": [P(was="entitaet", wann=FENSTER_JETZT(), ziele=["switch.a"])], "exc_entities": ["switch.a"]}, ZU),
    (lambda: {"profile": [P(mindestdauer=10, ziele=["switch.a"])]}, LAUFEND),                 # lange Ausfälle sollen bleiben
    (lambda: {"profile": [P(ziele=["switch.b"])]}, LAUFEND),
    (lambda: {"profile": [P(ziele=["switch.a"]), P(id="f", name="F", prio=5, art="freigabe", ziele=["switch.a"])]}, LAUFEND),
    (lambda: {"profile": [P(ziele=["switch.a"]), P(id="f", name="F", prio=5, art="freigabe", wann=FENSTER_VORBEI(),
                                                   ziele=["switch.a"])]}, LAUFEND),           # tagsüber wieder erlaubt
    (lambda: {"profile": [P(ziele=["switch.a"]), P(id="f", name="F", prio=50, art="freigabe", wann=FENSTER_JETZT(),
                                                   ziele=["switch.a"])]}, ZU),                # kommt nie zum Zug
    (lambda: {"profile": [P(ziele=["switch.a"])], "immer_senden": ["switch.a"]}, LAUFEND),
])
@pytest.mark.parametrize("bei", ["aenderung", "neustart"])
async def test_sperre_schliesst_laufenden_ausfall(hass: HomeAssistant, optionen, soll, bei) -> None:
    db, optionen = _db(), optionen()
    entry = await _einrichten(hass, db)
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, "switch.a") == LAUFEND
    if bei == "aenderung":
        await _optionen(hass, entry, **optionen)
        await _liefern(hass, entry)
    else:
        # Stand von 0.1.63: Die Sperre gibt es schon, der Ausfall steht noch offen in der Datenbank
        await _neustart(hass, entry, db, lambda: hass.config_entries.async_update_entry(
            entry, options={**entry.options, **optionen}))
    assert _codes(db, "switch.a") == soll
    await _neustart(hass, entry, db)
    await _spaeter(hass, entry, SPERRE_KARENZ_S + 60)
    assert _codes(db, "switch.a") == soll                    # bleibt so, nichts doppelt


async def test_sperre_weg_ausfall_zaehlt_wieder(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[P(ziele=["switch.a"])])
    await _optionen(hass, entry, profile=[])
    await _spaeter(hass, entry, SPERRE_KARENZ_S + 60)
    assert _codes(db, "switch.a") == [2.0, 0.0, 2.0]


@pytest.mark.parametrize("neu", [
    lambda: {"profile": [P(ziele=["switch.a"])]},
    lambda: {"fehler_ausnahmen": ["switch.a"], "profile": []},
    # gerade gesperrt, zu einer anderen Uhrzeit nicht (Zufallstest, Saat 515)
    lambda: {"profile": [P(wann=FENSTER_JETZT(), ziele=["switch.a"])]},
    lambda: {"profile": [P(wann=FENSTER_VORBEI(), mindestdauer=5, ziele=["switch.*"])], "fehler_ausnahmen": ["switch.a"]},
])
async def test_sperre_verwirft_wartenden_ausfall(hass: HomeAssistant, neu) -> None:
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(mindestdauer=60, ziele=["switch.a"])])
    s = entry.runtime_data.schreiber
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    assert list(s._fehler_wartet) == ["switch.a"]
    s._fehler_wartet["switch.a"][2] = dt_util.utcnow() + timedelta(milliseconds=50)
    await _optionen(hass, entry, **neu())
    assert not s._fehler_wartet
    await asyncio.sleep(0.1)
    s._fehler_faellig()
    await _spaeter(hass, entry, SPERRE_KARENZ_S + 60)
    assert _codes(db, "switch.a") == []


@pytest.mark.parametrize("vorher", [{"fehler_ausnahmen": ["switch.a"]}, {"exc_entities": ["switch.a"]},
                                    {"nie_senden": ["switch.a"]}, {"fehler_entitaeten": False},
                                    {"profile": [P(was="entitaet", ziele=["switch.a"])]}])
async def test_auch_ausnahme_und_ausschluss_zaehlen_nach_dem_aufheben(hass: HomeAssistant, vorher) -> None:
    """Bis 0.1.63 fehlte ein laufender Ausfall danach, bis sich der Sensor änderte oder HA neu startete."""
    db = _db()
    entry = await _einrichten(hass, db, **vorher)
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    await _spaeter(hass, entry, 0)
    assert _codes(db, "switch.a") == []
    await _optionen(hass, entry, fehler_ausnahmen=[], exc_entities=[], nie_senden=[], fehler_entitaeten=True, profile=[])
    await _spaeter(hass, entry, SPERRE_KARENZ_S - 5)
    assert _codes(db, "switch.a") == []
    await _spaeter(hass, entry, 10)
    assert _codes(db, "switch.a") == LAUFEND


@pytest.mark.parametrize("bei", ["aenderung", "neustart"])
async def test_ausfall_erfassung_abgeschaltet(hass: HomeAssistant, bei) -> None:
    """Vorher blieb in der Liste für immer „läuft“ stehen, was beim Abschalten offen war."""
    db = _db()
    entry = await _einrichten(hass, db)
    _weg(hass, "switch.a", "switch.b")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    if bei == "aenderung":
        await _optionen(hass, entry, fehler_entitaeten=False)
    else:       # schon mit einer früheren Fassung abgeschaltet: offen ist es nur noch in der Datenbank
        await _neustart(hass, entry, db, lambda: hass.config_entries.async_update_entry(
            entry, options={**entry.options, "fehler_entitaeten": False}))
    hass.states.async_set("switch.b", "on")
    await hass.async_block_till_done()
    await _spaeter(hass, entry, 60)
    assert _codes(db, "switch.a") == _codes(db, "switch.b") == ZU


async def test_ausschluss_ueber_ein_label(hass: HomeAssistant) -> None:
    """Wer ein Label vergibt statt eine Einstellung zu ändern: Auch dann endet der offene Ausfall."""
    db = _db()
    label = lr.async_get(hass).async_create("weg").label_id
    eid = er.async_get(hass).async_get_or_create("switch", "test", "a", suggested_object_id="a").entity_id
    entry = await _einrichten(hass, db, exc_labels=[label])
    _weg(hass, eid)
    await hass.async_block_till_done()
    er.async_get(hass).async_update_entity(eid, labels={label})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, eid) == ZU


async def test_label_wirkt_trotz_staendiger_meldungen(hass: HomeAssistant) -> None:
    """Meldet eine Integration alle paar Sekunden etwas an ihrem Gerät, wartet das neue Label nicht endlos auf Ruhe."""
    db = _db()
    label = lr.async_get(hass).async_create("weg").label_id
    reg = er.async_get(hass)
    eid, laut = (reg.async_get_or_create("switch", "test", n, suggested_object_id=n).entity_id for n in ("a", "laut"))
    entry = await _einrichten(hass, db, exc_labels=[label])
    s = entry.runtime_data.schreiber
    hass.states.async_set(laut, "on")
    _weg(hass, eid)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    merkmale = s._fakten[laut]
    reg.async_update_entity(eid, labels={label})
    assert s._fakten[laut] is merkmale                       # die übrigen Entitäten müssen nicht neu beurteilt werden
    for i in range(12):
        s._vorschau_frist -= 5                              # fünf Sekunden später
        reg.async_update_entity(laut, name=f"Name {i}")
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, eid) == ZU


@pytest.mark.parametrize("optionen", [{}, {"immer_senden": ["switch.*"]},
                                      {"profile": [P(art="freigabe", was="entitaet", ziele=["switch.*"])]}])
@pytest.mark.parametrize("wie", ["modus", "label", "neustart"])
async def test_beta_nur_noch_mit_test_label(hass: HomeAssistant, optionen, wie) -> None:
    """Die Beta zeichnet nur noch Entitäten mit dem Test-Label auf: Die Ausfälle der übrigen enden, auch wenn sie in
    „Immer senden“ stehen (das Label geht vor)."""
    db = _db()
    label = lr.async_get(hass).async_create("test").label_id
    reg = er.async_get(hass)
    mit, ohne = (reg.async_get_or_create("switch", "test", n, suggested_object_id=n).entity_id for n in ("mit", "ohne"))
    reg.async_update_entity(mit, labels={label})
    if wie == "label":
        reg.async_update_entity(ohne, labels={label})
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_label=label,
                                  beta_modus="nur_label" if wie == "label" else "durchgehend", **optionen)
        _weg(hass, mit, ohne)
        await hass.async_block_till_done()
        await _liefern(hass, entry)
        assert _codes(db, mit) == _codes(db, ohne) == LAUFEND
        if wie == "label":
            reg.async_update_entity(ohne, labels=set())
            await hass.async_block_till_done()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
            await hass.async_block_till_done()
        elif wie == "modus":
            await _optionen(hass, entry, beta_modus="nur_label")
        else:
            await _neustart(hass, entry, db, lambda: hass.config_entries.async_update_entry(
                entry, options={**entry.options, "beta_modus": "nur_label"}))
        await _spaeter(hass, entry, SPERRE_KARENZ_S + 1)
        assert _codes(db, mit) == LAUFEND and _codes(db, ohne) == ZU


@pytest.mark.parametrize("vorher", [{"exc_entities": ["sensor.zaehler"]}, {"nie_senden": ["sensor.zaehler"]},
                                    {"profile": [P(was="entitaet", ziele=["sensor.z*"])]}, {"standard": "nichts"}])
async def test_wieder_aufgenommen_mit_aktuellem_wert(hass: HomeAssistant, vorher) -> None:
    """Ein Gaszähler steht bei 100, wird ausgeschlossen, läuft auf 150 und wird wieder aufgenommen. Bis zur nächsten Änderung
    (womöglich Stunden) galt weiter 100."""
    db = _db()
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.zaehler", "100", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.anders", "1")
    await hass.async_block_till_done()
    await _optionen(hass, entry, **vorher)
    hass.states.async_set("sensor.zaehler", "150", {"state_class": "total_increasing"})
    await hass.async_block_till_done()
    await _spaeter(hass, entry, 60)
    assert db.werte("sensor.zaehler") == [(100.0, None)]
    ab = dt_util.utcnow()
    await _optionen(hass, entry, exc_entities=[], nie_senden=[], profile=[], standard="alles")
    await _spaeter(hass, entry, 60)
    assert db.werte("sensor.zaehler") == [(100.0, None), (150.0, None)]
    assert _zeilen(db, "sensor.zaehler")[-1][0] >= ab
    await _spaeter(hass, entry, 60)
    await _optionen(hass, entry, nie_senden=["x.y"])
    await _spaeter(hass, entry, 60)
    assert len(db.werte("sensor.zaehler")) == 2                                        # nur einmal
    assert len(db.werte("sensor.anders")) == (2 if "standard" in vorher else 1)        # nur wer ausgeschlossen war


async def test_label_nimmt_auf_und_schliesst_aus(hass: HomeAssistant) -> None:
    db = _db()
    label = lr.async_get(hass).async_create("dabei").label_id
    reg = er.async_get(hass)
    eids = [reg.async_get_or_create("sensor", "test", n, suggested_object_id=n).entity_id for n in ("da", "weg")]
    entry = await _einrichten(hass, db, standard="nichts", inc_labels=[label])
    hass.states.async_set(eids[0], "7")
    hass.states.async_set(eids[1], "unavailable")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))      # die Vorschau vom Einrichten
    await hass.async_block_till_done()
    await _spaeter(hass, entry, 0)
    assert not db.messung
    for e in eids:
        reg.async_update_entity(e, labels={label})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=22))
    await hass.async_block_till_done()
    await _spaeter(hass, entry, 0)
    assert db.werte(eids[0]) == [(7.0, None)] and _codes(db, eids[1]) == []
    await _spaeter(hass, entry, SPERRE_KARENZ_S + 1)
    assert _codes(db, eids[1]) == LAUFEND


async def test_fenster_endet_in_der_startsperre(hass: HomeAssistant) -> None:
    """HA startet um 6:59, das Zeitfenster endet um 7:00, der Wechselrichter meldet sich um 7:01 (Zufallstest, Saat 416)."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(was="entitaet", wann=FENSTER_JETZT(), ziele=["sensor.*"])], startsperre=60)
    s = entry.runtime_data.schreiber
    for e in ("sensor.weg", "sensor.da"):
        hass.states.async_set(e, "1")
        hass.states.async_set(e, "unavailable" if e == "sensor.weg" else "5")
    await hass.async_block_till_done()
    assert s._in_startsperre() and set(s._werte_gesperrt) >= {"sensor.weg", "sensor.da"}
    with patch.object(type(s), "profil_aktiv", return_value=False):
        s._profil_minute(dt_util.utcnow())
        await _liefern(hass, entry)
        assert _codes(db, "sensor.weg") == [] and db.werte("sensor.da") == [(5.0, None)]
        s._sperre_ende()
        s._start_bis = dt_util.utcnow()
        s._startsperre_ende(dt_util.utcnow())
        s._profil_minute(dt_util.utcnow())
        await _liefern(hass, entry)
    assert _codes(db, "sensor.weg") == LAUFEND and db.werte("sensor.da") == [(5.0, None)]


async def test_wartezeit_gilt_je_entitaet(hass: HomeAssistant) -> None:
    """Wer ständig etwas an den Profilen ändert (Automation), hält damit nicht jeden anderen Ausfall auf."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[A(["switch.a"]), B(["switch.b", "switch.c"])])
    s = entry.runtime_data.schreiber
    _weg(hass, "switch.a", "switch.b", "switch.c")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[A([]), B(["switch.b", "switch.c"])])
    assert list(s._karenz) == ["switch.a"]
    for i in range(6):
        await _spaeter(hass, entry, 55)
        await _optionen(hass, entry, profile=[A([f"x.y{i}"]), B(["switch.c"])], intervall=5 + i)
    assert _codes(db, "switch.a") == [2.0]                   # 330 s nach dem Entfernen
    assert _codes(db, "switch.b") == []                      # erst 275 s
    await _spaeter(hass, entry, 55)
    assert _codes(db, "switch.b") == [2.0] and _codes(db, "switch.c") == []


async def test_fensterende_wartet_nicht(hass: HomeAssistant) -> None:
    """Nur eine geänderte Einstellung löst die Wartezeit aus, nicht das Ende eines Zeitfensters."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(wann=FENSTER_JETZT(), ziele=["switch.a"])])
    s = entry.runtime_data.schreiber
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    await _optionen(hass, entry, intervall=7)
    assert not s._karenz
    with patch.object(type(s), "profil_aktiv", return_value=False):
        s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)
    assert _codes(db, "switch.a") == [2.0]


# ------------------------------------------------------------------ Codes (Zufallstest, Saat 3328)

async def test_mindestdauer_gilt_nicht_mehr(hass: HomeAssistant) -> None:
    """Der wartende Ausfall zählt ab seinem Beginn, mit dem letzten Code, und nur einmal."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(mindestdauer=10, ziele=["switch.a"])])
    s = entry.runtime_data.schreiber
    hass.states.async_set("switch.a", "on")
    hass.states.async_set("switch.a", "unknown")
    await hass.async_block_till_done()
    beginn = hass.states.get("switch.a").last_updated
    await _optionen(hass, entry, profile=[])
    hass.states.async_set("switch.a", "unavailable")
    await hass.async_block_till_done()
    assert not s._fehler_wartet
    s._fehler_faellig()
    await _liefern(hass, entry)
    assert _zeilen(db, "switch.a#f1g") == [(beginn, 2.0)]


async def test_code_wechselt_im_sperrfenster(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("switch.a", "on")
    hass.states.async_set("switch.a", "unknown")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[P(wann=FENSTER_JETZT(), ziele=["switch.a"])])
    hass.states.async_set("switch.a", "unavailable")
    await hass.async_block_till_done()
    await _spaeter(hass, entry, 0)
    assert _codes(db, "switch.a") == [1.0]
    with patch.object(type(s), "profil_aktiv", return_value=False):
        await _spaeter(hass, entry, 60)
    assert _codes(db, "switch.a") == [1.0, 2.0]


@pytest.mark.parametrize("startsperre", [0, 60])
async def test_fensterende_nach_einem_neustart(hass: HomeAssistant, startsperre) -> None:
    """HA startet mitten im Sperrfenster neu. Was seinen Zustand schon vor lzs hatte und ihn nicht mehr ändert, fehlte nach
    dem Fensterende: der neue Wert ebenso wie der Ausfall (Vergleich Import gegen Betrieb, Saat 306)."""
    db = _db()
    sperre = [P(was="entitaet", wann=FENSTER_JETZT(), ziele=["sensor.*"])]
    entry = await _einrichten(hass, db)
    for e in ("sensor.zaehler", "sensor.weg", "sensor.wieder_da"):
        hass.states.async_set(e, "1")
    hass.states.async_set("sensor.wieder_da", "unavailable")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=sperre, startsperre=startsperre)

    def zwischendurch() -> None:                 # vor lzs gestartet
        hass.states.async_set("sensor.zaehler", "2")
        hass.states.async_set("sensor.weg", "unavailable")
        hass.states.async_set("sensor.wieder_da", "3")

    await _neustart(hass, entry, db, zwischendurch)
    s = entry.runtime_data.schreiber
    # Der Ausfall von vor dem Fenster endet gleich, nicht erst mit der nächsten Änderung
    assert _codes(db, "sensor.wieder_da") == ZU
    assert db.werte("sensor.zaehler") == [(1.0, None)] and _codes(db, "sensor.weg") == []
    if startsperre:
        s._sperre_ende()
        s._start_bis = dt_util.utcnow()
        s._startsperre_ende(dt_util.utcnow())
    with patch.object(type(s), "profil_aktiv", return_value=False):
        await _spaeter(hass, entry, 60)
    assert db.werte("sensor.zaehler") == [(1.0, None), (2.0, None)]
    assert db.werte("sensor.wieder_da")[-1] == (3.0, None)
    assert _codes(db, "sensor.weg") == LAUFEND
    await _spaeter(hass, entry, 60)
    assert len(db.werte("sensor.zaehler")) == 2


@pytest.mark.parametrize("noch_da", [False, True])
async def test_verschwundene_entitaet(hass: HomeAssistant, noch_da) -> None:
    """Aus einer YAML-Datei gelöscht, während HA aus war: Der offene Ausfall lief in der Liste für immer weiter."""
    db = _db()
    entry = await _einrichten(hass, db)
    _weg(hass, "switch.a", "switch.b")
    await hass.async_block_till_done()
    await _neustart(hass, entry, db, lambda: [hass.states._states.pop(e) for e in ("switch.a",) if not noch_da])
    s = entry.runtime_data.schreiber
    await _spaeter(hass, entry, 0)
    assert _codes(db, "switch.a") == LAUFEND                 # manche Entität erscheint erst, wenn ihr Gerät antwortet
    s._verschwunden_ab -= VERSCHWUNDEN_S
    await _spaeter(hass, entry, 0)
    assert _codes(db, "switch.a") == (LAUFEND if noch_da else ZU) and _codes(db, "switch.b") == LAUFEND
    assert s._verschwunden_ab is None


@pytest.mark.parametrize(("vorher", "danach", "soll"), [("unknown", "2", [1.0, 0.0]), ("1", "unavailable", [2.0]),
                                                        ("unknown", "unavailable", [1.0, 2.0]), ("1", "2", [])])
async def test_ausfall_liste_nach_zwoelf_tagen_ohne_db_server(hass: HomeAssistant, freezer, vorher, danach, soll) -> None:
    """Was älter als eine Woche ist, liegt danach nur in der Quarantäne. Ein Ausfall, der dort endete, lief in der Liste für
    immer weiter; einer, der dort begann, fehlte."""
    db = _db()
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", vorher)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.ausfall = True
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.a", danach)
    await hass.async_block_till_done()
    for _ in range(12 * 8):
        freezer.tick(timedelta(hours=3))
        await _liefern(hass, entry)
    db.ausfall = False
    for i in range(4):
        freezer.tick(timedelta(seconds=10))
        hass.states.async_set("sensor.b", str(i))
        await hass.async_block_till_done()
        await _liefern(hass, entry)
    assert entry.runtime_data.schreiber.quarantaene_zeilen
    assert _codes(db, "sensor.a") == soll
    if soll:
        assert dt_util.utcnow() - _zeilen(db, "sensor.a#f1g")[-1][0] < timedelta(minutes=1)


# ------------------------------------------------------------------ HA kommt vor dem db-server hoch (Zufallstest, Saaten 40047, 40053)

@pytest.mark.parametrize("danach", [None, {"profile": []}, {"immer_senden": ["switch.*"]}])
async def test_ohne_db_server_beginnt_der_ausfall_nicht_in_der_sperre(hass: HomeAssistant, freezer, danach) -> None:
    """Nachts gesperrt und schon beim HA-Start weg: Der Ausfall zählt ab dem Fensterende, auch wenn der db-server erst später
    kommt und die Sperre bis dahin aus den Einstellungen verschwunden ist. Vorher begann er mit dem HA-Start."""
    db = OfflineDB()
    hass.states.async_set("switch.a", "unavailable")
    hass.states.async_set("switch.b", "unavailable")
    entry, weg = await _offline(hass, db, profile=[P(was="entitaet", wann=FENSTER_JETZT(), ziele=["switch.a"])])
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    start = s._sperre_vorbei
    freezer.tick(timedelta(hours=2))
    ende = dt_util.utcnow()
    s._profil_minute(ende)
    if danach is not None:
        freezer.tick(timedelta(minutes=5))
        await _optionen(hass, entry, **danach)
    freezer.tick(timedelta(minutes=20))
    weg.an = True
    for _ in range(2):
        await _liefern(hass, entry)
    assert db.fehler("switch.a") == [(ende, 2.0)]
    assert db.fehler("switch.b") == [(start, 2.0)]


async def test_ohne_db_server_auch_die_sperre_nur_der_ausfaelle(hass: HomeAssistant, freezer) -> None:
    """Dasselbe mit einer Sperre, die nur die Ausfälle betrifft: Er zählt, sobald der db-server da ist, nicht ab dem HA-Start."""
    db = OfflineDB()
    hass.states.async_set("switch.a", "unavailable")
    entry, weg = await _offline(hass, db, profile=[P(wann=FENSTER_JETZT(), ziele=["switch.a"])])
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    freezer.tick(timedelta(hours=2))
    ende = dt_util.utcnow()
    s._profil_minute(ende)
    weg.an = True
    for _ in range(2):
        freezer.tick(timedelta(seconds=5))
        await _liefern(hass, entry)
    (beginn, code), = db.fehler("switch.a")
    assert code == 2.0 and ende < beginn <= dt_util.utcnow()


async def test_ohne_db_server_in_der_sperre_kurz_wieder_da(hass: HomeAssistant, freezer) -> None:
    """Vor dem Fenster ausgefallen, darin kurz wieder da: Der alte Beginn gilt nicht mehr, der neue liegt in der Sperre."""
    db = OfflineDB()
    fenster = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": _uhr(60)}, "ende": {"bezug": "uhr", "zeit": _uhr(180)}}
    entry, weg = await _offline(hass, db, profile=[P(was="entitaet", wann=fenster, ziele=["switch.*"])])
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    _weg(hass, "switch.a", "switch.b")
    await hass.async_block_till_done()
    seit = hass.states.get("switch.b").last_changed
    freezer.tick(timedelta(hours=2))
    _weg(hass, "switch.a")
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=2))
    ende = dt_util.utcnow()
    s._profil_minute(ende)
    freezer.tick(timedelta(minutes=20))
    weg.an = True
    for _ in range(2):
        await _liefern(hass, entry)
    assert db.fehler("switch.a") == [(ende, 2.0)]
    assert db.fehler("switch.b") == [(seit, 2.0)]             # lief schon vorher und durchgehend


# ------------------------------------------------------------------ Lücken-Modus „null“ (Zufallstest, Saat 6165)

async def test_fensterende_setzt_auch_die_markierung(hass: HomeAssistant) -> None:
    """Am Ende eines Zeitfensters noch weg: Wie nach der Startsperre gehört auch die Markierung bei den Werten dazu, einmal."""
    db = _db()
    entry = await _einrichten(hass, db, ungueltig_modus="null", profile=[P(was="entitaet", wann=FENSTER_JETZT(), ziele=["sensor.*"])])
    s = entry.runtime_data.schreiber
    for e, w in (("sensor.weg", "unavailable"), ("sensor.da", "5"), ("sensor.gleich", "unknown")):
        hass.states.async_set(e, "1")
        hass.states.async_set(e, w)
    await hass.async_block_till_done()
    with patch.object(type(s), "profil_aktiv", return_value=False):
        hass.states.async_set("sensor.gleich", "unavailable")       # meldet sich gerade selbst: nicht zweimal
        await hass.async_block_till_done()
        for _ in range(2):
            s._profil_minute(dt_util.utcnow())
        await _liefern(hass, entry)
    for e in ("sensor.weg", "sensor.gleich"):
        assert _codes(db, e) == LAUFEND and db.werte(e) == [(None, None)]
    assert _codes(db, "sensor.da") == [] and db.werte("sensor.da") == [(5.0, None)]


# ------------------------------------------------------------------ Freigabe-Profil mit Zeitfenster

def FREI(was: str, wann: dict) -> dict:
    return P(id="frei", name="Mittags", prio=5, art="freigabe", was=was, wann=wann, ziele=["sensor.a", "sensor.b"])


AUSGESCHLOSSEN = {"liste": {"exc_globs": ["sensor.*"]}, "sperre": {}}


@pytest.mark.parametrize("neu", [False, True])
@pytest.mark.parametrize("wie", ["liste", "sperre"])
async def test_freigabe_fenster_oeffnet(hass: HomeAssistant, wie, neu) -> None:
    """Sonst ausgeschlossen, nur mittags freigegeben: Zu Beginn stehen der aktuelle Wert und ein laufender Ausfall da, nicht
    erst bei der nächsten Änderung. neu: Das Profil kommt erst später dazu."""
    db = _db()
    sperre = [P(id="zu", name="Zu", prio=9, was="entitaet", ziele=["sensor.*"])] if wie == "sperre" else []
    profile = [FREI("entitaet", FENSTER_VORBEI()), *sperre]
    entry = await _einrichten(hass, db, **AUSGESCHLOSSEN[wie], profile=sperre if neu else profile)
    s = entry.runtime_data.schreiber
    for e in ("sensor.a", "sensor.b", "sensor.nie"):
        hass.states.async_set(e, "5")
    hass.states.async_set("sensor.b", "unavailable")
    await hass.async_block_till_done()
    if neu:
        await _optionen(hass, entry, profile=profile)
        s._karenz.clear()
    for _ in range(2):
        s._profil_minute(dt_util.utcnow())
        await _liefern(hass, entry)
    assert not db.register and set(s._werte_gesperrt) <= {"sensor.a", "sensor.b"}
    with patch.object(type(s), "profil_aktiv", return_value=True):
        for _ in range(2):
            s._profil_minute(dt_util.utcnow())
        await _liefern(hass, entry)
        assert db.werte("sensor.a") == [(5.0, None)] and _codes(db, "sensor.b") == LAUFEND
    assert set(db.register) == {"sensor.a", "sensor.b#f1g"} and not s._werte_gesperrt


async def test_freigabe_fenster_nur_fuer_ausfaelle(hass: HomeAssistant) -> None:
    """Auf der Ausnahme-Liste, mittags zählt der Ausfall doch: ab dem Beginn des Fensters, und danach läuft er weiter."""
    db = _db()
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.*"], profile=[FREI("fehler", FENSTER_VORBEI())])
    s = entry.runtime_data.schreiber
    _weg(hass, "sensor.b", "sensor.nie")
    await hass.async_block_till_done()
    s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)
    assert _codes(db, "sensor.b") == []
    with patch.object(type(s), "profil_aktiv", return_value=True):
        s._profil_minute(dt_util.utcnow())
    hass.states.async_set("sensor.b", "unknown")               # Fenster vorbei, noch immer weg
    hass.states.async_set("sensor.nie", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, "sensor.b") == LAUFEND and _codes(db, "sensor.nie") == []
    hass.states.async_set("sensor.b", "on")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert _codes(db, "sensor.b") == [2.0, 0.0]


async def test_beta_zeitfenster_bleibt_zu(hass: HomeAssistant) -> None:
    """Beta nur in den ersten Minuten jeder Stunde: Ein Profil mit Zeitfenster, das gerade nicht gilt, ist kein Grund, danach doch
    zu schreiben."""
    db = _db()
    jetzt = dt_util.now().minute
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_modus="zeitfenster", beta_fenster_start=(jetzt + 20) % 60,
                                  beta_fenster_laenge=2, profile=[P(was="entitaet", wann=FENSTER_VORBEI(), ziele=["sensor.*"])])
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.a", "5")
        await hass.async_block_till_done()
        assert not s.wird_geschrieben("sensor.a") and s.wird_geschrieben("sensor.a", zeitfenster_pruefen=False)
        s._profil_minute(dt_util.utcnow())
        await _liefern(hass, entry)
        assert not db.register and not s._werte_gesperrt
