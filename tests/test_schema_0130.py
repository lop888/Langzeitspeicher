"""0.1.30 Punkt 5: Passen Code und DB-Schema nicht zusammen -> nicht schreiben, deutlich melden.

Beim Start: Integration lädt nicht (wie bisher) und es gibt eine Reparatur-Meldung.
Im Betrieb (Prüfung alle 10 min): Lieferung angehalten, Werte bleiben im Puffer, Meldung;
passt das Schema wieder, läuft die Lieferung von selbst weiter und die Meldung verschwindet.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import SchemaFehler

from test_integration import DATEN, FalscheDB, _einrichten, _liefern  # noqa: F401
from test_integration import db  # noqa: F401  (Fixture)

STATUS = "sensor.langzeitspeicher_lzs_schema_status"


def _meldung(hass: HomeAssistant, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"schema_{entry.entry_id}")


def _kaputt(db: FalscheDB, art: str = "zu_neu", fehlt: list | None = None) -> None:
    async def pruefen():
        raise SchemaFehler("Schema-Version 14 auf dem Server ist neuer als diese Integration", art=art,
                           fehlt=fehlt)
    db.schema_pruefen = pruefen


def _heil(db: FalscheDB) -> None:
    async def pruefen():
        return 4
    db.schema_pruefen = pruefen


class _Uhr:
    """Zeit in 10-Minuten-Schritten vorstellen (Takt der Schema-Prüfung)."""

    def __init__(self) -> None:
        self.n = 0

    async def weiter(self, hass: HomeAssistant) -> None:
        self.n += 1
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10 * self.n, seconds=5))
        await hass.async_block_till_done()


# ----------------------------------------------------------------- Start

async def test_start_mit_falschem_schema_meldet_deutlich(hass: HomeAssistant, db: FalscheDB) -> None:
    _kaputt(db, art="unvollstaendig", fehlt=["setze_art(text[],text)"])
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options=dict(DEFAULT_OPTIONS))
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    m = _meldung(hass, entry)
    assert m is not None, "keine Reparatur-Meldung beim Start"
    assert m.translation_key == "schema_start" and m.severity == ir.IssueSeverity.ERROR
    assert "neuer als diese Integration" in m.translation_placeholders["meldung"]
    assert m.translation_placeholders["schema"] == "lzs"
    assert db.liefer_aufrufe == 0


async def test_erfolgreicher_start_entfernt_alte_meldung(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    ir.async_create_issue(hass, DOMAIN, f"schema_{entry.entry_id}", is_fixable=False,
                          severity=ir.IssueSeverity.ERROR, translation_key="schema_start")
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert _meldung(hass, entry) is None
    assert hass.states.get(STATUS).state == "ok"


# ----------------------------------------------------------------- Betrieb

async def test_im_betrieb_angehalten_und_wieder_frei(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    uhr = _Uhr()
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert len(db.werte("sensor.a")) == 1

    _kaputt(db)
    await uhr.weiter(hass)
    m = _meldung(hass, entry)
    assert m is not None and m.translation_key == "schema_angehalten"
    st = hass.states.get(STATUS)
    assert st.state == "zu_neu" and st.attributes["liefern_angehalten"] is True

    aufrufe = db.liefer_aufrufe
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.liefer_aufrufe == aufrufe, "trotz unpassendem Schema geliefert"
    assert s.puffer_laenge == 1, "Wert nicht im Puffer behalten"

    _heil(db)
    await uhr.weiter(hass)
    assert _meldung(hass, entry) is None
    assert hass.states.get(STATUS).state == "ok"
    await _liefern(hass, entry)
    assert [w[0] for w in db.werte("sensor.a")] == [1.0, 2.0]
    assert s.puffer_laenge == 0


async def test_db_weg_waehrend_pruefung_aendert_nichts(hass: HomeAssistant, db: FalscheDB) -> None:
    """Ein Ausfall ist kein Schemafehler: keine Sperre, eine bestehende bleibt bestehen."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    uhr = _Uhr()

    async def weg():
        raise ConnectionError("db-server weg")

    db.schema_pruefen = weg
    await uhr.weiter(hass)
    assert s.schema_sperre is None and _meldung(hass, entry) is None

    _kaputt(db)
    await uhr.weiter(hass)
    assert s.schema_sperre is not None
    db.schema_pruefen = weg
    await uhr.weiter(hass)
    assert s.schema_sperre is not None, "Ausfall hat die Sperre aufgehoben"
    assert _meldung(hass, entry) is not None


async def test_beenden_bei_sperre_liefert_nicht_und_sichert(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    _kaputt(db)
    await _Uhr().weiter(hass)
    hass.states.async_set("sensor.a", "5")
    await hass.async_block_till_done()
    aufrufe = db.liefer_aufrufe
    await s._beim_beenden(None)
    assert db.liefer_aufrufe == aufrufe
    gespeichert = await s._store.async_load()
    assert len(gespeichert["puffer"]) == 1


async def test_quarantaene_dienst_bei_sperre(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    _kaputt(db)
    await _Uhr().weiter(hass)
    aufrufe = db.liefer_aufrufe
    ergebnis = await s.quarantaene_wiederholen()
    assert "schema_passt_nicht" in ergebnis and db.liefer_aufrufe == aufrufe


# ----------------------------------------------------------------- 843

async def test_ohne_843_kein_abgleich(hass: HomeAssistant, db: FalscheDB) -> None:
    db.mit_fehler = True
    db.mit_ausnahmen = False
    db.fehler_ausnahmen_setzen = AsyncMock(return_value=1)
    db.fehler_ausnahmen_lesen = AsyncMock(return_value=[])
    entry = await _einrichten(hass, db, fehler_entitaeten=True, fehler_ausnahmen=["sensor.x_*"])
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.fehler_ausnahmen_setzen.assert_not_called()
    assert s.stats["fehler_ausnahmen_db"] == "SQL 843 fehlt"
    assert hass.states.get(STATUS).attributes["hinweis"].startswith("SQL 843 fehlt")

    # Gegenstück: 843 nachgespielt -> beim nächsten Abgleich übernommen
    db.mit_ausnahmen = True
    s._ausnahmen_naechster = None
    await _liefern(hass, entry)
    db.fehler_ausnahmen_setzen.assert_called_once_with(["sensor.x_*"])
