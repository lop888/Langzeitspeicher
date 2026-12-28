"""Integrationstests in einer echten Home-Assistant-Testinstanz.

Die Datenbank ist hier eine Attrappe, die das Verhalten des db-servers nachbildet
(Register, Lieferung mit Kontrolle, Doppelerkennung, Ausfall, Datenfehler).
Den echten SQL-Weg prüft tests/test_db_pg.py gegen PostgreSQL.

    pip install pytest-homeassistant-custom-component asyncpg
    python3 -m pytest tests/ -q
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

import asyncio

from homeassistant import config_entries
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er, label_registry as lr
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import LieferFehler, Lieferung
from schreiber_teile import im_schreiber

DATEN = {
    "host": "db", "port": 5432, "database": "homeassistant",
    "schema": "lzs", "username": "lzs_writer", "password": "x",
}


class FalscheDB:
    """Bildet den db-server nach."""

    def __init__(self, *_a, **_k) -> None:
        self.register: dict[str, tuple[int, str, str | None]] = {}
        self.attribute: dict[bytes, int] = {}
        self.attribut_aufrufe = 0
        self.messung: list[tuple] = []
        self.letzte: dict[str, tuple] = {}
        self.lieferungen: set = set()
        self.ausfall = False
        self.register_ausfall = False
        self.datenfehler = False
        self.fehler_werte: set = set()  # Lieferung mit einem dieser Werte -> Datenfehler
        self.liefer_aufrufe = 0
        self.art_gesetzt: list = []
        self.fest: set = set()
        self.alias: dict = {}
        self.art_ausfall = False
        self.version = 4

    mit_ausfall = False
    # 0.1.22+: Schema-Infos fürs Board, 0.1.24+: Fehler-Entitäten (SQL 013), 0.1.26+: Ausnahmen (SQL 843)
    schema_info: dict = {}
    mit_fehler = False

    async def fehler_ausnahmen_lesen(self):
        return []

    async def fehler_ausnahmen_setzen(self, muster):
        return len(muster)

    async def verbinden(self): ...
    async def schliessen(self): ...
    async def schema_pruefen(self): return 4
    async def register_laden(self): return dict(self.register)
    async def nach_dem_lebenszeichen(self): return None
    async def letzte_werte_laden(self):
        self._pruefen()
        return {k: (v + (None,))[:4] for k, v in self.letzte.items()}

    async def zeilen_bis(self, fragen):
        """Wie db.zeilen_bis: letzte Rohzeile bis zu einem Zeitpunkt."""
        self._pruefen()
        aus = []
        for nr, zeit in fragen:
            r = max((r for r in self.messung if r[1] == nr and r[0] <= zeit), key=lambda r: r[0], default=None)
            aus.append(None if r is None else (r[0], r[2], r[3]))
        return aus

    async def fehlende_datensaetze(self, lief):
        """Wie db.fehlende_datensaetze: jeder Datensatz einzeln, mit Anzahl."""
        self._pruefen()
        if lief.id in self.lieferungen:
            return []
        vorhanden: dict = {}
        for r in self.messung:
            k = (r[0], r[1], r[2], r[3], r[4])
            vorhanden[k] = vorhanden.get(k, 0) + 1
        fehlt = []
        for r in lief.datensaetze:
            k = (r[0], r[1], r[2], r[3], r[4])
            if vorhanden.get(k, 0) > 0:
                vorhanden[k] -= 1
            else:
                fehlt.append(r)
        return fehlt

    def _pruefen(self):
        if self.ausfall:
            raise ConnectionError("db-server weg")

    async def entitaeten_registrieren(self, neue):
        self._pruefen()
        if self.register_ausfall:
            raise ConnectionError("Register weg")
        for eid, einheit, art in neue:
            if eid not in self.register:
                self.register[eid] = (len(self.register) + 1, art, einheit)
        return {eid: self.register[eid] for eid, _, _ in neue}

    async def attribute_registrieren(self, neue):
        self._pruefen()
        self.attribut_aufrufe += len(neue)
        return {h: self.attribute.setdefault(h, len(self.attribute) + 1) for h, _ in neue}

    async def art_setzen(self, liste, art):
        """Wie setze_art: nur echte entity_ids, setzt art_fest."""
        if self.art_ausfall:
            raise ConnectionError("setze_art weg")
        self.art_gesetzt.append((tuple(liste), art))
        n = 0
        for eid in liste:
            if eid in self.register:
                nr, _a, einheit = self.register[eid]
                self.register[eid] = (nr, art, einheit)
                self.fest.add(eid)
                n += 1
        return n

    async def art_fest_laden(self):
        return set(self.fest) | {a for a, e in self.alias.items() if e in self.fest}

    async def alias_laden(self):
        return dict(self.alias)

    async def liefern(self, lief):
        self.liefer_aufrufe += 1
        self._pruefen()
        if lief.id in self.lieferungen:
            return "schon_erhalten"
        if self.datenfehler or any(r[2] in self.fehler_werte for r in lief.datensaetze):
            raise asyncpg.exceptions.DataError("invalid byte sequence")
        self.lieferungen.add(lief.id)
        self.messung.extend(lief.datensaetze)
        # letzter_wert wie in db.liefern pflegen (letzter gültiger Wert, Ausfall)
        nr_zu_eid = {v[0]: k for k, v in self.register.items()}
        for zeit, nr, num, text, _a in sorted(lief.datensaetze, key=lambda r: r[0]):
            eid = nr_zu_eid.get(nr)
            alt = self.letzte.get(eid)
            if num is None and text is None:
                if alt is None:
                    self.letzte[eid] = (zeit, None, None, zeit)
                elif alt[3] is None and zeit >= alt[0]:
                    self.letzte[eid] = (alt[0], alt[1], alt[2], zeit)
            elif alt is None or zeit >= alt[0]:
                # ältere gültige Werte beenden keinen späteren Ausfall (wie db.liefern)
                laeuft = alt is not None and alt[3] is not None and zeit <= alt[3]
                self.letzte[eid] = (zeit, num, text, alt[3] if laeuft else None)
        return "ok"

    async def zustand(self):
        self._pruefen()
        return {"jobs": 9, "jobs_fehler": 0, "jobs_fehler_liste": [],
                "lieferungen_24h": len(self.lieferungen), "zeilen_24h": len(self.messung),
                "abweichungen_24h": 0}

    async def groessen(self):
        return []

    # Hilfen für die Tests
    def nr(self, eid):
        return self.register[eid][0]

    def werte(self, eid):
        nr = self.nr(eid)
        return [(r[2], r[3]) for r in self.messung if r[1] == nr]

    def attr_ids(self, eid):
        nr = self.nr(eid)
        return [r[4] for r in self.messung if r[1] == nr]


@pytest.fixture
def db():
    return FalscheDB()


# Ab 0.1.11 werden Attribute nur für Ausgewählte gespeichert. Tests der Attribut-Logik
# wählen alle Entitäten aus.
ALLE_ATTRIBUTE = ["*"]


async def _einrichten(hass: HomeAssistant, db: FalscheDB, **optionen) -> MockConfigEntry:
    optionen.setdefault("startsperre", 0)
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, **optionen},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def _liefern(hass: HomeAssistant, entry, sofort: bool = True) -> None:
    s = entry.runtime_data.schreiber
    if sofort:
        s._naechster_versuch = None  # Wartezeit nach Fehlern im Test überspringen
    await s.leeren()
    await hass.async_block_till_done()


def _label(hass, name):
    return lr.async_get(hass).async_create(name).label_id


def _entitaet(hass, object_id, labels=()):
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", object_id, suggested_object_id=object_id)
    if labels:
        reg.async_update_entity(e.entity_id, labels=set(labels))
    return e.entity_id


# --------------------------------------------------------------- Grundlagen

async def test_schreibt_und_liefert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.leistung", "100", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.leistung", "120.5", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.wetter", "Sonnig")
    hass.states.async_set("binary_sensor.tuer", "on")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.leistung") == [(100.0, None), (120.5, None)]
    assert db.werte("sensor.wetter") == [(None, "Sonnig")]
    assert db.werte("binary_sensor.tuer") == [(1.0, None)]
    assert entry.runtime_data.schreiber.puffer_laenge == 0


async def test_lieferung_ueber_takt(hass: HomeAssistant, db: FalscheDB) -> None:
    await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert db.werte("sensor.a") == [(1.0, None)]


async def test_nur_attributaenderung_ignoriert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1", {"x": 1})
    hass.states.async_set("sensor.a", "1", {"x": 2})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)]


async def test_null_zeichen_blockiert_nicht(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.t", "ab\x00c", {"x": "y\x00"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.t") == [(None, "abc")]


# --------------------------------------------------------------- Attribute

async def test_attribute_nur_bei_aenderung(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    for w in ("1", "2", "3"):
        hass.states.async_set("sensor.a", w, {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.a", "4", {"unit_of_measurement": "W", "neu": 1})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    ids = db.attr_ids("sensor.a")
    assert ids[0] is not None and ids[1] is None and ids[2] is None
    assert ids[3] is not None and ids[3] != ids[0]


async def test_gleiche_attribute_mehrerer_entitaeten(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    for eid in ("sensor.a", "sensor.b", "sensor.c"):
        hass.states.async_set(eid, "1", {"unit_of_measurement": "W", "device_class": "power"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.attribut_aufrufe == 1  # ein Satz, einmal registriert
    assert {db.attr_ids(e)[0] for e in ("sensor.a", "sensor.b", "sensor.c")} == {1}


async def test_attribut_merker_wird_woechentlich_geleert(hass: HomeAssistant, db: FalscheDB) -> None:
    """010 löscht Sätze nach 30 Tagen ohne Nachschlagen: Die Integration muss eine
    gemerkte Nummer spätestens nach 7 Tagen neu beim Server bestätigen."""
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    s = entry.runtime_data.schreiber
    attr = {"unit_of_measurement": "W", "device_class": "power"}
    hass.states.async_set("sensor.a", "1", attr)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.attribut_aufrufe == 1
    s._attr_ids_seit = dt_util.utcnow() - timedelta(days=6, hours=23)
    hass.states.async_set("sensor.b", "1", attr)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.attribut_aufrufe == 1          # noch gemerkt
    s._attr_ids_seit = dt_util.utcnow() - timedelta(days=7, minutes=1)
    hass.states.async_set("sensor.c", "1", attr)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.attribut_aufrufe == 2          # neu nachgeschlagen
    assert dt_util.utcnow() - s._attr_ids_seit < timedelta(minutes=1)
    assert {db.attr_ids(e)[0] for e in ("sensor.a", "sensor.b", "sensor.c")} == {1}


async def test_attribut_bei_pufferueberlauf_nicht_verloren(hass: HomeAssistant, db: FalscheDB) -> None:
    """Audit 1: verworfene Zeile mit neuem Attributsatz darf ihn nicht verlieren."""
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE, puffer_max=2)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1", {"farbe": "rot"})
    hass.states.async_set("sensor.b", "1")
    hass.states.async_set("sensor.c", "1")  # verdrängt sensor.a (älteste)
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    # 0.1.61: aus dem Puffer verdrängt, aber als letzter Stand von sensor.a aufgehoben – nichts verloren
    assert [z.entity_id for z in s.puffer] == ["sensor.b", "sensor.c"] and list(s._verworfen_stand) == ["sensor.a"]
    assert s.stats["verworfen_puffer"] == 0
    db.ausfall = False
    await _liefern(hass, entry)
    # Wieder derselbe Attributsatz: muss jetzt mitgesendet werden
    hass.states.async_set("sensor.a", "2", {"farbe": "rot"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]
    assert None not in db.attr_ids("sensor.a")


async def test_attribut_wandert_auf_naechste_zeile(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE, puffer_max=2)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1", {"farbe": "rot"})
    hass.states.async_set("sensor.a", "2", {"farbe": "rot"})  # gleicher Satz, ohne Attribute gepuffert
    hass.states.async_set("sensor.b", "1")  # verdrängt die erste Zeile von sensor.a
    await hass.async_block_till_done()
    assert [z.attr_json is not None for z in entry.runtime_data.schreiber.puffer] == [True, False]
    db.ausfall = False
    await _liefern(hass, entry)
    # Satz ist auf die verbleibende Zeile gewandert; 0.1.61: die verdrängte geht als letzter Stand noch mit
    assert sorted(db.werte("sensor.a")) == [(1.0, None), (2.0, None)]
    assert db.attr_ids("sensor.a") == [1, 1]


async def test_attribut_bei_db_ausfall(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1", {"farbe": "rot"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.ausfall = False
    await _liefern(hass, entry)
    assert db.attr_ids("sensor.a") == [1]


# -------------------------------------------------------------- Filter/Beta

async def test_filter_ausschluss_und_rangfolge(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(
        hass, db, exc_domains=["sensor"], inc_entities=["sensor.wichtig"], exc_globs=["light.*_test"]
    )
    for eid in ("sensor.egal", "sensor.wichtig", "light.flur", "light.flur_test"):
        hass.states.async_set(eid, "1" if eid.startswith("sensor") else "on")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert set(db.register) == {"sensor.wichtig", "light.flur"}


async def test_label_regel_wirkt_ohne_neustart(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, standard="nichts", inc_labels=["ltss"])
    eid = _entitaet(hass, "mit_label")
    hass.states.async_set(eid, "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert eid not in db.register
    label = _label(hass, "ltss")
    er.async_get(hass).async_update_entity(eid, labels={label})
    await hass.async_block_till_done()
    hass.states.async_set(eid, "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(eid) == [(2.0, None)]


async def test_eigene_entitaeten_nie_auch_mit_beta_label(hass: HomeAssistant, db: FalscheDB) -> None:
    """Audit 4: Test-Label an einer eigenen Diagnose-Entität darf keine Rückkopplung erzeugen."""
    label = _label(hass, "ltss_test")
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_modus="nur_label", beta_label=label)
        reg = er.async_get(hass)
        eigene = [e.entity_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)]
        assert eigene
        for e in eigene:
            reg.async_update_entity(e, labels={label})
        fremd = _entitaet(hass, "fremd", [label])
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        s._melden()
        hass.states.async_set(fremd, "1")
        await hass.async_block_till_done()
        await _liefern(hass, entry)
        assert not any(e in db.register for e in eigene)
        assert db.werte(fremd) == [(1.0, None)]
        s.vorschau_aktualisieren()
        assert s.stats["gespeicherte_entitaeten"] == 1  # Audit 8: zeigt, was wirklich geschrieben wird


async def test_unbekannter_beta_modus_schreibt_nichts(hass: HomeAssistant, db: FalscheDB) -> None:
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_modus="kaputt")
        hass.states.async_set("sensor.a", "1")
        await hass.async_block_till_done()
        await _liefern(hass, entry)
        assert db.messung == []


async def test_zeitfenster_wechsel_waehrend_ausfall(hass: HomeAssistant, db: FalscheDB) -> None:
    """Audit 10: keine verspätete Lücke, wenn der Ausfall in eine Pause fiel."""
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_modus="zeitfenster",
                                  beta_fenster_start=0, beta_fenster_laenge=60,
                                  ungueltig_modus="uebergang")
        hass.states.async_set("sensor.a", "1")
        await hass.async_block_till_done()
        # Fenster zu
        hass.config_entries.async_update_entry(entry, options={**entry.options, "beta_fenster_laenge": 0})
        await hass.async_block_till_done()
        hass.states.async_set("sensor.a", "unavailable")
        await hass.async_block_till_done()
        # Fenster wieder auf, Sensor meldet weiter einen ungültigen Zustand
        hass.config_entries.async_update_entry(entry, options={**entry.options, "beta_fenster_laenge": 60})
        await hass.async_block_till_done()
        hass.states.async_set("sensor.a", "unknown")
        await hass.async_block_till_done()
        await _liefern(hass, entry)
        assert db.werte("sensor.a") == [(1.0, None)]  # keine NULL-Markierung


# ----------------------------------------------------------- Ungültige Werte

async def test_ungueltig_verwerfen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    for w in ("1", "unknown", "unavailable", "2"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


async def test_gueltig_unavailable_gueltig(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, ungueltig_modus="uebergang")
    for w in ("1", "unavailable", "2"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (None, None), (2.0, None)]


async def test_mehrfach_unavailable_uebergang(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, ungueltig_modus="uebergang")
    for w in ("1", "unavailable", "unknown", "unavailable", "2", "unknown"):
        hass.states.async_set("sensor.a", w)
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (None, None), (2.0, None), (None, None)]


async def test_null_markierung_ueber_zwei_lieferungen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, ungueltig_modus="uebergang")
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    hass.states.async_set("sensor.a", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (None, None)]


async def test_null_per_label_ueberschrieben(hass: HomeAssistant, db: FalscheDB) -> None:
    label = _label(hass, "zaehler")
    entry = await _einrichten(hass, db, null_labels=[label])
    eid = _entitaet(hass, "zaehler", [label])
    await hass.async_block_till_done()
    for w in ("5", "unknown", "unavailable"):
        hass.states.async_set(eid, w)
    hass.states.async_set("sensor.normal", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte(eid) == [(5.0, None), (None, None), (None, None)]
    assert "sensor.normal" not in db.register


async def test_startsperre(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, startsperre=60, ungueltig_modus="null")
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")  # in der Sperre: still verworfen
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert s.stats["verworfen_start"] == 1
    s._start_bis = dt_util.utcnow() - timedelta(seconds=1)  # Sperre vorbei
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None), (None, None)]


# ------------------------------------------------- Ausfall, Fehler, Quarantäne

async def test_ausfall_puffer_bleibt_und_wird_nachgeliefert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert s.puffer_laenge == 1 and s.stats["schreibfehler"] >= 1
    db.ausfall = False
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]
    assert s.puffer_laenge == 0


async def test_fehler_bei_registrierung(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    db.register_ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert s.offen is None and len(s.puffer) == 1  # Zeile zurück im Puffer
    db.register_ausfall = False
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)]


async def test_wartezeit_nach_fehlern(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    fehler = s.stats["schreibfehler"]
    await _liefern(hass, entry, sofort=False)  # in der Wartezeit: kein neuer Versuch
    assert s.stats["schreibfehler"] == fehler
    assert s._naechster_versuch is not None
    db.ausfall = False
    await _liefern(hass, entry)
    assert s._fehler_in_folge == 0 and s._naechster_versuch is None


async def test_keine_doppelte_lieferung(hass: HomeAssistant, db: FalscheDB) -> None:
    """Bestätigung geht verloren: dieselbe Lieferung kommt nochmal, wird nicht doppelt geschrieben."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    original = db.liefern

    async def bestaetigung_verloren(lief):
        await original(lief)
        raise ConnectionError("Antwort verloren")

    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    db.liefern = bestaetigung_verloren
    await _liefern(hass, entry)
    assert s.offen is not None
    db.liefern = original
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)]
    assert s.offen is None


async def test_kontrollfehler_wird_nicht_bestaetigt(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    original = db.liefern
    versuche = 0

    async def einmal_falsch(lief):
        nonlocal versuche
        versuche += 1
        if versuche == 1:
            raise LieferFehler("Kontrolle weicht ab")
        return await original(lief)

    db.liefern = einmal_falsch
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert db.messung == [] and s.offen is not None
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


async def test_datenfehler_quarantaene_blockiert_nicht(hass: HomeAssistant, db: FalscheDB) -> None:
    """Audit 5: dauerhaft fehlerhafte Lieferung blockiert nicht alles Weitere."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.datenfehler = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    for _ in range(3):
        await _liefern(hass, entry)
    assert s.offen is None and len(s.quarantaene) == 1 and s.quarantaene_zeilen == 1
    # Neue Daten laufen weiter
    db.datenfehler = False
    hass.states.async_set("sensor.b", "5")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.b") == [(5.0, None)]
    # Quarantäne bleibt über einen Neustart erhalten und lässt sich nachliefern
    gespeichert = await s._store.async_load()
    assert len(gespeichert["lieferungen"]) == 1
    antwort = await hass.services.async_call(DOMAIN, "quarantaene_wiederholen", {},
                                             blocking=True, return_response=True)
    assert list(antwort.values())[0] == {"geliefert": 1, "davon_teilweise": 0, "schon_vorhanden": 0, "verbleibend": 0, "gesperrt": 0, "zeilen_mit_datenfehler": 0}
    assert db.werte("sensor.a") == [(1.0, None)]
    assert s.quarantaene == []


async def test_puffergrenze_zaehler_vor_schalter(hass: HomeAssistant, db: FalscheDB) -> None:
    """Audit 2: Art 'letzter' (Schalter) ist kein Zähler, nur state_class zählt."""
    entry = await _einrichten(hass, db, puffer_max=2)
    db.ausfall = True
    hass.states.async_set("sensor.zaehler", "10", {"state_class": "total_increasing"})
    hass.states.async_set("switch.licht", "on")
    hass.states.async_set("sensor.leistung", "1")
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    # verdrängt, obwohl Art 'letzter'; 0.1.61: der letzte Stand des Schalters kommt trotzdem noch an
    assert [z.entity_id for z in s.puffer] == ["sensor.zaehler", "sensor.leistung"]
    db.ausfall = False
    await _liefern(hass, entry)
    assert db.werte("sensor.zaehler") == [(10.0, None)]
    assert db.werte("sensor.leistung") == [(1.0, None)]
    assert db.werte("switch.licht") == [(1.0, None)]


async def test_null_markierung_hat_vorrang_im_puffer(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, puffer_max=2, ungueltig_modus="null")
    db.ausfall = True
    hass.states.async_set("sensor.a", "unavailable")
    hass.states.async_set("sensor.b", "1")
    hass.states.async_set("sensor.c", "1")
    await hass.async_block_till_done()
    db.ausfall = False
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(None, None)]


# ------------------------------------------------------- Art und Einheit

async def test_art_aus_state_class_und_ui(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, art_letzter=["sensor.windrichtung"])
    hass.states.async_set("sensor.zaehler", "10", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.leistung", "5", {"state_class": "measurement"})
    hass.states.async_set("sensor.windrichtung", "270", {"state_class": "measurement"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.register["sensor.zaehler"][1] == "letzter"
    assert db.register["sensor.leistung"][1] == "mittel"
    # UI-Art gilt auch für Entitäten, die erst nach der Einstellung registriert werden
    assert db.register["sensor.windrichtung"][1] == "letzter"
    assert (("sensor.windrichtung",), "letzter") in db.art_gesetzt


async def test_neue_zaehler_ohne_state_class_letzter(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.kwh_ohne", "1234.5", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.akku_rest", "4.2", {"unit_of_measurement": "kWh",
                                                      "state_class": "measurement"})
    hass.states.async_set("sensor.wasser", "88.1", {"unit_of_measurement": "m³"})
    hass.states.async_set("sensor.wind_richtung", "350", {"unit_of_measurement": "°"})
    hass.states.async_set("sensor.sonne_azimut", "180", {"unit_of_measurement": "°"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.register["sensor.kwh_ohne"][1] == "letzter"
    assert db.register["sensor.akku_rest"][1] == "mittel"
    assert db.register["sensor.wasser"][1] == "letzter"
    assert db.register["sensor.wind_richtung"][1] == "letzter"
    assert db.register["sensor.sonne_azimut"][1] == "mittel"
    assert db.art_gesetzt == []  # neue Entitäten: Art kommt mit der Registrierung


async def test_vorhandene_werden_hochgestuft_nicht_festgelegte(hass: HomeAssistant, db: FalscheDB) -> None:
    db.register["sensor.kwh_alt"] = (1, "mittel", "kWh")
    db.register["sensor.kwh_fest"] = (2, "mittel", "kWh")
    db.register["sensor.kwh_ui"] = (3, "mittel", "kWh")
    db.register["sensor.leistung"] = (4, "mittel", "W")
    db.register["sensor.zaehler_neuer_name"] = (5, "mittel", "kWh")  # Alias
    db.register["sensor.zaehler_alt"] = (5, "mittel", "kWh")
    db.alias["sensor.zaehler_neuer_name"] = "sensor.zaehler_alt"
    db.register["sensor.immer_letzter"] = (6, "letzter", None)
    db.fest.add("sensor.kwh_fest")
    entry = await _einrichten(hass, db, art_mittel=["sensor.kwh_ui"])
    db.art_gesetzt.clear()
    for eid in ("sensor.kwh_alt", "sensor.kwh_fest", "sensor.kwh_ui", "sensor.zaehler_neuer_name"):
        hass.states.async_set(eid, "10", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.leistung", "5", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.immer_letzter", "5", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    # ein Aufruf, Alias auf den echten Namen übersetzt
    assert db.art_gesetzt == [(("sensor.kwh_alt", "sensor.zaehler_alt"), "letzter")]
    assert db.register["sensor.kwh_alt"][1] == "letzter"
    assert db.register["sensor.zaehler_alt"][1] == "letzter"
    assert db.register["sensor.kwh_fest"][1] == "mittel"   # festgelegt: bleibt
    assert db.register["sensor.kwh_ui"][1] == "mittel"     # in der UI auf mittel: bleibt
    assert db.register["sensor.leistung"][1] == "mittel"
    assert db.register["sensor.immer_letzter"][1] == "letzter"  # nie zurück
    # Werte unverändert geliefert
    assert db.werte("sensor.kwh_alt") == [(10.0, None)]
    # zweite Runde: nichts mehr zu tun
    hass.states.async_set("sensor.kwh_alt", "11", {"unit_of_measurement": "kWh"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert len(db.art_gesetzt) == 1


async def test_hochstufen_bei_fehler_wiederholt(hass: HomeAssistant, db: FalscheDB) -> None:
    db.register["sensor.kwh_alt"] = (1, "mittel", "kWh")
    entry = await _einrichten(hass, db)
    db.art_ausfall = True
    hass.states.async_set("sensor.kwh_alt", "10", {"unit_of_measurement": "kWh"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.kwh_alt") == [(10.0, None)]  # Lieferung hängt nicht daran
    assert db.register["sensor.kwh_alt"][1] == "mittel"
    db.art_ausfall = False
    await _liefern(hass, entry)
    assert db.register["sensor.kwh_alt"][1] == "letzter"


async def test_einheitenwechsel_wird_gemeldet(hass: HomeAssistant, db: FalscheDB) -> None:
    db.register["sensor.p"] = (1, "mittel", "W")
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.p", "1.5", {"unit_of_measurement": "kW"})
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert s.stats["einheit_abweichend"] == ["sensor.p"]
    await _liefern(hass, entry)
    assert db.werte("sensor.p") == [(1.5, None)]  # unverändert gespeichert


# --------------------------------------------------- Start und Aufräumen

async def test_startbestand_nach_neustart(hass: HomeAssistant, db: FalscheDB) -> None:
    """Unveränderter Wert: nichts schreiben. Während der Pause geändert: nachtragen."""
    jetzt = dt_util.utcnow()
    hass.states.async_set("sensor.gleich", "5")
    hass.states.async_set("sensor.geaendert", "8")
    hass.states.async_set("sensor.neu", "3")
    hass.states.async_set("sensor.kaputt", "unavailable")
    await hass.async_block_till_done()
    db.register.update({"sensor.gleich": (1, "mittel", None), "sensor.geaendert": (2, "mittel", None)})
    db.letzte = {
        "sensor.gleich": (jetzt - timedelta(hours=1), 5.0, None),
        "sensor.geaendert": (jetzt - timedelta(hours=1), 7.0, None),
    }
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.werte("sensor.geaendert") == [(8.0, None)]
    assert db.werte("sensor.neu") == [(3.0, None)]
    assert "sensor.gleich" not in {k for k, v in db.register.items() if db.werte(k)}
    assert "sensor.kaputt" not in db.register
    assert entry.runtime_data.schreiber.stats["startbestand"] == 2


async def test_cache_aufraeumen_dynamische_entitaeten(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    s = entry.runtime_data.schreiber
    reg = er.async_get(hass)
    ids = [_entitaet(hass, f"dyn_{i}") for i in range(50)]
    for eid in ids:
        hass.states.async_set(eid, "1", {"x": eid})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert s.cache_groessen()["letzter_attributsatz"] >= 50
    for eid in ids:
        reg.async_remove(eid)
        hass.states.async_remove(eid)
    await hass.async_block_till_done()
    c = s.cache_groessen()
    assert c["letzter_attributsatz"] == 0 and c["ausfall_verfolgung"] == 0
    assert c["register"] >= 50  # DB-Nummern bleiben gültig


async def test_zustandsfehler_laesst_keine_alten_werte_stehen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    assert s.stats["db_zustand"]["jobs"] == 9
    db.ausfall = True
    await s.zustand_abfragen()
    assert "jobs" not in s.stats["db_zustand"] and "fehler" in s.stats["db_zustand"]


async def test_sensoren_und_entladen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    ids = [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
    # ab 0.1.12 Regel-Sensor, 0.1.22 Version, 0.1.23 Logbuch, 0.1.30 Schema-Status, 0.1.31 Warteschlange, 0.1.38 TLS-Ampel,
    # 0.1.45 Import, 0.1.62 Export
    assert len(ids) == 16
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# ----------------------------------------------------------- Einrichtung

async def test_schema_falsch_bricht_ab(hass: HomeAssistant, db: FalscheDB) -> None:
    from custom_components.lzs.db import SchemaFehler

    async def falsch():
        raise SchemaFehler("Version 3")

    db.schema_pruefen = falsch
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options=dict(DEFAULT_OPTIONS))
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR


async def test_startfehler_schliesst_verbindung_und_wiederholt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Audit 6: Fehler beim Register-Laden -> Pool zu, Listener des ersten Schreibers weg.

    Seit 0.1.33 startet die Integration dann offline (puffert) statt SETUP_RETRY."""
    geschlossen = []

    async def kaputt():
        raise ConnectionError("weg")

    async def schliessen():
        geschlossen.append(True)

    db.register_laden = kaputt
    db.schliessen = schliessen
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options=dict(DEFAULT_OPTIONS))
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.runtime_data.schreiber.offline
    assert geschlossen == [True]


async def test_config_flow(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.lzs.config_flow._pruefen", return_value="schema"):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATEN)
    assert result["errors"] == {"base": "schema"}
    with patch("custom_components.lzs.config_flow._pruefen", return_value=None), \
         patch("custom_components.lzs.async_setup_entry", return_value=True), \
         patch("custom_components.lzs.async_unload_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATEN)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {**DATEN, "ssl": "bevorzugt"}


async def test_config_flow_schemaname_geprueft(hass: HomeAssistant) -> None:
    from custom_components.lzs.config_flow import _pruefen
    assert await _pruefen({**DATEN, "schema": 'lzs", public'}) == "schema_name"
    assert await _pruefen({**DATEN, "port": 0}) == "port"


async def test_gleiche_verbindung_andere_schreibweise(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, data=DATEN, unique_id="db-server.local:5432/homeassistant/lzs").add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.lzs.config_flow._pruefen", return_value=None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**DATEN, "host": " DB-Server.LOCAL. "})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reconfigure_aktualisiert_unique_id(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    andere = MockConfigEntry(domain=DOMAIN, data={**DATEN, "host": "belegt"},
                             unique_id="belegt:5432/homeassistant/lzs")
    andere.add_to_hass(hass)
    with patch("custom_components.lzs.config_flow._pruefen", return_value=None), \
         patch("custom_components.lzs.async_setup_entry", return_value=True):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "Neu.Host", "port": 5433, "username": "u", "password": "p"})
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
        assert entry.unique_id == "neu.host:5433/homeassistant/lzs"
        assert entry.data["host"] == "neu.host"
        # Auf eine schon vorhandene Verbindung umstellen: abgelehnt
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "belegt", "port": 5432, "username": "u", "password": "p"})
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
        assert entry.unique_id == "neu.host:5433/homeassistant/lzs"


async def test_options_flow(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "ausschliessen"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"exc_domains": ["update"], "exc_globs": ["sensor.*_rssi"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["exc_domains"] == ["update"] and entry.options["exc_entities"] == []
    await hass.async_block_till_done()
    hass.states.async_set("sensor.wlan_rssi", "-60")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert "sensor.wlan_rssi" not in db.register

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "vorschau"})
    eigene = len(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
    gesamt = len(hass.states.async_entity_ids())
    assert result["description_placeholders"]["gesamt"] == str(gesamt)
    # eigene Entitäten werden in der Vorschau nicht als gespeichert gezählt
    assert int(result["description_placeholders"]["gespeichert"]) <= gesamt - eigene


async def test_options_art_doppelt_abgelehnt(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "art"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"art_letzter": ["sensor.x"], "art_mittel": ["sensor.x"]})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "art_doppelt"}


# ------------------------------------------- Runde 2 (ChatGPT, 24.11.)

async def _neu_einrichten(hass, entry, db):
    """Integration entladen und mit derselben Konfiguration wieder starten."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_puffer_beim_entladen_gesichert_und_nachgeliefert(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 'Stoppen bei nicht erreichbarer DB': Puffer darf nicht verloren gehen."""
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.zaehler", "10", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.zaehler", "11", {"state_class": "total_increasing"})
    await hass.async_block_till_done()
    with patch.object(db, "liefern", side_effect=ConnectionError("weg")):
        await _liefern(hass, entry)  # Lieferung gebildet, Senden scheitert -> offen
        hass.states.async_set("sensor.zaehler", "12", {"state_class": "total_increasing"})
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        assert s.offen is not None and len(s.puffer) == 1
        offen_id = s.offen.id
        await _neu_einrichten(hass, entry, db)
    s2 = entry.runtime_data.schreiber
    assert s2.stats["wiederhergestellt"] == 3
    assert s2.offen is not None and s2.offen.id == offen_id  # gleiche ID: kein Doppelschreiben
    await _liefern(hass, entry)
    assert db.werte("sensor.zaehler") == [(10.0, None), (11.0, None), (12.0, None)]
    gespeichert = await s2._store.async_load()
    assert not gespeichert.get("puffer") and not gespeichert.get("offen")


async def test_wiederhergestellte_lieferung_schon_angekommen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    original = db.liefern

    async def angekommen_aber_keine_antwort(lief):
        await original(lief)
        raise ConnectionError("Antwort verloren")

    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    with patch.object(db, "liefern", side_effect=angekommen_aber_keine_antwort):
        await _liefern(hass, entry)
        await _neu_einrichten(hass, entry, db)
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)]


async def test_puffer_bei_final_write_gesichert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    gespeichert = await entry.runtime_data.schreiber._store.async_load()
    assert len(gespeichert["puffer"]) + (len(gespeichert["offen"]["datensaetze"]) if gespeichert["offen"] else 0) == 1


async def test_abbruch_beim_beenden_verliert_nichts(hass: HomeAssistant, db: FalscheDB) -> None:
    """Zeitlimit beim letzten Versuch trifft eine hängende Registrierung.

    Zwei Werte: der Startbestand kann nach dem Neustart nur den letzten retten,
    der erste muss aus dem gesicherten Puffer kommen.
    """
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()

    async def haengt(neue):
        await asyncio.sleep(30)

    with patch.object(db, "entitaeten_registrieren", side_effect=haengt), \
         patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.1):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


async def test_startbestand_beendet_ausfall_bei_gleichem_wert(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 6: 100 -> unavailable (in DB) -> HA aus -> wieder 100 -> HA an."""
    jetzt = dt_util.utcnow()
    hass.states.async_set("sensor.x", "100")
    await hass.async_block_till_done()
    db.register["sensor.x"] = (1, "mittel", None)
    db.letzte = {"sensor.x": (jetzt - timedelta(hours=2), 100.0, None, jetzt - timedelta(hours=1))}
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.werte("sensor.x") == [(100.0, None)]


async def test_startbestand_ohne_ausfall_gleicher_wert_nicht_doppelt(hass: HomeAssistant, db: FalscheDB) -> None:
    jetzt = dt_util.utcnow()
    hass.states.async_set("sensor.x", "100")
    await hass.async_block_till_done()
    db.register["sensor.x"] = (1, "mittel", None)
    db.letzte = {"sensor.x": (jetzt - timedelta(hours=2), 100.0, None, None)}
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    assert db.messung == []


async def test_startbestand_wird_nach_db_ausfall_wiederholt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 8: DB beim Start weg -> Startbestand später nachholen."""
    hass.states.async_set("sensor.gas", "8500")
    await hass.async_block_till_done()
    original = db.letzte_werte_laden
    fehlschlaege = 0

    async def erst_weg():
        nonlocal fehlschlaege
        if fehlschlaege < 2:
            fehlschlaege += 1
            raise ConnectionError("db weg")
        return await original()

    db.letzte_werte_laden = erst_weg
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    assert s._startbestand_offen
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    await _liefern(hass, entry)  # Startbestand jetzt erfasst, Zeile im Puffer
    await _liefern(hass, entry)
    assert not s._startbestand_offen
    assert db.werte("sensor.gas") == [(8500.0, None)]


async def test_zu_alte_lieferung_in_quarantaene(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 1/2: Daten älter als 8 Tage nicht blind senden."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.alt"] = (99, "mittel", None)
    alt = dt_util.utcnow() - timedelta(days=9)
    s.offen = Lieferung([(alt, 99, 5.0, None, None)])
    hass.states.async_set("sensor.neu", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert len(s.quarantaene) == 1 and "zu alt" in s.quarantaene[0].letzter_fehler
    assert db.werte("sensor.neu") == [(1.0, None)]  # Neues läuft weiter
    erg = await s.quarantaene_wiederholen()
    assert erg == {"geliefert": 0, "davon_teilweise": 0, "schon_vorhanden": 0, "verbleibend": 1, "gesperrt": 0, "zeilen_mit_datenfehler": 0}
    erg = await s.quarantaene_wiederholen(auch_alte=True)
    assert erg == {"geliefert": 1, "davon_teilweise": 0, "schon_vorhanden": 0, "verbleibend": 0, "gesperrt": 0, "zeilen_mit_datenfehler": 0}
    assert db.werte("sensor.alt") == [(5.0, None)]


async def test_quarantaene_erkennt_schon_vorhandene_daten(hass: HomeAssistant, db: FalscheDB) -> None:
    """Lieferprotokoll kennt die ID nicht mehr (nach 30 Tagen): Datensätze werden abgeglichen."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.a"] = (7, "mittel", None)
    t = dt_util.utcnow() - timedelta(days=1)
    lief = Lieferung([(t, 7, 1.0, None, None)])
    await db.liefern(lief)
    db.lieferungen.clear()  # Protokoll aufgeräumt
    s.quarantaene = [Lieferung(list(lief.datensaetze), id=lief.id)]
    erg = await s.quarantaene_wiederholen()
    assert erg == {"geliefert": 0, "davon_teilweise": 0, "schon_vorhanden": 1, "verbleibend": 0, "gesperrt": 0, "zeilen_mit_datenfehler": 0}
    assert db.werte("sensor.a") == [(1.0, None)]


async def test_dienst_quarantaene_auch_alte(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.alt"] = (99, "mittel", None)
    s.quarantaene = [Lieferung([(dt_util.utcnow() - timedelta(days=9), 99, 1.0, None, None)])]
    antwort = await hass.services.async_call(DOMAIN, "quarantaene_wiederholen", {"auch_alte": True},
                                             blocking=True, return_response=True)
    assert list(antwort.values())[0]["geliefert"] == 1


# ------------------------------------------- Runde 5 (Claude, 25.11.)

async def test_auch_alte_vor_rohdatengrenze_gesperrt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 1: Tag mit schon gelöschten Rohdaten. Nachliefern würde beim Nachrechnen
    der Stufen die Werte aller anderen Entitäten dieses Tages löschen (auf dem Server
    mit 991_pruefung_runde5.sql nachgewiesen). Daten bleiben in der Quarantäne.
    """
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.alt"] = (99, "mittel", None)
    s.quarantaene = [Lieferung([(dt_util.utcnow() - timedelta(days=15), 99, 1.0, None, None)])]
    erg = await s.quarantaene_wiederholen(auch_alte=True)
    assert erg == {"geliefert": 0, "davon_teilweise": 0, "schon_vorhanden": 0, "verbleibend": 1, "gesperrt": 1, "zeilen_mit_datenfehler": 0}
    assert db.messung == []
    assert "Rohdatengrenze" in s.quarantaene[0].letzter_fehler
    gespeichert = await s._store.async_load()
    assert len(gespeichert["lieferungen"]) == 1  # nichts verworfen, übersteht Neustarts


async def test_rohdatengrenze_ganze_utc_tage(hass: HomeAssistant, db: FalscheDB) -> None:
    """Grenze = Mitternacht UTC vor 10 Tagen, wie lzs_aufraeumen. Kurz danach: erlaubt;
    kurz davor (gleiche Uhrzeit wie jetzt, aber 11 Tage): gesperrt.
    """
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.alt"] = (99, "mittel", None)
    grenze = s._rohdatengrenze()
    assert (grenze.hour, grenze.minute, grenze.second, grenze.microsecond) == (0, 0, 0, 0)
    assert dt_util.utcnow() - timedelta(days=11) < grenze <= dt_util.utcnow() - timedelta(days=10)
    s.quarantaene = [
        Lieferung([(grenze + timedelta(seconds=1), 99, 1.0, None, None)]),
        Lieferung([(grenze - timedelta(seconds=1), 99, 2.0, None, None)]),
    ]
    erg = await s.quarantaene_wiederholen(auch_alte=True)
    assert (erg["geliefert"], erg["gesperrt"], erg["verbleibend"]) == (1, 1, 1)
    assert db.werte("sensor.alt") == [(1.0, None)]


async def test_teilweise_vor_grenze_wird_geteilt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Lieferung reicht über die Grenze: nur der Teil vor der Grenze bleibt gesperrt.

    Bis 0.1.14 blieb die ganze Lieferung gesperrt (Runde 6, Befund 1). Tage ab der
    Grenze sind auf dem Server nie gelöscht, der jüngere Teil ist also sicher.
    """
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.alt"] = (99, "mittel", None)
    grenze = s._rohdatengrenze()
    s.quarantaene = [Lieferung([(grenze - timedelta(hours=1), 99, 1.0, None, None),
                                (grenze + timedelta(hours=1), 99, 2.0, None, None)])]
    erg = await s.quarantaene_wiederholen(auch_alte=True)
    assert erg["gesperrt"] == 1
    assert [r[2] for r in db.messung] == [2.0]  # nur der Datensatz ab der Grenze
    assert [[d[2] for d in l.datensaetze] for l in s.quarantaene] == [[1.0]]


# ------------------------------------------- Runde 3 (ChatGPT, 24.11. abends)

async def test_quarantaene_liefert_nur_fehlende_datensaetze(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 2: Erste Zeile ist zufällig schon da, die übrigen fehlen."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.a"] = (7, "mittel", None)
    t = dt_util.utcnow() - timedelta(days=1)
    await db.liefern(Lieferung([(t, 7, 1.0, None, None)]))  # andere Lieferung, gleiche erste Zeile
    s.quarantaene = [Lieferung([(t, 7, 1.0, None, None),
                                (t + timedelta(seconds=1), 7, 2.0, None, None),
                                (t + timedelta(seconds=2), 7, 3.0, None, None)])]
    erg = await s.quarantaene_wiederholen()
    assert erg == {"geliefert": 1, "davon_teilweise": 1, "schon_vorhanden": 0, "verbleibend": 0, "gesperrt": 0, "zeilen_mit_datenfehler": 0}
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None), (3.0, None)]
    # nochmal: alles da, nichts doppelt
    s.quarantaene = [Lieferung([(t, 7, 1.0, None, None), (t + timedelta(seconds=1), 7, 2.0, None, None)])]
    erg = await s.quarantaene_wiederholen()
    assert erg["schon_vorhanden"] == 1
    assert len(db.werte("sensor.a")) == 3


async def test_quarantaene_gleiche_zeit_anderer_wert_fehlt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Gleiche Entität und Zeit, aber anderer Wert: gilt nicht als vorhanden."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.a"] = (7, "mittel", None)
    t = dt_util.utcnow() - timedelta(days=1)
    await db.liefern(Lieferung([(t, 7, 1.0, None, None)]))
    s.quarantaene = [Lieferung([(t, 7, 5.0, None, None)])]
    erg = await s.quarantaene_wiederholen()
    assert erg["geliefert"] == 1 and erg["schon_vorhanden"] == 0


async def test_wiederhergestelltes_bleibt_gespeichert_bis_geliefert(hass: HomeAssistant, db: FalscheDB) -> None:
    """Befund 1: Nach dem Wiederherstellen darf ein Absturz nichts verlieren."""
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.zaehler", "10", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.zaehler", "11", {"state_class": "total_increasing"})
    await hass.async_block_till_done()
    with patch.object(db, "liefern", side_effect=ConnectionError("weg")):
        await _liefern(hass, entry)
        hass.states.async_set("sensor.zaehler", "12", {"state_class": "total_increasing"})
        await hass.async_block_till_done()
        await _neu_einrichten(hass, entry, db)
        s2 = entry.runtime_data.schreiber
        # Absturz an dieser Stelle: der Speicher muss noch alles enthalten
        gespeichert = await s2._store.async_load()
        ids = [d["id"] for d in gespeichert["nachliefern"]]
        zeilen = sum(len(d["datensaetze"]) for d in gespeichert["nachliefern"])
        assert zeilen == 3 and not gespeichert.get("puffer")
        assert s2.puffer_laenge == 3
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte("sensor.zaehler") == [(10.0, None), (11.0, None), (12.0, None)]
    gespeichert = await s2._store.async_load()
    assert gespeichert["nachliefern"] == []
    assert {str(i) for i in db.lieferungen} >= set(ids)  # mit den gespeicherten IDs geliefert


async def test_absturz_nach_wiederherstellen_nichts_verloren_nichts_doppelt(
        hass: HomeAssistant, db: FalscheDB) -> None:
    """Absturz nach dem Start (vor Lieferung) und nach Lieferung (vor dem Speichern)."""
    from custom_components.lzs.schreiber import Schreiber
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    with patch.object(db, "liefern", side_effect=ConnectionError("weg")):
        await _liefern(hass, entry)
        await _neu_einrichten(hass, entry, db)   # wiederhergestellt, noch nicht geliefert
    s = entry.runtime_data.schreiber
    # "Absturz": ein zweiter Schreiber startet aus demselben Speicher
    s_neu = Schreiber(hass, db, dict(entry.options), entry.entry_id)
    s_neu._store = s._store  # derselbe gespeicherte Stand wie nach einem Neustart
    with patch.object(Schreiber, "_ha_gestartet", AsyncMock()):  # noch nicht liefern
        await s_neu.starten()
        await hass.async_block_till_done()
    assert sum(l.zeilen for l in s_neu.nachliefern) == 2
    # Lieferung kommt an, aber Speichern danach scheitert ("Absturz nach Commit")
    with patch.object(s_neu, "_sichern", side_effect=RuntimeError("Absturz")):
        try:
            await s_neu.leeren()
        except RuntimeError:
            pass
    s_neu.abmelden()
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]
    # Nächster Start lädt dieselbe Lieferung erneut: gleiche ID -> nicht doppelt
    await s.leeren()
    assert db.werte("sensor.a") == [(1.0, None), (2.0, None)]


async def test_start_mit_wiederherstellung_ohne_register_scheitert_ohne_verlust(
        hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.neu", "1")
    await hass.async_block_till_done()
    db.ausfall = True
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        db.ausfall = False
        db.register_ausfall = True
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    # seit 0.1.33: Register nicht ladbar -> offline gestartet, Puffer bleibt erhalten
    assert entry.state is config_entries.ConfigEntryState.LOADED and entry.runtime_data.schreiber.offline
    await _liefern(hass, entry)                 # Register noch weg: nichts geliefert, nichts verloren
    assert db.messung == [] and entry.runtime_data.schreiber.puffer_laenge == 1
    db.register_ausfall = False
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.werte("sensor.neu") == [(1.0, None)]


async def test_startbestand_wartet_auf_nachlieferung(hass: HomeAssistant, db: FalscheDB) -> None:
    """Startbestand erst, wenn alles Wiederhergestellte in der DB ist – sonst doppelt."""
    from custom_components.lzs.schreiber import Schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    t = hass.states.get("sensor.a").last_updated
    entry = await _einrichten(hass, db)
    entry.runtime_data.schreiber.abmelden()
    db.register.update({"sensor.a": (1, "mittel", None), "sensor.b": (2, "mittel", None)})
    s = Schreiber(hass, db, dict(entry.options), entry.entry_id)
    with patch.object(Schreiber, "_ha_gestartet", AsyncMock()):
        await s.starten()
    s.nachliefern = [Lieferung([(t, 2, 5.0, None, None)]), Lieferung([(t, 2, 6.0, None, None)]),
                     Lieferung([(t, 1, 1.0, None, None)])]  # Wert von sensor.a erst in der dritten
    s._gestartet = True
    s._startbestand_offen = True
    for _ in range(3):
        await s.leeren()
    s.abmelden()
    assert db.werte("sensor.a") == [(1.0, None)]


# ------------------------------------------- Runde 4 (ChatGPT, 24.11. abends)

async def test_attribut_rettung_mehrere_saetze_neuester_gewinnt(hass: HomeAssistant, db: FalscheDB) -> None:
    """A -> B -> C verworfen, die verbleibende Zeile muss C tragen, nicht A."""
    from custom_components.lzs.const import OPT_BUFFER_MAX
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    db.ausfall = True
    for wert, farbe in (("1", "A"), ("2", "B"), ("3", "C"), ("4", "C")):
        hass.states.async_set("sensor.a", wert, {"farbe": farbe})
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert [z.attr_json is not None for z in s.puffer] == [True, True, True, False]
    s.opt = {**s.opt, OPT_BUFFER_MAX: 1}
    s._puffer_begrenzen()
    assert len(s.puffer) == 1 and s.puffer[0].wert_num == 4.0
    assert '"C"' in s.puffer[0].attr_json
    assert s.stats["verworfen_puffer"] == 2   # 1 und 2; die 3 ist der letzte verdrängte Stand (0.1.61)
    db.ausfall = False
    await _liefern(hass, entry)
    assert sorted(db.werte("sensor.a")) == [(3.0, None), (4.0, None)]


async def test_attribut_rettung_zwischenzeile_bekommt_aelteren_satz(hass: HomeAssistant, db: FalscheDB) -> None:
    """A verworfen, Zeile K (ohne Satz) bleibt, B und C verworfen, Z bleibt: K bekommt A, Z bekommt C."""
    entry = await _einrichten(hass, db, attribute_muster=ALLE_ATTRIBUTE)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    for wert, farbe in (("1", "A"), ("2", "A"), ("3", "B"), ("4", "C"), ("5", "C")):
        hass.states.async_set("sensor.a", wert, {"farbe": farbe})
    await hass.async_block_till_done()
    verworfen = [s.puffer[0], s.puffer[2], s.puffer[3]]
    s.puffer = [s.puffer[1], s.puffer[4]]
    s._attribute_retten(verworfen)
    assert '"A"' in s.puffer[0].attr_json and '"C"' in s.puffer[1].attr_json


# ------------------------------------------- Runde 5, Befund 5: Halbieren bei Datenfehler

def _zeilen(nr, werte):
    t = dt_util.utcnow() - timedelta(hours=1)
    return [(t + timedelta(seconds=i), nr, float(w), None, None) for i, w in enumerate(werte)]


async def test_datenfehler_nur_fehlerhafter_satz_bleibt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Ein fehlerhafter Datensatz hält nicht mehr die ganze Lieferung zurück."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.z"] = (7, "letzter", None)
    db.fehler_werte = {5.0}
    s.offen = Lieferung(_zeilen(7, range(1, 9)))
    for _ in range(3):
        await _liefern(hass, entry)
    assert s.offen is None
    assert [r[2] for l in s.quarantaene for r in l.datensaetze] == [5.0]
    assert sorted(w for w, _ in db.werte("sensor.z")) == [1.0, 2.0, 3.0, 4.0, 6.0, 7.0, 8.0]
    gespeichert = await s._store.async_load()
    assert [r[2] for l in gespeichert["lieferungen"] for r in l["datensaetze"]] == [5.0]


async def test_quarantaene_dienst_halbiert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.z"] = (7, "letzter", None)
    db.fehler_werte = {3.0}
    s.quarantaene = [Lieferung(_zeilen(7, range(1, 7)))]
    erg = await s.quarantaene_wiederholen()
    assert erg == {"geliefert": 1, "davon_teilweise": 0, "schon_vorhanden": 0, "verbleibend": 1,
                   "gesperrt": 0, "zeilen_mit_datenfehler": 1}
    assert sorted(w for w, _ in db.werte("sensor.z")) == [1.0, 2.0, 4.0, 5.0, 6.0]
    db.fehler_werte = set()  # Ursache behoben
    erg = await s.quarantaene_wiederholen()
    assert erg["geliefert"] == 1 and erg["verbleibend"] == 0
    assert sorted(w for w, _ in db.werte("sensor.z")) == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


async def test_alles_fehlerhaft_bleibt_ganz_und_begrenzt(hass: HomeAssistant, db: FalscheDB) -> None:
    """DB lehnt alles ab: eine Lieferung bleibt ganz, höchstens 32 Aufrufe fürs Halbieren."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.z"] = (7, "letzter", None)
    db.datenfehler = True
    s.offen = Lieferung(_zeilen(7, range(1000)))
    for _ in range(3):
        await _liefern(hass, entry)
    assert len(s.quarantaene) == 1 and s.quarantaene_zeilen == 1000
    assert db.liefer_aufrufe <= 3 + 32


async def test_verbindung_weg_beim_halbieren_nichts_doppelt(hass: HomeAssistant, db: FalscheDB) -> None:
    """Abbruch mitten im Halbieren: Eintrag bleibt ganz; später von selbst (0.1.65) nur das Fehlende, nichts doppelt."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.z"] = (7, "letzter", None)
    db.fehler_werte = {8.0}
    original = db.liefern
    n = {"ok": 0}

    async def faellt_aus(lief):
        erg = await original(lief)
        n["ok"] += 1
        if n["ok"] == 1:
            db.ausfall = True  # nach der ersten erfolgreichen Hälfte ist die DB weg
        return erg

    s.offen = Lieferung(_zeilen(7, range(1, 9)))
    with patch.object(db, "liefern", side_effect=faellt_aus):
        for _ in range(3):
            await _liefern(hass, entry)
    assert s.quarantaene_zeilen == 8  # ganz geblieben
    assert s.quarantaene[0].teilen
    db.ausfall = False
    db.fehler_werte = set()
    db.register["sensor.neu"] = (8, "letzter", None)
    s.offen = Lieferung(_zeilen(8, [1]))
    await _liefern(hass, entry)
    werte = sorted(w for w, _ in db.werte("sensor.z"))
    assert werte == [float(i) for i in range(1, 9)], werte
    assert s.quarantaene == []


# ------------------------------------------- 0.1.11: Attribute nur für Ausgewählte

async def test_attribute_standardmaessig_aus(hass: HomeAssistant, db: FalscheDB) -> None:
    """Ohne Auswahl: Wert wird gespeichert, Attribute nicht (Härtetest: Switch-Ports)."""
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.port_5", "2.62", {"rx_good": 1, "unit_of_measurement": "Mbps"})
    hass.states.async_set("sensor.port_5", "2.70", {"rx_good": 2, "unit_of_measurement": "Mbps"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [w for w, _ in db.werte("sensor.port_5")] == [2.62, 2.70]
    assert db.attribute == {}
    assert all(z[4] is None for z in db.messung)


async def test_attribute_nur_fuer_ausgewaehlte(hass: HomeAssistant, db: FalscheDB) -> None:
    """Entität, Label und Muster wählen jeweils aus; alles andere bleibt ohne Attribute."""
    from homeassistant.helpers import label_registry as lr, entity_registry as er
    lr.async_get(hass).async_create("mit_attributen")
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", "lab")
    reg.async_update_entity(e.entity_id, labels={"mit_attributen"})
    entry = await _einrichten(hass, db, attribute_entitaeten=["climate.wohnzimmer"],
                              attribute_labels=["mit_attributen"], attribute_muster=["cover.*"])
    for eid in ("climate.wohnzimmer", e.entity_id, "cover.kueche", "sensor.port_5"):
        hass.states.async_set(eid, "1", {"x": eid})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    mit = {eid for eid in ("climate.wohnzimmer", e.entity_id, "cover.kueche", "sensor.port_5")
           if any(z[4] is not None for z in db.messung if z[1] == db.register[eid][0])}
    assert mit == {"climate.wohnzimmer", e.entity_id, "cover.kueche"}


async def test_hauptschalter_aus_trotz_auswahl(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db, attribute_speichern=False, attribute_muster=["*"])
    hass.states.async_set("sensor.a", "1", {"x": 1})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.attribute == {}
