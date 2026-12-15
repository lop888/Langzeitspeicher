"""Testumgebung: echte HA-Instanz, Datenbank durch eine Attrappe ersetzt."""

from __future__ import annotations

import pytest

import pg_schranke


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(scope="session", autouse=True)
def _pg_wegwerf_schranke():
    """0.1.36: vor dem ersten Test prüfen, dass freigegebene PG-Cluster Wegwerf-Cluster sind."""
    pg_schranke.pruefen()
    yield
