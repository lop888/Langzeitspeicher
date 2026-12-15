"""0.1.41: Nachtest der Prüfung vom 14.12.2026 (lzs/test_target_switch_review.py), auf Sollverhalten umgestellt.

Offene Gas-Lieferung an DB A, dann Reconfigure auf DB B, in der die Nummer 1 Wasser bedeutet. Vorher landete
123,4 unter Wasser. Soll: der Wert kommt unter Gas an (Nummern über die mitgesicherten Namen neu zugeordnet),
Wasser bleibt leer. HA-Flow + zwei DB-Attrappen, keine Netzwerkverbindung.
"""
from unittest.mock import AsyncMock,patch
import asyncpg,pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry
from custom_components.lzs.const import DOMAIN,DEFAULT_OPTIONS
from test_integration import _einrichten,_liefern,DATEN,FalscheDB,db

async def test_pending_batch_reconfigure_target(hass,db):
    a=db;b=FalscheDB(); await a.entitaeten_registrieren([('sensor.gas',None,'mittel')]);await b.entitaeten_registrieren([('sensor.water',None,'mittel')]);assert a.nr('sensor.gas')==b.nr('sensor.water')==1
    entry=await _einrichten(hass,a);hass.states.async_set('sensor.gas','123.4');await hass.async_block_till_done()
    a.liefern=AsyncMock(side_effect=ConnectionError('test: DB A busy'));await _liefern(hass,entry);assert entry.runtime_data.schreiber.offen is not None;assert a.messung==[]
    with patch('custom_components.lzs.Datenbank',return_value=b),patch('custom_components.lzs.config_flow.Datenbank',return_value=b):
        f=await entry.start_reconfigure_flow(hass);response=await hass.config_entries.flow.async_configure(f['flow_id'],{'host':'db-b','port':5432,'username':'test','password':'test'});await hass.async_block_till_done();assert entry.state is ConfigEntryState.LOADED
        await _liefern(hass,entry);await _liefern(hass,entry)
        print('FLOW',response.get('reason'),entry.data['host'], 'target B water',b.werte('sensor.water'), 'target B gas',b.werte('sensor.gas') if 'sensor.gas' in b.register else 'not registered'); assert b.werte('sensor.water')==[] and b.werte('sensor.gas')==[(123.4,None)]
        await hass.config_entries.async_unload(entry.entry_id)


async def test_ziel_pruefen_ordnet_entitaet_und_attribute_neu(hass):
    """Gleiche Nummern, andere Bedeutung – auch Attributsätze werden über ihren Hash neu zugeordnet."""
    import uuid as _uuid
    from datetime import datetime, timezone
    from custom_components.lzs.db import Lieferung
    from custom_components.lzs.schreiber import Schreiber
    b = FalscheDB()
    await b.entitaeten_registrieren([("sensor.water", None, "mittel")])      # Nr. 1 = Wasser
    await b.attribute_registrieren([(b"\x00" * 4, "{}")])                      # Attr 1 = fremder Satz
    s = Schreiber(hass, b, dict(DEFAULT_OPTIONS), "ziel_test")
    s._register = await b.register_laden() if hasattr(b, "register_laden") else dict(b.register)
    t = datetime(2026, 12, 15, tzinfo=timezone.utc)
    lief = Lieferung(datensaetze=[(t, 1, 123.4, None, 1)], id=_uuid.uuid4(),
                     namen={1: ["sensor.gas", "m³", "letzter"]}, attr={1: [(b"\x11" * 4).hex(), '{"a": 1}']})
    await s._ziel_pruefen(lief)
    gas, attr = b.register["sensor.gas"][0], b.attribute[b"\x11" * 4]
    assert gas != 1 and attr != 1
    assert lief.datensaetze == [(t, gas, 123.4, None, attr)]
    assert b.register["sensor.gas"][1] == "letzter"
    unveraendert = Lieferung(datensaetze=[(t, gas, 1.0, None, None)], namen={gas: ["sensor.gas", "m³", "letzter"]})
    await s._ziel_pruefen(unveraendert)
    assert unveraendert.datensaetze == [(t, gas, 1.0, None, None)]


async def test_altlieferung_ohne_namen_nach_dbwechsel_gesperrt(hass, hass_storage, tmp_path):
    """0.1.43 (Nachprüfung Luna 15.12.): Lieferung ohne Namen (vor 0.1.42 gesichert), dann andere DB –
    nicht senden (vorher landete der Gaswert unter Wasser), sondern gesperrt in die Quarantäne."""
    import uuid as _uuid
    from datetime import timezone
    from homeassistant.util import dt as dt_util
    from custom_components.lzs.db import Lieferung
    from custom_components.lzs.schreiber import Schreiber
    b = FalscheDB()
    await b.entitaeten_registrieren([("sensor.water", None, "mittel")])   # Nr. 1 = Wasser
    b.ziel = "db-b:5432/homeassistant/lzs"
    alt = Lieferung(datensaetze=[(dt_util.utcnow(), 1, 123.4, None, None)], id=_uuid.uuid4())   # ohne namen
    hass_storage["lzs_zw_test_quarantaene"] = {"version": 1, "key": "lzs_zw_test_quarantaene", "data": {
        "lieferungen": [], "nachliefern": [alt.als_json()], "ziel": "db-a:5432/homeassistant/lzs"}}
    s = Schreiber(hass, b, dict(DEFAULT_OPTIONS), "zw_test")
    s.warteschlange.ordner = str(tmp_path / "ws")
    with patch("custom_components.lzs.schreiber.async_at_started", return_value=lambda: None):
        await s.starten()
    s.abmelden()
    s._naechster_versuch = None
    await s.leeren()
    assert b.messung == [] and [q.id for q in s.quarantaene] == [alt.id]
    r = await s.quarantaene_wiederholen(auch_alte=True)
    assert b.messung == [] and r["verbleibend"] == 1
    # gleiche DB wie vorher: nichts gesperrt
    hass_storage["lzs_zw2_quarantaene"] = {"version": 1, "key": "lzs_zw2_quarantaene", "data": {
        "lieferungen": [], "nachliefern": [alt.als_json()], "ziel": b.ziel}}
    s2 = Schreiber(hass, b, dict(DEFAULT_OPTIONS), "zw2")
    s2.warteschlange.ordner = str(tmp_path / "ws2")
    with patch("custom_components.lzs.schreiber.async_at_started", return_value=lambda: None):
        await s2.starten()
    s2.abmelden()
    assert len(s2.nachliefern) == 1 and not s2.quarantaene
