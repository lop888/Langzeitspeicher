"""Prüfung 17.12.2026 (Stand 0.1.46) -> 0.1.47: offene Ausfälle bleiben nie hängen.

Regel aus schreiber._fehler_melden: "Eine 0 (wieder gültig) geht immer durch: ein offener Ausfall
wird nie festgehalten." Drei Wege verletzten sie – die Fehler-Entität blieb dann mit ihrem Code
stehen, und ausfaelle()/Rangliste/Board zeigten einen Ausfall, der endlos weiterläuft:

1. Entität entfernt oder umbenannt, während sie ausgefallen war
2. Entität wird nicht (mehr) geschrieben (Ausschluss, "Nie senden", Sperr-Profil im Zeitfenster) und
   meldet sich in dieser Zeit wieder gültig
3. Entität wird über die Optionen ausgeschlossen, während sie ausgefallen ist
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.lzs.const import DEFAULT_OPTIONS
from test_fehler_entitaeten import F, _db, _einrichten
from test_integration import _liefern


async def _ausgefallen(hass, **optionen):
    db = _db()
    entry = await _einrichten(hass, db, **optionen)
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    assert entry.runtime_data.schreiber.fehler.code("sensor.a") == 2
    return db, entry


async def test_entfernt_schliesst_offenen_ausfall(hass: HomeAssistant) -> None:
    db, entry = await _ausgefallen(hass)
    hass.states.async_remove("sensor.a")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]      # vorher: nur die 2 – Ausfall läuft endlos
    # wieder da und gültig: nichts Doppeltes
    hass.states.async_set("sensor.a", "5")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]


async def test_entfernt_und_ungueltig_zurueck_ist_neuer_ausfall(hass: HomeAssistant) -> None:
    db, entry = await _ausgefallen(hass)
    hass.states.async_remove("sensor.a")
    hass.states.async_set("sensor.a", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None), (1.0, None)]


async def test_entfernt_ohne_offenen_ausfall_schreibt_nichts(hass: HomeAssistant) -> None:
    db = _db()
    entry = await _einrichten(hass, db)
    for w in ("1", "unavailable", "2"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    hass.states.async_remove("sensor.a")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]      # nur das normale Ende, keine zweite 0


async def test_umbenannt_schliesst_ausfall_unter_altem_namen(hass: HomeAssistant) -> None:
    db = _db()
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", "u1", suggested_object_id="alt")
    entry = await _einrichten(hass, db)
    for w in ("1", "unavailable"):
        hass.states.async_set(e.entity_id, w)
    await hass.async_block_till_done()
    reg.async_update_entity(e.entity_id, new_entity_id="sensor.neu")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.alt#f1g") == [(2.0, None), (0.0, None)]


async def test_gueltig_waehrend_nicht_geschrieben_schliesst(hass: HomeAssistant) -> None:
    """Ausgeschlossen (hier: Nie senden), dann wieder gültig: die 0 geht durch, der Wert nicht."""
    db, entry = await _ausgefallen(hass)
    s = entry.runtime_data.schreiber
    s.optionen_setzen({**DEFAULT_OPTIONS, **entry.options, "nie_senden": ["sensor.a"]})   # ohne Optionen-Weg (Fall 3)
    assert s.fehler.code("sensor.a") == 2
    hass.states.async_set("sensor.a", "7")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]      # vorher: nur die 2
    assert db.werte("sensor.a") == [(1.0, None)]          # der Wert selbst bleibt gesperrt


async def test_ungueltig_waehrend_nicht_geschrieben_schreibt_nichts(hass: HomeAssistant) -> None:
    db, entry = await _ausgefallen(hass)
    s = entry.runtime_data.schreiber
    s.optionen_setzen({**DEFAULT_OPTIONS, **entry.options, "nie_senden": ["sensor.a"]})
    hass.states.async_set("sensor.a", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None)]                   # kein neuer Code, keine 0: weiter ausgefallen


async def test_ausschliessen_schliesst_offenen_ausfall(hass: HomeAssistant) -> None:
    """Über die Optionen ausgeschlossen, während der Sensor ausgefallen ist (wie 0.1.27 bei Ausnahmen)."""
    db, entry = await _ausgefallen(hass)
    s = entry.runtime_data.schreiber
    hass.config_entries.async_update_entry(entry, options={**DEFAULT_OPTIONS, **entry.options,
                                                           "exc_entities": ["sensor.a"]})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]      # vorher: nur die 2, auch nach einem Neustart
    assert s.fehler.code("sensor.a") is None


async def test_andere_option_schliesst_nichts(hass: HomeAssistant) -> None:
    db, entry = await _ausgefallen(hass)
    hass.config_entries.async_update_entry(entry, options={**DEFAULT_OPTIONS, **entry.options,
                                                           "exc_entities": ["sensor.anderer"]})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None)]
    assert entry.runtime_data.schreiber.fehler.code("sensor.a") == 2


# ------------------------------------------------------------------ Sperr-Profil für Werte im Zeitfenster

from test_profile_0129 import FENSTER_JETZT, P, _optionen  # noqa: E402


async def test_wertesperre_im_fenster_ausfall_endet_mit_der_rueckkehr(hass: HomeAssistant) -> None:
    """Ausfall vor dem Fenster, Rückkehr im Fenster: die 0 kommt zur Rückkehr, nicht erst mit dem
    nächsten Wert nach dem Fenster."""
    db, entry = await _ausgefallen(hass)
    s = entry.runtime_data.schreiber
    await _optionen(hass, entry, profile=[P(id="nacht", name="Nacht", was="entitaet", wann=FENSTER_JETZT(),
                                             ziele=["sensor.a"])])
    assert s.fehler.code("sensor.a") == 2          # nur gerade gesperrt: der Ausfall bleibt offen
    hass.states.async_set("sensor.a", "9")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]
    assert db.werte("sensor.a") == [(1.0, None)]   # der Wert bleibt bis zum Fensterende gesperrt
    assert db.messung[-1][0] == hass.states.get("sensor.a").last_updated   # Zeitpunkt der Rückkehr


async def test_dauerhafte_wertesperre_schliesst_ausfall(hass: HomeAssistant) -> None:
    db, entry = await _ausgefallen(hass)
    await _optionen(hass, entry, profile=[P(id="aus", name="Aus", was="entitaet", ziele=["sensor.a"])])
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None), (0.0, None)]


async def test_ausfall_in_der_mindestdauer_endet_in_der_pause(hass: HomeAssistant) -> None:
    """Ungültig (Mindestdauer läuft), dann ausgeschlossen und wieder gültig: nichts wird geschrieben.
    Vorher schrieb der Takt den Ausfall nach Ablauf der Mindestdauer – und niemand schloss ihn."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(id="kurz", name="Kurz", mindestdauer=10, ziele=["sensor.a"])])
    s = entry.runtime_data.schreiber
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    assert "sensor.a" in s._fehler_wartet
    s.optionen_setzen({**DEFAULT_OPTIONS, **entry.options, "nie_senden": ["sensor.a"]})
    hass.states.async_set("sensor.a", "3")
    await hass.async_block_till_done()
    assert "sensor.a" not in s._fehler_wartet
    s._fehler_faellig(alle=True)
    await _liefern(hass, entry)
    assert F not in db.register or db.werte(F) == []


# ------------------------------------------------------------------ Import

from datetime import UTC, datetime, timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from custom_components.lzs.einlesen import Einleser  # noqa: E402
from custom_components.lzs.einlesen_logik import Punkt, Strom, verarbeiten  # noqa: E402
from custom_components.lzs.logik import fehler_code, wert_aufteilen  # noqa: E402

J = datetime(2026, 12, 16, 22, 0, tzinfo=UTC)
UNG = frozenset({"unknown", "unavailable", "", "None"})


def t(minuten: float) -> datetime:
    return J + timedelta(minutes=minuten)


def _v(punkte, strom=None, **kw):
    opt = dict(ungueltig=UNG, modus="verwerfen", wert_aufteilen=lambda s: wert_aufteilen("sensor", s, frozenset()),
               nur_attribute_ignorieren=True, attribute=None, werte_erlaubt=lambda z: True, fehler=None,
               fehler_code=fehler_code)
    opt.update(kw)
    return verarbeiten(punkte, strom or Strom(), **opt)


def test_import_ausfall_endet_in_der_wertesperre() -> None:
    """Wie im Betrieb: Ausfall vor der Sperre, Rückkehr in der Sperre -> die 0 zur Rückkehr."""
    p = [Punkt(t(0), "1"), Punkt(t(5), "unavailable"), Punkt(t(30), "2"), Punkt(t(90), "3")]
    a = _v(p, werte_erlaubt=lambda z: not (t(20) <= z < t(60)), fehler=lambda z: (None, 0))
    assert a.fehler == [(t(5), 2), (t(30), 0)]        # vorher: (t(90), 0) – eine Stunde zu lang
    assert [(w[0], w[1]) for w in a.werte] == [(t(0), 1.0), (t(60), 2.0), (t(90), 3.0)]


def test_import_sperre_wird_je_minute_nur_einmal_geprueft() -> None:
    """Ende einer Sperre suchen: je Minute eine Prüfung, nicht je Zustand wieder von vorn."""
    aufrufe = []

    def erlaubt(z):
        aufrufe.append(z)
        return z < t(1) or z >= t(600)            # zehn Stunden gesperrt

    punkte = [Punkt(t(0), "0")] + [Punkt(t(1) + timedelta(seconds=10 * i + 5), str(i % 7 + 1)) for i in range(3600)]
    strom = Strom()
    a = _v(punkte[:1800], strom, werte_erlaubt=erlaubt, bis=t(301))     # zwei Import-Fenster
    b = _v(punkte[1800:], strom, werte_erlaubt=erlaubt, bis=t(660))
    # Ergebnis wie bisher: Wert vor der Sperre, Nachholen genau zum Ende, sonst nichts
    assert [(w[0], w[1]) for w in a.werte] == [(t(0), 0.0)] and a.gesperrt == 1799
    assert [w[0] for w in b.werte][0] == t(600) and b.nachgeholt == 1
    # 3600 Zustände + 600 Minuten; vorher über eine Million Prüfungen
    assert len(aufrufe) < 3601 + 600 + 600, len(aufrufe)


async def test_import_stand_sichert_die_summen_nicht_den_laufenden_versuch(hass: HomeAssistant) -> None:
    s = SimpleNamespace(db=SimpleNamespace(verbunden=True), offline=False, schema_sperre=None,
                        _gestartet=True, _startbestand_offen=False)
    ein = Einleser(hass, s, "e1")
    ein.plan = {"id": "p1", "zaehler": {"roh_zeilen": 100, "fenster": 7}, "stand": {"zone": 0}}
    gesehen = {}

    async def arbeit(_strom):
        ein.plan["zaehler"]["roh_zeilen"] += 5
        gesehen.update(ein._schnappschuss()["zaehler"])   # so schreibt die verzögerte Sicherung mitten im Versuch

    await ein._mit_wiederholung(arbeit, {}, J)
    assert gesehen == {"roh_zeilen": 100, "fenster": 7}    # vorher: {"roh_zeilen": 5, "fenster": 0}
    assert ein.plan["zaehler"] == {"roh_zeilen": 105, "fenster": 7}
    assert ein._schnappschuss()["zaehler"] == {"roh_zeilen": 105, "fenster": 7}


async def test_ausschliessen_verwirft_ausfall_in_der_mindestdauer(hass: HomeAssistant) -> None:
    """Ungültig (Mindestdauer läuft), dann über die Regeln ausgeschlossen: Der Takt schreibt den Ausfall
    nicht mehr nach – für einen Sensor, der nicht gespeichert wird, schlösse ihn niemand."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(id="kurz", name="Kurz", mindestdauer=10, ziele=["sensor.a"])])
    s = entry.runtime_data.schreiber
    for w in ("1", "unavailable"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    assert "sensor.a" in s._fehler_wartet
    await _optionen(hass, entry, exc_entities=["sensor.a"])
    assert "sensor.a" not in s._fehler_wartet
    s._fehler_faellig(alle=True)
    await _liefern(hass, entry)
    assert F not in db.register or db.werte(F) == []
