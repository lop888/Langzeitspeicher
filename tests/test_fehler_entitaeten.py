"""Fehler-Entitäten (0.1.24): Ausfälle eines Sensors als Codes unter <entity_id>#f1g.

Codes: 1 unknown, 2 unavailable, 3 sonstiger ungültiger Wert, 0 wieder gültig.
Geschrieben wird nur bei einem Wechsel. Der Sensor selbst bleibt sauber.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.logik import (
    FehlerVerfolger,
    fehler_code,
    fehler_entitaet,
    ist_fehler_entitaet,
)
from test_integration import FalscheDB, _einrichten as _einrichten_basis, _liefern

F = "sensor.a#f1g"


# ------------------------------------------------------------------ Logik ohne HA

def test_codes_und_namen() -> None:
    assert fehler_code("unknown") == 1
    assert fehler_code("unavailable") == 2
    assert fehler_code("") == 3 and fehler_code("None") == 3 and fehler_code("kaputt") == 3
    assert fehler_entitaet("sensor.x") == "sensor.x#f1g"
    assert ist_fehler_entitaet("sensor.x#f1g")
    assert not ist_fehler_entitaet("sensor.x_error") and not ist_fehler_entitaet("sensor.x")


def test_verfolger_schreibt_nur_wechsel() -> None:
    v = FehlerVerfolger()
    assert v.uebergang("s", 0) is None      # nichts bekannt, gültig: nichts schreiben
    assert v.code("s") is None              # ... und nichts merken (Startbestand entscheidet)
    assert v.uebergang("s", 2) == 2
    assert v.uebergang("s", 2) is None      # Wiederholung
    assert v.uebergang("s", 1) == 1         # unavailable -> unknown
    assert v.uebergang("s", 0) == 0         # wieder gültig
    assert v.uebergang("s", 0) is None


def test_verfolger_laden_ueberschreibt_nichts() -> None:
    v = FehlerVerfolger()
    v.laden("a", 2)
    assert v.code("a") == 2
    v.uebergang("b", 1)
    v.laden("b", 0)                          # DB älter als das, was schon passiert ist
    assert v.code("b") == 1


# ------------------------------------------------------------- in HA (Attrappe)

async def _einrichten(hass, db, **optionen):
    """Im Beta-Kanal ist die Option standardmäßig an, im Test-Build (lzs) aus."""
    optionen.setdefault("fehler_entitaeten", True)
    return await _einrichten_basis(hass, db, **optionen)


def _db(fehler: bool = True) -> FalscheDB:
    d = FalscheDB()
    d.mit_fehler = fehler
    return d


async def test_ausfall_wird_als_code_gespeichert(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    for w in ("1", "unavailable", "unknown", "5", "", "6"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    # Sensor bleibt sauber (Modus verwerfen), daneben die Codes
    assert db.werte("sensor.a") == [(1.0, None), (5.0, None), (6.0, None)]
    assert db.werte(F) == [(2.0, None), (1.0, None), (0.0, None), (3.0, None), (0.0, None)]
    # Zeitstempel = Zeitpunkt des Zustands
    nr = db.nr(F)
    assert all(r[0] <= dt_util.utcnow() for r in db.messung if r[1] == nr)
    # als Endwert registriert (nie gemittelt)
    assert db.register[F][1] == "letzter"
    assert entry.runtime_data.schreiber.stats["fehler_geschrieben"] == 5


async def test_ohne_ausfall_keine_fehler_entitaet(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    for w in ("1", "2", "3"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert F not in db.register


async def test_option_aus_schreibt_nichts(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, fehler_entitaeten=False)
    for w in ("1", "unavailable", "2"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert F not in db.register


async def test_ohne_schema_13_schreibt_nichts(hass: HomeAssistant) -> None:
    """Vor SQL 013 würden die Zeilen verdichtet: dann gar nicht erst schreiben."""
    db = _db(fehler=False)
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    for w in ("1", "unavailable", "2"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert F not in db.register
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


async def test_auch_neben_null_markierung(hass: HomeAssistant) -> None:
    """Unabhängig vom Lücken-Modus des Sensors."""
    db = _db()
    entry = await _einrichten(hass, db, ungueltig_modus="uebergang")
    for w in ("1", "unavailable", "2"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (None, None), (2.0, None)]
    assert db.werte(F) == [(2.0, None), (0.0, None)]


async def test_startsperre_zaehlt_nicht(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, startsperre=60)
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")  # in der Sperre
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    s._start_bis = dt_util.utcnow() - timedelta(seconds=1)  # Sperre vorbei
    hass.states.async_set("sensor.a", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(1.0, None)]


async def test_startbestand_schliesst_offenen_ausfall(hass: HomeAssistant) -> None:
    """In der DB offener Ausfall (HA war aus), Sensor jetzt gültig: 0 nachtragen."""
    jetzt = dt_util.utcnow()
    # Zustand älter als der Fehlereintrag (z. B. wiederhergestellt): Schließen mit "jetzt"
    hass.states.async_set("sensor.a", "5", timestamp=(jetzt - timedelta(hours=3)).timestamp())
    hass.states.async_set("sensor.b", "7")
    await hass.async_block_till_done()
    db = _db()
    db.register.update({"sensor.a": (1, "mittel", None), F: (2, "letzter", None),
                        "sensor.b": (3, "mittel", None), "sensor.b#f1g": (4, "letzter", None)})
    db.letzte = {
        "sensor.a": (jetzt - timedelta(hours=4), 5.0, None),
        F: (jetzt - timedelta(hours=1), 2.0, None),
        "sensor.b": (jetzt - timedelta(hours=2), 7.0, None),
        "sensor.b#f1g": (jetzt - timedelta(hours=1), 0.0, None),   # schon geschlossen
    }
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.werte(F) == [(0.0, None)]
    assert db.werte("sensor.b#f1g") == []
    zeit = next(r[0] for r in db.messung if r[1] == 2)
    assert zeit >= jetzt   # nie vor dem Fehlereintrag
    s = entry.runtime_data.schreiber
    assert s.stats["fehler_geschlossen_start"] == 1
    # danach ein neuer Ausfall: wird wieder erfasst
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(0.0, None), (2.0, None)]


async def test_startbestand_offener_ausfall_bleibt_wenn_noch_kaputt(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    db = _db()
    db.register.update({"sensor.a": (1, "mittel", None), F: (2, "letzter", None)})
    db.letzte = {F: (dt_util.utcnow() - timedelta(hours=1), 2.0, None)}
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.werte(F) == []
    # Rückkehr nach dem Start schließt ihn, zum Zeitpunkt der Rückkehr
    hass.states.async_set("sensor.a", "4")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(0.0, None)]
    zeit = next(r[0] for r in db.messung if r[1] == db.nr(F))
    assert zeit == hass.states.get("sensor.a").last_updated


async def test_startbestand_schliesst_mit_echter_rueckkehrzeit(hass: HomeAssistant) -> None:
    """Wurde der Sensor während der HA-Pause gültig, zählt dieser Zeitpunkt."""
    jetzt = dt_util.utcnow()
    hass.states.async_set("sensor.a", "5", timestamp=(jetzt - timedelta(minutes=30)).timestamp())
    await hass.async_block_till_done()
    db = _db()
    db.register.update({"sensor.a": (1, "mittel", None), F: (2, "letzter", None)})
    db.letzte = {"sensor.a": (jetzt - timedelta(hours=4), 5.0, None),
                 F: (jetzt - timedelta(hours=1), 2.0, None)}
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert [(r[0], r[2]) for r in db.messung if r[1] == 2] == [
        (hass.states.get("sensor.a").last_updated, 0.0)]


async def test_fehlerzeilen_bei_vollem_puffer_zuletzt_verworfen(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db, puffer_max=3)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")
    for i in range(5):
        hass.states.async_set("sensor.leistung", str(i))
    await hass.async_block_till_done()
    db.ausfall = False
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None)]


async def test_logbuch_und_index_ohne_fehler_entitaeten(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    gemeldet: list = []

    class Logbuch:
        def neu(self, liste):
            gemeldet.extend(liste)

        def art(self, *_a):
            pass

    s.logbuch = Logbuch()
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert F in db.register
    assert gemeldet == ["sensor.a"]
    index = s.index_entitaeten()
    assert "sensor.a" in index and F not in index
    assert list(index) == ["sensor.a"]


async def test_entitaet_entfernt_vergisst_stand(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    assert s.fehler.code("sensor.a") == 2
    hass.states.async_remove("sensor.a")
    await hass.async_block_till_done()
    assert s.fehler.code("sensor.a") is None


async def test_erklaeren_nennt_fehler_entitaet(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unknown")
    await hass.async_block_till_done()
    e = entry.runtime_data.schreiber.erklaeren("sensor.a")
    assert e["fehler_entitaet"] == F and e["fehler_code"] == 1
