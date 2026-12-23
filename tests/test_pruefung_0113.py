"""Code-Prüfung 0.1.12 -> 0.1.13: je Befund ein Test (Gegenproben siehe CHANGELOG)."""

from __future__ import annotations

import logging
import random

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er, label_registry as lr

from custom_components.lzs import logik as L
from custom_components.lzs.const import DOMAIN
from custom_components.lzs.logik import attribute_json
from schreiber_teile import im_schreiber
from tests.test_integration import FalscheDB, _einrichten, _liefern, db  # noqa: F401


def _satz(attrs: dict) -> bytes:
    return attribute_json(attrs)[1]


# ------------------------------------------- 1. Attributänderung bei Auswahl

async def test_1_sollwert_aenderung_gespeichert(hass: HomeAssistant, db: FalscheDB) -> None:
    """Thermostat bleibt 'heat', nur der Sollwert ändert sich: jeder Satz kommt an."""
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.heizung"])
    for t in (20, 22, 22, 18):
        hass.states.async_set("climate.heizung", "heat", {"temperature": t})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("climate.heizung") == [(None, "heat")] * 3  # 22 doppelt -> nur einmal
    ids = db.attr_ids("climate.heizung")
    assert ids == [db.attribute[_satz({"temperature": t})] for t in (20, 22, 18)]


async def test_1_ohne_auswahl_weiter_ignoriert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.andere"])
    for t in (20, 22):
        hass.states.async_set("climate.heizung", "heat", {"temperature": t})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("climate.heizung") == [(None, "heat")]
    assert db.attr_ids("climate.heizung") == [None]


async def test_1_hauptschalter_aus_ignoriert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.heizung"], attribute_speichern=False)
    for t in (20, 22):
        hass.states.async_set("climate.heizung", "heat", {"temperature": t})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("climate.heizung") == [(None, "heat")]


async def test_1_ungueltiger_zustand_bleibt_ignoriert(hass: HomeAssistant, db: FalscheDB) -> None:
    """Attributwechsel an 'unavailable' erzeugt keine weiteren Ausfall-Zeilen."""
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.heizung"], ungueltig_modus="null")
    hass.states.async_set("climate.heizung", "heat", {"temperature": 20})
    hass.states.async_set("climate.heizung", "unavailable", {"a": 1})
    hass.states.async_set("climate.heizung", "unavailable", {"a": 2})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("climate.heizung") == [(None, "heat"), (None, None)]


async def test_1_option_aus_schreibt_wie_bisher(hass: HomeAssistant, db: FalscheDB) -> None:
    """nur_attribute_ignorieren aus: jede Meldung wird geschrieben (unverändert)."""
    entry = await _einrichten(hass, db, nur_attribute_ignorieren=False)
    for t in (20, 20):
        hass.states.async_set("sensor.a", "1", {"x": t}, force_update=True)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)] * 2


# ------------------------------------------------- 2. Puffer voll

async def test_2_puffer_voll_log_gedrosselt_nichts_verschwiegen(hass: HomeAssistant, db: FalscheDB,
                                                                caplog) -> None:
    entry = await _einrichten(hass, db, puffer_max=1_000)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    for i in range(1_000):
        hass.states.async_set(f"sensor.z{i % 20}", str(i))
    await hass.async_block_till_done()
    caplog.clear()
    caplog.set_level(logging.WARNING)
    for i in range(300):
        hass.states.async_set(f"sensor.z{i % 20}", str(10_000 + i))
    await hass.async_block_till_done()
    voll = [r.getMessage() for r in caplog.records if "Puffer voll" in r.getMessage()]
    assert len(voll) == 1  # einmal pro Minute statt 300-mal
    # 0.1.61: von den 300 verdrängten ist je Sensor die letzte noch da, verloren sind 280
    assert s.stats["verworfen_puffer"] == 280 and len(s._verworfen_stand) == 20
    assert len(s.puffer) == 1_000
    # nach einer Minute kommt die Summe der inzwischen verworfenen Zeilen
    s._puffer_voll_gemeldet -= __import__("datetime").timedelta(seconds=61)
    hass.states.async_set("sensor.z0", "99999")
    await hass.async_block_till_done()
    voll = [r.getMessage() for r in caplog.records if "Puffer voll" in r.getMessage()]
    assert len(voll) == 2 and "280 Zeilen verworfen" in voll[1] and "seit Start 281" in voll[1]


def _kuerzen_alt(zeilen, maximum, ist_wichtig):
    """Fassung 0.1.12 als Referenz."""
    zuviel = len(zeilen) - maximum
    if zuviel <= 0:
        return zeilen, []
    raus = [False] * len(zeilen)
    n = 0
    for i, z in enumerate(zeilen):
        if n >= zuviel:
            break
        if not ist_wichtig(z):
            raus[i] = True
            n += 1
    for i in range(len(zeilen)):
        if n >= zuviel:
            break
        if not raus[i]:
            raus[i] = True
            n += 1
    return [z for z, r in zip(zeilen, raus) if not r], [z for z, r in zip(zeilen, raus) if r]


def test_2_kuerzen_gleich_wie_vorher():
    rnd = random.Random(7)
    for _ in range(3_000):
        n = rnd.randint(0, 200)
        zeilen = [(i, rnd.random() < rnd.random()) for i in range(n)]
        maximum = rnd.choice([rnd.randint(0, n + 2), max(n - rnd.randint(0, 3), 0), max(n - 100, 0)])
        erwartet = _kuerzen_alt(list(zeilen), maximum, lambda z: z[1])
        neu, raus = L.puffer_kuerzen(list(zeilen), maximum, lambda z: z[1])
        assert (neu, raus) == erwartet, (n, maximum)


def test_2_kuerzen_schnell():
    import time
    zeilen = [(i, i % 3 == 0) for i in range(200_001)]
    t = time.perf_counter()
    for _ in range(50):
        zeilen.append((0, False))
        zeilen, _r = L.puffer_kuerzen(zeilen, 200_000, lambda z: z[1])
    assert (time.perf_counter() - t) / 50 < 0.002  # vorher ~9 ms


# ------------------------------------------------- 3. Quarantäne nur Admin

async def test_3_quarantaene_nur_admin(hass: HomeAssistant, db: FalscheDB, hass_read_only_user) -> None:
    await _einrichten(hass, db)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "quarantaene_wiederholen", {"auch_alte": True},
                                       blocking=True, return_response=True,
                                       context=Context(user_id=hass_read_only_user.id))


async def test_3_quarantaene_admin_darf(hass: HomeAssistant, db: FalscheDB, hass_admin_user) -> None:
    await _einrichten(hass, db)
    antwort = await hass.services.async_call(DOMAIN, "quarantaene_wiederholen", {},
                                             blocking=True, return_response=True,
                                             context=Context(user_id=hass_admin_user.id))
    assert list(antwort.values())[0]["verbleibend"] == 0


# ------------------------------------------------- 4. Attributsatz-Merker begrenzt

async def test_4_attributmerker_begrenzt_daten_richtig(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_muster=["*"])
    s = entry.runtime_data.schreiber
    folge = [r * 4 + i for r in range(4) for i in range(4)] + [0, 1]  # 16 Sätze, dann zwei alte wieder
    with im_schreiber("ATTR_CACHE_MAX", 5):
        for k in range(0, len(folge), 4):
            for n in folge[k:k + 4]:
                hass.states.async_set("sensor.a", str(k + n), {"n": n})
            await hass.async_block_till_done()
            await _liefern(hass, entry)
            assert len(s._attr_ids) <= 5 + 4
    # Jede Zeile trägt die richtige Nummer: gleicher Satz -> gleiche Nummer, auch nach dem Leeren
    ids = db.attr_ids("sensor.a")
    assert ids == [db.attribute[_satz({"n": n})] for n in folge]
    assert len(db.attribute) == 16  # nie ein doppelter Satz


# ------------------------------------------------- 5. leerer ungültiger Wert

async def test_5_leerer_wert_entfernbar_und_hinzufuegbar(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    await hass.services.async_call(DOMAIN, "regel_aendern", {
        "liste": "ungueltige_werte", "aktion": "entfernen", "werte": [""]}, blocking=True)
    assert entry.options["ungueltige_werte"] == ["unknown", "unavailable", "None"]
    await hass.services.async_call(DOMAIN, "regel_aendern", {
        "liste": "ungueltige_werte", "aktion": "hinzufuegen", "werte": [""]}, blocking=True)
    assert entry.options["ungueltige_werte"] == ["unknown", "unavailable", "None", ""]
    # andere Listen bleiben bereinigt
    await hass.services.async_call(DOMAIN, "regel_aendern", {
        "liste": "exc_globs", "aktion": "hinzufuegen", "werte": [" sensor.x* ", ""]}, blocking=True)
    assert entry.options["exc_globs"] == ["sensor.x*"]


# ------------------------------------------------- 6. klare Fehlermeldung

async def test_6_regel_setzen_falscher_wahrheitswert(hass: HomeAssistant, db: FalscheDB) -> None:
    await _einrichten(hass, db)
    with pytest.raises(ServiceValidationError, match="true oder false"):
        await hass.services.async_call(DOMAIN, "regel_setzen", {
            "feld": "attribute_speichern", "wert": "vielleicht"}, blocking=True)


# ------------------------------------------------- 7. Arten nur bei Änderung

async def test_7_arten_nur_bei_aenderung_an_db(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, art_letzter=["sensor.wind"])
    vorher = len(db.art_gesetzt)
    await hass.services.async_call(DOMAIN, "regel_aendern", {
        "liste": "exc_entities", "aktion": "hinzufuegen", "werte": ["sensor.x"]}, blocking=True)
    await hass.async_block_till_done()
    assert len(db.art_gesetzt) == vorher
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "art_letzter": ["sensor.wind", "sensor.richtung"]})
    await hass.async_block_till_done()
    assert db.art_gesetzt[-1] == (("sensor.wind", "sensor.richtung"), "letzter")


# ------------------------------------------------- 8. Labels am Gerät

def _geraet_mit_entitaet(hass, labels=()):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    ce = MockConfigEntry(domain="test")
    ce.add_to_hass(hass)
    geraet = dr.async_get(hass).async_get_or_create(config_entry_id=ce.entry_id, identifiers={("test", "g1")})
    if labels:
        dr.async_get(hass).async_update_device(geraet.id, labels=set(labels))
    e = er.async_get(hass).async_get_or_create("sensor", "test", "g1s", suggested_object_id="geraet_wert",
                                                device_id=geraet.id)
    return geraet.id, e.entity_id


async def test_8_geraete_label_gilt_fuer_entitaeten(hass: HomeAssistant, db: FalscheDB) -> None:
    aus = lr.async_get(hass).async_create("aus").label_id
    attr = lr.async_get(hass).async_create("attr").label_id
    geraet, eid = _geraet_mit_entitaet(hass)
    entry = await _einrichten(hass, db, exc_labels=[aus], attribute_labels=[attr])
    s = entry.runtime_data.schreiber
    assert s.erklaeren(eid)["nach_regeln"] is True
    # Label am Gerät setzen: wirkt ohne Neustart (Gerät-Registry-Ereignis leert den Merker)
    dr.async_get(hass).async_update_device(geraet, labels={aus, attr})
    await hass.async_block_till_done()
    antwort = s.erklaeren(eid)
    assert antwort["nach_regeln"] is False and antwort["grund"] == f"Label „{aus}“ ausgeschlossen"
    assert antwort["attribute"] is True and set(antwort["labels"]) == {aus, attr}
    hass.states.async_set(eid, "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert eid not in db.register
