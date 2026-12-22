"""0.1.55: Alle Sprachdateien haben dieselben Schlüssel wie en.json und dieselben Platzhalter."""

from __future__ import annotations

import json
import pathlib
import re

import pytest

D = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "lzs"
REF = json.loads((D / "translations" / "en.json").read_text(encoding="utf-8"))
SPRACHEN = sorted(p.stem for p in (D / "translations").glob("*.json"))


def _flach(d: dict, p: tuple = ()) -> dict:
    out = {}
    for k, v in d.items():
        out.update(_flach(v, p + (k,)) if isinstance(v, dict) else {p + (k,): v})
    return out


def _marken(s: str) -> tuple:
    return sorted(re.findall(r"\{\w+\}", s)), s.count("**"), s.count("\n")


def test_mindestens_die_neuen_sprachen() -> None:
    assert {"de", "en", "fr", "es", "it", "nl", "pl", "la", "he"} <= set(SPRACHEN)


@pytest.mark.parametrize("sprache", SPRACHEN)
def test_schluessel_und_platzhalter(sprache: str) -> None:
    ref = _flach(REF)
    tr = _flach(json.loads((D / "translations" / f"{sprache}.json").read_text(encoding="utf-8")))
    assert set(tr) == set(ref)
    for k, s in ref.items():
        assert isinstance(tr[k], str) and tr[k].strip(), (sprache, k)
        assert _marken(tr[k]) == _marken(s), (sprache, k)


def test_strings_gleich_deutsch() -> None:
    assert (D / "strings.json").read_bytes() == (D / "translations" / "de.json").read_bytes()
