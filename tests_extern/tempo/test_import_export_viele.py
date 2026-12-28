"""Tempo: Import und Export über viele Entitäten auf einmal, so wie es nach einem Umzug vorkommt (0.1.65).

tests/test_paar_tempo_pg.py misst einen einzelnen Sensor mit sehr vielen Werten. Hier sind es LZS_ENTITAETEN (Vorgabe 400) mit je LZS_WERTE
Werten (Vorgabe 600) aus sechs Tagen. Während Vorschau und Lauf misst ein Taktgeber, wie lange HA am Stück belegt war.
Aufruf: LZS_PG_HOST=… LZS_PG_PORT=… LZS_PG_LOKAL=1 PYTHONPATH=.:tests pytest tests_extern/tempo/test_import_export_viele.py -s
"""

from __future__ import annotations

from datetime import timedelta
import os

from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from test_ausgeben_echt_pg import _lebenszeichen, _psql, datenbank, pytestmark, q, S  # noqa: F401 – Fixture
from test_ausgeben_ha import KWH, W, _export_an, auto_enable_custom_integrations  # noqa: F401 – Fixtures
from test_einlesen_ha import _setze
from test_paar_echt_pg import _db, _einrichten
from test_paar_tempo_pg import STILLSTAND_S, Takt

E, N, TAGE = int(os.environ.get("LZS_ENTITAETEN", "400")), int(os.environ.get("LZS_WERTE", "600")), 6.0


def _viele(hass: HomeAssistant, namen: list[str], t0: float) -> None:
    from homeassistant.components.recorder.db_schema import States, StatesMeta
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import insert, select

    abstand = TAGE * 86400 / N
    with session_scope(hass=hass) as s:
        nummern = {e: n for n, e in s.execute(select(StatesMeta.metadata_id, StatesMeta.entity_id))}
        for i, eid in enumerate(namen):
            zaehler = i % 4 == 0
            s.execute(insert(States), [
                {"metadata_id": nummern[eid], "state": "unavailable" if k % 211 == 210 else f"{1000 + k * 0.3:.2f}" if zaehler else f"{(k * 7919 + i) % 5000 / 10:.1f}",
                 "last_updated_ts": t0 + (k + i / E) * abstand} for k in range(N)])


async def test_viele_entitaeten(recorder_mock, hass: HomeAssistant, datenbank, monkeypatch) -> None:  # noqa: F811
    jetzt = dt_util.utcnow()
    t0 = jetzt - timedelta(days=TAGE)
    namen = [f"sensor.viele_{i:04d}" for i in range(E)]
    for i, eid in enumerate(namen):
        _setze(hass, eid, "1000" if i % 4 == 0 else "1", t0 - timedelta(minutes=1), KWH if i % 4 == 0 else W)
    inst = get_instance(hass)
    await inst.async_block_till_done()
    await inst.async_add_executor_job(_viele, hass, namen, t0.timestamp())
    await hass.async_add_executor_job(_lebenszeichen, jetzt - timedelta(minutes=2), jetzt)
    entry = await _einrichten(hass, _db())
    kw = {"zeitraum": "alles", "filter": "nur_auswahl", "auswahl": ["sensor.viele_*"]}
    async with Takt() as t:
        v = await hass.services.async_call(DOMAIN, "import_vorschau", kw, blocking=True, return_response=True)
    print(f"TEMPO Import-Vorschau {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:5.0f} ms, {v['entitaeten']} Entitäten")
    vorschau = t.laengste
    async with Takt() as t:
        await hass.services.async_call(DOMAIN, "import_starten", kw, blocking=True, return_response=True)
        await entry.runtime_data.einleser._task
    st = entry.runtime_data.einleser.stand
    print(f"TEMPO Import          {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:5.0f} ms, {st['roh_zeilen']} Zeilen, {st['roh_zeilen'] / t.dauer:.0f} je Sekunde")
    assert st["zustand"] == "fertig" and st["roh_zeilen"] > E * N * 0.95, st
    import_l = t.laengste
    await hass.async_add_executor_job(_psql, f"ANALYZE {S}.messung")
    async with Takt() as t:
        x = await hass.services.async_call(DOMAIN, "export_vorschau", kw, blocking=True, return_response=True)
    print(f"TEMPO Export-Vorschau {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:5.0f} ms, {x['geeignet']} Entitäten")
    ex_v = t.laengste
    async with Takt() as t:
        await hass.services.async_call(DOMAIN, "export_starten", kw, blocking=True, return_response=True)
        await entry.runtime_data.ausgeber._task
    st = entry.runtime_data.ausgeber.stand
    print(f"TEMPO Export          {t.dauer:6.1f} s, längster Stillstand {t.laengste * 1000:5.0f} ms, {st['stunden_geschrieben']} Stunden, {st['stunden_geschrieben'] / t.dauer:.0f} je Sekunde")
    assert st["zustand"] == "fertig" and st["stunden_geschrieben"] > E * 24 * TAGE * 0.6, st
    assert max(vorschau, import_l, ex_v, t.laengste) < STILLSTAND_S, "HA stand zu lange still"
