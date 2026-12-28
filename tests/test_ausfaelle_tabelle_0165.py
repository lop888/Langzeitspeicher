"""0.1.65: Ein Ausfall Schritt für Schritt als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation): Mindestdauer,
Sperre, Ausnahme, Karenz – und der Abgleich der Ausnahmen mit der Datenbank.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import (
    FEHLER_AUSNAHMEN_WIEDERHOLEN_S,
    OPT_BETA_ACTIVE,
    OPT_BUFFER_MAX,
    OPT_FEHLER_AUSNAHMEN,
    OPT_FEHLER_ENTITAETEN,
)
from custom_components.lzs.logik import FEHLER_OK

from test_profile_0129 import FENSTER_JETZT, FENSTER_VORBEI, P, _db, _einrichten

E = "sensor.x"
UNBEKANNT, WEG = 1, 2


async def _s(hass, profile=(), **optionen):
    profile = [{**d, "wann": d["wann"]() if callable(d["wann"]) else d["wann"]} for d in profile]
    entry = await _einrichten(hass, _db(), profile=profile, **optionen)
    s = entry.runtime_data.schreiber
    s.puffer.clear()
    return s


def _st(vor: float = 0, wert: str = "unavailable") -> State:
    zeit = dt_util.utcnow() - timedelta(seconds=vor)
    return State(E, wert, last_changed=zeit, last_updated=zeit)


def _zeilen(s) -> list:
    """(Sekunden her, Code) der geschriebenen Ausfall-Zeilen."""
    jetzt = dt_util.utcnow()
    assert all(z.entity_id == "sensor.x#f1g" for z in s.puffer)
    return [(round((jetzt - z.zeit).total_seconds()), int(z.wert_num)) for z in s.puffer]


# ------------------------------------------------------------------ Mindestdauer

@pytest.mark.parametrize(("fall", "wieder_da_vor", "pause", "zeilen", "lang", "kurz"), [
    ("vor der Mindestdauer wieder da", 45, False, [], 0, 1),
    ("genau zur Mindestdauer wieder da", 40, False, [(100, WEG), (40, FEHLER_OK)], 1, 0),
    ("danach wieder da, der Takt war noch nicht dran", 20, False, [(100, WEG), (20, FEHLER_OK)], 1, 0),
    ("endet in der Pause: fällt immer weg", 20, True, [], 0, 1),
])
async def test_ende_eines_wartenden_ausfalls(hass: HomeAssistant, freezer, fall, wieder_da_vor, pause, zeilen, lang, kurz) -> None:
    s = await _s(hass, [P(id="kurz", mindestdauer=60, ziele=[E])])
    freezer.tick(timedelta(seconds=-100))
    assert s._fehler_melden(_st(), WEG) is False and s.puffer == [] and s._fehler_wartet[E][0] == WEG
    freezer.tick(timedelta(seconds=100))
    s._karenz[E] = hass.loop.time() + 999
    geschrieben = s._fehler_melden(_st(wieder_da_vor, "5"), FEHLER_OK, pause=pause)
    assert _zeilen(s) == zeilen and geschrieben is bool(zeilen), fall
    assert (s.stats["fehler_verzoegert"], s.stats["fehler_kurz_verworfen"]) == (lang, kurz)
    z = s.profil_zaehler.get("kurz", {})
    assert (z.get("fehler_lang", 0), z.get("fehler_kurz", 0)) == (lang, kurz)
    assert E not in s._fehler_wartet and E not in s._karenz, "wieder gültig: nichts bleibt vorgemerkt"


async def test_ende_mit_abweichender_zeit(hass: HomeAssistant, freezer) -> None:
    """zeit geht vor last_updated, beim Vergleich mit der Mindestdauer und in der Zeile."""
    s = await _s(hass, [P(mindestdauer=60, ziele=[E])])
    freezer.tick(timedelta(seconds=-100))
    s._fehler_melden(_st(50), WEG, zeit=dt_util.utcnow() - timedelta(seconds=7))
    freezer.tick(timedelta(seconds=100))
    assert s._fehler_melden(_st(90, "5"), FEHLER_OK, zeit=dt_util.utcnow() - timedelta(seconds=30)) is True
    assert _zeilen(s) == [(107, WEG), (30, FEHLER_OK)]


async def test_codewechsel_waehrend_der_mindestdauer(hass: HomeAssistant, freezer) -> None:
    s = await _s(hass, [P(id="kurz", mindestdauer=60, ziele=[E])])
    s._fehler_melden(_st(), UNBEKANNT)
    freezer.tick(timedelta(seconds=30))
    s._fehler_melden(_st(), WEG)
    s._fehler_faellig()
    assert s.puffer == []
    freezer.tick(timedelta(seconds=30))
    s._fehler_faellig()
    assert _zeilen(s) == [(60, WEG)] and s.stats["fehler_verzoegert"] == 1 and s.profil_zaehler["kurz"]["fehler_lang"] == 1
    # der Ausfall läuft und steht da: Ein weiterer Wechsel wartet nicht noch einmal
    assert s._fehler_melden(_st(), UNBEKANNT) is True and _zeilen(s)[-1] == (0, UNBEKANNT) and s._fehler_wartet == {}
    assert s._fehler_melden(_st(), UNBEKANNT) is False and len(s.puffer) == 2


async def test_mindestdauer_gilt_nicht_mehr(hass: HomeAssistant, freezer) -> None:
    s = await _s(hass, [P(mindestdauer=60, ziele=[E])])
    s._fehler_melden(_st(), UNBEKANNT)
    freezer.tick(timedelta(seconds=20))
    s.profile = []
    s._profil_treffer.clear()
    assert s._fehler_melden(_st(), WEG) is True
    assert _zeilen(s) == [(20, WEG)] and s._fehler_wartet == {}


# ------------------------------------------------------------------ Sperre

@pytest.mark.parametrize(("fall", "vorher", "zaehlt"), [("neu", None, 1), ("war gültig", FEHLER_OK, 1), ("Ausfall läuft schon", UNBEKANNT, 0)])
async def test_ausfall_in_der_sperre(hass: HomeAssistant, fall, vorher, zaehlt) -> None:
    s = await _s(hass, [P(id="nacht", ziele=[E], wann=FENSTER_JETZT)])
    if vorher is not None:
        s.fehler.laden(E, vorher)
    for code in (WEG, UNBEKANNT, WEG):
        assert s._fehler_melden(_st(), code) is False
    assert s.puffer == [] and s.fehler.code(E) == vorher, fall
    assert s._fehler_unterdrueckt == {E: "nacht"}
    assert s.stats["fehler_im_fenster"] == zaehlt and s.profil_zaehler.get("nacht", {}).get("fehler_gesperrt", 0) == zaehlt
    # wieder gültig: Das geht immer durch, ein offener wird geschlossen
    assert s._fehler_melden(_st(0, "5"), FEHLER_OK) is (vorher == UNBEKANNT)
    assert _zeilen(s) == ([(0, FEHLER_OK)] if vorher == UNBEKANNT else []) and s._fehler_unterdrueckt == {}


async def test_sperre_beginnt_waehrend_der_mindestdauer(hass: HomeAssistant) -> None:
    """Der wartende Ausfall merkt sich auch in der Sperre den letzten Code, geschrieben wird dort nichts."""
    s = await _s(hass, [P(id="kurz", prio=20, mindestdauer=60, ziele=[E])])
    s._fehler_melden(_st(), UNBEKANNT)
    s.profile = (await _profile(P(id="nacht", prio=10, ziele=[E], wann=FENSTER_JETZT()))) + s.profile
    s._profil_treffer.clear()
    assert s._fehler_melden(_st(), WEG) is False and s.puffer == []
    assert s._fehler_wartet[E][0] == WEG and s._fehler_unterdrueckt == {E: "nacht"}


async def _profile(*liste):
    from custom_components.lzs.logik import Profil

    return [Profil.aus_dict(d) for d in liste]


# ------------------------------------------------------------------ Ausnahme und Karenz

@pytest.mark.parametrize(("fall", "vorher", "wartet", "zeilen"), [
    ("nichts bekannt", None, False, []),
    ("war gültig", FEHLER_OK, False, []),
    ("Ausfall offen: einmal schließen", WEG, False, [(30, FEHLER_OK)]),
    ("Mindestdauer lief", None, True, []),
])
async def test_ausgenommen(hass: HomeAssistant, fall, vorher, wartet, zeilen) -> None:
    s = await _s(hass, **{OPT_FEHLER_AUSNAHMEN: [E]})
    if vorher is not None:
        s.fehler.laden(E, vorher)
    if wartet:
        s._fehler_wartet[E] = [WEG, dt_util.utcnow(), dt_util.utcnow(), None]
    assert s._fehler_melden(_st(30), WEG) is bool(zeilen), fall
    assert _zeilen(s) == zeilen and s.fehler.code(E) is None and s._fehler_wartet == {}
    assert s._fehler_melden(_st(30), WEG) is False and _zeilen(s) == zeilen, "danach vergessen"


async def test_ausgenommen_zeit_geht_vor(hass: HomeAssistant) -> None:
    s = await _s(hass, **{OPT_FEHLER_AUSNAHMEN: [E]})
    s.fehler.laden(E, WEG)
    assert s._fehler_melden(_st(30), WEG, zeit=dt_util.utcnow() - timedelta(seconds=12)) is True and _zeilen(s) == [(12, FEHLER_OK)]


async def test_ausgenommen_aber_zu_anderer_zeit_freigegeben(hass: HomeAssistant) -> None:
    """Wie ein Sperrfenster: Der laufende Ausfall bleibt, geschrieben wird erst im Fenster."""
    s = await _s(hass, [P(id="tag", art="freigabe", ziele=[E], wann=FENSTER_VORBEI)], **{OPT_FEHLER_AUSNAHMEN: [E]})
    s.fehler.laden(E, WEG)
    assert s._fehler_melden(_st(), UNBEKANNT) is False and s.puffer == [] and s.fehler.code(E) == WEG and E in s._fehler_unterdrueckt


async def test_karenz_haelt_neue_ausfaelle_zurueck(hass: HomeAssistant) -> None:
    s = await _s(hass)
    s._karenz[E] = hass.loop.time() + 60
    assert s._in_karenz(E) and s._fehler_melden(_st(), WEG) is False and s.puffer == []
    s._karenz[E] = hass.loop.time() - 1
    assert not s._in_karenz(E)
    s._karenz.clear()
    s._vor_registry = (set(), {E})          # Label eben geändert, die Auswertung kommt gleich
    assert s._in_karenz(E) and s._fehler_melden(_st(), WEG) is False
    s._vor_registry = ({E}, set())
    assert not s._in_karenz(E) and s._fehler_melden(_st(), WEG) is True and _zeilen(s) == [(0, WEG)]


async def test_ausnahmen_gemerkt_und_nicht_endlos(hass: HomeAssistant) -> None:
    s = await _s(hass, **{OPT_FEHLER_AUSNAHMEN: ["sensor.x*"]})
    with patch("custom_components.lzs.schreiber_ausfaelle.ausgeblendet", side_effect=lambda e, _m: e.startswith("sensor.x")) as frage:
        s._ausgenommen_cache.clear()
        assert [s._ausgenommen(e) for e in (E, E, "sensor.y", "sensor.y")] == [True, True, False, False] and frage.call_count == 2
        s._ausgenommen_cache.update({f"sensor.z{i}": False for i in range(10_000)})
        assert s._ausgenommen("sensor.x2") is True and s._ausgenommen_cache == {"sensor.x2": True}


@pytest.mark.parametrize(("fall", "optionen", "endet"), [
    ("weiter erfasst", {}, False),
    ("Ausfälle ganz aus", {OPT_FEHLER_ENTITAETEN: False}, True),
    ("Eintrag zeichnet nicht auf", {OPT_BETA_ACTIVE: False}, True),
    ("nie senden", {"nie_senden": [E]}, True),
    ("ausgeschlossen", {"exc_entities": [E]}, True),
    ("ausgenommen", {OPT_FEHLER_AUSNAHMEN: [E]}, True),
])
async def test_was_nicht_mehr_erfasst_wird_endet(hass: HomeAssistant, fall, optionen, endet) -> None:
    s = await _s(hass)
    s.opt = {**s.opt, **optionen}
    with (patch.object(type(s), "passiv", property(lambda _s: OPT_BETA_ACTIVE in optionen)),
          patch.object(s, "soll_speichern", side_effect=lambda e: e not in optionen.get("exc_entities", []))):
        s._nie, s._ausgenommen_cache = optionen.get("nie_senden", []), {}
        s._profil_treffer.clear()
        s.fehler.laden(E, WEG)
        for eid in (E, "sensor.x"):
            s._fehler_wartet[eid] = [WEG, dt_util.utcnow(), dt_util.utcnow(), None]
            s._fehler_unterdrueckt[eid] = None
        s._ausfaelle_ohne_aufzeichnung_schliessen()
        assert _zeilen(s) == ([(0, FEHLER_OK)] if endet else []), fall
        assert (E in s._fehler_wartet, E in s._fehler_unterdrueckt, s.fehler.offen(E)) == ((False,) * 3 if endet else (True,) * 3)
        s._ausfaelle_ohne_aufzeichnung_schliessen()
        assert len(s.puffer) == endet, "nur einmal"


async def test_eigene_entitaet_wird_nie_als_ausfall_gefuehrt(hass: HomeAssistant) -> None:
    s = await _s(hass)
    with patch.object(s, "eigene_entitaet", return_value=True), patch.object(s, "_nie_erlaubt", return_value=False):
        s.fehler.laden(E, WEG)
        s._ausfaelle_ohne_aufzeichnung_schliessen()
    assert _zeilen(s) == [(0, FEHLER_OK)]


# ------------------------------------------------------------------ Ausnahmen mit der Datenbank abgleichen

async def test_abgleich_schritt_fuer_schritt(hass: HomeAssistant, freezer, caplog) -> None:
    s = await _s(hass, **{OPT_FEHLER_AUSNAHMEN: ["sensor.a"]})
    s._ausnahmen_offen, s._ausnahmen_gewollt, s._ausnahmen_gemeldet = True, True, False
    spaeter = timedelta(seconds=FEHLER_AUSNAHMEN_WIEDERHOLEN_S)
    # 1. Funktion fehlt (SQL 843): einmal melden, später erneut
    s.db.mit_ausnahmen = False
    for _ in range(2):
        await s._ausnahmen_abgleichen()
        assert s._ausnahmen_offen and s._ausnahmen_naechster == dt_util.utcnow() + spaeter
        assert s.stats["fehler_ausnahmen_db"] == "SQL 843 fehlt"
        freezer.tick(spaeter)
    assert caplog.text.count("SQL 843 ist nicht eingespielt") == 1
    # 2. da, aber die Verbindung bricht ab: bleibt offen, die Meldung war schon laut
    s.db.mit_ausnahmen = True
    with patch.object(s.db, "fehler_ausnahmen_setzen", side_effect=ConnectionError("weg")):
        await s._ausnahmen_abgleichen()
    assert s._ausnahmen_offen and s._ausnahmen_gemeldet and s.stats["fehler_ausnahmen_db"] == "Fehler: weg"
    assert s._ausnahmen_naechster == dt_util.utcnow() + spaeter
    # 3. klappt: erledigt, und die nächste Störung wird wieder gemeldet
    await s._ausnahmen_abgleichen()
    assert (s._ausnahmen_offen, s._ausnahmen_gewollt, s._ausnahmen_gemeldet) == (False, False, False)
    assert s.stats["fehler_ausnahmen_db"] == "ok (1)"
    with patch.object(s.db, "fehler_ausnahmen_setzen", side_effect=ConnectionError("weg")):
        await s._ausnahmen_abgleichen()
    assert s._ausnahmen_gemeldet


async def test_abgleich_uebernimmt_einmal_aus_der_db(hass: HomeAssistant) -> None:
    s = await _s(hass)
    s.opt = {**s.opt, OPT_FEHLER_AUSNAHMEN: None}
    s._ausnahmen_offen, s._ausnahmen_aus_db = True, None
    with (patch.object(s.db, "fehler_ausnahmen_lesen", return_value=["sensor.aus_db"]) as lesen,
          patch.object(s.db, "fehler_ausnahmen_setzen") as setzen,
          patch.object(hass.config_entries, "async_update_entry") as speichern):
        await s._ausnahmen_abgleichen()
        assert lesen.call_count == 1 and setzen.call_count == 0, "nichts zurückschreiben"
    assert s._ausnahmen_offen is False and s._ausnahmen_aus_db == ["sensor.aus_db"]
    assert s.stats["fehler_ausnahmen_db"] == "aus DB übernommen (1)"
    assert speichern.call_args.kwargs["options"][OPT_FEHLER_AUSNAHMEN] == ["sensor.aus_db"]


async def test_abgleich_wenn_nicht_aufgezeichnet_wird(hass: HomeAssistant) -> None:
    s = await _s(hass, **{OPT_FEHLER_AUSNAHMEN: ["sensor.a"]})
    with patch.object(type(s), "passiv", property(lambda _s: True)), patch.object(s.db, "fehler_ausnahmen_setzen") as setzen:
        s._ausnahmen_offen, s._ausnahmen_gewollt = True, False
        await s._ausnahmen_abgleichen()
        assert setzen.call_count == 0 and s._ausnahmen_offen is False and s.stats["fehler_ausnahmen_db"].startswith("nicht gesetzt")
        s._ausnahmen_offen = s._ausnahmen_gewollt = True        # der Nutzer hat sie hier eben gespeichert
        await s._ausnahmen_abgleichen()
        assert setzen.call_count == 1 and s._ausnahmen_offen is False


# ------------------------------------------------------------------ Wer gerade erfasst wird

@pytest.mark.parametrize(("fall", "optionen", "jetzt", "vor_drei_stunden"), [
    ("ohne Regel", {}, True, True),
    ("Ausfälle aus", {OPT_FEHLER_ENTITAETEN: False}, False, False),
    ("ausgeschlossen", {"exc_entities": [E]}, False, False),
    ("nie senden", {"nie_senden": [E]}, False, False),
    ("ausgenommen", {OPT_FEHLER_AUSNAHMEN: [E]}, False, False),
    ("Ausfälle gesperrt", {"profile": [P(ziele=[E])]}, False, False),
    ("Ausfälle jetzt gesperrt", {"profile": [P(ziele=[E], wann=FENSTER_JETZT)]}, False, True),
    ("Werte jetzt gesperrt", {"profile": [P(was="entitaet", ziele=[E], wann=FENSTER_JETZT)]}, False, True),
    ("ausgenommen, jetzt freigegeben", {OPT_FEHLER_AUSNAHMEN: [E], "profile": [P(art="freigabe", ziele=[E], wann=FENSTER_JETZT)]}, True, False),
    ("nur kurze gesperrt", {"profile": [P(ziele=[E], mindestdauer=60)]}, True, True),
])
async def test_ausfall_erlaubt(hass: HomeAssistant, fall: str, optionen: dict, jetzt: bool, vor_drei_stunden: bool) -> None:
    s = await _s(hass, **{"profile": (), **optionen})
    assert s._ausfall_erlaubt(E) is jetzt, fall
    assert s._ausfall_erlaubt(E, dt_util.utcnow() - timedelta(hours=3)) is vor_drei_stunden, fall
    hass.states.async_set(E, "unavailable")
    hass.states.async_set("sensor.y", "5")
    await hass.async_block_till_done()
    assert (E in s._nicht_erfasst([E, "sensor.gibtsnicht"])[1]) is not jetzt and "sensor.y" not in s._nicht_erfasst()[0]


async def test_nicht_erfasst_ohne_das_testfenster_der_beta(hass: HomeAssistant) -> None:
    """Schreibt die Beta nur in einigen Minuten jeder Stunde, gilt eine Entität dazwischen nicht als ausgeschlossen."""
    s = await _s(hass)
    for eid, w in ((E, "unavailable"), ("sensor.y", "5")):
        hass.states.async_set(eid, w)
    await hass.async_block_till_done()
    with patch.object(s, "wird_geschrieben", side_effect=lambda _e, zeitfenster_pruefen=True, zeit=None: not zeitfenster_pruefen):
        assert s._nicht_erfasst([E, "sensor.y"]) == ([], [])


async def test_wartender_ausfall_wird_gesperrt(hass: HomeAssistant, freezer) -> None:
    """Er hat seine Mindestdauer noch nicht erreicht, da beginnt eine Sperre: Er zählt nicht, zum Fensterende wird nachgesehen."""
    s = await _s(hass, [P(id="kurz", prio=20, mindestdauer=60, ziele=[E])])
    s._fehler_melden(_st(), WEG)
    assert list(s._fehler_wartet) == [E]
    s.profile = [*(await _profile(P(id="nacht", prio=10, ziele=[E], wann=FENSTER_JETZT()))), *s.profile]
    s._profil_treffer.clear()
    s._nach_aenderung([], [])
    assert s._fehler_wartet == {} and s._fehler_unterdrueckt == {E: None}
    freezer.tick(timedelta(seconds=90))
    s._fehler_faellig()
    assert s.puffer == []


# ------------------------------------------------------------------ Voller Puffer

async def test_ausfaelle_fallen_zuletzt_weg(hass: HomeAssistant) -> None:
    s = await _s(hass, **{OPT_BUFFER_MAX: 10})
    for i in range(6):
        s._fehler_melden(_st(100 - i), (WEG, UNBEKANNT)[i % 2])
    for i in range(12):
        hass.states.async_set("sensor.y", str(i))
    await hass.async_block_till_done()
    assert len(s.puffer) == 10 and sum(z.entity_id == "sensor.x#f1g" for z in s.puffer) == 6, "Momentanwerte zuerst"
    for i in range(8):
        s._fehler_melden(_st(50 - i), (WEG, UNBEKANNT)[i % 2])
    assert len(s.puffer) == 10, "auch viele Ausfälle sprengen ihn nicht"


async def test_markierung_zaehlt_nicht_als_verworfen(hass: HomeAssistant) -> None:
    s = await _s(hass, ungueltig_modus="null")
    hass.states.async_set("sensor.y", "5")
    hass.states.async_set("sensor.y", "unavailable")
    await hass.async_block_till_done()
    assert s.stats["null_markiert"] == 1 and s.stats["verworfen_ungueltig"] == 0
    assert s.fehler.offen("sensor.y")
