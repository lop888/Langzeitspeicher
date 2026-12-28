"""0.1.63: Der ganze Ablauf des Index-Logbuchs gegen eine nachgebaute Logbuch-Datenbank.

Bisher prüfte das nur der Ende-zu-Ende-Test mit echtem PostgreSQL (tests_extern/e2e). In der normalen Testreihe blieben viele
absichtlich eingebaute Fehler unbemerkt (Mutantentest), sogar ein Logbuch, das sich gar nicht verbindet.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.lzs import logbuch as lbmod
from custom_components.lzs.const import DOMAIN
from custom_components.lzs.logbuch import NUR_LESEN, WARTET, Logbuch

from test_pruefung_0124 import DATEN_LB

START = datetime(2026, 12, 25, 10, 0, tzinfo=lbmod.dt_util.UTC)


class Server:
    """Die Logbuch-Datenbank: Tabellen index_logbuch und index_stand, dazu Störungen."""

    def __init__(self) -> None:
        self.log: list[dict] = []
        self.stand: dict[str, dict] = {}
        self.weg = False                # nicht erreichbar
        self.tabellen = self.mit_ereignis = True
        self.fehler_bei: list[str] = []  # der nächste Aufruf, der das enthält, scheitert (einmal)
        self.verbindungen = self.versuche = 0

    def pruefen(self, sql: str) -> None:
        if self.weg:
            raise ConnectionError("db-server weg")
        for f in self.fehler_bei:
            if f in sql:
                self.fehler_bei.remove(f)
                raise ConnectionError(f"Verbindung reißt bei {f}")


class LogDB:
    """Ersatz für db.Datenbank, nur was das Logbuch benutzt."""
    server: Server

    def __init__(self, daten, quelle) -> None:
        self.daten, self.quelle, self.pool = daten, quelle, None

    async def verbinden(self) -> None:
        self.server.versuche += 1
        self.server.pruefen("verbinden")
        self.server.verbindungen += 1
        self.pool = _Pool(self.server)

    async def schliessen(self) -> None:
        if self.pool is not None:
            self.server.verbindungen -= 1
            self.pool = None


class _Pool:
    def __init__(self, s: Server) -> None:
        self.s = s

    async def fetchval(self, sql, *a):
        self.s.pruefen(sql)
        return self.s.tabellen if "to_regclass" in sql else self.s.mit_ereignis

    async def fetchrow(self, sql):
        self.s.pruefen(sql)
        return {"n": len(self.s.log), "zuletzt": max((z["zeit"] for z in self.s.log), default=None)}

    async def fetch(self, sql):
        self.s.pruefen(sql)
        if "index_stand" in sql:
            return [{"entity_id": k, **v} for k, v in self.s.stand.items()]
        return sorted(self.s.log, key=lambda z: z["zeit"], reverse=True)[:10]

    def acquire(self):
        s = self.s

        class T:
            async def __aenter__(self):
                self.log, self.stand = list(s.log), dict(s.stand)

            async def __aexit__(self, typ, *a):
                if typ is not None:
                    s.log[:], s.stand = self.log, self.stand
                else:
                    try:
                        s.pruefen("COMMIT")
                    except ConnectionError:
                        s.log[:], s.stand = self.log, self.stand
                        raise
                    s.pruefen("NACH-COMMIT")
                return False

        class Con:
            def transaction(self):
                return T()

            async def executemany(self, sql, zeilen):
                s.pruefen(sql)
                for z in zeilen:
                    if "index_stand" in sql:
                        s.stand[z[0]] = dict(zip(("einheit", "device_class", "state_class"), z[1:4]))
                    elif len(z) < 8 or not any(x.get("ereignis") == z[7] for x in s.log):
                        s.log.append(dict(zip(("zeit", "entity_id", "art", "alt", "neu", "notiz", "quelle", "ereignis"), z)))

            async def execute(self, sql, namen):
                s.pruefen(sql)
                for n in namen:
                    s.stand.pop(n, None)

        class Ctx:
            async def __aenter__(self):
                s.pruefen("acquire")
                return Con()

            async def __aexit__(self, typ, *a):
                if typ is None:
                    s.pruefen("RUECKGABE")
                return False
        return Ctx()


class Haus:
    def __init__(self, hass, freezer, server, index) -> None:
        self.hass, self.freezer, self.s, self.index, self.nur_lesen = hass, freezer, server, index, False
        self.lb: Logbuch | None = None

    async def starten(self) -> Logbuch:
        self.lb = Logbuch(self.hass, DATEN_LB, "lzs_logbuch", "e1", lambda: self.index, lambda: self.nur_lesen)
        await self.lb.starten()
        await self.lb._start_task
        return self.lb

    async def zeit(self, s: float) -> None:
        """Zeit vergeht, das Logbuch bekommt jede Minute seinen Takt."""
        while s > 0:
            self.freezer.tick(min(s, 60))
            s -= 60
            await self.lb._takt()

    def setze(self, eid: str, w: str, einheit: str | None = "W", **a) -> None:
        self.hass.states.async_set(eid, w, {**({"unit_of_measurement": einheit} if einheit else {}), **a})

    def arten(self, eid: str | None = None) -> list[tuple]:
        return [(z["entity_id"], z["art"], z["alt"], z["neu"]) for z in self.s.log if eid is None or z["entity_id"] == eid]


@pytest.fixture
async def haus(hass: HomeAssistant, freezer, monkeypatch):
    freezer.move_to(START)
    server = Server()
    monkeypatch.setattr(LogDB, "server", server, raising=False)
    monkeypatch.setattr(lbmod, "Datenbank", LogDB)
    h = Haus(hass, freezer, server, {"sensor.a": 1, "sensor.b": 2})
    yield h
    if h.lb is not None:
        await h.lb.stoppen()


async def test_erster_start_haelt_den_ausgangsstand_fest(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "W", device_class="power", state_class="measurement")
    haus.hass.states.async_set("sensor.b", "unavailable")
    lb = await haus.starten()
    assert lb.status == WARTET and not lb._bereit and haus.s.log == []
    await haus.zeit(120)
    assert not lb._bereit                                              # erst einschwingen lassen
    await haus.zeit(120)
    assert lb._bereit and lb.status == "ok" and lb.stand_geladen
    assert haus.s.stand == {"sensor.a": {"einheit": "W", "device_class": "power", "state_class": "measurement"}}
    assert [(z["entity_id"], z["art"], z["neu"], z["notiz"]) for z in haus.s.log] == [
        ("*", "basis", "1", "Ausgangsstand: 1 Entitäten im Index, 1 noch nicht verfügbar (werden still nachgetragen)")]
    haus.setze("sensor.b", "5", "°C")                                  # kommt später: still nachgetragen
    await haus.zeit(45)
    assert "sensor.b" not in haus.s.stand
    await haus.zeit(60)
    assert haus.s.stand["sensor.b"]["einheit"] == "°C" and len(haus.s.log) == 1 and lb.gesamt == 1 and lb.offen == 0
    assert lb.merkmale("sensor.b") == haus.s.stand["sensor.b"]


async def test_ausgangsstand_nur_einmal(haus: Haus) -> None:
    """Der Eintrag dazu wartet noch, wenn HA neu startet: kein zweiter."""
    haus.setze("sensor.a", "1", "W")
    lb = await haus.starten()
    haus.s.fehler_bei = ["INSERT INTO index_logbuch"] * 9
    await haus.zeit(240)
    assert lb._bereit and lb.offen == 1
    await lb.stoppen()
    haus.s.fehler_bei = []
    await haus.starten()
    await haus.zeit(400)
    assert [z["art"] for z in haus.s.log] == ["basis"] and set(haus.s.stand) == {"sensor.a"}


async def _laeuft(haus: Haus, stand: dict | None = None) -> Logbuch:
    """Ein Logbuch, das es schon länger gibt und bereit ist."""
    haus.s.log.append({"zeit": START - timedelta(days=9), "entity_id": "*", "art": "basis", "alt": None, "neu": "2", "notiz": None, "quelle": DOMAIN})
    haus.s.stand = stand or {"sensor.a": {"einheit": "W", "device_class": None, "state_class": None}, "sensor.b": {"einheit": "W", "device_class": None, "state_class": None}}
    lb = await haus.starten()
    await haus.zeit(300)
    assert lb._bereit and lb.offen == 0
    return lb


async def test_aenderung_waehrend_ha_aus_war(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "kW")
    haus.setze("sensor.b", "1", "W")
    lb = await _laeuft(haus)
    assert haus.arten()[1:] == [("sensor.a", "einheit", "W", "kW")] and haus.s.log[1]["notiz"] == "beim Start erkannt"
    assert haus.s.stand["sensor.a"]["einheit"] == "kW" and lb.letzte[0]["art"] == "einheit"
    assert lb.letzte_aenderung == haus.s.log[1]["zeit"] and lb.gesamt == 2


async def test_aenderung_im_betrieb_zaehlt_erst_wenn_sie_bleibt(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "W")
    lb = await _laeuft(haus)
    haus.setze("sensor.a", "2", "kW")
    await haus.zeit(30)
    haus.setze("sensor.a", "3", "W")                                   # nur kurz: keine Änderung
    await haus.zeit(300)
    assert len(haus.s.log) == 1
    haus.setze("sensor.a", "4", "kW", state_class="measurement")
    t = lbmod.dt_util.utcnow()
    await haus.zeit(30)
    assert len(haus.s.log) == 1 and lb._kandidaten
    await haus.zeit(60)
    assert sorted(haus.arten()[1:]) == [("sensor.a", "einheit", "W", "kW"), ("sensor.a", "state_class", None, "measurement")]
    assert {z["zeit"] for z in haus.s.log[1:]} == {t} and haus.s.log[1]["notiz"] is None      # die Zeit der Änderung
    await haus.zeit(600)
    assert len(haus.s.log) == 3 and not lb._kandidaten


async def test_ausfall_ist_keine_aenderung(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "W")
    await _laeuft(haus)
    haus.hass.states.async_set("sensor.a", "unavailable")
    await haus.zeit(300)
    haus.setze("sensor.a", "1", "W", restored=True, device_class="x")
    await haus.zeit(300)
    assert len(haus.s.log) == 1
    haus.setze("sensor.fremd", "1", "W")                               # nicht im Index
    await haus.zeit(300)
    assert "sensor.fremd" not in haus.s.stand and len(haus.s.log) == 1


async def test_neue_einheit_zuerst_als_unavailable(haus: Haus) -> None:
    """Nach einem Update meldet sich ein Sensor oft erst als „unavailable“, schon mit der neuen Einheit. HA gibt dem ersten Wert
    danach dieselben Attribute – daran allein ist die Änderung nicht zu sehen."""
    haus.setze("sensor.a", "1", "W")
    await _laeuft(haus)
    haus.hass.states.async_set("sensor.a", "unavailable", {"unit_of_measurement": "kW"})
    await haus.zeit(300)
    assert len(haus.s.log) == 1
    alt = haus.hass.states.get("sensor.a")
    haus.hass.states.async_set("sensor.a", "2", {"unit_of_measurement": "kW"})
    assert haus.hass.states.get("sensor.a").attributes is alt.attributes, "sonst prüft der Test nichts"
    await haus.zeit(120)
    assert haus.arten()[1:] == [("sensor.a", "einheit", "W", "kW")]


async def test_neu_aufgenommen_und_art(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "W")
    lb = await _laeuft(haus)
    haus.setze("sensor.neu", "1", "kWh")
    haus.index["sensor.neu"] = 3
    lb.neu(["sensor.neu", "sensor.a"])                                 # a kennt das Logbuch schon
    lb.art("sensor.neu", "mittel", "letzter")
    await haus.zeit(60)
    assert haus.arten()[1:] == [("sensor.neu", "neu", None, "kWh"), ("sensor.neu", "art", "mittel", "letzter")]
    assert haus.s.log[1]["notiz"] == "in den Index aufgenommen"
    await haus.zeit(60)
    assert haus.s.stand["sensor.neu"]["einheit"] == "kWh"
    haus.index["sensor.stumm"] = 4
    lb.neu(["sensor.stumm"])                                           # ohne Zustand: ohne Einheit
    await haus.zeit(60)
    assert haus.arten("sensor.stumm") == [("sensor.stumm", "neu", None, None)]


async def test_umbenannt_und_entfernt(haus: Haus) -> None:
    reg = er.async_get(haus.hass)
    a = reg.async_get_or_create("sensor", "test", "a", suggested_object_id="a")
    b = reg.async_get_or_create("sensor", "test", "b", suggested_object_id="b")
    assert (a.entity_id, b.entity_id) == ("sensor.a", "sensor.b")
    haus.setze("sensor.a", "1", "W")
    haus.setze("sensor.b", "1", "W")
    lb = await _laeuft(haus)
    haus.setze("sensor.a", "2", "kW")                                  # Änderung noch nicht 60 s alt
    reg.async_update_entity("sensor.a", new_entity_id="sensor.a_neu")
    await haus.hass.async_block_till_done()
    haus.index["sensor.a_neu"] = haus.index.pop("sensor.a")
    haus.setze("sensor.a_neu", "2", "kW")
    await haus.zeit(120)
    assert haus.arten()[1:] == [("sensor.a_neu", "umbenannt", "sensor.a", "sensor.a_neu"), ("sensor.a_neu", "einheit", "W", "kW")]
    assert set(haus.s.stand) == {"sensor.a_neu", "sensor.b"} and haus.s.stand["sensor.a_neu"]["einheit"] == "kW"
    reg.async_remove("sensor.b")
    await haus.hass.async_block_till_done()
    await haus.zeit(60)
    assert haus.arten()[3:] == [("sensor.b", "entfernt", None, None)] and set(haus.s.stand) == {"sensor.a_neu"}
    assert lb.merkmale("sensor.b") is None and lb.merkmale("sensor.a_neu") == haus.s.stand["sensor.a_neu"]
    reg.async_update_entity("sensor.a_neu", name="Neuer Name")         # nur der Anzeigename
    c = reg.async_get_or_create("sensor", "test", "c", suggested_object_id="c")
    reg.async_remove(c.entity_id)                                      # nie gespeichert
    await haus.hass.async_block_till_done()
    await haus.zeit(60)
    assert len(haus.s.log) == 4


async def test_umbenannt_und_entfernt_ohne_geladenen_stand(haus: Haus) -> None:
    """Direkt nach dem HA-Start, Logbuch-Datenbank noch nicht erreichbar."""
    reg = er.async_get(haus.hass)
    for n in ("a", "b"):
        reg.async_get_or_create("sensor", "test", n, suggested_object_id=n)
        haus.setze(f"sensor.{n}", "1", "W")
    haus.s.log.append({"zeit": START - timedelta(days=9), "entity_id": "*", "art": "basis", "alt": None, "neu": "2", "notiz": None, "quelle": DOMAIN})
    haus.s.stand = {f"sensor.{n}": {"einheit": "W", "device_class": None, "state_class": None} for n in ("a", "b")}
    haus.s.weg = True
    lb = await haus.starten()
    assert not lb.stand_geladen
    reg.async_update_entity("sensor.a", new_entity_id="sensor.a_neu")
    reg.async_remove("sensor.b")
    await haus.hass.async_block_till_done()
    haus.index = {"sensor.a_neu": 1}
    haus.setze("sensor.a_neu", "1", "W")
    haus.s.weg = False
    haus.s.fehler_bei = ["INSERT INTO index_logbuch"]                  # und reißt gleich noch einmal
    await haus.zeit(60)
    assert lb.stand_geladen is False
    haus.s.fehler_bei = ["acquire"]
    await lb._verbinden()
    assert lb.stand_geladen and lb.merkmale("sensor.b") is None and lb.merkmale("sensor.a") is None
    await haus.zeit(400)
    assert haus.arten()[1:] == [("sensor.a_neu", "umbenannt", "sensor.a", "sensor.a_neu"), ("sensor.b", "entfernt", None, None)]
    assert set(haus.s.stand) == {"sensor.a_neu"}


async def test_server_weg_nichts_geht_verloren(haus: Haus, hass_storage) -> None:
    haus.setze("sensor.a", "1", "W")
    lb = await _laeuft(haus)
    haus.s.weg = True
    haus.setze("sensor.a", "2", "kW")
    await haus.zeit(120)
    assert lb.offen == 1 and lb._db is None and "nicht erreichbar" in lb.status and haus.s.verbindungen == 0
    gesichert = hass_storage[f"{DOMAIN}_e1_logbuch"]["data"]           # schon im laufenden Betrieb auf der Platte
    assert [e["art"] for e in gesichert["offen"]] == ["einheit"] and gesichert["stand_offen"]["sensor.a"]["einheit"] == "kW"
    v = haus.s.versuche
    await haus.zeit(300)
    assert 4 <= haus.s.versuche - v <= 6                               # jede Minute, nicht erst nach zehn
    lb.art("sensor.b", "mittel", "letzter")                            # noch ein Eintrag, während die Datenbank fehlt
    await haus.zeit(60)
    assert len(hass_storage[f"{DOMAIN}_e1_logbuch"]["data"]["offen"]) == 2
    haus.s.weg = False
    await haus.zeit(60)
    assert haus.arten()[1:] == [("sensor.a", "einheit", "W", "kW"), ("sensor.b", "art", "mittel", "letzter")]
    assert lb.offen == 0 and lb.status == "ok" and lb.gesamt == 3 and haus.s.stand["sensor.a"]["einheit"] == "kW" and haus.s.verbindungen == 1
    assert hass_storage[f"{DOMAIN}_e1_logbuch"]["data"] == {"offen": [], "stand_offen": {}}


async def test_neustart_waehrend_der_server_weg_ist(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "W")
    lb = await _laeuft(haus)
    haus.s.weg = True
    haus.setze("sensor.a", "2", "kW")
    await haus.zeit(120)
    await lb.stoppen()
    assert lb._abmelden == [] and haus.s.verbindungen == 0
    haus.setze("sensor.a", "3", "MW")                                  # hört nach dem Beenden nicht mehr mit
    haus.setze("sensor.a", "4", "kW")
    haus.s.weg = False
    neu = await haus.starten()
    await haus.zeit(300)
    assert haus.arten()[1:] == [("sensor.a", "einheit", "W", "kW")] and neu.offen == 0
    await neu.stoppen()
    await neu.stoppen()                                                # doppelt schadet nicht
    assert haus.s.verbindungen == 0


@pytest.mark.parametrize("stelle", ["INSERT INTO index_logbuch", "INSERT INTO index_stand", "COMMIT", "NACH-COMMIT", "RUECKGABE", "count(*)", "acquire"])
async def test_verbindung_reisst_beim_schreiben(haus: Haus, stelle: str) -> None:
    """An jeder Stelle: Am Ende steht der Eintrag genau einmal da."""
    haus.setze("sensor.a", "1", "W")
    lb = await _laeuft(haus)
    haus.setze("sensor.a", "2", "kW")
    haus.s.fehler_bei = [stelle]
    await haus.zeit(400)
    assert not haus.s.fehler_bei and haus.arten()[1:] == [("sensor.a", "einheit", "W", "kW")]
    assert lb.offen == 0 and not lb._stand_offen and lb.gesamt == 2 and lb.status == "ok" and haus.s.verbindungen == 1


@pytest.mark.parametrize("stelle", ["verbinden", "to_regclass", "information_schema", "index_stand", "count(*)", "ORDER BY zeit"])
async def test_verbindung_reisst_beim_verbinden(haus: Haus, stelle: str) -> None:
    """Danach ist alles wie sonst, auch der Schutz vor doppelten Einträgen."""
    haus.setze("sensor.a", "1", "kW")
    haus.s.fehler_bei = [stelle]
    haus.s.log.append({"zeit": START - timedelta(days=9), "entity_id": "*", "art": "basis", "alt": None, "neu": "2", "notiz": None, "quelle": DOMAIN})
    haus.s.stand = {"sensor.a": {"einheit": "W", "device_class": None, "state_class": None}}
    lb = await haus.starten()
    assert not haus.s.fehler_bei and lb._db is None and haus.s.verbindungen == 0 and "nicht erreichbar" in lb.status
    await haus.zeit(60)
    assert lb._db is not None and lb._mit_ereignis
    await haus.zeit(300)
    assert haus.arten()[1:] == [("sensor.a", "einheit", "W", "kW")] and haus.s.log[1]["ereignis"]


async def test_ohne_ereignis_spalte_und_ohne_tabellen(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "W")
    haus.s.tabellen = False
    lb = await haus.starten()
    assert "Tabellen fehlen" in lb.status and haus.s.verbindungen == 0 and lb._db is None
    v = haus.s.versuche
    await haus.zeit(540)
    assert haus.s.versuche == v                                        # hier genügt es alle zehn Minuten
    haus.s.tabellen, haus.s.mit_ereignis = True, False
    await haus.zeit(360)
    assert lb._bereit and lb._mit_ereignis is False and len(haus.s.log) == 1 and "ereignis" not in haus.s.log[0]


async def test_nur_lesen_schreibt_nichts(haus: Haus) -> None:
    haus.setze("sensor.a", "1", "kW")
    haus.nur_lesen = True
    haus.s.stand = {"sensor.a": {"einheit": "W", "device_class": None, "state_class": None}}
    haus.s.log.append({"zeit": START, "entity_id": "*", "art": "basis", "alt": None, "neu": "1", "notiz": None, "quelle": DOMAIN})
    lb = await haus.starten()
    lb.neu(["sensor.x"])
    lb.art("sensor.a", "mittel", "letzter")
    await haus.zeit(400)
    assert lb.status == NUR_LESEN and lb.stand_geladen and len(haus.s.log) == 1 and lb.offen == 0 and lb.merkmale("sensor.a")["einheit"] == "W"
    haus.s.stand["sensor.a"]["einheit"] = "MW"                         # ein anderer Eintrag führt den Stand weiter
    await lb.stand_auffrischen()
    assert lb.merkmale("sensor.a")["einheit"] == "MW"
    haus.nur_lesen = False                                             # Aufzeichnung an: der Stand der Datenbank gilt
    haus.s.stand["sensor.a"]["einheit"] = "GW"
    await haus.zeit(400)
    assert haus.arten()[1:] == [("sensor.a", "einheit", "GW", "kW")]
    haus.nur_lesen = True
    haus.setze("sensor.a", "2", "W")
    await haus.zeit(400)
    assert len(haus.s.log) == 2 and lb.status == NUR_LESEN and not lb._bereit


async def test_uebervolle_liste_verliert_die_aeltesten(haus: Haus, monkeypatch) -> None:
    monkeypatch.setattr(lbmod, "LOGBUCH_MAX_OFFEN", 3)
    haus.s.weg = True
    lb = await haus.starten()
    for i in range(5):
        lb.art("sensor.a", "x", str(i))
    assert [e["neu"] for e in lb._offen] == ["2", "3", "4"] and lb.verworfen == 2 and len(lb.letzte) == 5


async def test_uhr_springt_vor_waehrend_es_verbindet(haus: Haus, monkeypatch) -> None:
    """0.1.64: Der nächste Takt begann einen zweiten Versuch. Gelangen beide, blieb eine Verbindung herrenlos stehen."""
    offen = asyncio.Event()
    echt = LogDB.verbinden

    async def langsam(db) -> None:
        await offen.wait()
        await echt(db)

    monkeypatch.setattr(LogDB, "verbinden", langsam)
    lb = Logbuch(haus.hass, DATEN_LB, "lzs_logbuch", "e1", lambda: haus.index, lambda: False)
    haus.lb = lb
    await lb.starten()
    await asyncio.sleep(0)
    takte = []
    for _ in range(3):
        haus.freezer.tick(3600)
        takte.append(haus.hass.async_create_task(lb._takt()))
        await asyncio.sleep(0)
    offen.set()
    await lb._start_task
    await asyncio.gather(*takte)
    assert haus.s.versuche == haus.s.verbindungen == 1
    haus.s.weg = True                       # ein gescheiterter Versuch sperrt den nächsten nicht
    await lb._db.schliessen()
    lb._db = None
    await haus.zeit(120)
    haus.s.weg = False
    await haus.zeit(120)
    assert lb._db is not None and haus.s.verbindungen == 1
    await lb.stoppen()
    assert haus.s.verbindungen == 0
