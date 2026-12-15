"""0.1.35: Lebenszeichen im Lieferprotokoll.

Vorher lieferte die Integration nur bei Zustandsänderungen. werte() (SQL 014) wertete jede
Ruhezeit über 5 min im Lieferprotokoll als "keine_daten", obwohl der letzte Wert weiter galt.
Jetzt schreibt der Schreiber mindestens jede Minute eine Zeile ohne Datensätze
(von = Ende des vorigen Lebenszeichens), aber nur, wenn er nachweislich alles erfasst hat.
Die SQL-Seite ist in sim014/ bzw. tests/test_014_pg.py geprüft.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import LEBENSZEICHEN_S

from test_integration import FalscheDB, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)


def _mit_lebenszeichen(db: FalscheDB) -> list[tuple]:
    db.lz = []

    async def lebenszeichen(von, bis):
        db._pruefen()
        db.lz.append((von, bis))

    db.lebenszeichen = lebenszeichen
    return db.lz


def _zurueck(s, sekunden: float) -> None:
    """Uhr des letzten Lebenszeichens zurückdrehen (statt zu warten)."""
    s._lebenszeichen_zuletzt -= timedelta(seconds=sekunden)


async def test_ruhezeit_ergibt_lueckenlose_kette(hass: HomeAssistant, db: FalscheDB) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    assert s._lebend_bis is not None          # HA gestartet, keine Startsperre
    await _liefern(hass, entry)
    assert len(lz) == 1 and lz[0][0] < lz[0][1]
    await _liefern(hass, entry)               # innerhalb von 60 s: keins
    assert len(lz) == 1
    for _ in range(3):
        _zurueck(s, LEBENSZEICHEN_S + 1)
        await _liefern(hass, entry)
    assert len(lz) == 4
    # Kette ohne Lücke: von = bis des vorigen
    assert all(lz[i][0] == lz[i - 1][1] for i in range(1, len(lz)))
    assert db.messung == []                   # Lebenszeichen sind keine Messwerte


async def test_db_ausfall_wird_nach_rueckkehr_abgedeckt(hass: HomeAssistant, db: FalscheDB) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _liefern(hass, entry)
    ende_vorher = lz[-1][1]
    fehler_vorher = s.stats["schreibfehler"]
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    _zurueck(s, LEBENSZEICHEN_S + 1)
    await _liefern(hass, entry)               # Lieferung scheitert -> kein Lebenszeichen
    assert len(lz) == 1 and s._fehler_in_folge > 0
    db.ausfall = False
    await _liefern(hass, entry)               # erst Daten, dann ein Lebenszeichen über den Ausfall
    assert db.werte("sensor.a") == [(1.0, None)]
    assert len(lz) == 2 and lz[1][0] == ende_vorher
    assert s.stats["schreibfehler"] == fehler_vorher + 1   # nur die gescheiterte Lieferung


async def test_lebenszeichen_fehler_ist_kein_lieferfehler(hass: HomeAssistant, db: FalscheDB) -> None:
    _mit_lebenszeichen(db)

    async def kaputt(von, bis):
        raise ConnectionError("weg")

    db.lebenszeichen = kaputt
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    vorher = (s.stats["schreibfehler"], s._fehler_in_folge)
    await _liefern(hass, entry)
    assert (s.stats["schreibfehler"], s._fehler_in_folge) == vorher
    assert s._lebenszeichen_zuletzt is None   # beim nächsten Takt neuer Versuch


async def test_startsperre_kein_lebenszeichen(hass: HomeAssistant, db: FalscheDB) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, startsperre=300)
    s = entry.runtime_data.schreiber
    await _liefern(hass, entry)
    assert lz == []                           # in der Startsperre wird nichts erfasst
    s._lebend_bis = dt_util.utcnow() - timedelta(seconds=1)   # Sperre vorbei
    await _liefern(hass, entry)
    assert len(lz) == 1


async def test_ausstehende_nachlieferung_blockiert(hass: HomeAssistant, db: FalscheDB) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    jetzt = dt_util.utcnow()
    await s._lebenszeichen_senden(jetzt)
    assert len(lz) == 1                       # das erste kam schon beim Start
    s.offen = object()                        # offene Lieferung: "bis hier alles da" stimmt nicht
    await s._lebenszeichen_senden(jetzt + timedelta(minutes=5))
    s.offen = None
    s.nachliefern.append(object())            # Nachlieferung aus der Vergangenheit steht aus
    await s._lebenszeichen_senden(jetzt + timedelta(minutes=10))
    s.nachliefern.clear()
    assert len(lz) == 1
    await s._lebenszeichen_senden(jetzt + timedelta(minutes=15))
    assert len(lz) == 2 and lz[1] == (lz[0][1], jetzt + timedelta(minutes=15))   # deckt die Wartezeit ab


async def test_beenden_schliesst_kette_ab(hass: HomeAssistant, db: FalscheDB) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _liefern(hass, entry)
    assert len(lz) == 1
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(lz) == 2 and lz[1][0] == lz[0][1]   # trotz < 60 s: Ende bis zum Stopp abgedeckt
