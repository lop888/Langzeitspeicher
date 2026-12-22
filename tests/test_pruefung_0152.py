"""0.1.52: Nachweise zu einer Fremdprüfung von 0.1.51 (19.12.2026) – gemeldete „Fehler im Code“,
die keine sind. Die Tests halten fest, warum; an der Integration wurde dafür nichts geändert.
(Der dritte, „_fehler_verpasst wird nie zurückgesetzt“, ist schon durch tests/test_pruefung_0148.py
widerlegt: _fehler_nachpruefen setzt es zurück.)"""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant

from custom_components.lzs import db as db_modul
from custom_components.lzs.const import DEFAULT_OPTIONS
from test_integration import _liefern
from test_profile_0129 import P, _db, _einrichten

F = "sensor.a#f1g"


async def test_wartender_fehler_faellt_weg_wenn_sensor_in_sperre_gueltig_wird(hass: HomeAssistant) -> None:
    """Gemeldet: Ein Ausfall in der Mindestdauer bleibe stehen, wenn der Sensor während einer Sperre wieder
    gültig wird, und werde später fälschlich nachgetragen. Stimmt nicht: „wieder gültig“ räumt den wartenden
    Ausfall weg, bevor die Sperre überhaupt geprüft wird."""
    db = _db()
    kurz = P(id="kurz", name="Kurz", prio=20, mindestdauer=10, ziele=["sensor.a"])
    entry = await _einrichten(hass, db, profile=[kurz])
    s = entry.runtime_data.schreiber
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    assert "sensor.a" in s._fehler_wartet
    # jetzt greift zusätzlich eine Sperre mit höherer Priorität
    sperre = P(id="zu", name="Zu", prio=10, ziele=["sensor.a"])
    s.optionen_setzen({**DEFAULT_OPTIONS, **entry.options, "profile": [kurz, sperre]})
    assert s.profil("sensor.a", "fehler").erlaubt is False
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    assert "sensor.a" not in s._fehler_wartet
    s._fehler_faellig(alle=True)
    await _liefern(hass, entry)
    assert F not in db.register or db.werte(F) == []


async def test_zeitlimit_wirft_genau_einen_fehler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gemeldet: nach dem eigenen TimeoutError werde „immer“ noch ein zweites raise ausgeführt. Stimmt nicht:
    Das zweite raise läuft nur, wenn das erste nicht lief (fremder TimeoutError mit eigenem Text)."""
    monkeypatch.setattr(db_modul, "DB_ZEITLIMIT_S", 0.01)

    class X:
        @db_modul._begrenzt
        async def haengt(self):
            await asyncio.sleep(5)

        @db_modul._begrenzt
        async def eigener(self):
            raise TimeoutError("vom Treiber")

    with pytest.raises(TimeoutError) as e1:
        await X().haengt()
    assert "db-server antwortet nicht (haengt" in str(e1.value)
    assert isinstance(e1.value.__cause__, TimeoutError) and e1.value.__context__ is e1.value.__cause__
    with pytest.raises(TimeoutError) as e2:
        await X().eigener()
    assert str(e2.value) == "vom Treiber" and e2.value.__cause__ is None
