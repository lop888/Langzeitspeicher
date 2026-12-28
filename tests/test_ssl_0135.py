"""0.1.35: TLS mit Zertifikatsprüfung (pruefen_ca / pruefen_voll), rückwärtskompatibel.

Vorher setzte ssl_kontext() in jedem Modus check_hostname = False und CERT_NONE: auch
"erzwungen" war nur verschlüsselt, nie authentifiziert. Bestehende Einträge behalten ihren
Modus und ihr Verhalten. Die echten Handshakes prüft tests/test_db_pg.py (LZS_PG_SSL_CA).
"""

from __future__ import annotations

import ssl
from unittest.mock import patch

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.lzs.config_flow import _bereinigen, _pruefen
from custom_components.lzs.const import DOMAIN
from custom_components.lzs.db import (
    SSL_AUS,
    SSL_BEVORZUGT,
    SSL_ERZWUNGEN,
    SSL_MODI,
    SSL_PRUEFEN_CA,
    SSL_PRUEFEN_VOLL,
    ist_zertifikatsfehler,
    ssl_kontext,
)
from custom_components.lzs.diagnostics import async_get_config_entry_diagnostics

from test_integration import DATEN, FalscheDB, _einrichten
from test_integration import db  # noqa: F401  (Fixture)


def test_modi_rueckwaertskompatibel() -> None:
    # gespeicherte Werte der alten Einträge gibt es weiter, Standard bleibt "bevorzugt"
    assert {SSL_BEVORZUGT, SSL_ERZWUNGEN, SSL_AUS} <= set(SSL_MODI)
    for modus in (SSL_BEVORZUGT, SSL_ERZWUNGEN):
        ctx = ssl_kontext(modus)
        assert ctx.verify_mode == ssl.CERT_NONE and ctx.check_hostname is False
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ssl_kontext().verify_mode == ssl.CERT_NONE   # Aufruf ohne Argumente wie bisher


def test_pruefen_modi_pruefen_wirklich(tmp_path) -> None:
    ctx = ssl_kontext(SSL_PRUEFEN_VOLL)               # ohne CA: Stammzertifikate des Systems
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    ctx = ssl_kontext(SSL_PRUEFEN_CA)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is False
    with pytest.raises(OSError):
        ssl_kontext(SSL_PRUEFEN_VOLL, str(tmp_path / "gibt_es_nicht.pem"))
    kaputt = tmp_path / "kaputt.pem"
    kaputt.write_text("-----BEGIN CERTIFICATE-----\nkein zertifikat\n-----END CERTIFICATE-----\n")
    with pytest.raises(ssl.SSLError):
        ssl_kontext(SSL_PRUEFEN_CA, str(kaputt))


def test_zertifikatsfehler_auch_verpackt() -> None:
    innen = ssl.SSLCertVerificationError("certificate verify failed")
    try:
        try:
            raise innen
        except ssl.SSLError as e:
            raise ConnectionError("TLS fehlgeschlagen") from e
    except ConnectionError as aussen:
        assert ist_zertifikatsfehler(aussen)
    assert not ist_zertifikatsfehler(ConnectionError("rejected SSL upgrade"))


def test_leere_ca_wird_nicht_gespeichert() -> None:
    assert "ssl_ca" not in _bereinigen({**DATEN, "ssl_ca": "  "})
    assert _bereinigen({**DATEN, "ssl_ca": " /config/ca.pem "})["ssl_ca"] == "/config/ca.pem"


async def test_pruefen_meldet_ca_und_zertifikat_getrennt(hass: HomeAssistant, tmp_path) -> None:
    daten = {**DATEN, "ssl": SSL_PRUEFEN_VOLL, "ssl_ca": str(tmp_path / "fehlt.pem")}
    assert await _pruefen(daten) == "ssl_ca"

    async def abgelehnt(self):
        raise ssl.SSLCertVerificationError("certificate verify failed: Hostname mismatch")

    async def weg(self):
        raise OSError("Connect call failed")

    with patch("custom_components.lzs.config_flow.Datenbank.verbinden", abgelehnt):
        assert await _pruefen({**DATEN, "ssl": SSL_PRUEFEN_VOLL}) == "ssl_zertifikat"
    with patch("custom_components.lzs.config_flow.Datenbank.verbinden", weg):
        assert await _pruefen({**DATEN, "ssl": SSL_PRUEFEN_VOLL}) == "keine_verbindung"


async def test_einrichtung_speichert_ca_absolut(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.lzs.config_flow._pruefen", return_value=None) as pruefen, \
         patch("custom_components.lzs.async_setup_entry", return_value=True), \
         patch("custom_components.lzs.async_unload_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**DATEN, "ssl": SSL_PRUEFEN_VOLL, "ssl_ca": "lzs_ca.pem"})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["ssl"] == SSL_PRUEFEN_VOLL
    assert result["data"]["ssl_ca"] == hass.config.path("lzs_ca.pem")
    assert pruefen.call_args.args[0]["ssl_ca"] == hass.config.path("lzs_ca.pem")


async def test_diagnose_unterscheidet_verschluesselt_und_geprueft(hass: HomeAssistant, db: FalscheDB) -> None:
    db.verschluesselt, db.zertifikat_geprueft = True, False
    entry = await _einrichten(hass, db)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["ssl_modus"] == SSL_BEVORZUGT and diag["ssl_ca_gesetzt"] is False
    assert (diag["verschluesselt"], diag["zertifikat_geprueft"], diag["servername_geprueft"]) == (True, False, False)
    neu = {**entry.data, "ssl": SSL_PRUEFEN_VOLL, "ssl_ca": "/config/ca.pem"}
    entry.runtime_data.daten_stand = neu             # sonst lädt sich der Eintrag mit der neuen Verbindung neu (0.1.62)
    hass.config_entries.async_update_entry(entry, data=neu)
    db.zertifikat_geprueft = True
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["ssl_ca_gesetzt"] is True
    assert (diag["zertifikat_geprueft"], diag["servername_geprueft"]) == (True, True)
