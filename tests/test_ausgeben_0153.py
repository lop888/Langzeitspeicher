"""Export: der Befund F02 aus der Prüfung von lzs 0.1.52 (zwei Starts gleichzeitig), übertragen
auf den Export. Der Export hatte dieselbe Stelle wie der Import vor 0.1.53: „läuft“ galt erst ab dem
angelegten Lauf, davor wartet der Start auf das Planen (Recorder, db-server) und auf das Speichern.

Die übrigen Befunde (F01, F03–F07) betreffen Wege, die der Export nicht benutzt – siehe Prüfbericht.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.lzs.const import DOMAIN
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    H, W, ExportDB, _basis, _export, _ha_lesen, _export_an, _start, auto_enable_custom_integrations, db,
)
from test_einlesen_ha import _setze


def _aufruf(hass: HomeAssistant, t0, eid: str):
    return hass.services.async_call(
        DOMAIN, "export_starten", {"zeitraum": "seit", "von": t0, "filter": "nur_auswahl", "auswahl": [eid]},
        blocking=True, return_response=True)


async def test_zwei_exportstarts_gleichzeitig(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Zwei Start-Aufrufe zur selben Zeit: genau einer läuft an, der andere wird abgelehnt. Vorher kamen beide
    durch, der zweite ersetzte den Plan des ersten, und zwei Läufe schrieben über denselben Plan – der erste
    davon ließ sich nicht mehr abbrechen."""
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    _setze(hass, "sensor.q", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0])
    db.stunden("sensor.q", t0, [4.0, 5.0, 6.0])
    aus = entry.runtime_data.ausgeber
    gestartet = []
    echt = aus._starten_task

    def _zaehlen():
        gestartet.append(aus.plan["id"])
        echt()

    aus._starten_task = _zaehlen
    # Auf der echten Platte gibt das Speichern die Kontrolle ab (Schreiben im Hintergrund-Thread); im Test
    # schreibt der Store in den Speicher. Die Pause stellt das nach – genau dort kam der zweite Aufruf durch.
    speichern = aus._sofort_speichern

    async def _wie_auf_platte():
        await asyncio.sleep(0.01)
        await speichern()

    aus._sofort_speichern = _wie_auf_platte
    r = await asyncio.gather(_aufruf(hass, t0, "sensor.p"), _aufruf(hass, t0, "sensor.q"), return_exceptions=True)
    gut = [x for x in r if not isinstance(x, Exception)]
    abgelehnt = [x for x in r if isinstance(x, HomeAssistantError)]
    assert len(gut) == 1 and len(abgelehnt) == 1, r
    assert "läuft schon" in str(abgelehnt[0])
    assert gestartet == [gut[0]["id"]]
    await aus._task
    assert aus.plan["id"] == gut[0]["id"] and aus.stand["zustand"] == "fertig"
    # geschrieben ist genau die Entität des angenommenen Aufrufs, und jede Stunde einmal gezählt
    assert aus.plan["entitaeten"] in (["sensor.p"], ["sensor.q"])
    andere = "sensor.q" if aus.plan["entitaeten"] == ["sensor.p"] else "sensor.p"
    assert len(await _ha_lesen(hass, aus.plan["entitaeten"][0], t0, t0 + 5 * H)) == 3
    assert await _ha_lesen(hass, andere, t0, t0 + 5 * H) == {}
    assert aus.stand["stunden_geschrieben"] == 3
    # danach geht ein neuer Start wieder
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=[andere])
    assert aus.stand["zustand"] == "fertig" and aus.stand["stunden_geschrieben"] == 3


async def test_beenden_waehrend_des_exportstarts(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Wird die Integration beendet, während der Start noch plant, entsteht danach kein Lauf mehr."""
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0])
    aus = entry.runtime_data.ausgeber
    im_plan, weiter = asyncio.Event(), asyncio.Event()
    echt = aus.planen

    async def _langsam(p):
        plan = await echt(p)
        im_plan.set()
        await weiter.wait()
        return plan

    aus.planen = _langsam
    start = asyncio.ensure_future(_aufruf(hass, t0, "sensor.p"))
    await im_plan.wait()
    await aus.stoppen()
    weiter.set()
    r = (await asyncio.gather(start, return_exceptions=True))[0]
    assert isinstance(r, HomeAssistantError) and "beendet" in str(r), r
    assert aus._task is None and aus.plan is None
    assert await _ha_lesen(hass, "sensor.p", t0, t0 + 5 * H) == {}


async def test_abbrechen_waehrend_des_exportstarts(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Abbrechen, während der Start den Plan gerade speichert: Der Lauf darf danach nicht mehr anlaufen."""
    t0 = _basis()
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.stunden("sensor.p", t0, [1.0, 2.0, 3.0])
    aus = entry.runtime_data.ausgeber
    beim_speichern, weiter = asyncio.Event(), asyncio.Event()
    echt = aus._sofort_speichern
    erster = [True]

    async def _langsam():
        await echt()
        if erster[0]:
            erster[0] = False
            beim_speichern.set()
            await weiter.wait()

    aus._sofort_speichern = _langsam
    start = asyncio.ensure_future(_aufruf(hass, t0, "sensor.p"))
    await beim_speichern.wait()
    assert await aus.abbrechen() is True
    weiter.set()
    r = (await asyncio.gather(start, return_exceptions=True))[0]
    assert isinstance(r, HomeAssistantError) and "abgebrochen" in str(r), r
    assert aus._task is None and aus.stand["zustand"] == "abgebrochen"
    await asyncio.sleep(0.05)
    assert await _ha_lesen(hass, "sensor.p", t0, t0 + 5 * H) == {}
    # danach geht ein neuer Start wieder
    aus._sofort_speichern = echt
    await _export(hass, entry, zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.p"])
    assert aus.stand["zustand"] == "fertig" and aus.stand["stunden_geschrieben"] == 3
