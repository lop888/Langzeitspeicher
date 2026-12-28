"""Neue Tests aus der Testideen-Sammlung, geschrieben gegen lzs 0.1.66 (28.12.2026).

Fünf davon scheiterten an 0.1.66 und sind in 0.1.67 behoben:
  1. test_dialog_gespeichert_waehrend_neu_geladen_wird   Einstellung galt erst nach der nächsten Änderung
  2. test_loeschen_raeumt_auf, test_loeschen_mit_paketen_auf_der_platte   Dateien blieben liegen, wartende Werte waren verloren
  3. test_loeschen_nimmt_reparaturmeldung_mit            Reparatur-Meldung blieb bis zum HA-Neustart
  4. test_attribute_passen_in_den_recorder               „einheit_abweichend“ sprengte 16 KB
  5. test_aenderung_waehrend_db_antwortet                Profil verschwand, wenn zugleich die erste Ausnahme gesetzt wurde
Keine Datenbank nötig.
"""
import asyncio
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import SchemaFehler
from test_integration import DATEN, FalscheDB, _einrichten, _liefern
from test_profile_0129 import P


def dateien(hass, eid):
    w = hass.config.path(".storage"); aus = []
    for o, _d, f in os.walk(w):
        aus += [os.path.relpath(os.path.join(o, x), w) for x in f if eid in os.path.join(o, x)]
    return sorted(aus)


def zuhoerer(hass):
    return {str(k): len(v) for k, v in hass.bus._listeners.items()}


def zeitgeber(hass):
    return sum(1 for h in hass.loop._scheduled if not h.cancelled())


async def _patch_setup(hass, db, tun):
    with patch("custom_components.lzs.Datenbank", return_value=db):
        r = await tun()
        await hass.async_block_till_done()
    return r


# 1 Eintrag löschen: was bleibt liegen?
@pytest.mark.parametrize("ausfall", [False, True])
async def test_loeschen_raeumt_auf(hass, hass_storage, ausfall):
    db = FalscheDB()
    e = await _einrichten(hass, db)
    s = e.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1"); await hass.async_block_till_done(); await _liefern(hass, e)
    db.ausfall = ausfall
    for i in range(50):
        hass.states.async_set("sensor.a", str(i + 2))
    await hass.async_block_till_done(); await _liefern(hass, e)
    if ausfall:
        s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=125)
        await s._versiegeln(dt_util.utcnow())
    await _patch_setup(hass, db, lambda: hass.config_entries.async_remove(e.entry_id))
    rest = {k: len(json.dumps(v)) for k, v in hass_storage.items() if e.entry_id in k}
    if ausfall:         # 0.1.67: Was noch wartet, bleibt liegen (siehe test_hinterlassen_0167.py)
        assert list(rest) == [f"{DOMAIN}_{e.entry_id}_quarantaene"]
    else:
        assert not rest and not dateien(hass, e.entry_id)


# 2 Reparatur-Meldung nach dem Löschen
async def test_loeschen_nimmt_reparaturmeldung_mit(hass):
    class Alt(FalscheDB):
        async def schema_pruefen(self): raise SchemaFehler("zu alt", art="zu_alt")
    db = Alt()
    e = MockConfigEntry(domain=DOMAIN, data=DATEN, options=dict(DEFAULT_OPTIONS), unique_id="x"); e.add_to_hass(hass)
    await _patch_setup(hass, db, lambda: hass.config_entries.async_setup(e.entry_id))
    assert e.state is ConfigEntryState.SETUP_ERROR
    assert any(i[1] == f"schema_{e.entry_id}" for i in ir.async_get(hass).issues)
    await hass.config_entries.async_remove(e.entry_id); await hass.async_block_till_done()
    assert not [i for i in ir.async_get(hass).issues if i[0] == DOMAIN]


# 3 löschen + neu hinzufügen
async def test_loeschen_und_neu(hass):
    db = FalscheDB(); e = await _einrichten(hass, db)
    vor = {x.entity_id for x in er.async_entries_for_config_entry(er.async_get(hass), e.entry_id)}
    await _patch_setup(hass, db, lambda: hass.config_entries.async_remove(e.entry_id))
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), e.entry_id)
    e2 = await _einrichten(hass, db)
    nach = {x.entity_id for x in er.async_entries_for_config_entry(er.async_get(hass), e2.entry_id)}
    assert vor == nach and vor
    hass.states.async_set("sensor.a", "7"); await hass.async_block_till_done(); await _liefern(hass, e2)
    assert db.werte("sensor.a") == [(7.0, None)]


# 4 20x neu laden / abschalten
@pytest.mark.parametrize("art", ["laden", "schalten"])
async def test_zwanzigmal(hass, art):
    db = FalscheDB(); e = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "0"); await hass.async_block_till_done(); await _liefern(hass, e)
    async def einmal():
        if art == "laden":
            await hass.config_entries.async_reload(e.entry_id)
        else:
            await hass.config_entries.async_set_disabled_by(e.entry_id, ConfigEntryDisabler.USER)
            await hass.config_entries.async_set_disabled_by(e.entry_id, None)
    await _patch_setup(hass, db, einmal); await _patch_setup(hass, db, einmal)
    l0, t0, a0 = zuhoerer(hass), zeitgeber(hass), len(asyncio.all_tasks())
    for i in range(20):
        await _patch_setup(hass, db, einmal)
        hass.states.async_set("sensor.a", str(i + 1)); await hass.async_block_till_done()
    l1, t1, a1 = zuhoerer(hass), zeitgeber(hass), len(asyncio.all_tasks())
    await _liefern(hass, e)
    assert l0 == l1 and t1 <= t0 + 2 and a1 <= a0 + 1
    assert [w[0] for w in db.werte("sensor.a")] == [float(i) for i in range(21)]


# 5 Rechte: was darf ein normaler Benutzer?
async def test_rechte_je_dienst(hass, hass_read_only_user):
    db = FalscheDB(); e = await _einrichten(hass, db)
    offen = []
    for d in hass.services.async_services()[DOMAIN]:
        daten = {"profil": {"name": "x", "prio": 1}, "id": "x", "aktion": "hinzufuegen", "werte": ["sensor.x"], "liste": "exc_entities",
                 "feld": "standard", "wert": "alles", "entity_id": ["sensor.x"]}
        sch = hass.services.async_services()[DOMAIN][d].schema
        nur = {k: v for k, v in daten.items() if sch and k in {str(getattr(m, "schema", m)) for m in sch.schema}}
        try:
            await hass.services.async_call(DOMAIN, d, nur, blocking=True, context=Context(user_id=hass_read_only_user.id),
                                           return_response=hass.services.supports_response(DOMAIN, d).value == "only")
            offen.append(d)
        except Unauthorized:
            pass
        except Exception as err:  # noqa: BLE001
            offen.append(f"{d}: {type(err).__name__}")
    assert {o.split(":")[0] for o in offen} == {"profil_pruefen", "regel_erklaeren", "import_vorschau", "export_vorschau"}   # nur ansehen


# 6 zwei Änderungen zugleich: Ausnahme wartet auf die DB, währenddessen kommt ein Profil
async def test_aenderung_waehrend_db_antwortet(hass):
    class Lahm(FalscheDB):
        tor = None
        async def fehler_ausnahmen_lesen(self):
            if self.tor: await self.tor.wait()
            return ["sensor.alt_*"]
    db = Lahm(); e = await _einrichten(hass, db)
    assert e.options.get("fehler_ausnahmen") is None
    db.tor = asyncio.Event()
    t = hass.async_create_task(hass.services.async_call(DOMAIN, "regel_aendern", {"liste": "fehler_ausnahmen", "aktion": "hinzufuegen", "werte": ["sensor.b"]}, blocking=True))
    await asyncio.sleep(0.05)
    await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"name": "Neu", "prio": 20, "ziele": ["sensor.x"]}}, blocking=True)
    assert [p["name"] for p in e.options["profile"]] == ["Neu"]
    db.tor.set(); await t; await hass.async_block_till_done()
    assert e.options["fehler_ausnahmen"] == ["sensor.alt_*", "sensor.b"]
    assert [p["name"] for p in e.options["profile"]] == ["Neu"], "das Profil ist wieder weg"


# 7 Attribute über 16 KB im Recorder
@pytest.mark.parametrize("n", [300, 700])
async def test_attribute_passen_in_den_recorder(hass, n):
    db = FalscheDB(); e = await _einrichten(hass, db)
    s = e.runtime_data.schreiber
    namen = [f"sensor.geraet_mit_langem_namen_{i:04d}_leistung" for i in range(n)]
    for x in namen: hass.states.async_set(x, "1", {"unit_of_measurement": "W"})
    await hass.async_block_till_done(); await _liefern(hass, e)
    for x in namen: hass.states.async_set(x, "1", {"unit_of_measurement": "kW"}); hass.states.async_set(x, "2", {"unit_of_measurement": "kW"})
    await hass.async_block_till_done(); await _liefern(hass, e)
    from homeassistant.helpers.entity_component import async_update_entity
    zu_gross = {}
    for ent in er.async_entries_for_config_entry(er.async_get(hass), e.entry_id):
        await async_update_entity(hass, ent.entity_id)
    async_fire = dt_util.utcnow()
    async_fire_time_changed(hass, async_fire + timedelta(minutes=1)); await hass.async_block_till_done()
    for ent in er.async_entries_for_config_entry(er.async_get(hass), e.entry_id):
        st = hass.states.get(ent.entity_id)
        if st is None: continue
        weg = st.state_info["unrecorded_attributes"] if st.state_info else frozenset()
        g = len(json.dumps({k: v for k, v in st.attributes.items() if k not in weg}, default=str))
        if g > 4000: zu_gross[ent.entity_id] = g
    assert all(g <= 16384 for g in zu_gross.values())


# 8 stummer Server in den Dialogen (echte Verbindung, der nichts antwortet)
async def test_dialog_mit_stummem_server(hass, socket_enabled):
    offen = []
    async def stumm(r, w):
        offen.append(w); await r.read(-1); w.close()
    srv = await asyncio.start_server(stumm, "127.0.0.1", 0); port = srv.sockets[0].getsockname()[1]
    try:
        f = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        t = time.monotonic()
        async with asyncio.timeout(60):
            f = await hass.config_entries.flow.async_configure(f["flow_id"], {**DATEN, "host": "127.0.0.1", "port": port})
        assert f["errors"] == {"base": "keine_verbindung"}
    finally:
        for w in offen: w.close()
        srv.close(); await srv.wait_closed()


# 9 ohne Recorder und Oberfläche
async def test_ohne_recorder_und_frontend(hass):
    assert "recorder" not in hass.config.components and "frontend" not in hass.config.components
    db = FalscheDB(); e = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1"); await hass.async_block_till_done(); await _liefern(hass, e)
    assert db.werte("sensor.a") == [(1.0, None)] and e.state is ConfigEntryState.LOADED


# 10 krumme Zeitzonen: ein tägliches Fenster ist je Tag genau einmal offen
@pytest.mark.parametrize(("zone", "tag"), [("Asia/Kathmandu", "2026-06-01"), ("Australia/Lord_Howe", "2026-10-04"), ("Australia/Lord_Howe", "2027-04-04"),
                                           ("Pacific/Chatham", "2027-04-04"), ("America/St_Johns", "2026-11-01"), ("Africa/Casablanca", "2027-02-07"), ("America/Havana", "2026-11-01")])
@pytest.mark.parametrize(("von", "bis"), [("22:00", "06:00"), ("01:45", "02:15"), ("00:00", "00:30"), ("23:30", "01:15")])
def test_fenster_in_krummen_zonen(zone, tag, von, bis):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from custom_components.lzs.logik import fenster_aktiv
    z = ZoneInfo(zone); w = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": von}, "ende": {"bezug": "uhr", "zeit": bis}}
    start = datetime.fromisoformat(tag).replace(hour=12, tzinfo=z).astimezone(timezone.utc) - timedelta(days=2)
    an = [fenster_aktiv(w, (start + timedelta(minutes=5 * i)).astimezone(z), lambda *_: None) for i in range(4 * 288)]
    bloecke = sum(1 for a, b in zip(an, an[1:]) if b and not a)
    assert bloecke == 4, (bloecke, sum(an) * 5)


# 11 Zeitzone von HA im Betrieb geändert
async def test_zeitzone_im_betrieb_geaendert(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Berlin"); freezer.move_to("2026-12-28T10:30:00+00:00")     # 11:30 Berlin, 05:30 New York
    db = FalscheDB(); db.mit_fehler = True
    w = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "11:00"}, "ende": {"bezug": "uhr", "zeit": "12:00"}}
    e = await _einrichten(hass, db, fehler_entitaeten=True, profile=[P(was="entitaet", wann=w, ziele=["sensor.a"])])
    hass.states.async_set("sensor.a", "1"); await hass.async_block_till_done(); await _liefern(hass, e)
    assert "sensor.a" not in db.register
    await hass.config.async_update(time_zone="America/New_York"); await hass.async_block_till_done()
    hass.states.async_set("sensor.a", "2"); await hass.async_block_till_done(); await _liefern(hass, e)
    assert (2.0, None) in db.werte("sensor.a")


# 12 zwei Profile zugleich setzen, gleicher Name, verschiedene Prio; danach das richtige ändern
async def test_gleicher_name_richtiges_profil(hass):
    e = await _einrichten(hass, FalscheDB())
    ruf = lambda p: hass.services.async_call(DOMAIN, "profil_setzen", {"profil": p}, blocking=True, return_response=True)
    a, b = await asyncio.gather(ruf({"name": "Nacht", "prio": 1}), ruf({"name": "Nacht", "prio": 2}))
    assert a["id"] != b["id"]
    await ruf({"id": b["id"], "mindestdauer": 30})
    assert {p["id"]: p["mindestdauer"] for p in e.options["profile"]} == {a["id"]: 0, b["id"]: 30}


# 13 Diagnose verrät nichts, auch nicht das Passwort im Fehlertext
async def test_diagnose_ohne_geheimnisse(hass):
    from custom_components.lzs.diagnostics import async_get_config_entry_diagnostics as diag
    db = FalscheDB(); db.version = 18; db.verschluesselt = True
    daten = {**DATEN, "host": "db-server.lan", "username": "lzs_writer", "password": "geheim#1234", "ssl_ca": "/config/privat/eigene-ca.pem"}
    e = MockConfigEntry(domain=DOMAIN, data=daten, options=dict(DEFAULT_OPTIONS), unique_id="y"); e.add_to_hass(hass)
    await _patch_setup(hass, db, lambda: hass.config_entries.async_setup(e.entry_id))
    s = e.runtime_data.schreiber
    s._fehler("Connect call failed ('db-server.lan', 5432) user lzs_writer password geheim#1234")
    s._fehler("SSL: /config/privat/eigene-ca.pem nicht lesbar")
    text = json.dumps(await diag(hass, e), default=str)
    assert not [w for w in ("db-server.lan", "lzs_writer", "geheim#1234") if w in text]


async def test_loeschen_mit_paketen_auf_der_platte(hass, hass_storage, caplog):
    db = FalscheDB(); e = await _einrichten(hass, db); s = e.runtime_data.schreiber
    db.ausfall = True
    for r in range(3):
        for i in range(2000): hass.states.async_set("sensor.a", str(r * 10000 + i))
        await hass.async_block_till_done(); await _liefern(hass, e)
        s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=125); s._versiegeln_pause_bis = None
        await s._versiegeln(dt_util.utcnow())
    wartet = s.puffer_laenge; ordner = s.warteschlange.ordner
    vor = sum(os.path.getsize(os.path.join(ordner, f)) for f in os.listdir(ordner))
    caplog.clear()
    await _patch_setup(hass, db, lambda: hass.config_entries.async_remove(e.entry_id))
    warn = [r.getMessage() for r in caplog.records if r.levelno >= 30 and "noch nicht beim db-server" in r.getMessage()]
    assert vor and len(warn) == 1 and f"{wartet:,}".replace(",", ".") in warn[0]
    # neu anlegen, DB wieder da: Alles Wartende kommt an, jedes genau einmal, und nichts bleibt liegen
    db.ausfall = False
    e2 = await _einrichten(hass, db); await _liefern(hass, e2); await _liefern(hass, e2)
    soll = [float(r * 10000 + i) for r in range(3) for i in range(2000)]
    werte = [w for w, _ in db.werte("sensor.a")]
    assert sorted(werte[:len(soll)]) == soll and set(werte[len(soll):]) <= {soll[-1]}
    assert not dateien(hass, e.entry_id) and not [k for k in hass_storage if e.entry_id in k or "hinterlassen" in k]


async def test_loeschen_waehrend_ha_startet(hass):
    hass.set_state(CoreState.starting); vor = zuhoerer(hass)
    db = FalscheDB(); e = await _einrichten(hass, db, startsperre=60)
    await _patch_setup(hass, db, lambda: hass.config_entries.async_remove(e.entry_id))
    nach = zuhoerer(hass); mehr = {k: (vor.get(k, 0), v) for k, v in nach.items() if v > vor.get(k, 0)}
    hass.set_state(CoreState.running); hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED); await hass.async_block_till_done()
    hass.states.async_set("sensor.a", "1"); await hass.async_block_till_done()
    assert not db.messung


async def test_zwei_einrichtungen_zugleich(hass):
    class Lahm(FalscheDB):
        async def verbinden(self): await asyncio.sleep(0.1)
    with patch("custom_components.lzs.config_flow.Datenbank", return_value=Lahm()), patch("custom_components.lzs.Datenbank", return_value=Lahm()):
        fl = hass.config_entries.flow
        a = await fl.async_init(DOMAIN, context={"source": "user"}); b = await fl.async_init(DOMAIN, context={"source": "user"})
        ein = {**DATEN, "ssl": "aus"}
        r = await asyncio.gather(fl.async_configure(a["flow_id"], dict(ein)), fl.async_configure(b["flow_id"], dict(ein)), return_exceptions=True)
        await hass.async_block_till_done()
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize("name", ["Überwachung 🌙 „Nacht“ & <b>Tag</b>", "🌙", "日本語", "a" * 300, "  ", "Growatt/../x"])
async def test_ungewoehnliche_profilnamen(hass, name):
    e = await _einrichten(hass, FalscheDB())
    ids = []
    for prio in (1, 2, 3):
        try:
            r = await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"name": name, "prio": prio}}, blocking=True, return_response=True)
            ids.append(r["id"])
        except Exception as err:  # noqa: BLE001
            ids.append(type(err).__name__ + ": " + str(err)[:90])
    if "Error" not in ids[0]:
        assert len(set(ids)) == 3 and len(e.runtime_data.schreiber.profile) == 3
        assert [p["name"] for p in e.options["profile"]] == [name.strip()] * 3


async def test_geloescht_im_ausfall_danach_neu(hass):
    """Sensor faellt aus, Eintrag wird geloescht, Sensor kommt wieder, Eintrag neu: Der Ausfall bleibt nicht ewig offen."""
    db = FalscheDB(); db.mit_fehler = True
    e = await _einrichten(hass, db, fehler_entitaeten=True)
    hass.states.async_set("sensor.a", "1"); hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done(); await _liefern(hass, e)
    await _patch_setup(hass, db, lambda: hass.config_entries.async_remove(e.entry_id))
    hass.states.async_set("sensor.a", "5"); await hass.async_block_till_done()
    e2 = await _einrichten(hass, db, fehler_entitaeten=True); await _liefern(hass, e2)
    assert db.werte("sensor.a#f1g")[-1][0] == 0


async def test_dienst_ohne_geladenen_eintrag(hass):
    db = FalscheDB(); e = await _einrichten(hass, db)
    await _patch_setup(hass, db, lambda: hass.config_entries.async_remove(e.entry_id))
    for d, a in (("regel_erklaeren", {"entity_id": ["sensor.a"]}), ("import_vorschau", {}), ("profil_pruefen", {})):
        if hass.services.has_service(DOMAIN, d):
            with pytest.raises(ServiceValidationError):
                await hass.services.async_call(DOMAIN, d, a, blocking=True, return_response=True)


async def test_grosse_optionen_und_viele_profile(hass):
    e = await _einrichten(hass, FalscheDB())
    for i in range(1, 100):
        await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"name": f"P{i}", "prio": i, "ziele": [f"sensor.g{i}_*"]}}, blocking=True, return_response=True)
    assert len(e.runtime_data.schreiber.profile) == 99
    with pytest.raises(Exception) as x:
        await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {"name": "zu viel", "prio": 100}}, blocking=True, return_response=True)


class LangsamesRegister(FalscheDB):
    """Der db-server braucht beim Laden des Registers einen Moment."""
    tor = None
    async def register_laden(self):
        if self.tor is not None:
            self.da.set(); await self.tor.wait()
        return await super().register_laden()


@pytest.mark.parametrize("wann", ["vor dem Neuladen", "waehrend des Ladens"])
async def test_dialog_gespeichert_waehrend_neu_geladen_wird(hass, wann):
    db = LangsamesRegister(); e = await _einrichten(hass, db)
    o = await hass.config_entries.options.async_init(e.entry_id)
    o = await hass.config_entries.options.async_configure(o["flow_id"], {"next_step_id": "ausschliessen"})
    async def speichern():
        r = await hass.config_entries.options.async_configure(o["flow_id"], {"exc_entities": ["sensor.weg"]})
        assert r["type"] == "create_entry"
    if wann == "vor dem Neuladen":
        await speichern(); await hass.async_block_till_done()
    db.tor, db.da = asyncio.Event(), asyncio.Event()
    async def tun():
        t = hass.async_create_task(hass.config_entries.async_reload(e.entry_id))
        await db.da.wait()
        if wann != "vor dem Neuladen": await speichern()
        db.tor.set(); await t
    await _patch_setup(hass, db, tun)
    assert e.state is ConfigEntryState.LOADED and e.options["exc_entities"] == ["sensor.weg"]
    hass.states.async_set("sensor.weg", "1"); hass.states.async_set("sensor.da", "1"); await hass.async_block_till_done(); await _liefern(hass, e)
    assert "sensor.da" in db.register and "sensor.weg" not in db.register
