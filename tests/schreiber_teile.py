"""Hilfe für Tests, die im Schreiber eine Konstante ersetzen (0.1.60).

Der Schreiber ist auf mehrere Dateien verteilt. Ein patch auf „…schreiber.BETA“ träfe nur noch den Kern, die
anderen Teile behielten ihren Wert – der Test prüfte dann still etwas anderes. im_schreiber ersetzt den Namen in
jedem Teil, der ihn benutzt, und scheitert, wenn ihn keiner benutzt.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import importlib
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

PAKET = "custom_components.lzs"
ORDNER = Path(__file__).resolve().parent.parent / "custom_components" / "lzs"


def teile() -> list[ModuleType]:
    """Alle Dateien des Schreibers als Module (der Kern schreiber.py und seine Teile)."""
    return [importlib.import_module(f"{PAKET}.{p.stem}") for p in sorted(ORDNER.glob("schreiber*.py"))]


@contextmanager
def im_schreiber(name: str, wert: Any) -> Iterator[None]:
    treffer = [m for m in teile() if name in vars(m)]
    assert treffer, f"Kein Teil des Schreibers benutzt {name}"
    with ExitStack() as stapel:
        for m in treffer:
            stapel.enter_context(patch.object(m, name, wert))
        yield
