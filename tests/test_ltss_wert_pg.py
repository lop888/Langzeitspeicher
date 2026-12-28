"""800: _ltss_wert liest LTSS-Zustände genau wie die Integration (logik.wert_aufteilen).

Gegenprobe ist der Python-Code der Integration selbst: feste Grenzfälle und viele
Zufallszeichenketten, Ergebnis Zahl (bitgenau, auch -0.0), Text oder ungültig.
"""

from __future__ import annotations

from decimal import Decimal, getcontext
import math
import random
import re
import struct

import asyncpg
import pytest

from custom_components.lzs.const import BOOL_DOMAINS, DEFAULT_OPTIONS, OPT_INVALID_STATES
from custom_components.lzs.logik import wert_aufteilen

from test_db_pg import HOST, PORT, SQL, _psql
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

getcontext().prec = 1200
SCHEMA = "lzs_wert800"
UNGUELTIG = set(DEFAULT_OPTIONS[OPT_INVALID_STATES])


def _funktion() -> str:
    text = (SQL / "800_uebernahme_ltss.sql").read_text()
    m = re.search(r"CREATE OR REPLACE FUNCTION _ltss_wert\(.*?\n\$f\$;", text, re.S)
    assert m
    return m.group(0)


@pytest.fixture
async def con():
    _psql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; "
          f"SET search_path TO {SCHEMA}; {_funktion()}")
    c = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                              server_settings={"search_path": SCHEMA})
    yield c
    await c.close()


def _soll(entity: str, state: str | None):
    """Wie die Integration: (gueltig, zahl, text)."""
    if state is None or state in UNGUELTIG:
        return (False, None, None)
    zahl, text = wert_aufteilen(entity.split(".")[0], state, BOOL_DOMAINS)
    return (True, zahl, text)


def _bits(x):
    return None if x is None else struct.pack(">d", x)


async def _vergleich(con, faelle: list[tuple[str, str | None]]) -> None:
    rows = await con.fetch(
        """SELECT u.i, w.gueltig, w.wert_num, w.wert_text
           FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS u(e, s, i)
           CROSS JOIN LATERAL _ltss_wert(u.e, u.s) w ORDER BY u.i""",
        [f[0] for f in faelle], [f[1] for f in faelle])
    falsch = []
    for (entity, state), r in zip(faelle, rows, strict=True):
        g, z, t = _soll(entity, state)
        ist = (bool(r["gueltig"]), r["wert_num"], r["wert_text"])
        if g != ist[0] or (g and (_bits(z) != _bits(ist[1]) or t != ist[2])):
            falsch.append((entity, state, (g, z, t), ist))
    assert not falsch, falsch[:10]


FEST = [
    None, "", "unknown", "unavailable", "None", "none", "Unknown",
    "0", "-0", "+0", "0.0", "-0.0", "12", " 12 ", "\t7\n", "1.5", "-1.5", ".5", "5.", "-.5",
    "1e3", "1E3", "1e+3", "1e-3", "1.5e10", "123456789012345", "1234567890123456789",
    "0.000000000000000000001", "3.141592653589793238462643383279",
    "1_000", "1_000.5", "1__000", "_1", "1_", "1._5", "1e1_0", "0x10", "1,5", "1.2.3", "e5", "1e", ".",
    "nan", "NaN", "NAN", "-nan", "+nan", "inf", "-inf", "+inf", "Infinity", "-Infinity", "infinity",
    "1e308", "1.7976931348623157e308", "1.7976931348623158e308", "1.7976931348623159e308",
    "-1.7976931348623159e308", "1e309", "1e400", "-1e400", "1e999999999", "0e999999999",
    "5e-324", "4.9e-324", "3e-324", "2.5e-324", "2.4703282292062328e-324", "2.4703282292062327e-324",
    "2e-324", "1e-400", "-1e-400", "1e-999999999", "2.2250738585072014e-308", "2.225073858507201e-308",
    "0." + "0" * 250 + "1", "9" * 255, "9" * 200 + "e100", "1" + "0" * 254 + "e60",
    "on", "off", "On", "an", "Sonnig", "12 W", "😀",
]
# genaue Rundungsgrenzen von double (Python rundet hier halb auf gerade)
_GROSS = 2 ** 1024 - 2 ** 970
_KLEIN = Decimal(1) / Decimal(2) ** 1075
FEST += [str(_GROSS), str(_GROSS - 1), str(_GROSS + 1),
         format(_KLEIN, "f"), format(_KLEIN * (1 + Decimal("1e-30")), "f"),
         format(_KLEIN * (1 - Decimal("1e-30")), "f"), "-" + format(_KLEIN, "f")]


async def test_feste_grenzfaelle(con) -> None:
    faelle = [(e, s) for s in FEST for e in ("sensor.x", "binary_sensor.y", "switch.z")]
    await _vergleich(con, faelle)


async def test_zufall_wie_python(con) -> None:
    zufall = random.Random(800)
    zeichen = "0123456789" * 4 + "_._.eE+-  \t" + "naifINFxy"
    faelle = []
    for _ in range(20000):
        n = zufall.randint(1, 14)
        s = "".join(zufall.choice(zeichen) for _ in range(n))
        faelle.append(("sensor.x", s))
    for _ in range(3000):   # echte Zahlen in vielen Schreibweisen
        x = zufall.uniform(-1e6, 1e6)
        s = zufall.choice([repr(x), f"{x:.17g}", f"{x:e}", f" {x} ", f"{x:.3f}",
                           f"{zufall.choice('-+ ')}{zufall.random():.{zufall.randint(1, 20)}f}"
                           f"e{zufall.randint(-340, 340)}"])
        faelle.append(("sensor.x", s.strip() if s.startswith(" ") and zufall.random() < .5 else s))
    await _vergleich(con, faelle)


def test_python_selbst_wie_erwartet() -> None:
    """Sicherung der Annahmen, auf denen die SQL-Fassung beruht."""
    assert _soll("sensor.x", "1e400") == (True, None, "1e400")
    assert _soll("sensor.x", "1e-400") == (True, 0.0, None)
    assert _soll("sensor.x", "1_000") == (True, None, "1_000")          # ab 0.1.63 Text
    assert _soll("sensor.x", "nan") == (True, None, "nan")
    assert math.copysign(1, _soll("sensor.x", "-0")[1]) == -1
