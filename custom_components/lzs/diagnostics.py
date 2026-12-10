"""Diagnose-Download: Konfiguration, Regeln, Zähler, letzte Fehler, DB-Größen."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import BETA, CONF_DATABASE, CONF_HOST, CONF_PASSWORD, CONF_USERNAME, SCHEMA_VERSION_MAX, SCHEMA_VERSION_MIN

# 0.1.23: auch Host, Benutzer und Datenbank schwaerzen – der Download landet oft in Fehlerberichten
ZU_SCHWAERZEN = {CONF_PASSWORD, CONF_HOST, CONF_USERNAME, CONF_DATABASE}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry) -> dict[str, Any]:
    lz = entry.runtime_data
    s = lz.schreiber
    try:
        groessen = await lz.db.groessen()
    except Exception as err:  # noqa: BLE001
        groessen = f"nicht abrufbar: {err}"
    return {
        "beta": BETA,
        "schema_version_unterstuetzt": [SCHEMA_VERSION_MIN, SCHEMA_VERSION_MAX],
        "schema_version_server": lz.db.version,
        "verschluesselt": lz.db.verschluesselt,
        "verbindung": async_redact_data(dict(entry.data), ZU_SCHWAERZEN),
        "optionen": dict(entry.options),
        "stats": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in s.stats.items()},
        "puffer": s.puffer_laenge,
        "offene_lieferung": None if s.offen is None else {
            "id": str(s.offen.id), "zeilen": s.offen.zeilen, "versuche": s.offen.versuche,
        },
        "cache": s.cache_groessen(),
        "quarantaene": [
            {"id": str(l.id), "zeilen": l.zeilen, "datenfehler": l.datenfehler, "fehler": l.letzter_fehler}
            for l in s.quarantaene
        ],
        "letzte_fehler": list(s.fehler_log),
        "groessen": groessen,
        "logbuch": None if getattr(lz, "logbuch", None) is None else {
            "status": lz.logbuch.status, "offen": lz.logbuch.offen, "gesamt": lz.logbuch.gesamt,
        },
    }
