"""0.1.65: „Zu keiner Uhrzeit erlaubt“ gegen das Ausprobieren aller Uhrzeiten (Lücken gefunden mit tests_extern/mutation).

Davon hängt ab, ob ein laufender Ausfall beendet oder nur fürs Zeitfenster angehalten wird und ob ein Wert zum Fensterende
nachgeholt wird. Der Vergleich kennt den Weg des Codes nicht: Er lässt jedes Zeitfenster einmal offen und einmal zu sein.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import product
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.logik import WAS_ENTITAET, WAS_FEHLER, Profil, profil_entscheiden
from schreiber_teile import im_schreiber

from test_profile_0129 import FENSTER_JETZT, FENSTER_VORBEI, P, _db, _einrichten, _liefern, _zeilen

E = "sensor.x"
FENSTER = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "08:00"}, "ende": {"bezug": "uhr", "zeit": "09:00"}}


def _profil(nr: int, art: str, was: str, fenster: bool, dauer: int) -> Profil:
    return Profil.aus_dict(P(id=f"p{nr}", name=f"P{nr}", prio=10 * (nr + 1), art=art, was=was, mindestdauer=dauer, ziele=[E],
                             wann=FENSTER if fenster else {"typ": "immer"}))


ARTEN = [("sperre", WAS_FEHLER, 0), ("sperre", WAS_FEHLER, 10), ("freigabe", WAS_FEHLER, 0),
         ("sperre", WAS_ENTITAET, 0), ("freigabe", WAS_ENTITAET, 0)]
VORLAGEN = [(a, w, f, d) for a, w, d in ARTEN for f in (False, True)]


def _zu_irgendeiner_zeit(was: str, immer: list, nie: list, profile: list[Profil], sonst: bool) -> bool:
    mit_fenster = [p.id for p in profile if p.zeitabhaengig]
    for offen in product((False, True), repeat=len(mit_fenster)):
        an = {i for i, o in zip(mit_fenster, offen, strict=True) if o}
        e = profil_entscheiden(E, was, immer, nie, profile, lambda p, an=an: not p.zeitabhaengig or p.id in an)
        if e.erlaubt or (e.erlaubt is None and sonst):
            return True
    return False


@pytest.mark.parametrize("beta", [False, True])
async def test_nie_erlaubt_heisst_zu_keiner_uhrzeit(hass: HomeAssistant, beta: bool) -> None:
    """Alle Listen aus höchstens drei Profilen, mit und ohne „Immer/Nie senden“, Ausnahme und Label."""
    entry = await _einrichten(hass, _db())
    s = entry.runtime_data.schreiber
    folgen = [[], *([v] for v in VORLAGEN), *map(list, product(VORLAGEN, repeat=2)), *map(list, product(VORLAGEN, repeat=3))]
    faelle = 0
    with im_schreiber("BETA", beta):
        for folge in folgen:
            profile = [_profil(i, *v) for i, v in enumerate(folge)]
            kurz = len(folge) < 3
            for immer, nie, sonst, label in product(([], [E]) if kurz else ([],), ([], [E]) if kurz else ([],), (False, True),
                                                    (False, True) if beta else (True,)):
                s.profile, s._immer, s._nie = profile, immer, nie
                s._profil_treffer.clear()
                with (patch.object(s, "_ausgenommen", return_value=not sonst), patch.object(s, "soll_speichern", return_value=sonst),
                      patch.object(s, "_beta_erlaubt", side_effect=lambda _e, regeln, label=label: label and regeln())):
                    for was in (WAS_ENTITAET, WAS_FEHLER):
                        soll = not _zu_irgendeiner_zeit(was, immer, nie, profile, sonst)
                        if was == WAS_ENTITAET and not label:
                            soll = True         # ohne Test-Label ist die Entität in der Beta nie dabei
                        ist = s._nie_erlaubt(E, was)
                        assert ist is soll, (was, folge, immer, nie, sonst, label)
                        faelle += 1
    assert faelle > (8000 if beta else 4000)


async def test_treffer_werden_gemerkt_und_nicht_endlos(hass: HomeAssistant) -> None:
    entry = await _einrichten(hass, _db(), nie_senden=["sensor.a*"], profile=[P(ziele=["sensor.b*"])])
    s = entry.runtime_data.schreiber
    s._profil_treffer.clear()
    erste = s._treffer("sensor.a1")
    assert s._treffer("sensor.a1") is erste and list(s._profil_treffer) == ["sensor.a1"]
    s._profil_treffer.update({f"sensor.z{i}": erste for i in range(20_000)})
    s._treffer("sensor.b1")
    assert list(s._profil_treffer) == ["sensor.b1"], "zu viele: von vorn, die neue ist dabei"


async def test_nur_immer_senden_reicht_ohne_profile(hass: HomeAssistant) -> None:
    """„Immer senden“ gilt auch, wenn es kein einziges Profil und kein „Nie senden“ gibt."""
    entry = await _einrichten(hass, _db(), standard="nichts", immer_senden=[E])
    s = entry.runtime_data.schreiber
    assert s.profil(E, WAS_ENTITAET).erlaubt is True and s.wird_geschrieben(E)
    assert s.profil("sensor.y", WAS_ENTITAET).erlaubt is None and not s.wird_geschrieben("sensor.y")


async def test_fenster_zum_gefragten_zeitpunkt(hass: HomeAssistant, freezer) -> None:
    """Der Import fragt nach früher, die Anzeige nach jetzt."""
    entry = await _einrichten(hass, _db(), profile=[P(was="entitaet", ziele=[E], wann=FENSTER_JETZT())])
    s = entry.runtime_data.schreiber
    p = s.profile[0]
    jetzt, frueher = dt_util.now(), dt_util.now() - timedelta(hours=3)
    assert s.profil(E, WAS_ENTITAET).erlaubt is False and s.profil(E, WAS_ENTITAET, dt_util.utcnow()).erlaubt is False
    assert s.profil(E, WAS_ENTITAET, dt_util.utcnow() - timedelta(hours=3)).erlaubt is None
    assert s.profil_aktiv(p) and s.profil_aktiv(p, jetzt) and not s.profil_aktiv(p, frueher)
    freezer.tick(timedelta(hours=3))
    assert not s.profil_aktiv(p) and s.profil_aktiv(p, jetzt)
    assert s.profil(E, WAS_ENTITAET).erlaubt is None


async def test_sonnenzeit_gemerkt_und_ortszeit(hass: HomeAssistant) -> None:
    entry = await _einrichten(hass, _db())
    s = entry.runtime_data.schreiber
    s._sonne.clear()
    tag = dt_util.now().date()
    with patch("custom_components.lzs.schreiber_profile.get_astral_event_date", return_value=dt_util.utcnow()) as frage:
        erste = s._sonnenzeit("sunrise", tag)
        assert erste == dt_util.utcnow() or erste is not None
        assert erste.tzinfo == dt_util.now().tzinfo, "Ortszeit, nicht UTC"
        assert s._sonnenzeit("sunrise", tag) is erste and frage.call_count == 1
        frage.return_value = None           # am Polarkreis: an diesem Tag geht die Sonne nicht auf
        assert s._sonnenzeit("sunrise", tag + timedelta(days=1)) is None and frage.call_count == 2
        frage.return_value = dt_util.utcnow()
        for i in range(2, 70):
            s._sonnenzeit("sunrise", tag + timedelta(days=i))
        assert 1 <= len(s._sonne) <= 61 and ("sunrise", tag + timedelta(days=69)) in s._sonne


# ------------------------------------------------------------------ Wann ein Wert zum Fensterende nachgeholt wird

@pytest.mark.parametrize(("fall", "optionen", "zaehlt", "gemerkt"), [
    ("gerade im Sperrfenster", {"profile": [P(was="entitaet", ziele=[E], wann=FENSTER_JETZT)]}, 1, True),
    ("Sperrfenster vorbei", {"profile": [P(was="entitaet", ziele=[E], wann=FENSTER_VORBEI)]}, 0, False),
    ("dauerhaft gesperrt", {"profile": [P(was="entitaet", ziele=[E])]}, 0, False),
    ("nie senden", {"nie_senden": [E], "profile": [P(was="entitaet", ziele=[E], wann=FENSTER_JETZT)]}, 0, False),
    ("nur die Ausfälle gesperrt", {"profile": [P(was="fehler", ziele=[E], wann=FENSTER_JETZT)]}, 0, False),
    ("ausgeschlossen", {"exc_entities": [E]}, 0, False),
    ("ausgeschlossen, zu anderer Zeit freigegeben",
     {"exc_entities": [E], "profile": [P(art="freigabe", was="entitaet", ziele=[E], wann=FENSTER_VORBEI)]}, 0, True),
    ("ausgeschlossen, Freigabe nur für Attribute",
     {"exc_entities": [E], "profile": [P(art="freigabe", was="attribute", ziele=[E], wann=FENSTER_VORBEI)]}, 0, False),
    ("nie senden, zu anderer Zeit freigegeben",
     {"nie_senden": [E], "profile": [P(art="freigabe", was="entitaet", ziele=[E], wann=FENSTER_VORBEI)]}, 0, False),
])
async def test_was_zum_fensterende_nachgeholt_wird(hass: HomeAssistant, fall: str, optionen: dict, zaehlt: int, gemerkt: bool) -> None:
    db = _db()
    # Die Uhrzeiten erst hier ausrechnen: Beim Laden der Datei gilt noch eine andere Zeitzone als im Test
    optionen = {**optionen, "profile": [{**d, "wann": d["wann"]() if callable(d["wann"]) else d["wann"]} for d in optionen.get("profile", [])]}
    entry = await _einrichten(hass, db, **optionen)
    s = entry.runtime_data.schreiber
    for w in ("1", "2"):
        hass.states.async_set(E, w)
    await hass.async_block_till_done()
    assert (E in s._werte_gesperrt) is gemerkt, fall
    assert s.stats["werte_im_fenster"] == zaehlt, fall


async def test_profil_ohne_eintrag_in_der_liste(hass: HomeAssistant) -> None:
    """Der Name in der Entscheidung passt zu keinem Profil mehr: nichts merken, nicht scheitern."""
    entry = await _einrichten(hass, _db(), profile=[P(was="entitaet", ziele=["sensor.y"], wann=FENSTER_JETZT())])
    s = entry.runtime_data.schreiber
    with patch.object(s, "profil", return_value=SimpleNamespace(erlaubt=False, profil="weg", mindestdauer=0)):
        s._werte_im_fenster(E)
    # 0.1.67: Der Start übernimmt die Fehler-Ausnahmen aus der DB und wendet sie jetzt auch gleich an. Dabei merkt er nicht erfasste Entitäten vor
    assert E not in s._werte_gesperrt and s.stats["werte_im_fenster"] == 0


async def test_nach_dem_fenster_steht_der_wert_da(hass: HomeAssistant, freezer) -> None:
    """Zum Vergleich der ganze Weg: gesperrt, geändert, Fenster zu Ende, Wert mit dem Zeitpunkt des Fensterendes."""
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(was="entitaet", ziele=[E], wann=FENSTER_JETZT())])
    s = entry.runtime_data.schreiber
    hass.states.async_set(E, "7")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=61))
    s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)
    assert _zeilen(db, E) == [(dt_util.utcnow(), 7.0)]


# ------------------------------------------------------------------ Der Minutentakt

OFFEN, ZU = {}, {"profile": [P(ziele=[E], wann=FENSTER_JETZT)]}
WERTE_ZU = {"profile": [P(was="entitaet", ziele=[E], wann=FENSTER_JETZT)]}


async def _takt(hass, optionen: dict, zustand: str | None):
    optionen = {**optionen, "profile": [{**d, "wann": d["wann"]() if callable(d["wann"]) else d["wann"]} for d in optionen.get("profile", [])]}
    entry = await _einrichten(hass, _db(), **optionen)
    s = entry.runtime_data.schreiber
    if zustand is not None:
        hass.states.async_set(E, zustand)
        await hass.async_block_till_done()
    s.puffer.clear()
    s.fehler.vergessen(E)
    s._werte_gesperrt.clear()
    s._fehler_unterdrueckt.clear()
    return s


@pytest.mark.parametrize(("fall", "optionen", "zustand", "aendern", "bleibt", "zeilen"), [
    ("Sperre vorbei, noch weg", OFFEN, "unavailable", {}, False, [2.0]),
    ("Sperre vorbei, wieder da", OFFEN, "5", {}, False, []),
    ("Sperre vorbei, gibt es nicht mehr", OFFEN, None, {}, False, []),
    ("noch gesperrt", ZU, "unavailable", {}, True, []),
    ("Sperre eben entfernt", OFFEN, "unavailable", {"_karenz": {E: 1e12}}, True, []),
    ("Startsperre", OFFEN, "unavailable", {"_gestartet": False}, True, []),
    ("Ausfälle werden nicht erfasst", {"fehler_entitaeten": False}, "unavailable", {}, True, []),
    ("der db-server kennt noch keine Ausfälle", OFFEN, "unavailable", {"mit_fehler": False}, True, []),
])
async def test_minutentakt_ausfaelle(hass: HomeAssistant, freezer, fall, optionen, zustand, aendern, bleibt, zeilen) -> None:
    s = await _takt(hass, optionen, zustand)
    s._fehler_unterdrueckt[E] = None
    for k, v in aendern.items():
        setattr(s.db if k == "mit_fehler" else s, k, v)
    freezer.tick(60)
    s._profil_minute(dt_util.utcnow())
    assert (E in s._fehler_unterdrueckt) is bleibt, fall
    assert [(z.zeit, z.wert_num) for z in s.puffer] == [(dt_util.utcnow(), w) for w in zeilen], "ab jetzt, nicht rückwirkend"
    assert bleibt or E not in s._karenz
    s._gestartet = True


async def test_minutentakt_wartezeit_vorbei(hass: HomeAssistant) -> None:
    s = await _takt(hass, OFFEN, "unavailable")
    s._fehler_unterdrueckt[E] = None
    s._karenz[E] = hass.loop.time() - 1
    s._profil_minute(dt_util.utcnow())
    assert [z.wert_num for z in s.puffer] == [2.0] and s._karenz == {} and s._fehler_unterdrueckt == {}


@pytest.mark.parametrize(("fall", "optionen", "zustand", "aendern", "bleibt", "zeilen"), [
    ("Sperre vorbei", OFFEN, "5", {}, False, [(E, 5.0)]),
    ("Sperre vorbei, ist weg", OFFEN, "unavailable", {}, False, [(E + "#f1g", 2.0)]),
    ("Sperre vorbei, gibt es nicht mehr", OFFEN, None, {}, False, []),
    ("noch gesperrt", WERTE_ZU, "5", {}, True, []),
    ("nie mehr gespeichert", {"nie_senden": [E]}, "5", {}, False, []),
    ("Startsperre, ist weg", OFFEN, "unavailable", {"_gestartet": False}, True, []),
    ("Startsperre, ist da", OFFEN, "5", {"_gestartet": False}, False, [(E, 5.0)]),
    ("Startsperre, gibt es nicht", OFFEN, None, {"_gestartet": False}, False, []),
])
async def test_minutentakt_werte(hass: HomeAssistant, freezer, fall, optionen, zustand, aendern, bleibt, zeilen) -> None:
    s = await _takt(hass, optionen, zustand)
    s._werte_gesperrt[E] = "p"
    for k, v in aendern.items():
        setattr(s, k, v)
    freezer.tick(60)
    s._profil_minute(dt_util.utcnow())
    assert (E in s._werte_gesperrt) is bleibt, fall
    assert [(z.zeit, z.entity_id, z.wert_num) for z in s.puffer] == [(dt_util.utcnow(), *z) for z in zeilen]
    s._gestartet = True


async def test_minutentakt_zaehlt_neu(hass: HomeAssistant, freezer) -> None:
    """Die Anzeige rechnet neu, wenn ein Fenster beginnt oder endet, und sonst alle fünf Minuten."""
    entry = await _einrichten(hass, _db(), profile=[P(was="entitaet", ziele=[E], wann=FENSTER_JETZT())])
    s = entry.runtime_data.schreiber
    s._profil_aktiv = s._aktive_profile()
    assert s._profil_aktiv == {"p"}
    freezer.move_to(dt_util.utcnow().replace(minute=1, second=0, microsecond=0) + timedelta(hours=0))
    s._profil_aktiv = s._aktive_profile()
    with patch.object(s, "vorschau_aktualisieren") as zaehlen:
        for minute, soll in ((1, 0), (4, 0), (5, 1), (6, 1), (10, 2)):
            s._profil_minute(dt_util.utcnow().replace(minute=minute))
            assert zaehlen.call_count == soll, minute
        s._profil_aktiv = frozenset({"anderes"})
        s._profil_minute(dt_util.utcnow().replace(minute=11))
        assert zaehlen.call_count == 3 and s._profil_aktiv == s._aktive_profile()
        s._profil_minute(dt_util.utcnow().replace(minute=12))
        assert zaehlen.call_count == 3, "nur einmal je Wechsel"


async def test_minutentakt_ruht_beim_herunterfahren(hass: HomeAssistant) -> None:
    s = await _takt(hass, OFFEN, "unavailable")
    s._fehler_unterdrueckt[E] = None
    hass.set_state(CoreState.stopping)
    s._profil_minute(dt_util.utcnow())
    hass.set_state(CoreState.running)
    assert s.puffer == [] and E in s._fehler_unterdrueckt


# ------------------------------------------------------------------ Anzeige

async def test_anzeige_der_profile(hass: HomeAssistant) -> None:
    entry = await _einrichten(hass, _db(), profile=[
        P(id="b", name="Jetzt", prio=20, was="entitaet", ziele=[E], wann=FENSTER_JETZT()),
        P(id="a", name="Vorbei", prio=3, ziele=[E], wann=FENSTER_VORBEI())])
    s = entry.runtime_data.schreiber
    s.opt = {**s.opt, "profile": [*s.opt["profile"], {**P(id="kaputt", name="Kaputt", ziele=["Unsinn!"]), "prio": "x"}]}
    for w in ("1", "2", "3"):
        hass.states.async_set(E, w)
    await hass.async_block_till_done()
    s.vorschau_aktualisieren()
    a, b, kaputt = s.profile_anzeige()
    assert [(x["id"], x["gueltig"], x["aktiv"], x["treffer"]) for x in (a, b, kaputt)] == [("a", True, False, 1), ("b", True, True, 1), ("kaputt", False, False, 0)]
    assert kaputt["kurz"].startswith("ungültig") and not a["kurz"].startswith("ungültig")
    assert b["zaehler"] == {"werte_gesperrt": 3} and a["zaehler"] == {}


async def test_ziel_pruefen_ohne_eigene(hass: HomeAssistant) -> None:
    entry = await _einrichten(hass, _db())
    s = entry.runtime_data.schreiber
    hass.states.async_set(E, "1")
    with patch("custom_components.lzs.schreiber_profile.ziel_pruefen") as frage:
        s.ziel_pruefen("sensor.*", None, None)
    alle = frage.call_args.args[5]
    assert E in alle and not any(s.eigene_entitaet(e) for e in alle) and len(alle) < len(hass.states.async_entity_ids())
