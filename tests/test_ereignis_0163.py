"""0.1.63: Der Weg jeder Zustandsänderung – schneller als vorher, aber mit demselben Ergebnis; und ein Attribut, das sich nicht
umwandeln lässt, kostet nicht mehr den Wert."""

from __future__ import annotations

import pytest

from homeassistant.core import HomeAssistant

from custom_components.lzs.const import MODE_DROP, MODE_MARK, MODE_NULL
from custom_components.lzs.logik import AttributRegeln, Fakten

from test_integration import FalscheDB, _einrichten
from test_integration import db  # noqa: F401  (Fixture)


async def test_wert_kommt_trotz_unbrauchbarer_attribute(hass: HomeAssistant, db: FalscheDB) -> None:
    class Boese:
        def __str__(self) -> str:
            raise RuntimeError("kein Text")

    endlos: dict = {}
    endlos["ich"] = endlos
    tief: list = []
    for _ in range(3000):
        tief = [tief]
    entry = await _einrichten(hass, db, attribute_entitaeten=["sensor.a"])
    s = entry.runtime_data.schreiber
    for i, a in enumerate(({"x": Boese()}, {"x": endlos}, {"x": tief}, {"x": 1})):
        hass.states.async_set("sensor.a", str(i), a)
        hass.states.async_set("sensor.a", str(i), {**a, "y": i})        # nur das Attribut ändert sich
    await hass.async_block_till_done()
    await s.leeren()
    assert [w for w in db.werte("sensor.a")][:4] == [(0.0, None), (1.0, None), (2.0, None), (3.0, None)]
    assert "nicht serialisierbar" in " ".join(s.fehler_log)


@pytest.mark.parametrize(("modus", "soll"), [(MODE_MARK, 1), (MODE_NULL, 2), (MODE_DROP, 0)])
async def test_ausfall_nach_gueltigem_wert(hass: HomeAssistant, db: FalscheDB, modus: str, soll: int) -> None:
    """Der gültige Wert davor muss gemerkt sein: Erst dann ist „unavailable“ ein Übergang."""
    entry = await _einrichten(hass, db, ungueltig_modus=modus)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")
    hass.states.async_set("sensor.a", "unknown")
    hass.states.async_set("sensor.a", "2")
    await hass.async_block_till_done()
    await s.leeren()
    w = db.werte("sensor.a")
    assert w[0] == (1.0, None) and w[-1] == (2.0, None) and w[1:-1] == [(None, None)] * soll


def test_attributregel_kurz_und_lang_sagen_dasselbe() -> None:
    r = AttributRegeln(entitaeten={"sensor.a"}, labels={"l1", "l2"}, muster=["light.*", "sensor.x*"])
    for eid in ("sensor.a", "sensor.b", "light.c", "sensor.xy", "switch.z"):
        for labels in (frozenset(), frozenset({"l1"}), frozenset({"l3"}), frozenset({"l3", "l2"})):
            f = Fakten(entity_id=eid, labels=labels)
            assert r.erlaubt(f) == r.grund(f)[0], (eid, labels)
    assert not AttributRegeln().erlaubt(Fakten(entity_id="sensor.a", labels=frozenset({"l1"})))
