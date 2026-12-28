"""0.1.65: Verbindung, Schema-Wächter und Notfall-API als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import NOTFALL_WIEDERHOLEN_S, OPT_BETA_ACTIVE, OPT_NOTFALL_FREI
from custom_components.lzs.db import SchemaFehler
from schreiber_teile import im_schreiber

from test_integration import _einrichten
from test_integration import db  # noqa: F401  (Fixture)

SEK = timedelta(seconds=1)


@pytest.fixture(autouse=True)
def _uhr_steht(freezer):
    """Alles in einem Augenblick."""


async def _s(hass, db, **optionen):
    entry = await _einrichten(hass, db, **optionen)
    s = entry.runtime_data.schreiber
    s.abmelden()
    s.fehler_log.clear()
    s.stats["schreibfehler"] = 0
    return s


def _logs(caplog, *stufen):
    return [r.getMessage() for r in caplog.records if r.levelname in stufen and r.name.startswith("custom_components.lzs")]


# ------------------------------------------------------------------ Beim Start war der db-server weg

@pytest.mark.parametrize("passiv", [False, True])
@pytest.mark.parametrize(("fall", "verbunden", "verbinden", "schema", "register", "ergebnis", "status", "meldung"), [
    ("wieder da", False, None, None, None, True, "ok", None),
    ("war noch verbunden", True, RuntimeError("darf nicht"), None, None, True, "ok", None),
    ("noch weg", False, ConnectionError("weg"), None, None, False, "offline", "db-server weiterhin nicht erreichbar: weg"),
    ("weg bei der Schemaprüfung", True, None, ConnectionError("weg"), None, False, "offline", "db-server weiterhin nicht erreichbar: weg"),
    ("Schema passt nicht", False, None, SchemaFehler("zu alt", "veraltet", ["x"]), None, False, "veraltet", "Schema passt nicht, Lieferung bleibt angehalten: zu alt"),
    ("Register nicht lesbar", False, None, None, ConnectionError("weg"), False, "offline", "Register nicht ladbar: weg"),
])
async def test_verbinden_nachholen(hass: HomeAssistant, db, fall, verbunden, verbinden, schema, register, ergebnis, status, meldung, passiv) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.offline, s._register, s._art_fest, s._alias, s._fehler_in_folge = True, {}, set(), {}, 3
    s.schema_stand = {"status": "offline", "fehlt": [], "meldung": "x", "geprueft": None}
    neu = {"sensor.a": (7, "numeric", None)}
    db.verbunden = verbunden
    with (im_schreiber("BETA", passiv), patch.object(db, "verbinden", AsyncMock(side_effect=verbinden)), patch.object(db, "schema_pruefen", AsyncMock(side_effect=schema)),
          patch.object(db, "register_laden", AsyncMock(side_effect=register, return_value=neu)), patch.object(db, "art_fest_laden", AsyncMock(return_value={7}), create=True),
          patch.object(db, "alias_laden", AsyncMock(return_value={"a": "b"}), create=True), patch.object(s, "_art_uebernehmen", AsyncMock()) as art):
        s.opt = {**s.opt, OPT_BETA_ACTIVE: False}
        assert s.passiv is passiv and await s._verbinden_nachholen() is ergebnis, fall
    assert s.offline is not ergebnis and s.schema_stand["status"] == status, fall
    assert (s.schema_sperre is not None) is (status == "veraltet")
    assert (s._register, s._art_fest, s._alias) == ((neu, {7}, {"a": "b"}) if ergebnis else ({}, set(), {})), "alles oder nichts"
    assert s._fehler_in_folge == (0 if ergebnis else 4), "steht die Verbindung, zählt die Fehlerfolge neu"
    assert art.await_count == (ergebnis and not passiv)
    assert meldung is None or s.stats["letzter_fehler"] == f"{meldung} – nächster Versuch in 40 s (4. Fehler in Folge)", "die Wartezeit wächst weiter"
    s.offline, s._fehler_in_folge, s.schema_sperre = False, 0, None


# ------------------------------------------------------------------ Schema-Wächter

async def test_schema_gesperrt_meldet_sich_einmal(hass: HomeAssistant, db, caplog) -> None:  # noqa: F811
    s = await _s(hass, db)
    caplog.clear()
    a, b = SchemaFehler("Tabelle x fehlt", "unvollstaendig", ["x"]), SchemaFehler("Tabelle y fehlt", "unvollstaendig", ["y"])
    with patch.object(s, "_melden") as melden:
        for fehler, bisher in ((a, 1), (a, 1), (b, 2), (a, 3)):
            s.schema_sperren(fehler)
            assert s.schema_sperre == str(fehler) and s.schema_stand == {"status": fehler.art, "fehlt": fehler.fehlt, "meldung": str(fehler), "geprueft": dt_util.utcnow()}
            assert len(s.fehler_log) == len(_logs(caplog, "ERROR")) == bisher, "nur Neues"
            assert s.stats["letzter_fehler"] == f"Schema passt nicht, Lieferung angehalten: {fehler}" and s.fehler_log[-1].endswith(s.stats["letzter_fehler"])
        assert melden.call_count == 4
        s.schema_freigeben()
        assert s.schema_sperre is None and s.schema_stand["status"] == "ok" and len(_logs(caplog, "WARNING")) == 1
        s.schema_freigeben()
        assert len(_logs(caplog, "WARNING")) == 1 and melden.call_count == 6


@pytest.mark.parametrize(("ausnahmen", "hinweis"), [(None, False), (True, False), (False, True)])
@pytest.mark.parametrize("offline", [False, True])
async def test_schema_frei(hass: HomeAssistant, db, ausnahmen, hinweis: bool, offline: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    db.mit_ausnahmen, s.offline = ausnahmen, offline
    s.schema_freigeben()
    assert ("SQL 843 fehlt" in s.schema_stand.get("hinweis", "")) is hinweis and s.schema_stand["geprueft"] == dt_util.utcnow()
    assert (s.schema_stand["status"], bool(s.schema_stand["meldung"])) == (("offline", True) if offline else ("ok", False))
    s.offline = False


@pytest.mark.parametrize(("vorher", "jetzt", "offen"), [(False, True, True), (True, True, False), (False, False, False), (True, False, False), (False, None, False)])
async def test_notfall_sql_neu_da(hass: HomeAssistant, db, vorher, jetzt, offen: bool) -> None:  # noqa: F811
    """SQL 880 eben eingespielt: Die Sperre wird gleich gesetzt, nicht erst nach der Wartezeit."""
    s = await _s(hass, db)
    db.mit_notfall, s._notfall_mit_vorher, s._notfall_offen, s._notfall_naechster = jetzt, vorher, False, dt_util.utcnow()
    s.schema_freigeben()
    assert s._notfall_offen is offen and (s._notfall_naechster is None) is offen and s._notfall_mit_vorher is (jetzt is True)
    s._notfall_offen = False


@pytest.mark.parametrize(("fall", "gesperrt", "schema", "ergebnis", "sperre_danach"), [
    ("passt", None, None, None, False), ("passt wieder", "alt", None, None, False),
    ("passt nicht", None, SchemaFehler("neu", "unvollstaendig", ["x"]), "neu", True),
    ("db-server weg, passte vorher", None, ConnectionError("weg"), None, False), ("db-server weg, war gesperrt", "alt", ConnectionError("weg"), "alt", True)])
async def test_schema_nachpruefen(hass: HomeAssistant, db, fall, gesperrt, schema, ergebnis, sperre_danach: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    if gesperrt:
        s.schema_sperren(SchemaFehler(gesperrt, "unvollstaendig", ["t"]))
    with patch.object(db, "schema_pruefen", AsyncMock(side_effect=schema)), patch.object(s, "_fehler_nachpruefen") as nachtragen:
        fehler = await s.schema_nachpruefen()
    assert (None if fehler is None else str(fehler)) == ergebnis and (s.schema_sperre is not None) is sperre_danach, fall
    assert nachtragen.call_count == (schema is None), "Ausfälle, für die SQL 013 noch fehlte"
    if gesperrt and sperre_danach:
        assert (fehler.art, fehler.fehlt) == ("unvollstaendig", ["t"])
    s.schema_sperre = None


# ------------------------------------------------------------------ Notfall-API

@pytest.mark.parametrize(("fall", "passiv", "gewollt", "mit", "frei", "setzen", "gesetzt", "offen", "text", "gemeldet"), [
    ("gesperrt lassen", False, False, True, False, None, [False], False, "gesperrt", False),
    ("freigeben", False, True, True, True, None, [True], False, "freigegeben", False),
    ("db-server weg", False, True, True, True, ConnectionError("weg"), [True], True, "Fehler: weg", True),
    ("SQL 880 fehlt, gesperrt", False, False, False, False, None, [], False, "SQL 880 fehlt – gesperrt", False),
    ("SQL 880 fehlt, soll frei sein", False, True, False, True, None, [], False, "SQL 880 fehlt – gesperrt", True),
    ("Schema noch ungeprüft", False, True, None, True, None, [], True, None, False),
    ("zeichnet nicht auf", True, False, True, True, None, [], False, "nicht gesetzt (dieser Eintrag zeichnet nicht auf)", False),
    ("zeichnet nicht auf, aber hier umgeschaltet", True, True, True, True, None, [True], False, "freigegeben", False),
])
async def test_notfall_abgleichen(hass: HomeAssistant, db, caplog, fall, passiv, gewollt, mit, frei, setzen, gesetzt, offen, text, gemeldet) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.opt = {**s.opt, OPT_NOTFALL_FREI: frei, OPT_BETA_ACTIVE: False}
    s._notfall_offen, s._notfall_gewollt, s._notfall_gemeldet, s._notfall_naechster, s._notfall_mit_vorher = True, gewollt, False, None, "?"
    s.stats["notfall_api"], db.mit_notfall = None, mit
    caplog.clear()
    with im_schreiber("BETA", passiv), patch.object(db, "notfall_setzen", AsyncMock(side_effect=setzen), create=True) as db_setzen:
        for lauf in range(3):    # das Schema wird alle 10 min geprüft, danach versucht er es wieder
            s._notfall_offen = True
            await s._notfall_abgleichen()
            assert s._notfall_offen is offen and s.stats["notfall_api"] == text and s._notfall_gemeldet is gemeldet, (fall, lauf)
            assert len(s.fehler_log) == (0 if not gemeldet else lauf + 1 if setzen else 1), (fall, lauf)
            assert len(_logs(caplog, "WARNING")) == (1 if gemeldet else 0), "einmal ins Log"
            assert s._notfall_mit_vorher is ("?" if mit is None or (passiv and not gewollt) else mit), fall
            assert s._notfall_naechster == (dt_util.utcnow() + NOTFALL_WIEDERHOLEN_S * SEK if setzen else None)
            s._notfall_gewollt = s._notfall_gewollt or (passiv and gewollt)
    assert [a.args[0] for a in db_setzen.await_args_list] == gesetzt * 3
    if setzen:
        with patch.object(db, "notfall_setzen", AsyncMock(), create=True):
            await s._notfall_abgleichen()
        assert (s._notfall_offen, s._notfall_gewollt, s._notfall_gemeldet, s._notfall_mit_vorher) == (False, False, False, True)
    s._notfall_offen = False


async def test_notfall_im_zweifel_gesperrt(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Fehlt die Einstellung (alter Eintrag, beschädigte Datei), bleibt die API gesperrt."""
    s = await _s(hass, db)
    s.opt = {k: v for k, v in s.opt.items() if k != OPT_NOTFALL_FREI}
    s._notfall_offen, db.mit_notfall = True, True
    with patch.object(db, "notfall_setzen", AsyncMock(), create=True) as setzen:
        await s._notfall_abgleichen()
    assert setzen.await_args.args == (False,) and s.stats["notfall_api"] == "gesperrt"


# ------------------------------------------------------------------ Uhr und Zustand

@pytest.mark.parametrize(("abweichung", "dauer"), [
    (299, None), (300, "5 Minuten vor"), (-300, "5 Minuten nach"), (7199, "120 Minuten vor"), (7200, "2 Stunden vor"), (-172799, "48 Stunden nach"), (172800, "2 Tage vor")])
async def test_uhr(hass: HomeAssistant, db, caplog, abweichung: int, dauer) -> None:  # noqa: F811
    s = await _s(hass, db)
    caplog.clear()
    s._uhr_vergleichen(abweichung)
    s._uhr_vergleichen(None)
    s._uhr_vergleichen(abweichung)
    assert s._uhr_gemeldet is (dauer is not None) and [f"rund {dauer}, " in t for t in _logs(caplog, "WARNING")] == ([True] if dauer else [])
    caplog.clear()
    s._uhr_vergleichen(0)
    s._uhr_vergleichen(0)
    assert s._uhr_gemeldet is False and len(_logs(caplog, "WARNING")) == (1 if dauer else 0)


@pytest.mark.parametrize(("fall", "zustand", "verbunden", "offline", "tls", "stand"), [
    ("alles da", {"x": 1}, True, False, {"zertifikat_nr": 2}, {"zertifikat_nr": 2}), ("nicht verbunden", {"x": 1}, False, False, {"a": 1}, {}),
    ("beim Start weg", {"x": 1}, True, True, {"a": 1}, {}), ("TLS nicht lesbar", {"x": 1}, True, False, RuntimeError("weg"), {"fehler": "weg", "modus": "verify-full"}),
    ("Zustand leer", None, True, False, {"a": 1}, {"a": 1}), ("Zustand nicht lesbar", ConnectionError("weg"), True, False, {"a": 1}, {"a": 1})])
async def test_zustand(hass: HomeAssistant, db, fall, zustand, verbunden, offline, tls, stand) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.tls_stand, s.stats["db_zustand"], s.offline = {"alt": 1}, {"alt": 1}, offline
    db.verbunden, db.ssl_modus = verbunden, "verify-full"
    weg = isinstance(zustand, Exception)
    with (patch.object(db, "zustand", AsyncMock(side_effect=zustand if weg else None, return_value=zustand)), patch.object(s, "_melden") as melden,
          patch.object(db, "tls_abfragen", AsyncMock(side_effect=tls if isinstance(tls, Exception) else None, return_value=tls), create=True)):
        await s.zustand_abfragen()
    assert s.tls_stand == stand and s.stats["db_zustand"] == ({"fehler": "weg"} if weg else zustand) and melden.call_count == 1, fall
    assert [x.split(" ", 1)[1] for x in s.fehler_log] == (["Zustand nicht abrufbar: weg"] if weg else [])
    s.offline = False
