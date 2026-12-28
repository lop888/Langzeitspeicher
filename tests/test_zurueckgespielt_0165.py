"""0.1.65: Die Datenbank wurde aus einer Sicherung zurückgespielt, während HA lief (gegen das echte PostgreSQL: tests_extern/e2e/test_e2e_zurueckgespielt.py)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import asyncpg
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import OPT_ATTR_GLOBS
from custom_components.lzs.db import Zurueckgespielt
from custom_components.lzs.einlesen import Einleser

from test_integration import _einrichten
from test_integration import db  # noqa: F401  (Fixture)

MESS = {"state_class": "measurement", "unit_of_measurement": "W"}


def _einmal(db, liefern):
    """Der erste Versuch danach: Die Datenbank kennt die letzte Lieferung nicht mehr."""
    versuche = []

    async def ersatz(lief):
        versuche.append((lief.id, [d[1] for d in lief.datensaetze], [d[4] for d in lief.datensaetze]))
        if len(versuche) == 1:
            raise Zurueckgespielt("Lieferung x war bestätigt, die Datenbank kennt sie nicht mehr")
        return await liefern(lief)
    return ersatz, versuche


async def _laeuft(hass: HomeAssistant, db, **optionen):
    hass.states.async_set("sensor.alt", "1", {**MESS, "raum": "Keller"})
    hass.states.async_set("sensor.ruhig", "7", MESS)
    entry = await _einrichten(hass, db, **{OPT_ATTR_GLOBS: ["sensor.*"], "startsperre": 0, **optionen})
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.neu", "2", {**MESS, "raum": "Dach"})
    await hass.async_block_till_done()
    await s.leeren()
    assert s._register["sensor.neu"][0] == db.register["sensor.neu"][0] and not s.puffer
    return s


async def test_nummern_und_staende_neu(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _laeuft(hass, db)
    nr = {e: v[0] for e, v in db.register.items()}
    # in der Sicherung gab es sensor.neu noch nicht, und sensor.ruhig stand noch auf 5
    db.register = {e: v for e, v in db.register.items() if e != "sensor.neu"}
    db.attribute = {}
    db.letzte = {"sensor.alt": (dt_util.utcnow() - timedelta(hours=5), 1.0, None, None), "sensor.ruhig": (dt_util.utcnow() - timedelta(hours=5), 5.0, None, None)}
    db.messung = []
    freezer.tick(60)
    db.register["sensor.anders"] = (nr["sensor.neu"], "mittel", "W")          # die Nummer hat jetzt eine andere
    hass.states.async_set("sensor.neu", "3", {**MESS, "raum": "Dach"})
    await hass.async_block_till_done()
    gemeldet, bis = len(s.fehler_log), s._geliefert_bis
    s._notfall_offen = s._ausnahmen_offen = False
    s._notfall_naechster = s._ausnahmen_naechster = dt_util.utcnow() + timedelta(hours=1)
    ersatz, versuche = _einmal(db, db.liefern)
    with patch.object(db, "liefern", ersatz):
        await s.leeren()
        assert s.offline and s.offen is not None and not s._attr_ids and not s._letzter_attr and s._startbestand_offen
        assert s._lebend_bis > bis, "was davor geliefert war, ist verloren: nicht als lückenlos melden"
        assert s._fehler_in_folge == 0 and s._naechster_versuch is None, "keine Wartezeit"
        assert s._notfall_offen and s._ausnahmen_offen and s._notfall_naechster is s._ausnahmen_naechster is None, "Sperre und Ausnahmen noch einmal setzen"
        await s.leeren()
        await s.leeren()
    assert not s.offline and not s.quarantaene and s.offen is None, list(s.fehler_log)
    assert versuche[0][0] == versuche[1][0] and versuche[0][1] == [nr["sensor.neu"]] and versuche[1][1] == [db.register["sensor.neu"][0]]
    assert db.register["sensor.neu"][0] != nr["sensor.neu"]
    ist = {(r[1], r[2]) for r in db.messung}
    assert ist == {(db.register["sensor.neu"][0], 3.0), (nr["sensor.ruhig"], 7.0)}, "auch, was sich nicht mehr ändert"
    assert [z for z in list(s.fehler_log)[gemeldet:] if "zurückgespielt" in z] and len([z for z in s.fehler_log if "zurückgespielt" in z]) == 1
    hass.states.async_set("sensor.alt", "9", {**MESS, "raum": "Keller"})
    await hass.async_block_till_done()
    await s.leeren()
    zeile = next(r for r in db.messung if r[2] == 9.0)
    assert zeile[4] is not None, "der Attributsatz geht noch einmal mit"


@pytest.mark.parametrize(("modus", "sperre_vorbei", "markiert"), [("null", True, 1), ("null", False, 0), ("verwerfen", True, 0)])
async def test_markierung_laufender_ausfaelle(hass: HomeAssistant, db, modus, sperre_vorbei, markiert) -> None:  # noqa: F811
    """Lücken-Modus „null“: Der Beginn des Ausfalls stand nur in der verlorenen Datenbank. In der Startsperre kommt er an ihrem Ende."""
    s = await _laeuft(hass, db, ungueltig_modus=modus)
    hass.states.async_set("sensor.alt", "unavailable", MESS)
    await hass.async_block_till_done()
    await s.leeren()
    if not sperre_vorbei:
        s._sperre_vorbei = None
    s.puffer = []
    s._datenbank_zurueckgespielt(Zurueckgespielt("x"))
    assert [(z.entity_id, z.wert_num) for z in s.puffer] == [("sensor.alt", None)] * markiert


async def test_vor_dem_ha_start_kein_startbestand(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _laeuft(hass, db)
    s._gestartet, s._startbestand_offen, s._lebend_bis = False, False, None
    s._datenbank_zurueckgespielt(Zurueckgespielt("x"))
    assert s.offline and not s._startbestand_offen and s._lebend_bis is None, "beides kommt mit dem HA-Start"
    s._lebend_bis, s._geliefert_bis = jetzt, _ = dt_util.utcnow(), None
    s._datenbank_zurueckgespielt(Zurueckgespielt("x"))
    assert s._lebend_bis == jetzt, "in diesem Lauf noch nichts geliefert"


@pytest.mark.parametrize("wann", ["Schema fehlt noch", "gleich wieder weg"])
async def test_noch_nicht_fertig(hass: HomeAssistant, db, freezer, wann: str) -> None:  # noqa: F811
    """Die Datenbank ist da, aber noch leer, oder fällt sofort wieder aus: puffern und später weitermachen."""
    from custom_components.lzs.db import SchemaFehler
    s = await _laeuft(hass, db)
    hass.states.async_set("sensor.neu", "3", MESS)
    await hass.async_block_till_done()
    ersatz, versuche = _einmal(db, db.liefern)
    fehler = SchemaFehler("Schema fehlt") if wann == "Schema fehlt noch" else ConnectionError("weg")
    with patch.object(db, "liefern", ersatz):
        await s.leeren()
        with patch.object(db, "schema_pruefen", side_effect=fehler):
            for _ in range(4):
                freezer.tick(301)
                await s.leeren()
            assert s.offline and len(versuche) == 1 and s._fehler_in_folge >= 4
        freezer.tick(301)
        await s.leeren()
    assert not s.offline and s.schema_sperre is None and not s.quarantaene and [r[2] for r in db.messung].count(3.0) == 1


async def test_unbekannte_nummer_nur_einmal_neu_laden(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    """Eine Entität fehlt in der Datenbank. Hilft das Neuladen nicht, geht die Lieferung wie bisher in die Quarantäne, der Rest weiter."""
    s = await _laeuft(hass, db)
    hass.states.async_set("sensor.neu", "3", MESS)
    hass.states.async_set("sensor.alt", "4", MESS)
    await hass.async_block_till_done()
    liefern, versuche = db.liefern, []

    async def immer(lief):
        versuche.append(lief.id)
        if any(d[2] == 3.0 for d in lief.datensaetze):
            raise asyncpg.exceptions.ForeignKeyViolationError("fehlt in entitaet")
        return await liefern(lief)

    with patch.object(db, "liefern", immer), patch.object(db, "register_laden", wraps=db.register_laden) as laden:
        await s.leeren()
        assert s.offline and s.offen.datenfehler == 1 and not s._fehler_in_folge
        for _ in range(6):
            freezer.tick(301)
            await s.leeren()
        assert laden.call_count == 1, "nur einmal"
    assert not s.offline and [q.datensaetze[0][2] for q in s.quarantaene] == [3.0]
    assert [r[2] for r in db.messung].count(4.0) == 1 and len([z for z in s.fehler_log if "gibt es in der Datenbank nicht mehr" in z]) == 1


async def test_der_import_merkt_es_auch(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Ein Eintrag, der nicht aufzeichnet, liefert nur beim Import: Dann lädt der die Nummern neu und macht weiter."""
    s = await _laeuft(hass, db)
    ein, versuche = Einleser(hass, s, "x"), []
    ein.plan = {"zaehler": {"roh_zeilen": 0}}

    async def arbeit(_strom) -> None:
        versuche.append(s.offline)
        if len(versuche) == 1:
            raise Zurueckgespielt("x")

    async def bereit() -> None:
        while s.offline:
            await s.leeren()

    with patch.object(ein, "_bereit", bereit), patch("custom_components.lzs.einlesen.IMPORT_WARTEN_S", 0):
        await ein._mit_wiederholung(arbeit, {}, dt_util.utcnow())
    assert versuche == [False, False] and not s.offline and any("zurückgespielt" in z for z in s.fehler_log)
