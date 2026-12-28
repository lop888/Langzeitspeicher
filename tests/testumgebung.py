"""0.1.66: Was die Tests vom jeweiligen Stand des HA-Testpakets und des Datenbanktreibers unabhängig macht (für beide conftest.py).

1. Das Testpaket für eigene Integrationen heißt seit HA 2026.11 „pytest-homeassistant“ und hat die Versionsnummer von HA. Bis 2026.10 war
   es „pytest-homeassistant-custom-component“. Die Tests nennen weiter den alten Namen; fehlt er, führt er auf das neue Paket.
2. asyncpg lässt beim Schließen seiner Verbindungen den Zeitgeber für unbenutzte (300 s) stehen, folgenlos. Das Testpaket wertet jeden
   übrigen Zeitgeber als Fehler. Nur dieser eine wird vorher weggeräumt, alle anderen fallen weiter auf.

In pytest.ini steht dazu „-p no:respx“: HA 2026.12 bringt httpx unter einem eigenen Namen mit und bricht ab, wenn das Zusatzpaket respx
httpx schon geladen hat, bevor HA dran ist.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.abc
import importlib.util
import sys

import pytest_asyncio

ALT, NEU = "pytest_homeassistant_custom_component", "pytest_homeassistant"


class _AlterName(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """import ALT.x liefert das Modul NEU.x – dasselbe Objekt, kein zweites."""

    def find_spec(self, name, path=None, target=None):
        return importlib.util.spec_from_loader(name, self) if name == ALT or name.startswith(f"{ALT}.") else None

    def create_module(self, spec):
        modul = importlib.import_module(NEU + spec.name[len(ALT):])
        spec.loader_state = modul.__spec__
        return modul

    def exec_module(self, modul) -> None:
        modul.__spec__ = modul.__spec__.loader_state        # Python hat die Angaben des alten Namens eingetragen


if importlib.util.find_spec(ALT) is None:
    sys.meta_path.insert(0, _AlterName())


@pytest_asyncio.fixture(autouse=True)
def pool_zeitgeber(verify_cleanup):
    """Baut auf verify_cleanup auf: Aufgeräumt wird nach dem Test und seinen eigenen Fixtures, aber vor der Prüfung des Testpakets."""
    schleife = asyncio.get_event_loop()
    yield
    for zeitgeber in list(getattr(schleife, "_scheduled", ())):
        if not zeitgeber.cancelled() and getattr(zeitgeber._callback, "__qualname__", "") == "PoolConnectionHolder._deactivate_inactive_connection":
            zeitgeber.cancel()
