"""Audit Runde 6 (ChatGPT), Befund 1: Quarantäne je Datensatz an der Rohdatengrenze teilen."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.db import Lieferung
from tests.test_integration import FalscheDB, _einrichten, db  # noqa: F401


def _ds(tage: float, wert: float):
    return (dt_util.utcnow() - timedelta(days=tage), 1, wert, None, None)


async def _mit_quarantaene(hass, db, *lieferungen):
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.z"] = (1, "letzter", None)
    s.quarantaene.extend(lieferungen)
    return s


async def test_gemischt_juengere_werden_geliefert(hass: HomeAssistant, db: FalscheDB) -> None:
    s = await _mit_quarantaene(hass, db, Lieferung(datensaetze=[_ds(11, 100.0), _ds(9, 101.0), _ds(8.8, 102.0)]))
    antwort = await s.quarantaene_wiederholen(auch_alte=True)
    assert db.werte("sensor.z") == [(101.0, None), (102.0, None)]
    assert antwort["gesperrt"] == 1 and antwort["geliefert"] == 1 and antwort["davon_teilweise"] == 1
    # nur der Datensatz vor der Grenze bleibt, nichts doppelt, nichts verloren
    assert [[d[2] for d in l.datensaetze] for l in s.quarantaene] == [[100.0]]
    assert "Rohdatengrenze" in s.quarantaene[0].letzter_fehler
    # zweiter Aufruf: bleibt gesperrt, nichts doppelt geliefert
    await s.quarantaene_wiederholen(auch_alte=True)
    assert db.werte("sensor.z") == [(101.0, None), (102.0, None)]
    assert [[d[2] for d in l.datensaetze] for l in s.quarantaene] == [[100.0]]


async def test_junger_teil_ohne_auch_alte(hass: HomeAssistant, db: FalscheDB) -> None:
    """Der junge Teil ist nicht 'zu alt': er geht auch ohne auch_alte raus."""
    s = await _mit_quarantaene(hass, db, Lieferung(datensaetze=[_ds(11, 100.0), _ds(2, 103.0)]))
    antwort = await s.quarantaene_wiederholen()
    assert db.werte("sensor.z") == [(103.0, None)]
    assert antwort["gesperrt"] == 1 and len(s.quarantaene) == 1


async def test_zu_alter_junger_teil_braucht_auch_alte(hass: HomeAssistant, db: FalscheDB) -> None:
    s = await _mit_quarantaene(hass, db, Lieferung(datensaetze=[_ds(11, 100.0), _ds(9, 101.0)]))
    await s.quarantaene_wiederholen()
    assert db.werte("sensor.z") == []
    assert sorted(l.zeilen for l in s.quarantaene) == [1, 1]  # geteilt, beide noch da
    await s.quarantaene_wiederholen(auch_alte=True)
    assert db.werte("sensor.z") == [(101.0, None)]
    assert [l.zeilen for l in s.quarantaene] == [1]


async def test_db_weg_beim_nachliefern_nichts_doppelt(hass: HomeAssistant, db: FalscheDB) -> None:
    s = await _mit_quarantaene(hass, db, Lieferung(datensaetze=[_ds(11, 100.0), _ds(9, 101.0), _ds(9, 102.0)]))
    db.ausfall = True
    await s.quarantaene_wiederholen(auch_alte=True)
    werte = sorted(d[2] for l in s.quarantaene for d in l.datensaetze)
    assert werte == [100.0, 101.0, 102.0]  # jeder Datensatz genau einmal
    db.ausfall = False
    await s.quarantaene_wiederholen(auch_alte=True)
    assert db.werte("sensor.z") == [(101.0, None), (102.0, None)]


async def test_schon_angekommen_per_protokoll(hass: HomeAssistant, db: FalscheDB) -> None:
    """Junger Teil behält die ID: war die Lieferung schon da, wird nichts doppelt geschrieben."""
    lief = Lieferung(datensaetze=[_ds(11, 100.0), _ds(9, 101.0)])
    s = await _mit_quarantaene(hass, db, lief)
    db.lieferungen.add(lief.id)  # Protokoll kennt die Lieferung (Einzelabgleich allein fände nichts)
    antwort = await s.quarantaene_wiederholen(auch_alte=True)
    assert antwort["schon_vorhanden"] == 1
    assert db.werte("sensor.z") == []  # nicht erneut geschrieben


async def test_ganz_vor_der_grenze_unveraendert(hass: HomeAssistant, db: FalscheDB) -> None:
    lief = Lieferung(datensaetze=[_ds(12, 1.0), _ds(11, 2.0)])
    s = await _mit_quarantaene(hass, db, lief)
    antwort = await s.quarantaene_wiederholen(auch_alte=True)
    assert antwort["gesperrt"] == 1 and s.quarantaene == [lief]  # dieselbe Lieferung, nicht kopiert


async def test_quarantaene_ergebnis_je_eintrag(hass: HomeAssistant, db: FalscheDB) -> None:
    """Zwei Einträge mit gleichem Titel: beide Ergebnisse kommen zurück (Audit-Liste, Punkt 1)."""
    from custom_components.lzs.const import DOMAIN
    from tests.test_integration import _einrichten as einrichten
    e1 = await einrichten(hass, db)
    hass.config_entries.async_update_entry(e1, title="Gleich")
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    e2 = MockConfigEntry(domain=DOMAIN, title="Gleich", data=dict(e1.data) | {"schema": "lzs_zwei"},
                         options=dict(e1.options), unique_id="zwei")
    e2.add_to_hass(hass)
    from unittest.mock import patch
    with patch("custom_components.lzs.Datenbank", return_value=FalscheDB()):
        assert await hass.config_entries.async_setup(e2.entry_id)
        await hass.async_block_till_done()
    antwort = await hass.services.async_call(DOMAIN, "quarantaene_wiederholen", {},
                                             blocking=True, return_response=True)
    assert len(antwort) == 2
    assert set(antwort) == {f"Gleich ({e1.entry_id})", f"Gleich ({e2.entry_id})"}
