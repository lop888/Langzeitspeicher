"""Tempo: Ein Sensor mit sehr vielen Werten wird in einen anderen importiert (0.1.62).

WARUM: Das Planen liest die sieben Tage der Rohzone am Stück. Ein Leistungssensor mit einem Wert je Sekunde hat darin rund
600.000 Zeilen, und das Ziel oft genauso viele. Läuft die Auswertung in der Ereignisschleife, steht Home Assistant so lange
still: keine Automation, kein Schalter. In den übrigen Tests fällt das nicht auf, dort sind es ein paar hundert Werte.

WAS DIESER TEST TUT: Quelle und Ziel mit je LZS_TEMPO_WERTE Werten (Vorgabe 150.000, mit 600000 wie oben), das Ziel leer oder
mit Ausfällen. Während Vorschau und Import läuft ein Taktgeber mit; die längste Pause zwischen zwei
Schlägen ist die Zeit, in der HA gestanden hätte. Grenze: LZS_TEMPO_STILLSTAND_S (Vorgabe 0,5 s).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import os
import time

import pytest

from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from test_ausgeben_echt_pg import S, _lebenszeichen, _psql, datenbank, pytestmark, q  # noqa: F401 – Fixture
from test_ausgeben_ha import W, _export_an, auto_enable_custom_integrations  # noqa: F401 – Fixtures
from test_einlesen_ha import _setze
from test_paar_echt_pg import _db, _einrichten

N = int(os.environ.get("LZS_TEMPO_WERTE", "150000"))
STILLSTAND_S = float(os.environ.get("LZS_TEMPO_STILLSTAND_S", "0.5"))
TAGE = 6.5


class Takt:
    """Misst, wie lange die Ereignisschleife am Stück belegt war."""

    async def __aenter__(self) -> Takt:
        self.laengste, self._zuletzt = 0.0, time.monotonic()
        self._task = asyncio.create_task(self._schlagen())
        self._beginn = time.monotonic()
        await asyncio.sleep(0.05)
        return self

    async def _schlagen(self) -> None:
        while True:
            jetzt = time.monotonic()
            self.laengste = max(self.laengste, jetzt - self._zuletzt)
            self._zuletzt = jetzt
            await asyncio.sleep(0.005)

    async def __aexit__(self, *_a) -> None:
        await asyncio.sleep(0.02)
        self.dauer = time.monotonic() - self._beginn
        self._task.cancel()


def _viele_zustaende(hass: HomeAssistant, eid: str, t0: float, abstand: float, n: int) -> None:
    """Zustände direkt in die Recorder-Datenbank, sonst dauerte der Aufbau länger als der Test."""
    from homeassistant.components.recorder.db_schema import States, StatesMeta
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import insert, select

    with session_scope(hass=hass) as s:
        nr = s.execute(select(StatesMeta.metadata_id).where(StatesMeta.entity_id == eid)).scalar()
        for i in range(0, n, 5000):
            s.execute(insert(States), [
                {"metadata_id": nr, "state": "unavailable" if k % 5003 == 5002 else f"{(k * 7919) % 100000 / 10:.1f}",
                 "last_updated_ts": t0 + k * abstand} for k in range(i, min(n, i + 5000))])


@pytest.mark.parametrize("ziel", ["voll", "ausfaelle", "leer"])
async def test_viele_werte_ohne_stillstand(recorder_mock, hass: HomeAssistant, datenbank, tmp_path, ziel: str,
                                           monkeypatch) -> None:
    jetzt = dt_util.utcnow()
    t0 = jetzt - timedelta(days=TAGE)
    abstand = TAGE * 86400 / N
    _setze(hass, "sensor.alt", "1", t0 - timedelta(minutes=1), W)
    _setze(hass, "sensor.neu", "5", jetzt - timedelta(minutes=2), W)
    inst = get_instance(hass)
    await inst.async_block_till_done()
    await inst.async_add_executor_job(_viele_zustaende, hass, "sensor.alt", t0.timestamp(), abstand, N)

    def _vorher() -> None:
        q("SELECT register_entitaet('sensor.neu', 'W', 'mittel')")
        # Ziel mit genauso vielen eigenen Werten, aber 1 oder 50 Ausfällen von zusammen dem halben Zeitraum
        ausfaelle = {"voll": 1, "ausfaelle": 50}.get(ziel, 0)
        if ausfaelle:
            stueck = N // ausfaelle
            q(f"INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT '{t0.isoformat()}'::timestamptz + "
              f"(g * {abstand} + 0.4) * INTERVAL '1 second', entitaet_nummer('sensor.neu'), 900 + g % 90 "
              f"FROM generate_series(0, {N - 1}) g WHERE g % {stueck} NOT BETWEEN {stueck // 4} AND {stueck * 3 // 4}")
            q(f"INSERT INTO messung (zeit, entitaet_id) SELECT '{t0.isoformat()}'::timestamptz + "
              f"(g * {abstand} + 0.4) * INTERVAL '1 second', entitaet_nummer('sensor.neu') "
              f"FROM generate_series({stueck // 4}, {N - 1}, {stueck}) g")
        _lebenszeichen(jetzt - timedelta(days=9), jetzt)
        _psql(f"ANALYZE {S}.messung")
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    kw = {"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.neu", "zeitraum": "seit", "von": t0 - timedelta(hours=1)}
    async with Takt() as t:
        v = await hass.services.async_call(DOMAIN, "import_vorschau", kw, blocking=True, return_response=True)
    print(f"TEMPO {ziel:10} Vorschau {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:7.0f} ms, "
          f"{v['uebernehmen']['zustaende']} Werte in {len(v['ziel_frei'])} freien Zeiten")
    vorschau = t.laengste
    monkeypatch.setattr("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0.001)
    async with Takt() as t:
        await hass.services.async_call(DOMAIN, "import_starten", kw, blocking=True, return_response=True)
        await entry.runtime_data.einleser._task
    st = entry.runtime_data.einleser.stand
    print(f"TEMPO {ziel:10} Import   {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:7.0f} ms, {st['roh_zeilen']} Zeilen")
    assert st["zustand"] == "fertig" and st["roh_zeilen"] > (N if ziel == "leer" else N // 2) * 0.98
    assert max(vorschau, t.laengste) < STILLSTAND_S, "HA stand zu lange still"


@pytest.mark.parametrize("art", ["zaehler", "messwert"])
async def test_ein_jahr_exportieren_ohne_stillstand(recorder_mock, hass: HomeAssistant, art: str) -> None:
    """Export eines ganzen Jahres (8.760 Stunden) unter anderem Namen, danach noch einmal mit Überschreiben."""
    from test_ausgeben_ha import KWH, ExportDB, _start
    from test_paar_ha import _register

    n = int(os.environ.get("LZS_TEMPO_STUNDEN", "8760"))
    db, zaehler = ExportDB(), art == "zaehler"
    jetzt = dt_util.utcnow()
    t0 = jetzt.replace(minute=0, second=0, microsecond=0) - timedelta(hours=n + 5)
    _setze(hass, "sensor.neu", "5", jetzt - timedelta(minutes=2), KWH if zaehler else W)
    entry = await _start(hass, db)
    _register(db, entry, "sensor.alt", "kWh" if zaehler else "W", "letzter" if zaehler else "mittel")
    kw = {"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.neu", "zeitraum": "seit", "von": t0}
    if zaehler:
        kw |= {"uebergang": "neuer_zaehler", "bei_abweichung": "schreiben"}
    for durchgang, modus in enumerate(("fehlende", "ueberschreiben")):
        db.stunden("sensor.alt", t0, [round(1000 + k * 0.7 + durchgang * (k % 7) * 0.05, 3) for k in range(n)])
        async with Takt() as t:
            await hass.services.async_call(DOMAIN, "export_starten", {**kw, "modus": modus}, blocking=True, return_response=True)
            await entry.runtime_data.ausgeber._task
        st = entry.runtime_data.ausgeber.stand
        print(f"TEMPO {art:10} {modus:14} {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:7.0f} ms, "
              f"{st['stunden_geschrieben']} neu, {st['stunden_ueberschrieben']} ersetzt")
        assert st["zustand"] == "fertig" and st["stunden_geschrieben"] + st["stunden_ueberschrieben"] >= n * 0.8, st
        assert t.laengste < STILLSTAND_S, "HA stand zu lange still"
