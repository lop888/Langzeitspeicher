"""0.1.39: drei Pufferfälle aus der Prüfrunde 7 (GPT 6.2 Astra, 14.12.2026).

1. Quarantäne-Sicherung scheitert -> die frische Zeile derselben Lieferung ging verloren.
2. Offline-Start mit gerettetem Puffer -> nach Wiederverbindung geliefert, blieb aber lose in der
   Sicherung; ein zweiter Start ohne geordnetes Beenden lieferte dieselben Zeilen unter neuer ID.
3. Versiegeln: Sicherung der offenen Lieferung scheitert einmal -> galt trotzdem als gesichert,
   wurde nie erneut versucht.
Jeder Test schlägt gegen 0.1.38 fehl.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_integration import DATEN, FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)
from test_offline_0133 import Weg
from test_pruefung_0114 import _zeile


# ------------------------------------------- 1. Quarantäne-Fehler verliert keine frische Zeile

async def test_1_quarantaene_fehler_verliert_frische_zeile_nicht(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    s.puffer.append(_zeile("sensor.alt", dt_util.utcnow() - timedelta(days=9), 5.0))
    hass.states.async_set("sensor.frisch", "1")
    await hass.async_block_till_done()
    echt = s._quarantaene_speichern

    async def platte_voll():
        raise OSError("No space left on device")

    s._quarantaene_speichern = platte_voll
    try:
        await _liefern(hass, entry)
    except OSError:
        pass   # 0.1.38: Fehler lief bis nach oben durch
    s._quarantaene_speichern = echt
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte("sensor.frisch") == [(1.0, None)]          # genau einmal angekommen
    assert sum(l.zeilen for l in s.quarantaene) == 1           # alte Zeile nicht verloren
    assert db.werte("sensor.alt") == []


# ------------------------------------------- 2. Offline-Start: gerettete Zeilen genau einmal

async def _start(hass, db, gespeichert, offline: bool, entry_id: str | None = None):
    weg = Weg(db) if offline else None
    extra = {"entry_id": entry_id} if entry_id else {}
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0}, **extra)
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db), \
            patch("custom_components.lzs.schreiber.Store.async_load", return_value=gespeichert):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, weg


async def test_2_offline_wiederhergestellt_nach_zweitem_start_nicht_doppelt(
        hass: HomeAssistant, db: FalscheDB, hass_storage) -> None:
    z = _zeile("sensor.gerettet", dt_util.utcnow() - timedelta(minutes=5), 42.0)
    gespeichert = {"lieferungen": [], "nachliefern": [], "offen": None, "puffer": [z.als_json()]}
    entry, weg = await _start(hass, db, gespeichert, offline=True)
    s = entry.runtime_data.schreiber
    assert s.offline
    weg.an = True
    db.verbinden = weg._orig
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte("sensor.gerettet") == [(42.0, None)]
    # Absturz: kein geordnetes Beenden. Was liegt jetzt auf der Platte?
    schluessel = f"{DOMAIN}_{entry.entry_id}_quarantaene"
    platte = hass_storage[schluessel]["data"] if schluessel in hass_storage else gespeichert
    pakete = [p for p in s.warteschlange.pakete]
    # zweiter Start mit diesem Plattenstand (gleiche Warteschlange auf der Platte)
    entry2, _ = await _start(hass, db, platte, offline=False)
    s2 = entry2.runtime_data.schreiber
    s2.warteschlange.ordner = s.warteschlange.ordner
    await s2.warteschlange.laden()
    for _ in range(3):
        await _liefern(hass, entry2)
    assert db.werte("sensor.gerettet") == [(42.0, None)], (platte, pakete)


# ------------------------------------------- 3. Gescheiterte Sicherung wird nachgeholt

async def test_3_versiegeln_sicherung_scheitert_einmal_wird_nachgeholt(
        hass: HomeAssistant, db: FalscheDB, hass_storage) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)                    # Entität ist registriert
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    db.ausfall = True
    await _liefern(hass, entry)                    # Lieferung gebildet, Senden scheitert
    assert s.offen is not None
    offen_id = s.offen.id
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=120)
    echt = s._store.async_save
    zaehler = {"n": 0}

    async def einmal_kaputt(daten):
        zaehler["n"] += 1
        if zaehler["n"] == 1:
            raise OSError("I/O error")
        await echt(daten)

    with patch.object(s._store, "async_save", side_effect=einmal_kaputt):
        await _liefern(hass, entry)                # Versiegeln: Sicherung scheitert
        hass.states.async_set("sensor.a", "3")
        await hass.async_block_till_done()
        s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=120)
        await _liefern(hass, entry)                # nächster Versuch muss nachsichern
    gesichert = hass_storage.get(f"{DOMAIN}_{entry.entry_id}_quarantaene", {}).get("data", {})
    ids = [l["id"] for l in gesichert.get("nachliefern", [])]
    assert str(offen_id) in ids, gesichert


async def test_2b_absturz_vor_der_sicherung_gleiche_id_kein_duplikat(hass: HomeAssistant, db: FalscheDB) -> None:
    """Schlimmster Zeitpunkt: Paket geliefert, die Sicherung ohne losen Rest kam nie auf die Platte.

    Der zweite Start sieht den alten Stand und liefert dieselben Zeilen erneut – mit derselben,
    aus dem Inhalt abgeleiteten ID. Die DB erkennt sie als schon erhalten.
    """
    z = _zeile("sensor.gerettet", dt_util.utcnow() - timedelta(minutes=5), 42.0)
    gespeichert = {"lieferungen": [], "nachliefern": [], "offen": None, "puffer": [z.als_json()]}
    entry, weg = await _start(hass, db, gespeichert, offline=True)
    weg.an = True
    db.verbinden = weg._orig
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte("sensor.gerettet") == [(42.0, None)]
    # 0.1.41: dieselbe Installation startet neu – derselbe Eintrag (die Rest-ID enthält die Quelle)
    eid = entry.entry_id
    await hass.config_entries.async_remove(eid)
    entry2, _ = await _start(hass, db, gespeichert, offline=False, entry_id=eid)   # alter Plattenstand
    for _ in range(3):
        await _liefern(hass, entry2)
    assert db.werte("sensor.gerettet") == [(42.0, None)]
