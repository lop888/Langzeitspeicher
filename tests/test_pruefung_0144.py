"""0.1.44: Befunde der Prüfung vom 16.12.2026 (Claude).

1. Ausfall ab Neustart: Ein Sensor, der in der Startsperre ungültig wird und es bleibt,
   wurde nie als Ausfall erfasst (kein neues Event nach der Sperre).
3. Lebenszeichen trotz Zeilen im Puffer: Nach einem DB-Ausfall mit mindestens zwei Paketen
   endete die Lieferschleife nach dem letzten Paket, das Lebenszeichen meldete aber schon
   "bis jetzt ist alles da".
4. Datenfehler-Pfad: Scheiterte die Quarantäne-Sicherung (Platte), brach jeder Takt mit einer
   Ausnahme ab.
C. Kennzahlen der Warteschlange je Paket zwischengespeichert.
D. Takte stauen sich nicht hinter einem laufenden Lieferlauf.
E. "Eigene Entität" zwischengespeichert, beim Registry-Wechsel geleert.
(Punkt B – TRUNCATE – ist in test_db_pg.py gegen PostgreSQL geprüft.)
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.lzs.const import DATENFEHLER_VERSUCHE, LEBENSZEICHEN_S
from custom_components.lzs.warteschlange import Paket

from test_integration import FalscheDB, _einrichten as _einrichten_basis, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_lebenszeichen_0135 import _mit_lebenszeichen, _zurueck

F_A = "sensor.a#f1g"


async def _einrichten(hass, db, **optionen):
    db.mit_fehler = True
    optionen.setdefault("fehler_entitaeten", True)
    return await _einrichten_basis(hass, db, **optionen)


async def _sperre_vorbei(hass, sekunden: int = 61) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=sekunden))
    await hass.async_block_till_done()


# ------------------------------------------------------------- 1. Ausfall ab Neustart

async def test_bleibt_nach_der_startsperre_ungueltig_wird_ausfall(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, startsperre=60, fehler_ausnahmen=["sensor.c"])
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")   # in der Sperre: verworfen, bleibt so
    hass.states.async_set("sensor.b", "unavailable")
    hass.states.async_set("sensor.b", "5")              # in der Sperre wieder gültig: kein Ausfall
    hass.states.async_set("sensor.c", "unknown")        # ausgenommen: keine Fehler-Entität
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert F_A not in db.register                       # in der Sperre nichts
    await _sperre_vorbei(hass)
    await _liefern(hass, entry)
    assert db.werte(F_A) == [(2.0, None)]
    zeit = next(r[0] for r in db.messung if r[1] == db.nr(F_A))
    assert zeit == s._start_bis                         # Beginn = Ende der Sperre
    assert "sensor.b#f1g" not in db.register and "sensor.c#f1g" not in db.register
    assert s.stats["ausfall_nach_startsperre"] == 2     # a und c (c nur nicht als Fehler-Entität)
    # Rückkehr schließt den Ausfall wie gewohnt
    hass.states.async_set("sensor.a", "3")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F_A) == [(2.0, None), (0.0, None)]


async def test_ohne_startsperre_ausfall_seit_dem_start(hass: HomeAssistant, db: FalscheDB) -> None:
    """Sensor war schon vor dem Laden der Integration ausgefallen (HA-Start)."""
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    entry = await _einrichten(hass, db, startsperre=0)
    await _sperre_vorbei(hass, 1)
    await _liefern(hass, entry)
    assert db.werte(F_A) == [(2.0, None)]


async def test_modus_null_markiert_am_ende_der_sperre(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, startsperre=60, ungueltig_modus="null")
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    await _sperre_vorbei(hass)
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (None, None)]
    assert db.letzte["sensor.a"][3] is not None          # ausfall_seit gesetzt
    assert entry.runtime_data.schreiber.stats["null_markiert"] == 1


async def test_offener_ausfall_aus_der_db_nicht_doppelt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Startbestand kennt den offenen Ausfall aus der DB: am Ende der Sperre kein zweiter Eintrag."""
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    db.register.update({"sensor.a": (1, "mittel", None), F_A: (2, "letzter", None)})
    db.letzte = {F_A: (dt_util.utcnow() - timedelta(hours=1), 2.0, None)}
    entry = await _einrichten(hass, db, startsperre=0)
    await _sperre_vorbei(hass, 1)
    await _liefern(hass, entry)
    assert db.werte(F_A) == []


async def test_entladen_vor_dem_ende_der_sperre(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, startsperre=60)
    s = entry.runtime_data.schreiber
    assert s._sperre_ende is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert s._sperre_ende is None
    hass.states.async_set("sensor.a", "unavailable")
    await _sperre_vorbei(hass)                           # nichts läuft mehr, keine Ausnahme


# ------------------------------------------------- 3. Lebenszeichen erst bei leerem Puffer

async def test_kein_lebenszeichen_solange_alte_zeilen_im_puffer(hass: HomeAssistant, db: FalscheDB) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _liefern(hass, entry)
    assert len(lz) == 1
    # DB-Ausfall, zwei Pakete auf die Platte, danach weitere Werte im Puffer
    db.ausfall = True
    jetzt = dt_util.utcnow()
    for i, w in enumerate(("1", "2")):
        hass.states.async_set("sensor.a", w)
        await hass.async_block_till_done()
        await _liefern(hass, entry)
        await s._versiegeln(jetzt + timedelta(seconds=61 * (i + 1)))
    assert len(s.warteschlange.pakete) == 2
    hass.states.async_set("sensor.a", "3")
    await hass.async_block_till_done()
    assert s.puffer
    db.ausfall = False
    _zurueck(s, LEBENSZEICHEN_S + 1)
    await _liefern(hass, entry)
    # Pakete geliefert, der Puffer ist im nächsten Takt dran – solange kein Lebenszeichen
    assert not s.warteschlange.pakete
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]
    assert len(lz) == 1
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None), (3.0, None)]
    assert len(lz) == 2 and lz[1][1] >= max(r[0] for r in db.messung)


async def test_lebenszeichen_ignoriert_spaetere_zeilen(hass: HomeAssistant, db: FalscheDB) -> None:
    """Zeilen, die nach "jetzt" kamen (während der Lieferung), halten das Lebenszeichen nicht auf."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _liefern(hass, entry)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    _zurueck(s, LEBENSZEICHEN_S + 1)
    jetzt = s.puffer[0].zeit - timedelta(microseconds=1)
    s._lebend_bis = jetzt - timedelta(minutes=1)
    await s._lebenszeichen_senden(jetzt)
    assert len(lz) == 2
    # Gegenprobe: Zeile bis "jetzt" im Puffer -> kein Lebenszeichen
    _zurueck(s, LEBENSZEICHEN_S + 1)
    await s._lebenszeichen_senden(s.puffer[0].zeit)
    assert len(lz) == 2


# ---------------------------------------------- 4. Quarantäne-Sicherung im Datenfehler-Pfad

async def test_datenfehler_quarantaene_nicht_gesichert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    db.datenfehler = True
    speichern = s._store.async_save
    s._store.async_save = AsyncMock(side_effect=OSError("Platte voll"))
    for _ in range(DATENFEHLER_VERSUCHE + 1):
        await _liefern(hass, entry)                  # vorher: Ausnahme ab dem 3. Versuch
    # 0.1.63: Sie liegt in der Quarantäne (vorerst nur im Speicher) und hält nichts mehr auf
    assert s.offen is None and [q.zeilen for q in s.quarantaene] == [2] and s._sicherung_offen
    assert any("nicht auf die Platte gesichert" in f for f in s.fehler_log)
    s._store.async_save = speichern
    db.datenfehler = False                                    # der nächste gewöhnliche Wert kommt an, dabei wird nachgeholt
    hass.states.async_set("sensor.b", "5")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.datenfehler = True
    assert db.werte("sensor.b") == [(5.0, None)]
    assert not s._sicherung_offen and [q.zeilen for q in s.quarantaene] == [2]
    assert (await s._store.async_load())["lieferungen"][0]["datensaetze"]
    # Gegenprobe: behoben, Dienst liefert nach
    db.datenfehler = False
    erg = await s.quarantaene_wiederholen()
    assert erg["geliefert"] == 1 and not s.quarantaene
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


# --------------------------------------------------------- C. Kennzahlen der Warteschlange

async def test_paket_kennzahlen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.zaehler", "10", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.leistung", "5")
    hass.states.async_set("sensor.leistung", "6")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    jetzt = dt_util.utcnow()
    await s._versiegeln(jetzt)
    await s._versiegeln(jetzt + timedelta(seconds=61))
    ws = s.warteschlange
    p = ws.pakete[0]
    assert ws.aeltester == min(z.zeit for z in p.zeilen)
    assert ws.zaehler == 1
    weg = [z for z in p.zeilen if not z.wichtig]
    await ws.ersetzen(p, [z for z in p.zeilen if z.wichtig])   # Kennzahlen neu
    assert ws.aeltester == next(z.zeit for z in p.zeilen) and ws.zaehler == 1
    assert len(weg) == 2
    leer = Paket(zeilen=[])
    assert leer.aeltester is None and leer.zaehler == 0


# ------------------------------------------------------------------ D. Takte nicht stauen

async def test_takt_ueberspringt_bei_laufendem_lieferlauf(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    async with s._lock:
        await s._takt(dt_util.utcnow())
        assert s.puffer                              # nicht eingereiht, nichts geliefert
    await s._takt(dt_util.utcnow())
    assert not s.puffer and db.werte("sensor.a") == [(1.0, None)]


# ------------------------------------------------------------- E. eigene Entität im Cache

async def test_eigene_entitaet_zwischengespeichert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    eigene = next(e for e in hass.states.async_entity_ids("sensor") if s.eigene_entitaet(e))
    assert s._eigen[eigene] is True
    assert s.eigene_entitaet("sensor.fremd") is False and "sensor.fremd" in s._eigen
    s._fakten_geaendert([eigene])
    assert eigene not in s._eigen and "sensor.fremd" in s._eigen        # 0.1.64: nur, was sich geändert hat
    s._cache_leeren()
    assert not s._eigen
