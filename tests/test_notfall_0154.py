"""0.1.54: Notfall-API – die Option „freigeben“ wird in die DB gespiegelt (SQL 880), Standard gesperrt."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.lzs.const import NOTFALL_WIEDERHOLEN_S
from test_integration import FalscheDB, _einrichten, _liefern


class DB(FalscheDB):
    """FalscheDB mit SQL 880."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.mit_notfall: bool | None = True
        self.notfall: list[bool] = []
        self.notfall_kaputt = 0

    async def notfall_setzen(self, frei: bool) -> bool:
        self._pruefen()
        if self.notfall_kaputt > 0:
            self.notfall_kaputt -= 1
            raise RuntimeError("permission denied for schema lzs_notfall")
        self.notfall.append(bool(frei))
        return bool(frei)


async def _formular(hass: HomeAssistant, entry, frei: bool | None = None):
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "notfall"})
    if frei is None:
        return r
    return await hass.config_entries.options.async_configure(r["flow_id"], {"notfall_api_frei": frei})


async def test_standard_ist_gesperrt(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.notfall == [False]
    assert s.stats["notfall_api"] == "gesperrt"
    # nicht bei jedem Takt erneut
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.notfall == [False]


async def test_freigeben_und_sperren_ueber_die_einstellungen(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    r = await _formular(hass, entry)
    assert r["type"] == FlowResultType.FORM and r["step_id"] == "notfall"
    assert r["description_placeholders"]["stand"] == "gesperrt"
    assert r["description_placeholders"]["schema"] == "lzs_notfall"
    r = await _formular(hass, entry, True)
    assert r["type"] == FlowResultType.CREATE_ENTRY and entry.options["notfall_api_frei"] is True
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.notfall == [False, True]
    assert entry.runtime_data.schreiber.stats["notfall_api"] == "freigegeben"
    # andere Optionen ändern löst nichts aus
    hass.config_entries.async_update_entry(entry, options={**entry.options, "intervall": 7})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.notfall == [False, True]
    await _formular(hass, entry, False)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.notfall == [False, True, False]
    assert entry.runtime_data.schreiber.stats["notfall_api"] == "gesperrt"


async def test_freigabe_bleibt_ueber_neustart(hass: HomeAssistant) -> None:
    db = DB()
    entry = await _einrichten(hass, db, notfall_api_frei=True)
    await _liefern(hass, entry)
    assert db.notfall == [True]


async def test_beenden_sperrt_nicht(hass: HomeAssistant) -> None:
    """Die API ist für die Zeit ohne HA da: Beim Beenden bleibt der Wert in der DB stehen."""
    db = DB()
    entry = await _einrichten(hass, db, notfall_api_frei=True)
    await _liefern(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert db.notfall == [True]


async def test_ohne_sql_880_gesperrt_ohne_fehler(hass: HomeAssistant) -> None:
    db = DB()
    db.mit_notfall = False
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.notfall == [] and s.stats["notfall_api"] == "SQL 880 fehlt – gesperrt"
    assert not any("Notfall" in z for z in s.fehler_log)


async def test_ohne_sql_880_freigabe_wird_einmal_gemeldet(hass: HomeAssistant) -> None:
    db = DB()
    db.mit_notfall = False
    entry = await _einrichten(hass, db, notfall_api_frei=True)
    for _ in range(3):
        await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.notfall == []
    assert sum("SQL 880 ist nicht eingespielt" in z for z in s.fehler_log) == 1


async def test_sql_880_kommt_spaeter(hass: HomeAssistant) -> None:
    """880 wird eingespielt, während HA läuft: Die nächste Schema-Prüfung findet es, dann wird gesetzt."""
    db = DB()
    db.mit_notfall = False
    entry = await _einrichten(hass, db, notfall_api_frei=True)
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.notfall == []
    db.mit_notfall = True
    await s.schema_nachpruefen()
    await _liefern(hass, entry)
    assert db.notfall == [True] and s.stats["notfall_api"] == "freigegeben"
    # weitere Prüfungen ohne Änderung setzen nicht erneut
    await s.schema_nachpruefen()
    await _liefern(hass, entry)
    assert db.notfall == [True]


async def test_setzen_scheitert_spaeter_erneut(hass: HomeAssistant, freezer) -> None:
    db = DB()
    db.notfall_kaputt = 1
    entry = await _einrichten(hass, db, notfall_api_frei=True)
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.notfall == [] and s.stats["notfall_api"].startswith("Fehler:")
    assert s.stats["zeilen_gesamt"] >= 0      # Betrieb läuft weiter
    await _liefern(hass, entry)
    assert db.notfall == [], "erst nach der Wartezeit erneut"
    freezer.tick(timedelta(seconds=NOTFALL_WIEDERHOLEN_S + 1))
    await _liefern(hass, entry)
    assert db.notfall == [True] and s.stats["notfall_api"] == "freigegeben"


async def test_db_weg_setzt_wenn_er_wieder_da_ist(hass: HomeAssistant, freezer) -> None:
    """Sperre geändert, während der db-server weg ist: gesetzt wird, sobald er wieder da ist (Takt 60 s)."""
    db = DB()
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.notfall == [False]
    db.ausfall = True
    await _formular(hass, entry, True)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.notfall == [False] and s.stats["notfall_api"].startswith("Fehler:")
    db.ausfall = False
    freezer.tick(timedelta(seconds=NOTFALL_WIEDERHOLEN_S + 1))
    await _liefern(hass, entry)
    assert db.notfall == [False, True] and s.stats["notfall_api"] == "freigegeben"
