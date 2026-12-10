"""Baut aus custom_components/lzs den Beta-Kanal custom_components/lzs_beta.

Gleicher Code, nur Domain, Name, BETA-Schalter und Standard-Schema werden
ersetzt. Nie von Hand ändern – sonst testet die Beta etwas anderes als das,
was später produktiv läuft.

    python3 tools/build_beta.py            -> dist/custom_components/lzs_beta
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil

WURZEL = Path(__file__).resolve().parent.parent
QUELLE = WURZEL / "custom_components" / "lzs"
ZIEL = WURZEL / "dist" / "custom_components" / "lzs_beta"


def main() -> None:
    if ZIEL.exists():
        shutil.rmtree(ZIEL)
    shutil.copytree(QUELLE, ZIEL, ignore=shutil.ignore_patterns("__pycache__"))

    const = ZIEL / "const.py"
    text = const.read_text(encoding="utf-8")
    for alt, neu in (
        ('DOMAIN = "lzs"', 'DOMAIN = "lzs_beta"'),
        ('NAME = "Langzeitspeicher"', 'NAME = "Langzeitspeicher Beta"'),
        ("BETA = False", "BETA = True"),
    ):
        if alt not in text:
            raise SystemExit(f"Erwartete Zeile fehlt in const.py: {alt}")
        text = text.replace(alt, neu)
    const.write_text(text, encoding="utf-8")

    dienste = ZIEL / "services.yaml"
    text = dienste.read_text(encoding="utf-8")
    if text.count("integration: lzs\n") != text.count("integration:"):
        raise SystemExit("services.yaml: unerwarteter integration-Eintrag")
    dienste.write_text(text.replace("integration: lzs\n", "integration: lzs_beta\n"), encoding="utf-8")

    manifest_pfad = ZIEL / "manifest.json"
    manifest = json.loads(manifest_pfad.read_text(encoding="utf-8"))
    manifest["domain"] = "lzs_beta"
    manifest["name"] = "Langzeitspeicher Beta"
    manifest["version"] = manifest["version"] + "-beta"
    manifest_pfad.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"Beta gebaut: {ZIEL.relative_to(WURZEL)} (Version {manifest['version']})")


if __name__ == "__main__":
    main()
