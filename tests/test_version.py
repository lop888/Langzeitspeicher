"""Die Version steht an zwei Stellen: manifest.json (HA) und const.VERSION (Sensor „Version“).

In 0.1.58 war zuerst nur das Manifest angehoben – der Sensor zeigte nach dem Einspielen weiter 0.1.57.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

from custom_components.lzs.const import VERSION, VERSION_ERSTELLT

WURZEL = Path(__file__).resolve().parent.parent


def test_version_an_allen_stellen_gleich() -> None:
    manifest = json.loads((WURZEL / "custom_components" / "lzs" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == VERSION
    kopf = re.search(r"^## (\S+) – (\d{4}-\d\d-\d\d)", (WURZEL / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    assert kopf and kopf.groups() == (VERSION, VERSION_ERSTELLT)
