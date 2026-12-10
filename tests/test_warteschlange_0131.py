"""0.1.31 Punkt 4: Warteschlange auf der HA-Platte bei DB-Ausfall.

- kurzer Ausfall (< 60 s): nichts auf die Platte
- längerer Ausfall: Puffer wird als Paket mit fester UUID versiegelt und gespeichert
- DB wieder da: Paket wird unter seiner UUID geliefert, Datei weg, keine Doppelten –
  auch wenn die Datei nach dem Liefern noch liegt (Absturz) oder HA neu startet
- Grenze in MB: Momentanwerte erst ausdünnen, dann verwerfen; Zähler/Ausfälle nie
"""

from __future__ import annotations

from datetime import timedelta
import os
import uuid
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.logik import ausduennen
from custom_components.lzs.schreiber import Zeile
from custom_components.lzs.warteschlange import Warteschlange

from test_integration import FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)

WS = "sensor.langzeitspeicher_lzs_werte_in_warteschlange"


def _z(eid: str, sek: int, wert: float | None = 1.0, zaehler: bool = False, attr: bytes | None = None,
       basis=None) -> Zeile:
    basis = basis or dt_util.utcnow().replace(second=0, microsecond=0) - timedelta(hours=3)
    return Zeile(basis + timedelta(seconds=sek), eid, wert, None, attr, '{"a":1}' if attr else None,
                 "mittel", "W", zaehler)


def _dateien(s) -> list[str]:
    o = s.warteschlange.ordner
    return sorted(f for f in os.listdir(o) if f.endswith(".json")) if os.path.isdir(o) else []


async def _ausfall_lang(hass, entry, db) -> None:
    """DB weg, Werte anfallen lassen, Ausfall länger als 60 s 'dauern' lassen."""
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.zaehler", "100", {"state_class": "total_increasing"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)            # erster Fehler: Uhr fürs Versiegeln startet
    s._zuletzt_versiegelt -= timedelta(seconds=61)
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)            # jetzt versiegeln


# ----------------------------------------------------------------- Logik

def test_ausduennen_letzter_je_minute_wichtige_bleiben() -> None:
    zs = [_z("sensor.m", s) for s in range(0, 180, 10)]            # 3 Minuten, je 6 Werte
    zs += [_z("sensor.k", s, zaehler=True) for s in range(0, 180, 30)]
    zs += [_z("sensor.m", 95, wert=None)]                          # Ausfall-Markierung
    zs.sort(key=lambda z: z.zeit)
    behalten, weg = ausduennen(zs, lambda z: z.wichtig, lambda z: (z.entity_id, z.zeit.replace(second=0)))
    m = [z for z in behalten if z.entity_id == "sensor.m" and not z.ist_null]
    assert [z.zeit.second for z in m] == [50, 50, 50]               # letzter je Minute
    assert sum(1 for z in behalten if z.zaehler) == 6
    assert any(z.ist_null for z in behalten)
    assert len(weg) == 15 and not any(z.wichtig for z in weg)
    assert [z.zeit for z in behalten] == sorted(z.zeit for z in behalten)


def test_ausduennen_attributsatz_wandert_mit() -> None:
    zs = [_z("sensor.m", 0, attr=b"a"), _z("sensor.m", 10, attr=b"b"), _z("sensor.m", 20)]
    behalten, _weg = ausduennen(zs, lambda z: z.wichtig, lambda z: (z.entity_id, z.zeit.replace(second=0)))
    assert len(behalten) == 1 and behalten[0].attr_hash == b"b"     # jüngster Satz


# ----------------------------------------------------------------- Betrieb

async def test_kurzer_ausfall_nicht_auf_platte(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert _dateien(s) == [] and s.puffer_laenge == 1


async def test_langer_ausfall_versiegelt_und_liefert_unter_paket_id(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _ausfall_lang(hass, entry, db)
    assert len(_dateien(s)) == 1, "Paket nicht auf der Platte"
    assert s.puffer == [] and s.puffer_laenge == 3
    st = hass.states.get(WS)
    paket_id = s.warteschlange.pakete[0].id

    db.ausfall = False
    await _liefern(hass, entry)
    assert _dateien(s) == [] and s.puffer_laenge == 0
    assert paket_id in db.lieferungen
    assert [w[0] for w in db.werte("sensor.a")] == [1.0, 2.0]
    assert [w[0] for w in db.werte("sensor.zaehler")] == [100.0]
    assert st is not None


async def test_datei_nach_lieferung_noch_da_keine_doppelten(hass: HomeAssistant, db: FalscheDB) -> None:
    """Absturz zwischen Bestätigung und Löschen: beim nächsten Lesen erkennt die DB die UUID."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _ausfall_lang(hass, entry, db)
    db.ausfall = False
    with patch.object(Warteschlange, "entfernen", AsyncMock()):
        await _liefern(hass, entry)
    assert len(_dateien(s)) == 1                       # Datei liegt noch
    n = len(db.messung)
    await s.warteschlange.laden()                      # wie nach einem Neustart
    await _liefern(hass, entry)
    assert len(db.messung) == n, "doppelt geschrieben"
    assert _dateien(s) == []


async def test_paket_ueberlebt_neustart(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _ausfall_lang(hass, entry, db)
    ordner = s.warteschlange.ordner
    with patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert len([f for f in os.listdir(ordner) if f.endswith(".json")]) == 1
    db.ausfall = False
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert [w[0] for w in db.werte("sensor.a")] == [1.0, 2.0]
    assert [w[0] for w in db.werte("sensor.zaehler")] == [100.0]
    assert [f for f in os.listdir(ordner) if f.endswith(".json")] == []


async def test_schema_sperre_versiegelt_auch(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    s.schema_sperre = "Test"
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    s._zuletzt_versiegelt -= timedelta(seconds=61)
    await _liefern(hass, entry)
    assert len(_dateien(s)) == 1 and db.liefer_aufrufe == 0


async def test_nachsenden_mehrere_pakete_je_takt(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    for i in range(6):
        await s.warteschlange.ablegen([_z("sensor.a", i * 60, wert=float(i))])
    await _liefern(hass, entry)                        # ein Takt
    assert s.warteschlange.pakete == [] and len(db.werte("sensor.a")) == 6


async def test_zu_alter_teil_einmal_in_quarantaene(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    alt = dt_util.utcnow() - timedelta(days=9)
    p = await s.warteschlange.ablegen([_z("sensor.a", 0, basis=alt), _z("sensor.a", 0, wert=5.0)])
    assert await s._paket_bilden(p)
    assert await s._paket_bilden(p)                    # nochmal (wie nach Absturz)
    assert [q.id for q in s.quarantaene] == [uuid.uuid5(p.id, "zu_alt")]
    assert s.offen.id == p.id and s.offen.zeilen == 1


# ----------------------------------------------------------------- Grenze

async def test_grenze_erst_ausduennen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    zs = [_z("sensor.m", i) for i in range(18_000)]               # 300 Minuten, sekündlich
    zs += [_z("sensor.k", i * 100, zaehler=True) for i in range(100)]
    zs.sort(key=lambda z: z.zeit)
    await s.warteschlange.ablegen(zs)
    assert s.warteschlange.groesse > 1024 * 1024
    s.opt["warteschlange_mb"] = 1
    await s._warteschlange_begrenzen()
    rest = s.warteschlange.pakete[0].zeilen
    assert sum(1 for z in rest if z.zaehler) == 100
    assert sum(1 for z in rest if z.entity_id == "sensor.m") == 300   # einer je Minute
    assert s.stats["verworfen_warteschlange"] == 18_000 - 300
    assert s.warteschlange.groesse <= 1024 * 1024
    # Datei auf der Platte entspricht dem gekürzten Stand
    await s.warteschlange.laden()
    assert len(s.warteschlange.pakete[0].zeilen) == 400


async def test_grenze_zaehler_nie_verworfen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    zs = [_z("sensor.k", i, zaehler=True) for i in range(18_000)]
    zs += [_z("sensor.m", i * 60 + 7) for i in range(500)]        # je Minute einer: nichts auszudünnen
    zs += [_z("sensor.m", i * 60 + 8, wert=None) for i in range(50)]   # Ausfälle
    zs.sort(key=lambda z: z.zeit)
    await s.warteschlange.ablegen(zs)
    assert s.warteschlange.groesse > 1024 * 1024
    s.opt["warteschlange_mb"] = 1
    await s._warteschlange_begrenzen()
    rest = s.warteschlange.pakete[0].zeilen
    assert sum(1 for z in rest if z.zaehler) == 18_000
    assert sum(1 for z in rest if z.ist_null) == 50
    assert sum(1 for z in rest if not z.wichtig) == 0
    assert "nichts davon verworfen" in s.stats["letzter_fehler"]


async def test_sensor_zeigt_warteschlange(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _ausfall_lang(hass, entry, db)
    s._melden()
    await hass.async_block_till_done()
    st = hass.states.get(WS)
    assert st.state == "3"
    assert st.attributes["auf_platte_zeilen"] == 3 and st.attributes["davon_zaehler"] == 1
    assert st.attributes["pakete"] == 1 and st.attributes["auf_platte_mb"] >= 0
