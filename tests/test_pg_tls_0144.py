"""0.1.44: server/pg_tls.sh merkt sich die Servernamen (PG_TLS_SAN).

Vorher galten die Namen nur in dem Lauf, in dem PG_TLS_SAN gesetzt war. Die tägliche Rotation per Cron
läuft ohne diese Variable und erzeugte neue Reserven mit den Standardnamen (DNS:db-server, IP:127.0.0.1).
Mit "Prüfen (CA + Name)" und der Server-IP in HA rückt ab der zweiten Rotation ein Zertifikat ohne diese IP
nach – HA lehnt den Server dann ab. Gegen 0.1.43 schlagen beide Rotationsfälle fehl:

    PG_TLS_SKRIPT=<pg_tls.sh aus 0.1.43> python3 -m pytest tests/test_pg_tls_0144.py
"""

from __future__ import annotations

import subprocess

import pytest

from test_pg_tls_0141 import _bash, fp, status  # noqa: F401  (gleicher Aufbau, gleiche Stubs)

IP = "192.168.178.174"
NAMEN = f"DNS:db-server,IP:{IP},IP:127.0.0.1"


def _namen(pfad) -> str:
    r = subprocess.run(["openssl", "x509", "-in", str(pfad), "-noout", "-ext", "subjectAltName"],
                       capture_output=True, text=True)
    return r.stdout


def _anlage(tmp, merken: bool, monkeypatch):
    """Wie "einrichten" mit PG_TLS_SAN (beim Start gesetzt, wie auf der Kommandozeile); merken=False bildet
    eine Anlage von vor 0.1.44 nach (kein Merker). Danach läuft alles ohne PG_TLS_SAN, wie per Cron."""
    monkeypatch.setenv("PG_TLS_SAN", NAMEN)
    merk = 'state_set san "$PG_TLS_SAN"' if merken else ":"
    r = _bash(tmp, f'''
{merk}
ca_anlegen && paar_erzeugen "$SIM/start" 60 && aktiv_setzen "$SIM/start" && reserve_sicherstellen \\
  && fp "$TLS_DIR/server.crt" > "$SIM/ausgeliefert" && state_set aktiv_seit 1 && echo OK''')
    assert "OK" in r.stdout, r.stderr
    assert IP in _namen(tmp / "tls" / "server.crt") and IP in _namen(tmp / "ca" / "reserve" / "server.crt")
    monkeypatch.delenv("PG_TLS_SAN")


@pytest.mark.parametrize("merken", [True, False], ids=["gemerkt", "aus_aktivem_zertifikat"])
def test_rotation_per_cron_behaelt_die_namen(tmp_path, merken, monkeypatch):
    _anlage(tmp_path, merken, monkeypatch)
    for _ in range(3):   # Cron: ohne PG_TLS_SAN; ab der 2. Rotation ist die nachgerückte Reserve eine neue
        r = _bash(tmp_path, "cmd_rotieren --jetzt")
        assert r.returncode == 0, r.stderr
        assert status(tmp_path) == "ok"
        assert IP in _namen(tmp_path / "tls" / "server.crt"), "aktives Zertifikat ohne Server-IP"
        assert IP in _namen(tmp_path / "ca" / "reserve" / "server.crt"), "neue Reserve ohne Server-IP"


def test_ohne_angaben_bleibt_der_standard(tmp_path, monkeypatch):
    monkeypatch.delenv("PG_TLS_SAN", raising=False)
    r = _bash(tmp_path, '''
ca_anlegen && paar_erzeugen "$SIM/start" 60 && aktiv_setzen "$SIM/start" && echo OK''')
    assert "OK" in r.stdout, r.stderr
    namen = _namen(tmp_path / "tls" / "server.crt")
    assert "db-server" in namen and "127.0.0.1" in namen


def test_ausdrueckliche_angabe_geht_vor(tmp_path, monkeypatch):
    _anlage(tmp_path, True, monkeypatch)
    monkeypatch.setenv("PG_TLS_SAN", "DNS:anders,IP:10.0.0.9")
    r = _bash(tmp_path, 'rm -rf "$RES_DIR"; reserve_sicherstellen && echo OK')
    assert "OK" in r.stdout, r.stderr
    assert "10.0.0.9" in _namen(tmp_path / "ca" / "reserve" / "server.crt")
