"""Test 6: Fehler in jede Zeile. Ein pytest-Zusatz, der in jede Anweisung des Codes einen kleinen Fehler einbaut und nachsieht,
ob ein Test es merkt. Was niemand merkt, ist entweder gleichwertig – oder dort fehlt ein Test.

1. Aufnehmen, welcher Test welche Zeile ausführt (einmal, einige Minuten):
       MUT_AUFNAHME=/tmp/spur.json PYTHONPATH=.:tests:tests_extern/mutation pytest -p fehler_ueberall tests ...
2. Fehler einbauen: je Fehler ein eigener Prozess (fork nach dem Einsammeln der Tests, also ohne neuen Start), darin nur die
   Tests, die diese Zeile ausführen, bis einer scheitert: zuerst, wer in derselben Funktion schon Fehler fand, dann abwechselnd
   der schnellste und der, der dort am ehesten selten ausgeführte Zeilen erreicht:
       MUT_SPUR=/tmp/spur.json MUT_DATEIEN=schreiber_regeln.py,logik.py MUT_AUS=/tmp/ueberlebt.json pytest -p fehler_ueberall tests ...
"""

from __future__ import annotations

import ast
import copy
import json
import os
import pathlib
import signal
import sys
import tempfile
import time

import pytest

PAKET = "custom_components.lzs"
ORDNER = pathlib.Path.cwd() / "custom_components" / "lzs"
AUFNAHME = os.environ.get("MUT_AUFNAHME")
SPUR = os.environ.get("MUT_SPUR")
WERKZEUG = 4


# ---------------------------------------------------------------- 1. Aufnehmen

_spur: dict[str, list] = {}
_treffer: set[tuple[str, int]] = set()


def _codes(code):
    yield code
    for c in code.co_consts:
        if hasattr(c, "co_consts"):
            yield from _codes(c)


def _zeile(code, zeile):
    _treffer.add((code.co_filename, zeile))
    return sys.monitoring.DISABLE


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    if not AUFNAHME:
        yield
        return
    if not _spur:
        m = sys.monitoring
        m.use_tool_id(WERKZEUG, "spur")
        m.register_callback(WERKZEUG, m.events.LINE, _zeile)
    _scharf()
    _treffer.clear()
    sys.monitoring.restart_events()
    t = time.monotonic()
    yield
    zeilen: dict[str, list[int]] = {}
    for datei, z in _treffer:
        zeilen.setdefault(os.path.basename(datei), []).append(z)
    _spur[item.nodeid] = [round(time.monotonic() - t, 3), {d: sorted(z) for d, z in zeilen.items()}]


_fertig: set[str] = set()


def _scharf() -> None:
    """Zeilenereignisse für alles, was inzwischen geladen ist."""
    for name, mod in list(sys.modules.items()):
        if name.startswith(PAKET) and name not in _fertig and getattr(mod, "__file__", None):
            _fertig.add(name)
            for f in _funktionen(mod).values():
                for c in _codes(f.__code__):
                    sys.monitoring.set_local_events(WERKZEUG, c, sys.monitoring.events.LINE)


def pytest_sessionfinish(session, exitstatus):
    if AUFNAHME and _spur:
        with open(AUFNAHME, "w", encoding="utf-8") as f:
            json.dump(_spur, f)


# ---------------------------------------------------------------- Funktionen eines Moduls

def _auspacken(x):
    if isinstance(x, (staticmethod, classmethod)):
        x = x.__func__
    if isinstance(x, property):
        x = x.fget
    if hasattr(x, "func") and not hasattr(x, "__code__"):       # cached_property
        x = x.func
    while hasattr(x, "__wrapped__"):
        x = x.__wrapped__
    return x if hasattr(x, "__code__") else None


def _funktionen(mod) -> dict[str, object]:
    aus = {}
    for n, x in list(vars(mod).items()):
        if isinstance(x, type) and x.__module__ == mod.__name__:
            for m, y in list(vars(x).items()):
                f = _auspacken(y)
                if f is not None and f.__code__.co_filename == mod.__file__:
                    aus[f"{n}.{m}"] = f
        else:
            f = _auspacken(x)
            if f is not None and getattr(f, "__module__", None) == mod.__name__ and f.__code__.co_filename == mod.__file__:
                aus[n] = f
    return aus


# ---------------------------------------------------------------- 2. Fehler erzeugen

_VERGLEICH = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
              ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}
_GRENZE = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_MELDUNG = {"_LOGGER", "_fehler", "_melden", "debug", "info", "warning", "error", "exception"}


def _ist_meldung(n: ast.AST) -> bool:
    if isinstance(n, ast.Expr):
        n = n.value
    if isinstance(n, ast.Await):
        n = n.value
    if not isinstance(n, ast.Call):
        return False
    f = n.func
    if isinstance(f, ast.Attribute):
        return f.attr in _MELDUNG or (isinstance(f.value, ast.Name) and f.value.id == "_LOGGER")
    return isinstance(f, ast.Name) and f.id in _MELDUNG


class _Sammler(ast.NodeVisitor):
    """Alle Stellen einer Funktion, an denen sich ein Fehler einbauen lässt: (Zeile, stark, Beschreibung, Umbau)."""

    def __init__(self) -> None:
        self.aus: list[tuple[int, int, bool, str, object]] = []

    def dazu(self, n, stark: bool, text: str, umbau) -> None:
        self.aus.append((n.lineno, getattr(n, "end_lineno", n.lineno), stark, text, umbau))

    def generic_visit(self, n):
        for feld, wert in ast.iter_fields(n):
            if isinstance(wert, list):
                for i, x in enumerate(wert):
                    if isinstance(x, ast.stmt):
                        self._anweisung(wert, i, x)
                    if isinstance(x, ast.AST):
                        if isinstance(x, ast.expr):
                            self._ausdruck(x, lambda neu, w=wert, i=i: _tausch(w, i, neu))
                        self.visit(x)
            elif isinstance(wert, ast.AST):
                if isinstance(wert, ast.expr):
                    self._ausdruck(wert, lambda neu, n=n, feld=feld: _setzen(n, feld, neu))
                self.visit(wert)

    def visit_Expr(self, n):
        if isinstance(n.value, ast.Constant) or _ist_meldung(n):
            return
        self.generic_visit(n)

    def visit_JoinedStr(self, n):
        return

    def visit_Assert(self, n):
        return

    def visit_Raise(self, n):
        return

    def _anweisung(self, liste, i, x) -> None:
        weg = lambda liste=liste, i=i: _tausch(liste, i, ast.copy_location(ast.Pass(), liste[i]))
        t = ast.unparse(x).split("\n")[0][:110]
        if isinstance(x, ast.Expr) and not isinstance(x.value, ast.Constant) and not _ist_meldung(x):
            self.dazu(x, True, f"weg: {t}", weg)
        elif isinstance(x, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            ziele = x.targets if isinstance(x, ast.Assign) else [x.target]
            if all(isinstance(z, (ast.Attribute, ast.Subscript)) for z in ziele) and "letzter_fehler" not in t:
                self.dazu(x, True, f"weg: {t}", weg)
            elif isinstance(x, ast.AugAssign):
                self.dazu(x, True, f"weg: {t}", weg)
        elif isinstance(x, (ast.Continue, ast.Break, ast.Delete)):
            self.dazu(x, True, f"weg: {t}", weg)
        elif isinstance(x, ast.Return) and x.value is not None and not (isinstance(x.value, ast.Constant) and x.value.value is None):
            if isinstance(x.value, ast.Constant) and isinstance(x.value.value, bool):
                pass        # True/False wird unten umgedreht
            else:
                self.dazu(x, True, f"None statt: {t}", lambda x=x: _setzen(x, "value", ast.copy_location(ast.Constant(None), x)))
        elif isinstance(x, ast.Return) and x.value is None:
            self.dazu(x, True, "weg: return", weg)
        elif isinstance(x, ast.Raise):
            self.dazu(x, True, f"weg: {t}", weg)
        if isinstance(x, (ast.If, ast.While)):
            self._bedingung(x, "test", x.test)

    def _bedingung(self, n, feld, x) -> None:
        if isinstance(x, (ast.Compare, ast.BoolOp)) or (isinstance(x, ast.UnaryOp) and isinstance(x.op, ast.Not)):
            return          # das macht _ausdruck
        self.dazu(x, True, f"umgedreht: {ast.unparse(x)[:100]}",
                  lambda: _setzen(n, feld, ast.copy_location(ast.UnaryOp(ast.Not(), getattr(n, feld)), x)))

    def _ausdruck(self, x, ersetzen) -> None:
        t = ast.unparse(x)[:100]
        if isinstance(x, ast.Compare) and len(x.ops) >= 1:
            for k, op in enumerate(x.ops):
                neu = _VERGLEICH.get(type(op))
                if neu:
                    def um(x=x, k=k, neu=neu):
                        alt = x.ops[k]
                        x.ops[k] = neu()
                        return lambda: x.ops.__setitem__(k, alt)
                    self.dazu(x, not isinstance(op, _GRENZE), f"{type(op).__name__}->{neu.__name__}: {t}", um)
                if isinstance(op, _GRENZE):
                    gegen = {ast.Lt: ast.GtE, ast.LtE: ast.Gt, ast.Gt: ast.LtE, ast.GtE: ast.Lt}[type(op)]

                    def dreh(x=x, k=k, gegen=gegen):
                        alt = x.ops[k]
                        x.ops[k] = gegen()
                        return lambda: x.ops.__setitem__(k, alt)
                    self.dazu(x, True, f"{type(op).__name__}->{gegen.__name__}: {t}", dreh)
        elif isinstance(x, ast.BoolOp):
            def anders(x=x):
                alt = x.op
                x.op = ast.Or() if isinstance(alt, ast.And) else ast.And()
                return lambda: setattr(x, "op", alt)
            self.dazu(x, True, f"and<->or: {t}", anders)
            for k, teil in enumerate(x.values):
                def ohne(x=x, k=k):
                    alt = x.values
                    x.values = [v for j, v in enumerate(alt) if j != k] if len(alt) > 2 else [*[v for j, v in enumerate(alt) if j != k]] * 2
                    return lambda: setattr(x, "values", alt)
                self.dazu(teil, True, f"ohne „{ast.unparse(teil)[:60]}“ in: {t}", ohne)
        elif isinstance(x, ast.UnaryOp) and isinstance(x.op, ast.Not):
            self.dazu(x, True, f"ohne not: {t}", lambda: ersetzen(x.operand))
        elif isinstance(x, ast.IfExp):
            self.dazu(x, True, f"immer erster Fall: {t}", lambda: ersetzen(x.body))
            self.dazu(x, True, f"immer zweiter Fall: {t}", lambda: ersetzen(x.orelse))
        elif isinstance(x, ast.Constant):
            if isinstance(x.value, bool):
                self.dazu(x, True, f"{x.value} umgedreht", lambda: ersetzen(ast.copy_location(ast.Constant(not x.value), x)))
            elif isinstance(x.value, (int, float)):
                self.dazu(x, False, f"{x.value} -> {x.value + 1}", lambda: ersetzen(ast.copy_location(ast.Constant(x.value + 1), x)))
        elif isinstance(x, ast.BinOp) and isinstance(x.op, (ast.Add, ast.Sub)) and not any(
                isinstance(y, (ast.JoinedStr, ast.List)) or (isinstance(y, ast.Constant) and isinstance(y.value, str)) for y in (x.left, x.right)):
            def vorz(x=x):
                alt = x.op
                x.op = ast.Sub() if isinstance(alt, ast.Add) else ast.Add()
                return lambda: setattr(x, "op", alt)
            self.dazu(x, True, f"+<->-: {t}", vorz)
        elif isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in ("min", "max"):
            def mm(x=x):
                alt = x.func.id
                x.func.id = "max" if alt == "min" else "min"
                return lambda: setattr(x.func, "id", alt)
            self.dazu(x, True, f"min<->max: {t}", mm)
        elif isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in ("any", "all"):
            def aa(x=x):
                alt = x.func.id
                x.func.id = "all" if alt == "any" else "any"
                return lambda: setattr(x.func, "id", alt)
            self.dazu(x, True, f"any<->all: {t}", aa)


def _tausch(liste, i, neu):
    alt = liste[i]
    liste[i] = neu
    return lambda: liste.__setitem__(i, alt)


def _setzen(n, feld, neu):
    alt = getattr(n, feld)
    setattr(n, feld, neu)
    return lambda: setattr(n, feld, alt)


def _stellen(datei: str):
    """(Funktion, Zeile, Ende, stark, Beschreibung, Umbau, Baum) für eine Datei."""
    pfad = ORDNER / datei
    baum = ast.parse(pfad.read_text(encoding="utf-8"), str(pfad))
    for n in baum.body:
        for q, f in ([(n.name, n)] if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else
                     [(f"{n.name}.{m.name}", m) for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
                     if isinstance(n, ast.ClassDef) else []):
            s = _Sammler()
            for i, x in enumerate(f.body):
                if i == 0 and isinstance(x, ast.Expr) and isinstance(x.value, ast.Constant):
                    continue
                s._anweisung(f.body, i, x)
                if isinstance(x, ast.expr):
                    continue
                s.visit(x) if not isinstance(x, (ast.Raise, ast.Assert)) else None
            for zeile, ende, stark, text, umbau in s.aus:
                yield q, zeile, ende, stark, text, umbau, baum, pfad


def _ohne_zeile(kennung: str) -> str:
    datei, _zeile, rest = kennung.split(":", 2)
    return f"{datei}:{rest}"


def _neuer_code(baum, pfad, funktion: str):
    code = compile(baum, str(pfad), "exec", dont_inherit=True)
    for c in _codes(code):
        if c.co_qualname == funktion:
            return c
    return None


# ---------------------------------------------------------------- 3. Laufen lassen

def pytest_collection_modifyitems(session, config, items):
    if SPUR:
        spur = json.load(open(SPUR, encoding="utf-8"))
        items[:] = [i for i in items if i.nodeid in spur]


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session):
    if not SPUR:
        return None
    from _pytest.runner import runtestprotocol

    spur = json.load(open(SPUR, encoding="utf-8"))
    items = {i.nodeid: i for i in session.items}
    dateien = os.environ["MUT_DATEIEN"].split(",")
    nur_stark = os.environ.get("MUT_STARK", "1") == "1"
    arbeiter = int(os.environ.get("MUT_ARBEITER", "2"))
    budget = float(os.environ.get("MUT_BUDGET", "12"))       # Sekunden Testzeit je Fehler
    schon = float(os.environ.get("MUT_SCHON", "0"))         # so viel davon lief schon im ersten Durchgang
    aus_datei = os.environ["MUT_AUS"]
    # MUT_NUR: nur diese (aus "ueberlebt" eines früheren Laufs); die Zeilennummern dürfen sich inzwischen verschoben haben
    nur = {_ohne_zeile(k) for k in json.load(open(os.environ["MUT_NUR"], encoding="utf-8"))} if os.environ.get("MUT_NUR") else None
    # MUT_TESTS: nur Tests aus Dateien, deren Name eines davon enthält (gründlich nachsehen mit MUT_BUDGET=9999)
    aus_dateien = [x for x in os.environ.get("MUT_TESTS", "").split(",") if x]
    nur_funktionen = [x for x in os.environ.get("MUT_FUNKTIONEN", "").split(",") if x]       # nur diese Funktionen (ohne Klassennamen)
    treffer: dict[str, dict[str, int]] = {}                 # Funktion -> Test -> so viele Fehler fand er dort schon
    merk = tempfile.mkdtemp(prefix="fehler_")
    abdeckung: dict[tuple[str, int], list[str]] = {}
    for nodeid, (dauer, zeilen) in spur.items():
        if nodeid in items and (not aus_dateien or any(x in nodeid.split("::")[0] for x in aus_dateien)):
            for d, zz in zeilen.items():
                if d in dateien:
                    for z in zz:
                        abdeckung.setdefault((d, z), []).append(nodeid)
    ergebnis = {"ueberlebt": [], "nie_ausgefuehrt": [], "gefangen": 0, "zeit": 0, "gesamt": 0}
    laufend: dict[int, tuple] = {}

    def einsammeln(warten: bool) -> None:
        while laufend:
            pid, status = os.waitpid(-1, 0 if warten else os.WNOHANG)
            if pid == 0:
                for p, (_info, frist) in list(laufend.items()):
                    if time.monotonic() > frist:
                        os.killpg(p, signal.SIGKILL)
                return
            info, _frist = laufend.pop(pid)
            wer = os.path.join(merk, str(pid))
            if os.path.exists(wer):
                f = treffer.setdefault(info.split(":")[2], {})
                n = pathlib.Path(wer).read_text(encoding="utf-8")
                f[n] = f.get(n, 0) + 1
                os.unlink(wer)
            if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0:
                ergebnis["ueberlebt"].append(info)
            elif os.WIFSIGNALED(status):
                ergebnis["zeit"] += 1
            else:
                ergebnis["gefangen"] += 1
            return

    def reihenfolge(datei: str, funktion: str, code) -> dict[str, int]:
        """Platz jedes Tests für diese Funktion: abwechselnd der schnellste und der, der dort am ehesten Seltenes ausführt."""
        punkte: dict[str, float] = {}
        for z in {z for c in _codes(code) for _a, _b, z in c.co_lines() if z}:
            wer = abdeckung.get((datei, z), ())
            for t in wer:
                punkte[t] = punkte.get(t, 0) + 1 / len(wer)
        selten, schnell = sorted(punkte, key=lambda t: -punkte[t]), sorted(punkte, key=lambda t: spur[t][0])
        platz: dict[str, int] = {}
        for paar in zip(selten, schnell):
            for t in paar:
                platz.setdefault(t, len(platz))
        return platz

    beginn = time.monotonic()
    plaetze: dict[str, dict[str, int]] = {}
    for datei in dateien:
        mod = sys.modules[f"{PAKET}.{datei[:-3]}" if datei != "__init__.py" else PAKET]
        funktionen = _funktionen(mod)
        for nr, (q, zeile, ende, stark, text, umbau, baum, pfad) in enumerate(_stellen(datei)):
            kennung = f"{datei}:{zeile}:{q}: {text}"
            if (nur_stark and not stark) or (nur is not None and _ohne_zeile(kennung) not in nur) or q not in funktionen or (nur_funktionen and q.split(".")[-1] not in nur_funktionen):
                continue
            ergebnis["gesamt"] += 1
            tests = next((abdeckung[(datei, z)] for z in range(zeile, ende + 1) if (datei, z) in abdeckung), [])
            if not tests:       # ein bloßes continue oder break meldet Python nicht als eigene Zeile: dann alle Tests dieser Funktion
                tests = sorted({t for c in _codes(funktionen[q].__code__) for _a, _b, z in c.co_lines() if z for t in abdeckung.get((datei, z), ())})
            if not tests:
                ergebnis["nie_ausgefuehrt"].append(kennung)
                continue
            zurueck = umbau()
            try:
                code = _neuer_code(baum, pfad, q)
            except Exception:       # noqa: BLE001 – ergibt keinen gültigen Code
                code = None
            finally:
                zurueck()
            if code is None or code.co_freevars != funktionen[q].__code__.co_freevars:
                continue
            wahl, summe = [], 0.0
            # Wer in dieser Funktion schon Fehler fand, kommt zuerst, danach abwechselnd der seltenste und der schnellste
            if f"{datei}:{q}" not in plaetze:
                plaetze[f"{datei}:{q}"] = reihenfolge(datei, q, funktionen[q].__code__)
            platz = plaetze[f"{datei}:{q}"]
            while len(laufend) >= arbeiter:
                einsammeln(False)
                time.sleep(0.01)
            hier = treffer.get(q, {})
            for t in sorted(tests, key=lambda t: (-hier.get(t, 0), platz.get(t, 10**6))):
                if summe and summe + spur[t][0] > budget:
                    break
                summe += spur[t][0]
                if summe > schon:
                    wahl.append(t)
            pid = os.fork()
            if pid == 0:
                os.setpgid(0, 0)
                nichts = os.open(os.devnull, os.O_WRONLY)
                os.dup2(nichts, 1)
                os.dup2(nichts, 2)
                try:
                    funktionen[q].__code__ = code
                    for t in wahl:
                        for r in runtestprotocol(items[t], log=False, nextitem=None):
                            if r.failed:
                                pathlib.Path(merk, str(os.getpid())).write_text(t, encoding="utf-8")
                                os._exit(1)
                    os._exit(0)
                except BaseException:       # noqa: BLE001
                    os._exit(1)
            laufend[pid] = (kennung, time.monotonic() + 5 * summe + 30)
            if ergebnis["gesamt"] % 50 == 0:
                ergebnis["dauer"] = round(time.monotonic() - beginn)
                json.dump(ergebnis, open(aus_datei, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    while laufend:
        einsammeln(False)
        time.sleep(0.01)
    ergebnis["dauer"] = round(time.monotonic() - beginn)
    json.dump(ergebnis, open(aus_datei, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n{ergebnis['gesamt']} Fehler eingebaut: {ergebnis['gefangen']} gefangen, {ergebnis['zeit']} endlos, "
          f"{len(ergebnis['ueberlebt'])} nicht bemerkt, {len(ergebnis['nie_ausgefuehrt'])} in Zeilen, die kein Test ausführt ({ergebnis['dauer']} s)")
    return True
