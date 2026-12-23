"""0.1.60: Der Schreiber ist auf mehrere Dateien verteilt – diese Tests halten den Aufbau zusammen.

Fehler beim Verteilen sind still: Fehlt einer Datei ein Import, fällt das erst auf, wenn genau diese Stelle läuft
(z. B. nach einem DB-Ausfall mit voller Platte). Haben zwei Teile eine Methode mit demselben Namen, gilt nur eine.
"""

from __future__ import annotations

import ast
import builtins
from collections import Counter
import dis
import inspect
from pathlib import Path
from types import CodeType, FunctionType, ModuleType

import pytest

from custom_components.lzs.schreiber import Schreiber
from schreiber_teile import teile

ZEILEN_MAX = 700


def _funktionen(modul: ModuleType) -> list[FunctionType]:
    """Alle Funktionen und Methoden, deren Code in dieser Datei steht (nicht die von dataclass erzeugten)."""
    alle = list(vars(modul).values())
    for k in vars(modul).values():
        if inspect.isclass(k) and k.__module__ == modul.__name__:
            alle += [m.fget if isinstance(m, property) else getattr(m, "__func__", m) for m in vars(k).values()]
    return [f for f in alle if isinstance(f, FunctionType) and f.__code__.co_filename == modul.__file__]


def _globale(code: CodeType) -> set[str]:
    namen = {i.argval for i in dis.get_instructions(code) if i.opname == "LOAD_GLOBAL"}
    for k in code.co_consts:
        if isinstance(k, CodeType):
            namen |= _globale(k)
    return namen


def _baum(modul: ModuleType) -> ast.Module:
    return ast.parse(Path(modul.__file__).read_text(encoding="utf-8"))


def _self_felder(baum: ast.AST, kontext: type) -> set[str]:
    return {x.attr for x in ast.walk(baum) if isinstance(x, ast.Attribute) and isinstance(x.ctx, kontext)
            and isinstance(x.value, ast.Name) and x.value.id == "self"}


def _kernfelder() -> set[str]:
    """Felder, die Schreiber.__init__ anlegt (samt optionen_setzen, das __init__ aufruft)."""
    kern = next(m for m in teile() if m.__name__.endswith(".schreiber"))
    klasse = next(n for n in _baum(kern).body if isinstance(n, ast.ClassDef) and n.name == "Schreiber")
    return set().union(*(_self_felder(m, ast.Store) for m in klasse.body
                         if isinstance(m, ast.FunctionDef) and m.name in ("__init__", "optionen_setzen")))


@pytest.mark.parametrize("modul", teile(), ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_jeder_benutzte_name_ist_da(modul: ModuleType) -> None:
    funktionen = _funktionen(modul)
    assert funktionen, "nichts gefunden – prüft der Test noch das Richtige?"
    fehlt = {(f.__qualname__, n) for f in funktionen for n in _globale(f.__code__)
             if n not in vars(modul) and not hasattr(builtins, n)}
    assert not fehlt


def test_keine_methode_doppelt() -> None:
    zahl = Counter(n for k in Schreiber.__mro__[:-1] for n in vars(k) if not n.startswith("__"))
    assert [n for n, z in zahl.items() if z > 1] == []


def test_teile_ohne_eigenen_zustand() -> None:
    """Jedes Feld legt der Kern an: Ein Teil setzt nichts Neues und benutzt nichts, was es nicht gibt."""
    bekannt = _kernfelder()
    methoden = {n for k in Schreiber.__mro__[:-1] for n in vars(k)}
    for modul in teile():
        if modul.__name__.endswith("schreiber_zeile"):
            continue     # eigene kleine Klassen, kein Teil von Schreiber
        baum = _baum(modul)
        assert _self_felder(baum, ast.Store) - bekannt == set(), modul.__name__
        assert _self_felder(baum, ast.Load) - bekannt - methoden == set(), modul.__name__


def test_meldungen_unter_einem_namen() -> None:
    """Wie vor 0.1.60: Log-Einstellungen und Filter auf „…schreiber“ gelten für alle Teile."""
    namen = {vars(m)["_LOGGER"].name for m in teile() if "_LOGGER" in vars(m)}
    assert namen == {"custom_components.lzs.schreiber"}


def test_keine_datei_wird_wieder_zum_block() -> None:
    lang = {m.__name__: n for m in teile()
            if (n := len(Path(m.__file__).read_text(encoding="utf-8").splitlines())) > ZEILEN_MAX}
    assert not lang, f"über {ZEILEN_MAX} Zeilen – besser nach Thema weiter aufteilen"
