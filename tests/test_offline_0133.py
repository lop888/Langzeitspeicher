"""0.1.33 Punkt 4b: HA startet, während der db-server weg ist.

Vorher: ConfigEntryNotReady – bis zur Rückkehr des db-servers wurde nichts gepuffert.
Jetzt: offline starten, puffern, nach 60 s auf die Platte versiegeln, Verbindung mit
wachsendem Abstand nachholen; erst wenn Verbindung + Schema passen, Register laden und
alles genau einmal nachliefern.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import SchemaFehler

from test_integration import DATEN, FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)
from test_warteschlange_0131 import _dateien

SCHEMA = "sensor.langzeitspeicher_lzs_schema_status"


class Weg:
    """Schaltet verbinden() der falschen DB ab/an und zählt Versuche."""

    def __init__(self, db: FalscheDB) -> None:
        self.db, self.an, self.versuche = db, False, 0
        self._orig = db.verbinden
        db.verbinden = self.verbinden

    async def verbinden(self):
        self.versuche += 1
        if not self.an:
            raise OSError("Connect call failed ('192.168.1.10', 5432)")
        return await self._orig()


async def _offline_einrichten(hass, db, **optionen) -> tuple[MockConfigEntry, Weg]:
    weg = Weg(db)
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0, **optionen},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, weg


async def test_offline_start_puffert_versiegelt_und_liefert_nach(hass: HomeAssistant, db: FalscheDB) -> None:
    entry, weg = await _offline_einrichten(hass, db)
    assert entry.state is config_entries.ConfigEntryState.LOADED       # vorher: SETUP_RETRY
    s = entry.runtime_data.schreiber
    assert s.offline
    st = hass.states.get(SCHEMA)
    assert st.state == "offline" and st.attributes["liefern_angehalten"] is True

    hass.states.async_set("sensor.zaehler", "100", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)                 # Versuch scheitert, Uhr fürs Versiegeln läuft
    s._zuletzt_versiegelt -= timedelta(seconds=61)
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)                 # jetzt auf die Platte
    assert len(_dateien(s)) >= 1 and s.warteschlange.zeilen == 3
    assert db.messung == []

    weg.an = True
    hass.states.async_set("sensor.a", "3")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert not s.offline
    assert db.werte("sensor.zaehler") == [(100.0, None)]
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None), (3.0, None)]
    assert _dateien(s) == [] and s.puffer_laenge == 0
    s._melden()
    await hass.async_block_till_done()
    assert hass.states.get(SCHEMA).state == "ok"


async def test_wartezeit_wird_eingehalten(hass: HomeAssistant, db: FalscheDB) -> None:
    entry, weg = await _offline_einrichten(hass, db)
    s = entry.runtime_data.schreiber
    vorher = weg.versuche
    s._naechster_versuch = dt_util.utcnow() + timedelta(minutes=5)
    await s.leeren()                            # noch nicht fällig: kein Verbindungsversuch
    assert weg.versuche == vorher
    await _liefern(hass, entry)                 # fällig
    assert weg.versuche == vorher + 1 and s._fehler_in_folge >= 2
    s.schema_freigeben()                        # 10-min-Takt: Schema ok, Register fehlt noch
    assert s.schema_stand["status"] == "offline" and s.offline


async def test_puffer_vom_letzten_beenden_offline_nicht_verloren(hass: HomeAssistant, db: FalscheDB) -> None:
    """Beim Beenden gesicherter Puffer, Neustart ohne db-server: bleibt erhalten, genau einmal geliefert."""
    entry = await _einrichten(hass, db)
    db.ausfall = True
    hass.states.async_set("sensor.zaehler", "7", {"state_class": "total_increasing"})
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    weg = Weg(db)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert s.offline and s.puffer_laenge == 1
    # erneutes Beenden offline: wieder gesichert
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    weg.an, db.ausfall = True, False
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte("sensor.zaehler") == [(7.0, None)]


async def test_schema_passt_beim_nachholen_nicht(hass: HomeAssistant, db: FalscheDB) -> None:
    entry, weg = await _offline_einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    weg.an = True
    orig = db.schema_pruefen

    async def zu_neu():
        db.version_server = 99
        raise SchemaFehler("Schema-Version 99 ist neuer", art="zu_neu")

    db.schema_pruefen = zu_neu
    await _liefern(hass, entry)
    assert s.offline and s.schema_sperre is not None and db.messung == []
    s._melden()
    await hass.async_block_till_done()
    st = hass.states.get(SCHEMA)
    assert st.state == "zu_neu" and st.attributes["schema_version_server"] == 99
    db.schema_pruefen = orig
    db.version_server = 4
    await _liefern(hass, entry)
    assert not s.offline and s.schema_sperre is None
    assert db.werte("sensor.a") == [(1.0, None)]


async def test_schema_beim_start_weiter_harter_fehler(hass: HomeAssistant, db: FalscheDB) -> None:
    """Erreichbar, aber Schema passt nicht: wie bisher nicht laden (kein Offline-Start)."""
    async def zu_alt():
        raise SchemaFehler("zu alt", art="zu_alt")

    db.schema_pruefen = zu_alt
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options=dict(DEFAULT_OPTIONS))
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR


async def test_ohne_register_nie_liefern(hass: HomeAssistant, db: FalscheDB) -> None:
    """Auch ohne Wartezeit: solange offline (Register nicht geladen) geht nichts raus."""
    from unittest.mock import AsyncMock
    entry, _weg = await _offline_einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    with patch.object(s, "_verbinden_nachholen", AsyncMock(return_value=False)):
        await _liefern(hass, entry)
    assert s.offline and db.messung == [] and s.puffer_laenge == 1
