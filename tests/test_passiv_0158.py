"""0.1.58: Ein Beta-Eintrag, der nicht aufzeichnet („Beta aktiv“ aus), fasst nichts Gemeinsames an.

Anlass: Eine Test-HA, die nur exportiert, hängt am selben Schema (und am selben Logbuch) wie die produktive Beta.
Jeder ihrer Starts setzte dort die Sperre der Notfall-API und die Ausnahmen der Ausfall-Liste auf ihre eigenen
Werte, sie meldete Lebenszeichen und führte den Logbuch-Stand mit ihren Entitäten weiter.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import (
    LEBENSZEICHEN_S,
    OPT_BETA_ACTIVE,
    OPT_FEHLER_AUSNAHMEN,
    OPT_NOTFALL_FREI,
)
from custom_components.lzs.einlesen import Einleser, zeitpunkt
from custom_components.lzs.logbuch import NUR_LESEN, WARTET, Logbuch
from custom_components.lzs.logik import ART_LETZTER
from custom_components.lzs.schreiber import Schreiber, Zeile
from schreiber_teile import im_schreiber
from test_integration import _einrichten, _liefern
from test_lebenszeichen_0135 import _mit_lebenszeichen, _zurueck
from test_notfall_0154 import DB
from test_pruefung_0124 import DATEN_LB


@pytest.fixture(autouse=True)
def beta():
    with im_schreiber("BETA", True):
        yield


class PassivDB(DB):
    def __init__(self) -> None:
        super().__init__()
        self.ausnahmen: list[list[str]] = []
        self.mit_ausnahmen = self.mit_fehler = True

    async def fehler_ausnahmen_setzen(self, liste):
        self._pruefen()
        self.ausnahmen.append(sorted(liste))
        return len(liste)

    async def fehler_ausnahmen_lesen(self):
        return ["sensor.von_der_beta"]


_FEHLER = {"fehler_entitaeten": True}


async def _optionen(hass, entry, **neu) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **neu})
    await hass.async_block_till_done()
    await _liefern(hass, entry)


async def test_passiver_start_aendert_nichts_gemeinsames(hass: HomeAssistant) -> None:
    db = PassivDB()
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: []})
    s = entry.runtime_data.schreiber
    assert s.passiv
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.notfall == [] and db.ausnahmen == [] and lz == []
    assert "zeichnet nicht auf" in s.stats["notfall_api"]
    assert "zeichnet nicht auf" in s.stats["fehler_ausnahmen_db"]


async def test_ausdrueckliche_aenderung_geht_trotzdem(hass: HomeAssistant) -> None:
    """Wer im passiven Eintrag selbst freigibt oder Ausnahmen setzt, will genau das."""
    db = PassivDB()
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: []})
    await _liefern(hass, entry)
    await _optionen(hass, entry, **{OPT_NOTFALL_FREI: True})
    assert db.notfall == [True] and db.ausnahmen == []
    await _optionen(hass, entry, **{OPT_FEHLER_AUSNAHMEN: ["sensor.x"]})
    assert db.notfall == [True] and db.ausnahmen == [["sensor.x"]]
    # eine andere Änderung wiederholt nichts
    await _optionen(hass, entry, intervall=7)
    assert db.notfall == [True] and db.ausnahmen == [["sensor.x"]]


async def test_passiv_uebernimmt_die_ausnahmen_nur(hass: HomeAssistant) -> None:
    """Noch nie gesetzt: Vorgaben aus der DB lesen, aber nicht zurückschreiben."""
    db = PassivDB()
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: None})
    for _ in range(3):
        await _liefern(hass, entry)
    assert entry.options[OPT_FEHLER_AUSNAHMEN] == ["sensor.von_der_beta"] and db.ausnahmen == []


async def test_aenderung_ueberlebt_einen_fehlversuch(hass: HomeAssistant) -> None:
    db = PassivDB()
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: []})
    await _liefern(hass, entry)
    db.notfall_kaputt = 1
    await _optionen(hass, entry, **{OPT_NOTFALL_FREI: True})
    assert db.notfall == []
    s = entry.runtime_data.schreiber
    s._notfall_naechster = None
    await _liefern(hass, entry)
    assert db.notfall == [True]


async def test_einschalten_holt_alles_nach(hass: HomeAssistant) -> None:
    db = PassivDB()
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: ["sensor.y"]})
    s = entry.runtime_data.schreiber
    await _liefern(hass, entry)
    db.ausfall = True               # Fehler vor dem Einschalten: die Uhr steht dann noch auf vorhin
    s._lebend_bis = dt_util.utcnow() - timedelta(hours=1)
    s._fehler_in_folge = 1
    await _liefern(hass, entry)
    db.ausfall = False
    s._fehler_in_folge = 0
    vorher = dt_util.utcnow()
    await _optionen(hass, entry, **{OPT_BETA_ACTIVE: True})
    assert not s.passiv
    assert db.notfall == [False] and db.ausnahmen == [["sensor.y"]]
    await _liefern(hass, entry)
    if s._lebenszeichen_zuletzt is not None:
        _zurueck(s, LEBENSZEICHEN_S + 1)
    await _liefern(hass, entry)
    assert lz and lz[0][0] >= vorher     # die Zeit ohne Aufzeichnung gilt nicht als lückenlos


def _ausfall(db: PassivDB, eid: str) -> None:
    """In der DB steht ein offener Ausfall der anderen HA."""
    letzte = db.letzte_werte_laden

    async def mit_ausfall():
        return {**await letzte(), eid + "#f1g": (dt_util.utcnow() - timedelta(hours=2), 2.0, None, None)}

    db.letzte_werte_laden = mit_ausfall


async def test_passiv_schliesst_keine_fremden_ausfaelle(hass: HomeAssistant) -> None:
    db = PassivDB()
    _ausfall(db, "sensor.a")
    hass.states.async_set("sensor.a", "unavailable")
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: []})
    await _liefern(hass, entry)
    hass.states.async_set("sensor.a", "5")                  # dieselbe Entität ist auf dieser HA gültig
    await hass.async_block_till_done()
    await _optionen(hass, entry, intervall=7)               # irgendeine Einstellung
    hass.states.async_remove("sensor.a")                    # und verschwindet hier
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.messung == [] and entry.runtime_data.schreiber.puffer == []


async def test_einschalten_gleicht_den_stand_ab(hass: HomeAssistant) -> None:
    """Wie beim HA-Start: gültige Entität schließt ihren offenen Ausfall, eine ungültige wird ab jetzt einer."""
    db = PassivDB()
    _ausfall(db, "sensor.a")
    hass.states.async_set("sensor.a", "5")
    hass.states.async_set("sensor.b", "unavailable")
    entry = await _einrichten(hass, db, beta_modus="durchgehend", **_FEHLER,
                              **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: []})
    await _liefern(hass, entry)
    vorher = dt_util.utcnow()
    assert db.messung == []
    await _optionen(hass, entry, **{OPT_BETA_ACTIVE: True})
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(5.0, None)]
    assert db.werte("sensor.a#f1g") == [(0.0, None)]
    assert db.werte("sensor.b#f1g") == [(2.0, None)]
    nr = {v[0]: k for k, v in entry.runtime_data.schreiber._register.items()}
    zeit = [z[0] for z in db.messung if nr[z[1]] == "sensor.b#f1g"]
    assert zeit and zeit[0] >= vorher


async def test_arten_erst_mit_aufzeichnung(hass: HomeAssistant, monkeypatch) -> None:
    rufe = []

    async def merken(self):
        rufe.append(1)

    monkeypatch.setattr(Schreiber, "_art_uebernehmen", merken)
    entry = await _einrichten(hass, PassivDB(), **{OPT_BETA_ACTIVE: False})
    assert rufe == []
    await _optionen(hass, entry, **{OPT_BETA_ACTIVE: True})
    assert rufe == [1]


async def test_stabile_fassung_ist_nie_passiv(hass: HomeAssistant) -> None:
    with im_schreiber("BETA", False):
        db = PassivDB()
        entry = await _einrichten(hass, db, **{OPT_BETA_ACTIVE: False})
        await _liefern(hass, entry)
        assert not entry.runtime_data.schreiber.passiv
        assert db.notfall == [False]


# ------------------------------------------------------------------ Logbuch

class _Pool:
    def __init__(self, stand) -> None:
        self.stand, self.geschrieben, self.gelesen = stand, [], 0

    def acquire(self):
        pool = self

        class _Con:
            def transaction(self):
                return _Kontext(None)

            async def executemany(self, sql, daten):
                pool.geschrieben.extend((sql, d) for d in daten)

            async def execute(self, sql, *a):
                pool.geschrieben.append((sql, a))

        return _Kontext(_Con())

    async def fetch(self, sql):
        self.gelesen += 1
        return [{"entity_id": e, **m} for e, m in self.stand.items()]

    async def fetchrow(self, sql):
        return {"n": 0, "zuletzt": None}


class _Kontext:
    def __init__(self, wert) -> None:
        self.wert = wert

    async def __aenter__(self):
        return self.wert

    async def __aexit__(self, *a):
        return False


KWH = {"einheit": "kWh", "device_class": "energy", "state_class": "total_increasing"}
W = {"einheit": "W", "device_class": "power", "state_class": "measurement"}


def _logbuch(hass, pool, passiv) -> Logbuch:
    async def zu():
        return None

    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "e9", lambda: {"sensor.a", "sensor.b", "sensor.neu"},
                 lambda: passiv["an"])
    lb._db = SimpleNamespace(pool=pool, schliessen=zu)
    lb._stand = dict(pool.stand)
    return lb


async def test_logbuch_passiv_liest_nur(hass: HomeAssistant, monkeypatch) -> None:
    pool = _Pool({"sensor.a": KWH, "sensor.b": KWH})
    passiv = {"an": True}
    lb = _logbuch(hass, pool, passiv)
    monkeypatch.setattr(lb, "_eingeschwungen", lambda: True)
    # dieselbe entity_id meldet hier etwas anderes, eine zweite wird auf dieser HA entfernt
    hass.states.async_set("sensor.a", "1", {"unit_of_measurement": "W", "state_class": "measurement"})
    lb._registry(SimpleNamespace(data={"action": "remove", "entity_id": "sensor.b"}))
    lb.neu(["sensor.neu"])
    lb.art("sensor.a", "mittel", "letzter")
    await lb._takt()
    await lb._takt()
    assert lb.status == NUR_LESEN
    assert pool.geschrieben == [] and lb._offen == [] and lb._stand_offen == {}
    assert lb._stand == {"sensor.a": KWH, "sensor.b": KWH}


async def test_logbuch_einschalten_nimmt_den_neuen_stand(hass: HomeAssistant, monkeypatch) -> None:
    """Beim Einschalten gilt der Stand, den der andere Eintrag inzwischen geführt hat – nicht der vom Start."""
    pool = _Pool({"sensor.a": KWH})
    passiv = {"an": True}
    lb = _logbuch(hass, pool, passiv)
    monkeypatch.setattr(lb, "_eingeschwungen", lambda: True)
    hass.states.async_set("sensor.a", "1", {"unit_of_measurement": "W", "device_class": "power",
                                            "state_class": "measurement"})
    await lb._takt()
    pool.stand = {"sensor.a": W}                     # der andere hat den Wechsel schon eingetragen
    passiv["an"] = False
    await lb._takt()
    assert lb._bereit and lb.status == "ok"
    lb._kandidaten["sensor.a"]["seit"] -= timedelta(minutes=5)
    await lb._takt()
    assert lb._kandidaten == {}
    assert not any("index_logbuch" in sql for sql, _d in pool.geschrieben)     # nicht noch einmal eingetragen


async def test_gewoehnlicher_status_ist_keine_warnung(hass: HomeAssistant, caplog) -> None:
    lb = _logbuch(hass, _Pool({}), {"an": True})
    for text in (WARTET, NUR_LESEN, "ok"):
        lb._status(text)
    assert not [r for r in caplog.records if r.levelname == "WARNING" and "Logbuch" in r.getMessage()]
    lb._status("nicht erreichbar: weg")
    assert [r for r in caplog.records if r.levelname == "WARNING" and "Logbuch" in r.getMessage()]


async def test_stand_auffrischen_bei_fehler_bleibt_der_alte(hass: HomeAssistant) -> None:
    pool = _Pool({"sensor.a": KWH})
    lb = _logbuch(hass, pool, {"an": True})

    async def kaputt(sql):
        raise ConnectionError("weg")

    pool.fetch = kaputt
    await lb.stand_auffrischen()
    assert lb._stand == {"sensor.a": KWH}


# ------------------------------------------------------- Abgleich beim Import

T = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _zeile(eid="sensor.a", zeit=T) -> Zeile:
    return Zeile(zeit=zeit, entity_id=eid, wert_num=1.0, wert_text=None, attr_hash=None, attr_json=None,
                 art=ART_LETZTER, einheit=None, zaehler=False)


async def test_ausstehend_kennt_zeilen_in_arbeit(hass: HomeAssistant) -> None:
    entry = await _einrichten(hass, PassivDB(), **{OPT_BETA_ACTIVE: True})
    s = entry.runtime_data.schreiber
    s._in_arbeit = [_zeile()]
    try:
        assert s.ausstehend({"sensor.a"}, T - timedelta(minutes=1), T + timedelta(minutes=1)) == {"sensor.a": {T}}
    finally:
        s._in_arbeit = []


async def test_bestaetigung_zwischen_den_abfragen_ergibt_nichts_doppeltes(hass: HomeAssistant) -> None:
    """Die Lieferung wird genau zwischen den beiden Abfragen bestätigt."""
    class S:
        def __init__(self) -> None:
            self.warten, self.db_zeilen = {"sensor.a": {T}}, set()

        def ausstehend(self, wer, von, bis):
            aus = dict(self.warten)
            self.bestaetigen()
            return aus

        def bestaetigen(self):
            for zeiten in self.warten.values():
                self.db_zeilen |= zeiten
            self.warten = {}

    s = S()

    class D:
        async def roh_zeiten(self, nrn, von, bis):
            aus = [(1, t) for t in s.db_zeilen]
            s.bestaetigen()                    # …oder gleich nach dem Lesen der DB
            await asyncio.sleep(0)
            return aus

    s._register = {"sensor.a": (1, ART_LETZTER, None)}
    e = Einleser.__new__(Einleser)
    s.db = D()
    e.s = s
    e.plan = {"zaehler": {"schon_da": 0}}
    aus = await e._ohne_vorhandene([_zeile()], T - timedelta(hours=1), T + timedelta(hours=1))
    assert aus == [] and e.plan["zaehler"]["schon_da"] == 1


@pytest.mark.parametrize(("wert", "text"), [("2026-10-25 02:30:00", "zweimal"), ("2026-03-29 02:30:00", "nicht")])
async def test_zeitumstellung_wird_abgelehnt(hass: HomeAssistant, wert: str, text: str) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    with pytest.raises(ValueError, match=text):
        zeitpunkt(wert)
    assert zeitpunkt("2026-10-25T02:30:00+01:00") == datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc)
    assert zeitpunkt("2026-10-25 03:30:00") == datetime(2026, 10, 25, 2, 30, tzinfo=timezone.utc)



async def test_einschalten_ohne_db_server(hass: HomeAssistant, freezer) -> None:
    """0.1.64: Laufende Ausfälle zählen ab dem Einschalten, auch wenn der db-server erst eine Stunde später da ist."""
    db = PassivDB()
    entry = await _einrichten(hass, db, **_FEHLER, **{OPT_BETA_ACTIVE: False, OPT_FEHLER_AUSNAHMEN: []}, beta_modus="durchgehend",
                              nie_senden=["sensor.nie"])
    s = entry.runtime_data.schreiber
    for e in ("sensor.a", "sensor.nie"):
        hass.states.async_set(e, "1")
        hass.states.async_set(e, "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.ausfall = True
    freezer.tick(timedelta(minutes=10))
    ein = dt_util.utcnow()
    await _optionen(hass, entry, **{OPT_BETA_ACTIVE: True})
    freezer.tick(timedelta(hours=1))
    db.ausfall = False
    s._naechster_versuch = None
    for _ in range(3):
        await _liefern(hass, entry)
    nr = db.nr("sensor.a#f1g")
    assert [(r[0], r[2]) for r in db.messung if r[1] == nr] == [(ein, 2.0)]
    assert "sensor.nie#f1g" not in db.register
