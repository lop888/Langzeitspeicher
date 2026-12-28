"""0.1.62: Dieselbe Einheit, anders geschrieben – und Einheiten, die Home Assistant als Aufzählung setzt.

Anlass (24.12.2026): Seit einem Update schreibt die TP-Link-Integration „Mbit/s“ statt „Mbps“. lzs meldete das bei jedem
HA-Start 26-mal als geänderte Einheit, mit „<UnitOfDataRate.MEGABITS_PER_SECOND: 'Mbit/s'>“ im Text, und der Export hätte
diese Sensoren übersprungen. Ein echter Wechsel (W → kW) wird weiter gemeldet, umgerechnet wird nie.
"""

from __future__ import annotations

import enum
from itertools import combinations
import unicodedata

import pytest

from homeassistant import const as ha_const
from homeassistant.components.sensor import SensorStateClass
from homeassistant.components.sensor.recorder import EQUIVALENT_UNITS
from homeassistant.const import UnitOfDataRate, UnitOfPower
from homeassistant.core import HomeAssistant

from custom_components.lzs.logik import _EINHEIT_SCHREIBWEISE, einheit_gleich, merkmal_text
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    H,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_lesen,
    _ha_schreiben,
    _start,
    _vorschau,
    auto_enable_custom_integrations,
    db,
)
from test_einlesen_ha import _import, _setze
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done


class _AlteAufzaehlung(str, enum.Enum):
    """So schreiben es ältere Integrationen – str() ergäbe hier „_AlteAufzaehlung.MBIT“."""

    MBIT = "Mbit/s"


@pytest.mark.parametrize("wert", [UnitOfDataRate.MEGABITS_PER_SECOND, _AlteAufzaehlung.MBIT, "Mbit/s"])
def test_aufzaehlung_wird_text(wert) -> None:
    aus = merkmal_text(wert)
    assert type(aus) is str and repr(aus) == "'Mbit/s'"


def test_state_class_wird_text() -> None:
    aus = merkmal_text(SensorStateClass.TOTAL_INCREASING)
    assert type(aus) is str and aus == "total_increasing"


@pytest.mark.parametrize(("a", "b"), [
    ("Mbps", "Mbit/s"), ("kbps", "kbit/s"), ("VAr", "var"), ("kVArh", "kvarh"), ("l/min", "L/min"),
    ("m3", "m³"), ("ft3/m", "ft³/min"), ("µg/m³", "μg/m³"), ("µg/m3", "μg/m³"), ("℃", "°C"), ("RPM", "rpm"), ("W ", "W"),
    ("Mbps", UnitOfDataRate.MEGABITS_PER_SECOND), (_AlteAufzaehlung.MBIT, "Mbps"), (None, ""), (None, None), ("kWh", "kWh"),
])
def test_gleiche_einheit(a, b) -> None:
    assert einheit_gleich(a, b) and einheit_gleich(b, a)


@pytest.mark.parametrize(("a", "b"), [
    ("W", "kW"), ("mW", "MW"), ("Wh", "kWh"), ("MB/s", "Mbit/s"), ("Mbps", "MB/s"), ("Kbps", "MB/s"), ("°C", "°F"), ("m³", "L"),
    ("m³", "m²"), ("hPa", "mbar"), (None, "W"), ("", "W"), ("W", None), ("w", "W"),
])
def test_andere_einheit(a, b) -> None:
    assert not einheit_gleich(a, b) and not einheit_gleich(b, a)


def test_was_ha_als_gleich_behandelt_gilt_auch_hier() -> None:
    assert len(EQUIVALENT_UNITS) >= 15
    for alt, neu in EQUIVALENT_UNITS.items():
        assert einheit_gleich(alt, str(neu)), (alt, neu)


def test_keine_zwei_einheiten_von_ha_fallen_zusammen() -> None:
    alle = {str(x.value) for n in dir(ha_const) if n.startswith("UnitOf") for x in getattr(ha_const, n)}
    assert len(alle) > 150
    assert [(a, b) for a, b in combinations(sorted(alle), 2) if einheit_gleich(a, b)] == []


def test_tabelle_ist_stimmig() -> None:
    for alt, neu in _EINHEIT_SCHREIBWEISE.items():
        assert unicodedata.normalize("NFKC", alt) == alt and unicodedata.normalize("NFKC", neu) == neu, (alt, neu)
        assert neu not in _EINHEIT_SCHREIBWEISE, f"{alt} → {neu} → … nur eine Stufe"


# ------------------------------------------------------------------ Schreiben: Meldung

async def test_neue_schreibweise_wird_nicht_gemeldet(recorder_mock, hass: HomeAssistant, db: ExportDB, caplog) -> None:
    db.register["sensor.port"] = (901, "mittel", "Mbps")
    db.register["sensor.p"] = (902, "mittel", "W")
    entry = await _start(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.port", "12", {"unit_of_measurement": UnitOfDataRate.MEGABITS_PER_SECOND,
                                                "state_class": "measurement"})
    await hass.async_block_till_done()
    assert s.stats["einheit_abweichend"] == [] and "Einheit von" not in caplog.text
    hass.states.async_set("sensor.p", "1.5", {"unit_of_measurement": UnitOfPower.KILO_WATT, "state_class": "measurement"})
    await hass.async_block_till_done()
    assert s.stats["einheit_abweichend"] == ["sensor.p"]
    assert "Einheit von sensor.p ist jetzt 'kW', im Register 'W'" in caplog.text and "<UnitOf" not in caplog.text
    await s.leeren()
    assert [[w for _t, w, _x in db.zeilen(e)] for e in ("sensor.port", "sensor.p")] == [[12.0], [1.5]], "unverändert gespeichert"


# ------------------------------------------------------------------ Export und Import

async def test_export_nach_neuer_schreibweise(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """In lzs steht „Mbps“, die HA-Statistik führt „Mbit/s“: Das ist dieselbe Einheit. „MB/s“ ist eine andere."""
    t0 = _basis(12)
    for eid, einheit in (("sensor.port", "Mbit/s"), ("sensor.falsch", "MB/s")):
        await _ha_schreiben(hass, eid, einheit, False, [{"start": t0 + 5 * H, "mean": 9.0, "min": 9.0, "max": 9.0}])
        db.register[eid] = (len(db.register) + 901, "mittel", "Mbps")
        db.stunden(eid, t0, [1.0, 2.0, 3.0])
    entry = await _start(hass, db)
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.port", "sensor.falsch"])
    v = await _vorschau(hass, **kw)
    assert v["geeignet"] == 1 and list(v["uebersprungen_liste"]) == ["sensor.falsch"]
    assert "Einheit in lzs (Mbps) weicht von der HA-Statistik ab (MB/s)" in v["uebersprungen_liste"]["sensor.falsch"]
    await _export(hass, entry, **kw)
    da = await _ha_lesen(hass, "sensor.port", t0, t0 + 6 * H)
    assert [r["mean"] for _t, r in sorted(da.items())] == [1.0, 2.0, 3.0, 9.0]
    assert len(await _ha_lesen(hass, "sensor.falsch", t0, t0 + 6 * H)) == 1


async def test_neue_statistik_bekommt_die_einheit_von_ha(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    from test_ausgeben_unbekannt import _meta

    t0 = _basis(12)
    hass.states.async_set("sensor.port", "5", {"unit_of_measurement": UnitOfDataRate.MEGABITS_PER_SECOND,
                                               "state_class": SensorStateClass.MEASUREMENT, "device_class": "data_rate"})
    db.register["sensor.port"] = (901, "mittel", "Mbps")
    db.stunden("sensor.port", t0, [1.0, 2.0])
    entry = await _start(hass, db)
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.port"])
    m = (await _meta(hass, "sensor.port"))["sensor.port"][1]
    assert (m["unit_of_measurement"], m["unit_class"]) == ("Mbit/s", "data_rate")


async def test_import_nach_neuer_schreibweise(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Quelle in HA in „Mbit/s“, Ziel in lzs in „Mbps“."""
    t0 = _basis(20)
    for i in range(4):
        _setze(hass, "sensor.neu", str(i), t0 + i * H, {"unit_of_measurement": "Mbit/s", "state_class": "measurement"})
    await async_wait_recording_done(hass)
    entry = await _start(hass, db)
    db.register["sensor.alt"] = (901, "mittel", "Mbps")
    entry.runtime_data.schreiber._register["sensor.alt"] = db.register["sensor.alt"]
    await _import(hass, entry, quelle_entitaet="sensor.neu", ziel_entitaet="sensor.alt", zeitraum="seit", von=t0)
    assert entry.runtime_data.einleser.stand["zustand"] == "fertig"
    assert [w for _t, w, _x in db.zeilen("sensor.alt")] == [0.0, 1.0, 2.0, 3.0, None], "danach endet der alte Name: Lücke"
