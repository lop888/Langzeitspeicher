"""Ende-zu-Ende gegen die echte Datenbank (0.1.65): Die Festplatte des db-servers läuft voll, während HA schreibt.

Braucht einen Cluster auf einer eigenen kleinen Platte (Abbild mit „mount -o loop“, rund 400 MB, wal-segsize 1 MB):
    LZS_PG_PLATTE=/einhängepunkt LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=… pytest tests_extern/e2e/test_e2e_db_platte_voll.py
Dort liegen data/ und das Protokoll. PostgreSQL darf dabei abstürzen, das tut es bei vollem WAL von sich aus.
"""

from __future__ import annotations

import os
from pathlib import Path
import random
import shutil
import subprocess

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

import e2e_hilfe as h
from test_e2e_zurueckgespielt import DBN, SCH, Ablauf, _lesen

PLATTE = os.environ.get("LZS_PG_PLATTE")
pytestmark = [pytest.mark.usefixtures("socket_enabled"), pytest.mark.skipif(not PLATTE, reason="LZS_PG_PLATTE nicht gesetzt")]
SAATEN, AB = int(os.environ.get("LZS_SAATEN", "6")), int(os.environ.get("LZS_SAAT_AB", "0"))
PG = os.environ.get("LZS_PG_BIN", "/opt/pg17/bin")


def _laeuft() -> bool:
    return subprocess.run([f"{PG}/pg_isready", "-q", "-h", h.HOST, "-p", str(h.PORT)], check=False).returncode == 0


def _starten() -> bool:
    r = subprocess.run(["runuser", "-u", "postgres", "--", f"{PG}/pg_ctl", "-D", f"{PLATTE}/data", "-l", f"{PLATTE}/log", "-w", "-t", "60", "start"],
                       check=False, capture_output=True, text=True)
    return r.returncode == 0


def _fuellen(frei_kb: int) -> None:
    """Bis auf so viel alles belegen. In kleinen Schritten: Das Dateisystem braucht selbst auch etwas."""
    with open(Path(PLATTE) / "fueller", "ab") as f:
        schritt = 64 * 1024 * 1024
        while schritt >= 4096:
            frei = shutil.disk_usage(PLATTE).free - frei_kb * 1024
            if frei >= schritt:
                try:
                    os.posix_fallocate(f.fileno(), f.seek(0, 2), schritt)
                    continue
                except OSError:
                    pass
            schritt //= 2


@pytest.fixture
def leer():
    (Path(PLATTE) / "fueller").unlink(missing_ok=True)
    if not _laeuft():
        assert _starten()
    yield
    (Path(PLATTE) / "fueller").unlink(missing_ok=True)


@pytest.mark.parametrize("saat", range(AB, AB + SAATEN))
async def test_platte_voll(leer, hass: HomeAssistant, freezer, saat: int) -> None:
    h.stoerungen_dulden(hass)
    r = random.Random(saat)
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)
    a = Ablauf(hass, freezer)
    namen = [f"sensor.s{i}" for i in range(80)]

    async def betrieb(takte: int, sekunden: float) -> None:
        for _ in range(takte):
            for n in r.sample(namen, r.randint(10, len(namen))):
                a.setze(n, round(r.uniform(0, 1e6), 3), satz=r.randint(0, 50), text="x" * r.randint(0, 400))
            if r.random() < 0.3:
                namen.append(f"sensor.s{len(namen)}")
            await a.takt(sekunden)

    for n in namen:
        a.setze(n, r.random())
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    ab = dt_util.utcnow()
    await betrieb(10, 5)
    stoerungen, abstuerze = 0, 0
    for _ in range(r.randint(1, 3)):                      # voll, wieder frei, noch einmal voll
        _fuellen(r.choice((0, 0, 100, 1000, 3000)))
        for _ in range(r.randint(20, 60)):
            await betrieb(1, 65)
            stoerungen += a.s._fehler_in_folge > 0
            if not _laeuft():
                abstuerze += 1
                break
        await betrieb(r.randint(1, 15), 65)
        if r.random() < 0.3:                              # HA startet mittendrin neu
            assert await hass.config_entries.async_reload(a.eintrag.entry_id)
            await hass.async_block_till_done()
            await betrieb(3, 65)
        (Path(PLATTE) / "fueller").unlink()
        if not _laeuft():
            assert _starten(), "PostgreSQL startet auch mit freier Platte nicht"
            h.jobs_aus(DBN)
        await betrieb(r.randint(3, 10), 30)
    await a.nachliefern()
    await a.takt(65)
    await a.nachliefern()
    ist: dict[str, list] = {}
    for z in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 "
                          "AND position('#' IN e.entity_id) = 0 ORDER BY 1, 2", ab):
        ist.setdefault(z["entity_id"], []).append((z["zeit"], z["wert_num"]))
    soll = {e: x for e, l in a.werte.items() if (x := [(z, float(w)) for z, w in l if z > ab])}
    text = f"Saat {saat}: {stoerungen} Takte gestört, {abstuerze} Abstürze von PostgreSQL"
    assert {e: len(l) for e, l in ist.items()} == {e: len(l) for e, l in soll.items()}, text
    assert ist == soll, text
    assert not a.s.quarantaene and not a.s.offline and a.s.schema_sperre is None, f"{text}: {[(q.zeilen, q.letzter_fehler) for q in a.s.quarantaene]}"
    luecken = await _lesen("SELECT l.beginn, l.ende FROM entitaet e, _luecken(e.id, e.entity_id, $1, $2) l WHERE e.entity_id = 'sensor.s0' AND l.status = 'keine_daten'",
                           ab, dt_util.utcnow())
    assert not luecken, f"{text}: Lücken, obwohl jeder Wert ankam: {luecken}"
    h.ergebnis(text)
