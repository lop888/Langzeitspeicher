"""844: fehler_board() und _ausfaelle_alle() schneller, Ergebnis unverändert.

Das Skript vergleicht selbst (alt gegen neu in einer Transaktion) und bricht bei Abweichung ab.
Hier: realistische Daten mit Ausfällen vor/über/in den Fenstern, Doppelmeldungen, offenen
Ausfällen, Grenze messung/roh_behalten und ausgenommenen Sensoren.
"""

from __future__ import annotations

import pathlib

import pytest

import test_fehler_013_pg as t
from test_fehler_013_pg import S, anlegen, datenbank, psql, werte, zeilen  # noqa: F401
from test_fehler_013_pg import pytestmark  # noqa: F401  (0.1.36: Freigabe LZS_PG_LOKAL=1)

D = pathlib.Path(t.SKRIPT).parent
SKRIPT = (D / "844_fehler_board_schnell.sql").resolve()


def _jetzt(minuten: float) -> str:
    return f"now() - interval '{minuten} minutes'"


TAG = 1440
GRENZE = 20 * TAG   # roh_behalten_bis: vor 20 Tagen


def _ablegen(name: str, liste: list[tuple[float, int]]) -> None:
    """Wie auf dem Server: alles in messung, was älter als die Grenze ist, auch in roh_behalten
    (013 behält Fehler-Entitäten roh); vor der Grenze zählt nur roh_behalten."""
    nr = anlegen(name)
    zeilen("messung", nr, [(_jetzt(m), c) for m, c in liste])
    alt = [(_jetzt(m), c) for m, c in liste if m > GRENZE]
    if alt:
        zeilen("roh_behalten", nr, alt)


@pytest.fixture(autouse=True)
def grund(datenbank):
    psql("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') "
         "THEN CREATE ROLE yaml LOGIN; END IF; END $$;")
    psql("", datei=(D / "842_fehler_ausnahmen.sql").resolve(), variablen={"schema": S})
    psql(f"INSERT INTO {S}.einstellung VALUES ('roh_behalten_bis', ({_jetzt(GRENZE)})::text)")
    # a: viele kurze Ausfälle über 60 Tage, Doppelmeldungen
    liste = []
    for k in range(0, 60 * TAG, 700):
        liste += [(k + 30, 2), (k + 25, 2), (k + 20, 1), (k + 10, 0)]
    _ablegen("sensor.a#f1g", liste)
    # b: Ausfall beginnt vor allen Fenstern (40 Tage) und läuft noch, mit Doppelmeldungen
    _ablegen("sensor.b#f1g", [(50 * TAG, 0), (40 * TAG, 2), (35 * TAG, 2), (2 * TAG, 3)])
    # c: Ausfall über die Fenstergrenze 30 Tage, endet vor 29 Tagen
    _ablegen("sensor.c#f1g", [(31 * TAG, 1), (30.5 * TAG, 1), (29 * TAG, 0)])
    # d: Ausfall über die Grenze roh_behalten/messung hinweg
    _ablegen("sensor.d#f1g", [(25 * TAG, 2), (24 * TAG, 0), (21 * TAG, 1), (19 * TAG, 0),
                              (3 * TAG, 2), (3 * TAG - 5, 0)])
    # e: ausgenommen (Muster aus 842)
    _ablegen("sensor.gw3000a_humidity#f1g", [(100, 2), (50, 0), (40, 2)])
    # f: nur „wieder gültig“, nie ein Ausfall; g: Ausfall in der Mitte des 7-Tage-Fensters
    _ablegen("sensor.f#f1g", [(10 * TAG, 0), (TAG, 0)])
    _ablegen("sensor.g#f1g", [(2 * TAG, 2), (1.5 * TAG, 0)])


def _ergebnisse() -> list:
    return [
        werte("SELECT * FROM fehler_board()"),
        werte("SELECT * FROM _ausfaelle_alle(now() - interval '30 days', now()) ORDER BY 2, 1"),
        werte("SELECT * FROM _ausfaelle_alle(now() - interval '1 year', now()) ORDER BY 2, 1"),
        werte("SELECT * FROM _ausfaelle_alle(now() - interval '7 days', now() - interval '1 day') ORDER BY 2, 1"),
        werte("SELECT * FROM ausfall_rangliste(30)"),
        werte("SELECT * FROM ausfaelle(now() - interval '45 days', now()) ORDER BY 2, 1"),
    ]


def test_gleiches_ergebnis_wie_vorher() -> None:
    vorher = _ergebnisse()
    r = psql("", datei=SKRIPT, variablen={"schema": S}, check=False)
    assert r.returncode == 0, r.stderr
    assert "Board und Ausfall-Listen gleich" in r.stderr
    # Dauer-Spalten hängen an now(): ohne sie vergleichen
    nachher = _ergebnisse()
    assert nachher[0] != [] and len(nachher[2]) > 100
    assert [[z[:3] + z[4:] for z in l] for l in nachher[1:4]] == [[z[:3] + z[4:] for z in l] for l in vorher[1:4]]
    assert nachher[4] == vorher[4] or [z[0] for z in nachher[4]] == [z[0] for z in vorher[4]]
    assert nachher[0][0][:7] == vorher[0][0][:7]


def test_bricht_bei_abweichung_ab() -> None:
    """Gegenprobe der eingebauten Sicherung: weicht die neue Fassung ab, bleibt alles beim Alten."""
    kaputt = SKRIPT.read_text(encoding="utf-8").replace(
        "WHERE r.entitaet_id = e.id AND r.zeit < p_von AND r.wert_num = 0)),",
        "WHERE r.entitaet_id = e.id AND r.zeit < p_von)),", 1)
    assert kaputt != SKRIPT.read_text(encoding="utf-8")
    p = pathlib.Path("/tmp/claude-844-kaputt.sql")
    p.write_text(kaputt, encoding="utf-8")
    p.chmod(0o644)
    alt_src = werte("SELECT md5(prosrc) FROM pg_proc WHERE proname = '_ausfaelle_alle'")
    r = psql("", datei=p, variablen={"schema": S}, check=False)
    assert r.returncode != 0 and "weicht ab" in r.stderr
    assert werte("SELECT md5(prosrc) FROM pg_proc WHERE proname = '_ausfaelle_alle'") == alt_src


def test_zweimal_einspielen_und_rechte() -> None:
    assert psql("", datei=SKRIPT, variablen={"schema": S}, check=False).returncode == 0
    assert psql("", datei=SKRIPT, variablen={"schema": S}, check=False).returncode == 0
    assert psql(f"SET ROLE yaml; SELECT * FROM {S}.fehler_board()", check=False).returncode == 0
    r = psql(f"SET ROLE fremd; SELECT * FROM {S}._ausfaelle_alle(now(), now())", check=False)
    assert r.returncode != 0
