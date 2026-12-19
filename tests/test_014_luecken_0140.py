"""0.1.40 (Nachprüfung 14.12.2026, SQL 014 _luecken): Fehler-Entitäten aller Namen einer Basis-ID,
feste Vorrangregel bei gleichem Zeitstempel (Ausfall vor wieder gültig), gleiche Regel für den
Zustand vor dem Zeitraum und für die Ereignisse im Zeitraum.

Gegen 0.1.39 schlagen fehl: test_gleichzeitig_0_und_2_fenster_gleich (je nach Plan),
test_altname_fehlerreihe_ueber_neuen_namen, test_zweiter_alias.
"""

from __future__ import annotations

import pytest

import test_014_pg as w
from test_014_pg import B, q, werte, datenbank  # noqa: F401  (Fixture)
from test_fehler_013_pg import pytestmark  # noqa: F401


def _ent(name: str, art: str = "letzter") -> None:
    q(f"INSERT INTO entitaet (entity_id, art) VALUES ('{name}', '{art}') ON CONFLICT DO NOTHING")


def _alias(alias: str, ziel: str) -> None:
    q(f"INSERT INTO entitaet_alias (alias, entitaet_id) SELECT '{alias}', id FROM entitaet WHERE entity_id = '{ziel}'")


def _fehler(name: str, minute: int, code: int) -> None:
    q(f"INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES "
      f"({B} + INTERVAL '{minute} minutes', (SELECT id FROM entitaet WHERE entity_id = '{name}'), {code})")


def _status(name: str, ab_min: int) -> list[str]:
    r = werte(f"'{name}', {B} + INTERVAL '{ab_min} minutes', {B} + INTERVAL '120 minutes', '60'")
    return [z[2] for z in r if int(z[0]) in (0, 60)]


@pytest.mark.parametrize("reihenfolge", ["0_zuerst", "2_zuerst"])
def test_gleichzeitig_0_und_2_fenster_gleich(reihenfolge: str) -> None:
    """T01: kanonisch 0 und Altname 2 zur selben Zeit B-5 – beide Fenster müssen gleich sein."""
    _ent("sensor.test", "mittel"); _ent("sensor.test#f1g"); _ent("sensor.alt#f1g")
    _alias("sensor.alt", "sensor.test")
    w.mess("sensor.test", [-120], 7.0)
    if reihenfolge == "0_zuerst":
        _fehler("sensor.test#f1g", -5, 0); _fehler("sensor.alt#f1g", -5, 2)
    else:
        _fehler("sensor.alt#f1g", -5, 2); _fehler("sensor.test#f1g", -5, 0)
    for name in ("sensor.test", "sensor.alt"):
        breit, eng = _status(name, -60), _status(name, 0)
        assert breit == eng == ["ausfall", "ausfall"], (name, breit, eng)


def test_altname_fehlerreihe_ueber_neuen_namen() -> None:
    """A03/04: Fehlerreihe nur unter dem alten Namen – auch über den neuen Namen sichtbar."""
    _ent("sensor.test", "mittel"); _ent("sensor.alt#f1g")
    _alias("sensor.alt", "sensor.test")
    w.mess("sensor.test", [-120], 7.0)
    _fehler("sensor.alt#f1g", -5, 2)
    assert _status("sensor.alt", 0) == ["ausfall", "ausfall"]
    assert _status("sensor.test", 0) == ["ausfall", "ausfall"]
    assert _status("sensor.test", -60) == ["ausfall", "ausfall"]


def test_zweiter_alias() -> None:
    """A05: zweiter Alias sieht dieselbe Fehlerreihe wie Altname und neuer Name."""
    _ent("sensor.test", "mittel"); _ent("sensor.alt#f1g"); _ent("sensor.test#f1g")
    _alias("sensor.alt", "sensor.test"); _alias("sensor.frueher", "sensor.test")
    w.mess("sensor.test", [-120], 7.0)
    _fehler("sensor.alt#f1g", -30, 2)      # Start unter Altname
    _fehler("sensor.test#f1g", 30, 0)      # Ende unter kanonischem Namen
    _fehler("sensor.test#f1g", 50, 1)      # erneut, bis in Stunde 60
    ergebnisse = {n: _status(n, -60) for n in ("sensor.test", "sensor.alt", "sensor.frueher")}
    assert len({tuple(v) for v in ergebnisse.values()}) == 1, ergebnisse
    assert ergebnisse["sensor.test"] == ["ausfall", "ausfall"]


def test_unbeteiligter_fehlername_bleibt_aussen() -> None:
    """A07-Kontrolle: Fehlerreihe einer fremden Entität zählt nicht."""
    _ent("sensor.test", "mittel"); _ent("sensor.fremd", "mittel"); _ent("sensor.fremd#f1g")
    w.mess("sensor.test", [-120], 7.0)
    _fehler("sensor.fremd#f1g", -5, 2)
    assert _status("sensor.test", 0) == ["unveraendert", "unveraendert"]


def test_997_kennt_aktuelle_014_fassung() -> None:
    """Nachprüfung 14.12.: 997 erwartete für _luecken noch den alten md5 – Sollwerte aus dem
    tatsächlich eingespielten Funktionstext prüfen (beide Listen in 997).

    0.1.45: _luecken kommt seit 0.1.44 aus 015 (geprüft in test_016_pg.py::test_997_alle_skripte).
    0.1.49: werte() kommt aus 017, seit 0.1.50 aus 018 (geprüft in test_018_pg.py::test_997_alle_skripte_mit_018). Hier ist nur
    001–014 eingespielt: Beide Listen in 997 müssen dieselbe eine Fassung nennen, und sie muss von der
    hier eingespielten älteren abweichen – genau das zeigt 997 dann als "abweichend"."""
    import re
    text = (w.D / "997_abgleich_skripte.sql").read_text(encoding="utf-8")
    for fn in ("werte", "_luecken"):
        ist = q(f"SELECT md5(prosrc) FROM pg_proc WHERE proname = '{fn}' "
                f"AND pronamespace = '{w.S}'::regnamespace")[0][0]
        soll = re.findall(r"\('" + re.escape(fn) + r"',\s*'([0-9a-f]{32})'", text)
        assert len(soll) == 2 and len(set(soll)) == 1 and ist not in soll, (fn, ist, soll)
