"""Export: der Lese-Aufruf db.werte() gegen ein echtes PostgreSQL.

Läuft nur mit LZS_PG_HOST (Wegwerf-Instanz, siehe pg_schranke.py). Ohne TimescaleDB lässt sich das
echte werte() (SQL 014–018) nicht einspielen; hier steht eine Platzhalter-Funktion mit genau der
Signatur und Rückgabe aus 018_markierungen.sql. Geprüft wird damit, was die Integration betrifft:
  - der Aufruf ist eindeutig, auch wenn die alte Fassung mit vier Argumenten noch daneben liegt
  - die Typen kommen an, wie ausgeben.py sie erwartet (Zeit mit Zeitzone, Zahl oder None, Status)
  - der Writer braucht nur das Ausführungsrecht (wie 014 es vergibt), keinen Tabellenzugriff
Die Rechenregeln von werte() selbst prüfen die SQL-Selbsttests auf dem db-server (998, 994, 993).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import re
import subprocess

import asyncpg
import pytest

from custom_components.lzs.db import Datenbank, Verbindungsdaten

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = Path(__file__).resolve().parent.parent / "sql"
SCHEMA = "lzs_t_exp"
WRITER = f"{SCHEMA}_writer"

pytestmark = [
    pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]

# Kopf der echten Funktion in 018 – der Platzhalter unten muss genau so aussehen
KOPF = ("werte(p_entity text, p_von timestamptz, p_bis timestamptz, p_stufe text DEFAULT NULL, "
        "p_max_punkte int DEFAULT NULL) RETURNS TABLE (zeit timestamptz, wert double precision, text_wert text, "
        "status text)")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


def _psql(sql: str) -> None:
    subprocess.run(["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q", "-X",
                    "-v", "ON_ERROR_STOP=1"], input=sql, text=True, check=True, capture_output=True)


@pytest.fixture
def schema():
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{WRITER}')
        THEN CREATE ROLE {WRITER} LOGIN; END IF; END $$;
        CREATE SCHEMA {SCHEMA};
        SET search_path TO {SCHEMA}, public;
        CREATE TABLE probe (entity text, stufe text, zeit timestamptz, wert double precision, text_wert text,
                            status text);
        -- alte Fassung (bis 013) mit vier Argumenten: liegt auf manchen Servern noch daneben
        CREATE FUNCTION werte(p_entity text, p_von timestamptz, p_bis timestamptz, p_stufe text DEFAULT NULL)
        RETURNS TABLE (zeit timestamptz, wert double precision, text_wert text) LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = {SCHEMA}, public
        AS $f$ SELECT NULL::timestamptz, -1::double precision, 'alte Fassung'::text $f$;
        CREATE FUNCTION {KOPF}
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = {SCHEMA}, public
        AS $f$ SELECT p.zeit, p.wert, p.text_wert, p.status FROM probe p
               WHERE p.entity = p_entity AND p.stufe = p_stufe AND p.zeit >= p_von AND p.zeit < p_bis
               ORDER BY p.zeit $f$;
        REVOKE ALL ON FUNCTION werte(text, timestamptz, timestamptz, text) FROM PUBLIC;
        REVOKE ALL ON FUNCTION werte(text, timestamptz, timestamptz, text, int) FROM PUBLIC;
        GRANT USAGE ON SCHEMA {SCHEMA} TO {WRITER};
        GRANT EXECUTE ON FUNCTION werte(text, timestamptz, timestamptz, text, int) TO {WRITER};
    """)
    yield
    _psql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; DROP ROLE IF EXISTS {WRITER};")


def test_platzhalter_hat_die_signatur_aus_018() -> None:
    """Der Kopf oben ist der der echten Funktion (Leerraum egal) – sonst prüfte dieser Test das Falsche."""
    text = (SQL / "018_markierungen.sql").read_text(encoding="utf-8")
    m = re.search(r"CREATE OR REPLACE FUNCTION (werte\(.*?\)\s*RETURNS TABLE \(.*?\))", text, re.S)
    assert m, "werte() in 018 nicht gefunden"
    assert re.sub(r"\s+", " ", m.group(1)) == KOPF
    # und 014 gibt dem Writer das Ausführungsrecht auf genau diese Fassung
    assert "GRANT EXECUTE ON FUNCTION werte(text, timestamptz, timestamptz, text, int) TO %I', w" in (
        SQL / "014_werte_luecken.sql").read_text(encoding="utf-8")


async def test_werte_aufruf_typen_und_rechte(schema) -> None:
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    h = timedelta(hours=1)
    _psql(f"""
        INSERT INTO {SCHEMA}.probe VALUES
          ('sensor.a', '60',  '{t0.isoformat()}', 1.5, NULL, 'wert'),
          ('sensor.a', '60',  '{(t0 + h).isoformat()}', NULL, NULL, 'ausfall'),
          ('sensor.a', '60',  '{(t0 + 2 * h).isoformat()}', 1.5, NULL, 'unveraendert'),
          ('sensor.a', '60',  '{(t0 + 3 * h).isoformat()}', NULL, 'abc', 'wert'),
          ('sensor.a', 'roh', '{(t0 + timedelta(minutes=7, microseconds=123456)).isoformat()}', 2.25, NULL, 'wert'),
          ('sensor.a', 'tag', '{(t0 - h).isoformat()}', 9.0, NULL, 'wert'),
          ('sensor.b', '60',  '{t0.isoformat()}', 7.0, NULL, 'wert');
    """)
    db = Datenbank(Verbindungsdaten(host=HOST, port=PORT, database="postgres", user=WRITER, password="",
                                    schema=SCHEMA, ssl="aus"), quelle="test_export")
    await db.verbinden()
    try:
        assert not db.mit_werte, "ohne geprüfte Schema-Version kein Export"
        db.version = 13
        assert not db.mit_werte
        db.version = 14
        assert db.mit_werte
        zeilen = await db.werte("sensor.a", t0, t0 + 4 * h, "60")
        assert zeilen == [(t0, 1.5, None, "wert"), (t0 + h, None, None, "ausfall"),
                          (t0 + 2 * h, 1.5, None, "unveraendert"), (t0 + 3 * h, None, "abc", "wert")]
        assert all(z[0].tzinfo is not None for z in zeilen)
        assert isinstance(zeilen[0][1], float)
        # Bereich: von einschließlich, bis ausschließlich; andere Entität und andere Stufe bleiben draußen
        assert [z[0] for z in await db.werte("sensor.a", t0 + h, t0 + 2 * h, "60")] == [t0 + h]
        assert await db.werte("sensor.a", t0, t0 + h, "roh") == [
            (t0 + timedelta(minutes=7, microseconds=123456), 2.25, None, "wert")]
        assert await db.werte("sensor.a", t0 - 2 * h, t0, "tag") == [(t0 - h, 9.0, None, "wert")]
        assert await db.werte("sensor.gibt_es_nicht", t0, t0 + h, "60") == []
        # Zeit in einer anderen Zeitzone als Parameter: derselbe Augenblick
        berlin = t0.astimezone(__import__("zoneinfo").ZoneInfo("Europe/Berlin"))
        assert len(await db.werte("sensor.a", berlin, berlin + 4 * h, "60")) == 4
        # der Writer kommt nur über die Funktion an die Daten
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await db.pool.fetch("SELECT * FROM probe")
        # Gegenprobe: Mit nur vier Argumenten wäre der Aufruf nicht eindeutig, solange die alte Fassung
        # daneben liegt – darum nennt db.werte() alle fünf.
        with pytest.raises(asyncpg.exceptions.AmbiguousFunctionError):
            await db.pool.fetch("SELECT * FROM werte('sensor.a'::text, $1::timestamptz, $2::timestamptz, '60'::text)",
                                t0, t0 + h)
    finally:
        await db.schliessen()
