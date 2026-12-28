"""0.1.45: Import aus dem HA-Recorder – mit echtem Recorder (SQLite) und nachgebildetem db-server.

Den SQL-Teil (archiv_importieren, import_grenzen, Job) prüft sql/996_selbsttest_016.sql gegen TimescaleDB.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DOMAIN
from custom_components.lzs.logik import fehler_entitaet
from schreiber_teile import im_schreiber
from test_integration import FalscheDB, _einrichten

H = timedelta(hours=1)


class ImportDB(FalscheDB):
    """FalscheDB plus die Import-Aufrufe (Regeln wie SQL 016)."""

    mit_fehler = True
    verschluesselt = False
    version_server = 16

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.version = 16
        self.start_neu = None
        self.geloescht = None
        self.archiv: dict[tuple[int, object], tuple] = {}
        self.verbunden = True
        self.abgelehnt = 0          # Archiv-Stunden, die SQL 016 ablehnen würde (dürfen nie kommen)
        self.liefern_fehler = 0     # so viele Lieferungen scheitern mit Verbindungsfehler
        self.grenzen_fehler = 0     # so viele import_grenzen-Aufrufe scheitern (nach dem Planen)
        self.grenzen_aufrufe = 0
        self.liefer_von: list = []

    async def liefern(self, lief):
        if self.liefern_fehler > 0 and lief.zeilen:
            self.liefern_fehler -= 1
            raise ConnectionError("Verbindung weg")
        r = await super().liefern(lief)
        self.liefer_von.append((lief.von, {nr for _z, nr, *_x in lief.datensaetze}))
        return r

    @property
    def mit_import(self) -> bool:
        return self.version >= 16

    async def import_grenzen(self):
        self._pruefen()
        self.grenzen_aufrufe += 1
        if self.grenzen_aufrufe > 1 and self.grenzen_fehler > 0:
            self.grenzen_fehler -= 1
            raise ConnectionError("db-server kurz weg")
        return self.start_neu, self.geloescht

    async def roh_zeiten(self, nummern, von, bis):
        self._pruefen()
        return [(r[1], r[0]) for r in self.messung if r[1] in nummern and von <= r[0] < bis]

    async def roh_entitaeten(self, nummern, von, bis):
        self._pruefen()
        return sorted({r[1] for r in self.messung if r[1] in nummern and von <= r[0] < bis})

    async def archiv_importieren(self, zeilen, quelle):
        self._pruefen()
        nrs = {v[0] for v in self.register.values()}
        neu = 0
        for nr, h, su, an, le, lt in zeilen:
            if h.minute or h.second or h.microsecond or self.start_neu is None or h + H > self.start_neu:
                self.abgelehnt += 1
                continue
            if nr not in nrs or (su is None and le is None and lt is None):
                self.abgelehnt += 1
                continue
            if (nr, h) in self.archiv:
                continue
            self.archiv[(nr, h)] = (su, an, le, lt, quelle)
            neu += 1
        return neu

    async def import_bestand(self, nummern, von, bis):
        roh = sum(1 for r in self.messung if r[1] in nummern and von <= r[0] < bis)
        return roh, sum(1 for (nr, h) in self.archiv if nr in nummern and von <= h < bis)

    def zeilen(self, eid):
        nr = self.nr(eid)
        return sorted((r[0], r[2], r[3]) for r in self.messung if r[1] == nr)


@pytest.fixture
def db():
    return ImportDB()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Recorder vor hass einrichten (sonst lehnt recorder_db_url ab), dann eigene Integrationen."""
    yield


def _setze(hass: HomeAssistant, eid: str, state: str, t, attrs=None) -> None:
    hass.states.async_set(eid, state, attrs or {}, timestamp=t.timestamp())


async def _import(hass, entry, **angaben):
    antwort = await hass.services.async_call(DOMAIN, "import_starten", angaben, blocking=True, return_response=True)
    await entry.runtime_data.einleser._task
    # aktuelle Werte stehen als Startbestand im Puffer (der Import überspringt sie): ausliefern
    await entry.runtime_data.schreiber.leeren()
    return antwort


def _basis(stunden_zurueck: float = 30):
    jetzt = dt_util.utcnow()
    return (jetzt - timedelta(hours=stunden_zurueck)).replace(minute=0, second=0, microsecond=0)


# --------------------------------------------------------------- Rohzone

async def test_rohimport_genau_einmal(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    w = {"unit_of_measurement": "W", "state_class": "measurement"}
    _setze(hass, "sensor.a", "1", t0, w)
    _setze(hass, "sensor.a", "2", t0 + H, w)
    _setze(hass, "sensor.a", "2", t0 + H + timedelta(minutes=1), {**w, "x": 1})   # nur Attribute
    _setze(hass, "sensor.a", "unavailable", t0 + 3 * H, w)
    _setze(hass, "sensor.a", "3", t0 + 5 * H, w)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    vorher = len(db.messung)   # Startbestand (aktueller Wert) aus dem Betrieb

    v = await hass.services.async_call(DOMAIN, "import_vorschau", {"zeitraum": "seit", "von": t0 - H},
                                       blocking=True, return_response=True)
    assert v["entitaeten"] >= 1 and v["rohzone_zustaende"] >= 5
    assert len(db.messung) == vorher, "Vorschau schreibt nichts"

    await _import(hass, entry, zeitraum="seit", von=t0 - H)
    # der aktuelle Wert steht als Startbestand noch im Puffer: zählt als vorhanden, nicht doppelt
    await entry.runtime_data.schreiber.leeren()
    z = db.zeilen("sensor.a")
    assert [(t, n) for t, n, _ in z] == [(t0, 1.0), (t0 + H, 2.0), (t0 + 5 * H, 3.0)], z
    f = db.zeilen(fehler_entitaet("sensor.a"))
    assert [(t, n) for t, n, _ in f] == [(t0 + 3 * H, 2.0), (t0 + 5 * H, 0.0)]
    stand = entry.runtime_data.einleser.stand
    assert stand["zustand"] == "fertig" and stand["fortschritt"] == 100.0
    assert stand["nur_attribute"] == 1 and stand["verworfen_ungueltig"] == 1

    # zweiter Lauf: alles schon da
    n = len(db.messung)
    await _import(hass, entry, zeitraum="seit", von=t0 - H)
    assert len(db.messung) == n
    assert entry.runtime_data.einleser.stand["schon_da"] >= 5


async def test_fenstergrenze_kein_verlust_kein_doppel(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Zustände genau auf einer Fenstergrenze (2 h) landen genau einmal."""
    t0 = _basis(40)
    for i in range(10):
        _setze(hass, "sensor.g", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 10 * H, filter="nur_auswahl",
                  auswahl=["sensor.g"])
    assert [n for _t, n, _x in db.zeilen("sensor.g")] == [float(i) for i in range(10)]


async def test_ausstehende_zeilen_nicht_doppelt(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Zeilen im Puffer (noch nicht in der DB, hier der Startbestand) zählen als vorhanden."""
    t0 = _basis()
    _setze(hass, "sensor.q", "5", t0)
    _setze(hass, "sensor.q", "6", t0 + H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    assert [(z.entity_id, z.zeit) for z in s.puffer if z.entity_id == "sensor.q"] == [("sensor.q", t0 + H)]
    await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "seit", "von": t0 - H, "filter": "nur_auswahl",
                                                              "auswahl": ["sensor.q"]}, blocking=True, return_response=True)
    await entry.runtime_data.einleser._task
    assert [n for _t, n, _x in db.zeilen("sensor.q")] == [5.0]
    assert entry.runtime_data.einleser.stand["schon_da"] == 1
    await s.leeren()
    assert [n for _t, n, _x in db.zeilen("sensor.q")] == [5.0, 6.0]


async def test_filter_regeln_und_nie_senden(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    for eid in ("sensor.gas_1", "sensor.gas_2", "sensor.strom"):
        _setze(hass, eid, "1", t0)
        _setze(hass, eid, "2", t0 + 2 * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, nie_senden=["sensor.gas_2"])
    await _import(hass, entry, zeitraum="seit", von=t0 - H, filter="nur_auswahl", auswahl=["sensor.gas*"])
    nrs = {r[1] for r in db.messung if r[0] < t0 + H}
    assert db.register.get("sensor.gas_1") and db.nr("sensor.gas_1") in nrs
    assert "sensor.gas_2" not in db.register or db.nr("sensor.gas_2") not in nrs
    assert "sensor.strom" not in db.register or db.nr("sensor.strom") not in nrs
    # ohne "Nie senden beachten" kommt auch gas_2
    await _import(hass, entry, zeitraum="seit", von=t0 - H, filter="nur_auswahl", auswahl=["sensor.gas*"],
                  nie_beachten=False)
    assert db.nr("sensor.gas_2") in {r[1] for r in db.messung if r[0] < t0 + H}


async def test_ausschluss_und_eigene(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    _setze(hass, "sensor.x1", "1", t0)
    _setze(hass, "sensor.x2", "1", t0)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    v = await hass.services.async_call(DOMAIN, "import_vorschau",
                                       {"zeitraum": "seit", "von": t0 - H, "filter": "alle", "ausschluss": ["sensor.x2"]},
                                       blocking=True, return_response=True)
    liste = v["entitaeten_liste"]
    assert "sensor.x1" in liste and "sensor.x2" not in liste
    assert not any(e.startswith("sensor.langzeitspeicher") for e in liste), "eigene Entitäten nie"


# --------------------------------------------------------------- Zonen / Archiv

async def test_zonen_archiv_gesperrt_roh(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    jetzt = dt_util.utcnow()
    db.start_neu = jetzt - timedelta(days=20)
    t_arch = (jetzt - timedelta(days=25)).replace(minute=0, second=0, microsecond=0)
    t_gesp = jetzt - timedelta(days=12)
    t_roh = jetzt - timedelta(days=2)
    for i, v in enumerate(("10", "20", "30")):
        _setze(hass, "sensor.z", v, t_arch + i * timedelta(minutes=20))   # eine Stunde: Mittel 20, letzter 30
    _setze(hass, "sensor.z", "40", t_arch + 2 * H)
    _setze(hass, "sensor.z", "50", t_gesp)
    _setze(hass, "sensor.z", "60", t_roh)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    v = await hass.services.async_call(DOMAIN, "import_vorschau", {"zeitraum": "seit", "von": jetzt - timedelta(days=30),
                                                                   "quelle": "zustaende"},
                                       blocking=True, return_response=True)
    assert [z["art"] for z in v["zonen"]] == ["archiv", "gesperrt", "roh"]
    await _import(hass, entry, zeitraum="seit", von=jetzt - timedelta(days=30), quelle="zustaende")
    nr = db.nr("sensor.z")
    assert db.archiv[(nr, t_arch)][:3] == (60.0, 3, 30.0)
    assert db.archiv[(nr, t_arch + 2 * H)][:3] == (40.0, 1, 40.0)
    assert not any(h >= db.start_neu for (_n, h) in db.archiv)
    assert db.abgelehnt == 0, "nichts aus der gesperrten Zone ans Archiv geschickt"
    zeiten = [t for t, _n, _x in db.zeilen("sensor.z")]
    assert t_gesp not in zeiten, "gesperrte Zone nie als Rohdaten"
    assert t_roh in zeiten
    assert not any(t < jetzt - timedelta(days=8) for t in zeiten)


async def test_archiv_ohne_sql016_uebersprungen(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    db.version = 15
    jetzt = dt_util.utcnow()
    db.start_neu = jetzt - timedelta(days=20)
    _setze(hass, "sensor.y", "1", jetzt - timedelta(days=25))
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    await _import(hass, entry, zeitraum="seit", von=jetzt - timedelta(days=30), quelle="zustaende")
    assert db.archiv == {}
    st = entry.runtime_data.einleser.stand
    assert st["zustand"] == "fertig" and any("016" in h for h in st["hinweise"])


async def test_archiv_aus_statistik(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics

    jetzt = dt_util.utcnow()
    db.start_neu = jetzt - timedelta(days=5)
    h0 = (jetzt - timedelta(days=60)).replace(minute=0, second=0, microsecond=0)
    meta = {"source": "recorder", "statistic_id": "sensor.zaehler", "unit_of_measurement": "kWh",
            "has_sum": True, "mean_type": StatisticMeanType.NONE, "name": None, "unit_class": "energy"}
    async_import_statistics(hass, meta, [{"start": h0 + i * H, "state": 100.0 + i, "sum": float(i)} for i in range(3)])
    _setze(hass, "sensor.zaehler", "200", jetzt - timedelta(hours=1),
           {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    v = await hass.services.async_call(DOMAIN, "import_vorschau", {"zeitraum": "seit", "von": h0 - H, "quelle": "statistik",
                                                                   "filter": "nur_auswahl", "auswahl": ["sensor.zaehler"]},
                                       blocking=True, return_response=True)
    assert v["recorder_statistik_stunden"] == 3 and v["entitaeten"] == 1
    await _import(hass, entry, zeitraum="seit", von=h0 - H, quelle="statistik", filter="nur_auswahl",
                  auswahl=["sensor.zaehler"])
    nr = db.nr("sensor.zaehler")
    assert [db.archiv[(nr, h0 + i * H)][:3] for i in range(3)] == [(100.0 + i, 1, 100.0 + i) for i in range(3)]
    assert db.register["sensor.zaehler"][1] == "letzter"


# --------------------------------------------------------------- Steuerung

async def test_abbrechen_und_fortsetzen(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis(48)
    for i in range(24):
        _setze(hass, "sensor.f", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    with patch("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0.05):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "von_bis", "von": t0, "bis": t0 + 24 * H,
                                                                  "filter": "nur_auswahl", "auswahl": ["sensor.f"]},
                                       blocking=True, return_response=True)
        while ein.plan["zaehler"]["fenster"] < 2:
            await asyncio.sleep(0.01)
        # Entladen mitten im Lauf: Stand bleibt "laeuft", nach dem Neueinrichten geht es weiter
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        teil = len(db.zeilen("sensor.f"))
        assert 0 < teil < 24
        with patch("custom_components.lzs.Datenbank", return_value=db):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        ein = entry.runtime_data.einleser
        assert ein.laeuft
        await ein._task
    await entry.runtime_data.schreiber.leeren()
    assert [n for t, n, _x in db.zeilen("sensor.f") if t < t0 + 24 * H] == [float(i) for i in range(24)]
    assert ein.stand["zustand"] == "fertig"

    # Abbrechen: Stand abgebrochen, kein Fortsetzen
    with patch("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0.2):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "von_bis", "von": t0, "bis": t0 + 24 * H,
                                                                  "filter": "nur_auswahl", "auswahl": ["sensor.f"]},
                                       blocking=True, return_response=True)
        r = await hass.services.async_call(DOMAIN, "import_abbrechen", {}, blocking=True, return_response=True)
    assert r == {"abgebrochen": True}
    assert ein.stand["zustand"] == "abgebrochen" and not ein.laeuft


async def test_zweiter_start_abgelehnt_und_ungueltige_angaben(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis(48)
    for i in range(24):
        _setze(hass, "sensor.f", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "import_vorschau", {"zeitraum": "von_bis", "von": t0},
                                       blocking=True, return_response=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "import_vorschau", {"zeitraum": "seit", "von": t0 + 100 * H},
                                       blocking=True, return_response=True)
    with patch("custom_components.lzs.einlesen.IMPORT_PAUSE_S", 0.2):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "seit", "von": t0},
                                       blocking=True, return_response=True)
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "seit", "von": t0},
                                           blocking=True, return_response=True)
        await entry.runtime_data.einleser.abbrechen()


async def test_db_weg_wartet_und_macht_weiter(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    for i in range(6):
        _setze(hass, "sensor.w", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    # Planen braucht den db-server: bei Ausfall gleich abgelehnt (verständliche Meldung, kein roher Fehler)
    db.ausfall = True
    with pytest.raises(HomeAssistantError, match="Import .starten. nicht möglich: ConnectionError"):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "von_bis", "von": t0, "bis": t0 + 6 * H,
                                                                  "filter": "nur_auswahl", "auswahl": ["sensor.w"]},
                                       blocking=True, return_response=True)
    db.ausfall = False
    with patch("custom_components.lzs.einlesen.IMPORT_WARTEN_S", 0.05):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "von_bis", "von": t0, "bis": t0 + 6 * H,
                                                                  "filter": "nur_auswahl", "auswahl": ["sensor.w"]},
                                       blocking=True, return_response=True)
        db.ausfall = True
        await asyncio.sleep(0.3)
        assert ein.laeuft and ein.stand["zustand"] == "wartet"
        db.ausfall = False
        await ein._task
    await entry.runtime_data.schreiber.leeren()
    assert [n for t, n, _x in db.zeilen("sensor.w") if t < t0 + 6 * H] == [float(i) for i in range(6)]


async def test_datenfehler_nur_betroffene_zeilen(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    for i in range(6):
        _setze(hass, "sensor.d", str(i), t0 + i * 10 * timedelta(minutes=1))
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    db.fehler_werte = {3.0}
    await _import(hass, entry, zeitraum="seit", von=t0 - H, filter="nur_auswahl", auswahl=["sensor.d"])
    assert [n for t, n, _x in db.zeilen("sensor.d") if t < t0 + H] == [0.0, 1.0, 2.0, 4.0, 5.0]
    assert entry.runtime_data.einleser.stand["verworfen_datenfehler"] == 1


async def test_wiederholung_mit_dem_stand_von_vorher(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Scheitert die Lieferung eines Fensters, wird es mit dem Stand von vorher wiederholt –
    sonst gälte der erste Wert (gleich dem letzten des gescheiterten Versuchs) als unverändert."""
    t0 = _basis()
    m = timedelta(minutes=20)
    for i, v in enumerate(("1", "2", "1")):
        _setze(hass, "sensor.r", v, t0 + i * m)
    _setze(hass, "sensor.r", "9", t0 + 5 * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    db.liefern_fehler = 1
    with patch("custom_components.lzs.einlesen.IMPORT_WARTEN_S", 0.01):
        await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl",
                      auswahl=["sensor.r"])
    assert [n for t, n, _x in db.zeilen("sensor.r") if t < t0 + H] == [1.0, 2.0, 1.0]


async def test_db_kurz_weg_bei_grenzen_kein_abbruch(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    for i in range(4):
        _setze(hass, "sensor.k", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    db.grenzen_fehler = 2
    with patch("custom_components.lzs.einlesen.IMPORT_WARTEN_S", 0.01):
        await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 4 * H, filter="nur_auswahl",
                      auswahl=["sensor.k"])
    assert entry.runtime_data.einleser.stand["zustand"] == "fertig"
    assert [n for t, n, _x in db.zeilen("sensor.k") if t < t0 + 4 * H] == [0.0, 1.0, 2.0, 3.0]


async def test_fortsetzen_nach_langer_pause_kein_zu_alter_rohimport(recorder_mock, hass: HomeAssistant,
                                                                    db: ImportDB) -> None:
    """Ein Plan von vor Tagen: Rohfenster, die inzwischen älter als 8 Tage sind, werden übersprungen."""
    jetzt = dt_util.utcnow()
    alt = (jetzt - timedelta(days=9)).replace(minute=0, second=0, microsecond=0)
    for i in range(3):
        _setze(hass, "sensor.p", str(i), alt + i * H)
    _setze(hass, "sensor.p", "7", jetzt - timedelta(days=7, hours=-1))
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    from custom_components.lzs.einlesen_logik import FILTER_NUR_AUSWAHL
    from custom_components.lzs.einlesen import angaben_pruefen
    plan = await ein.planen(angaben_pruefen({"zeitraum": "von_bis", "von": jetzt - timedelta(days=7),
                                             "bis": jetzt, "filter": FILTER_NUR_AUSWAHL, "auswahl": ["sensor.p"]}))
    # so, als wäre der Plan vor zwei Tagen erstellt und HA dann lange aus gewesen
    plan["zonen"] = [{"art": "roh", "von": (alt - H).isoformat(), "bis": jetzt.isoformat()}]
    plan.update(stand={"zone": 0, "gruppe": 0, "ab": None, "strom": {}}, zustand="laeuft",
                zaehler={k: 0 for k in ("roh_zeilen", "fehler_zeilen", "archiv_stunden", "schon_da", "archiv_schon_da",
                                        "verworfen_datenfehler", "verworfen_ungueltig", "gesperrt", "nur_attribute",
                                        "zu_alt_uebersprungen", "fenster")})
    await ein._store.async_save(plan)
    await ein.fortsetzen()
    await ein._task
    await entry.runtime_data.schreiber.leeren()
    zeiten = [t for t, _n, _x in db.zeilen("sensor.p")]
    assert not any(t < jetzt - timedelta(days=8) for t in zeiten), zeiten
    assert ein.stand["zu_alt_uebersprungen"] > 0 and ein.stand["zustand"] == "fertig"


async def test_startsperre_frueherer_laeufe(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Ungültig beim HA-Start eines früheren Laufs: kein Ausfall (wie die Startsperre im Betrieb);
    bleibt ein Sensor über das Sperrende hinaus ungültig, zählt der Ausfall ab dem Sperrende."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.db_schema import RecorderRuns
    from homeassistant.components.recorder.util import session_scope

    t0 = _basis()
    lauf = t0 + 2 * H

    def lauf_eintragen() -> None:
        with session_scope(hass=hass) as s:
            s.add(RecorderRuns(start=lauf, end=lauf + 3 * H, created=lauf))

    await get_instance(hass).async_add_executor_job(lauf_eintragen)
    _setze(hass, "sensor.kurz", "1", t0)
    _setze(hass, "sensor.kurz", "unavailable", lauf + timedelta(seconds=30))
    _setze(hass, "sensor.kurz", "1", lauf + timedelta(seconds=90))
    _setze(hass, "sensor.lang", "1", t0)
    _setze(hass, "sensor.lang", "unavailable", lauf + timedelta(seconds=30))
    _setze(hass, "sensor.lang", "2", lauf + 2 * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, fehler_entitaeten=True, startsperre=60, ungueltig_modus="null")
    await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 6 * H, filter="nur_auswahl",
                  auswahl=["sensor.kurz", "sensor.lang"])
    sperrende = lauf + timedelta(minutes=5, seconds=60)   # ohne Start-Ereignis: 5 min Hochlauf + Startsperre
    assert fehler_entitaet("sensor.kurz") not in db.register or db.zeilen(fehler_entitaet("sensor.kurz")) == []
    assert [(t, n) for t, n, _x in db.zeilen(fehler_entitaet("sensor.lang"))] == [(sperrende, 2.0), (lauf + 2 * H, 0.0)]
    assert [(t, n) for t, n, _x in db.zeilen("sensor.lang") if t < t0 + 6 * H] == [
        (t0, 1.0), (sperrende, None), (lauf + 2 * H, 2.0)]
    assert entry.runtime_data.einleser.stand["verworfen_start"] == 2


async def test_zeit_aussen_gruppen_innen(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Die Lieferungen rücken zeitlich vor (Gruppe für Gruppe je Fenster), statt je Gruppe wieder ab
    dem ältesten Fenster – sonst rechnet der Zeitmittel-Job bei jedem Lauf ab dort neu."""
    t0 = _basis(30)
    for eid in ("sensor.g1", "sensor.g2", "sensor.g3"):
        for i in range(8):
            _setze(hass, eid, str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    db.liefer_von.clear()
    with patch("custom_components.lzs.einlesen.IMPORT_GRUPPE", 1):
        await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 8 * H, filter="nur_auswahl",
                      auswahl=["sensor.g*"])
    von = [v for v, _n in db.liefer_von if v is not None and v < t0 + 8 * H]
    assert len(von) >= 6 and von == sorted(von), von
    for eid in ("sensor.g1", "sensor.g2", "sensor.g3"):
        assert [n for t, n, _x in db.zeilen(eid) if t < t0 + 8 * H] == [float(i) for i in range(8)]


async def test_fortsetzen_mitten_im_fenster(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Unterbrochen nach der ersten Gruppe eines Fensters: weiter mit der zweiten Gruppe, nichts doppelt,
    nichts fehlt (Vorgeschichte je Entität aus dem gespeicherten Stand)."""
    t0 = _basis(30)
    for eid in ("sensor.h1", "sensor.h2"):
        for i, v in enumerate(("1", "2", "2", "3")):   # "2" doppelt: nur Attribute -> zählt nicht
            _setze(hass, eid, v, t0 + i * timedelta(minutes=50), {"i": i})
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    gesehen = []
    orig = ein._roh_fenster

    async def roh_fenster(inst, eids, a, b, z_bis, strom, mit_fehler):
        gesehen.append((eids[0], a, eids[0] in strom))
        await orig(inst, eids, a, b, z_bis, strom, mit_fehler)
        if len(gesehen) == 4:   # Fenster 2: erste Gruppe fertig, zweite geliefert, dann "Neustart"
            raise asyncio.CancelledError

    with patch("custom_components.lzs.einlesen.IMPORT_GRUPPE", 1), patch.object(ein, "_roh_fenster", roh_fenster):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "von_bis", "von": t0, "bis": t0 + 4 * H,
                                                                  "filter": "nur_auswahl", "auswahl": ["sensor.h*"]},
                                       blocking=True, return_response=True)
        with pytest.raises(asyncio.CancelledError):
            await ein._task
    gespeichert = ein._schnappschuss()
    assert gespeichert["zustand"] == "laeuft" and gespeichert["stand"]["gruppe"] == 1
    assert gespeichert["stand"]["ab"] == (t0 + 2 * H).isoformat()
    await ein._store.async_save(gespeichert)
    gesehen.clear()
    with patch("custom_components.lzs.einlesen.IMPORT_GRUPPE", 1), patch.object(ein, "_roh_fenster", roh_fenster):
        await ein.fortsetzen()
        await ein._task
    # weiter mit der zweiten Gruppe im zweiten Fenster, mit ihrer gespeicherten Vorgeschichte
    assert gesehen[0] == ("sensor.h2", t0 + 2 * H, True), gesehen
    await entry.runtime_data.schreiber.leeren()
    for eid in ("sensor.h1", "sensor.h2"):
        assert [n for t, n, _x in db.zeilen(eid) if t < t0 + 4 * H] == [1.0, 2.0, 3.0], eid
    assert ein.stand["zustand"] == "fertig"


async def test_fortsetzen_erst_nach_dem_start(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Ein unterbrochener Import läuft beim Neustart erst weiter, wenn HA fertig gestartet ist."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    t0 = _basis()
    for i in range(3):
        _setze(hass, "sensor.s", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    from custom_components.lzs.einlesen import angaben_pruefen
    plan = await ein.planen(angaben_pruefen({"zeitraum": "von_bis", "von": t0, "bis": t0 + 3 * H,
                                             "filter": "nur_auswahl", "auswahl": ["sensor.s"]}))
    plan.update(stand={"zone": 0, "teil": 0, "ab": None, "gruppe": 0}, zustand="laeuft",
                zaehler={k: 0 for k in ("roh_zeilen", "fehler_zeilen", "archiv_stunden", "schon_da", "archiv_schon_da",
                                        "verworfen_datenfehler", "verworfen_ungueltig", "gesperrt", "nur_attribute",
                                        "zu_alt_uebersprungen", "fenster", "verworfen_start", "nachgeholt")})
    await ein._store.async_save(plan)
    hass.set_state(CoreState.starting)
    await ein.fortsetzen()
    await asyncio.sleep(0.2)
    assert ein.laeuft and ein.stand["zustand"] == "wartet" and ein.plan["zaehler"]["fenster"] == 0, ein.stand
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await ein._task
    assert ein.stand["zustand"] == "fertig" and ein.plan["zaehler"]["fenster"] > 0


async def _wartender_import(hass, db):
    """Unterbrochener Import, der beim Neustart auf den Start von HA wartet."""
    from homeassistant.core import CoreState
    from custom_components.lzs.einlesen import angaben_pruefen

    t0 = _basis()
    for i in range(3):
        _setze(hass, "sensor.s", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    ein = entry.runtime_data.einleser
    plan = await ein.planen(angaben_pruefen({"zeitraum": "von_bis", "von": t0, "bis": t0 + 3 * H,
                                             "filter": "nur_auswahl", "auswahl": ["sensor.s"]}))
    plan.update(stand={"zone": 0, "teil": 0, "ab": None, "gruppe": 0}, zustand="laeuft",
                zaehler={k: 0 for k in ("roh_zeilen", "fehler_zeilen", "archiv_stunden", "schon_da", "archiv_schon_da",
                                        "verworfen_datenfehler", "verworfen_ungueltig", "gesperrt", "nur_attribute",
                                        "zu_alt_uebersprungen", "fenster", "verworfen_start", "nachgeholt")})
    await ein._store.async_save(plan)
    hass.set_state(CoreState.starting)
    return ein


async def test_fortsetzen_nach_dem_start_im_asyncio_debugmodus(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """0.1.48: Das Warten auf den Start von HA wird in der Ereignisschleife beendet, nicht aus einem Thread.

    Vorher: async_at_started(hass, lambda ...) – ein Lambda führt HA in einem Arbeits-Thread aus, und
    asyncio.Event.set() ist dort nicht zulässig. Meist ging es gut. Im asyncio-Debugmodus (HA mit
    debug: true; Testumgebung ab HA 2026.10) brach es mit "Non-thread-safe operation" ab: Der fortgesetzte
    Import blieb für immer auf "wartet: Home Assistant startet noch" stehen und ließ sich auch nicht
    mehr abbrechen (Entladen und Beenden von HA warteten auf ihn).
    Gegenprobe: das Lambda zurückbauen – die Prüfung auf @callback schlägt fehl.
    """
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState, is_callback
    from homeassistant.helpers.start import async_at_started

    ein = await _wartender_import(hass, db)
    with patch("custom_components.lzs.einlesen.async_at_started", wraps=async_at_started) as angemeldet:
        await ein.fortsetzen()
        await asyncio.sleep(0.2)
    assert ein.laeuft and ein.stand["zustand"] == "wartet"
    funktion = angemeldet.call_args[0][1]
    if not (is_callback(funktion) or asyncio.iscoroutinefunction(funktion)):
        await ein.abbrechen()
        hass.set_state(CoreState.running)
        raise AssertionError("Die Funktion für den Start von HA liefe in einem Arbeits-Thread (kein @callback)")
    war = hass.loop.get_debug()
    hass.loop.set_debug(True)
    try:
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await asyncio.wait_for(ein._task, timeout=20)
    finally:
        hass.loop.set_debug(war)
    assert ein.stand["zustand"] == "fertig" and ein.plan["zaehler"]["fenster"] > 0


async def test_abbruch_waehrend_des_wartens_auf_den_start_meldet_ab(recorder_mock, hass: HomeAssistant,
                                                                    db: ImportDB) -> None:
    """0.1.48: Wird der wartende Import abgebrochen, bleibt kein Zuhörer für den Start von HA zurück."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    ein = await _wartender_import(hass, db)
    vorher = hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0)
    await ein.fortsetzen()
    await asyncio.sleep(0.1)
    assert hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0) == vorher + 1
    assert await ein.abbrechen()
    assert hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0) == vorher
    assert ein.stand["zustand"] == "abgebrochen"
    hass.set_state(CoreState.running)


@pytest.mark.parametrize("immer", [False, True])
async def test_beta_nur_mit_test_label(recorder_mock, hass: HomeAssistant, db: ImportDB, immer) -> None:
    """Im Beta-Kanal (Modus nur_label) nimmt der Filter "regeln" nur Entitäten mit dem Test-Label."""
    from homeassistant.helpers import entity_registry as er, label_registry as lr

    t0 = _basis()
    reg = er.async_get(hass)
    lab = lr.async_get(hass).async_create("ltss_test").label_id
    mit = reg.async_get_or_create("sensor", "test", "mit_label", suggested_object_id="mit_label").entity_id
    reg.async_update_entity(mit, labels={lab})
    ohne = reg.async_get_or_create("sensor", "test", "ohne_label", suggested_object_id="ohne_label").entity_id
    for eid in (mit, ohne):
        _setze(hass, eid, "1", t0)
        _setze(hass, eid, "2", t0 + H)
    await async_wait_recording_done(hass)
    with im_schreiber("BETA", True):
        # 0.1.64: „Immer senden“ hebelt das Label nicht aus, wie im laufenden Betrieb
        entry = await _einrichten(hass, db, beta_aktiv=True, beta_modus="nur_label", beta_label=lab,
                                  immer_senden=[ohne] if immer else [])
        v = await hass.services.async_call(DOMAIN, "import_vorschau", {"zeitraum": "seit", "von": t0 - H},
                                           blocking=True, return_response=True)
    assert mit in v["entitaeten_liste"] and ohne not in v["entitaeten_liste"]


async def test_wiederholung_nach_teillieferung_verliert_nichts(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Mehrere Lieferungen in einem Fenster, die zweite scheitert: Bei der Wiederholung ist die erste schon
    da (Abgleich nimmt sie heraus). Die übrigen Zeilen dürfen nicht unter der ID der ersten landen –
    die DB hielte sie sonst für "schon erhalten"."""
    t0 = _basis()
    for i in range(6):
        _setze(hass, "sensor.t", str(i), t0 + i * timedelta(minutes=10))
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)

    aufrufe = []
    orig = db.liefern

    async def liefern(lief):
        aufrufe.append(lief.zeilen)
        if len(aufrufe) == 2:
            raise ConnectionError("weg nach der ersten Lieferung")
        return await orig(lief)

    db.liefern = liefern
    with patch("custom_components.lzs.einlesen.IMPORT_LIEFERUNG_MAX", 2), \
            patch("custom_components.lzs.einlesen.IMPORT_WARTEN_S", 0.01):
        await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + H, filter="nur_auswahl", auswahl=["sensor.t"])
    assert [n for _t, n, _x in db.zeilen("sensor.t")] == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
    st = entry.runtime_data.einleser.stand
    # gescheiterter Versuch zählt nicht doppelt: jede der 6 Zeilen genau einmal (neu oder schon da)
    assert st["roh_zeilen"] + st["schon_da"] == 6, st


async def test_wartet_auf_den_startbestand(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    for i in range(3):
        _setze(hass, "sensor.sb", str(i), t0 + i * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    s, ein = entry.runtime_data.schreiber, entry.runtime_data.einleser
    s._startbestand_offen = True
    with patch("custom_components.lzs.einlesen.IMPORT_WARTEN_S", 0.02):
        await hass.services.async_call(DOMAIN, "import_starten", {"zeitraum": "von_bis", "von": t0, "bis": t0 + 3 * H,
                                                                  "filter": "nur_auswahl", "auswahl": ["sensor.sb"]},
                                       blocking=True, return_response=True)
        await asyncio.sleep(0.2)
        assert ein.stand["zustand"] == "wartet" and "Startbestand" in ein.stand["grund"]
        assert ein.plan["zaehler"]["fenster"] == 0
        s._startbestand_offen = False
        await ein._task
    assert ein.stand["zustand"] == "fertig"


async def test_diagnose_zeigt_import(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    from custom_components.lzs.diagnostics import async_get_config_entry_diagnostics

    t0 = _basis()
    _setze(hass, "sensor.dg", "1", t0)
    _setze(hass, "sensor.dg", "2", t0 + H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    await _import(hass, entry, zeitraum="seit", von=t0 - H, filter="nur_auswahl", auswahl=["sensor.dg"])
    d = await async_get_config_entry_diagnostics(hass, entry)
    assert d["import"]["zustand"] == "fertig" and d["import"]["entitaeten"] == 1
    assert "sensor.dg" not in str(d["import"])


async def test_offener_ausfall_am_importende(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Endet der Import in einem Ausfall: Kam der Sensor danach zurück, wird die 0 nachgetragen; ist er
    noch ungültig, übernimmt der Betrieb den Stand und schließt den Ausfall beim Wiederkehren selbst."""
    t0 = _basis()
    _setze(hass, "sensor.zurueck", "1", t0)
    _setze(hass, "sensor.zurueck", "unavailable", t0 + H)
    _setze(hass, "sensor.zurueck", "2", t0 + 5 * H)            # nach dem Importende
    _setze(hass, "sensor.weg", "1", t0)
    _setze(hass, "sensor.weg", "unavailable", t0 + H)          # bis heute
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    # 0.1.48: Das Ende der Startsperre (Timer mit 0 s) läuft ab HA 2026.10 erst einen Schleifendurchlauf
    # später – abwarten, sonst schreibt es den hier verworfenen Eintrag danach noch einmal
    for _ in range(200):
        if s._sperre_vorbei is not None:
            break
        await asyncio.sleep(0.01)
    # Der Betrieb kennt den Ausfall von sensor.weg nicht (z. B. damals nicht gespeichert); seinen
    # Startbestand-Eintrag vom Einrichten verwerfen
    s.fehler.vergessen("sensor.weg")
    s.puffer = [z for z in s.puffer if z.entity_id != fehler_entitaet("sensor.weg")]
    await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl",
                  auswahl=["sensor.zurueck", "sensor.weg"])
    assert [(t, n) for t, n, _x in db.zeilen(fehler_entitaet("sensor.zurueck"))] == [(t0 + H, 2.0), (t0 + 5 * H, 0.0)]
    assert s.fehler.code("sensor.weg") == 2
    hass.states.async_set("sensor.weg", "7")
    await hass.async_block_till_done()
    await s.leeren()
    assert [(t, n) for t, n, _x in db.zeilen(fehler_entitaet("sensor.weg"))][0] == (t0 + H, 2.0)
    assert [n for _t, n, _x in db.zeilen(fehler_entitaet("sensor.weg"))] == [2.0, 0.0]


async def test_offener_ausfall_schon_geschlossen(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """Hat lzs nach dem Ausfall schon etwas in die Fehler-Entität geschrieben, bleibt sie unangetastet."""
    t0 = _basis()
    _setze(hass, "sensor.z2", "1", t0)
    _setze(hass, "sensor.z2", "unavailable", t0 + H)
    _setze(hass, "sensor.z2", "2", t0 + 5 * H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    fe = fehler_entitaet("sensor.z2")
    nr = (await db.entitaeten_registrieren([(fe, None, "letzter")]))[fe][0]
    entry.runtime_data.schreiber._register[fe] = db.register[fe]
    db.messung.append((t0 + 4 * H, nr, 0.0, None, None))   # vom Betrieb geschrieben
    await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.z2"])
    assert [(t, n) for t, n, _x in db.zeilen(fe)] == [(t0 + H, 2.0), (t0 + 4 * H, 0.0)]


async def test_attribute_nur_bei_auswahl(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    t0 = _basis()
    for eid in ("climate.wz", "sensor.ohne"):
        _setze(hass, eid, "heat", t0, {"soll": 20})
        _setze(hass, eid, "heat", t0 + H, {"soll": 21})      # nur Attribute: nur mit Auswahl ein neuer Satz
        _setze(hass, eid, "off", t0 + 2 * H, {"soll": 21})
    await async_wait_recording_done(hass)
    from custom_components.lzs.const import OPT_ATTR_ENTITIES
    entry = await _einrichten(hass, db, **{OPT_ATTR_ENTITIES: ["climate.wz"]})
    await _import(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl",
                  auswahl=["climate.wz", "sensor.ohne"])
    nr = db.nr("climate.wz")
    # (der letzte Zustand kommt als Startbestand aus dem Betrieb – dort mit Attributen, einmal je Tag)
    mit = sorted((r[0], r[4] is not None) for r in db.messung if r[1] == nr and r[0] < t0 + 2 * H)
    assert mit == [(t0, True), (t0 + H, True)], mit
    nr2 = db.nr("sensor.ohne")
    assert [(r[0], r[4]) for r in db.messung if r[1] == nr2 and r[0] < t0 + 2 * H] == [(t0, None)]


async def test_vorschau_warnt_ohne_recorder(recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """lzs speichert einen Sensor, der Recorder hat für die Zeit nichts (dort ausgeschlossen):
    Die Vorschau sagt es, statt still nichts zu importieren. Text der gesperrten Zone stimmt."""
    from homeassistant.components.recorder import get_instance

    t0 = _basis()
    db.start_neu = dt_util.utcnow() - timedelta(days=30)
    _setze(hass, "sensor.mit", "0", t0 - 15 * 24 * H)   # alt genug für eine gesperrte Zone
    _setze(hass, "sensor.mit", "1", t0)
    _setze(hass, "sensor.mit", "2", t0 + H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    # nur in lzs: zwei Sensoren, einer davon steht außerdem im Ausschluss-Filter des Recorders
    reg = await db.entitaeten_registrieren([("sensor.nur_lzs", None, "mittel"), ("sensor.gefiltert", None, "mittel")])
    entry.runtime_data.schreiber._register.update(reg)
    db.messung.append((t0 + H, reg["sensor.nur_lzs"][0], 5.0, None, None))
    inst = get_instance(hass)
    # 0.1.52: Der Test hing davon ab, dass der Recorder die frischen Zustände noch nicht geschrieben hatte
    # (der Filter des laufenden Recorders lässt sich nachträglich nicht tauschen). Jetzt werden sie nach dem
    # Schreiben aus dem Recorder entfernt, und das wird nachgeprüft.
    hass.states.async_set("sensor.nur_lzs", "5")
    hass.states.async_set("sensor.gefiltert", "6")
    await async_wait_recording_done(hass)
    await hass.services.async_call("recorder", "purge_entities", {
        "entity_id": ["sensor.nur_lzs", "sensor.gefiltert"], "keep_days": 0}, blocking=True)
    await async_wait_recording_done(hass)
    from custom_components.lzs.einlesen import _rec_mit_zustaenden
    assert await inst.async_add_executor_job(
        _rec_mit_zustaenden, hass, ["sensor.mit", "sensor.nur_lzs", "sensor.gefiltert"],
        dt_util.utcnow() + H) == {"sensor.mit"}
    with patch.object(inst, "entity_filter", lambda e: e != "sensor.gefiltert"):
        v = await hass.services.async_call(
            DOMAIN, "import_vorschau",
            {"zeitraum": "seit", "von": t0 - 20 * 24 * H, "filter": "nur_auswahl",
             "auswahl": ["sensor.mit", "sensor.nur_lzs", "sensor.gefiltert"]},
            blocking=True, return_response=True)
    assert v["ohne_recorder_liste"] == ["sensor.gefiltert", "sensor.nur_lzs"] and v["ohne_recorder"] == 2
    # einer steht im Filter, beim anderen ist nur belegt, dass der Recorder nichts hat: vorsichtiger Text
    assert not [h for h in v["hinweise"] if "zeichnet der Recorder nicht auf" in h]
    texte = [h for h in v["hinweise"] if "ohne Zustand im Recorder" in h]
    assert len(texte) == 1 and texte[0].startswith("2 Entität")
    gesperrt = next(z for z in v["zonen"] if z["art"] == "gesperrt")
    assert "gelöscht –" not in gesperrt["grund"] and "älter als 7 Tage" in gesperrt["grund"]


async def test_vorschau_unveraenderter_sensor_ist_kein_recorder_ausschluss(
        recorder_mock, hass: HomeAssistant, db: ImportDB) -> None:
    """0.1.52: Der Recorder schreibt nur Änderungen. Ein Sensor, der seit vor dem Zeitraum unverändert steht,
    hat im Zeitraum keine Zeile – aufgezeichnet wird er trotzdem, es gab nur nichts zu schreiben.
    Vorher meldete die Vorschau ihn als „zeichnet der Recorder nicht auf“."""
    t0 = _basis()
    _setze(hass, "sensor.ruhig", "7", t0 - 72 * H)     # steht seit drei Tagen unverändert
    _setze(hass, "sensor.rege", "1", t0 - 72 * H)
    _setze(hass, "sensor.rege", "2", t0 + H)
    await async_wait_recording_done(hass)
    entry = await _einrichten(hass, db)
    await entry.runtime_data.schreiber.leeren()
    for eid in ("sensor.ruhig", "sensor.rege"):
        db.messung.append((t0 + 2 * H, db.nr(eid), 9.0, None, None))   # lzs hat Werte im Zeitraum
    v = await hass.services.async_call(
        DOMAIN, "import_vorschau",
        {"zeitraum": "von_bis", "von": t0, "bis": t0 + 6 * H, "filter": "nur_auswahl",
         "auswahl": ["sensor.ruhig", "sensor.rege"]},
        blocking=True, return_response=True)
    assert v["ohne_recorder_liste"] == [] and v["ohne_recorder"] == 0, v["hinweise"]
    assert not [h for h in v["hinweise"] if "Recorder" in h and "Entität" in h], v["hinweise"]
