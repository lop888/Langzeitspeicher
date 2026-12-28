"""0.1.29: Profile in HA – Sperre/Freigabe je Bereich, Zeitfenster, Mindestdauer, feste Listen."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from schreiber_teile import im_schreiber
from test_integration import FalscheDB, _einrichten as _einrichten_basis, _liefern


def _db() -> FalscheDB:
    d = FalscheDB()
    d.mit_fehler = True
    return d


async def _einrichten(hass, db, **optionen):
    optionen.setdefault("fehler_entitaeten", True)
    return await _einrichten_basis(hass, db, **optionen)


def _uhr(delta_min: int) -> str:
    return (dt_util.now() + timedelta(minutes=delta_min)).strftime("%H:%M")


def FENSTER_JETZT():
    return {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": _uhr(-60)}, "ende": {"bezug": "uhr", "zeit": _uhr(60)}}


def FENSTER_VORBEI():
    return {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": _uhr(-120)}, "ende": {"bezug": "uhr", "zeit": _uhr(-60)}}


def P(**k) -> dict:
    d = {"id": "p", "name": "P", "prio": 10, "art": "sperre", "was": "fehler",
         "wann": {"typ": "immer"}, "mindestdauer": 0, "ziele": []}
    d.update(k)
    return d


def _zeilen(db, eid):
    nr = db.nr(eid)
    return [(r[0], r[2]) for r in db.messung if r[1] == nr]


async def _optionen(hass, entry, **neu):
    hass.config_entries.async_update_entry(entry, options={**entry.options, **neu})
    await hass.async_block_till_done()


# ------------------------------------------------------------------ Mindestdauer

async def test_mindestdauer_kurze_fallen_weg_lange_mit_beginn(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(id="kurz", name="Kurz", mindestdauer=10, ziele=["sensor.therme_*"])])
    s = entry.runtime_data.schreiber
    for w in ("50", "unknown", "51", "unavailable", "52"):
        hass.states.async_set("sensor.therme_vl", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert "sensor.therme_vl#f1g" not in db.register          # nie etwas geschrieben
    assert s.stats["fehler_kurz_verworfen"] == 2
    assert s.profil_zaehler["kurz"]["fehler_kurz"] == 2
    # langer Ausfall: nach Ablauf mit dem ursprünglichen Zeitpunkt, Codewechsel zählt mit
    hass.states.async_set("sensor.therme_vl", "unknown")
    await hass.async_block_till_done()
    beginn = hass.states.get("sensor.therme_vl").last_updated
    hass.states.async_set("sensor.therme_vl", "unavailable")
    await hass.async_block_till_done()
    s._fehler_faellig()                                        # noch nicht fällig
    assert "sensor.therme_vl" in s._fehler_wartet
    s._fehler_wartet["sensor.therme_vl"][2] = dt_util.utcnow() - timedelta(seconds=1)
    s._fehler_faellig()
    hass.states.async_set("sensor.therme_vl", "53")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    z = _zeilen(db, "sensor.therme_vl#f1g")
    assert [w for _, w in z] == [2.0, 0.0] and z[0][0] == beginn
    assert s.profil_zaehler["kurz"]["fehler_lang"] == 1
    # andere Sensoren: sofort wie bisher
    hass.states.async_set("sensor.anders", "1")
    hass.states.async_set("sensor.anders", "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [w for _, w in _zeilen(db, "sensor.anders#f1g")] == [2.0]


async def test_mindestdauer_beim_beenden_erst_danach_erfasst(hass: HomeAssistant) -> None:
    """Bis 0.1.63 schrieb das Beenden jeden wartenden Ausfall, auch einen von einer Sekunde. Besteht er nach dem Neustart
    noch, erfasst ihn die Prüfung am Ende der Startsperre – mit der ganzen Mindestdauer."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(mindestdauer=600, ziele=["sensor.t", "sensor.u"])])
    for e in ("sensor.t", "sensor.u"):
        hass.states.async_set(e, "1")
        hass.states.async_set(e, "unavailable")
    await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert "sensor.t#f1g" not in db.register
        hass.states.async_set("sensor.u", "2")            # nach dem Neustart wieder da: war kurz, fällt weg
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert list(s._fehler_wartet) == ["sensor.t"]
    s._fehler_wartet["sensor.t"][2] = dt_util.utcnow() - timedelta(seconds=1)
    s._fehler_faellig()
    await _liefern(hass, entry)
    assert [w for _, w in _zeilen(db, "sensor.t#f1g")] == [2.0]
    assert "sensor.u#f1g" not in db.register


# ---------------------------------------------------------------- Zeitfenster

async def test_fehler_im_fenster_gesperrt_und_zum_ende_nachgeholt(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(id="nacht", name="Nachts", wann=FENSTER_JETZT(), ziele=["sensor.growatt_*"])])
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.growatt_pv", "100")
    hass.states.async_set("sensor.growatt_pv", "unavailable")
    hass.states.async_set("sensor.growatt_b", "1")
    hass.states.async_set("sensor.growatt_b", "unavailable")
    hass.states.async_set("sensor.growatt_b", "2")      # im Fenster wieder gültig: bleibt still
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert "sensor.growatt_pv#f1g" not in db.register
    assert "sensor.growatt_b#f1g" not in db.register
    assert list(s._fehler_unterdrueckt) == ["sensor.growatt_pv"]
    # Fenster vorbei, Wechselrichter noch weg: Ausfall ab Fensterende
    await _optionen(hass, entry, profile=[P(id="nacht", name="Nachts", wann=FENSTER_VORBEI(), ziele=["sensor.growatt_*"])])
    s._karenz.clear()      # hier endet das Fenster, es ändert niemand ein Profil (0.1.64)
    vorher = dt_util.utcnow()
    s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)
    z = _zeilen(db, "sensor.growatt_pv#f1g")
    assert [w for _, w in z] == [2.0] and z[0][0] >= vorher
    assert "sensor.growatt_b#f1g" not in db.register
    # tagsüber: sofort
    hass.states.async_set("sensor.growatt_b", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [w for _, w in _zeilen(db, "sensor.growatt_b#f1g")] == [1.0]


async def test_offener_ausfall_wird_im_fenster_geschlossen(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.g", "1")
    hass.states.async_set("sensor.g", "unavailable")
    await hass.async_block_till_done()
    await _optionen(hass, entry, profile=[P(wann=FENSTER_JETZT(), ziele=["sensor.g"])])
    hass.states.async_set("sensor.g", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [w for _, w in _zeilen(db, "sensor.g#f1g")] == [2.0, 0.0]


async def test_werte_im_fenster_gesperrt_aktueller_wert_zum_ende(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(was="entitaet", wann=FENSTER_JETZT(), ziele=["sensor.zaehler"])])
    s = entry.runtime_data.schreiber
    for w in ("10", "11", "12"):
        hass.states.async_set("sensor.zaehler", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert "sensor.zaehler" not in db.register
    await _optionen(hass, entry, profile=[P(was="entitaet", wann=FENSTER_VORBEI(), ziele=["sensor.zaehler"])])
    s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)
    assert db.werte("sensor.zaehler") == [(12.0, None)]
    assert s.stats["werte_im_fenster"] == 1


# --------------------------------------------------------- Prio und Bereiche

async def test_hoehere_prio_gewinnt_und_freigabe_schlaegt_alte_ausnahme(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, fehler_ausnahmen=["sensor.gw_*"], profile=[
        P(id="frei", name="Frei", prio=5, art="freigabe", ziele=["sensor.gw_wichtig"]),
        P(id="sperre", name="Sperre", prio=50, ziele=["sensor.gw_*"]),
    ])
    for e in ("sensor.gw_wichtig", "sensor.gw_rest"):
        hass.states.async_set(e, "1")
        hass.states.async_set(e, "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [w for _, w in _zeilen(db, "sensor.gw_wichtig#f1g")] == [2.0]
    assert "sensor.gw_rest#f1g" not in db.register
    s = entry.runtime_data.schreiber
    s.vorschau_aktualisieren()
    info = {p["id"]: p for p in s.profile_anzeige()}
    assert info["sperre"]["ueberdeckt"] == {"frei": ["sensor.gw_wichtig"]}
    assert info["frei"]["kurz"] == "Freigabe · Fehler · immer"


async def test_feste_listen_und_attribute(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, exc_globs=["sensor.x_*"], immer_senden=["sensor.x_zaehler"],
                              nie_senden=["sensor.laut_*"],
                              profile=[P(was="attribute", art="freigabe", ziele=["climate.*"]),
                                       P(id="w", name="W", prio=20, was="entitaet", ziele=["sensor.laut_*", "sensor.x_zaehler"])])
    hass.states.async_set("sensor.x_zaehler", "5")       # Immer senden schlägt Ausschluss und Profil
    hass.states.async_set("sensor.x_anderes", "5")       # bleibt ausgeschlossen
    hass.states.async_set("sensor.laut_a", "5")          # Nie senden
    hass.states.async_set("sensor.laut_a", "unavailable")
    hass.states.async_set("climate.wz", "heat", {"temperature": 21})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.x_zaehler") == [(5.0, None)]
    assert "sensor.x_anderes" not in db.register
    assert "sensor.laut_a" not in db.register and "sensor.laut_a#f1g" not in db.register
    assert db.attr_ids("climate.wz") != [None]
    antwort = entry.runtime_data.schreiber.erklaeren("sensor.x_zaehler")
    assert antwort["wird_geschrieben"] and antwort["profil_werte"].startswith("Immer senden")


# ------------------------------------------------------------------ Dienste

async def test_dienste(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.growatt_a", "1")
    hass.states.async_set("sensor.growatt_b", "1")
    await hass.async_block_till_done()
    r = await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {
        "name": "Growatt nachts", "prio": 20, "was": "fehler", "art": "sperre",
        "wann": {"typ": "fenster", "beginn": {"bezug": "untergang", "versatz": -30}, "ende": {"bezug": "aufgang", "versatz": 60}},
        "ziele": ["sensor.growatt_*"]}}, blocking=True, return_response=True)
    assert r == {"id": "growatt_nachts"}
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError, match="schon vergeben"):
        await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"name": "Zweites", "prio": 20}}, blocking=True)
    with pytest.raises(ServiceValidationError, match="ganze Zahlen"):
        await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"id": "growatt_nachts", "prio": "x"}}, blocking=True)
    await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"id": "growatt_nachts", "mindestdauer": 10}}, blocking=True)
    await hass.services.async_call(DOMAIN, "profil_ziel", {"id": "growatt_nachts", "aktion": "hinzufuegen", "werte": ["sensor.therme_*"]}, blocking=True)
    await hass.async_block_till_done()
    entry.runtime_data.schreiber.vorschau_aktualisieren()
    await hass.async_block_till_done()
    p = entry.options["profile"][0]
    assert p["mindestdauer"] == 10 and p["ziele"] == ["sensor.growatt_*", "sensor.therme_*"] and p["name"] == "Growatt nachts"
    antw = await hass.services.async_call(DOMAIN, "profil_pruefen", {"ziel": "sensor.growatt_a", "profil_id": "growatt_nachts"},
                                          blocking=True, return_response=True)
    assert antw["doppelt"] == ["sensor.growatt_*"] and 20 not in antw["frei"] and 19 in antw["frei"]
    # Regel-Sensor zeigt Profile
    st = next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_regeln"))
    assert st.attributes["profile"][0]["treffer"] == 2
    assert "Sonnenuntergang −30 min bis Sonnenaufgang +60 min" in st.attributes["profile"][0]["kurz"]
    await hass.services.async_call(DOMAIN, "profil_loeschen", {"id": "growatt_nachts"}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["profile"] == []
    # Immer und Nie: Überschneidung über Muster wird nicht gespeichert
    await hass.services.async_call(DOMAIN, "regel_aendern", {"liste": "nie_senden", "aktion": "hinzufuegen", "werte": ["sensor.growatt_*"]}, blocking=True)
    with pytest.raises(ServiceValidationError, match="Nie senden"):
        await hass.services.async_call(DOMAIN, "regel_aendern", {"liste": "immer_senden", "aktion": "hinzufuegen", "werte": ["sensor.growatt_a"]}, blocking=True)
    # derselbe Eintrag wandert (wie bei den anderen Gegenstücken)
    await hass.services.async_call(DOMAIN, "regel_aendern", {"liste": "immer_senden", "aktion": "hinzufuegen", "werte": ["sensor.growatt_*"]}, blocking=True)
    await hass.async_block_till_done()
    assert entry.options["immer_senden"] == ["sensor.growatt_*"] and entry.options["nie_senden"] == []


async def test_beta_modi_mit_profilen(hass: HomeAssistant) -> None:
    db = _db()
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_modus="durchgehend", exc_globs=["sensor.aus_*"],
                                  profile=[P(was="entitaet", ziele=["sensor.weg"]),
                                           P(id="f", name="F", prio=20, art="freigabe", was="entitaet", ziele=["sensor.aus_ja"])])
        for e in ("sensor.weg", "sensor.da", "sensor.aus_ja", "sensor.aus_nein"):
            hass.states.async_set(e, "1")
        await hass.async_block_till_done()
        await _liefern(hass, entry)
        assert set(db.register) == {"sensor.da", "sensor.aus_ja"}
        # nur_label: Freigabe hebelt das Testlabel nicht aus, Sperre wirkt trotzdem
        s = entry.runtime_data.schreiber
        await _optionen(hass, entry, beta_modus="nur_label")
        assert not s.wird_geschrieben("sensor.aus_ja") and not s.wird_geschrieben("sensor.weg")
