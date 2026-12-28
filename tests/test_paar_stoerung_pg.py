"""Störungen mitten im Lauf (0.1.62): eine Entität in eine andere im- und exportieren, während etwas ausfällt.

Gerechnet werden dieselben Zufallsfälle wie in test_paar_echt_pg.py (Import, echte Datenbank) und test_paar_ha.py (Export),
mit denselben Prüfungen. Nur läuft es nicht ungestört:

  kappen       alle Verbindungen des Schreibers werden getrennt
  server       der Datenbankdienst stürzt ab und startet nach kurzer Zeit wieder
  neu_laden    HA wird neu gestartet (die Integration speichert ihren Stand)
  absturz      HA stürzt ab: Der Plan auf der Platte ist älter als das, was schon geschrieben ist
  beides       HA startet neu, während der db-server weg ist

Danach muss genau dasselbe dastehen wie ohne Störung: nichts doppelt, nichts verloren, nichts Eigenes verändert.

LZS_PG_HOST wie sonst; der Absturz des Datenbankdienstes braucht zusätzlich LZS_PG_DATEN (Datenverzeichnis einer eigenen
Wegwerf-Instanz, die sonst niemand benutzt).
"""

from __future__ import annotations

import asyncio
import copy
import os
import random
import subprocess
import traceback
from unittest.mock import patch

import asyncpg
import pytest

from homeassistant.core import HomeAssistant

from custom_components.lzs.const import DOMAIN
import test_ausgeben_ha as th
from test_ausgeben_echt_pg import HOST, S, _psql, datenbank  # noqa: F401 – Fixture
from test_ausgeben_ha import ExportDB, _export_an, auto_enable_custom_integrations  # noqa: F401 – Fixtures
import test_paar_echt_pg as pe
import test_paar_ha as ph

DATEN = os.environ.get("LZS_PG_DATEN")
AB = int(os.environ.get("PAAR_SAAT_AB", "0"))
N = int(os.environ.get("PAAR_STOERUNGEN", "8"))
mit_pg = [pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"), pytest.mark.usefixtures("socket_enabled")]


def _pg_ctl(*was: str) -> None:
    r = subprocess.run(["runuser", "-u", "postgres", "--", "pg_ctl", "-D", DATEN, "-w", *was],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr + r.stdout


def _log(datei: str = "log_stoerung") -> str:
    return os.path.join(os.path.dirname(DATEN), datei)


def _abbrueche_dulden(hass: HomeAssistant) -> None:
    """Trifft das Kappen eine Verbindung genau beim Zurückgeben an den Pool, meldet asyncpg das an einem Future, das niemand mehr
    abholt. Die Testumgebung von HA wertet das als Testfehler. Geduldet wird nur, woran kein Code von lzs beteiligt ist."""
    alt = hass.loop.get_exception_handler()
    abbruch = (OSError, TimeoutError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.exceptions.OperatorInterventionError)

    def filtern(loop, context):
        exc = context.get("exception")
        if isinstance(exc, abbruch) and not any("custom_components" in f.filename for f in traceback.extract_tb(exc.__traceback__)):
            return
        (alt or (lambda lo, c: lo.default_exception_handler(c)))(loop, context)

    hass.loop.set_exception_handler(filtern)


class Stoerer:
    """Stört einen laufenden Im- oder Export (die Aufgabe heißt in beiden _task, der Plan plan)."""

    def __init__(self, hass: HomeAssistant, z: random.Random, neue_db, hass_storage: dict, arten: tuple[str, ...]) -> None:
        self.hass, self.z, self.neue_db, self.storage, self.arten = hass, z, neue_db, hass_storage, arten
        self.gestoert: list[str] = []

    async def _neu_laden(self, entry, alt: dict | None = None) -> None:
        assert await self.hass.config_entries.async_unload(entry.entry_id)
        await asyncio.sleep(0.05)       # der Stand geht mit async_delay_save(…, 0) auf die Platte
        await self.hass.async_block_till_done()
        if alt is not None:
            for k in [k for k in self.storage if k.startswith(DOMAIN)]:
                if k in alt:
                    self.storage[k] = alt[k]
                elif "import" in k or "export" in k:
                    del self.storage[k]
        with patch("custom_components.lzs.Datenbank", return_value=self.neue_db()):
            assert await self.hass.config_entries.async_setup(entry.entry_id)
            await asyncio.sleep(0)

    async def stoeren(self, entry, platte: dict) -> None:
        art = self.z.choice(self.arten)
        self.gestoert.append(art)
        lauf = self.hass.async_add_executor_job
        if art == "kappen":
            await lauf(_psql, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = "
                              f"'{S}_writer'", "postgres")
        elif art == "server":
            await lauf(_pg_ctl, "-m", "immediate", "stop")
            await asyncio.sleep(self.z.uniform(0.05, 0.8))
            await lauf(_pg_ctl, "-l", _log(), "start")
        elif art == "neu_laden":
            await self._neu_laden(entry)
        elif art == "absturz":
            await self._neu_laden(entry, platte)
        elif art == "beides":
            await lauf(_pg_ctl, "-m", "immediate", "stop")
            await self._neu_laden(entry)
            await asyncio.sleep(self.z.uniform(0.05, 0.5))
            await lauf(_pg_ctl, "-l", _log(), "start")
        else:
            raise ValueError(art)


async def _bis_fertig(hass: HomeAssistant, entry, welcher: str) -> None:
    """Warten, bis der Lauf zu Ende ist. Der Takt der Lieferung steht im Test: hier von Hand, er holt die Verbindung zurück."""
    ende = asyncio.get_running_loop().time() + 60
    while (t := getattr(entry.runtime_data, welcher)).laeuft:
        assert asyncio.get_running_loop().time() < ende, f"hängt: {t.stand}"
        s = entry.runtime_data.schreiber
        s._naechster_versuch = None
        await s.leeren()
        await asyncio.sleep(0.02)
    if t._task is not None:
        await t._task
    s = entry.runtime_data.schreiber
    s._naechster_versuch = None
    await s.leeren()


# ------------------------------------------------------------------ Import mit echter Datenbank

@pytest.mark.parametrize("saat", range(AB, AB + N))
async def test_import_mit_stoerungen(recorder_mock, hass: HomeAssistant, datenbank, tmp_path, saat: int,  # noqa: F811
                                     monkeypatch, hass_storage) -> None:
    _abbrueche_dulden(hass)
    z = random.Random(saat * 7 + 1)
    arten = ("kappen", "neu_laden", "absturz") + (("server", "beides") if DATEN else ())
    st = Stoerer(hass, z, pe._db, hass_storage, arten)
    for name, wert in (("IMPORT_PAUSE_S", 0.004), ("IMPORT_WARTEN_S", 0.05), ("IMPORT_SPEICHERN_S", 0.03)):
        monkeypatch.setattr(f"custom_components.lzs.einlesen.{name}", wert)

    async def gestoert(hass_, entry, **kw):
        antwort = await hass_.services.async_call(DOMAIN, "import_starten", kw, blocking=True, return_response=True)
        platte = copy.deepcopy({k: v for k, v in hass_storage.items() if k.startswith(DOMAIN)})
        for _ in range(z.randint(1, 3)):
            ein = entry.runtime_data.einleser
            if not ein.laeuft:
                break
            bis = ein.plan["zaehler"].get("fenster", 0) + z.randint(0, 9)
            while ein.laeuft and ein.plan["zaehler"].get("fenster", 0) < bis:
                await asyncio.sleep(0.001)
            if not ein.laeuft:
                break
            await st.stoeren(entry, platte)
            if z.random() < 0.5:
                platte = copy.deepcopy({k: v for k, v in hass_storage.items() if k.startswith(DOMAIN)})
        await _bis_fertig(hass_, entry, "einleser")
        return antwort

    monkeypatch.setattr(pe, "_import", gestoert)
    await pe.test_zufall_nichts_eigenes_veraendert(recorder_mock, hass, datenbank, tmp_path, saat)
    print("GESTOERT", saat, st.gestoert)


test_import_mit_stoerungen.pytestmark = [*getattr(test_import_mit_stoerungen, "pytestmark", []), *mit_pg]


# ------------------------------------------------------------------ Export

class WackelDB(ExportDB):
    """Der db-server ist immer wieder kurz weg."""

    def __init__(self, z: random.Random, anteil: float) -> None:
        super().__init__()
        self.z, self.anteil, self.weg = z, anteil, 0
        self.scharf = False

    async def werte(self, eid, von, bis, stufe):
        if self.scharf and self.z.random() < self.anteil:
            self.weg += 1
            raise ConnectionError("db-server kurz weg")
        return await super().werte(eid, von, bis, stufe)


@pytest.mark.parametrize("fall", ["wechsel", "viele"])
@pytest.mark.parametrize("saat", range(AB, AB + N))
async def test_export_mit_stoerungen(recorder_mock, hass: HomeAssistant, saat: int, fall: str, monkeypatch,
                                     hass_storage) -> None:
    """Der db-server wackelt, dazu startet HA neu – nach einem beliebigen Teilstück, auch bevor es nachgelesen ist. Der nächste
    Versuch findet dann einen Teil seiner Stunden schon vor und darf sie nicht für fremde halten."""
    z = random.Random(saat * 11 + 3)
    db = WackelDB(z, z.choice((0.0, 0.2, 0.4)))
    st = Stoerer(hass, z, lambda: db, hass_storage, ("neu_laden", "absturz"))
    from custom_components.lzs.ausgeben import Ausgeber
    echt = Ausgeber._recorder_abwarten
    monkeypatch.setattr("custom_components.lzs.ausgeben.EXPORT_SCHREIB_MAX", z.randint(1, 4))
    # nach so vielen Teilstücken bleibt der Lauf stehen, bis HA neu startet (0: gleich, bevor etwas geschrieben ist)
    halt = {"nach": z.randint(0, 5) if fall == "wechsel" else z.randint(0, 80), "bei": None}

    async def abwarten(selbst, inst):
        halt["nach"] -= 1
        await echt(selbst, inst)
        if halt["nach"] == 0:
            halt["bei"] = asyncio.Event()
            halt["bei"].set()
            await asyncio.sleep(3600)

    monkeypatch.setattr(Ausgeber, "_recorder_abwarten", abwarten)

    async def gestoert(hass_, entry, **kw):
        db.scharf = True
        antwort = None
        for _ in range(200):
            try:
                antwort = await hass_.services.async_call(DOMAIN, "export_starten", kw, blocking=True, return_response=True)
                break
            except Exception as err:  # noqa: BLE001
                if "kurz weg" not in str(err):
                    db.scharf = False
                    raise
        platte = copy.deepcopy({k: v for k, v in hass_storage.items() if k.startswith(DOMAIN)})
        aus = entry.runtime_data.ausgeber
        while aus.laeuft and halt["nach"] > 0:
            await asyncio.sleep(0.002)
        if aus.laeuft:
            await st.stoeren(entry, platte)
        await _bis_fertig(hass_, entry, "ausgeber")
        db.scharf = False
        return antwort

    if fall == "wechsel":
        monkeypatch.setattr(ph, "_export", gestoert)
        monkeypatch.setattr(ph, "GESTOERT", True)
        await ph.test_wechsel_wie_ein_durchgehender_zaehler(recorder_mock, hass, db, saat)
    else:
        entry, entitaeten, vorher, t0, grenze = await th.viele_aufbauen(hass, db, saat, stand_bekannt=True)
        kw = dict(zeitraum="seit", von=t0, filter="nur_auswahl", auswahl=["sensor.z*", "sensor.m*"])
        await gestoert(hass, entry, **kw)
        stand = entry.runtime_data.ausgeber.stand
        assert stand["zustand"] == "fertig", stand
        assert (stand["abweichungen"], stand["unsichere_zaehler"], stand["konflikte"]) == (0, 0, 0), stand["protokoll"]
        assert await th.viele_pruefen(hass, entitaeten, vorher, t0, grenze) > 100
        halt["nach"] = 10**6
        await gestoert(hass, entry, **kw)
        assert entry.runtime_data.ausgeber.stand["stunden_geschrieben"] == 0, "zweiter Lauf: nichts mehr"
    print("GESTOERT", saat, fall, st.gestoert, db.weg)
