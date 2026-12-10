"""Prüfung 06.12.2026 (Bericht zu 0.1.24-komplett): bestätigte Befunde, je ein Test.

Gegenprobe: Fix entfernen -> der jeweilige Test schlägt fehl (siehe gegenprobe_0124.py).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs import logbuch as logbuch_mod
from custom_components.lzs.db import Verbindungsdaten
from custom_components.lzs.logbuch import Logbuch
from test_integration import FalscheDB, _einrichten as _einrichten_basis, _liefern

F = "sensor.a#f1g"


async def _einrichten(hass, db, **optionen):
    optionen.setdefault("fehler_entitaeten", True)
    return await _einrichten_basis(hass, db, **optionen)


class LogbuchAttrappe:
    def __init__(self) -> None:
        self.arten: list = []
        self.neu_liste: list = []

    def neu(self, liste):
        self.neu_liste.extend(liste)

    def art(self, eid, alt, neu):
        self.arten.append((eid, alt, neu))


# ---------------------------------------------- Befund 2: Schließen nie "zu alt"

async def test_startbestand_schliessen_nie_zu_alt(hass: HomeAssistant) -> None:
    """Ausfall vor 12 Tagen, seit 9 Tagen gültig und unverändert: die 0 kommt mit "jetzt",
    nicht mit dem 9 Tage alten Zeitstempel (der ginge als zu alt in die Quarantäne)."""
    jetzt = dt_util.utcnow()
    hass.states.async_set("sensor.a", "5", timestamp=(jetzt - timedelta(days=9)).timestamp())
    await hass.async_block_till_done()
    db = FalscheDB()
    db.mit_fehler = True
    db.register.update({"sensor.a": (1, "mittel", None), F: (2, "letzter", None)})
    db.letzte = {"sensor.a": (jetzt - timedelta(days=13), 5.0, None),
                 F: (jetzt - timedelta(days=12), 2.0, None)}
    entry = await _einrichten(hass, db)
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert s.quarantaene == []
    zeilen = [(r[0], r[2]) for r in db.messung if r[1] == 2]
    assert len(zeilen) == 1 and zeilen[0][1] == 0.0 and zeilen[0][0] >= jetzt


# ---------------------------------------------- Befund 3: regel_erklaeren-Art

async def test_erklaeren_art_mit_einheit_und_klasse(hass: HomeAssistant) -> None:
    db = FalscheDB()
    entry = await _einrichten(hass, db)
    hass.states.async_set("sensor.zaehler_kwh", "12", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.wind", "200", {"device_class": "wind_direction"})
    hass.states.async_set("sensor.leistung", "5", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    assert s.erklaeren("sensor.zaehler_kwh")["art"] == "letzter"
    assert s.erklaeren("sensor.wind")["art"] == "letzter"
    assert s.erklaeren("sensor.leistung")["art"] == "mittel"
    # und stimmt mit dem überein, was tatsächlich geschrieben wird
    await _liefern(hass, entry)
    assert db.register["sensor.zaehler_kwh"][1] == "letzter"


# ---------------------------------------------- Befund 4: Art aus der UI ins Logbuch

async def test_art_aus_ui_ins_logbuch_nur_bei_wechsel(hass: HomeAssistant) -> None:
    db = FalscheDB()
    db.register.update({"sensor.p": (1, "mittel", "W"), "sensor.q": (2, "letzter", None)})
    entry = await _einrichten(hass, db, art_letzter=["sensor.q"])
    s = entry.runtime_data.schreiber
    lb = LogbuchAttrappe()
    s.logbuch = lb
    # Start: sensor.q steht schon auf letzter -> kein Eintrag; erneutes Anwenden ebenso
    await s._art_uebernehmen()
    assert lb.arten == []
    await s.optionen_anwenden({**s.opt, "art_letzter": ["sensor.q", "sensor.p"]})
    assert lb.arten == [("sensor.p", "mittel", "letzter")]
    await s.optionen_anwenden({**s.opt, "art_letzter": ["sensor.q"], "art_mittel": ["sensor.p"]})
    assert lb.arten[-1] == ("sensor.p", "letzter", "mittel")


async def test_art_listen_als_mengen(hass: HomeAssistant) -> None:
    db = FalscheDB()
    entry = await _einrichten(hass, db, art_letzter=["sensor.x"], art_mittel=["sensor.y"])
    s = entry.runtime_data.schreiber
    assert s._art_fuer("sensor.x", "sensor", "measurement") == "letzter"
    assert s._art_fuer("sensor.y", "sensor", "total_increasing") == "mittel"
    await s.optionen_anwenden({**s.opt, "art_letzter": [], "art_mittel": []})
    assert s._art_fuer("sensor.x", "sensor", "measurement") == "mittel"
    assert s._art_fuer("sensor.y", "sensor", "total_increasing") == "letzter"


# ---------------------------------------------- Befund 5: kein Logbuch-Neustart

async def test_erste_optionsaenderung_startet_logbuch_nicht_neu(hass: HomeAssistant) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
    from test_integration import DATEN

    alt = {k: v for k, v in DEFAULT_OPTIONS.items() if k not in ("logbuch_aktiv", "logbuch_db")}
    alt["startsperre"] = 0
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options=alt, unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    db = FalscheDB()
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    aufrufe = []
    with patch("custom_components.lzs._logbuch_stoppen", side_effect=lambda e: aufrufe.append(e)):
        hass.config_entries.async_update_entry(entry, options={**DEFAULT_OPTIONS, **entry.options, "intervall": 7})
        await hass.async_block_till_done()
    assert aufrufe == []
    assert entry.runtime_data.schreiber.opt["intervall"] == 7
    # ein echter Wechsel startet weiterhin neu
    with patch("custom_components.lzs._logbuch_stoppen", side_effect=lambda e: aufrufe.append(e)), \
            patch("custom_components.lzs._logbuch_starten", side_effect=lambda h, e: None):
        hass.config_entries.async_update_entry(entry, options={**entry.options, "logbuch_db": "anders"})
        await hass.async_block_till_done()
    assert len(aufrufe) == 1


# ---------------------------------------------- Befund 1 und 6: Logbuch-Lebenszyklus

DATEN_LB = Verbindungsdaten("db", 5432, "homeassistant", "u", "p", "lzs_test")


class _Pool:
    def __init__(self, fehler: Exception | None = None, warten: asyncio.Event | None = None) -> None:
        self.fehler = fehler
        self.warten = warten

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self_inner):
                if pool.warten is not None:
                    await pool.warten.wait()
                if pool.fehler:
                    raise pool.fehler
                raise AssertionError("nicht erwartet")

            async def __aexit__(self_inner, *a):
                return False
        return _Ctx()


class _DB:
    geschlossen = 0

    def __init__(self, pool) -> None:
        self.pool = pool

    async def schliessen(self):
        _DB.geschlossen += 1


async def test_schreiben_parallel_nach_fehler_kein_absturz(hass: HomeAssistant) -> None:
    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e1", lambda: set())
    tor = asyncio.Event()
    lb._db = _DB(_Pool(fehler=ConnectionError("weg"), warten=tor))
    lb._offen = [{"zeit": dt_util.utcnow().isoformat(), "entity_id": "sensor.a", "art": "neu",
                  "alt": None, "neu": None, "notiz": None}]
    erster = asyncio.create_task(lb._schreiben())
    zweiter = asyncio.create_task(lb._schreiben())   # wartet am Lock (wie Takt + Stopp)
    await asyncio.sleep(0)
    tor.set()
    await asyncio.gather(erster, zweiter)            # darf nicht werfen
    assert lb._db is None
    assert len(lb._offen) == 1                       # nichts verloren
    # der zweite Aufruf hat nichts mehr versucht (sonst stünde hier ein NoneType-Fehler)
    assert lb.status == "nicht erreichbar: weg"


async def test_verbinden_nach_stoppen_haengt_keinen_pool_an(hass: HomeAssistant) -> None:
    tor = asyncio.Event()
    erzeugt: list = []

    class LangsamDB:
        def __init__(self, daten, quelle):
            self.geschlossen = False
            self.pool = self
            erzeugt.append(self)

        async def verbinden(self):
            await tor.wait()

        async def fetchval(self, *a):
            return True

        async def fetch(self, *a):
            return []

        async def fetchrow(self, *a):
            return {"n": 0, "zuletzt": None}

        async def schliessen(self):
            self.geschlossen = True

    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e2", lambda: set())
    with patch.object(logbuch_mod, "Datenbank", LangsamDB):
        t = asyncio.create_task(lb._verbinden())
        await asyncio.sleep(0)
        await lb.stoppen()
        tor.set()
        await t
    assert lb._db is None
    assert erzeugt and erzeugt[0].geschlossen


# ---------------------------------------------- Befund 7 (niedrig): Tabellen im Schema

async def test_tabellen_pruefung_im_konfigurierten_schema(hass: HomeAssistant) -> None:
    gesehen: list = []

    class DB:
        def __init__(self, daten, quelle):
            self.pool = self

        async def verbinden(self):
            pass

        async def fetchval(self, sql, *args):
            gesehen.append((sql, args))
            return False

        async def schliessen(self):
            pass

    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e3", lambda: set())
    with patch.object(logbuch_mod, "Datenbank", DB):
        await lb._verbinden()
    sql, args = gesehen[0]
    assert args == ("lzs_test",) and "%I.index_logbuch" in sql and "%I.index_stand" in sql
    assert "Tabellen fehlen" in lb.status
