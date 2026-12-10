"""842_fehler_ausnahmen.sql: Ausnahmen blenden Lücken-Sensoren aus Liste und Board aus."""

from __future__ import annotations

import json
import pathlib

import pytest

import test_fehler_013_pg as t
from test_fehler_013_pg import S, anlegen, datenbank, psql, werte, zeilen  # noqa: F401

SKRIPT = (pathlib.Path(t.SKRIPT).parent / "842_fehler_ausnahmen.sql").resolve()


@pytest.fixture(autouse=True)
def ausnahmen(datenbank):
    psql("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') "
         "THEN CREATE ROLE yaml LOGIN; END IF; END $$;")
    psql("", datei=SKRIPT, variablen={"schema": S})
    # Das Skript bringt keine Vorgaben mit; die Tests legen ihre Beispiel-Muster selbst an
    _NACH_SKRIPT[:] = [z[0] for z in werte("SELECT muster FROM fehler_ausnahme ORDER BY 1")]
    psql(f"INSERT INTO {S}.fehler_ausnahme (muster, notiz) VALUES "
         "('sensor.gw3000a_*', 'Test'), ('sensor.therme_*', 'Test') ON CONFLICT DO NOTHING")


_NACH_SKRIPT: list = []


def _ausfall(name: str, minuten_her: int = 60) -> None:
    nr = anlegen(f"{name}#f1g")
    zeilen("messung", nr, [(f"now() - interval '{minuten_her} minutes'", 2),
                           (f"now() - interval '{minuten_her - 1} minutes'", 0)])


def test_keine_vorgaben_im_skript() -> None:
    assert _NACH_SKRIPT == []
    assert [z[0] for z in werte("SELECT muster FROM fehler_ausnahme ORDER BY 1")] == [
        "sensor.gw3000a_*", "sensor.therme_*"]


def test_ausgeblendet_aber_gespeichert() -> None:
    _ausfall("sensor.gw3000a_humidity")
    _ausfall("sensor.therme_pumpe_heizbetrieb")
    _ausfall("sensor.therme_pumpe_heizbetrieb_7_tage")
    _ausfall("sensor.shelly_keller")
    assert [z[0] for z in werte("SELECT entity_id FROM ausfaelle()")] == ["sensor.shelly_keller"]
    assert [z[0] for z in werte("SELECT entity_id FROM ausfall_rangliste(30)")] == ["sensor.shelly_keller"]
    assert werte("SELECT count(*) FROM _ausfaelle_alle(now() - interval '1 day', now())") == [["4"]]
    r = werte("SELECT ausfaelle_30d, betroffen_30d, ausgeblendet_30d, fehler_entitaeten FROM fehler_board()")
    assert r == [["1", "1", "3", "4"]]
    aus = json.loads(werte("SELECT ausnahmen FROM fehler_board()")[0][0])
    assert [a["muster"] for a in aus] == ["sensor.gw3000a_*", "sensor.therme_*"]


def test_unterstrich_und_prozent_woertlich() -> None:
    _ausfall("sensor.gw3000ax_humidity")       # "_" im Muster ist kein Platzhalter
    _ausfall("sensor.thermeX")
    assert sorted(z[0] for z in werte("SELECT entity_id FROM ausfaelle()")) == [
        "sensor.gw3000ax_humidity", "sensor.thermeX"]


def test_ausnahme_entfernen_zeigt_wieder_alles() -> None:
    _ausfall("sensor.therme_kessel")
    assert werte("SELECT count(*) FROM ausfaelle()") == [["0"]]
    psql(f"DELETE FROM {S}.fehler_ausnahme WHERE muster = 'sensor.therme_*'")
    assert werte("SELECT entity_id FROM ausfaelle()") == [["sensor.therme_kessel"]]


def test_genaues_muster_ohne_stern() -> None:
    psql(f"INSERT INTO {S}.fehler_ausnahme (muster) VALUES ('sensor.einzeln')")
    _ausfall("sensor.einzeln")
    _ausfall("sensor.einzeln_2")
    assert werte("SELECT entity_id FROM ausfaelle()") == [["sensor.einzeln_2"]]


def test_ungueltiges_muster_abgelehnt() -> None:
    r = psql(f"INSERT INTO {S}.fehler_ausnahme (muster) VALUES ('nur text')", check=False)
    assert r.returncode != 0


def test_zweimal_einspielen_und_rechte() -> None:
    psql(f"INSERT INTO {S}.fehler_ausnahme (muster, notiz) VALUES ('sensor.eigene_*', 'x')")
    psql("", datei=SKRIPT, variablen={"schema": S})
    assert werte("SELECT count(*) FROM fehler_ausnahme") == [["3"]]   # eigene bleibt
    assert psql(f"SET ROLE yaml; SELECT * FROM {S}.fehler_board()", check=False).returncode == 0
    assert psql(f"SET ROLE {S}_reader; SELECT * FROM {S}.ausfall_rangliste(30)", check=False).returncode == 0
    r = psql(f"SET ROLE fremd; SELECT * FROM {S}._ausfaelle_alle(now(), now())", check=False)
    assert r.returncode != 0 and "permission denied" in r.stderr
