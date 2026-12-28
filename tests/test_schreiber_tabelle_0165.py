"""0.1.65: Kern des Schreibers als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation): geänderte Einstellungen, Beta
ein- und ausgeschaltet, Start mit Geretteten, letzter Versuch beim Beenden und die Zählung im Sensor „Puffer“.
"""

from __future__ import annotations

import ast
import asyncio
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.lzs import schreiber as modul
from custom_components.lzs.const import (
    DEFAULT_OPTIONS,
    OPT_ART_LETZTER,
    OPT_ART_MITTEL,
    OPT_BETA_ACTIVE,
    OPT_FEHLER_AUSNAHMEN,
    OPT_INTERVAL,
    OPT_NOTFALL_FREI,
    OPT_PROFILE,
    SIGNAL_STATS,
)
from custom_components.lzs.db import Lieferung
from custom_components.lzs.schreiber import Schreiber
from custom_components.lzs.schreiber_zeile import Zeile
from schreiber_teile import im_schreiber

from test_integration import FalscheDB, _einrichten
from test_integration import db  # noqa: F401  (Fixture)
from test_profile_0129 import P

E = "sensor.a"
SEK = timedelta(seconds=1)


@pytest.fixture(autouse=True)
def _uhr_steht(freezer):
    """Alles in einem Augenblick."""


async def _s(hass, db, **optionen):
    entry = await _einrichten(hass, db, **optionen)
    s = entry.runtime_data.schreiber
    s.abmelden()
    return s


def _z(vor: float = 5, wert: float = 1.0, eid: str = E) -> Zeile:
    return Zeile(dt_util.utcnow() - vor * SEK, eid, wert, None, None, None, "mittel", None)


def _lief(n: int = 1) -> Lieferung:
    return Lieferung([(dt_util.utcnow() - (60 + i) * SEK, 1, float(i), None, None) for i in range(n)])


# ------------------------------------------------------------------ Anzeige

async def test_was_im_puffer_zaehlt(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Jede wartende Zeile einmal, egal, wo sie gerade steht."""
    s = await _s(hass, db)
    s.puffer, s._in_arbeit, s._zurueck, s._verworfen_stand = [_z()] * 1, [_z()] * 2, [_z()] * 4, {i: _z() for i in range(8)}
    s.nachliefern = [_lief(16), _lief(32)]
    s.offen = _lief(64)
    await s.warteschlange.ablegen([_z()] * 128)
    assert s.puffer_laenge == 255
    s._offen_paket = s.warteschlange.pakete[0]
    assert s.puffer_laenge == 255 - 64, "aus einem Paket: zählt dort schon"
    s._offen_paket, s.offen = None, s.nachliefern[0]
    assert s.puffer_laenge == 255 - 64, "ist eine der Nachlieferungen"
    s.offen, s.quarantaene = None, [_lief(3), _lief(4)]
    assert s.puffer_laenge == 255 - 64 and s.quarantaene_zeilen == 7
    s.puffer, s._in_arbeit, s._zurueck, s._verworfen_stand, s.nachliefern, s.quarantaene = [], [], [], {}, [], []
    s.warteschlange.pakete.clear()
    assert s.puffer_laenge == s.quarantaene_zeilen == 0


async def test_fehler_im_sensor_und_im_log(hass: HomeAssistant, db, caplog) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.fehler_log.clear()
    caplog.clear()
    s._fehler("laut")
    s._fehler("leise", laut=False)
    assert s.stats["letzter_fehler"] == "leise" and [x.split(" ", 1)[1] for x in s.fehler_log] == ["laut", "leise"]
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == ["laut"]


def test_frisch_angelegt(hass: HomeAssistant) -> None:
    """Noch nichts gemeldet, noch nichts gewollt, noch nichts gestartet. Nur was in die Datenbank gespiegelt wird, steht aus."""
    s = Schreiber(hass, FalscheDB(), {**DEFAULT_OPTIONS}, "neu")
    ja = {n for n, w in vars(s).items() if w is True}
    assert ja == {"_ausnahmen_offen", "_notfall_offen"}
    assert not s._timer and not s._minute and s.puffer_laenge == 0 and s.schema_stand["status"] == "ok" and s.schema_sperre is None


def test_alle_felder_sind_von_anfang_an_da(hass: HomeAssistant) -> None:
    """Der Schreiber ist auf mehrere Dateien verteilt, seine Felder legt nur __init__ an. Fehlte dort eines, bräche ein seltener Weg
    mit AttributeError ab, je nachdem, was vorher lief."""
    s = Schreiber(hass, FalscheDB(), {**DEFAULT_OPTIONS}, "neu")
    ordner = Path(modul.__file__).parent
    benutzt = {n.attr: f"{datei.name}:{n.lineno}" for datei in sorted(ordner.glob("schreiber*.py")) for klasse in ast.parse(datei.read_text(encoding="utf-8")).body
               if isinstance(klasse, ast.ClassDef) and (klasse.name == "Schreiber" or klasse.name.endswith("Teil"))
               for n in ast.walk(klasse) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self"}
    assert len(benutzt) > 200 and {wo for name, wo in benutzt.items() if not (name in vars(s) or hasattr(type(s), name))} == set()


async def test_woran_er_haengt(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    """Jedes Ereignis kommt da an, wo es hingehört, und nach dem Abmelden nirgends mehr."""
    rufe: list[str] = []

    def merken(name: str):
        def ruf(_s, *_a):
            rufe.append(name)
        return ruf

    def spaeter(name: str):
        async def ruf(_s, *_a):
            rufe.append(name)
        return ruf

    asynchron = ("_takt", "_beim_beenden")
    namen = ("_ereignis", "_entity_registry_geaendert", "_device_registry_geaendert", "_profil_minute", *asynchron)
    with ExitStack() as stapel:
        for n in namen:
            stapel.enter_context(patch.object(Schreiber, n, callback(merken(n)) if n not in asynchron else spaeter(n)))
        entry = await _einrichten(hass, db)
        s = entry.runtime_data.schreiber
        rufe.clear()
        for ab in (False, True):
            if ab:
                s.abmelden()
                rufe.clear()
            for ereignis, daten, soll in ((EVENT_STATE_CHANGED, {}, "_ereignis"), (er.EVENT_ENTITY_REGISTRY_UPDATED, {}, "_entity_registry_geaendert"),
                                          (dr.EVENT_DEVICE_REGISTRY_UPDATED, {}, "_device_registry_geaendert"), (EVENT_HOMEASSISTANT_FINAL_WRITE, {}, "_beim_beenden")):
                hass.bus.async_fire_internal(ereignis, daten)
                await hass.async_block_till_done()
                assert rufe == ([] if ab else [soll])
                rufe.clear()
            freezer.move_to(dt_util.utcnow().replace(second=0, microsecond=0) + 120 * SEK)       # über den Takt und eine volle Minute hinaus
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            assert set(rufe) == (set() if ab else {"_takt", "_profil_minute"}), "Takt und volle Minute"
            rufe.clear()
        assert s._abgemeldet and s._abmelden == []


async def test_meldet_den_sensoren(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db)
    rufe: list = []
    ab = async_dispatcher_connect(hass, SIGNAL_STATS.format(s.entry_id), lambda: rufe.append(1))
    freezer.tick(7)
    s._melden()
    await hass.async_block_till_done()
    ab()
    assert rufe == [1] and s._zuletzt_gemeldet == dt_util.utcnow()


# ------------------------------------------------------------------ Einstellungen geändert

@pytest.mark.parametrize(("fall", "vorher", "nachher", "aus_db", "offen", "gewollt"), [
    ("nichts geändert", ["a.b"], ["a.b"], None, False, False),
    ("Ausnahme dazu", ["a.b"], ["a.b", "c.d"], None, True, True),
    ("eben aus der Datenbank übernommen", None, ["a.b"], ["a.b"], True, False),
    ("nach dem Übernehmen geändert", ["a.b"], [], ["a.b"], True, True),
])
async def test_ausnahmen_geaendert(hass: HomeAssistant, db, fall, vorher, nachher, aus_db, offen, gewollt) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.opt = {**s.opt, OPT_FEHLER_AUSNAHMEN: vorher}
    s._ausnahmen_offen, s._ausnahmen_gewollt, s._ausnahmen_aus_db, s._ausnahmen_naechster = False, False, aus_db, dt_util.utcnow()
    s.optionen_setzen({**s.opt, OPT_FEHLER_AUSNAHMEN: nachher})
    assert (s._ausnahmen_offen, s._ausnahmen_gewollt) == (offen, gewollt), fall
    assert (s._ausnahmen_naechster is None) is offen, "gleich, nicht erst nach der Wartezeit"


@pytest.mark.parametrize(("vorher", "nachher", "offen"), [(False, True, True), (True, False, True), (True, True, False), (None, False, False)])
async def test_notfall_api_umgeschaltet(hass: HomeAssistant, db, vorher, nachher, offen: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.opt = {**s.opt, OPT_NOTFALL_FREI: vorher}
    s._notfall_offen, s._notfall_gewollt, s._notfall_naechster, s._notfall_gemeldet = False, False, dt_util.utcnow(), True
    s.optionen_setzen({**s.opt, OPT_NOTFALL_FREI: nachher})
    assert (s._notfall_offen, s._notfall_gewollt, s._notfall_naechster is None, not s._notfall_gemeldet) == (offen,) * 4


async def test_einstellungen_gelten_sofort(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_PROFILE: [P(id="a", ziele=[E]), P(id="b", ziele=[E])]})
    s.profil_zaehler = {"a": {"x": 1}, "b": {"x": 2}}
    s.fakten(E), s.soll_speichern(E), s.eigene_entitaet(E), s._treffer(E), s._ausgenommen(E)
    timer = s._timer = MagicMock()
    with patch("custom_components.lzs.schreiber.async_track_time_interval") as neu:
        s.optionen_setzen({**s.opt, OPT_PROFILE: [P(id="b", ziele=["sensor.b"])], OPT_INTERVAL: 17, "immer_senden": ["sensor.i", "Unsinn!"],
                           "nie_senden": ["sensor.n", "x y"], OPT_ART_LETZTER: [E], OPT_ART_MITTEL: ["sensor.m"], "ungueltig_modus": "null", "attribute_entitaeten": [E],
                           "exc_entities": ["sensor.weg"]})
        assert timer.call_count == 1 and neu.call_args.args[1:] == (s._takt, 17 * SEK) and s._timer is neu.return_value, "neuer Takt"
        s._timer = None
        s.optionen_setzen(s.opt)
        assert s._timer is None and neu.call_count == 1, "noch nicht gestartet: kein Takt"
    assert s.profil_zaehler == {"b": {"x": 2}} and (s._immer, s._nie) == (["sensor.i"], ["sensor.n"])
    assert s._profil_treffer == s._fakten == s._entscheidung == s._eigen == s._ausgenommen_cache == {}
    assert (s._art_letzter_ui, s._art_mittel_ui) == ({E}, {"sensor.m"})
    assert (s.modus.standard, s.attr_regeln.entitaeten, s.regeln.exc_entities, s._profil_aktiv) == ("null", {E}, {"sensor.weg"}, {"b"})


async def test_leere_einstellung_ist_keine(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    listen = [k for k, v in DEFAULT_OPTIONS.items() if isinstance(v, list)]
    s.optionen_setzen({**s.opt, **{k: None for k in listen}})
    assert len(listen) > 15 and (s.ungueltig, s.profile, s._immer, s._nie, s._art_letzter_ui, s._art_mittel_ui) == (frozenset(), [], [], [], frozenset(), frozenset())
    assert s.wird_geschrieben(E) and not s._ausgenommen(E)


@pytest.mark.parametrize(("fall", "neu", "gibt_weiter"), [
    ("anderes", {OPT_INTERVAL: 9}, 0), ("Art letzter", {OPT_ART_LETZTER: [E]}, 1), ("Art mittel", {OPT_ART_MITTEL: [E]}, 1)])
async def test_art_nur_weitergeben_wenn_geaendert(hass: HomeAssistant, db, fall, neu, gibt_weiter: int) -> None:  # noqa: F811
    s = await _s(hass, db)
    with patch.object(s, "_art_uebernehmen", AsyncMock()) as art, patch.object(s, "vorschau_aktualisieren") as zaehlen, patch.object(s, "_nach_aenderung") as danach:
        await s.optionen_anwenden({**s.opt, **neu})
    assert (art.await_count, zaehlen.call_count, danach.call_count) == (gibt_weiter, 1, 1), fall


# ------------------------------------------------------------------ Beta: Aufzeichnung ein- und ausschalten

@pytest.mark.parametrize(("fall", "vorher", "nachher", "gestartet", "sperre_vorbei", "uebernimmt"), [
    ("eingeschaltet", False, True, True, True, True), ("eingeschaltet, HA startet noch", False, True, False, False, True),
    ("war schon an", True, True, True, True, False), ("ausgeschaltet", True, False, True, True, False), ("bleibt aus", False, False, True, True, False)])
async def test_beta_eingeschaltet(hass: HomeAssistant, db, freezer, fall, vorher, nachher, gestartet, sperre_vorbei, uebernimmt) -> None:  # noqa: F811
    """Ab jetzt zeichnet sie auf: Davor war nichts lückenlos, und was für alle gilt, setzt sie."""
    s = await _s(hass, db)
    hass.states.async_set(E, "unavailable")
    hass.states.async_set("sensor.b", "5")
    with im_schreiber("BETA", True):
        s.opt = {**s.opt, OPT_BETA_ACTIVE: vorher, "beta_modus": "durchgehend", "fehler_entitaeten": True}
        assert s.passiv is not vorher
        alt = dt_util.utcnow()
        s._lebend_bis, s._sperre_vorbei, s._gestartet = alt, alt if sperre_vorbei else None, gestartet
        s._ausnahmen_offen = s._notfall_offen = s._startbestand_offen = s._fehler_verpasst = False
        s._ausnahmen_naechster = s._notfall_naechster = alt
        s._verpasst_ab = {}
        freezer.tick(3600)
        jetzt = dt_util.utcnow()
        with patch.object(s, "_art_uebernehmen", AsyncMock()) as art, patch.object(s, "_nicht_erfasst", return_value=(["x"], ["y"])) as vorstand, patch.object(s, "_nach_aenderung") as danach:
            await s.optionen_anwenden({**s.opt, OPT_BETA_ACTIVE: nachher})
        assert s._ausnahmen_offen is s._notfall_offen is uebernimmt and (s._ausnahmen_naechster is None) is (s._notfall_naechster is None) is uebernimmt, fall
        assert s._lebend_bis == (jetzt if uebernimmt else alt)
        assert s._startbestand_offen is s._fehler_verpasst is (uebernimmt and gestartet)
        assert s._sperre_vorbei == ((jetzt if uebernimmt and gestartet else alt) if sperre_vorbei else None)
        assert art.await_count == uebernimmt and s._verpasst_ab == ({E: jetzt} if uebernimmt else {}), "laufende Ausfälle zählen ab jetzt"
        assert vorstand.call_count == (0 if not vorher else 1) and danach.call_args.args == (([], []) if not vorher else (["x"], ["y"]))
    s._startbestand_offen = False


async def test_lebenszeichen_nie_zurueck(hass: HomeAssistant, db) -> None:  # noqa: F811
    """In der Startsperre liegt sein Anfang in der Zukunft. Das bleibt so, auch wenn die Aufzeichnung erst jetzt beginnt."""
    s = await _s(hass, db)
    with im_schreiber("BETA", True):
        for stand in (dt_util.utcnow() + 60 * SEK, None):
            s.opt, s._lebend_bis = {**s.opt, OPT_BETA_ACTIVE: False}, stand
            s.optionen_setzen({**s.opt, OPT_BETA_ACTIVE: True})
            assert s._lebend_bis == stand
    s._startbestand_offen = False


# ------------------------------------------------------------------ Letzter Versuch beim Beenden

@pytest.mark.parametrize(("fall", "leeren", "sichern", "ausstehend", "meldung"), [
    ("alles gut", None, None, False, None),
    ("nicht alles raus", None, None, True, "nicht ausgeliefert, gesichert für den nächsten Start"),
    ("Fehler beim Senden", ConnectionError("weg"), None, True, "Letzter Lieferversuch fehlgeschlagen"),
    ("hängt", TimeoutError(), None, True, "Letzter Lieferversuch nach"),
    ("Platte voll", None, OSError("voll"), True, "bis zu 1 noch nicht gelieferte Zeilen gehen verloren"),
    ("Platte voll, nichts offen", None, OSError("voll"), False, "Es stand nichts aus, verloren geht nichts"),
])
async def test_letzter_versuch(hass: HomeAssistant, db, caplog, fall, leeren, sichern, ausstehend, meldung) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.puffer, s._naechster_versuch, s._startbestand_offen = [_z()] if ausstehend else [], dt_util.utcnow() + 99 * SEK, True
    caplog.clear()
    with patch.object(s, "leeren", AsyncMock(side_effect=leeren)) as raus, patch.object(s, "_sichern", AsyncMock(side_effect=sichern)) as platte:
        await s._letzter_versuch()
        assert raus.await_args.kwargs == {"letzter": True} and platte.await_args.kwargs == {"mit_puffer": True}, "gesichert wird immer"
    assert s._naechster_versuch is None and s._startbestand_offen is False and s._beendet is True
    texte = [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR") and r.name.startswith("custom_components.lzs")]
    assert (texte == []) if meldung is None else any(meldung in t for t in texte), (fall, texte)
    assert any(r.levelname == "ERROR" for r in caplog.records if r.name.startswith("custom_components.lzs")) is (sichern is not None and ausstehend)
    s.puffer, s._beendet = [], False


@pytest.mark.parametrize("platte", ["frei", "voll"])
@pytest.mark.parametrize("wo", ["puffer", "_in_arbeit", "_verworfen_stand", "offen", "nachliefern", None])
async def test_letzter_versuch_nennt_was_aussteht(hass: HomeAssistant, db, caplog, platte: str, wo) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.quarantaene = [_lief(2)] if wo else []
    if wo:
        setattr(s, wo, {"puffer": [_z()], "_in_arbeit": [_z()], "_verworfen_stand": {E: _z()}, "offen": _lief(1), "nachliefern": [_lief(1)]}[wo])
    caplog.clear()
    with patch.object(s, "leeren", AsyncMock()), patch.object(s, "_sichern", AsyncMock(side_effect=OSError("voll") if platte == "voll" else None)):
        await s._letzter_versuch()
    texte = [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR") and r.name.startswith("custom_components.lzs")]
    if platte == "frei":
        assert texte == (["1 Zeilen nicht ausgeliefert, gesichert für den nächsten Start"] if wo else [])
    else:
        assert len(texte) == 1 and ("bis zu 3 noch nicht gelieferte Zeilen" if wo else "verloren geht nichts") in texte[0], "samt Quarantäne: Auch die steht dann nirgends"
    s.puffer, s._in_arbeit, s._verworfen_stand, s.offen, s.nachliefern, s.quarantaene, s._beendet = [], [], {}, None, [], [], False


@pytest.mark.parametrize("zuerst", ["_beim_beenden", "stoppen"])
async def test_beenden_loest_alles(hass: HomeAssistant, db, zuerst: str) -> None:  # noqa: F811
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    teile = {n: MagicMock() for n in ("_timer", "_minute", "_vorschau_spaeter", "_sperre_ende")}
    echte = {n: getattr(s, n) for n in teile}
    for n, m in teile.items():
        setattr(s, n, m)
    hoerer = [MagicMock(), MagicMock()]
    alt, s._abmelden[:] = list(s._abmelden), hoerer
    s.logbuch = SimpleNamespace(stoppen=AsyncMock(side_effect=RuntimeError("egal")))
    folge = []
    with patch.object(s, "_letzter_versuch", AsyncMock(side_effect=lambda: folge.append("versuch"))), patch.object(s, "_fehler_faellig", side_effect=lambda: folge.append("faellig")):
        for weg in (zuerst, "stoppen" if zuerst == "_beim_beenden" else "_beim_beenden"):
            await (s.stoppen() if weg == "stoppen" else s._beim_beenden(None))
            assert folge == ["faellig", "versuch"]
            assert [m.call_count for m in (*teile.values(), *hoerer)] == [1] * 6, "gelöst, bevor der letzte Versuch beginnt"
            folge.clear()
        assert s.logbuch.stoppen.await_count == 1
    assert [m.call_count for m in (*teile.values(), *hoerer)] == [1] * 6 and s._abgemeldet and s._abmelden == []
    assert [getattr(s, n) for n in teile] == [None] * 4, "ein zweites Mal geschieht nichts"
    s.logbuch = None
    for ab in (*alt, *(e for e in echte.values() if e is not None)):
        ab()


# ------------------------------------------------------------------ Start mit dem, was beim letzten Beenden übrig blieb

@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("platte", ["frei", "voll"])
async def test_start_mit_gerettetem(hass: HomeAssistant, freezer, offline: bool, platte: str) -> None:
    """Puffer, offene und Nachlieferungen kommen mit fester Kennung zurück – mit und ohne db-server, auch bei voller Platte."""
    db = FalscheDB()  # noqa: F811
    s = await _s(hass, db)
    s.puffer, s.nachliefern, s.offen = [], [], None
    nach, offen, rest = _lief(2), _lief(3), [_z(9, 1.0), _z(8, 2.0)]
    stand = {"lieferungen": [_lief(1)], "nachliefern": [nach], "offen": [offen], "puffer": rest, "lebend": [], "ziel": None}
    voll = OSError("voll") if platte == "voll" else None
    with (patch.object(s, "_gespeichertes_lesen", AsyncMock(return_value=stand)), patch.object(s, "_sichern", AsyncMock(side_effect=voll)) as sichern,
          patch.object(s, "_art_uebernehmen", AsyncMock()) as art, patch.object(s.warteschlange, "laden", AsyncMock(return_value=0)),
          patch.object(s, "leeren", AsyncMock()), patch("custom_components.lzs.warteschlange._paket_schreiben", side_effect=voll, return_value=100)):
        await s.starten("weg" if offline else None)
    s.abmelden()
    assert len(s.quarantaene) == 1 and s.nachliefern[:2] == [nach, offen] and s.stats["wiederhergestellt"] == (7 if platte == "frei" or not offline else 5)
    assert sichern.await_args.kwargs == {"mit_puffer": offline} and bool(art.await_count) is not offline
    if not offline:
        assert s.puffer == [] and s.offen is None and [d[2] for d in s.nachliefern[2].datensaetze] == [1.0, 2.0]
        assert s.nachliefern[2].id == s._rest[0], "feste Kennung"
    elif platte == "frei":
        assert s.puffer == [] and [z.wert_num for z in s.warteschlange.pakete[0].zeilen] == [1.0, 2.0] and s._rest is None
    else:
        assert s.puffer == rest and s._rest[1] == rest and s.warteschlange.pakete == [], "bleibt lose, aber als eigener Rest erkennbar"
    assert s.offline is offline and (s.schema_stand["status"] == "offline") is offline and (s._fehler_in_folge > 0) is offline
    s.puffer, s.nachliefern, s.quarantaene, s._rest, s.offline, s._fehler_in_folge = [], [], [], None, False, 0
    s.warteschlange.pakete.clear()


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("nur_offen", [False, True])
async def test_start_ohne_puffer(hass: HomeAssistant, db, offline: bool, nur_offen: bool) -> None:  # noqa: F811
    """Ohne db-server wird er nicht gefragt. Ohne Gerettetes entsteht weder ein leeres Paket noch eine neue Sicherung."""
    s = await _s(hass, db)
    s._register, s._art_fest, s._alias, lief = {}, set(), {}, _lief()
    stand = {"lieferungen": [], "nachliefern": [], "offen": [lief] if nur_offen else [], "puffer": [], "lebend": [], "ziel": None}
    with (patch.object(s, "_gespeichertes_lesen", AsyncMock(return_value=stand)), patch.object(s, "_sichern", AsyncMock()) as sichern, patch.object(s, "_art_uebernehmen", AsyncMock()) as art,
          patch.object(s, "leeren", AsyncMock()), patch.object(s, "vorschau_aktualisieren") as zaehlen, patch.object(s, "_ha_gestartet", AsyncMock()),
          patch.object(db, "register_laden", AsyncMock(return_value={E: (1, "mittel", None)})) as register, patch.object(db, "art_fest_laden", AsyncMock(return_value={E}), create=True),
          patch.object(db, "alias_laden", AsyncMock(return_value={"x": "y"}), create=True)):
        await s.starten("weg" if offline else None)
    s.abmelden()
    assert register.await_count == art.await_count == (not offline) and zaehlen.call_count == 1
    assert (s._register, s._art_fest, s._alias) == (({}, set(), {}) if offline else ({E: (1, "mittel", None)}, {E}, {"x": "y"}))
    assert s.warteschlange.pakete == [] and sichern.await_count == nur_offen and s.nachliefern == ([lief] if nur_offen else [])
    s.nachliefern, s.offline, s._fehler_in_folge = [], False, 0


async def test_start_register_weg(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Der db-server geht mitten im Start weg: Der Start scheitert, und Gespeichertes bleibt, wie es ist."""
    s = await _s(hass, db)
    stand = {"lieferungen": [], "nachliefern": [], "offen": [], "puffer": [_z()], "lebend": [], "ziel": None}
    with (patch.object(s, "_gespeichertes_lesen", AsyncMock(return_value=stand)), patch.object(s, "_sichern", AsyncMock()) as sichern,
          patch.object(s, "_datensaetze", AsyncMock(side_effect=ConnectionError("weg"))), pytest.raises(ConnectionError)):
        await s.starten()
    assert sichern.await_count == 0 and s._abmelden == []
    s.puffer, s._rest, s._fehler_in_folge = [], None, 0


async def test_start_rest_liegt_schon_als_paket_da(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Absturz nach dem Versiegeln: dieselben Zeilen stehen in der alten Sicherung und als Paket. Sie zählen einmal."""
    from custom_components.lzs.schreiber_zeile import _rest_id, _rest_id_039

    s = await _s(hass, db)
    rest = [_z(9, 1.0), _z(8, 2.0)]
    for kennung in (_rest_id(rest, s.entry_id), _rest_id_039(rest)):
        s.warteschlange.pakete.clear()
        await s.warteschlange.ablegen(rest, pid=kennung)
        stand = {"lieferungen": [], "nachliefern": [], "offen": [], "puffer": rest, "lebend": [], "ziel": None}
        with (patch.object(s, "_gespeichertes_lesen", AsyncMock(return_value=stand)), patch.object(s, "_sichern", AsyncMock()),
              patch.object(s.warteschlange, "laden", AsyncMock(return_value=2))):
            await s.starten("weg")
        s.abmelden()
        assert [p.id for p in s.warteschlange.pakete] == [kennung] and s.puffer == [] and s.stats["wiederhergestellt"] == 2
    s.warteschlange.pakete.clear()
    s.offline, s._fehler_in_folge = False, 0
    await asyncio.sleep(0)
    assert uuid.UUID(str(kennung)) == kennung
