"""0.1.45: services.yaml, Übersetzungen und Dienst-Schemas passen zusammen (alle Dienste)."""

from __future__ import annotations

import json
import pathlib

import yaml

from custom_components.lzs import _IMPORT_SCHEMA
from custom_components.lzs.einlesen_logik import FILTER, MODI, QUELLEN

D = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "lzs"


def test_jeder_dienst_und_jedes_feld_uebersetzt() -> None:
    dienste = yaml.safe_load((D / "services.yaml").read_text(encoding="utf-8"))
    for datei in ("strings.json", "translations/de.json", "translations/en.json"):
        tr = json.loads((D / datei).read_text(encoding="utf-8"))["services"]
        for name, d in dienste.items():
            assert name in tr, (datei, name)
            assert tr[name].get("name") and tr[name].get("description"), (datei, name)
            assert set((d or {}).get("fields", {})) == set(tr[name].get("fields", {})), (datei, name)


def test_import_felder_wie_schema() -> None:
    dienste = yaml.safe_load((D / "services.yaml").read_text(encoding="utf-8"))
    schema = {str(k) for k in _IMPORT_SCHEMA.schema}
    for name in ("import_vorschau", "import_starten"):
        f = dienste[name]["fields"]
        assert set(f) == schema
        assert f["zeitraum"]["selector"]["select"]["options"] == list(MODI)
        assert f["filter"]["selector"]["select"]["options"] == list(FILTER)
        assert f["quelle"]["selector"]["select"]["options"] == list(QUELLEN)
