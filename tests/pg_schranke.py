"""Schranke für die PostgreSQL-Tests (0.1.36).

Die *_pg.py-Tests legen Datenbanken, Schemas und Rollen an, löschen sie wieder und
schalten für die TLS-Tests ``ssl`` per ALTER SYSTEM um. Das darf nur eine
Wegwerf-Instanz treffen. Vorher liefen acht Dateien ohne jede Freigabe los (über
``runuser -u postgres psql`` am lokalen Cluster), auch wenn LZS_PG_HOST fehlte.

Zwei Wege, beide nur mit ausdrücklicher Freigabe:

* ``LZS_PG_HOST`` (+ ``LZS_PG_PORT``): Tests über Host/Socket als Benutzer postgres
* ``LZS_PG_LOKAL=1``: Tests über ``runuser -u postgres psql`` am lokalen Cluster

Vor dem ersten Test wird jeder freigegebene Cluster geprüft: Er darf außer
``postgres``, ``template0``, ``template1`` und ``lzs_test_*`` keine Datenbank
enthalten. Ein Cluster mit z. B. ``homeassistant`` ist kein Wegwerf-Cluster – dann
bricht der ganze Testlauf ab, bevor irgendetwas angelegt oder gelöscht wird.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

HOST = os.environ.get("LZS_PG_HOST")
PORT = os.environ.get("LZS_PG_PORT", "5432")
LOKAL = os.environ.get("LZS_PG_LOKAL") == "1"

ERLAUBT = "('postgres', 'template0', 'template1')"
FREMDE = (f"SELECT string_agg(datname, ', ' ORDER BY datname) FROM pg_database "
          f"WHERE datname NOT IN {ERLAUBT} AND datname !~ '^lzs_test_[a-z0-9_]+$'")   # 0.1.36: Regex statt LIKE mit Escape (unabhängig von Escape-Einstellungen)


def lokal_moeglich() -> bool:
    return LOKAL and bool(shutil.which("runuser")) and bool(shutil.which("psql"))


def _fremde_datenbanken(cmd: list[str]) -> str:
    r = subprocess.run([*cmd, "-X", "-q", "-A", "-t", "-d", "postgres", "-c", FREMDE],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        pytest.exit(f"PG-Schranke: Cluster nicht prüfbar ({' '.join(cmd[:4])} …): {r.stderr.strip()}", returncode=2)
    return r.stdout.strip()


def pruefen() -> None:
    """Bricht den Testlauf ab, wenn ein freigegebener Cluster kein Wegwerf-Cluster ist."""
    ziele = []
    if HOST:
        ziele.append((f"LZS_PG_HOST={HOST}:{PORT}", ["psql", "-h", HOST, "-p", PORT, "-U", "postgres"]))
    if lokal_moeglich():
        ziele.append(("LZS_PG_LOKAL (runuser)", ["runuser", "-u", "postgres", "--", "psql"]))
    for name, cmd in ziele:
        fremd = _fremde_datenbanken(cmd)
        if fremd:
            pytest.exit(f"PG-Schranke: {name} ist kein Wegwerf-Cluster (Datenbanken: {fremd}). "
                        f"Die PG-Tests legen Datenbanken/Rollen an, löschen sie und schalten ssl um – "
                        f"nur gegen eine eigene Test-Instanz laufen lassen.", returncode=2)
