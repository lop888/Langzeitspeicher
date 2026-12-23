"""0.1.57: Befunde des gründlichen Prüfdurchgangs vom 21.12.2026 (B1 und B3; B2 siehe test_016_sperren_pg.py).

B1  Ein einzelner Sensor hielt die ganze Lieferung an: Einheit als Zahl, Einheit oder Zustandstext mit
    Null-Zeichen bzw. halbem Unicode-Zeichen. Das Registrieren scheiterte, galt als „db-server nicht
    erreichbar“ und wurde endlos wiederholt – dahinter kam nichts mehr an. Jetzt:
    a) Einheit, state_class und device_class nur noch als bereinigter Text (logik.merkmal_text),
       Texte ohne halbe Unicode-Zeichen (logik.text_bereinigen).
    b) Nimmt der db-server eine Entität trotzdem nicht an (Datenfehler an genau ihr), werden nur ihre
       Zeilen zurückgestellt; alles andere läuft weiter, alle 10 min ein neuer Versuch.
B3  Eine von Hand veränderte Paketdatei mit falschen Datentypen wurde geladen und blockierte dann die
    Lieferung. Jetzt gilt sie als unlesbar (bleibt liegen, wird gemeldet).

Gegenprobe: gegen den Code von 0.1.56 schlagen die Tests fehl, die das neue Verhalten erwarten.
Dieselben Fälle gegen die echte Datenbank: tests_extern/e2e/test_e2e_ungewoehnlich.py.
"""

from __future__ import annotations

from datetime import timedelta
import json
import os
from unittest.mock import patch
import uuid

import asyncpg
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs import logik
from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.schreiber import Zeile
from custom_components.lzs.warteschlange import Warteschlange

from schreiber_teile import im_schreiber
from test_integration import DATEN, FalscheDB, _einrichten, _liefern  # noqa: F401
from test_warteschlange_0131 import _z

EingabeFehler = asyncpg.exceptions._base.DataError   # wie asyncpg beim Verpacken eines Werts, der nicht passt


class StrengeDB(FalscheDB):
    """Lehnt beim Registrieren und Liefern ab, was PostgreSQL/asyncpg auch ablehnen (ganz oder gar nicht je Aufruf)."""

    def __init__(self) -> None:
        super().__init__()
        self.kaputt: set[str] = set()            # Entitäten, die das Register nicht annimmt
        self.kaputt_attr: set[bytes] = set()     # Attributsätze, die es nicht annimmt
        self.ohne_nummer: set[str] = set()       # Register antwortet, liefert aber keine Nummer
        self.nur_einzeln = False                 # Aufrufe mit mehreren Entitäten scheitern, einzeln geht es
        self.register_aufrufe: list[list] = []
        self.weg_nach: int | None = None         # Verbindung fällt nach so vielen Register-Aufrufen aus

    async def entitaeten_registrieren(self, neue):
        self._pruefen()
        self.register_aufrufe.append([n[0] for n in neue])
        if self.weg_nach is not None and len(self.register_aufrufe) > self.weg_nach:
            raise ConnectionError("db-server weg")
        if self.nur_einzeln and len(neue) > 1:
            raise asyncpg.exceptions.DataError("Stapel abgelehnt")
        for eid, einheit, art in neue:
            for wert in (eid, einheit, art):
                if wert is not None and not isinstance(wert, str):
                    raise EingabeFehler(f"invalid input for query argument: {wert!r} (expected str, got {type(wert).__name__})")
                if isinstance(wert, str) and "\x00" in wert:
                    raise asyncpg.exceptions.CharacterNotInRepertoireError('invalid byte sequence for encoding "UTF8": 0x00')
                if isinstance(wert, str):
                    try:
                        wert.encode("utf-8")
                    except UnicodeEncodeError as err:
                        raise EingabeFehler(f"invalid input for query argument: {err}") from err
            if eid in self.kaputt:
                raise asyncpg.exceptions.CheckViolationError(f'new row for relation "entitaet" violates check constraint ({eid})')
            if eid in self.ohne_nummer:
                from custom_components.lzs.db import RegisterFehler   # gibt es erst ab 0.1.57
                raise RegisterFehler(f"Register lieferte keine Nummer für {[eid]}")
        return await super().entitaeten_registrieren(neue)

    async def attribute_registrieren(self, neue):
        self._pruefen()
        if any(h in self.kaputt_attr for h, _ in neue):
            raise asyncpg.exceptions.InvalidTextRepresentationError("invalid input syntax for type json")
        return await super().attribute_registrieren(neue)

    async def liefern(self, lief):
        for r in lief.datensaetze:
            if r[3] is not None:
                r[3].encode("utf-8")         # wie asyncpg: UnicodeEncodeError bei halben Unicode-Zeichen
        return await super().liefern(lief)

    def einheit(self, eid):
        return self.register[eid][2]


@pytest.fixture
def db():
    return StrengeDB()


async def _takte(hass: HomeAssistant, entry, n: int = 3) -> None:
    for _ in range(n):
        await _liefern(hass, entry)


def _faellig(s) -> None:
    """Die Wartezeit bis zum nächsten Versuch für zurückgestellte Entitäten ist um."""
    s._zurueck_versuch = dt_util.utcnow() - timedelta(seconds=1)


# ------------------------------------------------------------------ B1 a) Bereinigen

def test_b1_text_bereinigen() -> None:
    assert logik.text_bereinigen("abc\x00def") == "abcdef"
    assert logik.text_bereinigen("abc\ud800def") == "abc?def"
    assert logik.text_bereinigen("\udc80") == "?"
    for unveraendert in ("", "W", "°C", "Störung <b>", "m³/h", "😀 an", "١٢٣"):
        assert logik.text_bereinigen(unveraendert) == unveraendert
    logik.text_bereinigen("abc\ud800def\x00").encode("utf-8")        # lässt sich senden


def test_b1_merkmal_text() -> None:
    m = logik.merkmal_text
    assert m(None) is None
    assert m("W") == "W" and m("") == "" and m("°C") == "°C"
    assert m("W\x00") == "W" and m("W\ud800") == "W?"
    assert m(5) == "5" and m(1.5) == "1.5" and m(True) == "True"
    assert m(["W"]) is None and m({"a": 1}) is None and m(("W",)) is None and m(b"W") is None
    assert m("W" * 300000) == "W" * 300000


def test_b1_zustand_ohne_zahl_wird_bereinigt() -> None:
    assert logik.wert_aufteilen("sensor", "abc\ud800", frozenset()) == (None, "abc?")
    assert logik.wert_aufteilen("sensor", "nan", frozenset()) == (None, "nan")
    assert logik.wert_aufteilen("sensor", "5", frozenset()) == (5.0, None)


@pytest.mark.parametrize(("attribute", "einheit"), [
    ({"unit_of_measurement": 5}, "5"),
    ({"unit_of_measurement": 1.5}, "1.5"),
    ({"unit_of_measurement": True}, "True"),
    ({"unit_of_measurement": "W\x00"}, "W"),
    ({"unit_of_measurement": "W\ud800"}, "W?"),
    ({"unit_of_measurement": ["W"]}, None),
    ({"unit_of_measurement": {"a": 1}}, None),
    ({"state_class": ["measurement"], "device_class": ["energy"]}, None),
    ({"state_class": 5, "device_class": 7, "unit_of_measurement": "kWh"}, "kWh"),
], ids=["zahl", "kommazahl", "wahr", "nullzeichen", "halbes_zeichen", "liste", "woerterbuch", "klassen_liste", "klassen_zahl"])
async def test_b1_ungewoehnliche_merkmale_halten_die_lieferung_nicht_an(hass: HomeAssistant, db: StrengeDB,
                                                                       attribute: dict, einheit) -> None:
    """0.1.56: Die Einheit ging ungeprüft ans Register. Zahl, Null-Zeichen oder halbes Zeichen hielten alles an
    („Register nicht erreichbar“, endlos), eine Liste brach das Ereignis mit einem TypeError ab."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.gut", "1")
    hass.states.async_set("sensor.wild", "5", attribute)
    hass.states.async_set("sensor.gut", "2")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut") == [(1.0, None), (2.0, None)], "die Werte des gesunden Sensors kommen an"
    assert db.werte("sensor.wild") == [(5.0, None)]
    assert db.einheit("sensor.wild") == einheit
    assert s.stats["schreibfehler"] == 0 and s.puffer_laenge == 0
    assert s.stats["nicht_registrierbar"] == []


async def test_b1_zustandstext_mit_halbem_zeichen(hass: HomeAssistant, db: StrengeDB) -> None:
    """0.1.56: Die Lieferung scheiterte bei jedem Versuch (UnicodeEncodeError), und beim Entladen ließ sich
    der Puffer nicht sichern."""
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.gut", "1")
    hass.states.async_set("sensor.text", "abc\ud800def")
    hass.states.async_set("sensor.gut", "2")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut") == [(1.0, None), (2.0, None)]
    assert db.werte("sensor.text") == [(None, "abc?def")]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_b1_logbuch_merkmale_bereinigt() -> None:
    """Das Index-Logbuch nimmt Einheit und Klassen auf demselben Weg."""
    from types import SimpleNamespace

    from custom_components.lzs.logbuch import _merkmale
    st = SimpleNamespace(attributes={"unit_of_measurement": 5, "device_class": ["energy"], "state_class": "total\x00"})
    assert _merkmale(st) == {"einheit": "5", "device_class": None, "state_class": "total"}
    assert _merkmale(None) == {"einheit": None, "device_class": None, "state_class": None}


# ------------------------------------------------------------------ B1 b) Zurückstellen

async def test_b1_nicht_registrierbare_entitaet_wird_zurueckgestellt_und_spaeter_geliefert(
        hass: HomeAssistant, db: StrengeDB) -> None:
    """Der db-server lehnt genau eine Entität ab: Ihre Zeilen warten, alle anderen kommen an. Sobald das
    Registrieren gelingt, werden die zurückgestellten Zeilen geliefert – jede genau einmal."""
    db.kaputt = {"sensor.kaputt"}
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.gut", "1")
    hass.states.async_set("sensor.kaputt", "10")
    hass.states.async_set("sensor.auch_gut", "7")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut") == [(1.0, None)] and db.werte("sensor.auch_gut") == [(7.0, None)]
    assert "sensor.kaputt" not in db.register
    assert s.stats["nicht_registrierbar"] == ["sensor.kaputt"] and s.stats["zurueckgestellt"] == 1
    assert s.puffer_laenge == 1, "die zurückgestellte Zeile zählt weiter als nicht ausgeliefert"
    assert s.stats["schreibfehler"] == 0, "kein Lieferfehler: die Lieferung läuft"
    meldung = [m for m in s.fehler_log if "sensor.kaputt lässt sich am db-server nicht registrieren" in m]
    assert len(meldung) == 1 and "alle anderen laufen weiter" in meldung[0]

    # weitere Werte: ohne neuen Versuch am db-server zurückstellen, nicht bei jedem Takt neu melden
    aufrufe = len(db.register_aufrufe)
    hass.states.async_set("sensor.kaputt", "11")
    hass.states.async_set("sensor.gut", "2")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut") == [(1.0, None), (2.0, None)]
    assert len(db.register_aufrufe) == aufrufe, "kein Register-Aufruf für die bekannte Entität"
    assert s.stats["zurueckgestellt"] == 2
    assert len([m for m in s.fehler_log if "nicht registrieren" in m]) == 1

    # Wartezeit um, der db-server lehnt weiter ab: wieder zurückgestellt, ohne neue Meldung
    _faellig(s)
    hass.states.async_set("sensor.gut", "3")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut")[-1] == (3.0, None)
    assert s.stats["zurueckgestellt"] == 2 and s.stats["nicht_registrierbar"] == ["sensor.kaputt"]
    assert len([m for m in s.fehler_log if "nicht registrieren" in m]) == 1

    # Ursache behoben: beim nächsten Versuch kommt alles an
    db.kaputt = set()
    _faellig(s)
    hass.states.async_set("sensor.gut", "4")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.kaputt") == [(10.0, None), (11.0, None)], "nichts verloren, nichts doppelt"
    assert s.stats["nicht_registrierbar"] == [] and s.stats["zurueckgestellt"] == 0 and s.puffer_laenge == 0
    assert s._zurueck == [] and s._zurueck_grund == {}


async def test_b1_ohne_nummer_vom_register(hass: HomeAssistant, db: StrengeDB) -> None:
    """Das Register antwortet, liefert für eine Entität aber keine Nummer (RegisterFehler)."""
    db.ohne_nummer = {"sensor.ohne"}
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.gut", "1")
    hass.states.async_set("sensor.ohne", "2")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut") == [(1.0, None)]
    assert s.stats["nicht_registrierbar"] == ["sensor.ohne"]


async def test_b1_stapel_scheitert_einzeln_geht_alles(hass: HomeAssistant, db: StrengeDB) -> None:
    """Liegt der Datenfehler nicht an einer einzelnen Entität, wird nichts zurückgestellt."""
    db.nur_einzeln = True
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    for i in range(4):
        hass.states.async_set(f"sensor.n{i}", str(i))
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert [db.werte(f"sensor.n{i}") for i in range(4)] == [[(float(i), None)] for i in range(4)]
    assert s.stats["nicht_registrierbar"] == [] and s._zurueck == [] and s.puffer_laenge == 0


async def test_b1_verbindung_faellt_beim_eingrenzen_aus(hass: HomeAssistant, db: StrengeDB) -> None:
    """Fällt der db-server aus, während einzeln registriert wird: alles bleibt im Puffer, nichts doppelt."""
    db.kaputt = {"sensor.kaputt"}
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.kaputt", "2")
    hass.states.async_set("sensor.b", "3")
    await hass.async_block_till_done()
    db.weg_nach = len(db.register_aufrufe) + 2     # Stapel scheitert, erste Einzel-Registrierung geht, dann weg
    await _liefern(hass, entry)
    assert len(s.puffer) == 3 and s._zurueck == [] and db.messung == []
    assert s.stats["schreibfehler"] == 1, "zählt als Verbindungsproblem und wird wiederholt"
    db.weg_nach = None
    await _takte(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)] and db.werte("sensor.b") == [(3.0, None)]
    assert s.stats["zurueckgestellt"] == 1 and len(db.messung) == 2


async def test_b1_attributsatz_abgelehnt_wert_kommt_ohne_attribute(hass: HomeAssistant, db: StrengeDB) -> None:
    entry = await _einrichten(hass, db, attribute_speichern=True, attribute_muster=["*"])
    s = entry.runtime_data.schreiber
    _json, h = logik.attribute_json({"farbe": "rot"})
    db.kaputt_attr = {h}
    hass.states.async_set("sensor.mit", "1", {"farbe": "rot"})
    hass.states.async_set("sensor.anders", "2", {"farbe": "blau"})
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.mit") == [(1.0, None)] and db.attr_ids("sensor.mit") == [None]
    assert db.werte("sensor.anders") == [(2.0, None)] and db.attr_ids("sensor.anders") != [None]
    assert s.stats["nicht_registrierbar"] == [] and s.puffer_laenge == 0
    assert any("Attribute von sensor.mit nimmt der db-server nicht an" in m for m in s.fehler_log)


async def test_b1_zurueckgestellte_zeilen_ueberstehen_das_neuladen(hass: HomeAssistant, db: StrengeDB) -> None:
    db.kaputt = {"sensor.kaputt"}
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.gut", "1")
    hass.states.async_set("sensor.kaputt", "10")
    hass.states.async_set("sensor.kaputt", "11")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert entry.runtime_data.schreiber.stats["zurueckgestellt"] == 2
    # erstes Neuladen: der db-server lehnt weiter ab. Die Zeilen kommen aus der Sicherung zurück; der
    # Startbestand trägt den letzten Wert der Entität nicht ein zweites Mal ein
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _takte(hass, entry)
    s = entry.runtime_data.schreiber
    assert s.stats["zurueckgestellt"] == 2 and sorted(z.wert_num for z in s._zurueck) == [10.0, 11.0]
    assert db.werte("sensor.gut") == [(1.0, None)]
    # zweites Neuladen: inzwischen behoben
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    db.kaputt = set()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.kaputt") == [(10.0, None), (11.0, None)]
    assert db.werte("sensor.gut") == [(1.0, None)]


async def test_b1_geretteter_rest_behaelt_seine_feste_id(hass: HomeAssistant, db: StrengeDB) -> None:
    """Ein geretteter Rest im Puffer trägt eine feste Lieferungs-ID (schützt nach einem Absturz vor doppeltem
    Schreiben). Werden Zeilen einer nicht registrierbaren Entität herausgenommen und fällt dann das Register
    aus, muss der kleinere Rest erkennbar bleiben und später unter derselben ID geliefert werden."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    rest = [_z("sensor.a", 1, 1.0), _z("sensor.kaputt", 2, 2.0), _z("sensor.b", 3, 3.0)]
    rid = uuid.uuid4()
    s.puffer, s._rest = list(rest), (rid, list(rest))
    assert s._rest_vorn() is not None
    db.kaputt = {"sensor.kaputt"}
    s._zurueck_grund = {"sensor.kaputt": "x"}       # schon bekannt: wird ohne Versuch herausgenommen
    s._zurueck_gemeldet = {"sensor.kaputt": "x"}
    db.register_ausfall = True
    assert not await s._lieferung_bilden()
    assert [z.wert_num for z in s._zurueck] == [2.0]
    assert s._rest is not None and s._rest[0] == rid and [z.wert_num for z in s._rest[1]] == [1.0, 3.0]
    assert s._rest_vorn() is not None and len(s.puffer) == 2
    db.register_ausfall = False
    await _takte(hass, entry)
    assert rid in db.lieferungen, "der Rest kam unter seiner festen ID an"
    assert db.werte("sensor.a") == [(1.0, None)] and db.werte("sensor.b") == [(3.0, None)]
    assert [z.wert_num for z in s._zurueck] == [2.0] and len(db.messung) == 2


async def test_b1_rest_nur_aus_zurueckgestellten_zeilen(hass: HomeAssistant, db: StrengeDB) -> None:
    """Besteht der gerettete Rest nur aus Zeilen der nicht registrierbaren Entität, darf er die Lieferung
    danach nicht aufhalten (ein leerer Rest ist erledigt)."""
    entry = await _einrichten(hass, db)
    db.ausfall = True
    hass.states.async_set("sensor.kaputt", "2")
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    db.ausfall = False
    db.kaputt = {"sensor.kaputt"}
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    await _takte(hass, entry)
    hass.states.async_set("sensor.gut", "7")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert db.werte("sensor.gut") == [(7.0, None)]
    assert [z.wert_num for z in s._zurueck] == [2.0] and s._rest is None


async def test_b1_paket_mit_nicht_registrierbarer_entitaet(hass: HomeAssistant, db: StrengeDB) -> None:
    """Auch in einem Paket der Warteschlange hält die Entität nichts an: Das Paket wird ohne ihre Zeilen
    neu geschrieben und geliefert, ihre Zeilen sind zurückgestellt."""
    db.kaputt = {"sensor.kaputt"}
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await s.warteschlange.ablegen([_z("sensor.a", 1, 1.0), _z("sensor.kaputt", 2, 2.0), _z("sensor.b", 3, 3.0)])
    await s.warteschlange.ablegen([_z("sensor.kaputt", 4, 4.0)])
    await s.warteschlange.ablegen([_z("sensor.a", 5, 5.0), _z("sensor.kaputt", 6, 6.0)])
    await _takte(hass, entry, 5)
    assert db.werte("sensor.a") == [(1.0, None), (5.0, None)] and db.werte("sensor.b") == [(3.0, None)]
    assert s.warteschlange.pakete == [] and os.listdir(s.warteschlange.ordner) == []
    assert sorted(z.wert_num for z in s._zurueck) == [2.0, 4.0, 6.0]
    db.kaputt = set()
    _faellig(s)
    hass.states.async_set("sensor.neu", "9")
    await hass.async_block_till_done()
    await _takte(hass, entry)
    assert sorted(w for w, _ in db.werte("sensor.kaputt")) == [2.0, 4.0, 6.0]
    assert len(db.messung) == 7, "jede Zeile genau einmal"


async def test_b1_obergrenze_und_alter(hass: HomeAssistant, db: StrengeDB) -> None:
    db.kaputt = {"sensor.kaputt"}
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    with im_schreiber("ZURUECK_MAX_ZEILEN", 3):
        s._zurueck_grund = {"sensor.kaputt": "x"}
        s._zurueck_gemeldet = {"sensor.kaputt": "x"}
        s._zurueckstellen([_z("sensor.kaputt", i, float(i), zaehler=(i == 0)) for i in range(5)])
    assert [z.wert_num for z in s._zurueck] == [0.0, 3.0, 4.0], "älteste Momentanwerte zuerst, der Zählerstand bleibt"
    assert s.stats["verworfen_zurueck"] == 2 and s.stats["zurueckgestellt"] == 3
    assert any("zurückgestellte Zeilen" in m and "verworfen" in m for m in s.fehler_log)
    # zu alt: beim nächsten Versuch nicht mehr einreihen
    alt = dt_util.utcnow() - timedelta(days=30)
    s._zurueck = [_z("sensor.kaputt", 0, 1.0, basis=alt), _z("sensor.kaputt", 0, 2.0)]
    _faellig(s)
    s._zurueck_einreihen()
    assert [z.wert_num for z in s.puffer] == [2.0] and s._zurueck == []
    assert s.stats["verworfen_zurueck"] == 3


def test_b1_eingabefehler_einordnung() -> None:
    from custom_components.lzs.db import RegisterFehler, ist_datenfehler, ist_eingabefehler
    for err in (EingabeFehler("x"), asyncpg.exceptions.CharacterNotInRepertoireError("x"), TypeError("x"),
                UnicodeEncodeError("utf-8", "\ud800", 0, 1, "x"), asyncpg.exceptions.NotNullViolationError("x"),
                RegisterFehler("x")):
        assert ist_eingabefehler(err), type(err)
    for err in (ConnectionError("x"), TimeoutError(), OSError("x"), RuntimeError("Keine Verbindung"),
                asyncpg.exceptions.InterfaceError("connection is closed"),
                asyncpg.exceptions.InsufficientPrivilegeError("x"), asyncpg.exceptions.UndefinedFunctionError("x")):
        assert not ist_eingabefehler(err), type(err)
    assert not ist_datenfehler(RegisterFehler("x")), "in der Lieferung selbst bleibt die Einordnung, wie sie war"


# ------------------------------------------------------------------ B3: Paketdateien mit falschen Typen

_GUT = ["sensor.gut", 5.0, None, None, None, "mittel", "W", False]
_GIFT = {
    "name_zahl": [123, 5.0, None, None, None, "mittel", "W", False],
    "name_null": [None, 5.0, None, None, None, "mittel", "W", False],
    "name_leer": ["", 5.0, None, None, None, "mittel", "W", False],
    "name_liste": [["sensor.x"], 5.0, None, None, None, "mittel", "W", False],
    "name_nullzeichen": ["sensor.gi\x00ft", 5.0, None, None, None, "mittel", "W", False],
    "name_halbes_zeichen": ["sensor.gi\ud800ft", 5.0, None, None, None, "mittel", "W", False],
    "wert_text": ["sensor.gift", "abc", None, None, None, "mittel", "W", False],
    "wert_liste": ["sensor.gift", [1, 2], None, None, None, "mittel", "W", False],
    "wert_wahr": ["sensor.gift", True, None, None, None, "mittel", "W", False],
    "wert_nan": ["sensor.gift", float("nan"), None, None, None, "mittel", "W", False],
    "wert_unendlich": ["sensor.gift", float("inf"), None, None, None, "mittel", "W", False],
    "text_zahl": ["sensor.gift", None, 17, None, None, "letzter", None, False],
    "text_woerterbuch": ["sensor.gift", None, {"a": 1}, None, None, "letzter", None, False],
    "art_unbekannt": ["sensor.gift", 5.0, None, None, None, "quatsch", "W", False],
    "art_null": ["sensor.gift", 5.0, None, None, None, None, "W", False],
    "einheit_liste": ["sensor.gift", 5.0, None, None, None, "mittel", ["W"], False],
    "einheit_woerterbuch": ["sensor.gift", 5.0, None, None, None, "mittel", {"e": "W"}, False],
    "zaehler_text": ["sensor.gift", 5.0, None, None, None, "mittel", "W", "ja"],
    "attribute_zahl": ["sensor.gift", 5.0, None, "ab12", 5, "mittel", "W", False],
    "attribute_kein_json": ["sensor.gift", 5.0, None, "ab12", "{kein json", "mittel", "W", False],
    "attribute_liste": ["sensor.gift", 5.0, None, "ab12", "[1]", "mittel", "W", False],
    "attribute_ohne_text": ["sensor.gift", 5.0, None, "ab12", None, "mittel", "W", False],
    "attribute_ohne_hash": ["sensor.gift", 5.0, None, None, "{}", "mittel", "W", False],
    "attribute_hash_kein_hex": ["sensor.gift", 5.0, None, "xyz", "{}", "mittel", "W", False],
    "zu_kurz": ["sensor.gift", 5.0, None, None, None, "mittel", "W"],
}


@pytest.mark.parametrize("fall", sorted(_GIFT))
def test_b3_zeile_mit_falschem_typ_wird_abgelehnt(fall: str) -> None:
    zeit = dt_util.utcnow().isoformat()
    with pytest.raises((ValueError, TypeError)):
        Zeile.aus_json_geprueft([zeit, *_GIFT[fall]])


def test_b3_zeit_muss_text_sein_und_zeile_eine_liste() -> None:
    for d in ([12345, *_GUT], {"zeit": "x"}, None, "text"):
        with pytest.raises((ValueError, TypeError)):
            Zeile.aus_json_geprueft(d)


def test_b3_eigene_zeilen_bleiben_lesbar() -> None:
    """Alles, was die Integration selbst schreibt, wird unverändert gelesen."""
    basis = dt_util.utcnow().replace(microsecond=0)
    attr_json, attr_hash = logik.attribute_json({"farbe": "rot", "n": 1})
    zeilen = [
        Zeile(basis, "sensor.a", 1.5, None, None, None, "mittel", "W", False),
        Zeile(basis, "sensor.a", -0.0, None, None, None, "mittel", None, False),
        Zeile(basis, "sensor.zaehler", 12345678.9, None, None, None, "letzter", "kWh", True),
        Zeile(basis, "sensor.ganz", 7, None, None, None, "mittel", "", False),
        Zeile(basis, "climate.x", None, "heat", attr_hash, attr_json, "letzter", None, False),
        Zeile(basis, "sensor.text", None, "Störung <b> 😀", None, None, "letzter", None, False),
        Zeile(basis, "sensor.a", None, None, None, None, "mittel", "W", False),          # Ausfall-Markierung
        Zeile(basis, "sensor.a#f1g", 2.0, None, None, None, "letzter", None, True),     # Fehler-Entität
    ]
    for z in zeilen:
        roh = json.loads(json.dumps(z.als_json()))
        assert Zeile.aus_json_geprueft(roh) == z == Zeile.aus_json(roh)
    assert Zeile.aus_json_geprueft([*zeilen[0].als_json(), "mehr", 1]) == zeilen[0], "zusätzliche Felder stören nicht"


_ALT = {   # was 0.1.56 selbst in ein Paket oder eine Sicherung schreiben konnte -> (Textwert, Einheit) nach dem Laden
    "einheit_ganzzahl": (["sensor.alt", 5.0, None, None, None, "mittel", 7, False], (None, "7")),
    "einheit_kommazahl": (["sensor.alt", 5.0, None, None, None, "mittel", 2.5, False], (None, "2.5")),
    "einheit_wahr": (["sensor.alt", 5.0, None, None, None, "mittel", True, False], (None, "True")),
    "einheit_nullzeichen": (["sensor.alt", 5.0, None, None, None, "mittel", "k\x00Wh", False], (None, "kWh")),
    "einheit_halbes_zeichen": (["sensor.alt", 5.0, None, None, None, "mittel", "W\ud800", False], (None, "W?")),
    "text_halbes_zeichen": (["sensor.alt", None, "a\ud800b", None, None, "letzter", None, False], ("a?b", None)),
    "text_nullzeichen": (["sensor.alt", None, "a\x00b", None, None, "letzter", None, False], ("ab", None)),
}


@pytest.mark.parametrize("fall", sorted(_ALT))
def test_b3_zeilen_einer_aelteren_version_werden_bereinigt_nicht_abgelehnt(fall: str) -> None:
    """0.1.56 schrieb solche Zeilen selbst in Pakete, während die Lieferung an genau ihnen stillstand. Würde
    0.1.57 sie ablehnen, blieben nach dem Update ganze Pakete (mit den Werten aller Entitäten) liegen."""
    roh, (text, einheit) = _ALT[fall]
    d = json.loads(json.dumps([dt_util.utcnow().isoformat(), *roh]))    # so, wie es in der Datei steht
    for lader in (Zeile.aus_json_geprueft, Zeile.aus_json):
        z = lader(d)
        assert (z.wert_text, z.einheit) == (text, einheit)
        json.dumps(z.als_json()).encode("utf-8")
        for s in (z.wert_text, z.einheit):
            if s is not None:
                s.encode("utf-8")
    assert Zeile.aus_json(json.loads(json.dumps(Zeile.aus_json(d).als_json()))) == Zeile.aus_json(d), "bleibt stabil"


async def test_b3_altes_paket_und_alte_sicherung_mit_zahl_als_einheit_kommen_an(
        hass: HomeAssistant, db: StrengeDB, hass_storage) -> None:
    """Der Fall nach dem Update von 0.1.56: Paket und gesicherter Puffer enthalten die Zeilen, an denen die
    Lieferung dort stand. Beides wird jetzt geliefert, die Entitäten stehen mit Text als Einheit im Register."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    ordner = hass.config.path(".storage", f"{DOMAIN}_{entry.entry_id}_warteschlange")
    basis = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=2)

    def z(sek: int, rest: list) -> list:
        return [(basis + timedelta(seconds=sek)).isoformat(), *rest]

    name = _paketdatei(ordner, basis, [
        z(1, _GUT),
        z(2, ["sensor.paket_zahl", 1.0, None, None, None, "mittel", 7, False]),
        z(3, ["sensor.paket_halb", None, "a\ud800b", None, None, "letzter", "W\ud800", False]),
        z(4, _GUT)], 30)
    hass_storage[f"{DOMAIN}_{entry.entry_id}_quarantaene"] = {"version": 1, "key": f"{DOMAIN}_{entry.entry_id}_quarantaene", "data": {
        "lieferungen": [], "nachliefern": [], "offen": None,
        "puffer": [z(40, ["sensor.puffer_zahl", 2.0, None, None, None, "mittel", 5, False]), z(41, _GUT)]}}
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    await _takte(hass, entry, 6)
    assert s.warteschlange.unlesbar == [] and name not in os.listdir(ordner), "das Paket ist geliefert und weg"
    assert len(db.werte("sensor.gut")) == 3
    assert db.werte("sensor.paket_zahl") == [(1.0, None)] and db.einheit("sensor.paket_zahl") == "7"
    assert db.werte("sensor.paket_halb") == [(None, "a?b")] and db.einheit("sensor.paket_halb") == "W?"
    assert db.werte("sensor.puffer_zahl") == [(2.0, None)] and db.einheit("sensor.puffer_zahl") == "5"
    assert s.stats["nicht_registrierbar"] == [] and s.stats["schreibfehler"] == 0 and not s._zurueck


def _paketdatei(ordner: str, basis, zeilen: list, versatz: int) -> str:
    pid = uuid.uuid4()
    erstellt = basis + timedelta(seconds=versatz)
    name = f"{erstellt:%Y%m%dT%H%M%S%f}_{pid}.json"
    os.makedirs(ordner, exist_ok=True)
    with open(os.path.join(ordner, name), "w", encoding="utf-8") as f:
        json.dump({"id": str(pid), "erstellt": erstellt.isoformat(), "zeilen": zeilen}, f)
    return name


async def test_b3_zeile_weit_nach_dem_erstellen_des_pakets(hass: HomeAssistant, tmp_path) -> None:
    basis = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=2)
    gut = _paketdatei(str(tmp_path), basis, [[(basis - timedelta(seconds=5)).isoformat(), *_GUT]], 0)
    knapp = _paketdatei(str(tmp_path), basis, [[(basis + timedelta(hours=23)).isoformat(), *_GUT]], 1)
    zukunft = _paketdatei(str(tmp_path), basis, [["9999-12-31T23:59:59+00:00", *_GUT]], 2)
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json_geprueft)
    assert await ws.laden() == 2
    assert ws.unlesbar == [zukunft] and sorted(p.dateiname for p in ws.pakete) == sorted([gut, knapp])


@pytest.mark.parametrize("fall", ["name_liste", "wert_liste", "wert_text", "einheit_liste", "attribute_kein_json",
                                  "text_zahl", "wert_unendlich", "art_unbekannt"])
async def test_b3_vergiftetes_paket_bleibt_liegen_der_rest_wird_geliefert(hass: HomeAssistant, db: StrengeDB,
                                                                         fall: str) -> None:
    """0.1.56: Das Paket wurde geladen; je nach Fall scheiterte dann jeder Lieferversuch an derselben Zeile
    (nichts dahinter kam mehr an) oder der unbrauchbare Wert landete in der Datenbank."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    ordner = hass.config.path(".storage", f"{DOMAIN}_{entry.entry_id}_warteschlange")
    basis = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=2)

    def z(sek: int, rest: list) -> list:
        return [(basis + timedelta(seconds=sek)).isoformat(), *rest]

    _paketdatei(ordner, basis, [z(1, _GUT), z(2, _GUT)], 30)
    gift = _paketdatei(ordner, basis, [z(11, _GUT), z(12, _GIFT[fall]), z(13, _GUT)], 31)
    _paketdatei(ordner, basis, [z(21, _GUT), z(22, _GUT)], 32)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.neu", "42")
    await hass.async_block_till_done()
    await _takte(hass, entry, 6)
    assert len(db.werte("sensor.gut")) == 4, "die Pakete davor und dahinter kommen an"
    assert db.werte("sensor.neu") == [(42.0, None)], "neue Werte laufen weiter"
    assert s.warteschlange.unlesbar == [gift] and os.listdir(ordner) == [gift], "das veränderte Paket bleibt liegen"
    assert "sensor.gift" not in db.register and s.stats["schreibfehler"] == 0


async def test_b3_schreiber_liest_pakete_streng(hass: HomeAssistant, db: StrengeDB) -> None:
    entry = await _einrichten(hass, db)
    assert entry.runtime_data.schreiber.warteschlange._zeile_aus_json == Zeile.aus_json_geprueft
