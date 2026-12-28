"""Gegen die echte Datenbank (0.1.65): db.nach_dem_lebenszeichen – bis wann zeichnete ein abgebrochener Lauf nachweislich auf?"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random
import uuid

import asyncpg
import pytest

from custom_components.lzs.db import Datenbank, Verbindungsdaten

import e2e_hilfe as h

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
DBN, SCH = "lzs_test_letzte", "lzs_letzte"
SEK = timedelta(seconds=1)


@pytest.fixture(scope="module")
def schema():
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)


@pytest.fixture
async def db(schema):
    d = Datenbank(Verbindungsdaten(h.HOST, h.PORT, DBN, f"{SCH}_writer", h.WPW, SCH, "aus"), "test")
    await d.verbinden()
    yield d
    await d.schliessen()


async def _fuellen(zeichen: list[tuple[float, float]], lieferungen: list[tuple[float, float]]) -> datetime:
    """Zeiten in Sekunden vor jetzt (negativ: Zukunft). Rückgabe: jetzt."""
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        await con.execute(f'SET search_path = "{SCH}", public')
        await con.execute("DELETE FROM lieferung")
        jetzt = await con.fetchval("SELECT now()")
        await con.executemany(
            "INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) VALUES ($1, $2, $3, $4, 0, $4, 0, 'test')",
            [(uuid.uuid4(), jetzt - a * SEK, jetzt - b * SEK, n) for n, paare in ((0, zeichen), (7, lieferungen)) for a, b in paare])
        return jetzt
    finally:
        await con.close()


@pytest.mark.parametrize(("fall", "zeichen", "lieferungen", "soll"), [
    ("leere Datenbank", [], [], None),
    ("alte Fassung ohne Lebenszeichen", [], [(900, 895), (890, 885)], None),
    ("ordentlich beendet: das Lebenszeichen ist das Letzte", [(960, 900), (900, 850)], [(870, 865), (860, 851)], None),
    ("Absturz: Werte nach dem letzten Lebenszeichen", [(960, 900)], [(910, 905), (899, 895), (893, 889), (860, 856)], (899, 856)),
    ("genau bis zum Lebenszeichen", [(960, 900)], [(905, 900)], None),
    ("Lieferung reicht darüber hinaus", [(960, 900)], [(905, 899)], (900, 899)),
    ("ein einziger Wert", [(960, 900)], [(870, 870)], (870, 870)),
    ("ein alter Wert in der letzten Lieferung", [(960, 900)], [(1500, 880)], (900, 880)),
    ("nur Älteres, lange davor", [(960, 900)], [(9000, 880)], None),
    ("dazwischen stand HA still", [(9000, 8000)], [(4000, 3995), (3990, 3985), (3980, 3975)], (4000, 3975)),
    ("dazwischen Stillstand, danach länger ohne Lebenszeichen: nur die letzten anderthalb Minuten", [(9000, 8000)],
     [(x, x - 5) for x in range(4000, 3700, -5)], (3790, 3700)),
    ("kein Lebenszeichen, weil etwas in der Quarantäne liegt: ebenso", [(9000, 4000)], [(x, x - 5) for x in range(4000, 3700, -5)], (3790, 3700)),
    ("Werte in der Zukunft zählen nicht", [(960, 900)], [(890, 885), (100, -500)], (890, 885)),
    ("Lebenszeichen in der Zukunft zählen nicht", [(960, 900), (-100, -160)], [(890, 885)], (890, 885)),
    ("die Uhr ging falsch: danach nichts nach dem jüngsten Zeichen", [(960, 900), (500, 400)], [(890, 885)], None),
])
async def test_faelle(db, fall, zeichen, lieferungen, soll) -> None:
    jetzt = await _fuellen(zeichen, lieferungen)
    ist = await db.nach_dem_lebenszeichen()
    assert (None if ist is None else tuple(round((jetzt - x) / SEK) for x in ist)) == soll, fall


async def test_zufall_gegen_eine_einfache_rechnung(db) -> None:
    z = random.Random(1)
    for _ in range(150):
        zeichen = [(a, a - z.randrange(0, 200)) for a in (z.randrange(-300, 6000) for _ in range(z.randrange(0, 4)))]
        lief = [(a, a - z.choice([0, 3, 5, 60, 2000])) for a in (z.randrange(-100, 9000) for _ in range(z.randrange(0, 12)))]
        jetzt = await _fuellen(zeichen, lief)
        erg = None
        zb = min((b for _a, b in zeichen if b >= 0), default=None)
        if zb is not None:
            d = [(a, b) for a, b in lief if zb > b >= 0 and a <= zb + 3600]
            if d:
                n = min(b for _a, b in d)
                erg = (min(zb, n + 90, max(a for a, b in d if b < n + 90)), n)
        ist = await db.nach_dem_lebenszeichen()
        assert (None if ist is None else tuple(round((jetzt - x) / SEK) for x in ist)) == erg, (zeichen, lief)


async def test_schnell_bei_dreissig_tagen_protokoll(db) -> None:
    """Es läuft bei jedem Start: Das Protokoll hat dann rund eine halbe Million Zeilen."""
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        await con.execute(f'SET search_path = "{SCH}", public')
        await con.execute("DELETE FROM lieferung")
        await con.execute("INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle, empfangen) "
                          "SELECT gen_random_uuid(), t - INTERVAL '5 s', t, 95, 0, 95, 0, 'test', t FROM generate_series(now() - INTERVAL '30 days', now() - INTERVAL '1 hour', INTERVAL '5 s') t")
        await con.execute("INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle, empfangen) "
                          "SELECT gen_random_uuid(), t - INTERVAL '1 min', t, 0, 0, 0, 0, 'test', t FROM generate_series(now() - INTERVAL '30 days', now() - INTERVAL '61 min', INTERVAL '1 min') t")
        await con.execute("ANALYZE lieferung")
    finally:
        await con.close()
    beginn = datetime.now(UTC)
    ist = await db.nach_dem_lebenszeichen()
    dauer = (datetime.now(UTC) - beginn).total_seconds()
    assert ist is not None and 50 <= (ist[1] - ist[0]).total_seconds() <= 90
    assert dauer < 0.5, f"{dauer:.2f} s"
