"""0.1.38: TLS-Ampel – Zuordnung grün/gelb/rot, Auslesen des Serverzertifikats, Robustheit.

Der echte Handshake gegen PostgreSQL mit rollenden Zertifikaten wurde am 14.12.2026 gegen
einen Test-Cluster geprüft (pruefen_ca/pruefen_voll grün, bevorzugt gelb, fremde CA abgelehnt,
nach Rotation zeigt eine neue Verbindung die neue Zertifikat-Nr.).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest

from custom_components.lzs.db import TLS_WARN_TAGE, tls_ampel, zertifikat_lesen

GEPRUEFT = {"verschluesselt": True, "zertifikat_geprueft": True, "server_ssl": True,
            "tls_version": "TLSv1.3", "tage_rest": 100, "zertifikat_nr": 7, "modus": "pruefen_voll"}


def _zertifikat(ou: str | None, tage: int) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    attrs = [x509.NameAttribute(NameOID.COMMON_NAME, "db-server")]
    if ou:
        attrs.append(x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, ou))
    jetzt = datetime.now(UTC)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name(attrs))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "db-server Heim-CA")]))
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(jetzt - timedelta(days=1)).not_valid_after(jetzt + timedelta(days=tage, hours=1))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.DER)


def test_gruen_nur_wenn_geprueft_tls13_und_lange_gueltig():
    farbe, grund = tls_ampel(GEPRUEFT, True)
    assert farbe == "gruen" and "Nr. 7" in grund


@pytest.mark.parametrize(("aenderung", "farbe"), [
    ({}, "gruen"),
    ({"zertifikat_geprueft": False, "modus": "bevorzugt"}, "gelb"),
    ({"tage_rest": TLS_WARN_TAGE - 1}, "gelb"),
    ({"tage_rest": TLS_WARN_TAGE}, "gruen"),
    ({"tls_version": "TLSv1.2"}, "gelb"),
    ({"verschluesselt": False}, "rot"),
    ({"server_ssl": False}, "rot"),
    # 0.1.39: unvollständige Angaben sind gelb (vorher grün)
    ({"tage_rest": None}, "gelb"),
    ({"tls_version": None}, "gelb"),
    ({"tage_rest": None, "tls_version": None}, "gelb"),
    ({"zertifikat_fehler": "kaputt"}, "gelb"),
])
def test_zuordnung(aenderung, farbe):
    assert tls_ampel({**GEPRUEFT, **aenderung}, True)[0] == farbe


def test_ohne_verbindung_rot_und_ohne_stand_gelb():
    assert tls_ampel(GEPRUEFT, False)[0] == "rot"
    assert tls_ampel({}, True) == ("gelb", "noch nicht geprüft")
    assert tls_ampel({"fehler": "x"}, True)[0] == "gelb"


def test_zertifikat_lesen_nr_ablauf_aussteller():
    d = zertifikat_lesen(_zertifikat("Zertifikat 12", 60))
    assert d["zertifikat_nr"] == 12
    assert d["zertifikat_cn"] == "db-server"
    assert d["aussteller"] == "db-server Heim-CA"
    assert d["tage_rest"] == 60
    assert d["fingerprint"].endswith("…")


def test_zertifikat_ohne_nummer_und_kaputt():
    assert zertifikat_lesen(_zertifikat(None, 10))["zertifikat_nr"] is None
    assert zertifikat_lesen(_zertifikat("Abteilung", 10))["zertifikat_nr"] is None
    assert "zertifikat_fehler" in zertifikat_lesen(b"kein zertifikat")
