"""Ende-zu-Ende gegen die echte Datenbank (0.1.65): Die Datenbank wird aus einer Sicherung zurückgespielt, HA läuft weiter.

Die Sicherung ist älter als manche Entität. Deren Nummer gibt es danach nicht mehr, und die nächste neue Entität bekommt sie. lzs hatte
die alten Nummern noch im Speicher. Geprüft wird, dass jeder Wert unter seinem Namen steht, nichts liegen bleibt und auch eine
Entität, die sich seither nicht mehr ändert, ihren heutigen Stand hat.
"""

from __future__ import annotations

from datetime import timedelta
import os
import random
import re
import subprocess
import time

import asyncpg
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN
from custom_components.lzs.db import Datenbank, Lieferung, Verbindungsdaten, Zurueckgespielt
from custom_components.lzs.logik import FEHLER_OK, fehler_entitaet
from custom_components.lzs.schreiber import Schreiber

import e2e_hilfe as h

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
DBN, SCH = "lzs_test_zurueck", "lzs_zurueck"
MESS = {"state_class": "measurement", "unit_of_measurement": "W"}


@pytest.fixture
def schema():
    h.schema_neu(DBN, SCH)
    h.jobs_aus(DBN)


def _sichern(pfad) -> None:
    subprocess.run(["pg_dump", "-h", h.HOST, "-p", str(h.PORT), "-U", "postgres", "-Fc", "-f", str(pfad), DBN], check=True, capture_output=True)


async def _zurueckspielen(pfad, dazwischen=None) -> None:
    """Wie in 870_restore_test.sh und im README. dazwischen: HA liefert auch, während das Einspielen läuft."""
    fehler = []
    beginn = (await _lesen("SELECT clock_timestamp() AS t"))[0]["t"]

    def einspielen(teil: str) -> None:
        r = subprocess.run(["pg_restore", "-h", h.HOST, "-p", str(h.PORT), "-U", "postgres", "-d", DBN, f"--section={teil}", str(pfad)],
                           check=False, capture_output=True, text=True)
        fehler.extend(z for z in r.stderr.splitlines() if "error:" in z)

    schritte = [lambda: h.psql("postgres", f"DROP DATABASE IF EXISTS {DBN} WITH (FORCE);"),
                lambda: h.psql("postgres", f"CREATE DATABASE {DBN};"),
                lambda: h.psql(DBN, "CREATE EXTENSION IF NOT EXISTS timescaledb; SELECT timescaledb_pre_restore();"),
                lambda: einspielen("pre-data"), lambda: einspielen("data"), lambda: einspielen("post-data"),
                lambda: h.psql(DBN, "SELECT timescaledb_post_restore();")]
    for i, schritt in enumerate(schritte):
        schritt()
        if dazwischen is not None and i < len(schritte) - 1:
            await dazwischen(i)                           # auch zwischen CREATE DATABASE und pre_restore(): Die Verbindung von da bleibt offen
            if i >= 4:
                n = (await _lesen("SELECT count(*) AS n FROM lieferung WHERE empfangen > $1", beginn))[0]["n"]
                assert n == 0, f"{n} Lieferungen mitten ins Einspielen (nach Schritt {i})"
    h.jobs_aus(DBN)
    assert not [f for f in fehler if "already exists" not in f], fehler


class Ablauf:
    def __init__(self, hass: HomeAssistant, freezer, **mehr) -> None:
        self.hass, self.freezer = hass, freezer
        self.t0 = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=1)
        freezer.move_to(self.t0)
        self.werte: dict[str, list[tuple]] = {}
        self.satz: dict[str, int | None] = {}
        self.eintrag = MockConfigEntry(domain=DOMAIN, data={**h.daten(DBN, SCH), "ssl": "aus"},
                                       options={**DEFAULT_OPTIONS, "startsperre": 0, "logbuch_aktiv": False, "exc_domains": ["zone"], "attribute_muster": ["sensor.*"], "fehler_entitaeten": True, **mehr})
        self.eintrag.add_to_hass(hass)

    @property
    def s(self):
        return self.eintrag.runtime_data.schreiber

    def setze(self, eid: str, w: float, **attr) -> None:
        self.hass.states.async_set(eid, str(w), {**MESS, **attr})
        self.werte.setdefault(eid, []).append((dt_util.utcnow(), w))
        self.satz[eid] = attr.get("satz")

    async def takt(self, sekunden: float = 5) -> None:
        self.freezer.tick(sekunden)
        await self.hass.async_block_till_done()
        for _ in range(2):                                # vorher und nachher: Die Uhr springt nie mitten in eine Lieferung
            async with self.s._lock:
                pass
            await self.s._takt(None)

    async def nachliefern(self) -> None:
        for _ in range(60):                               # bis 15 min: So oft sieht lzs nach, ob das Schema wieder passt
            if not (self.s.puffer or self.s.offen or self.s.nachliefern or self.s.warteschlange.pakete):
                return
            await self.takt(15)
        raise AssertionError(f"wird nicht fertig: {list(self.s.fehler_log)[-4:]}")


async def _lesen(sql: str, *a) -> list:
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        await con.execute(f'SET search_path = "{SCH}", public')
        return await con.fetch(sql, *a)
    finally:
        await con.close()


@pytest.mark.parametrize("neustart", [False, True], ids=["HA läuft weiter", "HA neu gestartet"])
async def test_datenbank_aus_sicherung(schema, hass: HomeAssistant, freezer, tmp_path, neustart) -> None:
    h.stoerungen_dulden(hass)
    a = Ablauf(hass, freezer)
    for n in range(4):
        a.setze(f"sensor.alt_{n}", n)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    await a.nachliefern()
    _sichern(tmp_path / "sicherung.dump")
    for i in range(3):                                    # danach: neue Entitäten und neue Attributsätze
        a.setze(f"sensor.spaeter_{i}", 100 + i, raum=f"neu {i}")
        await a.takt()
    a.setze("sensor.alt_3", 33)                           # ändert sich danach nicht mehr
    await a.nachliefern()
    if neustart:
        assert await hass.config_entries.async_unload(a.eintrag.entry_id)
    await _zurueckspielen(tmp_path / "sicherung.dump")
    ab = dt_util.utcnow()
    if neustart:
        assert await hass.config_entries.async_setup(a.eintrag.entry_id)
        await hass.async_block_till_done()
    for i in range(6):
        freezer.tick(5)
        a.setze("sensor.spaeter_1", 200 + i, raum="neu 1")
        a.setze("sensor.alt_0", 300 + i)
        if i >= 1:
            a.setze(f"sensor.danach_{i}", 400 + i, raum=f"danach {i}")
            a.setze("sensor.danach_1", 500 + i, raum="danach 1")
        await a.takt()
    await a.nachliefern()
    await a.takt(60)
    await a.nachliefern()
    soll = {e: [(z, w) for z, w in l if z > ab] for e, l in a.werte.items()}
    ist: dict[str, list] = {e: [] for e in soll}
    for r in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 ORDER BY 1, 2", ab):
        ist.setdefault(r["entity_id"], []).append((r["zeit"], r["wert_num"]))
    falsch = {e: (l, [x for x in ist[e] if x not in l]) for e, l in soll.items() if [x for x in ist[e] if x not in l and x[1] != a.werte[e][-1][1]]}
    assert not falsch, f"unter falschem Namen: {falsch}"
    fehlt = {e: [x for x in l if x not in ist[e]] for e, l in soll.items() if [x for x in l if x not in ist[e]]}
    assert not fehlt, f"fehlt: {fehlt}, Quarantäne {[(q.zeilen, q.letzter_fehler) for q in a.s.quarantaene]}"
    assert not a.s.quarantaene and not a.s._zurueck
    aktuell = {r["entity_id"]: r["wert_num"] for r in await _lesen("SELECT entity_id, wert_num FROM aktuell")}
    assert {e: aktuell.get(e) for e in a.werte} == {e: l[-1][1] for e, l in a.werte.items()}, "der heutige Stand jeder Entität"
    satz = {r["entity_id"]: r["raum"] for r in await _lesen(
        "SELECT DISTINCT ON (e.entity_id) e.entity_id, s.attribute->>'raum' AS raum FROM messung m JOIN entitaet e ON e.id = m.entitaet_id "
        "JOIN attribut_satz s ON s.id = m.attribut_id ORDER BY e.entity_id, m.zeit DESC")}
    assert {e: r for e, r in satz.items() if e.startswith(("sensor.spaeter", "sensor.danach"))} == {
        "sensor.spaeter_0": "neu 0", "sensor.spaeter_1": "neu 1", "sensor.spaeter_2": "neu 2", **{f"sensor.danach_{i}": f"danach {i}" for i in range(1, 6)}}


@pytest.mark.parametrize("schritte", [range(7), (1, 4), (1, 5), (1, 4, 5)], ids=lambda s: "nach " + ",".join(map(str, s)))
@pytest.mark.parametrize("aelter", [True, False], ids=["Sicherung älter", "Sicherung ganz frisch"])
async def test_ha_liefert_waehrend_des_einspielens(schema, hass: HomeAssistant, freezer, tmp_path, aelter, schritte) -> None:
    """Halb eingespielt haben die Tabellen noch keine Schlüssel, und TimescaleDB verteilt neue Zeilen nicht: lzs muss warten. Auch wenn die
    Sicherung schon alles enthält, was lzs geliefert hat – dann verrät keine fehlende Lieferung, dass gerade eingespielt wird."""
    h.stoerungen_dulden(hass)
    a = Ablauf(hass, freezer)
    for n in range(4):
        a.setze(f"sensor.alt_{n}", n)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    await a.nachliefern()
    _sichern(tmp_path / "sicherung.dump")
    if aelter:
        a.setze("sensor.spaeter", 100)
        await a.nachliefern()
    ab = dt_util.utcnow()

    async def dazwischen(i: int) -> None:
        for k in range(5 if i in schritte else 0):
            a.setze("sensor.alt_0", 1000 + 10 * i + k)
            a.setze("sensor.spaeter", 2000 + 10 * i + k)
            a.setze(f"sensor.neu_{i}", 3000 + k)
            await a.takt(65)                              # länger als jede Wartezeit: Jeder Takt ist ein neuer Versuch

    await _zurueckspielen(tmp_path / "sicherung.dump", dazwischen)
    a.setze("sensor.danach", 5)
    await a.takt(65)
    await a.nachliefern()
    ist: dict[str, list] = {}
    for r in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 ORDER BY 1, 2", ab):
        ist.setdefault(r["entity_id"], []).append((r["zeit"], r["wert_num"]))
    assert ist == {e: x for e, l in a.werte.items() if (x := [(z, float(w)) for z, w in l if z > ab])}
    assert not a.s.quarantaene and not a.s.offline and a.s.schema_sperre is None
    assert (await _lesen("SELECT count(*) AS n FROM ONLY messung"))[0]["n"] == 0, "nichts liegt außerhalb der Tagesblöcke"


@pytest.mark.parametrize("nach", [0, 2, 3, 4, 5], ids=["Datenbank weg", "pre_restore", "Tabellen", "Daten", "Schlüssel"])
@pytest.mark.parametrize("aelter", [True, False], ids=["Sicherung älter", "Sicherung ganz frisch"])
async def test_ha_startet_waehrend_des_einspielens(schema, hass: HomeAssistant, freezer, tmp_path, aelter, nach) -> None:
    """HA startet mittendrin neu: lzs zeichnet auf, schreibt aber erst, wenn alles eingespielt ist. Auch der Rest von vor dem Neustart kommt an."""
    h.stoerungen_dulden(hass)
    a = Ablauf(hass, freezer)
    for n in range(4):
        a.setze(f"sensor.alt_{n}", n)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    await a.nachliefern()
    _sichern(tmp_path / "sicherung.dump")
    if aelter:
        a.setze("sensor.spaeter", 100)
        await a.nachliefern()
    ab = dt_util.utcnow()

    async def dazwischen(i: int) -> None:
        for k in range(4):
            if i == nach and k == 2:
                assert await hass.config_entries.async_reload(a.eintrag.entry_id), "lzs startet auch ohne Datenbank"
                await hass.async_block_till_done()
                assert a.s.offline
            a.setze("sensor.alt_0", 1000 + 10 * i + k)
            a.setze("sensor.spaeter", 2000 + 10 * i + k)
            a.setze(f"sensor.neu_{i}", 3000 + k)
            await a.takt(65)

    await _zurueckspielen(tmp_path / "sicherung.dump", dazwischen)
    a.setze("sensor.danach", 5)
    await a.takt(65)
    await a.nachliefern()
    ist: dict[str, list] = {}
    for r in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 ORDER BY 1, 2", ab):
        ist.setdefault(r["entity_id"], []).append((r["zeit"], r["wert_num"]))
    assert ist == {e: x for e, l in a.werte.items() if (x := [(z, float(w)) for z, w in l if z > ab])}
    assert not a.s.quarantaene and not a.s.offline and a.s.schema_sperre is None


@pytest.mark.parametrize("null", [False, True], ids=["verwerfen", "null"])
async def test_sicherung_von_vor_dem_umstieg(hass: HomeAssistant, freezer, tmp_path, null) -> None:
    """Der Notausgang nach dem Umstieg der stabilen Datenbank: die Sicherung mit Stand 12 zurück, HA läuft mit der neuen Fassung weiter.

    Was es im alten Stand noch nicht gibt (Fehler-Entitäten), lässt lzs wieder weg, und nach einem zweiten Umstieg geht es weiter."""
    h.stoerungen_dulden(hass)
    h.schema_neu(DBN, SCH, bis="012")
    h.jobs_aus(DBN)
    umstieg = [n for n in h.SKRIPTE if n > "012_z"]

    def einspielen() -> None:
        for n in umstieg:
            h.psql(DBN, datei=h.SQL / f"{n}.sql", schema=SCH, writer_pw=h.WPW, reader_pw=h.RPW)
        h.jobs_aus(DBN)

    a = Ablauf(hass, freezer, **({"ungueltig_modus": "null"} if null else {}))
    for n in range(4):
        a.setze(f"sensor.alt_{n}", n)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()

    async def betrieb(k: int) -> None:
        """Werte, eine neue Entität und ein Ausfall, der noch läuft, wenn es weitergeht."""
        for i in range(4):
            a.setze("sensor.alt_0", 1000 * k + i)
            a.setze(f"sensor.neu_{k}", 10 * k + i)
            if i == 1:
                hass.states.async_set("sensor.alt_1", "unavailable" if k % 2 else "unknown", MESS)
            await a.takt(65)
        await a.nachliefern()

    await betrieb(1)
    assert a.s.db.version == 12 and not a.s.quarantaene
    _sichern(tmp_path / "sicherung.dump")
    einspielen()
    assert await a.s.schema_nachpruefen() is None and a.s.db.version == 18
    await betrieb(2)
    assert await _lesen("SELECT 1 FROM entitaet WHERE entity_id LIKE '%#f1g'"), "mit Stand 18 stehen Ausfälle in der Datenbank"
    a.setze("sensor.alt_1", 5)
    await betrieb(3)
    ab = dt_util.utcnow()
    await _zurueckspielen(tmp_path / "sicherung.dump")
    await betrieb(4)
    await a.takt(65)
    await a.nachliefern()
    assert a.s.db.version == 12 and not a.s.quarantaene and not a.s.offline and a.s.schema_sperre is None, list(a.s.fehler_log)[-3:]
    # Ein Ausfall aus den Sekunden bis zum Erkennen kann noch mitkommen. Stand 12 behandelt ihn wie einen gewöhnlichen Sensor, 013 holt ihn dann nach
    assert len(await _lesen("SELECT 1 FROM entitaet WHERE position('#' IN entity_id) > 0")) <= 1
    einspielen()
    assert await a.s.schema_nachpruefen() is None and a.s.db.version == 18
    a.setze("sensor.alt_1", 7)
    await betrieb(5)
    await a.takt(65)
    await a.nachliefern()
    ist: dict[str, list] = {}
    for r in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 "
                          "AND position('#' IN e.entity_id) = 0 AND m.wert_num IS NOT NULL ORDER BY 1, 2", ab):
        ist.setdefault(r["entity_id"], []).append((r["zeit"], r["wert_num"]))
    assert ist == {e: x for e, l in a.werte.items() if (x := [(z, float(w)) for z, w in l if z > ab])}
    assert not a.s.quarantaene and not a.s.offline and a.s.schema_sperre is None
    assert await _lesen("SELECT 1 FROM entitaet WHERE entity_id = $1", fehler_entitaet("sensor.alt_1"))
    assert not await _lesen("SELECT entity_id FROM entitaet WHERE position('#' IN entity_id) > 0 AND NOT (roh_behalten AND art_fest AND art = 'letzter')")


SAATEN, AB = int(os.environ.get("LZS_SAATEN", "10")), int(os.environ.get("LZS_SAAT_AB", "0"))


@pytest.mark.parametrize("saat", range(AB, AB + SAATEN))
async def test_zufall(schema, hass: HomeAssistant, freezer, tmp_path, monkeypatch, saat: int) -> None:
    """Werte, Ausfälle, neue Entitäten; irgendwann gesichert, später zurückgespielt, HA läuft weiter, startet neu oder ist währenddessen aus.

    Danach: Jeder Wert ab dem Zurückspielen steht unter seinem Namen, der heutige Stand und jeder laufende Ausfall stimmen, und die verlorene
    Zeit ist eine Lücke, in die keine gerade Linie führt.
    """
    h.stoerungen_dulden(hass)
    erkannt: list = []
    merken = Schreiber._datenbank_zurueckgespielt
    monkeypatch.setattr(Schreiber, "_datenbank_zurueckgespielt", lambda s, err: (erkannt.append(dt_util.utcnow()), merken(s, err)))
    r = random.Random(saat)
    null = saat % 2 == 1                                  # Lücken-Modus „null“: Ein laufender Ausfall steht auch bei den Werten
    a = Ablauf(hass, freezer, **({"ungueltig_modus": "null"} if null else {}))
    namen = [f"sensor.s{i}" for i in range(4)]
    ungueltig: dict[str, str | None] = {}

    def etwas() -> None:
        freezer.tick(0.001)                               # nie im selben Augenblick wie der Abgleich nach dem Neuladen
        for eid in r.sample(namen, r.randint(0, min(3, len(namen)))):
            if r.random() < 0.2:
                ungueltig[eid] = r.choice(("unknown", "unavailable"))
                hass.states.async_set(eid, ungueltig[eid], MESS)
            else:
                ungueltig[eid] = None
                a.setze(eid, round(r.uniform(0, 1000), 3), satz=r.randint(0, 3))
        if r.random() < 0.25:
            namen.append(f"sensor.s{len(namen)}")
            a.setze(namen[-1], round(r.uniform(1000, 2000), 3))

    for n in namen:
        a.setze(n, r.random())
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    for _ in range(r.randint(3, 25)):
        etwas()
        await a.takt(r.choice((5, 5, 30, 65)))
    _sichern(tmp_path / "sicherung.dump")
    gesichert, uhr = dt_util.utcnow(), (await _lesen("SELECT clock_timestamp() AS t"))[0]["t"]
    for _ in range(r.randint(1, 40)):
        etwas()
        await a.takt(r.choice((5, 5, 30, 65, 65)))
    wie = r.choice(("läuft weiter", "neu gestartet", "währenddessen aus", "liefert dazwischen"))
    if wie == "währenddessen aus":
        assert await hass.config_entries.async_unload(a.eintrag.entry_id)
    verloren_bis = dt_util.utcnow()
    # kam seit der Sicherung kein einziger Wert an, fehlt danach auch nichts, woran lzs es merken könnte oder müsste
    danach_geliefert = (await _lesen("SELECT count(*) AS n FROM lieferung WHERE zeilen_soll > 0 AND empfangen > $1", uhr))[0]["n"] > 0

    async def dazwischen(_i: int) -> None:
        for _ in range(r.randint(0, 3)):
            etwas()
            await a.takt(r.choice((5, 65)))

    freezer.tick(1)
    await _zurueckspielen(tmp_path / "sicherung.dump", dazwischen if wie == "liefert dazwischen" else None)
    if wie == "neu gestartet":
        assert await hass.config_entries.async_unload(a.eintrag.entry_id)
    if wie != "läuft weiter" and wie != "liefert dazwischen":
        freezer.tick(r.choice((5, 100, 1000)))
        assert await hass.config_entries.async_setup(a.eintrag.entry_id)
        await hass.async_block_till_done()
    for _ in range(r.randint(1, 20)):
        etwas()
        await a.takt(r.choice((5, 5, 30, 65)))
    await a.nachliefern()
    for _ in range(3):
        await a.takt(65)
    await a.nachliefern()
    text = f"Saat {saat}, HA {wie}"
    ist: dict[str, list] = {}
    for z in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 AND "
                          "position('#' IN e.entity_id) = 0 AND m.wert_num IS NOT NULL ORDER BY 1, 2", gesichert):
        ist.setdefault(z["entity_id"], []).append((z["zeit"], z["wert_num"]))
    alle = {e: set(l) for e, l in a.werte.items()}
    assert not {e: x for e, l in ist.items() if (x := [w for w in l if w not in alle.get(e, ())])}, f"{text}: Werte, die es so nicht gab"
    assert not {e: l for e, l in ist.items() if len(l) != len(set(l))}, f"{text}: doppelt"
    fehlt = {e: x for e, l in a.werte.items() if (x := [w for w in l if w[0] > verloren_bis and w not in ist.get(e, ())])}
    assert not fehlt, f"{text}: fehlt {fehlt}, Quarantäne {[(q.zeilen, q.letzter_fehler) for q in a.s.quarantaene]}"
    assert not a.s.quarantaene and not a.s._zurueck and not a.s.offline, text
    assert len(erkannt) in {"neu gestartet": (0, 1), "währenddessen aus": (0,)}.get(wie, (int(danach_geliefert),)), f"{text}: {erkannt}"      # auch beim Beenden
    aktuell = {z["entity_id"]: z["wert_num"] for z in await _lesen("SELECT entity_id, wert_num FROM aktuell")}
    gueltig = [e for e in namen if ungueltig.get(e) is None]
    assert {e: aktuell.get(e) for e in gueltig} == {e: a.werte[e][-1][1] for e in gueltig}, f"{text}: heutiger Stand"
    seit = {z["entity_id"]: z["ausfall_seit"] for z in await _lesen("SELECT entity_id, ausfall_seit FROM aktuell")}
    assert {e: seit.get(e) is not None for e in namen} == {e: null and ungueltig.get(e) is not None for e in namen}, f"{text}: Markierung"
    satz = {z["entity_id"]: z["satz"] for z in await _lesen(
        "SELECT DISTINCT ON (e.entity_id) e.entity_id, (s.attribute->>'satz')::int AS satz FROM messung m JOIN entitaet e ON e.id = m.entitaet_id "
        "JOIN attribut_satz s ON s.id = m.attribut_id ORDER BY e.entity_id, m.zeit DESC")}
    # was beim Erkennen schon im Puffer lag, trägt keinen Satz (er war ja schon gesendet): Der geht mit dem nächsten Wert mit
    danach = [e for e in gueltig if a.werte[e][-1][0] > max([verloren_bis, *erkannt])]
    assert {e: satz.get(e) for e in danach} == {e: a.satz[e] for e in danach}, f"{text}: Attribute"
    codes = {e: int(aktuell.get(fehler_entitaet(e)) or FEHLER_OK) for e in namen}
    assert codes == {e: {None: 0, "unknown": 1, "unavailable": 2}[ungueltig.get(e)] for e in namen}, f"{text}: laufende Ausfälle"
    # die verlorene Zeit ist eine Lücke, und vor ihr steht der letzte Wert, den es noch gibt
    luecken = [(z["beginn"], z["ende"]) for z in await _lesen(
        "SELECT l.beginn, l.ende FROM entitaet e, _luecken(e.id, e.entity_id, $1, $2) l WHERE e.entity_id = 'sensor.s0' AND l.status = 'keine_daten'",
        a.t0 - timedelta(hours=1), dt_util.utcnow())]
    if (verloren_bis - gesichert).total_seconds() > 420:
        treffer = [(v, b) for v, b in luecken if v <= gesichert + timedelta(seconds=1) and (b is None or b >= verloren_bis - timedelta(seconds=66))]
        assert treffer, f"{text}: verloren {gesichert} bis {verloren_bis}, Lücken {luecken}"
        davor = [w for l in ist.values() for w in l if w[0] <= gesichert]
        assert all(t <= treffer[0][0] for t, _w in davor), f"{text}: Werte hinter dem Beginn der Lücke"
        # Wurde HA beendet, bevor es das Zurückspielen merkte, gilt die Minute seit dem letzten Lebenszeichen noch als geliefert
        rand = timedelta(seconds=66 if wie in ("neu gestartet", "währenddessen aus") else 0)
        weg = [t for e, l in a.werte.items() for t, w in l if gesichert < t <= verloren_bis - rand and (t, w) not in ist.get(e, ())]
        assert all(v <= t < (b or t + timedelta(1)) for t in weg for v, b in treffer[:1]), f"{text}: verloren, aber nicht in der Lücke {treffer[0]}: {weg}"


async def test_die_befehle_aus_der_anleitung(schema, hass: HomeAssistant, freezer, tmp_path) -> None:
    """Wort für Wort, nur mit den Namen dieses Tests. HA läuft dabei weiter."""
    h.stoerungen_dulden(hass)
    text = (h.SQL.parent / "docs" / "BETRIEB.md").read_text(encoding="utf-8")
    block = text.split("## Datenbank aus einer Sicherung zurückspielen")[1].split("```")[1]
    befehle = [z for z in block.strip().splitlines() if z]
    assert len(befehle) == 6 and all("sudo -u postgres " in z for z in befehle)
    a = Ablauf(hass, freezer)
    a.setze("sensor.alt", 1)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    await a.nachliefern()
    _sichern(tmp_path / "sicherung.dump")
    a.setze("sensor.spaeter", 2)
    await a.nachliefern()
    ab = dt_util.utcnow()
    h.psql("postgres", f"DROP DATABASE IF EXISTS {DBN}_alt WITH (FORCE);")
    umgebung = {**os.environ, "PGHOST": h.HOST, "PGPORT": str(h.PORT), "PGUSER": "postgres"}
    try:
        for i, zeile in enumerate(befehle):
            zeile = zeile.replace("sudo -u postgres ", "").replace("/pfad/zur/sicherung.dump", str(tmp_path / "sicherung.dump"))
            zeile = re.sub(r"\blzs(_alt)?\b", lambda m: DBN + (m[1] or ""), zeile)
            r = subprocess.run(["bash", "-c", zeile], capture_output=True, text=True, env=umgebung, check=False)
            assert r.returncode == 0 or zeile.startswith("pg_restore") and "error:" not in r.stderr.replace("already exists", ""), f"{zeile}: {r.stderr}"
            for k in range(3):
                a.setze("sensor.alt", 10 * i + k + 10)
                a.setze("sensor.spaeter", 1000 + 10 * i + k)
                a.setze(f"sensor.neu_{i}", 5000 + k)
                await a.takt(65)
        h.jobs_aus(DBN)
        await a.nachliefern()
        await a.takt(65)
        await a.nachliefern()
    finally:
        h.psql("postgres", f"DROP DATABASE IF EXISTS {DBN}_alt WITH (FORCE);")
    ist: dict[str, list] = {}
    for r in await _lesen("SELECT e.entity_id, m.zeit, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id WHERE m.zeit > $1 ORDER BY 1, 2", ab):
        ist.setdefault(r["entity_id"], []).append((r["zeit"], r["wert_num"]))
    assert ist == {e: x for e, l in a.werte.items() if (x := [(z, float(w)) for z, w in l if z > ab])}
    assert not a.s.quarantaene and not a.s.offline and a.s.schema_sperre is None


async def test_liefern_fragt_nach_der_vorigen(schema) -> None:
    """Die Schicht darunter: Fehlt die zuletzt bestätigte Lieferung, wird nichts geschrieben, bis das Register neu geladen ist."""
    d = Datenbank(Verbindungsdaten(h.HOST, h.PORT, DBN, f"{SCH}_writer", h.WPW, SCH, "aus"), "test")
    await d.verbinden()
    try:
        assert await d.register_laden() == {} and d._vorige is None
        nr = (await d.entitaeten_registrieren([("sensor.a", "W", "mittel")]))["sensor.a"][0]
        jetzt = dt_util.utcnow()

        def lief(i: int) -> Lieferung:
            return Lieferung(datensaetze=[(jetzt - timedelta(seconds=60 - i), nr, float(i), None, None)])

        async def stand() -> tuple:
            z = (await _lesen("SELECT (SELECT count(*) FROM messung) AS m, (SELECT count(*) FROM lieferung) AS l"))[0]
            return z["m"], z["l"]

        eins, zwei, drei, vier = (lief(i) for i in range(1, 5))
        assert await d.liefern(eins) == "ok" and d._vorige == eins.id
        assert await d.liefern(zwei) == "ok" and await d.liefern(eins) == "schon_erhalten" and d._vorige == zwei.id
        await _lesen("DELETE FROM lieferung WHERE id = $1", zwei.id)
        for _ in range(2):
            with pytest.raises(Zurueckgespielt, match=str(zwei.id)):
                await d.liefern(drei)
            assert await stand() == (2, 1), "nichts geschrieben"
        assert await d.liefern(eins) == "schon_erhalten", "was sie kennt, kennt sie"
        await d.register_laden()
        assert d._vorige == eins.id and await d.liefern(drei) == "ok" and await stand() == (3, 2)
        await _lesen("DELETE FROM lieferung")
        for frage in (d.liefern(vier), d.lebenszeichen(jetzt, jetzt), d.entitaeten_registrieren([("sensor.b", None, "mittel")]),
                      d.attribute_registrieren([(b"\x01" * 8, "{}")])):
            with pytest.raises(Zurueckgespielt):
                await frage
        assert await stand() == (3, 0) and not await _lesen("SELECT 1 FROM entitaet WHERE entity_id = 'sensor.b'")
        # drei Wochen nichts geliefert (Aufzeichnung war aus): Inzwischen hat der db-server aufgeräumt, das ist kein Zeichen
        d._bestaetigt = (drei.id, time.monotonic() - 21 * 86400)
        assert d._vorige is None and await d.liefern(vier) == "ok" and d._vorige == vier.id
        await _lesen("UPDATE lieferung SET empfangen = now() - INTERVAL '11 days'")
        await d.register_laden()
        assert d._vorige is None
    finally:
        await d.schliessen()


async def test_keine_verbindung_waehrend_des_einspielens(schema) -> None:
    d = Datenbank(Verbindungsdaten(h.HOST, h.PORT, DBN, f"{SCH}_writer", h.WPW, SCH, "aus"), "test")
    h.psql(DBN, "SELECT timescaledb_pre_restore();")
    with pytest.raises(ConnectionError, match="gerade aus einer Sicherung"):
        await d.verbinden()
    h.psql(DBN, "SELECT timescaledb_post_restore();")
    await d.verbinden()
    try:
        assert await d.register_laden() == {}
    finally:
        await d.schliessen()


async def test_entitaet_in_der_datenbank_geloescht(schema, hass: HomeAssistant, freezer) -> None:
    """Aufgeräumt per SQL, während HA läuft: Sie wird mit dem nächsten Wert neu angelegt, die anderen merken nichts."""
    h.stoerungen_dulden(hass)
    a = Ablauf(hass, freezer)
    for n in range(3):
        a.setze(f"sensor.alt_{n}", n, satz=n)
    assert await hass.config_entries.async_setup(a.eintrag.entry_id)
    await hass.async_block_till_done()
    await a.nachliefern()
    nr = (await _lesen("SELECT id FROM entitaet WHERE entity_id = 'sensor.alt_1'"))[0]["id"]
    for tabelle, spalte in (("messung", "entitaet_id"), ("letzter_wert", "entitaet_id"), ("entitaet", "id")):
        await _lesen(f"DELETE FROM {tabelle} WHERE {spalte} = $1", nr)
    for i in range(4):
        a.setze("sensor.alt_1", 100 + i, satz=1)
        a.setze("sensor.alt_0", 200 + i, satz=0)
        await a.takt()
    await a.nachliefern()
    ist = {r["entity_id"]: r["werte"] for r in await _lesen(
        "SELECT e.entity_id, array_agg(m.wert_num ORDER BY m.zeit) AS werte FROM messung m JOIN entitaet e ON e.id = m.entitaet_id GROUP BY 1")}
    assert ist == {"sensor.alt_0": [0, 200, 201, 202, 203], "sensor.alt_1": [100, 101, 102, 103], "sensor.alt_2": [2]}
    assert (await _lesen("SELECT id FROM entitaet WHERE entity_id = 'sensor.alt_1'"))[0]["id"] != nr
    assert not a.s.quarantaene and len([z for z in a.s.fehler_log if "nicht mehr" in z]) == 1
