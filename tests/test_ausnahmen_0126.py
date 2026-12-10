"""0.1.26: Ausnahmen der Ausfall-Liste in HA einstellbar, in die DB gespiegelt (SQL 843)."""

from __future__ import annotations

from datetime import timedelta

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.lzs.logik import ausgeblendet, ausnahme_gueltig
from test_integration import FalscheDB, _einrichten as _einrichten_basis, _liefern

VORGABE = ["sensor.gw3000a_*", "sensor.therme_*"]


class DB(FalscheDB):
    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.mit_fehler = True
        self.ausnahmen = list(VORGABE)
        self.gesetzt: list = []
        self.gelesen = 0
        self.ohne_843 = False

    async def fehler_ausnahmen_lesen(self):
        if self.ohne_843:
            raise RuntimeError("function fehler_ausnahmen_lesen() does not exist")
        self.gelesen += 1
        return list(self.ausnahmen)

    async def fehler_ausnahmen_setzen(self, muster):
        if self.ohne_843:
            raise RuntimeError("function setze_fehler_ausnahmen(text[]) does not exist")
        self.gesetzt.append(list(muster))
        self.ausnahmen = sorted(set(muster))
        return len(self.ausnahmen)


async def _einrichten(hass, db, **optionen):
    optionen.setdefault("fehler_entitaeten", True)
    return await _einrichten_basis(hass, db, **optionen)


def test_logik_muster() -> None:
    assert ausnahme_gueltig("sensor.gw3000a_*") and ausnahme_gueltig("sensor.einzeln")
    assert not ausnahme_gueltig("Sensor X") and not ausnahme_gueltig("sensor.a?") and not ausnahme_gueltig("")
    assert ausgeblendet("sensor.gw3000a_humidity", VORGABE)
    assert not ausgeblendet("sensor.gw3000ax_h", ["sensor.gw3000a_*"])
    assert not ausgeblendet("sensor.x", None)


async def test_erstmals_aus_db_uebernommen(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db)          # der erste Takt nach dem Start gleicht schon ab
    await hass.async_block_till_done()
    assert entry.options["fehler_ausnahmen"] == VORGABE
    assert db.gelesen == 1
    # danach ist HA führend: Übernommenes wird einmal bestätigt, nichts gelöscht
    await _liefern(hass, entry)
    assert db.ausnahmen == VORGABE


async def test_ha_fuehrend_und_aenderung_wird_gespiegelt(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.therme_*", "Kaputt"])
    await _liefern(hass, entry)
    assert db.gesetzt[-1] == ["sensor.therme_*"]            # ungültiges Muster nicht gesendet
    assert db.gelesen == 0
    s = entry.runtime_data.schreiber
    assert "Kaputt" in (s.stats["letzter_fehler"] or "")
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fehler_ausnahmen": ["sensor.neu_*"]})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.gesetzt[-1] == ["sensor.neu_*"] and db.ausnahmen == ["sensor.neu_*"]
    n = len(db.gesetzt)
    await _liefern(hass, entry)
    assert len(db.gesetzt) == n                              # ohne Änderung kein erneuter Aufruf


async def test_ohne_843_kein_absturz_und_spaeter_nachgeholt(hass: HomeAssistant) -> None:
    db = DB()
    db.ohne_843 = True
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.therme_*"])
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.werte("sensor.a") == [(1.0, None)]           # Liefern läuft weiter
    assert "843" in s.stats["letzter_fehler"] and s.stats["fehler_ausnahmen_db"].startswith("Fehler")
    db.ohne_843 = False
    await _liefern(hass, entry)
    assert db.gesetzt == []                                  # erst nach der Wartezeit erneut
    s._ausnahmen_naechster = dt_util.utcnow() - timedelta(seconds=1)
    await _liefern(hass, entry)
    assert db.gesetzt == [["sensor.therme_*"]] and s.stats["fehler_ausnahmen_db"] == "ok (1)"


async def test_ohne_schema_13_kein_abgleich(hass: HomeAssistant) -> None:
    db = DB()
    db.mit_fehler = False
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.therme_*"])
    await _liefern(hass, entry)
    assert db.gesetzt == [] and db.gelesen == 0


async def test_erklaeren_ausgeblendet(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=VORGABE)
    hass.states.async_set("sensor.gw3000a_humidity", "50")
    hass.states.async_set("sensor.shelly", "1")
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert s.erklaeren("sensor.gw3000a_humidity")["fehler_ausgeblendet"] is True
    assert s.erklaeren("sensor.shelly")["fehler_ausgeblendet"] is False


async def _ungueltig_formular(hass, entry, eingabe):
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "ungueltig"})
    basis = {"ungueltige_werte": ["unknown", "unavailable"], "ungueltig_modus": "verwerfen"}
    return await hass.config_entries.options.async_configure(r["flow_id"], {**basis, **eingabe})


async def test_formular_leer_laesst_db_fuehrend(hass: HomeAssistant) -> None:
    db = DB()
    db.ohne_843 = True                           # Übernahme aus der DB steht noch aus
    entry = await _einrichten(hass, db)
    assert entry.options.get("fehler_ausnahmen") is None
    r = await _ungueltig_formular(hass, entry, {})
    assert r["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options.get("fehler_ausnahmen") is None


async def test_formular_prueft_und_speichert(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=VORGABE)
    r = await _ungueltig_formular(hass, entry, {"fehler_ausnahmen": ["sensor.gut_*", "Schlecht Muster"]})
    assert r["type"] == FlowResultType.FORM and r["errors"] == {"fehler_ausnahmen": "ausnahme_ungueltig"}
    r = await _ungueltig_formular(hass, entry, {"fehler_ausnahmen": ["sensor.gut_*", " "]})
    assert r["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["fehler_ausnahmen"] == ["sensor.gut_*"]
    # leeren, nachdem schon gesetzt: bleibt leer (nicht zurück aus der DB)
    r = await _ungueltig_formular(hass, entry, {"fehler_ausnahmen": []})
    assert entry.options["fehler_ausnahmen"] == []


async def test_regel_dienst_liste_editierbar(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db)
    await hass.services.async_call("lzs", "regel_aendern", {"liste": "fehler_ausnahmen", "aktion": "hinzufuegen",
                                                           "werte": ["sensor.xyz_*"]}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["fehler_ausnahmen"] == [*VORGABE, "sensor.xyz_*"]   # zur Übernahme dazu
    await _liefern(hass, entry)
    assert db.ausnahmen == sorted([*VORGABE, "sensor.xyz_*"])
    st = hass.states.get("sensor.langzeitspeicher_lzs_regeln")
    assert "sensor.xyz_*" in st.attributes["fehler_ausnahmen"]


# ------------------------------------------------ 0.1.27: Ausgenommene schreiben nichts

async def test_ausgenommen_schreibt_keine_fehler(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.gw3000a_*"])
    for w in ("1", "unavailable", "unknown", "2"):
        hass.states.async_set("sensor.gw3000a_humidity", w)
        hass.states.async_set("sensor.shelly", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert "sensor.gw3000a_humidity#f1g" not in db.register
    assert db.werte("sensor.gw3000a_humidity") == [(1.0, None), (2.0, None)]   # Messwerte bleiben
    assert db.werte("sensor.shelly#f1g") == [(2.0, None), (1.0, None), (0.0, None)]


async def test_offener_ausfall_beim_ausnehmen_einmal_geschlossen(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=[])
    hass.states.async_set("sensor.gw3000a_humidity", "1")
    hass.states.async_set("sensor.gw3000a_humidity", "unavailable")
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fehler_ausnahmen": ["sensor.gw3000a_*"]})
    await hass.async_block_till_done()
    for w in ("2", "unknown", "3"):
        hass.states.async_set("sensor.gw3000a_humidity", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.gw3000a_humidity#f1g") == [(2.0, None), (0.0, None)]
    # Ausnahme wieder raus: Zählung beginnt frisch
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fehler_ausnahmen": []})
    await hass.async_block_till_done()
    for w in ("unavailable", "4"):
        hass.states.async_set("sensor.gw3000a_humidity", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.gw3000a_humidity#f1g") == [(2.0, None), (0.0, None), (2.0, None), (0.0, None)]


async def test_startbestand_schliesst_ausgenommene(hass: HomeAssistant) -> None:
    jetzt = dt_util.utcnow()
    hass.states.async_set("sensor.therme_pumpe", "1")
    await hass.async_block_till_done()
    db = DB()
    f = "sensor.therme_pumpe#f1g"
    db.register.update({"sensor.therme_pumpe": (1, "mittel", None), f: (2, "letzter", None)})
    db.letzte = {"sensor.therme_pumpe": (jetzt - timedelta(hours=2), 1.0, None), f: (jetzt - timedelta(hours=1), 2.0, None)}
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.therme_*"])
    await _liefern(hass, entry)
    assert db.werte(f) == [(0.0, None)]
    hass.states.async_set("sensor.therme_pumpe", "unavailable")
    hass.states.async_set("sensor.therme_pumpe", "5")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(f) == [(0.0, None)]


# ------------------------------------------------ 0.1.28: Prüfung 06.12.2026 (Runde 2)

import pathlib

import pytest
import yaml
from homeassistant.exceptions import ServiceValidationError

from custom_components.lzs.const import LISTEN_EDITIERBAR


def test_services_yaml_kennt_alle_listen() -> None:
    pfad = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "lzs" / "services.yaml"
    optionen = yaml.safe_load(pfad.read_text())["regel_aendern"]["fields"]["liste"]["selector"]["select"]["options"]
    assert set(optionen) == set(LISTEN_EDITIERBAR)


async def test_dienst_prueft_muster(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.therme_*"])
    with pytest.raises(ServiceValidationError, match="Ungültiges Muster"):
        await hass.services.async_call("lzs", "regel_aendern", {"liste": "fehler_ausnahmen", "aktion": "hinzufuegen",
                                                               "werte": ["Kaputt X"]}, blocking=True)
    assert entry.options["fehler_ausnahmen"] == ["sensor.therme_*"]
    # Entfernen eines alten, ungültigen Eintrags bleibt möglich
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fehler_ausnahmen": ["sensor.therme_*", "Alt X"]})
    await hass.async_block_till_done()
    await hass.services.async_call("lzs", "regel_aendern", {"liste": "fehler_ausnahmen", "aktion": "entfernen",
                                                           "werte": ["Alt X"]}, blocking=True)
    assert entry.options["fehler_ausnahmen"] == ["sensor.therme_*"]


async def test_dienst_uebernimmt_erst_db_stand(hass: HomeAssistant) -> None:
    db = DB()
    db.ohne_843 = True                       # Übernahme beim Start schlägt fehl -> bleibt None
    entry = await _einrichten(hass, db)
    assert entry.options.get("fehler_ausnahmen") is None
    with pytest.raises(ServiceValidationError, match="843"):
        await hass.services.async_call("lzs", "regel_aendern", {"liste": "fehler_ausnahmen", "aktion": "hinzufuegen",
                                                               "werte": ["sensor.x_*"]}, blocking=True)
    assert entry.options.get("fehler_ausnahmen") is None
    db.ohne_843 = False
    await hass.services.async_call("lzs", "regel_aendern", {"liste": "fehler_ausnahmen", "aktion": "hinzufuegen",
                                                           "werte": ["sensor.x_*"]}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["fehler_ausnahmen"] == [*VORGABE, "sensor.x_*"]


async def test_erklaeren_nur_wo_geschrieben(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.gw3000a_*"], exc_entities=["sensor.aus"])
    for e in ("sensor.aus", "sensor.gw3000a_h", "sensor.normal"):
        hass.states.async_set(e, "1")
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    a = s.erklaeren("sensor.aus")
    assert a["wird_geschrieben"] is False and a["fehler_ausgeblendet"] is None and a["fehler_entitaet"] is None
    g = s.erklaeren("sensor.gw3000a_h")
    assert g["fehler_ausgeblendet"] is True and g["fehler_entitaet"] is None
    n = s.erklaeren("sensor.normal")
    assert n["fehler_ausgeblendet"] is False and n["fehler_entitaet"] == "sensor.normal#f1g"
    # Option aus: nichts zu zählen
    await s.optionen_anwenden({**s.opt, "fehler_entitaeten": False})
    assert s.erklaeren("sensor.normal")["fehler_entitaet"] is None
