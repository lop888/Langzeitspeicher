"""0.1.65: Regeln als Wahrheitstafel. Diese Stellen ließen sich verdrehen, ohne dass ein schneller Test es merkte
(gefunden mit tests_extern/mutation): was der Import nach Regeln nimmt, die Auskunft „warum?“ und das Vergessen entfernter Entitäten.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er, label_registry as lr
from homeassistant.util import dt as dt_util

from custom_components.lzs.logik import fehler_entitaet

from schreiber_teile import im_schreiber
from test_profile_0129 import FENSTER_JETZT, FENSTER_VORBEI, P, _db, _einrichten, _liefern

E = "sensor.x"


async def _s(hass, **optionen):
    entry = await _einrichten(hass, _db(), **optionen)
    return entry.runtime_data.schreiber


# ------------------------------------------------------------------ Import nach Regeln

@pytest.mark.parametrize(("optionen", "soll"), [
    ({}, True),
    ({"standard": "nichts"}, False),
    ({"exc_entities": [E]}, False),
    ({"nie_senden": [E]}, False),
    ({"nie_senden": ["sensor.y"]}, True),
    ({"immer_senden": [E], "exc_entities": [E]}, True),
    ({"immer_senden": ["sensor.y"], "exc_entities": [E]}, False),
    ({"immer_senden": [E], "nie_senden": [E]}, False),
    ({"exc_entities": [E], "profile": [P(art="freigabe", was="entitaet", ziele=[E])]}, True),
    ({"exc_entities": [E], "profile": [P(art="freigabe", was="entitaet", ziele=[E], wann=FENSTER_VORBEI())]}, True),   # zu irgendeiner Zeit
    ({"exc_entities": [E], "profile": [P(art="freigabe", was="entitaet", ziele=["sensor.y"])]}, False),
    ({"exc_entities": [E], "profile": [P(art="freigabe", was="fehler", ziele=[E])]}, False),
    ({"exc_entities": [E], "profile": [P(art="sperre", was="entitaet", ziele=[E])]}, False),
    ({"profile": [P(art="sperre", was="entitaet", ziele=[E])]}, True),         # die Sperre gilt je Zeile, nicht überhaupt
])
async def test_import_nach_regeln(hass: HomeAssistant, optionen: dict, soll: bool) -> None:
    s = await _s(hass, **optionen)
    assert s.import_nach_regeln(E) is soll
    assert s.import_nach_regeln(fehler_entitaet(E)) is False, "Fehler-Entitäten rechnet der Import selbst"


async def test_import_nach_regeln_nie_eigene(hass: HomeAssistant) -> None:
    s = await _s(hass, immer_senden=["sensor.*"])
    eigene = [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), s.entry_id) if e.entity_id.startswith("sensor.")]
    assert eigene and not any(s.import_nach_regeln(e) for e in eigene)


@pytest.mark.parametrize(("profil", "standard", "explizit", "nie_beachten", "soll"), [
    ("sperre", "alles", False, False, False),
    ("sperre", "alles", False, True, False),
    ("sperre", "alles", True, True, False),
    ("sperre", "alles", True, False, True),       # der Nutzer hat sie ausgewählt und will die Sperre nicht
    ("freigabe", "nichts", False, True, True),
    ("freigabe", "nichts", True, True, True),
    (None, "nichts", False, True, False),
    (None, "nichts", True, True, True),
    (None, "alles", False, True, True),
])
async def test_import_werte_erlaubt(hass: HomeAssistant, profil, standard, explizit, nie_beachten, soll) -> None:
    s = await _s(hass, standard=standard, profile=[P(art=profil, was="entitaet", ziele=[E], wann=FENSTER_JETZT())] if profil else [])
    jetzt = dt_util.utcnow()
    assert s.import_werte_erlaubt(E, jetzt, explizit, nie_beachten) is soll
    # vor drei Stunden war das Fenster noch nicht offen: Dann entscheiden Auswahl und Regeln
    assert s.import_werte_erlaubt(E, jetzt - timedelta(hours=3), explizit, nie_beachten) is (explizit or standard == "alles")


@pytest.mark.parametrize(("optionen", "soll"), [
    ({}, False),
    ({"attribute_muster": ["sensor.*"]}, True),
    ({"profile": [P(art="freigabe", was="attribute", ziele=[E], wann=FENSTER_VORBEI())]}, True),
    ({"profile": [P(art="freigabe", was="attribute", ziele=["sensor.y"])]}, False),
    ({"profile": [P(art="freigabe", was="entitaet", ziele=[E])]}, False),
    ({"profile": [P(art="sperre", was="attribute", ziele=[E])]}, False),
    ({"profile": [P(art="sperre", was="entitaet", ziele=["sensor.y"]), P(id="b", name="B", prio=11, art="freigabe", was="attribute", ziele=[E])]}, True),
])
async def test_import_attribute_moeglich(hass: HomeAssistant, optionen: dict, soll: bool) -> None:
    assert (await _s(hass, **optionen)).import_attribute_moeglich(E) is soll


@pytest.mark.parametrize(("optionen", "soll"), [
    ({}, (None, 0)),
    ({"fehler_ausnahmen": [E]}, (False, 0)),
    ({"fehler_ausnahmen": [E], "profile": [P(art="freigabe", mindestdauer=0, ziele=[E])]}, (True, 0)),
    ({"profile": [P(art="sperre", ziele=[E])]}, (False, 0)),
    ({"profile": [P(art="sperre", mindestdauer=30, ziele=[E])]}, (True, 30)),       # erst ab 30 Sekunden
])
async def test_import_fehler(hass: HomeAssistant, optionen: dict, soll: tuple) -> None:
    erlaubt, dauer = (await _s(hass, **optionen)).import_fehler(E, dt_util.utcnow())
    assert (erlaubt, dauer) == soll


# ------------------------------------------------------------------ Auskunft „warum wird das (nicht) gespeichert?“

async def test_erklaeren_nennt_die_profile(hass: HomeAssistant) -> None:
    s = await _s(hass, attribute_muster=["sensor.*"], profile=[
        P(id="w", name="Werte", prio=10, art="sperre", was="entitaet", ziele=[E]),
        P(id="a", name="Attr", prio=20, art="sperre", was="attribute", ziele=[E]),
        P(id="f", name="Fehl", prio=30, art="sperre", was="fehler", ziele=[E, "sensor.nur_fehler"]),
        P(id="g", name="Frei", prio=40, art="freigabe", was="fehler", ziele=["sensor.frei"]),
        P(id="n", name="Nachts", prio=50, art="sperre", was="entitaet", ziele=["sensor.nacht"], wann=FENSTER_VORBEI())])
    for e in (E, "sensor.nur_fehler", "sensor.frei", "sensor.nacht"):
        hass.states.async_set(e, "5", {"state_class": "total_increasing", "unit_of_measurement": "kWh"})
    a = s.erklaeren(E)
    assert a["vorhanden"] and not a["nach_regeln"] and not a["wird_geschrieben"] and not a["attribute"]
    assert "Werte" in a["profil_werte"] and "Attr" in a["profil_attribute"] and a["profil_fehler"].startswith("gesperrt – ") and "Fehl" in a["profil_fehler"]
    assert "sonst: Standard: alles speichern" in a["grund"]
    assert a["fehler_entitaet"] is None and a["fehler_ausgeblendet"] is None        # nicht gespeichert: nichts zu zählen
    assert a["profile_treffer"] == ["Werte (Prio 10, entitaet, gerade aktiv)", "Attr (Prio 20, attribute, gerade aktiv)", "Fehl (Prio 30, fehler, gerade aktiv)"]
    assert a["art"] == "letzter"
    b = s.erklaeren("sensor.nur_fehler")
    assert (b["profil_werte"], b["profil_attribute"]) == (None, None) and b["profil_fehler"].startswith("gesperrt – ")
    assert b["nach_regeln"] and b["wird_geschrieben"] and b["attribute"]
    c = s.erklaeren("sensor.frei")
    assert c["profil_fehler"] and not c["profil_fehler"].startswith("gesperrt") and c["fehler_entitaet"] == "sensor.frei#f1g"
    d = s.erklaeren("sensor.nacht")
    assert d["profil_werte"] is None and d["profile_treffer"] == ["Nachts (Prio 50, entitaet, gerade nicht aktiv)"]
    e = s.erklaeren("sensor.gibt_es_nicht")
    assert e["vorhanden"] is False and e["art"] == "mittel" and "beta_modus" not in e
    assert s.erklaeren("sensor.nacht")["profil_fehler"] is None


async def test_erklaeren_ausgenommen_und_freigegeben(hass: HomeAssistant) -> None:
    s = await _s(hass, fehler_ausnahmen=[E, "sensor.doch"], profile=[P(art="freigabe", was="fehler", ziele=["sensor.doch"])])
    a, b = s.erklaeren(E), s.erklaeren("sensor.doch")
    assert (a["fehler_ausgeblendet"], a["fehler_entitaet"]) == (True, None)
    assert (b["fehler_ausgeblendet"], b["fehler_entitaet"]) == (False, "sensor.doch#f1g"), "das Freigabe-Profil geht der Ausnahme vor"


# ------------------------------------------------------------------ Merkmale einer Entität

async def test_fakten_vom_geraet_und_der_entitaet(hass: HomeAssistant) -> None:
    s = await _s(hass)
    lab = lr.async_get(hass)
    for n in ("am_geraet", "am_sensor"):
        lab.async_create(n)
    keller, dach = ar.async_get(hass).async_create("Keller"), ar.async_get(hass).async_create("Dach")
    entry = hass.config_entries.async_entries("lzs")[0]
    g = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("test", "g")})
    dr.async_get(hass).async_update_device(g.id, area_id=keller.id, labels={"am_geraet"})
    reg = er.async_get(hass)
    e1 = reg.async_get_or_create("sensor", "test", "eins", device_id=g.id)
    e2 = reg.async_get_or_create("sensor", "test", "zwei", device_id=g.id)
    reg.async_update_entity(e1.entity_id, labels={"am_sensor"})
    reg.async_update_entity(e2.entity_id, name="Zwei", area_id=dach.id)
    await hass.async_block_till_done()
    f1, f2 = s.fakten(e1.entity_id), s.fakten(e2.entity_id)
    assert (f1.area_id, f1.labels, f1.device_id) == (keller.id, {"am_geraet", "am_sensor"}, g.id)
    assert (f2.area_id, f2.labels) == (dach.id, {"am_geraet"}), "der eigene Bereich geht dem des Geräts vor"
    assert s.fakten(e1.entity_id) is f1, "wird gemerkt"
    ohne = s.fakten("sensor.ohne_registry")
    assert (ohne.area_id, ohne.labels, ohne.device_id) == (None, frozenset(), None)


async def test_entfernt_heisst_vergessen(hass: HomeAssistant) -> None:
    """Kommt später eine andere Entität unter demselben Namen, darf nichts von der alten übrig sein."""
    s = await _s(hass, profile=[P(id="m", name="M", mindestdauer=600, ziele=[E])])
    lr.async_get(hass).async_create("alt")
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", "x", suggested_object_id="x")
    reg.async_update_entity(e.entity_id, labels={"alt"})
    hass.states.async_set(E, "5", {"unit_of_measurement": "W"})
    hass.states.async_set(E, "unavailable")
    await hass.async_block_till_done()
    s.soll_speichern(E), s.fakten(E), s.eigene_entitaet(E), s._ausgenommen(E)
    s._einheit_gewarnt.add(E)
    s._fehler_unterdrueckt[E] = "x"
    s._karenz[E] = s._verpasst_ab[E] = dt_util.utcnow()
    s._werte_gesperrt[E] = "x"
    s._letzter_attr[E] = (b"x", None, dt_util.utcnow())
    assert E in s._fehler_wartet
    # nicht _profil_treffer: Welche Profile passen, hängt nur am Namen
    merker = {n: getattr(s, n) for n in ("_fakten", "_entscheidung", "_eigen", "_letzter_attr", "_einheit_gewarnt", "_fehler_wartet",
                                         "_fehler_unterdrueckt", "_karenz", "_verpasst_ab", "_werte_gesperrt")}
    assert all(E in m for m in merker.values()), [n for n, m in merker.items() if E not in m]
    reg.async_remove(E)
    # ohne block_till_done: Danach beurteilt der entprellte Zähler alle Entitäten neu
    assert not any(E in m for m in merker.values()), [n for n, m in merker.items() if E in m]


async def test_entfernt_ohne_registry_eintrag(hass: HomeAssistant) -> None:
    """YAML-Sensoren ohne Kennung stehen nicht in der Registry. Verschwindet einer, räumt nur aufraeumen hinter ihm auf."""
    s = await _s(hass)
    merker = {n: m for n, m in vars(s).items() if isinstance(m, (dict, set)) and n not in ("_register", "opt", "stats", "profil_info", "_start_staende")}
    for m in merker.values():
        m.add(E) if isinstance(m, set) else m.update({E: None})
    s.aufraeumen(E)
    bleibt = {n for n, m in merker.items() if E in m}
    assert {"_fakten", "_entscheidung", "_eigen", "_profil_treffer", "_letzter_attr", "_karenz", "_fehler_wartet"} & bleibt == set()
    assert not any("fehler" in n or "attr" in n and n != "_attr_ids" for n in bleibt), bleibt
    for m in merker.values():
        m.discard(E) if isinstance(m, set) else m.pop(E, None)


async def test_umbenannt_nimmt_nichts_mit(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", "x", suggested_object_id="x")
    hass.states.async_set(E, "5")
    hass.states.async_set(E, "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert s.fehler.offen(E)
    reg.async_update_entity(e.entity_id, new_entity_id="sensor.neu")
    hass.states.async_remove(E)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert not s.fehler.offen(E)
    assert [w for w, _ in db.werte("sensor.x#f1g")] == [2.0, 0.0]


async def test_registry_aenderungen_zaehlen_entprellt_neu(hass: HomeAssistant, freezer) -> None:
    from pytest_homeassistant_custom_component.common import async_fire_time_changed
    s = await _s(hass, exc_labels=["weg"])
    lr.async_get(hass).async_create("weg")
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", "x", suggested_object_id="x")
    hass.states.async_set(E, "5")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=60))
    await hass.async_block_till_done()
    vorher = s.stats["nach_regeln"]
    reg.async_update_entity(e.entity_id, labels={"weg"})
    await hass.async_block_till_done()
    assert s.stats["nach_regeln"] == vorher and s._vorschau_spaeter is not None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=120))
    await hass.async_block_till_done()
    assert s.stats["nach_regeln"] == vorher - 1 and s._vorschau_spaeter is None


async def test_erklaeren_eigene_entitaet_und_art(hass: HomeAssistant) -> None:
    s = await _s(hass, immer_senden=["sensor.*"])
    eigene = next(e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), s.entry_id) if e.entity_id.startswith("sensor."))
    a = s.erklaeren(eigene)
    assert a["wird_geschrieben"] is False and a["fehler_entitaet"] is None
    s._immer = []
    s._profil_treffer.clear()
    a = s.erklaeren(eigene)
    assert a["nach_regeln"] is False and a["grund"].startswith("eigene Entität")
    for merkmale, art in (({"state_class": "total_increasing"}, "letzter"), ({"state_class": "measurement"}, "mittel"),
                          ({"unit_of_measurement": "kWh", "device_class": "energy"}, "letzter"), ({}, "mittel")):
        hass.states.async_set("sensor.neu", "1", merkmale)
        assert s.erklaeren("sensor.neu")["art"] == art, merkmale
    assert s.erklaeren("sensor.gibtsnicht")["vorhanden"] is False


async def test_erklaeren_im_beta_betrieb(hass: HomeAssistant) -> None:
    s = await _s(hass)
    assert "beta_modus" not in s.erklaeren(E)
    with im_schreiber("BETA", True):
        s.opt = {**s.opt, "beta_aktiv": True, "beta_modus": "zeitfenster", "beta_fenster_start": (dt_util.now().minute + 30) % 60, "beta_fenster_laenge": 5}
        a = s.erklaeren(E)
        assert a["beta_modus"] == "zeitfenster" and a["wird_geschrieben"] is True and not s.wird_geschrieben(E), "nur gerade nicht"


async def test_entfernt_ohne_ausfall_erfassung(hass: HomeAssistant) -> None:
    """Die Ausfall-Erfassung ist aus: Auch ein bekannter offener Ausfall wird dann nicht mehr geschrieben."""
    s = await _s(hass, fehler_entitaeten=False)
    s.puffer.clear()
    s.fehler.laden(E, 2)
    s.aufraeumen(E)
    assert s.puffer == [] and s.fehler.code(E) is None


async def test_eigene_gemerkt_und_nicht_endlos(hass: HomeAssistant) -> None:
    s = await _s(hass)
    s._eigen.clear()
    assert s.eigene_entitaet(E) is False and s._eigen == {E: False}
    s._eigen.update({f"sensor.z{i}": False for i in range(20_001)})
    assert s.eigene_entitaet("sensor.y") is False and s._eigen == {"sensor.y": False}
