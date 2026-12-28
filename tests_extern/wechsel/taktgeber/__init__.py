"""Nur zum Prüfen (siehe ../wechsel.py): legt lzs und lzs_beta an und erzeugt fortlaufend Zustände. Jeder steht in ereignisse.jsonl."""
from __future__ import annotations

from datetime import timedelta
import json
import logging
import os

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)
ENTITAETEN = (("sensor.probe_leistung", {"unit_of_measurement": "W", "state_class": "measurement"}),
              ("sensor.probe_zaehler", {"unit_of_measurement": "kWh", "state_class": "total_increasing", "device_class": "energy"}),
              ("sensor.probe_temperatur", {"unit_of_measurement": "°C", "state_class": "measurement"}))


def _vorbereiten(ordner: str):
    """Weiterzählen, wo der letzte Lauf aufhörte: Jeder Wert kommt nur einmal vor."""
    with open(os.path.join(ordner, "eintraege.json"), encoding="utf-8") as f:
        eintraege = json.load(f)
    pfad, nr = os.path.join(ordner, "ereignisse.jsonl"), 0
    if os.path.exists(pfad):
        with open(pfad, encoding="utf-8") as f:
            nr = max((json.loads(z)[2] or 0 for z in f), default=0)
    return eintraege, open(pfad, "a", encoding="utf-8", buffering=1), nr


async def async_setup(hass, config) -> bool:
    eintraege, datei, nr = await hass.async_add_executor_job(_vorbereiten, hass.config.config_dir)
    halt = []

    def notiz(was: str) -> None:
        datei.write(json.dumps([dt_util.utcnow().isoformat(), was, None]) + "\n")

    @callback
    def takt(_jetzt) -> None:
        nonlocal nr
        for eid, attribute in ENTITAETEN:
            nr += 1
            hass.states.async_set(eid, str(nr), attribute)
            datei.write(json.dumps([hass.states.get(eid).last_updated.isoformat(), eid, nr]) + "\n")

    async def los(_hass) -> None:
        for domain, v in eintraege.items():
            if not hass.config_entries.async_entries(domain):
                erg = await hass.config_entries.flow.async_init(domain, context={"source": SOURCE_USER}, data=v["daten"])
                _LOGGER.warning("Eintrag %s: %s %s", domain, erg.get("type"), erg.get("errors"))
                hass.config_entries.async_update_entry(hass.config_entries.async_entries(domain)[0], options=v["optionen"])
        await hass.async_block_till_done()
        for domain in eintraege:
            e = hass.config_entries.async_entries(domain)[0]
            assert e.state is ConfigEntryState.LOADED, (domain, e.state, e.reason)
            notiz(f"{domain} {(await async_get_integration(hass, domain)).version}")
        notiz("los")
        halt.append(async_track_time_interval(hass, takt, timedelta(seconds=0.5)))

    @callback
    def ende(_ereignis) -> None:
        while halt:
            halt.pop()()
        notiz("ende")

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, ende)
    async_at_started(hass, los)
    return True
