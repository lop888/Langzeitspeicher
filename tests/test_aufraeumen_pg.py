"""Prüffunktion von lzs_aufraeumen (_lzs_pruefen_und_grenze) auf einfachem PostgreSQL.

Ohne TimescaleDB: messung und stufe_15 sind einfache Tabellen, time_bucket ist mit
date_bin nachgebildet (gleicher Ursprung wie TimescaleDB, 2000-01-03). Den echten
Lauf mit TimescaleDB machen 990_selbsttest.sql (16, 17) und 991_pruefung_runde5.sql.
"""

from __future__ import annotations

from datetime import UTC, datetime
import re

import asyncpg
import pytest

from test_db_pg import HOST, PORT, SQL, _psql
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

SCHEMA = "lzs_auf"
TAG = datetime(2026, 11, 10, tzinfo=UTC)


def _funktion(skript: str) -> str:
    text = (SQL / skript).read_text()
    m = re.search(r"CREATE OR REPLACE FUNCTION _lzs_pruefen_und_grenze\(.*?\n\$\$;", text, re.S)
    assert m, f"Funktion nicht in {skript}"
    return m.group(0)


def _anlegen(skript: str) -> None:
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        CREATE SCHEMA {SCHEMA};
        SET search_path TO {SCHEMA}, public;
        CREATE TABLE entitaet (id int PRIMARY KEY, entity_id text);
        INSERT INTO entitaet VALUES (1, 'sensor.a'), (2, 'sensor.b');
        CREATE TABLE messung (zeit timestamptz, entitaet_id int, wert_num float8, wert_text text);
        CREATE TABLE stufe_15 (zeit timestamptz, entitaet_id int, anzahl bigint, letzter_text text);
        CREATE TABLE stufe_60 (zeit timestamptz, entitaet_id int, anzahl bigint, letzter_text text);
        CREATE FUNCTION time_bucket(i interval, ts timestamptz) RETURNS timestamptz
            LANGUAGE sql IMMUTABLE AS $f$ SELECT date_bin(i, ts, '2000-01-03 00:00+00') $f$;
        {_funktion(skript)}
    """)


async def _pruefen(messung: list[tuple], stufe: list[tuple], stufe_60: list[tuple] | None = None) -> str | None:
    """messung: (zeit, e, wert[, text]); stufe: (zeit, e, anzahl[, letzter_text]).

    Mit stufe_60 wird stufe_15 -> stufe_60 geprüft, sonst messung -> stufe_15.
    """
    con = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres")
    try:
        await con.executemany(f"INSERT INTO {SCHEMA}.messung VALUES ($1, $2, $3, $4)",
                              [(*m, None)[:4] for m in messung])
        await con.executemany(f"INSERT INTO {SCHEMA}.stufe_15 VALUES ($1, $2, $3, $4)",
                              [(*s, None)[:4] for s in stufe])
        if stufe_60 is not None:
            await con.executemany(f"INSERT INTO {SCHEMA}.stufe_60 VALUES ($1, $2, $3, $4)",
                                  [(*s, None)[:4] for s in stufe_60])
        quelle, ziel, raster = (("stufe_15", "stufe_60", "1 hour") if stufe_60 is not None
                                else ("messung", "stufe_15", "15 minutes"))
        try:
            await con.fetchval(
                f"SELECT {SCHEMA}._lzs_pruefen_und_grenze('{quelle}', '{ziel}', '{raster}', $1)",
                datetime(2026, 11, 11, tzinfo=UTC))
        except asyncpg.RaiseError as err:
            return str(err)
        return None
    finally:
        await con.close()


def _t(stunde: int, minute: int = 0) -> datetime:
    return TAG.replace(hour=stunde, minute=minute)


@pytest.fixture
def skript():
    return "008_text_und_grenzen.sql"


async def test_vollstaendig_kein_fehler(skript) -> None:
    _anlegen(skript)
    assert await _pruefen([(_t(12), 1, 1.0), (_t(12, 5), 1, 2.0)], [(_t(12), 1, 2)]) is None


async def test_rueckstand_nachrechnen_empfohlen(skript) -> None:
    """Rohdaten vollständig, Stufe hinkt hinterher (Prüfung 16): Nachrechnen ist sicher."""
    _anlegen(skript)
    meldung = await _pruefen([(_t(12), 1, 1.0), (_t(12, 5), 1, 2.0)], [])
    assert "unvollständig verdichtet" in meldung and "CALL refresh_continuous_aggregate" in meldung
    assert "NICHT nachrechnen" not in meldung


async def test_alte_nachlieferung_nicht_nachrechnen(skript) -> None:
    """Befund 1 (Serverlauf 991): Rohdaten des Tages gelöscht, ein Wert von A nachgeliefert.
    Die Stufe hat A mit 2 und B mit 2 – Nachrechnen würde B löschen.
    """
    _anlegen(skript)
    meldung = await _pruefen([(_t(12, 10), 1, 3.0)], [(_t(12), 1, 2), (_t(13), 2, 2)])
    assert "NICHT nachrechnen" in meldung and "abweichende Raster" in meldung
    assert "CALL refresh_continuous_aggregate" not in meldung
    # Die vorgeschlagene Abfrage muss so ausführbar sein (Serverlauf zeigte "lzs_probeI.messung")
    abfrage = meldung.split("als postgres: ", 1)[1]
    assert f"FROM {SCHEMA}.messung WHERE" in abfrage
    con = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres")
    try:
        assert len(await con.fetch(abfrage.rstrip(";"))) == 1
    finally:
        await con.close()


async def test_stufe_hat_mehr_als_quelle_nicht_nachrechnen(skript) -> None:
    """Gleiches Raster, Stufe zählt mehr Werte als die Rohdaten: Quelle unvollständig."""
    _anlegen(skript)
    meldung = await _pruefen([(_t(12), 1, 1.0)], [(_t(12), 1, 2)])
    assert "NICHT nachrechnen" in meldung


async def test_gemischt_einmal_gefahr_reicht(skript) -> None:
    """Ein sicheres und ein gefährliches Raster am selben Tag: insgesamt nicht nachrechnen."""
    _anlegen(skript)
    meldung = await _pruefen([(_t(10), 1, 1.0)], [(_t(13), 2, 2)])
    assert "NICHT nachrechnen" in meldung


# ------------------------------------------- Befund 4: Textwerte (ab 008)

async def test_text_gleich_kein_fehler(skript) -> None:
    _anlegen(skript)
    assert await _pruefen([(_t(12), 1, 1.0), (_t(12, 5), 1, None, "an")],
                          [(_t(12), 1, 1, "an")]) is None


async def test_nachtraeglicher_text_wird_erkannt(skript) -> None:
    """Textzeile kam nach der Verdichtung ins Raster: Anzahl gleich, Text veraltet.
    Rohdaten vollständig -> Nachrechnen ist sicher."""
    _anlegen(skript)
    meldung = await _pruefen([(_t(12), 1, 1.0), (_t(12, 5), 1, None, "an")],
                             [(_t(12), 1, 1, None)])
    assert meldung and "letzter Text weicht ab" in meldung
    assert "CALL refresh_continuous_aggregate" in meldung and "NICHT nachrechnen" not in meldung


async def test_text_nur_in_stufe_nicht_nachrechnen(skript) -> None:
    """Stufe kennt einen Text, die Rohdaten nicht: Quelle unvollständig."""
    _anlegen(skript)
    meldung = await _pruefen([(_t(12), 1, 1.0)], [(_t(12), 1, 1, "an")])
    assert meldung and "NICHT nachrechnen" in meldung


async def test_letzter_text_nach_zeit(skript) -> None:
    """Zwei Texte im Raster: verglichen wird der zeitlich letzte (wie last() in der Stufe)."""
    _anlegen(skript)
    roh = [(_t(12, 1), 1, None, "aus"), (_t(12, 9), 1, None, "an"), (_t(12, 4), 1, None, "aus")]
    assert await _pruefen(roh, [(_t(12), 1, 0, "an")]) is None


async def test_stufe_15_zu_stufe_60_mit_text(skript) -> None:
    _anlegen(skript)
    s15 = [(_t(12), 1, 1, "a"), (_t(12, 15), 1, 1, "b")]
    assert await _pruefen([], s15, [(_t(12), 1, 2, "b")]) is None
    _anlegen(skript)
    meldung = await _pruefen([], s15, [(_t(12), 1, 2, "a")])
    assert meldung and "letzter Text weicht ab" in meldung and "Nachrechnen ist sicher" in meldung
