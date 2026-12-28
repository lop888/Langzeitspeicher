"""0.1.65: Nummern und Namen als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation): Was eine Lieferung über ihre
Nummern mitnimmt, was nach einem Wechsel der Datenbank gesendet werden darf und was bei nicht registrierbaren Entitäten geschieht.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import asyncpg
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import LIEFERUNG_MAX_ALTER_TAGE, OPT_ART_LETZTER, OPT_ART_MITTEL, ZURUECK_VERSUCH_S
from custom_components.lzs.db import Lieferung
from custom_components.lzs.schreiber_zeile import Zeile

from test_integration import _einrichten
from test_integration import db  # noqa: F401  (Fixture)

A, B = "sensor.a", "sensor.b"
H1, H2 = b"\x01" * 8, b"\x02" * 8


def _zeile(eid: str, wert: float = 1.0, satz: bytes | None = None, art: str = "mittel", einheit: str | None = "W", vor: float = 10) -> Zeile:
    return Zeile(dt_util.utcnow() - timedelta(seconds=vor), eid, wert, None, satz, f'{{"satz": "{satz.hex()}"}}' if satz else None, art, einheit)


def _lief(namen: dict | None, attr: dict | None = None, zeilen: list | None = None, **mehr) -> Lieferung:
    zeit = dt_util.utcnow()
    return Lieferung(datensaetze=[(zeit, *z) for z in zeilen or [(1, 1.0, None, None)]], namen=namen, attr=attr, **mehr)


async def _s(hass, db, **optionen):
    entry = await _einrichten(hass, db, **optionen)
    return entry.runtime_data.schreiber


# ------------------------------------------------------------------ Lieferung bilden

async def test_nummern_und_ihre_bedeutung(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._register[B] = (77, "letzter", "kWh")
    with (patch.object(db, "entitaeten_registrieren", side_effect=lambda l: {e: (5, a, u) for e, u, a in l}) as ent,
          patch.object(db, "attribute_registrieren", side_effect=lambda l: {h: 900 + h[0] for h, _j in l}) as att):
        zeilen = [_zeile(A, 1.0, H1), _zeile(A, 2.0, einheit="kW"), _zeile(B, 3.0, H2), _zeile(B, 4.0, H1)]
        assert [d[1:] for d in await s._datensaetze(zeilen)] == [(5, 1.0, None, 901), (5, 2.0, None, None), (77, 3.0, None, 902), (77, 4.0, None, 901)]
        assert ent.call_args.args == ([(A, "W", "mittel")],), "eine neue Entität geht einmal hin, mit der ersten Zeile"
        assert sorted(h for h, _j in att.call_args.args[0]) == [H1, H2]
        assert s._meta == ({5: [A, "W", "mittel"], 77: [B, "kWh", "letzter"]},
                           {901: [H1.hex(), f'{{"satz": "{H1.hex()}"}}'], 902: [H2.hex(), f'{{"satz": "{H2.hex()}"}}']})
        await s._datensaetze([_zeile(B, 5.0)])
        assert s._meta == ({77: [B, "kWh", "letzter"]}, None) and ent.call_count == att.call_count == 1, "alles bekannt: keine Abfrage"
        await s._datensaetze([])
        assert s._meta == (None, None)
        assert await s.nummern({A: ("W", "mittel"), "sensor.neu": (None, "letzter")}) == {A: 5, "sensor.neu": 5}
        assert ent.call_args.args == ([("sensor.neu", None, "letzter")],)


async def test_festgelegte_art_gilt_ab_der_ersten_zeile(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_ART_LETZTER: [A], OPT_ART_MITTEL: [B]})
    s.logbuch, db.art_gesetzt = MagicMock(), []
    s._art_fest.clear()
    s._art_hoch = {A, B}
    await s._datensaetze([_zeile(A), _zeile("sensor.c")])
    assert db.art_gesetzt == [((A,), "letzter")] and s._register[A][1] == "letzter" and s._art_fest == {A} and s._art_hoch == {B}
    s.logbuch.neu.assert_called_once_with([A, "sensor.c"])
    s.logbuch.art.assert_called_once_with(A, "mittel", "letzter")


async def test_art_uebernehmen_fehler_haelt_die_andere_nicht_auf(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_ART_LETZTER: [A], OPT_ART_MITTEL: [B]})
    s._register.update({A: (1, "mittel", None), B: (2, "letzter", None)})
    s._art_fest.clear()
    with patch.object(db, "art_setzen", side_effect=[ConnectionError("weg"), 1]) as setzen:
        await s._art_uebernehmen()
    assert setzen.call_count == 2 and s._art_offen, "wird wiederholt"
    assert (s._register[A][1], s._register[B][1]) == ("mittel", "mittel") and s._art_fest == {B}


async def test_logbuch_nur_echte_wechsel_und_keine_ausfaelle(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Ausfall-Entitäten sind Buchführung der Integration und stehen in keinem Logbuch."""
    s = await _s(hass, db)
    s._register = {A: (1, "mittel", None), B: (2, "letzter", None), A + "#f1g": (3, "mittel", None)}
    s.opt, s.logbuch = {**s.opt, OPT_ART_LETZTER: [A, B, A + "#f1g", "sensor.unbekannt"]}, MagicMock()
    await s._art_uebernehmen()
    assert [c.args for c in s.logbuch.art.call_args_list] == [(A, "mittel", "letzter")]
    assert {e: v[1] for e, v in s._register.items()} == {A: "letzter", B: "letzter", A + "#f1g": "letzter"}
    s.logbuch = None


async def test_hochstufen(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.logbuch = MagicMock()
    with patch.object(db, "art_setzen", side_effect=[ConnectionError("weg"), 2]) as setzen:
        s._art_hoch = set()
        await s._art_hoch_senden()
        assert setzen.call_count == 0
        s._register[A], s._art_hoch = (1, "mittel", "kWh"), {B, A}
        await s._art_hoch_senden()
        assert s._art_hoch == {A, B} and s._register[A][1] == "mittel", "gescheitert: der nächste Takt versucht es wieder"
        await s._art_hoch_senden()
    assert setzen.call_args.args == ([A, B], "letzter") and s._art_hoch == set() and s._register[A] == (1, "letzter", "kWh")
    assert {A, B} <= s._art_fest and B not in s._register
    assert [c.args for c in s.logbuch.art.call_args_list] == [(A, "mittel", "letzter"), (B, "mittel", "letzter")]


# ------------------------------------------------------------------ Datenbank gewechselt

@pytest.mark.parametrize(("fall", "register", "attr_ids", "erwartet", "namen", "attr"), [
    ("alles gleich", {A: 1, B: 2}, {H1: 10}, [(1, 1.0, None, 10), (2, 2.0, None, None)], {1: A, 2: B}, {10: H1}),
    ("vertauscht", {A: 2, B: 1}, {H1: 10}, [(2, 1.0, None, 10), (1, 2.0, None, None)], {2: A, 1: B}, {10: H1}),
    ("nur eine anders", {A: 1, B: 9}, {H1: 10}, [(1, 1.0, None, 10), (9, 2.0, None, None)], {1: A, 9: B}, {10: H1}),
    ("nur der Attributsatz anders", {A: 1, B: 2}, {H1: 33}, [(1, 1.0, None, 33), (2, 2.0, None, None)], {1: A, 2: B}, {33: H1}),
    ("eine fehlt noch", {A: 1}, {H1: 10}, [(1, 1.0, None, 10), (50, 2.0, None, None)], {1: A, 50: B}, {10: H1}),
    ("der Satz fehlt noch", {A: 1, B: 2}, {}, [(1, 1.0, None, 60), (2, 2.0, None, None)], {1: A, 2: B}, {60: H1}),
])
async def test_nummern_im_neuen_ziel(hass: HomeAssistant, db, fall, register, attr_ids, erwartet, namen, attr) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._register = {e: (nr, "mittel", None) for e, nr in register.items()}
    s._attr_ids = dict(attr_ids)
    meta = {A: [A, None, "mittel"], B: [B, None, "mittel"]}
    # nach dem Laden aus einer Datei sind die Schlüssel Zahlen, die Attributsätze stehen als Hex da
    lief = _lief({1: meta[A], 2: meta[B]}, {10: [H1.hex(), "{}"]}, [(1, 1.0, None, 10), (2, 2.0, None, None)])
    with (patch.object(db, "entitaeten_registrieren", side_effect=lambda l: {e: (50, a, u) for e, u, a in l}),
          patch.object(db, "attribute_registrieren", side_effect=lambda l: {h: 60 for h, _j in l})):
        s.stats["zielwechsel_umgeschrieben"] = 5
        await s._ziel_pruefen(lief)
        assert [d[1:] for d in lief.datensaetze] == erwartet, fall
        assert lief.namen == {nr: meta[e] for nr, e in namen.items()} and lief.attr == {nr: [h.hex(), "{}"] for nr, h in attr.items()}
        assert s.stats["zielwechsel_umgeschrieben"] == (5 if fall == "alles gleich" else 7)
        await s._ziel_pruefen(lief)
        assert [d[1:] for d in lief.datensaetze] == erwartet, "ein zweites Mal ändert nichts mehr"


async def test_ohne_namen_nur_ins_alte_ziel(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    db.ziel = "neu/lzs"
    await s._ziel_pruefen(_lief(None))
    await s._ziel_pruefen(_lief(None, ziel_alt="neu/lzs"))      # zurückgewechselt: Dann stimmen die Nummern wieder
    with pytest.raises(ValueError, match="DB gewechselt"):
        await s._ziel_pruefen(_lief(None, ziel_alt="alt/lzs"))


async def test_ein_satz_von_zweien_anders(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._register, s._attr_ids = {A: (1, "mittel", None)}, {H1: 10, H2: 33}
    lief = _lief({1: [A, None, "mittel"]}, {10: [H1.hex(), "{}"], 20: [H2.hex(), "{}"]}, [(1, 1.0, None, 10), (1, 2.0, None, 20), (1, 3.0, None, None)])
    await s._ziel_pruefen(lief)
    assert [d[4] for d in lief.datensaetze] == [10, 33, None]


@pytest.mark.parametrize(("vorher", "jetzt", "sperrt"), [(None, "neu", False), ("alt", None, False), ("alt", "alt", False), ("alt", "neu", True)])
async def test_wechsel_sperrt_lieferungen_ohne_namen(hass: HomeAssistant, db, vorher, jetzt, sperrt) -> None:  # noqa: F811
    s = await _s(hass, db)
    db.ziel = jetzt
    mit, ohne, doppelt = _lief({1: [A, None, "mittel"]}), _lief(None), _lief(None, zeilen=[(1, 1.0, None, None)] * 3)
    q_mit, q_ohne, q_alt = _lief({1: [A, None, "mittel"]}), _lief(None, letzter_fehler="kaputt"), _lief(None, ziel_alt="ganz alt")
    s.nachliefern, s.quarantaene, s._sicherung_offen = [mit, ohne, doppelt], [q_mit, q_ohne, q_alt, doppelt], False
    s._zielwechsel_sperren(vorher)
    if not sperrt:
        assert s.nachliefern == [mit, ohne, doppelt] and s.quarantaene == [q_mit, q_ohne, q_alt, doppelt] and not s._sicherung_offen
        assert ohne.ziel_alt is None and q_ohne.letzter_fehler == "kaputt"
    else:
        assert s.nachliefern == [mit] and s.quarantaene == [q_mit, q_ohne, q_alt, doppelt, ohne], "keine zweimal"
        assert [x.ziel_alt for x in (mit, ohne, doppelt, q_mit, q_ohne, q_alt)] == [None, "alt", "alt", None, "alt", "ganz alt"]
        assert ["DB gewechselt" in (x.letzter_fehler or "") for x in s.quarantaene] == [False, True, True, True, True]
        assert s._sicherung_offen and "4 Zeilen aus älteren Lieferungen" in s.stats["letzter_fehler"]
        texte = [x.letzter_fehler for x in s.quarantaene]
        db.ziel = "noch neuer"
        s._zielwechsel_sperren("neu")
        assert [x.letzter_fehler for x in s.quarantaene] == texte, "gilt weiter: von dort stammen die Nummern"
    s.nachliefern, s.quarantaene = [], []


async def test_wechsel_nur_in_der_quarantaene(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Ohne wartende Lieferung gibt es nichts zu melden und nichts eilig zu sichern."""
    s = await _s(hass, db)
    db.ziel, s.quarantaene, s._sicherung_offen, s.stats["letzter_fehler"] = "neu", [_lief(None)], False, None
    s._zielwechsel_sperren("alt")
    assert s.quarantaene[0].ziel_alt == "alt" and not s._sicherung_offen and s.stats["letzter_fehler"] is None
    s.quarantaene = []


# ------------------------------------------------------------------ Nicht registrierbar

async def test_aussondern(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._register = {B: (2, "mittel", None)}
    s._attr_ids = {H1: 10}
    gefragt: dict[str, list] = {"ent": [], "attr": []}

    def ent(liste):
        gefragt["ent"] += [e for e, *_ in liste]
        if liste[0][0] == A:
            raise asyncpg.exceptions.DataError("zu lang")
        return {e: (5, a, u) for e, u, a in liste}

    def att(liste):
        gefragt["attr"] += [h for h, _j in liste]
        if liste[0][0] == H2:
            raise asyncpg.exceptions.DataError("kein jsonb")
        return {h: 11 for h, _j in liste}

    h3, h4 = b"\x03" * 8, b"\x04" * 8
    zeilen = [_zeile(A, 1.0, h4), _zeile(B, 2.0, H1), _zeile(B, 3.0, H2), _zeile("sensor.c", 4.0, h3), _zeile(A, 5.0), _zeile("sensor.c", 6.0)]
    with patch.object(db, "entitaeten_registrieren", side_effect=ent), patch.object(db, "attribute_registrieren", side_effect=att):
        gut, weg = await s._aussondern(list(zeilen))
        assert [z.wert_num for z in gut] == [2.0, 3.0, 4.0, 6.0] and [z.wert_num for z in weg] == [1.0, 5.0]
        assert gefragt == {"ent": [A, "sensor.c"], "attr": [H2, h3]}, "nur Neues, jedes einmal, keine Sätze zurückgestellter"
        assert [z.attr_hash for z in zeilen] == [h4, H1, None, h3, None, None], "der Wert geht ohne den unbrauchbaren Satz"
        assert s.stats["nicht_registrierbar"] == [A] and s._zurueck_grund == {A: "zu lang"}
        naechster = dt_util.utcnow() + timedelta(seconds=ZURUECK_VERSUCH_S)
        assert s._zurueck_versuch == naechster
        freezer.tick(60)
        await s._aussondern([_zeile(A)])
        assert s._zurueck_versuch == naechster, "ein weiterer schiebt den Versuch nicht hinaus"
        gut, weg = await s._aussondern([_zeile(B), _zeile("sensor.d")])
        assert len(gut) == 2 and weg == []
    # einreihen erst, wenn es so weit ist
    s._zurueck, s.puffer = [_zeile(A, 7.0), _zeile(A, 8.0, vor=9 * 86400)], []
    s._zurueck_einreihen()
    assert len(s._zurueck) == 2 and s.puffer == []
    freezer.tick(ZURUECK_VERSUCH_S)
    s._zurueck_einreihen()
    assert s._zurueck == [] and [z.wert_num for z in s.puffer] == [7.0] and s.stats["verworfen_zurueck"] == 1, "älter als sieben Tage: verworfen"
    assert s._zurueck_grund == {} and s._zurueck_probe == {A} and s._zurueck_versuch is None
    s.puffer = []


@pytest.mark.parametrize("was", ["entitaeten_registrieren", "attribute_registrieren"])
async def test_aussondern_verbindung_weg_geht_an_den_aufrufer(hass: HomeAssistant, db, was: str) -> None:  # noqa: F811
    s = await _s(hass, db)
    with patch.object(db, was, side_effect=ConnectionError("weg")), pytest.raises(ConnectionError):
        await s._aussondern([_zeile(A, 1.0, H1)])
    assert s._zurueck_grund == {}


async def test_zurueckgestelltes_hoechstens_so_viel(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._zurueck_grund, vorher = {B: "zu lang"}, s.stats["letzter_fehler"]
    a, b, c, d = _zeile(A, 1.0), _zeile(B, 2.0), _zeile(B, 3.0), _zeile(B, 4.0)
    assert s._bekannte_zurueckstellen([a]) == [a] and s._zurueck == [], "betrifft sie nicht"
    with patch("custom_components.lzs.schreiber_register.ZURUECK_MAX_ZEILEN", 2):
        assert s._bekannte_zurueckstellen([b, a, c]) == [a] and s._zurueck == [b, c] and s.stats["zurueckgestellt"] == 2
        assert s.stats["verworfen_zurueck"] == 0 and s.stats["letzter_fehler"] == vorher
        s._zurueckstellen([d])
        assert s._zurueck == [c, d] and (s.stats["zurueckgestellt"], s.stats["verworfen_zurueck"]) == (2, 1) and "1 älteste verworfen" in s.stats["letzter_fehler"]
    s._zurueck_grund, zeilen = {}, [b]
    assert s._bekannte_zurueckstellen(zeilen) is zeilen
    s._zurueck = []


@pytest.mark.parametrize(("fall", "stand", "geht"), [
    ("es ist so weit", {}, True), ("noch nicht", {"_zurueck_versuch": 1}, False), ("kein Termin", {"_zurueck_versuch": None}, False),
    ("HA endet", {"_beendet": True}, False), ("niemand betroffen", {"_zurueck_grund": {}}, False)])
async def test_zurueckgestelltes_noch_einmal_versuchen(hass: HomeAssistant, db, freezer, fall, stand, geht: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.abmelden()
    neu, alt, im_puffer = _zeile(B, 2.0, vor=LIEFERUNG_MAX_ALTER_TAGE * 86400), _zeile(B, 1.0, vor=LIEFERUNG_MAX_ALTER_TAGE * 86400 + 1), _zeile(A)
    s._zurueck, s._zurueck_grund, s._zurueck_versuch, s.puffer, s.stats["zurueckgestellt"], s.stats["letzter_fehler"] = [alt, alt, neu], {B: "zu lang"}, dt_util.utcnow(), [im_puffer], 3, None
    for k, v in stand.items():
        setattr(s, k, dt_util.utcnow() + timedelta(seconds=v) if v == 1 and k == "_zurueck_versuch" else v)
    grund = dict(s._zurueck_grund)
    s._zurueck_einreihen()
    if geht:
        assert s.puffer == [im_puffer, neu] and s._zurueck == [] and s._zurueck_grund == {} and s._zurueck_versuch is None and s._zurueck_probe == {B}
        assert (s.stats["zurueckgestellt"], s.stats["verworfen_zurueck"]) == (0, 2) and s.stats["letzter_fehler"].startswith("2 zurückgestellte Zeilen sind älter als") and B in s.stats["letzter_fehler"]
    else:
        assert s.puffer == [im_puffer] and s._zurueck == [alt, alt, neu] and s._zurueck_grund == grund and s.stats["zurueckgestellt"] == 3 and s._zurueck_probe == set(), fall
    s.puffer, s._zurueck, s._zurueck_grund, s._zurueck_probe, s._beendet = [], [], {}, set(), False


async def test_wieder_registrierbar(hass: HomeAssistant, db, caplog) -> None:  # noqa: F811
    """Gemeldet wird, was wieder geht. Kommt derselbe Fehler später noch einmal, meldet er sich auch wieder."""
    s = await _s(hass, db)
    s._register = {A: (1, "mittel", None)}
    caplog.clear()
    liste = s.stats["nicht_registrierbar"] = []
    s._zurueck_erholt()
    assert s.stats["nicht_registrierbar"] is liste and "Wieder registrierbar" not in caplog.text
    s._zurueck_probe, s._zurueck_gemeldet, s._zurueck_grund, s.stats["nicht_registrierbar"] = {A, B}, {A: "x", B: "zu lang"}, {B: "zu lang"}, [A]
    s._zurueck_erholt()
    assert [r.getMessage() for r in caplog.records if "Wieder registrierbar" in r.getMessage()] == [f"Wieder registrierbar: {A} – zurückgestellte Werte werden geliefert"]
    assert s._zurueck_gemeldet == {B: "zu lang"} and s._zurueck_probe == set() and s.stats["nicht_registrierbar"] == [B]
    s._zurueck_grund = {}
    caplog.clear()
    s._zurueck_erholt()
    assert s.stats["nicht_registrierbar"] == [] and "Wieder registrierbar" not in caplog.text, "auch wenn niemand auf der Probe stand"


async def test_art_wird_nachgeholt(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Ging die Art nicht an den db-server, kommt sie nach der Wartezeit noch einmal, für alle oder nur für bestimmte."""
    s = await _s(hass, db)
    s.opt, s._art_offen, s._art_naechster = {**s.opt, OPT_ART_LETZTER: [A, B], OPT_ART_MITTEL: None}, False, None
    rufe = []

    async def art_setzen(liste, art):
        rufe.append((list(liste), art))
        if weg:
            raise ConnectionError("weg")

    db.art_setzen, weg = art_setzen, True
    vorher = dt_util.utcnow()
    await s._art_uebernehmen()
    assert rufe == [([A, B], "letzter")] and s._art_offen is True and timedelta(0) < s._art_naechster - vorher < timedelta(hours=1)
    weg = False
    await s._art_uebernehmen([B, "sensor.fremd"])
    assert rufe[1:] == [([B], "letzter")] and s._art_offen is True, "nur für eine: Die anderen stehen weiter aus"
    await s._art_uebernehmen()
    assert rufe[2:] == [([A, B], "letzter")] and s._art_offen is False
