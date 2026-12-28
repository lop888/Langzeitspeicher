"""0.1.45: services.yaml, Übersetzungen und Dienst-Schemas passen zusammen (alle Dienste)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
from unittest.mock import patch

import yaml

from custom_components.lzs import _EINZELN, _EXPORT_SCHEMA, _IMPORT_SCHEMA
from custom_components.lzs.ausgeben_logik import ABWEICHUNGEN, SCHREIBMODI, VORGABEN
from custom_components.lzs.einlesen_logik import FILTER, MODI, QUELLEN
from custom_components.lzs.paar_logik import UEBERGAENGE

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
        assert set(f) == schema and {str(k) for k in _EINZELN} <= schema
        assert list(f)[:4] == ["entry_id", "quelle_entitaet", "ziel_entitaet", "uebergang"]
        assert f["zeitraum"]["selector"]["select"]["options"] == list(MODI)
        assert f["filter"]["selector"]["select"]["options"] == list(FILTER)
        assert f["quelle"]["selector"]["select"]["options"] == list(QUELLEN)
        assert f["uebergang"]["selector"]["select"]["options"] == list(UEBERGAENGE)
        # Textfelder: Die Auswahlliste von HA kennt nur Entitäten, die es dort gibt – die Quelle kann schon gelöscht sein, und
        # das Ziel muss es nur in lzs geben
        assert [list(f[x]["selector"]) for x in ("quelle_entitaet", "ziel_entitaet")] == [["text"], ["text"]]


def test_gebaute_beta(tmp_path: pathlib.Path) -> None:
    """Die Beta entsteht aus demselben Code: gleiche Aktionen, gleiche Felder, nur unter eigenem Namen."""
    spec = importlib.util.spec_from_file_location("build_beta", D.parent.parent / "tools" / "build_beta.py")
    bau = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bau)
    ziel = tmp_path / "lzs_beta"
    with patch.object(bau, "ZIEL", ziel), patch.object(bau, "WURZEL", tmp_path):
        bau.main()
    dienste = yaml.safe_load((ziel / "services.yaml").read_text(encoding="utf-8"))
    assert dienste.keys() == yaml.safe_load((D / "services.yaml").read_text(encoding="utf-8")).keys()
    auswahl = [f["selector"]["config_entry"]["integration"] for d in dienste.values()
               for f in (d or {}).get("fields", {}).values() if "config_entry" in f["selector"]]
    assert auswahl and set(auswahl) == {"lzs_beta"}
    anders = {p.relative_to(ziel).as_posix() for p in ziel.rglob("*") if p.is_file()
              and p.read_bytes() != (D / p.relative_to(ziel)).read_bytes()}
    assert anders == {"const.py", "manifest.json", "services.yaml"}


def test_jede_sprache_vollstaendig() -> None:
    dienste = yaml.safe_load((D / "services.yaml").read_text(encoding="utf-8"))
    dateien = [D / "strings.json", *(D / "translations").glob("*.json")]
    assert len(dateien) == 10
    for datei in dateien:
        tr = json.loads(datei.read_text(encoding="utf-8"))["services"]
        for name, d in dienste.items():
            texte = tr[name]["fields"]
            assert set(texte) == set((d or {}).get("fields", {})), (datei.name, name)
            assert all(x["name"] and x["description"] for x in texte.values()), (datei.name, name)


def test_export_felder_wie_schema() -> None:
    dienste = yaml.safe_load((D / "services.yaml").read_text(encoding="utf-8"))
    schema = {str(k) for k in _EXPORT_SCHEMA.schema}
    for name in ("export_vorschau", "export_starten"):
        f = dienste[name]["fields"]
        assert set(f) == schema
        assert f["zeitraum"]["selector"]["select"]["options"] == list(MODI)
        assert f["filter"]["selector"]["select"]["options"] == list(FILTER)
        assert f["modus"]["selector"]["select"]["options"] == list(SCHREIBMODI)
        # Die Quelle steht in lzs und oft nicht mehr in HA (Textfeld), das Ziel ist eine Entität von HA (Auswahlliste)
        assert [list(f[x]["selector"]) for x in ("quelle_entitaet", "ziel_entitaet")] == [["text"], ["entity"]]
        assert f["bei_abweichung"]["selector"]["select"]["options"] == list(ABWEICHUNGEN)
        assert f["art_unbekannt"]["selector"]["select"]["options"] == list(VORGABEN)
        assert f["uebergang"]["selector"]["select"]["options"] == list(UEBERGAENGE)
    assert set(dienste["export_abbrechen"]["fields"]) == {"entry_id"}
