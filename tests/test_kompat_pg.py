"""Audit Runde 5, Befund 7: ltss_kompat ohne Überlappung an den Grenzen 10/30 Tage.

Einfaches PostgreSQL, die Stufen sind Tabellen. Die View kommt aus 008.
"""

from __future__ import annotations

import re

import asyncpg

from test_db_pg import HOST, PORT, SQL, _psql
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

SCHEMA = "lzs_kompat"


def _view(skript: str) -> str:
    text = (SQL / skript).read_text()
    return re.search(r"(?:CREATE OR REPLACE|CREATE) VIEW ltss_kompat AS.*?;\n", text, re.S).group(0)


def _anlegen(skript: str = "008_text_und_grenzen.sql", vorher: str | None = None) -> None:
    view = _view(skript)
    if vorher:
        view = vorher + "\n" + view
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        CREATE SCHEMA {SCHEMA};
        SET search_path TO {SCHEMA}, public;
        CREATE TABLE entitaet (id int PRIMARY KEY, entity_id text, art text);
        INSERT INTO entitaet VALUES (1, 'sensor.a', 'mittel');
        CREATE TABLE messung (zeit timestamptz, entitaet_id int, wert_num float8, wert_text text,
                              attribut_id int);
        CREATE TABLE attribut_satz (id int PRIMARY KEY, attribute jsonb);
        INSERT INTO attribut_satz VALUES (1, '{{"unit_of_measurement": "W"}}');
        CREATE TABLE stufe_15 (zeit timestamptz, entitaet_id int, summe float8, anzahl bigint,
                               letzter float8, letzter_text text);
        CREATE TABLE stufe_60 (LIKE stufe_15);
        CREATE TABLE archiv_stunde (LIKE stufe_15);
        CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT now() - INTERVAL '5 years' $f$;
        {view}
    """)


async def _raster_doppelt(grenze_tage: int) -> list:
    """Werte rund um eine Grenze in beide Nachbarstufen schreiben, dann zählen, welche
    Zeitspannen die View doppelt abdeckt."""
    con = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres")
    try:
        g = await con.fetchval(f"SELECT now() - INTERVAL '{grenze_tage} days'")
        if grenze_tage == 10:
            # Rohwerte jede Minute, 15-min-Raster, 2 h um die Grenze
            await con.execute(f"""
                INSERT INTO {SCHEMA}.messung SELECT z, 1, 1, NULL, NULL
                FROM generate_series(date_trunc('hour', $1::timestamptz) - INTERVAL '1 hour',
                                     $1::timestamptz + INTERVAL '1 hour', INTERVAL '1 minute') z""", g)
            await con.execute(f"""
                INSERT INTO {SCHEMA}.stufe_15 SELECT z, 1, 30, 15, 2, NULL
                FROM generate_series(date_trunc('hour', $1::timestamptz) - INTERVAL '1 hour',
                                     $1::timestamptz + INTERVAL '1 hour', INTERVAL '15 minutes') z""", g)
            grob, fein, breite = "2", "1", "15 minutes"   # stufe_15 gegen Rohwerte
        else:
            await con.execute(f"""
                INSERT INTO {SCHEMA}.stufe_15 SELECT z, 1, 30, 15, 2, NULL
                FROM generate_series(date_trunc('hour', $1::timestamptz) - INTERVAL '2 hours',
                                     $1::timestamptz + INTERVAL '2 hours', INTERVAL '1 minute') z""", g)
            # Minutenabstand statt 15 min: macht den Test unabhängig von der Uhrzeit (die
            # alte Grenze now() - 30 Tage liegt irgendwo in der Stunde)
            await con.execute(f"""
                INSERT INTO {SCHEMA}.stufe_60 SELECT z, 1, 180, 60, 3, NULL
                FROM generate_series(date_trunc('hour', $1::timestamptz) - INTERVAL '2 hours',
                                     $1::timestamptz + INTERVAL '2 hours', INTERVAL '1 hour') z""", g)
            grob, fein, breite = "3", "2", "1 hour"       # stufe_60 gegen stufe_15
        # Werte: Rohdaten 1, stufe_15 2, stufe_60 3. Ein Punkt der gröberen Stufe deckt
        # [zeit, zeit + Raster) ab; liegt darin ein Punkt der feineren Stufe, ist das doppelt.
        return await con.fetch(f"""
            WITH v AS (SELECT time, state FROM {SCHEMA}.ltss_kompat)
            SELECT g.time AS grob, f.time AS fein
            FROM v g JOIN v f
              ON g.state = '{grob}' AND f.state = '{fein}'
             AND f.time >= g.time AND f.time < g.time + INTERVAL '{breite}'""")
    finally:
        await con.close()


async def test_grenze_10_tage_ohne_ueberlappung() -> None:
    _anlegen()
    assert await _raster_doppelt(10) == []


async def test_grenze_30_tage_ohne_ueberlappung() -> None:
    _anlegen()
    assert await _raster_doppelt(30) == []


async def test_attribute_der_rohzeile() -> None:
    _anlegen()
    con = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres")
    try:
        await con.execute(f"INSERT INTO {SCHEMA}.messung VALUES (now(), 1, 5, NULL, 1)")
        r = await con.fetchrow(f"SELECT state, attributes FROM {SCHEMA}.ltss_kompat WHERE state = '5'")
        assert r["attributes"] == '{"unit_of_measurement": "W"}'
    finally:
        await con.close()


VIEW_SERVER = """CREATE VIEW ltss_kompat AS
SELECT m.zeit AS time, e.entity_id, coalesce(m.wert_num::text, m.wert_text) AS state,
       a.attribute AS attributes
FROM messung m JOIN entitaet e ON e.id = m.entitaet_id
LEFT JOIN attribut_satz a ON a.id = m.attribut_id;"""


def test_008_ueber_server_view_mit_attributes() -> None:
    """Stand lzs_test (vier Spalten): 008 muss sie ersetzen können (Serverlauf 25.11.)."""
    _anlegen(vorher=VIEW_SERVER)


def test_008_ueber_view_aus_003() -> None:
    """Frisches Schema (drei Spalten aus 003): 008 fügt attributes am Ende an."""
    _anlegen(vorher=_view("003_abfrage.sql").replace("CREATE VIEW", "CREATE VIEW", 1))
