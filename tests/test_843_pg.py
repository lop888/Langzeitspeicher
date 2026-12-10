"""843: Ausnahmen aus HA spiegeln (setze_fehler_ausnahmen / fehler_ausnahmen_lesen)."""

from __future__ import annotations

import pathlib

import pytest

import test_fehler_013_pg as t
from test_fehler_013_pg import S, datenbank, psql, werte  # noqa: F401

D = pathlib.Path(t.SKRIPT).parent


@pytest.fixture(autouse=True)
def eingespielt(datenbank):
    for name in ("842_fehler_ausnahmen.sql", "843_fehler_ausnahmen_ha.sql"):
        psql("", datei=(D / name).resolve(), variablen={"schema": S})
    # Beispiel-Muster wie eine bestehende Installation (842 selbst bringt keine Vorgaben mit)
    psql(f"INSERT INTO {S}.fehler_ausnahme (muster, notiz) VALUES "
         "('sensor.gw3000a_*', 'Wetterstation'), "
         "('sensor.therme_*', 'Therme (Optolink): Lücken durch Abfrageintervall, kein Geräteausfall') "
         "ON CONFLICT DO NOTHING")


def test_lesen_und_setzen_spiegelt_genau() -> None:
    assert werte("SELECT fehler_ausnahmen_lesen()") == [["{sensor.gw3000a_*,sensor.therme_*}"]]
    assert werte("SELECT setze_fehler_ausnahmen(ARRAY['sensor.therme_*', 'sensor.neu_*', 'sensor.neu_*'])") == [["2"]]
    assert werte("SELECT muster, notiz FROM fehler_ausnahme ORDER BY 1") == [
        ["sensor.neu_*", "aus Home Assistant"],
        ["sensor.therme_*", "Therme (Optolink): Lücken durch Abfrageintervall, kein Geräteausfall"]]
    assert werte("SELECT setze_fehler_ausnahmen('{}')") == [["0"]]


def test_ungueltig_aendert_nichts() -> None:
    r = psql(f"SELECT {S}.setze_fehler_ausnahmen(ARRAY['sensor.ok_*', 'Kaputt Muster'])", check=False)
    assert r.returncode != 0 and "Ungültiges Muster" in r.stderr
    assert werte("SELECT count(*) FROM fehler_ausnahme") == [["2"]]


def test_writer_darf_fremd_nicht() -> None:
    assert psql(f"SET ROLE {S}_writer; SELECT {S}.setze_fehler_ausnahmen(ARRAY['sensor.x_*'])",
                check=False).returncode == 0
    assert psql(f"SET ROLE {S}_writer; SELECT {S}.fehler_ausnahmen_lesen()", check=False).returncode == 0
    r = psql(f"SET ROLE fremd; SELECT {S}.setze_fehler_ausnahmen(ARRAY['sensor.x_*'])", check=False)
    assert r.returncode != 0 and "permission denied" in r.stderr


def test_ohne_842_abbruch() -> None:
    psql(f"DROP TABLE {S}.fehler_ausnahme CASCADE")
    r = psql("", datei=(D / "843_fehler_ausnahmen_ha.sql").resolve(), variablen={"schema": S}, check=False)
    assert r.returncode != 0 and "842 ist in" in r.stderr
