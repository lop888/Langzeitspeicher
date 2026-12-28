"""0.1.65: Ein Takt als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation): Was läuft wann – und was wartet worauf?"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import asyncpg
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import AUFRAEUMEN_S, LEBENSZEICHEN_S, LUECKE_ABSTAND_S, NACHSENDEN_MAX_LIEFERUNGEN, OPT_INTERVAL
from custom_components.lzs.db import Lieferung
from custom_components.lzs.schreiber_zeile import Zeile

from test_integration import _einrichten
from test_integration import db  # noqa: F401  (Fixture)

SEK = timedelta(seconds=1)
T0 = datetime(2026, 12, 25, 3, 0, tzinfo=dt_util.UTC)


async def _s(hass, db, **optionen):
    entry = await _einrichten(hass, db, **optionen)
    return entry.runtime_data.schreiber


def _zeile(vor: float = 1) -> Zeile:
    return Zeile(dt_util.utcnow() - vor * SEK, "sensor.a", 1.0, None, None, None, "mittel", None)


def _lief(vor: float = 60) -> Lieferung:
    return Lieferung([(dt_util.utcnow() - vor * SEK, 1, 1.0, None, None)])


# ------------------------------------------------------------------ Takt und Uhr

async def test_takt(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    with patch.object(s, "leeren") as leeren, patch.object(s, "_uhr_pruefen") as uhr, patch.object(s, "_fehler_faellig") as faellig:
        async with s._lock:
            await s._takt(None)
        assert (leeren.await_count, uhr.call_count, faellig.call_count) == (0, 1, 1), "es läuft noch einer"
        await s._takt(None)
        assert (leeren.await_count, uhr.call_count, faellig.call_count) == (1, 2, 2)


@pytest.mark.parametrize(("sprung", "optionen", "aendern", "steht_still"), [
    (5, {}, {}, False), (LUECKE_ABSTAND_S + 5, {}, {}, False), (LUECKE_ABSTAND_S + 6, {}, {}, True),
    (LUECKE_ABSTAND_S + 40, {OPT_INTERVAL: 60}, {}, False), (LUECKE_ABSTAND_S + 61, {OPT_INTERVAL: 60}, {}, True),
    (7200, {}, {"_lebend_bis": None}, False), (7200, {}, {"_lebend_bis": "spaeter"}, False),
])
async def test_uhr_springt_vor(hass: HomeAssistant, db, freezer, sprung, optionen, aendern, steht_still) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_INTERVAL: 5, **optionen})
    s._uhr_pruefen()
    vor = dt_util.utcnow()
    s._lebend_bis = vor
    for k, v in aendern.items():
        setattr(s, k, vor + timedelta(days=1) if v == "spaeter" else v)
    freezer.tick(sprung)
    s._uhr_pruefen()
    assert s._stillstand == ([(vor, dt_util.utcnow())] if steht_still else [])
    s._uhr_pruefen()
    assert len(s._stillstand) == steht_still, "nur einmal"


@pytest.mark.parametrize(("fall", "optionen", "davor", "danach", "still"), [
    # davor: Werte in Sekunden nach dem letzten Takt vor dem Stillstand, danach: in Sekunden vor dem ersten danach
    ("keine Werte: von Takt zu Takt", {}, [], [], (0, 0)),
    ("ein Wert genau beim Takt", {}, [0], [], (0.001, 0)),
    ("der letzte zählt", {}, [1, 4.5, 3], [], (4.501, 0)),
    ("der Takt kam zu spät", {}, [9.9], [], (9.901, 0)),
    ("viel später: das ist kein Wert von vor dem Stillstand", {}, [10], [], (0, 0)),
    ("Takt jede Minute", {OPT_INTERVAL: 60}, [64.9], [], (64.901, 0)),
    ("Takt jede Minute, viel später", {OPT_INTERVAL: 60}, [65], [], (0, 0)),
    ("älter als der Takt davor", {}, [-3], [], (0, 0)),
    ("gleich nach dem Aufwachen", {}, [], [2, 4], (0, 4)),
    ("nach dem Aufwachen, Takt jede Minute", {OPT_INTERVAL: 60}, [], [64.9], (0, 64.9)),
    ("mittendrin: ein Zeitstempel, der nicht stimmen kann", {}, [], [10], (0, 0)),
    ("davor und danach", {}, [3], [1.5], (3.001, 1.5)),
])
async def test_stillstand_beginnt_und_endet_mit_einem_wert(hass: HomeAssistant, db, freezer, fall, optionen, davor, danach, still) -> None:  # noqa: F811
    """0.1.65: Vorher von Takt zu Takt. Was sich in den Sekunden vor dem Einfrieren gemeldet hatte, lag dann hinter dem Beginn der Lücke."""
    s = await _s(hass, db, **{OPT_INTERVAL: 5, **optionen})
    s._uhr_pruefen()
    vor = s._lebend_bis = dt_util.utcnow()
    freezer.tick(7200)
    jetzt = dt_util.utcnow()
    z = lambda t: Zeile(t, "sensor.a", 1.0, None, None, None, "mittel", None)  # noqa: E731
    s.puffer = [*(z(vor + x * SEK) for x in davor), *(z(jetzt - x * SEK) for x in danach)]
    s._uhr_pruefen()
    assert s._stillstand == [(vor + still[0] * SEK, jetzt - still[1] * SEK)], fall
    s.puffer, s._stillstand = [], []


@pytest.mark.parametrize(("fall", "stand", "ab"), [
    ("der Takt lieferte ihn noch mit", {"_geliefert_bis": 3}, 3.001),
    ("die letzte Lieferung war älter", {"_geliefert_bis": -20}, 0),
    ("sie war eine Nachlieferung von viel später", {"_geliefert_bis": 40}, 0),
    ("er wurde gerade geliefert", {"offen": 2}, 2.001),
    ("die offene Lieferung hat keine Zeilen", {"offen": None}, 0),
    ("er wurde gerade vorbereitet", {"_in_arbeit": 4}, 4.001),
    ("der späteste zählt", {"_geliefert_bis": 1, "offen": 3, "_in_arbeit": 2, "puffer": 2.5}, 3.001),
])
async def test_stillstand_nach_einem_wert_der_schon_unterwegs_war(hass: HomeAssistant, db, freezer, fall, stand, ab) -> None:  # noqa: F811
    """0.1.65: Was während einer Lieferung geschieht, nimmt derselbe Takt oft noch mit. Dann steht es nicht mehr im Puffer."""
    s = await _s(hass, db, **{OPT_INTERVAL: 5})
    s._uhr_pruefen()
    vor = s._lebend_bis = dt_util.utcnow()
    freezer.tick(7200)
    z = lambda x: Zeile(vor + x * SEK, "sensor.a", 1.0, None, None, None, "mittel", None)  # noqa: E731
    for name, x in stand.items():
        match name:
            case "offen": s.offen = Lieferung([(vor + x * SEK, 1, 1.0, None, None)] if x is not None else [])
            case "_geliefert_bis": s._geliefert_bis = vor + x * SEK
            case _: setattr(s, name, [z(x)])
    s._uhr_pruefen()
    assert s._stillstand == [(vor + ab * SEK, dt_util.utcnow())], fall
    s.puffer, s._in_arbeit, s.offen, s._stillstand = [], [], None, []


async def test_geliefert_bis(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    db.register["sensor.a"] = s._register["sensor.a"] = (1, "mittel", None)
    s.offen = lief = Lieferung([(dt_util.utcnow() - x * SEK, 1, float(x), None, None) for x in (30, 10, 20)])
    assert await s._senden() and s._geliefert_bis == lief.bis == max(r[0] for r in lief.datensaetze)


@pytest.mark.parametrize(("sprung", "wandert"), [(-3, False), (-5, False), (-6, True), (-7200, True)])
async def test_uhr_springt_zurueck(hass: HomeAssistant, db, freezer, sprung: int, wandert: bool) -> None:  # noqa: F811
    """Alle Termine wandern mit, auch die Mindestdauer wartender Ausfälle. Was es nicht gibt, bleibt leer."""
    from custom_components.lzs.schreiber_lieferung import _TERMINE

    s = await _s(hass, db)
    s._uhr_pruefen()
    bald = dt_util.utcnow() + 600 * SEK
    for name in _TERMINE:
        assert hasattr(s, name), name
        setattr(s, name, bald)
    s._naechster_versuch = None
    s._fehler_wartet["sensor.x"] = [1, dt_util.utcnow(), bald, None]
    freezer.tick(sprung)
    s._uhr_pruefen()
    soll = bald + sprung * SEK if wandert else bald
    assert {getattr(s, n) for n in _TERMINE if n != "_naechster_versuch"} == {soll} and s._naechster_versuch is None
    assert s._fehler_wartet["sensor.x"][2] == soll and s._stillstand == []
    s._fehler_wartet.clear()


# ------------------------------------------------------------------ leeren

@pytest.mark.parametrize(("fall", "stand", "laeuft"), [
    ("alles gut", {}, {"_lieferlauf"}),
    ("wartet noch", {"_naechster_versuch": 30, "_fehler_in_folge": 1}, {"_versiegeln"}),
    ("Wartezeit vorbei", {"_naechster_versuch": 0, "_fehler_in_folge": 1}, {"_lieferlauf", "_versiegeln"}),
    ("ohne db-server gestartet", {"offline": True, "_fehler_in_folge": 1}, {"_verbinden_nachholen", "_versiegeln"}),
    ("ohne db-server gestartet, wartet noch", {"offline": True, "_naechster_versuch": 30, "_fehler_in_folge": 1}, {"_versiegeln"}),
    ("ohne db-server gestartet, Wartezeit vorbei", {"offline": True, "_naechster_versuch": 0, "_fehler_in_folge": 1}, {"_verbinden_nachholen", "_versiegeln"}),
    ("ohne db-server gestartet, HA endet", {"offline": True, "_beendet": True, "_fehler_in_folge": 1}, set()),
    ("Schema passt nicht", {"schema_sperre": "zu alt"}, {"_versiegeln"}),
    ("Schema passt nicht, HA endet", {"schema_sperre": "zu alt", "_beendet": True}, set()),
    ("Sicherung steht aus", {"_sicherung_offen": True}, {"_lieferlauf", "_sichern"}),
    ("Sicherung steht aus, Platte gerade erst voll", {"_sicherung_offen": True, "darf_wieder": False}, {"_lieferlauf"}),
    ("Sicherung steht aus, HA endet", {"_sicherung_offen": True, "_beendet": True}, {"_lieferlauf"}),
    ("Sicherung steht aus, db-server weg", {"_sicherung_offen": True, "_fehler_in_folge": 2, "_naechster_versuch": 30}, {"_versiegeln"}),
    ("Dateien übrig", {"zu_loeschen": ["x"]}, {"_lieferlauf", "aufraeumen"}),
    ("Dateien übrig, eben erst versucht", {"zu_loeschen": ["x"], "_aufgeraeumt": -AUFRAEUMEN_S + 1}, {"_lieferlauf"}),
    ("Dateien übrig, wieder so weit", {"zu_loeschen": ["x"], "_aufgeraeumt": -AUFRAEUMEN_S}, {"_lieferlauf", "aufraeumen"}),
    ("Dateien übrig, Inhalt sonst nirgends", {"zu_loeschen": ["x"], "_nur_in_datei": {"x"}}, {"_lieferlauf"}),
    ("Dateien übrig, HA endet", {"zu_loeschen": ["x"], "_beendet": True}, {"_lieferlauf"}),
])
async def test_leeren(hass: HomeAssistant, db, freezer, fall: str, stand: dict, laeuft: set) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    s._zuletzt_gemeldet = jetzt
    with ExitStack() as stapel:
        rufe = {n: stapel.enter_context(patch.object(s, n, AsyncMock())) for n in ("_lieferlauf", "_versiegeln", "_verbinden_nachholen", "_sichern")}
        rufe["aufraeumen"] = stapel.enter_context(patch.object(s.warteschlange, "aufraeumen", AsyncMock()))
        if "darf_wieder" in stand:
            stapel.enter_context(patch.object(type(s._store), "darf_wieder", property(lambda _s: False)))
        for k, v in stand.items():
            if k == "zu_loeschen":
                s.warteschlange.zu_loeschen = v
            elif k != "darf_wieder":
                setattr(s, k, jetzt + v * SEK if k in ("_naechster_versuch", "_aufgeraeumt") else v)
        await s.leeren()
        assert {n for n, r in rufe.items() if r.await_count} == laeuft, fall
    s.offline = s._beendet = s._sicherung_offen = False
    s.schema_sperre, s._fehler_in_folge, s._naechster_versuch, s.warteschlange.zu_loeschen, s._nur_in_datei = None, 0, None, [], set()


async def test_leeren_meldet_hoechstens_jede_minute(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._zuletzt_gemeldet = None
    with patch.object(s, "_lieferlauf", AsyncMock()), patch.object(s, "_melden", side_effect=lambda: setattr(s, "_zuletzt_gemeldet", dt_util.utcnow())) as melden:
        for sekunden, soll in ((0, 1), (59, 1), (1, 2), (10, 2)):
            freezer.tick(sekunden)
            await s.leeren()
            assert melden.call_count == soll


async def test_leeren_unerwarteter_fehler(hass: HomeAssistant, db, caplog) -> None:  # noqa: F811
    """Mit Wartezeit, sichtbar im Sensor, der lange Fehlertext nur beim ersten Mal."""
    s = await _s(hass, db)
    with patch.object(s, "_lieferlauf", AsyncMock(side_effect=RuntimeError("kaputt"))):
        for i in (1, 2):
            s._naechster_versuch = None
            await s.leeren()
            assert s._fehler_in_folge == i and s._naechster_versuch > dt_util.utcnow()
            assert caplog.text.count("Traceback") == 1
    assert "Unerwarteter Fehler beim Liefern (RuntimeError: kaputt)" in s.stats["letzter_fehler"]
    s._fehler_in_folge, s._naechster_versuch = 0, None


# ------------------------------------------------------------------ Was nach dem Liefern noch läuft

NACHHER = ("_angefangene_teilen", "_art_uebernehmen", "_art_hoch_senden", "_ausnahmen_abgleichen", "_notfall_abgleichen", "_startbestand_versuchen",
           "_fruehere_zeiten_melden", "_lebenszeichen_senden")
IMMER = {"_fruehere_zeiten_melden", "_lebenszeichen_senden"}
RUHE = {"_art_offen": False, "_ausnahmen_offen": False, "_notfall_offen": False, "_startbestand_offen": False}
ALLES = {"_art_offen": True, "_ausnahmen_offen": True, "_notfall_offen": True, "_startbestand_offen": True, "_art_hoch": {"sensor.a"}}


@pytest.mark.parametrize(("fall", "stand", "laeuft"), [
    ("nichts zu tun", RUHE, {"_angefangene_teilen"}),
    ("alles offen", ALLES, set(NACHHER) - IMMER),
    ("db-server weg", {**ALLES, "_fehler_in_folge": 1}, set()),
    ("Wartezeiten laufen", {**ALLES, "_art_naechster": 30, "_ausnahmen_naechster": 30, "_notfall_naechster": 30},
     {"_angefangene_teilen", "_art_hoch_senden", "_startbestand_versuchen"}),
    ("Wartezeiten eben vorbei", {**ALLES, "_art_naechster": 0, "_ausnahmen_naechster": 0, "_notfall_naechster": 0}, set(NACHHER) - IMMER),
    ("zeichnet nicht auf", {**ALLES, "passiv": True}, set(NACHHER) - IMMER - {"_angefangene_teilen", "_art_hoch_senden"}),
    ("Ausfälle aus", {**ALLES, "fehler_aktiv": False}, set(NACHHER) - IMMER - {"_ausnahmen_abgleichen"}),
    ("HA startet noch", {**ALLES, "_gestartet": False}, set(NACHHER) - IMMER - {"_startbestand_versuchen"}),
    ("Nachlieferung bleibt übrig", {**ALLES, "nachliefern": True}, set(NACHHER) - IMMER - {"_startbestand_versuchen", "_angefangene_teilen"}),
    ("Paket bleibt übrig", {**ALLES, "pakete": True}, set(NACHHER) - IMMER - {"_startbestand_versuchen", "_angefangene_teilen"}),
    ("Lieferung bleibt offen", {**RUHE, "offen": True}, set()),
    ("Sicherung steht aus", {**RUHE, "_sicherung_offen": True}, set()),
    ("Datei noch da", {**RUHE, "zu_loeschen": ["x"]}, set()),
])
async def test_was_nach_dem_liefern_laeuft(hass: HomeAssistant, db, fall: str, stand: dict, laeuft: set) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    with ExitStack() as stapel:
        rufe = {n: stapel.enter_context(patch.object(s, n, AsyncMock())) for n in NACHHER}
        for n in ("passiv", "fehler_aktiv"):
            stapel.enter_context(patch.object(type(s), n, property(lambda _s, w=stand.get(n, n == "fehler_aktiv"): w)))
        senden = stapel.enter_context(patch.object(s, "_senden", AsyncMock(return_value=False)))       # sonst wäre danach nichts mehr übrig
        stapel.enter_context(patch.object(s, "_paket_bilden", AsyncMock(return_value=False)))
        s._gestartet, s._art_hoch = True, set()
        for k, v in stand.items():
            match k:
                case "nachliefern": s.nachliefern = [_lief()]
                case "offen": s.offen = _lief()
                case "pakete": stapel.enter_context(patch.object(s.warteschlange, "pakete", [MagicMock()]))
                case "zu_loeschen": s.warteschlange.zu_loeschen = v
                case "passiv" | "fehler_aktiv": pass
                case "_art_hoch": s._art_hoch = set(v)
                case _: setattr(s, k, jetzt + v * SEK if k.endswith("_naechster") else v)
        await s._lieferlauf(jetzt, False)
        assert {n for n, r in rufe.items() if r.await_count} == laeuft | IMMER, fall
        assert senden.await_count == (1 if {"nachliefern", "offen"} & stand.keys() else 0)
    s.offen, s.nachliefern, s._sicherung_offen, s.warteschlange.zu_loeschen, s._fehler_in_folge, s._gestartet = None, [], False, [], 0, True


# ------------------------------------------------------------------ Lebenszeichen

@pytest.mark.parametrize(("fall", "stand", "letzter", "soll"), [
    ("normal", {}, False, True),
    ("eben erst gesendet", {"_lebenszeichen_zuletzt": -LEBENSZEICHEN_S + 1}, False, False),
    ("wieder so weit", {"_lebenszeichen_zuletzt": -LEBENSZEICHEN_S}, False, True),
    ("eben erst gesendet, HA endet", {"_lebenszeichen_zuletzt": -1}, True, True),
    ("Startsperre", {"_lebend_bis": None}, False, False),
    ("reicht schon bis jetzt", {"_lebend_bis": 0}, False, False),
    ("db-server weg", {"_fehler_in_folge": 1}, False, False),
    ("Lieferung offen", {"offen": True}, False, False),
    ("Nachlieferung offen", {"nachliefern": True}, False, False),
    ("Paket auf der Platte", {"pakete": True}, False, False),
    ("verworfener Stand fehlt noch", {"_verworfen_stand": {"sensor.a": 1}}, False, False),
    ("frühere Zeiten zuerst", {"_lebend_frueher": True}, False, False),
    ("im Puffer liegt noch etwas", {"puffer": 1}, False, False),
    ("im Puffer liegt noch etwas, HA endet: beides wird gesichert", {"puffer": 1}, True, False),
    ("im Puffer liegt nur etwas aus der Zukunft", {"puffer": -100}, False, True),
    ("brauchbare Zeilen in der Quarantäne", {"teilen": True}, False, False),
])
async def test_lebenszeichen(hass: HomeAssistant, db, fall: str, stand: dict, letzter: bool, soll: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    ab = jetzt - 90 * SEK
    s._lebend_bis, s._lebenszeichen_zuletzt, s._lebend_frueher, s.puffer = ab, None, [], []
    gesendet = []
    db.lebenszeichen = AsyncMock(side_effect=lambda a, b: gesendet.append((a, b)))
    with ExitStack() as stapel:
        for k, v in stand.items():
            match k:
                case "nachliefern": s.nachliefern = [_lief()]
                case "offen": s.offen = _lief()
                case "pakete": stapel.enter_context(patch.object(s.warteschlange, "pakete", [MagicMock()]))
                case "puffer": s.puffer = [_zeile(v)]
                case "_lebend_frueher": s._lebend_frueher = [(ab - 60 * SEK, ab)]
                case "teilen": s.quarantaene = [_lief()]; s.quarantaene[0].teilen = True
                case "_lebenszeichen_zuletzt" | "_lebend_bis": setattr(s, k, None if v is None else jetzt + v * SEK)
                case _: setattr(s, k, v)
        await s._lebenszeichen_senden(jetzt, letzter)
    assert gesendet == ([(ab, jetzt)] if soll else []), fall
    if soll:
        assert s._lebend_bis == s._lebenszeichen_zuletzt == jetzt
    s.offen, s.nachliefern, s.quarantaene, s.puffer, s._verworfen_stand, s._lebend_frueher, s._fehler_in_folge = None, [], [], [], {}, [], 0


async def test_lebenszeichen_laesst_luecken_und_stillstand_aus(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    um = lambda m: jetzt - m * 60 * SEK  # noqa: E731
    gesendet = []
    db.lebenszeichen = AsyncMock(side_effect=lambda a, b: gesendet.append((a, b)))
    s._lebend_bis, s._lebenszeichen_zuletzt, s._lebend_frueher, s.puffer = um(60), None, [], []
    s._verworfen_zeiten, s._stillstand = [(um(90), um(80)), (um(50), um(40)), (um(5), um(-5))], [(um(30), um(20)), (um(2), um(-2))]
    s._warteschlange_verworfen_offen, s.stats["letzter_fehler"] = 7, None
    await s._lebenszeichen_senden(jetzt)
    assert gesendet == [(um(60), um(50)), (um(40), um(30)), (um(20), um(5))]
    assert s._lebend_bis == jetzt and s._verworfen_zeiten == [(um(5), um(-5))] and s._stillstand == [(um(2), um(-2))], "was noch andauert, bleibt vorgemerkt"
    assert s._warteschlange_verworfen_offen == 0 and s.stats["letzter_fehler"].count(" bis ") == 2, "gemeldet werden die beiden aus dieser Zeit"


async def test_lebenszeichen_bricht_ab_und_geht_weiter(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    um = lambda m: jetzt - m * 60 * SEK  # noqa: E731
    s._lebend_bis, s._lebenszeichen_zuletzt, s._lebend_frueher, s.puffer, s._verworfen_zeiten = um(60), None, [], [], [(um(50), um(40))]
    db.lebenszeichen = AsyncMock(side_effect=[None, ConnectionError("weg")])
    await s._lebenszeichen_senden(jetzt)
    assert s._lebend_bis == um(50) and s._lebenszeichen_zuletzt is None and s._verworfen_zeiten == [(um(50), um(40))]
    db.lebenszeichen = AsyncMock()
    await s._lebenszeichen_senden(jetzt)
    assert [c.args for c in db.lebenszeichen.await_args_list] == [(um(40), jetzt)] and s._lebend_bis == jetzt


@pytest.mark.parametrize("passiv", [True, False])
async def test_lebenszeichen_ohne_aufzeichnung(hass: HomeAssistant, db, passiv: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    s._lebend_bis, s._lebenszeichen_zuletzt, s._lebend_frueher, s.puffer = jetzt - 90 * SEK, None, [], []
    db.lebenszeichen = AsyncMock()
    with patch.object(type(s), "passiv", property(lambda _s: passiv)):
        await s._lebenszeichen_senden(jetzt)
    assert db.lebenszeichen.await_count == (0 if passiv else 1) and s._lebend_bis == jetzt


@pytest.mark.parametrize(("fall", "stand", "soll"), [
    ("normal", {}, True), ("db-server weg", {"_fehler_in_folge": 1}, False), ("Lieferung offen", {"offen": True}, False),
    ("Nachlieferung offen", {"nachliefern": True}, False), ("Paket auf der Platte", {"pakete": True}, False),
    ("im Puffer liegt etwas von damals", {"puffer": 3000}, False), ("im Puffer liegt etwas von danach", {"puffer": 60}, True),
    ("brauchbare Zeilen in der Quarantäne", {"teilen": True}, False), ("zeichnet nicht auf", {"passiv": True}, False),
])
async def test_fruehere_zeiten(hass: HomeAssistant, db, fall: str, stand: dict, soll: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    zeiten = [(jetzt - 7200 * SEK, jetzt - 5400 * SEK), (jetzt - 3600 * SEK, jetzt - 1800 * SEK)]
    s._lebend_frueher, s.puffer, s._sicherung_offen = list(zeiten), [], False
    db.lebenszeichen = AsyncMock()
    with ExitStack() as stapel:
        for k, v in stand.items():
            match k:
                case "nachliefern": s.nachliefern = [_lief()]
                case "offen": s.offen = _lief()
                case "pakete": stapel.enter_context(patch.object(s.warteschlange, "pakete", [MagicMock()]))
                case "puffer": s.puffer = [_zeile(v)]
                case "teilen": s.quarantaene = [_lief()]; s.quarantaene[0].teilen = True
                case "passiv": stapel.enter_context(patch.object(type(s), "passiv", property(lambda _s: True)))
                case _: setattr(s, k, v)
        await s._fruehere_zeiten_melden()
    assert [c.args for c in db.lebenszeichen.await_args_list] == (zeiten if soll else []), fall
    assert s._lebend_frueher == ([] if soll else zeiten) and s._sicherung_offen is soll, "danach auch auf der Platte streichen"
    s.offen, s.nachliefern, s.quarantaene, s.puffer, s._lebend_frueher, s._fehler_in_folge, s._sicherung_offen = None, [], [], [], [], 0, False


@pytest.mark.parametrize(("alter", "soll"), [(2000, False), (1800, False), (1799, True)])
async def test_fruehere_zeiten_die_uhr_ging_vor(hass: HomeAssistant, db, alter: int, soll: bool) -> None:  # noqa: F811
    """0.1.65: Nach einer zurückgestellten Uhr überlappen sie sich, und die letzte endet nicht am spätesten."""
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    zeiten = [(jetzt - 7200 * SEK, jetzt - 1800 * SEK), (jetzt - 3600 * SEK, jetzt - 3000 * SEK)]
    s._lebend_frueher, s.puffer = list(zeiten), [_zeile(alter)]
    s.puffer[0].zeit = jetzt - alter * SEK
    db.lebenszeichen = AsyncMock()
    await s._fruehere_zeiten_melden()
    assert [c.args for c in db.lebenszeichen.await_args_list] == (zeiten if soll else [])
    s.puffer, s._lebend_frueher = [], []


@pytest.mark.parametrize(("fehler", "bleibt"), [(ConnectionError("weg"), 2), (ValueError("nimmt er nie"), 1)])
async def test_fruehere_zeiten_scheitern(hass: HomeAssistant, db, fehler: Exception, bleibt: int) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    s._lebend_frueher = [(jetzt - 7200 * SEK, jetzt - 5400 * SEK), (jetzt - 3600 * SEK, jetzt - 1800 * SEK)]
    db.lebenszeichen = AsyncMock(side_effect=fehler)
    s.puffer = []
    await s._fruehere_zeiten_melden()
    assert len(s._lebend_frueher) == bleibt and db.lebenszeichen.await_count == 1
    s._lebend_frueher = []


# ------------------------------------------------------------------ Wie viel in einem Takt

@pytest.mark.parametrize(("fall", "nachliefern", "pakete", "puffer", "dauer", "gesendet"), [
    ("nur der Puffer", 0, 0, 1, 0.0, 1),
    ("eine alte und der Puffer", 1, 0, 1, 0.0, 2),
    ("Rückstand: alles, solange es schnell geht, der Puffer im nächsten Takt", 6, 0, 1, 0.0, 6),
    ("Rückstand auf der Platte", 0, 6, 1, 0.0, 6),
    ("Rückstand, aber langsam: zwei je Takt", 6, 0, 1, 2.0, 2),
    ("Rückstand auf der Platte, aber langsam", 0, 6, 1, 2.0, 2),
    ("riesiger Rückstand: höchstens so viele", 60, 0, 1, 0.0, NACHSENDEN_MAX_LIEFERUNGEN),
])
async def test_wie_viele_lieferungen_je_takt(hass: HomeAssistant, db, fall, nachliefern, pakete, puffer, dauer, gesendet) -> None:  # noqa: F811
    s = await _s(hass, db)
    db.register["sensor.a"] = (1, "mittel", None)
    s._register["sensor.a"] = (1, "mittel", None)
    s.nachliefern = [_lief(1000 - i) for i in range(nachliefern)]
    for i in range(pakete):
        await s.warteschlange.ablegen([_zeile(900 - i)])
    s.puffer = [_zeile(5)] * puffer
    uhr = [0.0]

    async def liefern(_l):
        uhr[0] += dauer
        return "ok"

    db.liefern = AsyncMock(side_effect=liefern)
    with patch("custom_components.lzs.schreiber_lieferung.time.monotonic", side_effect=lambda: uhr[0]), patch.object(s, "_angefangene_teilen", AsyncMock()) as teilen:
        await s._lieferlauf(dt_util.utcnow(), False)
    assert db.liefern.await_count == gesendet, fall
    assert teilen.await_count == (not s.nachliefern and not s.warteschlange.pakete), "erst der Rückstand, dann die angefangenen aus der Quarantäne"
    s.nachliefern, s.offen = [], None
    s.warteschlange.pakete.clear()


async def test_neues_waehrend_des_lieferns_kommt_erst_im_naechsten_takt(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Sonst käme ein Takt bei vielen Ereignissen nie zum Ende."""
    s = await _s(hass, db)
    s.puffer = [_zeile(5)]

    async def liefern(_l):
        s.puffer.append(_zeile(1))
        return "ok"

    db.liefern = AsyncMock(side_effect=liefern)
    await s._lieferlauf(dt_util.utcnow(), False)
    assert db.liefern.await_count == 2 and len(s.puffer) == 1
    s.puffer = []


# ------------------------------------------------------------------ Wann lief HA vor diesem Start?

def _paket(ab: float, bis: float, erstellt: float, gekuerzt: bool = False, leer: bool = False, noch: tuple = ()):
    """Paket mit Zeilen von ab bis bis (Sekunden nach T0, dazwischen: noch), versiegelt zu erstellt."""
    zeilen = [] if leer else [SimpleNamespace(zeit=T0 + x * SEK) for x in (bis, ab, *noch)]
    return SimpleNamespace(zeilen=zeilen, zaehler=len(zeilen) if gekuerzt else 1 if noch else 0, aeltester=T0 + ab * SEK, juengster=T0 + bis * SEK, erstellt=T0 + erstellt * SEK)


@pytest.mark.parametrize(("fall", "pakete", "gesichert", "soll"), [
    ("nichts", [], [], []),
    ("eine Minute", [_paket(0, 59, 60)], [], [(0, 60)]),
    ("Werte erst zum Ende der Minute", [_paket(50, 55, 60)], [], [(50, 60)]),
    ("lange nichts Neues: bis eine Minute nach dem letzten", [_paket(0, 5, 600)], [], [(0, 65)]),
    ("der letzte im selben Augenblick versiegelt", [_paket(0, 60, 60)], [], [(0, 60.001)]),
    # 0.1.65: Stand HA still, ist die Zeit bis dahin belegt, der Stillstand nicht. Vorher begann die Lücke davor
    ("einzelner früher, dann stand HA still", [_paket(0, 595, 600)], [], [(0, 0.001), (595, 600)]),
    ("mehrere früher, dann stand HA still", [_paket(0, 595, 600, noch=(60, 20))], [], [(0, 60.001), (595, 600)]),
    ("nichts davor: nur was dicht zusammenliegt", [_paket(0, 595, 600, noch=(60, 121))], [], [(0, 60.001), (595, 600)]),
    ("nach dem Paket davor noch eine Weile", [_paket(0, 59, 60), _paket(80, 1195, 1200, noch=(200, 90))], [], [(0, 200.001), (1195, 1200)]),
    ("nach dem Paket davor: höchstens fünf Minuten Pause", [_paket(0, 59, 60), _paket(360, 1195, 1200, noch=(661,))], [], [(0, 360.001), (1195, 1200)]),
    ("lange kein Paket möglich (Platte voll): alles belegt", [_paket(0, 59, 60), _paket(61, 1195, 1200, noch=(300, 600, 900))], [], [(0, 1200)]),
    ("schließt nicht an das Paket davor an: wie beim ersten", [_paket(0, 59, 60), _paket(400, 1195, 1200, noch=(440, 510))], [], [(0, 60), (400, 440.001), (1195, 1200)]),
    ("Älteres als das Paket davor belegt nichts", [_paket(600, 659, 660), _paket(0, 1195, 1200, noch=(100, 200))], [], [(600, 660), (1195, 1200)]),
    ("zwei Minuten", [_paket(0, 59, 60), _paket(61, 119, 120)], [], [(0, 120)]),
    ("Pause von fünf Minuten: lief durch", [_paket(0, 59, 60), _paket(360, 419, 420)], [], [(0, 420)]),
    ("längere Pause: stand still", [_paket(0, 59, 60), _paket(361, 420, 421)], [], [(0, 60), (361, 421)]),
    ("Rest vom Beenden, erst nach dem Start versiegelt", [_paket(0, 59, 9000)], [], [(0, 119)]),
    ("gekürztes dazwischen: alles seit dem Paket davor fehlt", [_paket(0, 59, 60), _paket(120, 170, 180, True), _paket(181, 239, 240)], [],
     [(0, 60), (180, 240)]),
    ("gekürztes zuerst", [_paket(0, 50, 60, True), _paket(61, 119, 120)], [], [(60, 120)]),
    ("zwei gekürzte", [_paket(0, 59, 60), _paket(70, 110, 120, True), _paket(130, 170, 180, True), _paket(181, 239, 240)], [], [(0, 60), (180, 240)]),
    ("nur gekürzte", [_paket(0, 59, 60, True)], [], []),
    ("Zeilen einer Uhr, die beim Versiegeln schon zurückgestellt war", [_paket(0, 59, 60), _paket(7200, 7230, 90), _paket(95, 149, 150)], [], [(0, 150)]),
    ("beides in einem Paket", [_paket(0, 59, 60), _paket(70, 7230, 120, noch=(100,)), _paket(125, 179, 180)], [], [(0, 180)]),
    ("leeres Paket zählt nicht", [_paket(0, 59, 60), _paket(61, 80, 120, leer=True)], [], [(0, 60)]),
    ("leeres Paket dazwischen", [_paket(0, 59, 60), _paket(61, 80, 120, leer=True), _paket(121, 179, 180)], [], [(0, 180)]),
    ("Uhr zurück: Es zählt das späteste Ende davor", [_paket(600, 659, 660), _paket(0, 59, 60), _paket(690, 1300, 1305, noch=(900,))], [],
     [(0, 60), (600, 900.001), (1300, 1305)]),
    ("gekürzte in anderer Reihenfolge", [_paket(0, 59, 60), _paket(100, 159, 160), _paket(300, 359, 360), _paket(200, 250, 260, True), _paket(60, 90, 100, True)], [],
     [(0, 40), (100, 200), (260, 360)]),
    ("beim Beenden gesichert", [], [(0, 60), (90, 120)], [(0, 60), (90, 120)]),
    ("gesichert schließt an ein Paket an", [_paket(0, 59, 60)], [(60, 200)], [(0, 200)]),
    ("gesichert, aber mit Abstand", [_paket(0, 59, 60)], [(61, 200)], [(0, 60), (61, 200)]),
    # Die Zusage ist immer zurückgenommen, bevor etwas gekürzt wird: Hier hatte sich sonst nichts geändert
    ("gesichert, nur Zählerstände: die Sicherung weiß es genauer", [_paket(75, 110, 120, True)], [(0, 300)], [(0, 300)]),
    # ging damals die Uhr vor oder geht sie jetzt nach? Das weiß lzs nicht – die Werte dieser Zeit gibt es so oder so
    ("in der Zukunft", [_paket(0, 59, 60)], [(3000, 5000), (4000, 9000)], [(0, 60), (3000, 9000)]),
])
async def test_fruehere_zeiten_aus_den_paketen(hass: HomeAssistant, db, freezer, fall, pakete, gesichert, soll) -> None:  # noqa: F811
    s = await _s(hass, db)
    freezer.move_to(T0 + 3600 * SEK)
    um = lambda paare: [(T0 + a * SEK, T0 + b * SEK) for a, b in paare]  # noqa: E731
    with patch.object(s.warteschlange, "pakete", pakete):
        assert s._fruehere_zeiten(um(gesichert), None) == um(soll), fall
        for vorher, jetzt, gilt in (("a", "a", True), ("a", None, True), (None, "a", True), ("a", "b", False)):
            db.ziel = jetzt
            assert s._fruehere_zeiten(um(gesichert), vorher) == (um(soll) if gilt else []), "andere Datenbank"


async def test_nachlieferung_belegt_nichts_von_selbst(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    """0.1.65: Der Rest vom Beenden kann alte Zeilen mitbringen (letzter Stand verworfener Werte). Was dazwischen lag, ist verloren. Wie weit es
    lückenlos ist, steht in der Sicherung daneben."""
    s = await _s(hass, db)
    s.nachliefern = [Lieferung([(T0 + x * SEK, 1, 1.0, None, None) for x in (0, 70, 75)])]
    s.warteschlange.pakete = []
    assert s._fruehere_zeiten([], None) == []
    zugesagt = [(T0 - 30 * SEK, T0 + 5 * SEK), (T0 + 60 * SEK, T0 + 76 * SEK)]
    assert s._fruehere_zeiten(zugesagt, None) == zugesagt
    s.nachliefern = []


@pytest.mark.parametrize(("teilen", "gestoert", "zu_loeschen", "wartet", "luecke"), [
    (False, False, False, False, False), (False, True, True, False, False), (True, False, False, True, False),
    (True, True, False, False, True), (True, False, True, False, True)])
async def test_worauf_das_lebenszeichen_wartet(hass: HomeAssistant, db, teilen, gestoert, zu_loeschen, wartet, luecke) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.quarantaene = [_lief(), _lief(100)]
    s.quarantaene[1].teilen = teilen
    s._store._gescheitert, s.warteschlange.zu_loeschen = int(gestoert), ["x"] if zu_loeschen else []
    assert s._teilen_abwarten() is wartet
    lief = s.quarantaene[1]
    assert s._verworfen_zeiten == ([(lief.von, lief.bis)] if luecke else []), "nur die Zeit dieser Lieferung"
    s.quarantaene, s._store._gescheitert, s.warteschlange.zu_loeschen = [], 0, []


# ------------------------------------------------------------------ Eine Lieferung bilden

def _z(eid: str, wert: float, vor: float = 5) -> Zeile:
    return Zeile(dt_util.utcnow() - vor * SEK, eid, wert, None, None, None, "mittel", None)


@pytest.mark.parametrize("ende", ["fertig", "abgebrochen", "weg"])
async def test_waehrend_des_bildens_ist_nichts_unsichtbar(hass: HomeAssistant, db, ende: str) -> None:  # noqa: F811
    """Das Registrieren wartet auf den db-server. Beendet sich HA gerade dann, müssen die Zeilen in der Sicherung stehen."""
    s = await _s(hass, db)
    a, b, stand = _z("sensor.a", 1.0), _z("sensor.b", 2.0), _z("sensor.c", 3.0, 50)
    s.puffer, s._verworfen_stand = [a, b], {"sensor.c": stand}
    weiter, echt = asyncio.Event(), s._datensaetze

    async def datensaetze(zeilen):
        await weiter.wait()
        if ende == "weg":
            raise ConnectionError("weg")
        return await echt(zeilen)

    with patch.object(s, "_datensaetze", datensaetze):
        lauf = hass.async_create_task(s._lieferung_bilden())
        await asyncio.sleep(0)
        assert s._in_arbeit == [stand, a, b] and s.puffer == [] and s._verworfen_stand == {}
        spaeter = _z("sensor.a", 9.0, 1)
        s.puffer.append(spaeter)
        if ende == "abgebrochen":
            lauf.cancel()
        weiter.set()
        with suppress(asyncio.CancelledError):
            assert await lauf is (ende == "fertig")
    assert s._in_arbeit == []
    if ende == "fertig":
        assert [d[2] for d in s.offen.datensaetze] == [3.0, 1.0, 2.0] and s.puffer == [spaeter] and s._verworfen_stand == {}
    else:
        assert s.offen is None and s.puffer == [a, b, spaeter] and s._verworfen_stand == {"sensor.c": stand}, "wieder, wie es war"
        assert (s._fehler_in_folge == 1) is (ende == "weg")
    assert lauf.cancelled() is (ende == "abgebrochen")
    s.offen, s.puffer, s._verworfen_stand, s._fehler_in_folge = None, [], {}, 0


async def test_neuerer_stand_geht_vor(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Während des Versuchs wurde ein neuerer Wert derselben Entität verdrängt: Dann gilt der, der ältere zählt als verworfen."""
    s = await _s(hass, db)
    alt, neu = _z("sensor.c", 3.0, 50), _z("sensor.c", 4.0, 20)
    s.puffer, s._verworfen_stand, vorher = [], {"sensor.c": alt}, s.stats["verworfen_puffer"]

    async def datensaetze(_zeilen):
        s._verworfen_stand["sensor.c"] = neu
        raise ConnectionError("weg")

    with patch.object(s, "_datensaetze", datensaetze):
        assert await s._lieferung_bilden() is False
    assert s._verworfen_stand == {"sensor.c": neu} and s.stats["verworfen_puffer"] == vorher + 1 and s.puffer == []
    s._verworfen_stand, s._fehler_in_folge = {}, 0


@pytest.mark.parametrize(("fall", "nicht_registrierbar", "bleibt"), [("alles geht", None, [1.0, 2.0]), ("eine Entität nicht", "sensor.b", [1.0]), ("keine", "sensor.*", [])])
async def test_geretteter_rest_behaelt_seine_kennung(hass: HomeAssistant, db, fall, nicht_registrierbar, bleibt) -> None:  # noqa: F811
    s = await _s(hass, db)
    rid = uuid.uuid4()
    zeilen, danach = [_z("sensor.a", 1.0), _z("sensor.b", 2.0)], _z("sensor.d", 7.0)
    s._rest, s.puffer, echt = (rid, zeilen), [*zeilen, danach], db.entitaeten_registrieren

    async def registrieren(neue):
        if nicht_registrierbar and any(e == nicht_registrierbar or nicht_registrierbar == "sensor.*" for e, *_ in neue):
            raise asyncpg.exceptions.DataError("zu lang")
        return await echt(neue)

    db.entitaeten_registrieren = registrieren
    assert await s._lieferung_bilden() is True
    if bleibt:
        assert s.offen.id == rid and [d[2] for d in s.offen.datensaetze] == bleibt, "der Rest geht allein, unter seiner Kennung"
        assert s._rest[0] == rid and [z.wert_num for z in s._rest[1]] == bleibt
    else:
        assert s.offen is None and s._rest is None
    assert s.puffer == [danach] and [z.wert_num for z in s._zurueck] == [w for w in (1.0, 2.0) if w not in bleibt]
    s.offen, s.puffer, s._rest, s._zurueck, s._zurueck_grund = None, [], None, [], {}


async def test_lebenszeichen_meldet_nur_luecken_bis_jetzt(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    s._lebend_bis, s._lebenszeichen_zuletzt, s._lebend_frueher, s.puffer = jetzt - 600 * SEK, None, [], []
    s._verworfen_zeiten, s.stats["letzter_fehler"] = [(jetzt + 10 * SEK, jetzt + 20 * SEK)], None
    db.lebenszeichen = AsyncMock()
    await s._lebenszeichen_senden(jetzt)
    assert s.stats["letzter_fehler"] is None and s._verworfen_zeiten and db.lebenszeichen.await_count == 1


# ------------------------------------------------------------------ Eine Lieferung senden

@pytest.mark.parametrize(("ergebnis", "zeilen"), [("ok", 1), ("schon_erhalten", 0)])
async def test_angekommen(hass: HomeAssistant, db, ergebnis: str, zeilen: int) -> None:  # noqa: F811
    s = await _s(hass, db)
    vorher = (s.stats["zeilen_gesamt"], s.stats["lieferungen"])
    s._fehler_in_folge, s._naechster_versuch = 2, dt_util.utcnow()
    lief = s.offen = _lief()
    s.nachliefern = [lief]
    db.liefern = AsyncMock(return_value=ergebnis)
    with patch.object(s, "_sichern", AsyncMock()) as sichern:
        assert await s._senden() is True
    assert (s.stats["zeilen_gesamt"] - vorher[0], s.stats["lieferungen"] - vorher[1]) == (zeilen, 1), "zählt nur, was dazukam"
    assert s.stats["letzte_lieferung"] == dt_util.utcnow() or s.stats["letzte_lieferung"] is not None
    assert s.offen is None and s.nachliefern == [] and sichern.await_count == 1 and lief.versuche == 1
    assert sichern.await_args.kwargs == {"mit_puffer": False}, "im Betrieb nie mit dem Puffer: nach einem Absturz käme er doppelt"
    assert s._fehler_in_folge == 0 and s._naechster_versuch is None


@pytest.mark.parametrize("platte", ["frei", "voll"])
async def test_zu_altes_paket(hass: HomeAssistant, db, platte: str) -> None:  # noqa: F811
    """Älter als sieben Tage: in die Quarantäne. Die Datei geht erst weg, wenn es dort auch auf der Platte steht."""
    s = await _s(hass, db)
    await s.warteschlange.ablegen([_z("sensor.a", 1.0, 5)])
    paket = s.warteschlange.pakete[0]
    lief = s.offen = _lief(9 * 86400)
    lief.id, s._offen_paket = paket.id, paket
    db.liefern = AsyncMock()
    with patch.object(s, "_sichern", AsyncMock(side_effect=OSError("voll") if platte == "voll" else None)):
        s._sicherung_offen = platte == "voll"
        assert await s._senden() is True
    assert db.liefern.await_count == 0 and s.quarantaene == [lief] and s.offen is None and len(s._verworfen_zeiten) == 1
    assert s.warteschlange.pakete == [] and s._offen_paket is None
    assert len(s.warteschlange.zu_loeschen) == (1 if platte == "voll" else 0)
    s.quarantaene, s._sicherung_offen, s.warteschlange.zu_loeschen, s._nur_in_datei = [], False, [], set()


@pytest.mark.parametrize(("fall", "stand", "teilt", "luecke"), [
    ("unbrauchbare Zeile", {}, True, False),
    ("Sicherung steht aus", {"_sicherung_offen": True}, False, True),
    ("Datei noch da", {"zu_loeschen": ["x"]}, False, True),
    ("Nummern unklar", {"ziel": True}, False, True),
])
async def test_dritter_datenfehler(hass: HomeAssistant, db, fall: str, stand: dict, teilt: bool, luecke: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    zeit = dt_util.utcnow() - 60 * SEK
    lief = s.offen = Lieferung([(zeit + i * SEK, 1, float(i), None, None) for i in range(4)], datenfehler=2)
    s.nachliefern = [lief]
    db.liefern = AsyncMock(side_effect=asyncpg.exceptions.DataError("invalid"))
    with ExitStack() as stapel:
        isolieren = stapel.enter_context(patch.object(s, "_isolieren", AsyncMock(return_value=True)))
        stapel.enter_context(patch.object(s, "_quarantaene_speichern", AsyncMock()))
        if "ziel" in stand:
            stapel.enter_context(patch.object(s, "_ziel_pruefen", AsyncMock(side_effect=ValueError("andere DB"))))
        s._sicherung_offen, s.warteschlange.zu_loeschen = stand.get("_sicherung_offen", False), stand.get("zu_loeschen", [])
        assert await s._senden() is True, "das Nächste darf nicht warten"
    assert isolieren.await_count == teilt and bool(s._verworfen_zeiten) is luecke, fall
    assert s.quarantaene == [lief] and s.offen is None and s.nachliefern == [] and lief.versuche == 1
    assert lief.teilen is ("ziel" not in stand), "ohne sichere Nummern nie stückweise"
    s.quarantaene, s._sicherung_offen, s.warteschlange.zu_loeschen = [], False, []


@pytest.mark.parametrize(("fall", "fehler", "laut", "hoechstens"), [
    ("db-server weg", ConnectionError("weg"), [1, 2, 3, 50, 100], 60), ("etwas anderes", RuntimeError("x"), [1, 2, 3, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100], None),
    ("ohne Angabe", None, [1, 2, 3, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100], None)])
async def test_fehlschlag_wartet_immer_laenger_und_flutet_das_log_nicht(hass: HomeAssistant, db, fall, fehler, laut, hoechstens) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_INTERVAL: 5})
    waren, warten, vorher = [], [], s.stats["schreibfehler"]
    with patch.object(s, "_fehler", side_effect=lambda text, laut=True: waren.append(laut)):
        for _ in range(100):
            s._fehlschlag("geht nicht", fehler)
            warten.append((s._naechster_versuch - dt_util.utcnow()).total_seconds())
    assert [i + 1 for i, w in enumerate(waren) if w] == laut, fall
    assert s._fehler_in_folge == 100 and s.stats["schreibfehler"] == vorher + 100
    assert 0 < warten[0] < warten[-1] and all(b > a - 1 for a, b in zip(warten, warten[1:]))
    assert warten[-1] <= 61 if hoechstens else warten[-1] > 61, "ist nur die Verbindung weg, kostet ein Versuch fast nichts"


async def test_erfolg_setzt_alles_zurueck(hass: HomeAssistant, db, caplog) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._erfolg()
    assert "wieder erfolgreich" not in caplog.text
    s._fehler_in_folge = 3
    s._naechster_versuch = s._zuletzt_versiegelt = s._versiegeln_pause_bis = dt_util.utcnow()
    s._erfolg()
    assert (s._fehler_in_folge, s._naechster_versuch, s._zuletzt_versiegelt, s._versiegeln_pause_bis) == (0, None, None, None)
    assert "wieder erfolgreich nach 3 Fehlern" in caplog.text


# ------------------------------------------------------------------ Geretteter Rest, und was noch aussteht

async def test_rest_im_speicher(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    a, b, c = _z("sensor.a", 1.0), _z("sensor.b", 2.0), _z("sensor.c", 3.0)
    gleich = _z("sensor.a", 1.0)
    rid = uuid.uuid4()
    assert s._rest_vorn() is None and s._rest_ausstehend() is None
    s._rest = (rid, [a, b])
    for puffer, vorn in (([a, b], True), ([a, b, c], True), ([a], False), ([c, a, b], False), ([gleich, b], False), ([], False)):
        s.puffer = puffer
        assert (s._rest_vorn() is not None) is vorn and (s._rest_ausstehend() is not None) is vorn
    s.puffer = []
    lief = s.offen = _lief()
    assert s._rest_ausstehend() is None
    lief.id = rid
    assert s._rest_ausstehend() == [a, b], "gerade unterwegs"
    s.nachliefern = [lief]
    assert s._rest_ausstehend() is None and s._ist_nachlieferung(lief) and not s._ist_nachlieferung(_lief()) and not s._ist_nachlieferung(None)
    s.nachliefern = []
    db.liefern = AsyncMock(return_value="ok")
    await s._senden()
    assert s._rest is None and s.offen is None
    s._rest = (rid, [a])
    s.offen = _lief()
    await s._senden()
    assert s._rest is not None, "eine andere Lieferung"
    s._rest, s.offen = None, None


async def test_was_noch_aussteht(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Danach fragt der Import, damit er nichts doppelt einträgt: Puffer, Warteschlange, offene und beiseitegelegte Lieferungen."""
    s = await _s(hass, db)
    t = dt_util.utcnow().replace(microsecond=0) - 3600 * SEK
    um = lambda i: t + i * SEK  # noqa: E731
    z = lambda i, eid="sensor.a": Zeile(um(i), eid, float(i), None, None, None, "mittel", None)  # noqa: E731
    s._register = {"sensor.a": (1, "mittel", None), "sensor.b": (2, "mittel", None)}
    s.puffer, s._in_arbeit, s._zurueck, s._verworfen_stand = [z(1), z(2, "sensor.b")], [z(3)], [z(4)], {"sensor.a": z(5)}
    pakete = [SimpleNamespace(zeilen=[z(6), z(7)], aeltester=um(6)), SimpleNamespace(zeilen=[z(500)], aeltester=um(500)), SimpleNamespace(zeilen=[], aeltester=None)]
    s.offen = Lieferung([(um(8), 1, 1.0, None, None), (um(9), 2, 1.0, None, None)])                                   # ohne Namen: nach dem Register
    s.nachliefern = [Lieferung([(um(10), 77, 1.0, None, None), (um(11), 78, 1.0, None, None)], namen={77: ["sensor.a", None, "mittel"]}),
                     Lieferung([(um(400), 1, 1.0, None, None)])]
    s.quarantaene = [Lieferung([(um(12), 1, 1.0, None, None), (um(0) - 90 * SEK, 1, 1.0, None, None)]), Lieferung([(um(-50), 1, 1.0, None, None)])]
    with patch.object(s.warteschlange, "pakete", pakete):
        assert s.ausstehend({"sensor.a"}, um(0), um(100)) == {"sensor.a": {um(i) for i in (1, 3, 4, 5, 6, 7, 8, 10, 12)}}
        assert s.ausstehend({"sensor.a", "sensor.b"}, um(2), um(9)) == {"sensor.a": {um(i) for i in (3, 4, 5, 6, 7, 8)}, "sensor.b": {um(2)}}
        assert s.ausstehend({"sensor.x"}, um(0), um(100)) == {}
    s.puffer, s._in_arbeit, s._zurueck, s._verworfen_stand, s.offen, s.nachliefern, s.quarantaene = [], [], [], {}, None, [], []


# ------------------------------------------------------------------ Wann ein Takt aufhört

@pytest.mark.parametrize(("fall", "stand", "letzter", "gebildet", "gesendet"), [
    ("nichts da", {}, False, 0, 0),
    ("nur ein verdrängter Stand", {"stand": 1}, False, 1, 1),
    ("db-server weg beim Bilden", {"puffer": 1, "bilden": False}, False, 1, 0),
    ("db-server weg beim Bilden aus einem Paket", {"pakete": 3, "bilden": False}, False, 1, 0),
    ("db-server weg beim Senden", {"nachliefern": 3, "senden": False}, False, 0, 1),
    ("nur zu alte Zeilen im Paket: gleich das nächste", {"pakete": 3, "bilden": "leer"}, False, 3, 0),
    ("HA endet beim Senden", {"nachliefern": 3, "endet": "senden"}, False, 0, 1),
    ("HA endet beim Senden, letzter Versuch", {"nachliefern": 3, "endet": "senden"}, True, 0, 3),
    ("HA endet beim Senden: nichts mehr aus dem Puffer nehmen", {"nachliefern": 1, "puffer": 1, "endet": "senden"}, False, 0, 1),
    ("HA endet beim Bilden", {"puffer": 1, "endet": "bilden"}, False, 1, 0),
    ("HA endet beim Bilden, letzter Versuch", {"puffer": 1, "endet": "bilden"}, True, 1, 1),
])
async def test_wann_ein_takt_aufhoert(hass: HomeAssistant, db, fall, stand, letzter: bool, gebildet: int, gesendet: int) -> None:  # noqa: F811
    """Ein Fehler zählt je Takt einmal (sonst wäre die Wartezeit sofort am Anschlag). Beim Beenden sendet nur noch der letzte Versuch."""
    s = await _s(hass, db)
    s.nachliefern = [_lief(1000 - i) for i in range(stand.get("nachliefern", 0))]
    s.puffer = [_zeile()] * stand.get("puffer", 0)
    s._verworfen_stand = {"sensor.a": _zeile()} if "stand" in stand else {}
    pakete = [MagicMock() for _ in range(stand.get("pakete", 0))]

    async def bilden(paket=None):
        if stand.get("bilden") is False:
            return False
        if paket is not None:
            pakete.remove(paket)
        s.puffer, s._verworfen_stand = [], {}
        s.offen = None if stand.get("bilden") == "leer" else _lief()
        s._beendet = stand.get("endet") == "bilden"
        return True

    async def senden():
        if stand.get("senden") is False:
            return False
        s.nachliefern, s.offen = s.nachliefern[1:], None
        s._beendet = stand.get("endet") == "senden"
        return True

    with (patch.object(s, "_paket_bilden", AsyncMock(side_effect=bilden)) as aus_paket, patch.object(s, "_lieferung_bilden", AsyncMock(side_effect=bilden)) as neu,
          patch.object(s, "_senden", AsyncMock(side_effect=senden)) as raus, patch.object(s.warteschlange, "pakete", pakete), patch.object(s, "_lebenszeichen_senden", AsyncMock())):
        await s._lieferlauf(dt_util.utcnow(), letzter)
    assert (aus_paket.await_count + neu.await_count, raus.await_count) == (gebildet, gesendet), fall
    s.nachliefern, s.offen, s.puffer, s._beendet, s._verworfen_stand = [], None, [], False, {}


async def test_ausgesondertes_steht_nur_einmal_da(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Endet HA, während eine Lieferung ohne die nicht registrierbare Entität neu gebildet wird: Jede Zeile gehört einmal in die Sicherung."""
    s = await _s(hass, db)
    s.puffer = [_z("sensor.a", 1.0), _z("sensor.b", 2.0), _z("sensor.a", 3.0)]
    echt, echt_bilden, gesehen = db.entitaeten_registrieren, s._datensaetze, []

    async def registrieren(neue):
        if any(e == "sensor.b" for e, *_ in neue):
            raise asyncpg.exceptions.DataError("zu lang")
        return await echt(neue)

    async def datensaetze(zeilen):
        gesehen.append(([z.wert_num for z in s._in_arbeit], [z.wert_num for z in s._zurueck], s.puffer_laenge))
        return await echt_bilden(zeilen)

    db.entitaeten_registrieren = registrieren
    with patch.object(s, "_datensaetze", datensaetze):
        assert await s._lieferung_bilden() is True
    assert gesehen == [([1.0, 2.0, 3.0], [], 3), ([1.0, 3.0], [2.0], 3)] and [d[2] for d in s.offen.datensaetze] == [1.0, 3.0]
    s.offen, s._zurueck, s._zurueck_grund = None, [], {}


@pytest.mark.parametrize(("fall", "fehler", "datenfehler"), [("db-server weg", ConnectionError("weg"), 0), ("erster Datenfehler", asyncpg.exceptions.DataError("invalid"), 1)])
async def test_nicht_angekommen(hass: HomeAssistant, db, fall, fehler, datenfehler: int) -> None:  # noqa: F811
    """Bleibt offen und kommt nach der Wartezeit noch einmal, unter derselben Kennung."""
    s = await _s(hass, db)
    lief = s.offen = _lief()
    db.liefern = AsyncMock(side_effect=fehler)
    assert await s._senden() is False, fall
    assert s.offen is lief and (lief.versuche, lief.datenfehler, s._fehler_in_folge) == (1, datenfehler, 1) and s.quarantaene == []
    s.offen, s._fehler_in_folge = None, 0


@pytest.mark.parametrize("platte", ["frei", "voll"])
async def test_dritter_datenfehler_aus_einem_paket(hass: HomeAssistant, db, platte: str) -> None:  # noqa: F811
    """Das Paket ist damit erledigt. Seine Datei geht erst weg, wenn die Quarantäne auf der Platte steht."""
    s = await _s(hass, db)
    paket = await s.warteschlange.ablegen([_z("sensor.a", 1.0)])
    lief = s.offen = Lieferung([(dt_util.utcnow() - 60 * SEK, 1, 1.0, None, None)], id=paket.id, datenfehler=2)
    s._offen_paket = paket
    db.liefern = AsyncMock(side_effect=asyncpg.exceptions.DataError("invalid"))
    with patch.object(s._store, "async_save", AsyncMock(side_effect=OSError("voll") if platte == "voll" else None)), patch.object(type(s._store), "darf_wieder", property(lambda _s: False)):
        assert await s._senden() is True
    assert s.quarantaene == [lief] and s.warteschlange.pakete == [] and s._offen_paket is None
    assert len(s.warteschlange.zu_loeschen) == (platte == "voll") and s._nur_in_datei == ({paket.id} if platte == "voll" else set())
    s.quarantaene, s._sicherung_offen, s.warteschlange.zu_loeschen, s._nur_in_datei = [], False, [], set()


# ------------------------------------------------------------------ Die Uhr ging vor und wurde berichtigt: Lebenszeichen (26.12.2026)

@pytest.mark.parametrize(("sprung", "stand", "soll", "offen"), [
    (-3600, 0, 0, []),                              # bis eben gemeldet: zählt ab der Berichtigung
    (-3600, 45, 45, []),                            # Startsperre läuft noch 45 s: ab ihrem Ende
    (-3600, -40, 0, [(-40, 0)]),                    # der Rest der letzten Minute wird noch gemeldet
    (-3600, -7200, 0, [(-7200, 0)]),                # seit zwei Stunden kein db-server: ebenso
    (-7200, -3600, 0, [(-3600, 0)]), (-6, 0, 0, []), (-5, 0, 5, []),
])
async def test_uhr_zurueck_und_das_lebenszeichen(hass: HomeAssistant, db, freezer, sprung: int, stand: int, soll: int, offen: list) -> None:  # noqa: F811
    """stand: Bis wohin gemeldet war, in Sekunden nach dem alten Jetzt; soll: danach, in Sekunden nach dem neuen; offen: noch zu melden."""
    s = await _s(hass, db)
    s._uhr_pruefen()
    alt = dt_util.utcnow()
    s._lebend_bis = alt + stand * SEK
    freezer.tick(sprung)
    s._uhr_pruefen()
    assert (s._lebend_bis - dt_util.utcnow()).total_seconds() == soll
    assert s._lebend_frueher == [(alt + a * SEK, alt + b * SEK) for a, b in offen]
    s._lebend_frueher = []


@pytest.mark.parametrize(("stand", "davor", "danach", "soll", "offen"), [
    (0, [], [2], -2, []),                           # der erste Wert nach der neuen Uhr kam zwei Sekunden vor dem Takt
    (0, [3, 1], [], 0, [(0, 3.001)]),               # der letzte nach der alten, drei Sekunden nach dem Takt davor
    (-40, [3], [2], -2, [(-40, 3.001)]),
    (45, [], [2], 45, []),                          # Startsperre: was darin geschieht, zählt nicht
    (-4000, [3], [2], -2, [(-4000, 3.001)]),
])
async def test_uhr_zurueck_mit_werten_seit_dem_letzten_takt(hass: HomeAssistant, db, freezer, stand, davor, danach, soll, offen) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_INTERVAL: 5})
    s._uhr_pruefen()
    alt = dt_util.utcnow()
    s._lebend_bis = alt + stand * SEK
    freezer.tick(-3600)
    jetzt = dt_util.utcnow()
    z = lambda t: Zeile(t, "sensor.a", 1.0, None, None, None, "mittel", None)  # noqa: E731
    s.puffer = [*(z(alt + x * SEK) for x in davor), *(z(jetzt - x * SEK) for x in danach)]
    s._uhr_pruefen()
    assert (s._lebend_bis - jetzt).total_seconds() == soll
    assert s._lebend_frueher == [(alt + a * SEK, alt + b * SEK) for a, b in offen]
    s._lebend_frueher, s.puffer = [], []


async def test_uhr_zurueck_im_ausfall_mit_luecken(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    """Vor zwei Stunden ging der db-server weg, dazwischen stand HA still und Werte wurden verworfen: Gemeldet wird später nur, was da ist."""
    s = await _s(hass, db)
    s._uhr_pruefen()
    um = lambda m: alt - timedelta(minutes=m)  # noqa: E731
    alt = dt_util.utcnow()
    s._lebend_bis, s._stillstand, s._verworfen_zeiten = um(120), [(um(60), um(50))], [(um(100), um(90))]
    s._lebend_frueher = [(um(200), um(190))]
    freezer.tick(-86400)
    s._uhr_pruefen()
    assert s._lebend_frueher == [(um(200), um(190)), (um(120), um(100)), (um(90), um(60)), (um(50), um(0))]
    assert s._stillstand == s._verworfen_zeiten == [] and s._lebend_bis == dt_util.utcnow()
    s._lebend_frueher = []


async def test_uhr_zurueck_alte_luecken_reichen_nicht_in_die_zukunft(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._uhr_pruefen()
    t = dt_util.utcnow()
    neu = t - timedelta(hours=1)
    s._stillstand = [(t - timedelta(hours=3), t - timedelta(hours=2)), (t - timedelta(hours=2), t), (t - 5 * SEK, t)]
    s._verworfen_zeiten = [(t - timedelta(minutes=90), t - timedelta(minutes=30)), (neu, t)]
    freezer.tick(-3600)
    s._uhr_pruefen()
    assert s._stillstand == [(t - timedelta(hours=3), t - timedelta(hours=2)), (t - timedelta(hours=2), neu)]
    assert s._verworfen_zeiten == [(t - timedelta(minutes=90), neu)]
    s._stillstand, s._verworfen_zeiten = [], []


async def test_uhr_ging_beim_start_vor(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    """HA startet mit einer Uhr, die eine Stunde vorgeht (Rechneruhr in Ortszeit), nach drei Minuten wird sie berichtigt. Ab dann muss
    wieder jede Minute ein Lebenszeichen kommen – vorher erst, als die Uhr die falsche Zeit wieder erreichte."""
    s = await _s(hass, db)
    db.lebenszeichen = AsyncMock()
    s._lebend_bis = s._lebenszeichen_zuletzt = dt_util.utcnow()

    async def laufen(sekunden: int) -> list:
        db.lebenszeichen.reset_mock()
        for _ in range(sekunden // 5):
            freezer.tick(5)
            await s._takt(dt_util.utcnow())
        return [c.args for c in db.lebenszeichen.await_args_list]

    assert len(await laufen(180)) == 3
    freezer.tick(-3600)
    berichtigt = dt_util.utcnow()
    zeichen = await laufen(300)
    assert len(zeichen) == 4 and zeichen[0][0] == berichtigt + 5 * SEK and zeichen[-1][1] <= dt_util.utcnow()
    assert all(b == c for (_a, b), (c, _d) in zip(zeichen, zeichen[1:])), "lückenlos aneinander"


async def test_uhr_berichtigt_kurz_vor_dem_start(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    """Berichtigt zwischen dem letzten Takt und „HA ist gestartet“: Die Startsperre rechnet schon mit der richtigen Uhr und darf im
    nächsten Takt nicht mitwandern (sie wäre sofort vorbei, und wer noch ungültig ist, stünde seit einer Stunde in der Liste)."""
    s = await _s(hass, db, startsperre=60)
    await s._takt(dt_util.utcnow())
    freezer.tick(-3600)
    await s._ha_gestartet(hass)
    ende = dt_util.utcnow() + 60 * SEK
    assert s._start_bis == ende and s._lebend_bis == ende
    freezer.tick(5)
    await s._takt(dt_util.utcnow())
    assert s._start_bis == ende and s._in_startsperre()
    s._sperre_ende()
    s._sperre_ende = None
