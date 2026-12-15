"""845: fehler_board() liest den vorausgerechneten Stand; zu alt -> live. Ohne TimescaleDB (add_job nachgebildet)."""

from __future__ import annotations

import pathlib

import pytest

import test_fehler_013_pg as t
from test_fehler_013_pg import S, anlegen, datenbank, psql, werte, zeilen  # noqa: F401
from test_fehler_013_pg import pytestmark  # noqa: F401  (0.1.36: Freigabe LZS_PG_LOKAL=1)

D = pathlib.Path(t.SKRIPT).parent
SKRIPT = (D / "845_fehler_board_vorausrechnen.sql").resolve()


@pytest.fixture(autouse=True)
def grund(datenbank):
    psql("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') "
         "THEN CREATE ROLE yaml LOGIN; END IF; END $$;")
    psql("CREATE SCHEMA timescaledb_information; "
         "CREATE TABLE public._jobs (proc_schema text, proc_name text); "
         "CREATE VIEW timescaledb_information.jobs AS SELECT * FROM public._jobs; "
         "CREATE FUNCTION public.add_job(p regproc, i interval) RETURNS int LANGUAGE sql AS "
         "$$ INSERT INTO public._jobs SELECT n.nspname, p.proname FROM pg_proc p "
         "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.oid = $1 RETURNING 1 $$;")
    for s in ("842_fehler_ausnahmen.sql", "844_fehler_board_schnell.sql"):
        psql("", datei=(D / s).resolve(), variablen={"schema": S})
    nr = anlegen("sensor.k#f1g")
    zeilen("messung", nr, [("now() - interval '60 minutes'", 2), ("now() - interval '30 minutes'", 0),
                           ("now() - interval '10 minutes'", 1)])
    r = psql("", datei=SKRIPT, variablen={"schema": S}, check=False)
    assert r.returncode == 0, r.stderr


def test_liest_stand_und_gleich_live() -> None:
    assert werte("SELECT ausfaelle_30d, laufend FROM fehler_board()") == [["2", "1"]]
    # Live-Rechnung unbrauchbar machen: der Stand wird trotzdem gelesen (keine Live-Rechnung je Aufruf)
    psql(f"ALTER FUNCTION {S}.fehler_board_live() RENAME TO fehler_board_live_weg")
    assert werte("SELECT ausfaelle_30d FROM fehler_board()") == [["2"]]


def test_zu_alter_stand_wird_live_gerechnet() -> None:
    psql(f"UPDATE {S}.fehler_board_stand SET berechnet = now() - interval '20 minutes', "
         "daten = jsonb_set(daten, '{ausfaelle_30d}', '99')")
    assert werte("SELECT ausfaelle_30d, berechnet > now() - interval '1 minute' FROM fehler_board()") == [["2", "t"]]


def test_job_angelegt_einmal_und_rechte() -> None:
    assert psql("", datei=SKRIPT, variablen={"schema": S}, check=False).returncode == 0
    assert werte("SELECT count(*) FROM public._jobs WHERE proc_name = 'fehler_board_rechnen'") == [["1"]]
    assert psql(f"SET ROLE yaml; SELECT * FROM {S}.fehler_board()", check=False).returncode == 0
    assert psql(f"SET ROLE yaml; SELECT * FROM {S}.fehler_board_live()", check=False).returncode != 0
