"""0.1.12: Regeln fürs Board – Regel-Sensor, Dienste regel_aendern/regel_setzen/regel_erklaeren."""

from __future__ import annotations

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er, label_registry as lr

from custom_components.lzs.const import DOMAIN
from custom_components.lzs.logik import Fakten, Regeln, entscheide, entscheide_grund
from test_integration import FalscheDB, _einrichten, db  # noqa: F401

REGEL_SENSOR = "sensor.langzeitspeicher_lzs_regeln"


async def _aendern(hass, liste, aktion, werte, **kw):
    await hass.services.async_call(DOMAIN, "regel_aendern",
                                   {"liste": liste, "aktion": aktion, "werte": werte}, blocking=True, **kw)
    await hass.async_block_till_done()


# ------------------------------------------------------------------ Regel-Sensor

async def test_regel_sensor_zeigt_listen_und_ist_nicht_im_recorder(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, exc_entities=["sensor.b"], inc_labels=["wichtig"])
    st = hass.states.get(REGEL_SENSOR)
    assert st is not None
    a = st.attributes
    assert a["exc_entities"] == ["sensor.b"] and a["inc_labels"] == ["wichtig"]
    assert a["standard"] == "alles" and a["entry_id"] == entry.entry_id and a["dienst_domain"] == DOMAIN
    ent = hass.data["entity_components"]["sensor"].get_entity(REGEL_SENSOR)
    assert {"exc_entities", "inc_labels", "attribute_muster"} <= ent._Entity__combined_unrecorded_attributes


async def test_regel_sensor_wird_nie_gespeichert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    assert not entry.runtime_data.schreiber.wird_geschrieben(REGEL_SENSOR)


# ------------------------------------------------------------------ regel_aendern

async def test_hinzufuegen_entfernt_gegenstueck_und_wirkt_sofort(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, exc_entities=["sensor.a"])
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    assert not s.soll_speichern("sensor.a")
    await _aendern(hass, "inc_entities", "hinzufuegen", ["sensor.a"])
    assert entry.options["inc_entities"] == ["sensor.a"] and entry.options["exc_entities"] == []
    assert s.soll_speichern("sensor.a")  # ohne Neustart
    assert hass.states.get(REGEL_SENSOR).attributes["inc_entities"] == ["sensor.a"]


async def test_entfernen_und_doppelt_hinzufuegen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, exc_globs=["sensor.tp_*"])
    await _aendern(hass, "exc_globs", "hinzufuegen", ["sensor.tp_*", "sensor.x_*"])
    assert entry.options["exc_globs"] == ["sensor.tp_*", "sensor.x_*"]
    await _aendern(hass, "exc_globs", "entfernen", ["sensor.tp_*"])
    assert entry.options["exc_globs"] == ["sensor.x_*"]


async def test_luecken_modus_ist_eindeutig(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, markieren_labels=["ltss_test"])
    await _aendern(hass, "verwerfen_labels", "hinzufuegen", ["ltss_test"])
    assert entry.options["markieren_labels"] == [] and entry.options["verwerfen_labels"] == ["ltss_test"]


async def test_attribute_liste_ohne_gegenstueck(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, exc_entities=["climate.wz"])
    await _aendern(hass, "attribute_entitaeten", "hinzufuegen", ["climate.wz"])
    assert entry.options["attribute_entitaeten"] == ["climate.wz"]
    assert entry.options["exc_entities"] == ["climate.wz"]  # andere Art: bleibt


async def test_aendern_nur_fuer_administratoren(hass: HomeAssistant, db: FalscheDB, hass_read_only_user) -> None:
    entry = await _einrichten(hass, db)
    with pytest.raises(Unauthorized):
        await _aendern(hass, "exc_entities", "hinzufuegen", ["sensor.a"],
                       context=Context(user_id=hass_read_only_user.id))
    assert entry.options.get("exc_entities", []) == []


async def test_unbekannte_liste_abgelehnt(hass: HomeAssistant, db: FalscheDB) -> None:
    await _einrichten(hass, db)
    with pytest.raises(Exception):
        await _aendern(hass, "beta_label", "hinzufuegen", ["x"])


# ------------------------------------------------------------------ regel_setzen

async def test_setzen_standard_und_ungueltig(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.services.async_call(DOMAIN, "regel_setzen", {"feld": "standard", "wert": "nichts"}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["standard"] == "nichts" and not s.soll_speichern("sensor.a")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "regel_setzen", {"feld": "ungueltig_modus", "wert": "irgendwas"},
                                       blocking=True)
    await hass.services.async_call(DOMAIN, "regel_setzen", {"feld": "attribute_speichern", "wert": "false"},
                                   blocking=True)
    assert entry.options["attribute_speichern"] is False


# ------------------------------------------------------------------ regel_erklaeren

async def test_erklaeren(hass: HomeAssistant, db: FalscheDB) -> None:
    lr.async_get(hass).async_create("rauschen")
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", "laut")
    reg.async_update_entity(e.entity_id, labels={"rauschen"})
    await _einrichten(hass, db, exc_labels=["rauschen"], exc_globs=["sensor.tp_*"],
                      markieren_entitaeten=["sensor.a"], attribute_muster=["climate.*"])
    for eid in (e.entity_id, "sensor.tp_port_1", "sensor.a", "climate.wz"):
        hass.states.async_set(eid, "1")
    await hass.async_block_till_done()
    antwort = await hass.services.async_call(
        DOMAIN, "regel_erklaeren",
        {"entity_id": [e.entity_id, "sensor.tp_port_1", "sensor.a", "climate.wz", REGEL_SENSOR]},
        blocking=True, return_response=True)
    assert antwort[e.entity_id]["grund"] == "Label „rauschen“ ausgeschlossen"
    assert antwort[e.entity_id]["nach_regeln"] is False
    assert antwort["sensor.tp_port_1"]["grund"] == "Muster „sensor.tp_*“ ausgeschlossen"
    assert (antwort["sensor.a"]["nach_regeln"], antwort["sensor.a"]["grund"]) == (True, "Standard: alles speichern")
    assert (antwort["sensor.a"]["luecken"], antwort["sensor.a"]["luecken_grund"]) == ("uebergang", "für die Entität festgelegt")
    assert antwort["climate.wz"]["attribute"] is True and antwort["sensor.a"]["attribute"] is False
    assert antwort[REGEL_SENSOR]["grund"].startswith("eigene Entität")


# ------------------------------------------------------------------ Logik: gleiche Entscheidung wie bis 0.1.11

def _alt_entscheide(regeln: Regeln, f: Fakten) -> bool:
    """Wörtlich die Entscheidung bis 0.1.11 (vor dem Umbau auf entscheide_grund)."""
    from fnmatch import fnmatchcase
    eid = f.entity_id
    if eid in regeln.exc_entities:
        return False
    if eid in regeln.inc_entities:
        return True
    if (f.labels & regeln.exc_labels
            or (f.device_id is not None and f.device_id in regeln.exc_devices)
            or (f.area_id is not None and f.area_id in regeln.exc_areas)):
        return False
    if (f.labels & regeln.inc_labels
            or (f.device_id is not None and f.device_id in regeln.inc_devices)
            or (f.area_id is not None and f.area_id in regeln.inc_areas)):
        return True
    if f.domain in regeln.exc_domains or any(fnmatchcase(eid, p) for p in regeln.exc_globs):
        return False
    if f.domain in regeln.inc_domains or any(fnmatchcase(eid, p) for p in regeln.inc_globs):
        return True
    return regeln.standard_alles


def test_entscheidung_unveraendert_alle_kombinationen() -> None:
    """Jede Regel einzeln an/aus (2^13 Kombinationen) für drei Entitäten: gleiche Entscheidung wie vorher."""
    from itertools import product
    regeln_sets = [
        ("exc_entities", {"s.a"}), ("inc_entities", {"s.a"}),
        ("exc_labels", {"l"}), ("inc_labels", {"l"}), ("exc_devices", {"d"}), ("inc_devices", {"d"}),
        ("exc_areas", {"r"}), ("inc_areas", {"r"}), ("exc_domains", {"s"}), ("inc_domains", {"s"}),
        ("exc_globs", ["s.*"]), ("inc_globs", ["s.a"]), ("standard_alles", False),
    ]
    fakten = [Fakten(entity_id="s.a", labels=frozenset({"l"}), device_id="d", area_id="r"),
              Fakten(entity_id="s.b", labels=frozenset(), device_id=None, area_id=None),
              Fakten(entity_id="x.a", labels=frozenset({"l", "m"}), device_id="e", area_id="r")]
    geprueft = 0
    for an in product((False, True), repeat=len(regeln_sets)):
        regeln = Regeln(**{k: v for (k, v), a in zip(regeln_sets, an) if a})
        for f in fakten:
            ja, grund = entscheide_grund(regeln, f)
            assert ja == _alt_entscheide(regeln, f), (an, f, grund)
            assert grund
            geprueft += 1
    assert geprueft == 3 * 2 ** 13
