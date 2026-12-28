"""README und Anleitungen nennen nur, was es gibt: Dateien, SQL-Funktionen, Aktionen, Pfade."""

from __future__ import annotations

from pathlib import Path
import re

import pytest
import yaml

from custom_components.lzs.const import VERSION

ORDNER = Path(__file__).parent.parent
TEXTE = [p for p in (ORDNER / "README.md", ORDNER / "docs" / "EXPORT.md", ORDNER / "docs" / "BETRIEB.md", ORDNER / "tests_extern" / "LIESMICH.txt") if p.exists()]


def _alle(*endungen: str) -> set[str]:
    return {p.name for p in ORDNER.rglob("*") if p.suffix in endungen and "dist" not in p.parts}


@pytest.mark.parametrize("text", TEXTE, ids=lambda p: p.name)
def test_genannte_dateien_gibt_es(text: Path) -> None:
    da = _alle(".sql", ".sh", ".py", ".md", ".txt", ".yaml")
    # „*_pg.py“ und „umstieg_*.sh“ sind Muster, „lzs_ca.pem“ und Ähnliches legt der Nutzer an
    genannt = set(re.findall(r"(?<![\w*{<])[A-Za-z0-9][\w-]*\.(?:sql|sh|py)\b(?!\*)", text.read_text(encoding="utf-8")))
    assert genannt and not {n for n in genannt if n not in da}


@pytest.mark.parametrize("text", TEXTE, ids=lambda p: p.name)
def test_genannte_funktionen_gibt_es(text: Path) -> None:
    quellen = "\n".join(p.read_text(encoding="utf-8") for o in ("sql", "custom_components/lzs", "server", "tests_extern") for p in (ORDNER / o).rglob("*")
                        if p.suffix in (".sql", ".py", ".sh"))
    genannt = set(re.findall(r"`([a-z_]{4,})\(", text.read_text(encoding="utf-8")))
    assert not {n for n in genannt if not re.search(rf"\b{n}\b", quellen)}


@pytest.mark.parametrize("text", TEXTE, ids=lambda p: p.name)
def test_genannte_aktionen_gibt_es(text: Path) -> None:
    aktionen = set(yaml.safe_load((ORDNER / "custom_components" / "lzs" / "services.yaml").read_text(encoding="utf-8")))
    genannt = set(re.findall(r"\blzs(?:_beta)?\.([a-z_]{4,})\b(?!\()", text.read_text(encoding="utf-8")))
    schema = set(re.findall(r"\b(?:TABLE|VIEW|FUNCTION|PROCEDURE)\s+(?:IF NOT EXISTS\s+)?([a-z_0-9]+)", "\n".join(
        p.read_text(encoding="utf-8") for p in (ORDNER / "sql").glob("*.sql"))))
    assert not {n for n in genannt if n not in aktionen and n not in schema}


# ------------------------------------------------------------------ 0.1.66: Versionen und Pfade

def _pfade(text: str) -> set[str]:
    """Pfade im Projekt: mindestens ein Ordner davor. Keine Adressen, keine absoluten Pfade, keine Platzhalter."""
    return set(re.findall(r"(?<![\w./~:\\*<-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:py|js|sql|sh|yaml|json|md|txt))\b", text))


def _fehlen(pfade: set[str]) -> list[str]:
    wurzeln = (ORDNER, ORDNER / "tests_extern", ORDNER / "custom_components" / "lzs")
    return sorted(p for p in pfade if not any((w / p).exists() for w in wurzeln))


@pytest.mark.parametrize("text", TEXTE, ids=lambda p: p.name)
def test_genannte_pfade_gibt_es(text: Path) -> None:
    assert _fehlen(_pfade(text.read_text(encoding="utf-8"))) == []


def test_readme_nennt_die_aktuelle_version() -> None:
    assert f"aktuell {VERSION})" in (ORDNER / "README.md").read_text(encoding="utf-8")
    assert (ORDNER / "CHANGELOG.md").read_text(encoding="utf-8").split("## ")[1].startswith(VERSION)


def test_schema_version_folgt_nicht_aus_den_dateinummern() -> None:
    """861 und 862 sind freiwillige Skripte ohne neue Schema-Version."""
    from custom_components.lzs.const import SCHEMA_VERSION_MAX

    schreiben = re.compile(r"INSERT INTO\s+(?:\S+\.)?schema_version[^;]*?VALUES\s*\(\s*(\d+)", re.I)
    stand = {int(n) for p in (ORDNER / "sql").glob("*.sql") for n in schreiben.findall(p.read_text(encoding="utf-8"))}
    assert max(stand) == SCHEMA_VERSION_MAX == 18
