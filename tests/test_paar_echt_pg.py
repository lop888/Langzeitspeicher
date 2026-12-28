"""Import aus einer HA-Entität in eine andere Entität von lzs (0.1.62) – mit echtem Recorder und echter Datenbank.

PostgreSQL mit TimescaleDB, volles Schema 001–018, geschrieben über die echte Integration, gelesen über das echte
werte(). Geprüft wird vor allem, was nicht passieren darf: Eigene Werte des Ziels bleiben genau, wie sie sind, nichts wird
gemischt, und wo niemand etwas weiß, bleibt eine Lücke.

Läuft nur mit LZS_PG_HOST (Wegwerf-Instanz, siehe pg_schranke.py) und TimescaleDB.
"""

from __future__ import annotations

import bisect
from datetime import UTC, datetime, timedelta
import os
import random
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from custom_components.lzs.db import Datenbank, Verbindungsdaten
from test_ausgeben_echt_pg import (  # noqa: F401 – Fixture
    DB,
    HOST,
    PORT,
    PW,
    S,
    _lebenszeichen,
    _nach_lzs,
    _verdichten,
    datenbank,
    pytestmark,
    q,
)
from schreiber_teile import im_schreiber
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    KWH,
    W,
    _export,
    _export_an,
    _ha_lesen,
    auto_enable_custom_integrations,
)
from test_einlesen_ha import _import, _setze
from test_integration import _einrichten as _einrichten_ohne

H = timedelta(hours=1)
M = timedelta(minutes=1)
SEK = timedelta(seconds=1)


def _db() -> Datenbank:
    return Datenbank(Verbindungsdaten(HOST, PORT, DB, f"{S}_writer", PW, S), "test_paar")


async def _einrichten(hass: HomeAssistant, db: Datenbank, **optionen):
    """Einrichten und den Startbestand ausliefern: Danach steht in der Datenbank, was der Betrieb schreibt."""
    entry = await _einrichten_ohne(hass, db, **optionen)
    await entry.runtime_data.schreiber.leeren()
    return entry


def _zeilen(eid: str) -> list[tuple[datetime, float | None]]:
    """Rohzeilen einer Entität, wie sie in messung stehen."""
    aus = []
    for z in q(f"SELECT to_char(m.zeit, 'YYYY-MM-DD\"T\"HH24:MI:SS.US'), m.wert_num FROM messung m "
               f"JOIN entitaet e ON e.id = m.entitaet_id WHERE e.entity_id = '{eid}' ORDER BY m.zeit").splitlines():
        t, w = z.split("|")
        aus.append((datetime.fromisoformat(t).replace(tzinfo=UTC), float(w) if w else None))
    return aus


def _archiv(eid: str) -> dict[datetime, tuple]:
    aus = {}
    for z in q(f"SELECT to_char(a.zeit, 'YYYY-MM-DD\"T\"HH24:MI:SS'), a.summe, a.anzahl, a.letzter, a.quelle FROM archiv_stunde a "
               f"JOIN entitaet e ON e.id = a.entitaet_id WHERE e.entity_id = '{eid}' ORDER BY a.zeit").splitlines():
        t, su, an, le, quelle = z.split("|")
        aus[datetime.fromisoformat(t).replace(tzinfo=UTC)] = (float(su) if su else None, int(an), float(le) if le else None, quelle)
    return aus


async def _werte(entry, eid: str, von: datetime, bis: datetime, stufe: str = "60") -> dict[datetime, tuple]:
    return {dt_util.as_utc(z): (w, st) for z, w, _t, st in await entry.runtime_data.schreiber.db.werte(eid, von, bis, stufe)}


def _stunde(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def _start_neu() -> datetime:
    return datetime.fromisoformat(q("SELECT to_char(start_neu(), 'YYYY-MM-DD\"T\"HH24:MI:SS')")).replace(tzinfo=UTC)


async def _jobs(hass: HomeAssistant, von: datetime, bis: datetime) -> None:
    await hass.async_add_executor_job(_verdichten, von, bis)


async def _vorschau(hass: HomeAssistant, **angaben) -> dict:
    return await hass.services.async_call(DOMAIN, "import_vorschau", angaben, blocking=True, return_response=True)


async def _statistik(hass: HomeAssistant, eid: str, einheit: str, zaehler: bool, werte: dict[datetime, float]) -> None:
    meta = {"source": "recorder", "statistic_id": eid, "unit_of_measurement": einheit, "has_sum": zaehler, "name": None,
            "mean_type": StatisticMeanType.NONE if zaehler else StatisticMeanType.ARITHMETIC,
            "unit_class": {"kWh": "energy", "W": "power"}[einheit]}
    async_import_statistics(hass, meta, [
        {"start": h, "state": w, "sum": w} if zaehler else {"start": h, "mean": w, "min": w, "max": w}
        for h, w in sorted(werte.items())])
    await async_wait_recording_done(hass)


async def test_sensor_abgeloest_messwert(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Der übliche Fall: Ein Sensor wird vor zwei Tagen ersetzt. Alles von vorher soll unter dem neuen Namen stehen."""
    jetzt = dt_util.utcnow()
    sn = await hass.async_add_executor_job(_start_neu)
    ende_alt = jetzt - timedelta(days=2, hours=5, minutes=23)
    beginn_neu = jetzt - timedelta(days=2, minutes=11)
    alt = []
    t, i = jetzt - timedelta(days=6, hours=20), 0
    while t < ende_alt:
        alt.append((t, 100.0 + i % 50))
        t, i = t + 47 * M + 13 * SEK, i + 1
    neu = [(beginn_neu + k * 31 * M, 900.0 + k) for k in range(80) if beginn_neu + k * 31 * M < jetzt - 5 * M]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, W)
    _setze(hass, "sensor.alt", "unavailable", ende_alt, W)
    _setze(hass, "sensor.neu", str(neu[-1][1]), neu[-1][0], W)
    # Langzeitstatistik des alten Sensors: von 60 Tagen zurück bis zum Ende, ein Tag fehlt
    lts = {_stunde(jetzt - timedelta(days=60)) + k * H: 10.0 + k % 7 for k in range(58 * 24)}
    luecke = [h for h in lts if sn - timedelta(days=10) <= h < sn - timedelta(days=9)]
    for h in luecke:
        del lts[h]
    await _statistik(hass, "sensor.alt", "W", False, lts)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", neu)
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db(), fehler_entitaeten=True)
    anfang = _stunde(jetzt - timedelta(days=61))
    vorher = await _werte(entry, "sensor.neu", anfang, jetzt)
    roh_vorher = await hass.async_add_executor_job(_zeilen, "sensor.neu")

    v = await _vorschau(hass, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu")
    assert [z["art"] for z in v["zonen"]] == ["archiv", "gesperrt", "roh"]
    assert v["uebernehmen"]["archiv_stunden"] == len([h for h in lts if h < sn]) - 1       # letzte wird zur Lücke
    assert v["uebernehmen"]["archiv_luecken"] == 2 and v["uebernehmen"]["zustaende"] >= len(alt) - 5
    assert len(v["ziel_frei"]) >= 2 and v["uebergang"] == []
    assert await hass.async_add_executor_job(_zeilen, "sensor.neu") == roh_vorher, "Vorschau schreibt nichts"

    await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu")
    st = entry.runtime_data.einleser.stand
    assert st["zustand"] == "fertig" and st["quelle_entitaet"] == "sensor.alt" and st["ziel_entitaet"] == "sensor.neu"
    assert st["roh_zeilen"] > 0 and st["fehler_zeilen"] == 0 and st["verworfen_datenfehler"] == 0
    assert st["archiv_stunden"] == v["uebernehmen"]["archiv_stunden"] and st["luecken"] == 2
    await _jobs(hass, jetzt - timedelta(days=9), jetzt + H)

    # Rohdaten: eigene Zeilen unverändert, davor genau die Werte des alten Sensors (ab 7 Tagen zurück)
    roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    assert [z for z in roh if z[0] >= beginn_neu - 1 * SEK] == roh_vorher
    ueber = [z for z in roh if z[0] < beginn_neu - 1 * SEK]
    assert [z for z in ueber if z[1] is not None] == [z for z in alt if z[0] >= jetzt - timedelta(days=7)]
    assert ueber[-1][1] is None and abs(ueber[-1][0] - ende_alt) < SEK, "Ausfall des alten Sensors: Lücke, kein Strich"
    assert q("SELECT count(*) FROM entitaet WHERE entity_id = 'sensor.neu#f1g'") == "0", "kein Ausfall des neuen Sensors"

    nachher = await _werte(entry, "sensor.neu", anfang, jetzt)
    for h, x in nachher.items():
        if h >= beginn_neu:
            assert x == vorher[h], f"eigene Stunde {h}"
        elif h < sn - H:
            assert x == ((lts[h], "wert") if h in lts else (None, "ausfall") if h == luecke[0] else (None, "keine_daten")), h
        elif h < jetzt - timedelta(days=7):
            assert x[0] is None, f"gesperrte Zone {h}: {x}"          # keine gerade Linie
        elif _stunde(alt[0][0]) < h < _stunde(ende_alt):
            assert x[1] in ("wert", "unveraendert") and x[0] is not None, h
        elif _stunde(ende_alt) < h < _stunde(beginn_neu):
            assert x == (None, "ausfall"), h
    arch = await hass.async_add_executor_job(_archiv, "sensor.neu")
    assert {a[3] for a in arch.values()} == {"ha_import sensor.alt"}
    # unter dem alten Namen bleibt, was der Betrieb schrieb: nichts Zusätzliches
    assert await hass.async_add_executor_job(_archiv, "sensor.alt") == {}

    # Noch einmal: nichts mehr zu tun, nichts doppelt
    await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu")
    st = entry.runtime_data.einleser.stand
    assert st["zustand"] == "fertig" and (st["roh_zeilen"], st["archiv_stunden"], st["luecken"]) == (0, 0, 0), st
    assert await hass.async_add_executor_job(_zeilen, "sensor.neu") == roh
    assert await hass.async_add_executor_job(_archiv, "sensor.neu") == arch


async def test_archiv_tageswerte_und_ltss_sicht(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Eine Lücken-Stunde im Archiv (Anzahl 0) stört weder Tageswerte noch die LTSS-Sicht noch den Export."""
    sn = await hass.async_add_executor_job(_start_neu)
    tag = sn - timedelta(days=5)
    lts = {tag + k * H: 1000.0 + k for k in range(30)}
    _setze(hass, "sensor.neu", "5", dt_util.utcnow() - H, KWH)
    await _statistik(hass, "sensor.alt", "kWh", True, lts)
    await hass.async_add_executor_job(_lebenszeichen, dt_util.utcnow() - timedelta(days=1), dt_util.utcnow())
    entry = await _einrichten(hass, _db())
    await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="bis", bis=sn,
                  uebergang="neuer_zaehler")
    arch = await hass.async_add_executor_job(_archiv, "sensor.neu")
    marke = tag + 30 * H
    assert arch[marke][:3] == (0.0, 0, None) and len(arch) == 31
    assert arch[tag + 29 * H][:3] == (1029.0, 1, 1029.0)
    w = await _werte(entry, "sensor.neu", tag, tag + 40 * H)
    assert w[tag + 29 * H] == (1029.0, "wert") and w[marke] == (None, "ausfall") and w[marke + H] == (None, "keine_daten")

    def _tag() -> str:
        from test_ausgeben_echt_pg import _psql
        _psql(f"CALL refresh_continuous_aggregate('{S}.archiv_tag', NULL, NULL)")
        return q(f"SELECT letzter, anzahl FROM archiv_tag a JOIN entitaet e ON e.id = a.entitaet_id "
                 f"WHERE e.entity_id = 'sensor.neu' ORDER BY a.zeit")
    zeilen = (await hass.async_add_executor_job(_tag)).splitlines()
    assert zeilen[-1].split("|")[0] == "1029", zeilen
    # In der LTSS-Sicht taucht die Lücke nicht als 0 auf
    sicht = await hass.async_add_executor_job(q, "SELECT count(*) FROM ltss_kompat WHERE entity_id = 'sensor.neu' "
                                              f"AND time >= '{tag.isoformat()}'::timestamptz AND state = '0'")
    assert sicht == "0"


async def test_abbruch_und_vervollstaendigen(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Ein abgebrochener Import lässt sich mit denselben Angaben zu Ende bringen; ein Neustart setzt ihn fort."""
    jetzt = dt_util.utcnow()
    alt = [(jetzt - timedelta(days=5) + k * 17 * M, float(k)) for k in range(300)]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, W)
    neu = (jetzt - H, 5000.0)
    _setze(hass, "sensor.neu", str(neu[1]), neu[0], W)
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", [neu])
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    kw = {"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.neu", "zeitraum": "seit", "von": jetzt - timedelta(days=5, hours=1)}
    ein = entry.runtime_data.einleser
    import asyncio

    with patch("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0.02):
        await hass.services.async_call(DOMAIN, "import_starten", kw, blocking=True, return_response=True)
        while ein.plan["zaehler"]["fenster"] < 12:
            await asyncio.sleep(0.005)
        assert await ein.abbrechen()
    teil = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    assert 1 < len(teil) < len(alt)
    # zweiter Versuch, mittendrin wird die Integration neu geladen
    with patch("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0.02):
        await hass.services.async_call(DOMAIN, "import_starten", kw, blocking=True, return_response=True)
        while ein.plan["zaehler"]["fenster"] < 25:
            await asyncio.sleep(0.005)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        with patch("custom_components.lzs.Datenbank", return_value=_db()):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        ein = entry.runtime_data.einleser
        assert ein.laeuft
        await ein._task
    assert ein.stand["zustand"] == "fertig"
    ganz = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    # (die eigene Zeile steht doppelt: einmal vom Test, einmal als Startbestand aus dem Betrieb)
    assert ganz[:-1] == [*[x for x in alt if x[0] < neu[0]], neu]


async def test_zwei_freie_zeiten_mit_abstand(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Vor und nach den eigenen Werten des Ziels ist Platz. Am Beginn der zweiten freien Zeit steht der Wert, den die Quelle
    dann hat, nicht der, mit dem sie die erste verlassen hat."""
    jetzt = dt_util.utcnow()
    t0 = _stunde(jetzt) - 72 * H
    alt = [(t0 + k * 5 * H + 17 * M + SEK, 100.0 + k) for k in range(14)]        # ein ruhiger Sensor
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, W)
    eigen = [(t0 + 20 * H + k * 20 * M, 900.0 + k) for k in range(60)]
    ende = eigen[-1][0] + 5 * M + SEK
    _setze(hass, "sensor.neu", "unavailable", ende, W)
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", eigen)
        q(f"INSERT INTO messung (zeit, entitaet_id) VALUES ('{ende.isoformat()}'::timestamptz, entitaet_nummer('sensor.neu'))")
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    v = await _vorschau(hass, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    frei = [(dt_util.parse_datetime(x["von"]), dt_util.parse_datetime(x["bis"])) for x in v["ziel_frei"]]
    assert frei[0] == (alt[0][0], eigen[0][0]) and frei[1][0] == ende
    await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    assert [x for x in roh if x in eigen] == eigen
    davor, danach = [x for x in roh if x[0] < eigen[0][0]], [x for x in roh if x[0] > ende]
    assert davor == [x for x in alt if x[0] < eigen[0][0]]
    m = ende.replace(second=0, microsecond=0) + M

    def gilt(t: datetime) -> float:
        return [w for z, w in alt if z <= t][-1]
    assert danach[0] == (m, gilt(m)), "Anfangswert: was der alte Sensor zu dieser Zeit meldete"
    assert [x for x in danach if x in alt] == [x for x in alt if x[0] > m]
    # Der Betrieb hat den laufenden Ausfall beim Einrichten noch einmal markiert: Auch dahinter beginnt es mit dem Wert neu
    for t, w in danach:
        assert w is None or (t, w) in alt or (t.second == 0 and w == gilt(t)), (t, w)


async def test_ziel_folgt_der_quelle_auf_die_millisekunde(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Das Ziel ist ein Template-Sensor: Es ändert sich Bruchteile einer Millisekunde nach der Quelle, mit eigenen Werten.
    Gefunden beim Lauf auf der Test-HA: Sie galten als schon übernommen, und die Quelle wäre dazwischengeraten."""
    jetzt = dt_util.utcnow()
    t0 = _stunde(jetzt) - 40 * H
    alt = [(t0 + k * 7 * M + 11 * SEK, 20.0 + k % 60) for k in range(300)]
    # eigene Werte erst ab hier; nicht jede Änderung der Quelle ändert auch das Ziel
    ab = 180
    eigen = [(t + timedelta(microseconds=315), 1000.0 + w) for k, (t, w) in enumerate(alt) if k >= ab and k % 3]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, W)
    _setze(hass, "sensor.neu", str(eigen[-1][1]), eigen[-1][0], W)
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", eigen)
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    vorher = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="seit", von=t0)
    v = await _vorschau(hass, **kw)
    assert [x["bis"] for x in v["ziel_frei"]] == [eigen[0][0].isoformat()]
    for lauf in (1, 2):         # der zweite Lauf ändert nichts
        await _import(hass, entry, **kw)
        roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
        assert [x for x in roh if x[0] >= eigen[0][0]] == vorher, "zwischen eigenen Werten steht nichts Fremdes"
        assert [x for x in roh if x[0] < eigen[0][0]] == [x for x in alt if x[0] < eigen[0][0] - timedelta(milliseconds=1)]
        assert (entry.runtime_data.einleser.stand["roh_zeilen"] == 0) is (lauf == 2)


async def test_ausfall_steht_nur_in_der_fehler_entitaet(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Das Ziel fällt aus und meldet sich zwischendurch noch einmal (unavailable, dann unknown). In lzs steht das nur in seiner
    Fehler-Entität. Ein ruhiger alter Sensor meldet danach nichts mehr: Sein Wert muss trotzdem weiter gelten."""
    jetzt = dt_util.utcnow()
    t0 = _stunde(jetzt) - 48 * H
    alt = [(t0 + 13 * M + SEK, 21.0), (t0 + 22 * H + 13 * M, 22.0)]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, W)
    eigen = [(t0 + k * 30 * M + SEK, 900.0 + k) for k in range(40)]
    aus1, aus2 = t0 + 20 * H + 7 * M + SEK, t0 + 26 * H + 7 * M + SEK
    wieder = jetzt - 3 * H
    _setze(hass, "sensor.neu", "950", wieder, W)
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", [*eigen, (wieder, 950.0)])
        _nach_lzs(tmp_path, "sensor.neu#f1g", "", "letzter", [(eigen[0][0], 0.0), (aus1, 2.0), (aus2, 1.0), (wieder, 0.0)])
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db(), fehler_entitaeten=True)
    bis = t0 + 40 * H
    await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="von_bis", von=t0, bis=bis)
    assert entry.runtime_data.einleser.stand["zustand"] == "fertig"
    roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    voll = [x.replace(second=0, microsecond=0) + M for x in (aus1, aus2)]
    neu = [x for x in roh if x not in eigen and x[0] < bis]
    assert neu == [(voll[0], 21.0), alt[1], (voll[1], 22.0), (bis - SEK, None)]
    await _jobs(hass, jetzt - timedelta(days=9), jetzt + H)
    w = await _werte(entry, "sensor.neu", t0, bis)
    for k in range(27, 39):
        assert w[t0 + k * H][0] == 22.0, (k, w[t0 + k * H])


async def test_zaehler_mit_anderem_stand(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    jetzt = dt_util.utcnow()
    alt = [(jetzt - timedelta(days=3) + k * 30 * M, 700.0 + k * 0.1) for k in range(90)]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, KWH)
    neu = [(jetzt - timedelta(days=1) + k * 30 * M, 12.0 + k * 0.1) for k in range(40)]
    _setze(hass, "sensor.neu", str(neu[-1][1]), neu[-1][0], KWH)
    _setze(hass, "sensor.weiter", "709.7", jetzt - timedelta(days=1), KWH)
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "kWh", "letzter", neu)
        _nach_lzs(tmp_path, "sensor.weiter", "kWh", "letzter", [(jetzt - timedelta(days=1), 709.7)])
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    kw = dict(quelle_entitaet="sensor.alt", zeitraum="seit", von=jetzt - timedelta(days=4))
    v = await _vorschau(hass, ziel_entitaet="sensor.neu", **kw)
    assert v["uebergang"][0]["art"] == "unklar" and any("Übergang unklar" in h for h in v["hinweise"])
    with pytest.raises(ServiceValidationError, match="Übergang unklar.*708.9 kWh.*12 kWh.*Zählertausch"):
        await _import(hass, entry, ziel_entitaet="sensor.neu", **kw)
    assert len(await hass.async_add_executor_job(_zeilen, "sensor.neu")) == len(neu) + 1       # mit dem Startbestand
    await _import(hass, entry, ziel_entitaet="sensor.neu", uebergang="neuer_zaehler", **kw)
    roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    assert [w for _t, w in roh if w is not None] == pytest.approx([w for _t, w in alt] + [w for _t, w in [*neu, neu[-1]]])
    # derselbe Zähler unter neuem Namen: ohne weitere Angabe
    v = await _vorschau(hass, ziel_entitaet="sensor.weiter", **kw)
    assert [u["art"] for u in v["uebergang"]] == ["fortlaufend"]
    await _import(hass, entry, ziel_entitaet="sensor.weiter", **kw)
    assert entry.runtime_data.einleser.stand["zustand"] == "fertig"


def _texte(eid: str) -> list[tuple[datetime, float | None, str | None]]:
    aus = []
    for z in q(f"SELECT to_char(m.zeit, 'YYYY-MM-DD\"T\"HH24:MI:SS.US'), m.wert_num, m.wert_text FROM messung m "
               f"JOIN entitaet e ON e.id = m.entitaet_id WHERE e.entity_id = '{eid}' ORDER BY m.zeit").splitlines():
        t, w, x = z.split("|")
        aus.append((datetime.fromisoformat(t).replace(tzinfo=UTC), float(w) if w else None, x or None))
    return aus


@pytest.mark.parametrize(("domain", "zustaende"), [
    ("binary_sensor", ("on", "off")), ("sensor", ("bereit", "läuft", "fertig"))])
async def test_ein_aus_und_text(recorder_mock, hass: HomeAssistant, datenbank, tmp_path, domain: str, zustaende: tuple) -> None:
    """Kein Zahlenwert: Tür offen/zu, Betriebszustände. Langzeitstatistik gibt es dafür nicht, das Archiv kommt aus den
    Zuständen."""
    jetzt = dt_util.utcnow()
    sn = await hass.async_add_executor_job(_start_neu)
    alt, neu = f"{domain}.alt", f"{domain}.neu"

    def wert(s: str) -> tuple:
        return {"on": (1.0, None), "off": (0.0, None)}.get(s, (None, s))

    archiv = [(sn - 2 * timedelta(days=1) + k * 50 * M, zustaende[k % len(zustaende)]) for k in range(40)]
    ab = zustaende.index(archiv[-1][1]) + 1         # nicht zweimal derselbe Zustand: Den schriebe HA nicht auf
    roh = [(jetzt - timedelta(days=4) + k * 43 * M, zustaende[(ab + k) % len(zustaende)]) for k in range(60)]
    for t, s in [*archiv, *roh]:
        _setze(hass, alt, s, t)
    _setze(hass, alt, "unavailable", roh[-1][0] + 20 * M)
    _setze(hass, neu, zustaende[0], jetzt - H)
    await async_wait_recording_done(hass)
    await hass.async_add_executor_job(_lebenszeichen, jetzt - timedelta(days=8), jetzt)
    entry = await _einrichten(hass, _db())
    eigen = await hass.async_add_executor_job(_texte, neu)
    v = await _vorschau(hass, quelle_entitaet=alt, ziel_entitaet=neu)
    # Der letzte Zustand vor der Pause gilt in der Rohzone weiter, bis der alte Sensor wieder etwas meldet
    stunden = {_stunde(t) for t, _s in archiv}
    assert v["uebernehmen"]["archiv_stunden"] == len(stunden), v["uebernehmen"]
    await _import(hass, entry, quelle_entitaet=alt, ziel_entitaet=neu)
    st = entry.runtime_data.einleser.stand
    assert st["zustand"] == "fertig" and st["archiv_stunden"] == len(stunden) and st["ziel_belegt"] == 0, st
    nachher = await hass.async_add_executor_job(_texte, neu)
    assert [x for x in nachher if x in eigen] == eigen
    ueber = [x for x in nachher if x not in eigen]
    # Anfangswert (galt schon zu Beginn der Rohzone), dann die Zustände des alten Sensors, am Ende die Lücke
    assert ueber[0][1:] == wert(archiv[-1][1]) and ueber[-1][1:] == (None, None)
    assert [(t, *wert(s)) for t, s in roh] == ueber[1:-1]
    ar = q(f"SELECT coalesce(a.letzter::text, a.letzter_text) FROM archiv_stunde a JOIN entitaet e ON e.id = a.entitaet_id "
           f"WHERE e.entity_id = '{neu}' AND a.zeit = '{_stunde(archiv[5][0]).isoformat()}'::timestamptz")
    letzter = [s for t, s in archiv if _stunde(t) == _stunde(archiv[5][0])][-1]
    assert ar == (str(int(wert(letzter)[0])) if wert(letzter)[1] is None else letzter)
    # noch einmal: nichts Neues
    await _import(hass, entry, quelle_entitaet=alt, ziel_entitaet=neu)
    st = entry.runtime_data.einleser.stand
    assert (st["roh_zeilen"], st["archiv_stunden"], st["luecken"]) == (0, 0, 0), st
    assert await hass.async_add_executor_job(_texte, neu) == nachher


async def test_attribute_nach_auswahl_des_ziels(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Attribute kommen mit, wenn sie für das Ziel ausgewählt sind – und nur dann."""
    jetzt = dt_util.utcnow()
    for k in range(6):
        _setze(hass, "sensor.alt", str(k), jetzt - 9 * H + k * H, {**W, "raum": f"flur{k}"})
    for e in ("sensor.mit", "sensor.ohne"):
        _setze(hass, e, "50", jetzt - H, W)
    await async_wait_recording_done(hass)
    await hass.async_add_executor_job(_lebenszeichen, jetzt - timedelta(days=8), jetzt)
    entry = await _einrichten(hass, _db(), attribute_entitaeten=["sensor.mit"])
    for ziel in ("sensor.mit", "sensor.ohne"):
        await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet=ziel, zeitraum="seit", von=jetzt - 10 * H)
        assert entry.runtime_data.einleser.stand["zustand"] == "fertig"

    def _attribute(eid: str) -> list[str]:
        return q("SELECT coalesce(a.attribute->>'raum', '-') FROM messung m JOIN entitaet e ON e.id = m.entitaet_id "
                 f"LEFT JOIN attribut_satz a ON a.id = m.attribut_id WHERE e.entity_id = '{eid}' AND m.wert_num < 40 "
                 "ORDER BY m.zeit").splitlines()
    assert await hass.async_add_executor_job(_attribute, "sensor.mit") == [f"flur{k}" for k in range(6)]
    assert await hass.async_add_executor_job(_attribute, "sensor.ohne") == ["-"] * 6


async def test_frisch_eingerichtet(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """lzs läuft erst seit zwei Tagen: Archiv (ganze Stunden) und Rohdaten (letzte sieben Tage) überlappen sich.

    In beiden Teilen zählt, was das Ziel im anderen Eigenes hat.
    """
    jetzt = dt_util.utcnow()
    sn = _stunde(jetzt) - 47 * H
    await hass.async_add_executor_job(q, f"UPDATE einstellung SET wert = '{sn.isoformat()}' WHERE name = 'start_neu'")
    alt = [(jetzt - timedelta(days=10) + k * 13 * M, 100.0 + k % 90) for k in range(int(9.5 * 24 * 60 / 13))]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, W)
    _setze(hass, "sensor.alt", "unavailable", alt[-1][0] + 5 * M, W)
    _setze(hass, "sensor.neu", "900", jetzt - 3 * H, W)
    lts = {_stunde(jetzt) - 30 * 24 * H + k * H: 10.0 + k % 7 for k in range(int((alt[-1][0] - (jetzt - 30 * 24 * H)) / H))}
    await _statistik(hass, "sensor.alt", "W", False, lts)
    # Eigenes im Archiv (z. B. aus einer alten Datenbank übernommen), ohne Rohdaten – und umgekehrt
    nur_archiv = [sn - 60 * H + k * H for k in range(5)]
    nur_roh = [(sn - 30 * H + k * 7 * M, 700.0 + k) for k in range(20)]

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", [*nur_roh, (jetzt - 3 * H, 900.0)])
        for h in nur_archiv:
            q("INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, quelle) VALUES "
              f"('{h.isoformat()}'::timestamptz, entitaet_nummer('sensor.neu'), 1600, 2, 800, 'ltss')")
        q(f"INSERT INTO messung (zeit, entitaet_id) VALUES ('{(nur_roh[-1][0] + 5 * M).isoformat()}'::timestamptz, "
          "entitaet_nummer('sensor.neu'))")
        # und die Lücke im Archiv dazu
        q("INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, quelle) VALUES "
          f"('{(nur_archiv[-1] + H).isoformat()}'::timestamptz, entitaet_nummer('sensor.neu'), 0, 0, 'ltss')")
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    roh_vorher = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    v = await _vorschau(hass, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu")
    assert [z["art"] for z in v["zonen"]] == ["archiv", "roh"] and v["zonen"][0]["bis"] > v["zonen"][1]["von"]
    await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu")
    st = entry.runtime_data.einleser.stand
    assert st["zustand"] == "fertig" and st["ziel_belegt"] > 0, st
    await _jobs(hass, jetzt - timedelta(days=9), jetzt + H)
    roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    assert [x for x in roh_vorher if x not in roh] == []
    neu = [x for x in roh if x not in roh_vorher]
    a, b = nur_archiv[0], nur_archiv[-1] + H
    assert not [x for x in neu if a <= x[0] < b], "in Stunden, die im Archiv eigene Werte haben"
    assert not [x for x in neu if nur_roh[0][0] <= x[0] < nur_roh[-1][0] + 5 * M], "zwischen eigenen Rohdaten"
    werte = [x for x in neu if x[1] is not None and x[0].microsecond]        # die übrigen sind Anfangswerte zur vollen Minute
    assert werte == [x for x in alt if x in werte] and len(werte) > 300
    # Vor den eigenen Stunden im Archiv endet der übernommene Wert mit einer Lücke
    assert [x for x in neu if x[0] < a][-1] == (a - SEK, None)
    arch = await hass.async_add_executor_job(_archiv, "sensor.neu")
    for h in nur_archiv:
        assert arch[h] == (1600.0, 2, 800.0, "ltss")
    eigene_roh = {_stunde(t) for t, _w in nur_roh}
    assert not eigene_roh & set(arch), "Stunden mit eigenen Rohdaten bekommen keinen fremden Archivwert"
    for h in lts:
        if h < sn and h not in nur_archiv and h not in eigene_roh and h != nur_archiv[-1] + H:
            assert h in arch and arch[h][3] == "ha_import sensor.alt", h
    w = await _werte(entry, "sensor.neu", _stunde(jetzt) - 31 * 24 * H, jetzt)
    for h in lts:
        if h < sn and h in arch and arch[h][3] != "ltss":
            assert w[h] == (lts[h], "wert"), h
    # noch einmal, auch erst etwas später (die letzten sieben Tage wandern mit): nichts Neues
    for kw in ({}, {"zeitraum": "seit", "von": jetzt - timedelta(days=7) + 3 * M}):
        await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", **kw)
        st = entry.runtime_data.einleser.stand
        assert (st["roh_zeilen"], st["archiv_stunden"], st["luecken"]) == (0, 0, 0), (kw, st)
        assert await hass.async_add_executor_job(_zeilen, "sensor.neu") == roh


async def test_rundreise_aus_einer_instanz_die_nicht_aufzeichnet(recorder_mock, hass: HomeAssistant, datenbank,
                                                                tmp_path) -> None:
    """Aus HA nach lzs und zurück nach HA, jedes Mal unter einem anderen Namen: Es kommt an, was losgeschickt wurde.

    Gestartet wie auf einer Test-HA am Schema der Beta: „Beta aktiv“ ist aus, von selbst schreibt sie nichts.
    """
    jetzt = dt_util.utcnow()
    sn = await hass.async_add_executor_job(_start_neu)
    tag = sn - timedelta(days=6)
    fehlt = {tag + k * H for k in (30, 31, 32, 77)}
    leistung = {tag + k * H: 50.0 + (k * 7) % 41 for k in range(110) if tag + k * H not in fehlt}
    zaehler = {tag + k * H: 1000.0 + k * 0.5 + (k % 24) * 0.1 * (k // 24 % 2) for k in range(110) if tag + k * H not in fehlt}
    zaehler = dict(zip(zaehler, sorted(zaehler.values())))
    await _statistik(hass, "sensor.a_leistung", "W", False, leistung)
    await _statistik(hass, "sensor.a_zaehler", "kWh", True, zaehler)
    for x in ("b", "c"):
        _setze(hass, f"sensor.{x}_leistung", "7", jetzt - 3 * H, W)
        _setze(hass, f"sensor.{x}_zaehler", "5000", jetzt - 3 * H, KWH)
    spaeter = _stunde(jetzt) - 4 * H
    await _statistik(hass, "sensor.c_zaehler", "kWh", True, {spaeter: 5000.0})
    await hass.async_add_executor_job(_lebenszeichen, jetzt - timedelta(days=8), jetzt)
    with im_schreiber("BETA", True):
        entry = await _einrichten(hass, _db(), beta_aktiv=False)
        assert entry.runtime_data.schreiber.passiv
        assert q("SELECT count(*) FROM messung") == "0" and q("SELECT count(*) FROM entitaet") == "0"
        for was in ("leistung", "zaehler"):
            await _import(hass, entry, quelle_entitaet=f"sensor.a_{was}", ziel_entitaet=f"sensor.b_{was}", zeitraum="bis", bis=sn)
            st = entry.runtime_data.einleser.stand
            assert st["zustand"] == "fertig" and st["archiv_stunden"] == len(leistung) and st["luecken"] == 3, st
        # Unter dem alten Namen und dem dritten steht in lzs nichts
        assert q("SELECT string_agg(entity_id, ',' ORDER BY entity_id) FROM entitaet") == "sensor.b_leistung,sensor.b_zaehler"
        # Den Beginn sucht der Export in den Tageswerten. Die rechnet der db-server nach dem Import erst nach
        with pytest.raises(ServiceValidationError, match="keine Stunde mit einem Wert.*eben erst durch einen Import"):
            await _export(hass, entry, quelle_entitaet="sensor.b_leistung", ziel_entitaet="sensor.c_leistung")
        kw = {"zeitraum": "seit", "von": tag}
        await _export(hass, entry, quelle_entitaet="sensor.b_leistung", ziel_entitaet="sensor.c_leistung", **kw)
        with pytest.raises(ServiceValidationError, match="Übergang unklar"):
            await _export(hass, entry, quelle_entitaet="sensor.b_zaehler", ziel_entitaet="sensor.c_zaehler", **kw)
        await _export(hass, entry, quelle_entitaet="sensor.b_zaehler", ziel_entitaet="sensor.c_zaehler", uebergang="neuer_zaehler",
                      **kw)
        assert entry.runtime_data.ausgeber.stand["zustand"] == "fertig"
    c = await _ha_lesen(hass, "sensor.c_leistung", tag - H, sn)
    assert {h: x["mean"] for h, x in c.items()} == pytest.approx(leistung)
    a = await _ha_lesen(hass, "sensor.a_zaehler", tag - H, jetzt)
    c = await _ha_lesen(hass, "sensor.c_zaehler", tag - H, jetzt)
    assert {h: x["state"] for h, x in c.items()} == pytest.approx({**zaehler, spaeter: 5000.0})
    # Verbrauch: Stunde für Stunde derselbe, und am Übergang zum anderen Zähler kein Sprung
    summen = [c[h]["sum"] for h in sorted(zaehler)]
    assert [y - x for x, y in zip(summen, summen[1:])] == pytest.approx(
        [a[y]["sum"] - a[x]["sum"] for x, y in zip(sorted(zaehler), sorted(zaehler)[1:])])
    assert c[spaeter]["sum"] - summen[-1] == pytest.approx(0.0)


async def test_eigener_stand_gleich_nach_dem_zeitraum(recorder_mock, hass: HomeAssistant, datenbank, tmp_path) -> None:
    """Der neue Zähler ist erst seit Minuten da, der Zeitraum endet kurz vorher. Der db-server hat davon noch keinen
    Stundenwert: Der Stand muss trotzdem auffallen. Gefunden beim Lauf auf der Test-HA."""
    jetzt = dt_util.utcnow()
    sn = await hass.async_add_executor_job(_start_neu)
    alt = [(jetzt - timedelta(days=2) + k * 30 * M, 1734.0 + k * 0.01) for k in range(90)]
    for t, w in alt:
        _setze(hass, "sensor.alt", str(w), t, KWH)
    neu = (jetzt - 20 * M, 34.5)
    _setze(hass, "sensor.neu", str(neu[1]), neu[0], KWH)
    await _statistik(hass, "sensor.alt", "kWh", True, {sn - 30 * H + k * H: 1700.0 + k * 0.1 for k in range(20)})
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.neu", "kWh", "letzter", [neu])      # nicht verdichtet
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    # auch, wenn es nur um das Archiv geht (hier läge der nächste eigene Stand Wochen später)
    for bis in (jetzt - 25 * M, sn - 5 * H):
        kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="bis", bis=bis)
        v = await _vorschau(hass, **kw)
        assert [u["ziel_stand"] for u in v["uebergang"]] == [34.5], v["hinweise"]
    with pytest.raises(ServiceValidationError, match="Übergang unklar.*34.5 kWh"):
        await _import(hass, entry, quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="bis", bis=jetzt - 25 * M)


@pytest.mark.parametrize(("angaben", "meldung"), [
    ({"quelle_entitaet": "sensor.altt", "ziel_entitaet": "sensor.neu"}, "kennt der HA-Recorder nicht.*sensor.alt"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.neuu"}, "weder in lzs noch in Home Assistant.*sensor.neu"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.kwh"}, "Einheit passt nicht: sensor.alt hat W, sensor.kwh hat kWh"),
    ({"quelle_entitaet": "sensor.akku", "ziel_entitaet": "sensor.kwh"}, "Art passt nicht"),
    ({"quelle_entitaet": "binary_sensor.tuer", "ziel_entitaet": "sensor.leer"}, "lassen sich nicht mischen"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.nie"}, "steht in „Nie senden“"),
    ({"quelle_entitaet": "sensor.alt", "ziel_entitaet": "sensor.voll"}, "nichts zu übernehmen.*überall eigene Werte"),
])
async def test_import_lehnt_mit_grund_ab(recorder_mock, hass: HomeAssistant, datenbank, tmp_path, angaben: dict,
                                         meldung: str) -> None:
    jetzt = dt_util.utcnow()
    for k in range(4):
        _setze(hass, "sensor.alt", str(k), jetzt - timedelta(days=2) + k * H, W)
    for e, attr in (("sensor.neu", W), ("sensor.kwh", KWH), ("sensor.leer", {}), ("sensor.nie", W), ("sensor.voll", W),
                    ("sensor.akku", {"unit_of_measurement": "kWh", "state_class": "measurement"})):
        _setze(hass, e, "5", jetzt - H, attr)
    _setze(hass, "binary_sensor.tuer", "on", jetzt - H)
    await async_wait_recording_done(hass)

    def _vorher() -> None:
        _nach_lzs(tmp_path, "sensor.voll", "W", "mittel", [(jetzt - timedelta(days=3), 1.0), (jetzt - H, 5.0)])
        _lebenszeichen(jetzt - timedelta(days=8), jetzt)
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db(), nie_senden=["sensor.nie"])
    vorher = q("SELECT count(*) FROM messung")
    n = q("SELECT count(*) FROM entitaet")
    with pytest.raises(ServiceValidationError, match=meldung):
        await _import(hass, entry, zeitraum="seit", von=jetzt - timedelta(days=2, hours=1), **angaben)
    assert entry.runtime_data.einleser.stand["zustand"] == "bereit"
    assert (q("SELECT count(*) FROM messung"), q("SELECT count(*) FROM entitaet")) == (vorher, n)


AB = int(os.environ.get("PAAR_SAAT_AB", "0"))


@pytest.mark.parametrize("saat", range(AB, AB + int(os.environ.get("PAAR_SAATEN_PG", "20"))))
async def test_zufall_nichts_eigenes_veraendert(recorder_mock, hass: HomeAssistant, datenbank, tmp_path, saat: int) -> None:
    """Quelle und Ziel mit zufälligen Werten und Ausfällen, lzs selbst mit Pausen, beliebiger Zeitraum.

    Verglichen wird mit einem Modell Minute für Minute: Wo das Ziel einen eigenen Wert hatte, ist nachher alles wie vorher.
    Wo es keinen hatte, steht der Wert der Quelle – oder nichts, wenn auch sie keinen hatte. Ausfälle des Ziels stehen
    mal als Markierung in den Rohdaten, mal nur in seiner Fehler-Entität.
    """
    z = random.Random(saat)
    jetzt = dt_util.utcnow()
    t0 = _stunde(jetzt) - 60 * H
    n = 50 * 60

    def folge(von: float, bis: float, basis: float, dichte: float) -> list[tuple[datetime, float | None]]:
        aus, t = [], von
        while t < bis:
            aus.append((t0 + timedelta(seconds=round(t * 60, 3), microseconds=z.randint(1, 900)),
                        None if z.random() < 0.15 else round(basis + z.uniform(0, 90), 2)))
            t += z.expovariate(1 / dichte) + 0.3
        return aus

    alt = folge(z.uniform(0, 300), z.uniform(1200, n), 100, 37)
    eigen = folge(z.uniform(300, 2500), z.uniform(2600, n), 900, 60)
    pausen, t = [], z.uniform(200, 900)
    while t < n:
        dauer = z.uniform(8, 240)
        pausen.append((t0 + t * M, t0 + (t + dauer) * M))
        t += dauer + z.uniform(200, 1500)
    # In einer Pause von lzs kann es keine eigenen Zeilen geben
    eigen = [x for x in eigen if not any(a <= x[0] < b for a, b in pausen)]
    if not eigen or all(w is None for _t, w in eigen):
        eigen = [(t0 + 2000 * M + SEK, 950.0)]
    for t, w in alt:
        _setze(hass, "sensor.alt", "unavailable" if w is None else str(w), t, W)
    letzter = next(x for x in reversed(eigen) if x[1] is not None)
    if eigen[-1][1] is not None:
        _setze(hass, "sensor.neu", str(letzter[1]), letzter[0], W)
    else:
        _setze(hass, "sensor.neu", "unavailable", eigen[-1][0], W)
    await async_wait_recording_done(hass)

    mit_fehler = z.random() < 0.5
    codes, code = [], 0
    for t, w in eigen:
        neuer = 0 if w is not None else z.choice((1, 2))
        if neuer != code:
            codes.append((t, float(neuer)))
            code = neuer

    def _vorher() -> None:
        gueltig = [x for x in eigen if x[1] is not None]
        _nach_lzs(tmp_path, "sensor.neu", "W", "mittel", gueltig)
        if mit_fehler and codes:
            _nach_lzs(tmp_path, "sensor.neu#f1g", "", "letzter", codes)
        for t, w in eigen:
            if w is None and not mit_fehler:
                q(f"INSERT INTO messung (zeit, entitaet_id) VALUES ('{t.isoformat()}'::timestamptz, entitaet_nummer('sensor.neu'))")
        a = t0 - 24 * H
        for x, y in [*pausen, (jetzt, jetzt)]:
            _lebenszeichen(a, x - M)
            a = y
        _verdichten(jetzt - timedelta(days=9), jetzt + H)
    await hass.async_add_executor_job(_vorher)
    entry = await _einrichten(hass, _db())
    roh_vorher = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    von, bis = sorted((t0 + z.uniform(-60, n) * M, t0 + z.uniform(-60, n + 300) * M))
    bis = max(bis, von + 90 * M)
    vorher = await _werte(entry, "sensor.neu", t0 - H, jetzt)

    # Modell: Was gilt wann? Eine Fehlermeldung bricht den Wert ab wie eine Markierung in den Rohdaten
    fehler = [(t, None) for t, c in codes if c] if mit_fehler else []
    meldungen = [t for t, w in [*roh_vorher, *fehler] if w is None]
    luecken = [(dt_util.as_utc(a), dt_util.as_utc(b)) for a, b in
               await entry.runtime_data.schreiber.db.datenluecken(t0 - 12 * H, jetzt)]

    def stand(reihe: list, t: datetime) -> float | None:
        davor = [x for x in reihe if x[0] <= t]
        return max(davor, key=lambda x: (x[0], x[1] is None))[1] if davor else None

    def gilt(reihe: list, t: datetime) -> float | None:
        """... in lzs: Während einer Pause von lzs gilt nur, was in ihr steht, danach der letzte Wert wieder. Die Pause beginnt mit
        dem letzten Lebenszeichen; was der Betrieb in den ersten Minuten danach noch schrieb, gehört in die Zeit davor."""
        ab = next((a for a, b in luecken if a <= t < b), None)
        if ab is None:
            return stand([*reihe, *fehler], t)
        return stand([x for x in (*reihe, *fehler) if x[0] >= ab and not (x[0] < ab + 2 * M and x in roh_vorher)], t)

    def eigener(t: datetime) -> float | None:
        return gilt(roh_vorher, t)

    kw = dict(quelle_entitaet="sensor.alt", ziel_entitaet="sensor.neu", zeitraum="von_bis", von=von, bis=bis)
    try:
        await _import(hass, entry, **kw)
    except ServiceValidationError as err:
        if "Zeitraum ist leer" in str(err):
            assert bis <= min(alt[0][0], eigen[0][0]), "endet vor den ersten Daten im Recorder"
            return
        assert "nichts zu übernehmen" in str(err)
        assert not [1 for i in range(int((bis - von) / M) - 65)
                    if all(eigener(von + (i + k) * M) is None and stand(alt, von + (i + k) * M) is not None for k in range(62))]
        return
    st = entry.runtime_data.einleser.stand
    assert st["zustand"] == "fertig" and st["verworfen_datenfehler"] == 0, st
    roh = await hass.async_add_executor_job(_zeilen, "sensor.neu")
    assert [x for x in roh_vorher if x not in roh] == [], "eigene Zeilen bleiben"
    neu = [x for x in roh if x not in roh_vorher]
    for t, w in neu:
        if any(t == b and a <= bis < b for a, b in luecken):
            assert w == eigener(t), "nach der Pause gilt der eigene Wert wieder"
            continue
        assert von - SEK <= t < bis, "nichts außerhalb des Zeitraums"
        e = eigener(t)
        assert e is None or w == e, (t, w, e, "in einen eigenen Wert hineingeschrieben")
        if w is not None and e is None:
            assert w == stand(alt, t), t
    # jede Minute: eigener Wert unverändert, sonst der Wert der Quelle
    minuten = [von + i * M for i in range(int((min(bis, jetzt - 5 * M) - von) / M))]
    frei = [t for t in minuten if eigener(t) is None]
    for t in minuten:
        e = eigener(t)
        ist = gilt(roh, t)
        if e is not None:
            assert ist == e, (t, ist, e)
    laeufe, lauf = [], []
    beginnt = sorted([x for x, w in roh_vorher if w is not None] + [b for _a, b in luecken])     # ab hier gilt ein eigener Wert
    for t in frei:
        # Ein eigener Wert trennt auch dann, wenn er nur Sekunden galt und zwischen zwei Minuten liegt
        if lauf and (t - lauf[-1] > M * 1.5 or bisect.bisect_left(beginnt, t) > bisect.bisect_right(beginnt, lauf[-1])):
            laeufe.append(lauf)
            lauf = []
        lauf.append(t)
    laeufe.append(lauf)
    for lauf in laeufe:
        rand = [x for x in lauf if x > lauf[0] + 2 * M and x < lauf[-1] - M]
        # Galt am Anfang des Zeitraums noch ein eigener Wert, und sei es für Sekunden, liegt die Lücke zwischen zwei eigenen
        links = lauf[0] > von + M or any(eigener(von + k * SEK) is not None for k in range(int((lauf[0] - von) / SEK) + 1))
        if len(lauf) < 62 and links and (lauf[-1] < bis - 2 * M or eigener(bis - SEK) is not None):
            continue        # kurze Lücken des Ziels bleiben
        for t in rand:
            if any(m <= t < m + M for m in meldungen):
                continue        # nach jeder Ausfall-Meldung beginnt der Wert der Quelle zur nächsten vollen Minute neu
            if gilt(roh, t) is None and any(a <= t < b for a, b in luecken):
                continue        # In einer Pause von lzs zeigt es nur, was wirklich in ihr steht
            assert gilt(roh, t) == stand(alt, t), (t, gilt(roh, t), stand(alt, t))
    await _jobs(hass, jetzt - timedelta(days=9), jetzt + H)
    nachher = await _werte(entry, "sensor.neu", t0 - H, jetzt)
    for h, x in vorher.items():
        if h + H > von and eigener(h) is None and x[0] is not None:
            # Stunde, in der eine Pause von lzs oder ein nur in der Fehler-Entität vermerkter Ausfall endet: Das
            # Stundenmittel zog bisher den Wert von davor hindurch. Mit der Lücke am Ende der Übernahme rechnet es ohne ihn.
            continue
        if h + H <= von or h > bis + H or all(eigener(h + i * M) is not None for i in range(61)):
            if x[0] is None:
                ende = next((b for a, b in luecken if a <= bis < b and h <= b < h + H), None)
                if ende is not None and nachher[h][0] is not None:
                    # Der Zeitraum endet in einer Pause: An deren Ende steht der eigene Wert wieder da, der dort auch vorher
                    # schon weiter galt. Nur in dieser einen Stunde war er noch nicht zu sehen.
                    assert nachher[h] == (pytest.approx(eigener(ende)), "wert"), (h, x, nachher[h])
                    continue
                assert nachher[h][0] is None, (h, x, nachher[h])        # „keine Daten“ kann danach „Ausfall“ heißen
            else:
                assert nachher[h] == (pytest.approx(x[0], rel=1e-9), x[1]), (h, x, nachher[h])
    # noch einmal: nichts Neues
    await _import(hass, entry, **kw)
    assert await hass.async_add_executor_job(_zeilen, "sensor.neu") == roh
