"""Diagnose-Download: Konfiguration, Regeln, Zähler, letzte Fehler, DB-Größen."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from .const import (
    BETA,
    CONF_DATABASE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SSL,
    CONF_SSL_CA,
    CONF_USERNAME,
    OPT_LOGBUCH_DB,
    SCHEMA_VERSION_MAX,
    SCHEMA_VERSION_MIN,
)
from .db import SSL_BEVORZUGT, SSL_PRUEFEN_VOLL

# 0.1.23: auch Host, Benutzer und Datenbank schwaerzen – der Download landet oft in Fehlerberichten
ZU_SCHWAERZEN = {CONF_PASSWORD, CONF_HOST, CONF_USERNAME, CONF_DATABASE}


def _geheim_aus_texten(wert: Any, geheim: list[str]) -> Any:
    """0.1.34: Host/Benutzer/DB stehen oft im Klartext in Fehlermeldungen
    (z. B. "Connect call failed ('192.168.x.x', 5432)") – dort ebenfalls schwärzen."""
    if isinstance(wert, str):
        for g in geheim:
            wert = wert.replace(g, REDACTED)
        return wert
    if isinstance(wert, dict):
        return {k: _geheim_aus_texten(v, geheim) for k, v in wert.items()}
    if isinstance(wert, (list, tuple)):
        return [_geheim_aus_texten(v, geheim) for v in wert]
    return wert


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry) -> dict[str, Any]:
    lz = getattr(entry, "runtime_data", None)
    if lz is None:
        # Eintrag nicht geladen (z. B. Schemafehler beim Start): nur die geschwärzte Konfiguration
        return {"beta": BETA, "geladen": False,
                "verbindung": async_redact_data(dict(entry.data), ZU_SCHWAERZEN),
                "optionen": dict(entry.options)}
    s = lz.schreiber
    try:
        groessen = await lz.db.groessen()
    except Exception as err:  # noqa: BLE001
        groessen = f"nicht abrufbar: {err}"
    ws = s.warteschlange
    daten = {
        "beta": BETA,
        "schema_version_unterstuetzt": [SCHEMA_VERSION_MIN, SCHEMA_VERSION_MAX],
        "schema_version_server": lz.db.version,
        # Verschlüsselt heißt nicht authentifiziert: nur die Modi pruefen_ca/pruefen_voll
        # prüfen das Serverzertifikat, nur pruefen_voll auch den Servernamen (0.1.35)
        "ssl_modus": entry.data.get(CONF_SSL, SSL_BEVORZUGT),
        "ssl_ca_gesetzt": bool(entry.data.get(CONF_SSL_CA)),
        "verschluesselt": lz.db.verschluesselt,
        "zertifikat_geprueft": bool(getattr(lz.db, "zertifikat_geprueft", False)),
        "tls_stand": getattr(lz.schreiber, "tls_stand", {}),
        "servername_geprueft": bool(getattr(lz.db, "zertifikat_geprueft", False))
        and entry.data.get(CONF_SSL) == SSL_PRUEFEN_VOLL,
        "verbindung": async_redact_data(dict(entry.data), ZU_SCHWAERZEN),
        "optionen": dict(entry.options),
        "stats": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in s.stats.items()},
        "puffer": s.puffer_laenge,
        "offline": s.offline,
        "offene_lieferung": None if s.offen is None else {
            "id": str(s.offen.id), "zeilen": s.offen.zeilen, "versuche": s.offen.versuche,
        },
        "warteschlange": {
            "pakete": len(ws.pakete), "zeilen": ws.zeilen, "bytes": ws.groesse,
            "unlesbar": list(ws.unlesbar), "unlesbar_bytes": ws.unlesbar_groesse,
            # 0.1.66: nicht sicher auf der Platte (stand 1: Datei da, Name nicht festgeschrieben; 2: womöglich keine Datei)
            "nicht_festgeschrieben": [{"id": str(p.id), "zeilen": len(p.zeilen), "stand": p.stand} for p in ws.ungesichert[:20]],
            "platte_fehler": ws.festschreiben_fehler, "platte_versuche": ws.festschreiben_versuche,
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
        # 0.1.45: Stand des Imports aus dem Recorder (ohne Entitätenliste)
        "import": dict(lz.einleser.stand) if getattr(lz, "einleser", None) is not None else None,
        "export": dict(lz.ausgeber.stand) if getattr(lz, "ausgeber", None) is not None else None,
    }
    geheim = [str(entry.data.get(k)) for k in ZU_SCHWAERZEN if entry.data.get(k)]
    geheim += [str(entry.options.get(OPT_LOGBUCH_DB))] if entry.options.get(OPT_LOGBUCH_DB) else []
    # Längste zuerst (Host "db" ist Teil von "db-server.lan"); sehr kurze Werte nicht ersetzen,
    # sonst würden z. B. "lzs" oder "db" überall im Text geschwärzt
    geheim = sorted({g for g in geheim if len(g) >= 4}, key=len, reverse=True)
    teile = {k: v for k, v in daten.items() if k not in ("verbindung",)}
    return {**_geheim_aus_texten(teile, geheim), "verbindung": daten["verbindung"]}
