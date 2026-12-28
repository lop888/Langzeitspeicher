"""Ende-zu-Ende-Tests: echte HA-Testinstanz + echtes PostgreSQL/TimescaleDB mit vollem Schema (siehe ../LIESMICH.txt)."""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent / "tests"))

import pg_schranke  # noqa: E402
from testumgebung import pool_zeitgeber  # noqa: E402, F401  (Fixture; leitet dabei auch den alten Namen des HA-Testpakets um)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(scope="session", autouse=True)
def _pg_wegwerf_schranke():
    pg_schranke.pruefen()
    yield
