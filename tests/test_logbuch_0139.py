"""0.1.39 (Prüfrunde 7): Logbuch schrieb einen Eintrag doppelt, wenn nur das Zählen danach scheiterte.

Schreiben und Zählen standen im selben Fehlerblock: Die Transaktion war schon bestätigt, der
Eintrag blieb trotzdem offen und wurde beim nächsten Takt erneut eingefügt.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.logbuch import Logbuch

from test_pruefung_0124 import DATEN_LB


class _Tabelle:
    """Pool-Attrappe: Transaktion schreibt in eine Liste, count() scheitert einmal."""

    def __init__(self) -> None:
        self.zeilen: list = []
        self.zaehl_fehler = 1

    def acquire(self):
        tab = self

        class _Con:
            def transaction(self):
                class _T:
                    async def __aenter__(self_t):
                        return self_t

                    async def __aexit__(self_t, *a):
                        return False
                return _T()

            async def executemany(self, sql, daten):
                if "index_logbuch" in sql:
                    tab.zeilen.extend(daten)

            async def execute(self, *a):
                return None

        class _Ctx:
            async def __aenter__(self_c):
                return _Con()

            async def __aexit__(self_c, *a):
                return False
        return _Ctx()

    async def fetchrow(self, sql):
        if self.zaehl_fehler:
            self.zaehl_fehler -= 1
            raise ConnectionError("Verbindung nach dem Commit weg")
        return {"n": len(self.zeilen)}


class _DB:
    def __init__(self, pool) -> None:
        self.pool = pool

    async def schliessen(self):
        return None


async def test_zaehlfehler_nach_commit_schreibt_nicht_doppelt(hass: HomeAssistant) -> None:
    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e9", lambda: set())
    tab = _Tabelle()
    lb._db = _DB(tab)
    lb._offen = [{"zeit": dt_util.utcnow().isoformat(), "entity_id": "sensor.a", "art": "neu",
                  "alt": None, "neu": None, "notiz": None}]
    await lb._schreiben()
    if lb._db is None:          # 0.1.38: Verbindung verworfen – für den zweiten Versuch wieder da
        lb._db = _DB(tab)
    await lb._schreiben()
    assert len(tab.zeilen) == 1
    assert lb._offen == []
