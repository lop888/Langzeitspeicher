"""0.1.65: lzs vergleicht die Uhr des db-servers mit der von Home Assistant."""

from __future__ import annotations

import logging

import pytest

from homeassistant.core import HomeAssistant

from test_integration import FalscheDB, _einrichten


@pytest.mark.parametrize(("abweichung", "text"), [(2 * 86400, "rund 2 Tage vor"), (-7200, "rund 2 Stunden nach"), (300, "rund 5 Minuten vor")])
async def test_falsche_uhr_wird_einmal_gemeldet(hass: HomeAssistant, caplog, abweichung: int, text: str) -> None:
    db = FalscheDB()
    zustand = await db.zustand()

    async def mit_uhr():
        return {**zustand, **({} if uhr is None else {"uhr_abweichung_s": uhr})}

    db.zustand, uhr = mit_uhr, 0
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    caplog.set_level(logging.WARNING)
    for uhr in (0, 299, -299, None):
        await s.zustand_abfragen()
    assert "Uhr des db-servers" not in caplog.text
    for uhr in (abweichung, abweichung, None, abweichung):
        await s.zustand_abfragen()
    assert caplog.text.count("Die Uhr des db-servers geht ") == caplog.text.count(f"Die Uhr des db-servers geht {text}, ") > 0
    assert sum("geht" in r.getMessage() and "Uhr des db-servers" in r.getMessage() for r in caplog.records) == 1
    uhr = 1
    await s.zustand_abfragen()
    assert "stimmen wieder überein" in caplog.text
    assert hass.states.get("sensor.langzeitspeicher_lzs_db_jobs_mit_fehler").attributes["uhr_abweichung_s"] == 1
