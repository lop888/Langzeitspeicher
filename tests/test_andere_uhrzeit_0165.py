"""0.1.65: Derselbe Ablauf zu einer anderen Uhrzeit ergibt dasselbe, nur verschoben.

Kein Modell nötig: Verglichen wird lzs mit sich selbst. Alles, was heimlich an Mitternacht, am Monats- oder Jahreswechsel, an vollen
Stunden oder am Namen einer Entität hängt, fällt hier auf. Zeitfenster wandern mit, Zeitumstellungen bleiben außen vor.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os

import pytest
from homeassistant.core import HomeAssistant

import test_fehler_zufall_0164 as modell
from test_fehler_zufall_0164 import Lauf, ablauf, folge, kuerzen_text

SAATEN = int(os.environ.get("LZS_SAATEN", "25"))
SAAT_AB = int(os.environ.get("LZS_SAAT_AB", "0"))
BASIS = datetime(2026, 11, 10, 9, 17, 5, tzinfo=UTC)
# um Stunden verschoben, in die Silvesternacht, über den 28./29. Februar eines Schaltjahrs, kurz vor Mitternacht (Ortszeit und UTC)
NACH = {"3 h 7 min": BASIS + timedelta(hours=3, minutes=7), "Silvester": datetime(2026, 12, 31, 21, 40, 5, tzinfo=UTC),
        "Schalttag": datetime(2028, 2, 28, 22, 31, 5, tzinfo=UTC), "Mitternacht": datetime(2026, 11, 17, 22, 58, 5, tzinfo=UTC),
        "Mitternacht UTC": datetime(2026, 11, 30, 23, 52, 5, tzinfo=UTC)}
TAUSCH = {"switch.a1": "switch.a2", "switch.a2": "switch.a1", "sensor.c1": "sensor.c2", "sensor.c2": "sensor.c1"}


class Merken(Lauf):
    letzter: Merken

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        Merken.letzter = self

    def ergebnis(self, ab: datetime, namen: dict[str, str]) -> list[tuple]:
        """Was in der Datenbank steht: Entität, Zeit seit Beginn, Wert – auch die Ausfälle."""
        name = {v[0]: k for k, v in self.db.register.items()}
        def zurueck(n: str) -> str:
            basis, *rest = n.split("#")
            return "#".join([namen.get(basis, basis), *rest])
        return sorted((zurueck(name[r[1]]), (r[0] - ab).total_seconds(), r[2], r[3]) for r in self.db.messung
                      if zurueck(name[r[1]]).split("#")[0] in modell.EIDS)


def _uhr(zeit: str, minuten: int) -> str:
    m = (int(zeit[:2]) * 60 + int(zeit[3:]) + minuten) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def verschieben(schritte: list[tuple], ab: datetime, namen: dict[str, str]) -> list[tuple]:
    """Denselben Ablauf ab einem anderen Zeitpunkt, Zeitfenster wandern mit; namen: Entitäten vertauschen."""
    minuten = round((ab - schritte[0][1]).total_seconds()) // 60

    def optionen(o: dict) -> dict:
        def fenster(w: dict) -> dict:
            return w if w["typ"] == "immer" else {**w, **{k: {**w[k], "zeit": _uhr(w[k]["zeit"], minuten)} for k in ("beginn", "ende")}}
        return {k: [{**p, "wann": fenster(p["wann"]), "ziele": [namen.get(z, z) for z in p["ziele"]]} for p in v] if k == "profile"
                else [namen.get(z, z) for z in v] if isinstance(v, list) else v for k, v in o.items()}

    aus: list[tuple] = []
    for s in schritte:
        match s:
            case ("start", _, o):
                aus.append(("start", ab, optionen(o)))
            case ("optionen", o):
                aus.append(("optionen", optionen(o)))
            case ("zustand", e, w):
                aus.append(("zustand", namen.get(e, e), w))
            case ("entfernen", e):
                aus.append(("entfernen", namen.get(e, e)))
            case ("neustart", trennen, danach):
                aus.append(("neustart", trennen, {namen.get(e, e): w for e, w in danach.items()}))
            case _:
                aus.append(s)
    return aus


@pytest.mark.parametrize("saat", range(SAAT_AB, SAAT_AB + SAATEN))
async def test_andere_uhrzeit(hass: HomeAssistant, saat: int) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    schritte = verschieben(folge(saat), BASIS, {})
    assert not await ablauf(hass, schritte, Merken)
    soll = Merken.letzter.ergebnis(BASIS, {})
    for wie, ab, namen in [*((n, z, {}) for n, z in NACH.items()), ("andere Namen", BASIS, TAUSCH)]:
        anders = verschieben(schritte, ab, namen)
        befunde = await ablauf(hass, anders, Merken)
        ist = Merken.letzter.ergebnis(ab, namen)
        assert not befunde, f"Saat {saat}, {wie}: {befunde}"
        assert ist == soll, (f"Saat {saat}, {wie}:\n nur vorher  {[z for z in soll if z not in ist][:6]}\n"
                             f" nur danach {[z for z in ist if z not in soll][:6]}\n{kuerzen_text(schritte)}")
