"""0.1.41: server/pg_tls.sh – Ablauftests mit echtem openssl in einem Wegwerf-Verzeichnis.

Nur die Funktionen des Skripts werden geladen (source); Reload und "Server liefert aus" sind
nachgebildet, kein PostgreSQL, kein systemd, kein Cron. Gegen 0.1.40 schlagen fehl:
Sicherung scheitert, Rückweg unbestätigt, Startschutz-Wettlauf, fehlende Reserve.

    PG_TLS_SKRIPT=<anderes pg_tls.sh> python3 -m pytest tests/test_pg_tls_0141.py
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest

SKRIPT = pathlib.Path(os.environ.get("PG_TLS_SKRIPT", pathlib.Path(__file__).resolve().parents[1] / "server" / "pg_tls.sh"))

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("openssl") and shutil.which("flock")),
                                reason="bash/openssl/flock fehlen")

STUBS = r'''
sleep() { :; }
server_fp() { cat "$SIM/ausgeliefert" 2>/dev/null; }
pg_reload() {
  local n; n=$(cat "$SIM/fail" 2>/dev/null || echo 0)
  if [ "$n" -gt 0 ]; then echo $((n-1)) > "$SIM/fail"; return 1; fi
  [ -e "$SIM/haengt" ] && return 0
  fp "$TLS_DIR/server.crt" > "$SIM/ausgeliefert"
}
'''


def _bash(tmp: pathlib.Path, befehl: str, vorher: str = "") -> subprocess.CompletedProcess:
    env = {**os.environ, "SIM": str(tmp), "TLS_DIR": str(tmp / "tls"), "CA_DIR": str(tmp / "ca"),
           "STATE_DIR": str(tmp / "state"), "LOG": str(tmp / "log"), "LOCK_FILE": str(tmp / "lock"),
           "CONF_D": str(tmp / "conf")}
    if hasattr(os, "getuid") and os.getuid() != 0:
        pytest.skip("aktiv_setzen braucht root (install -o postgres)")
    code = f'source "{SKRIPT}"\n{STUBS}\n{vorher}\n{befehl}\n'
    return subprocess.run(["bash", "-c", code], env=env, capture_output=True, text=True, timeout=120)


@pytest.fixture
def anlage(tmp_path):
    r = _bash(tmp_path, '''
ca_anlegen && paar_erzeugen "$SIM/start" 60 && aktiv_setzen "$SIM/start" && reserve_sicherstellen \
  && fp "$TLS_DIR/server.crt" > "$SIM/ausgeliefert" && state_set aktiv_seit 1 && echo OK''')
    assert "OK" in r.stdout, r.stderr
    return tmp_path


def fp(tmp, rel):
    return _bash(tmp, f'fp "$SIM/{rel}"').stdout.strip()


def status(tmp):
    return (tmp / "state" / "ergebnis").read_text().strip()


def test_rotation_normal(anlage):
    alt, res = fp(anlage, "tls/server.crt"), fp(anlage, "ca/reserve/server.crt")
    r = _bash(anlage, "cmd_rotieren --jetzt")
    assert r.returncode == 0, r.stderr
    assert fp(anlage, "tls/server.crt") == res != alt
    assert status(anlage) == "ok" and fp(anlage, "ca/reserve/server.crt") not in ("", res)


def test_sicherung_scheitert_nichts_geaendert(anlage):
    alt = fp(anlage, "tls/server.crt")
    r = _bash(anlage, "cmd_rotieren --jetzt",
              vorher='cp() { case "$*" in *vorher*) return 1;; esac; command cp "$@"; }')
    assert r.returncode == 1
    assert fp(anlage, "tls/server.crt") == alt
    assert status(anlage) == "fehler_sicherung"


def test_rueckweg_bestaetigt(anlage):
    alt = fp(anlage, "tls/server.crt")
    (anlage / "fail").write_text("1")
    r = _bash(anlage, "cmd_rotieren --jetzt")
    assert r.returncode == 1
    assert fp(anlage, "tls/server.crt") == alt == (anlage / "ausgeliefert").read_text().strip()
    assert status(anlage) == "fehler_rotation"


def test_rueckweg_unbestaetigt_eigener_status(anlage):
    (anlage / "fail").write_text("1")
    (anlage / "haengt").write_text("")
    (anlage / "ausgeliefert").write_text("kaputt\n")
    r = _bash(anlage, "cmd_rotieren --jetzt")
    assert r.returncode == 1
    assert status(anlage) == "fehler_rueckweg"
    assert (anlage / "state" / "vorher" / "server.crt").is_file()   # Sicherung bleibt für Handarbeit


def test_keine_neue_reserve_eigener_status(anlage):
    r = _bash(anlage, "cmd_rotieren --jetzt", vorher='reserve_sicherstellen() { paar_ok "$RES_DIR/server.crt" "$RES_DIR/server.key"; }')
    assert r.returncode == 0
    assert status(anlage) == "ok_ohne_reserve"


def test_startschutz_prueft_unter_der_sperre(anlage):
    """Aktives Paar ist kurz kaputt, während ein anderer Lauf die Sperre hält und es repariert –
    der Startschutz darf danach nicht die Reserve verbrauchen."""
    aktiv, res = fp(anlage, "tls/server.crt"), fp(anlage, "ca/reserve/server.crt")
    key = (anlage / "tls" / "server.key").read_bytes()
    (anlage / "tls" / "server.key.gut").write_bytes(key)
    (anlage / "tls" / "server.key").write_text("kaputt")
    halter = subprocess.Popen(["bash", "-c", f'exec 9>"{anlage}/lock"; flock 9; sleep 2; '
                               f'cp "{anlage}/tls/server.key.gut" "{anlage}/tls/server.key"; sleep 0.5'])
    import time
    time.sleep(0.5)
    r = _bash(anlage, "cmd_startcheck")
    halter.wait(10)
    assert r.returncode == 0
    assert fp(anlage, "tls/server.crt") == aktiv
    assert fp(anlage, "ca/reserve/server.crt") == res


def test_startschutz_setzt_reserve_ein(anlage):
    res = fp(anlage, "ca/reserve/server.crt")
    (anlage / "tls" / "server.key").write_text("kaputt")
    r = _bash(anlage, "cmd_startcheck")
    assert r.returncode == 0
    assert fp(anlage, "tls/server.crt") == res
    assert status(anlage) == "startschutz_reserve"
