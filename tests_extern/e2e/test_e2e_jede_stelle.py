"""Jeder einzelne Datenbankaufruf scheitert einmal (Prüfung 25.12.2026, 0.1.63).

Echte HA-Testinstanz, echte Integration, echtes PostgreSQL + TimescaleDB, dazu das Index-Logbuch in seiner eigenen
Datenbank. Ein fester Ablauf (Start, Werte, Ausfall, neue Entität, andere Einheit, andere Attribute, geänderte
Einstellungen, Neuladen, Beenden) läuft einmal ungestört; dabei zählt der Störer alle Aufrufe an die Datenbank
(jede Abfrage, jedes BEGIN/COMMIT, jedes COPY, jeder Verbindungsaufbau). Danach läuft er für jede Stelle noch einmal, und
genau dort passiert etwas:

  vorher_weg     Verbindung reißt, bevor der Aufruf ankommt
  nachher_weg    Aufruf kommt an und wirkt, aber die Antwort geht verloren (der unangenehmste Fall: Ist bestätigt?)
  neustart       der db-server beendet alle Verbindungen (Neustart)
  zeitlimit      der Aufruf überschreitet sein Zeitlimit, die Transaktion ist hin
  deadlock       der db-server bricht die Transaktion ab (Deadlock)

Am Ende muss alles stehen wie ohne Störung: jeder Wert genau einmal, jede Lieferung vollständig, letzter_wert, Ausfälle,
Einheiten, Attribute, Logbuch, Ausnahmen und die Sperre der Notfall-API; keine Verbindung und kein Task bleiben übrig.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=5432 python3 -m pytest tests_extern/e2e/test_e2e_jede_stelle.py -q -p no:logging
Einstellungen: STELLEN=von:bis[:schritt] (Standard 0:400:23; jede: 0:400:1, rund zwei Stunden), STOERARTEN=vorher_weg,nachher_weg,… , STELLEN_BLOCK=10
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import os
import random

import asyncpg
from asyncpg.connection import Connection
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

import e2e_hilfe as h
from test_e2e_dauerlauf import Lauf

DBN, SCH = os.environ.get("E2E_DB", "lzs_test_e2e_s"), os.environ.get("E2E_SCHEMA", "lzs_e2es")
LOGDB = DBN + "_log"
_t = [int(x) for x in (os.environ.get("STELLEN") or "0:400:23").split(":")]
VON, BIS, SCHRITT = _t[0], _t[1], _t[2] if len(_t) > 2 else 1
BLOCK = int(os.environ.get("STELLEN_BLOCK", "10"))
BASIS = datetime.now(timezone.utc) - timedelta(hours=3)          # vor freezegun: im Test steht die Uhr
ARTEN = os.environ.get("STOERARTEN", "vorher_weg,nachher_weg,neustart,zeitlimit,deadlock").split(",")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("LZS_PG_HOST"), reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]


class Stoerer:
    """Zählt die Aufrufe an die Datenbank und lässt den mit der Nummer `ziel` scheitern."""

    def __init__(self) -> None:
        self.n = 0
        self.ziel: int | None = None
        self.art = ""
        self.getroffen = ""
        self.liste: list[str] = []
        self.an = False
        self._alt: dict = {}

    def einbauen(self, mp) -> None:
        for name in ("execute", "_execute", "_executemany", "_copy_in"):
            echt = getattr(Connection, name)

            def huelle(echt=echt, name=name):
                async def ruf(con, *a, **k):
                    if not self.an or not self._unsere(con) or (name == "execute" and len(a) > 1):
                        return await echt(con, *a, **k)      # execute mit Argumenten ruft _execute und zählt dort
                    return await self._zaehlen(con, f"{name} {str(a[0])[:60]!r}", lambda: echt(con, *a, **k))
                return ruf
            mp.setattr(Connection, name, huelle())
        echt_neu = asyncpg.pool.Pool._get_new_connection

        async def neu(pool):
            if not self.an:
                return await echt_neu(pool)
            self.n += 1
            self.liste.append("Verbindungsaufbau")
            if self.n - 1 == self.ziel:
                self.getroffen = "Verbindungsaufbau"
                raise ConnectionRefusedError(111, "Verbindungsaufbau abgelehnt")
            return await echt_neu(pool)
        mp.setattr(asyncpg.pool.Pool, "_get_new_connection", neu)

    @staticmethod
    def _unsere(con) -> bool:
        return str(getattr(con, "_params", None) and con._params.server_settings.get("application_name", "")).startswith("ha_")

    async def _zaehlen(self, con, was: str, ruf):
        self.n += 1
        self.liste.append(was)
        if self.n - 1 != self.ziel:
            return await ruf()
        self.getroffen = was
        weg = asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed in the middle of operation")
        if self.art == "vorher_weg":
            con.terminate()
            raise weg
        if self.art == "nachher_weg":
            await ruf()
            con.terminate()
            raise weg
        if self.art == "neustart":
            admin = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database="postgres")
            try:
                await admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", f"{SCH}_writer")
            finally:
                await admin.close()
            return await ruf()
        self.an = False
        try:
            if con.is_in_transaction():
                try:
                    await con.fetchval("SELECT 1/0")         # die Transaktion ist danach wirklich hin
                except asyncpg.PostgresError:
                    pass
        finally:
            self.an = True
        raise (TimeoutError() if self.art == "zeitlimit" else asyncpg.exceptions.DeadlockDetectedError("deadlock detected"))


class _Netz:
    """Ersatz für das TCP-Zwischenstück: Hier stört nur der Störer."""
    modus, port = "offen", h.PORT

    async def oeffnen(self) -> None:
        pass


class Ablauf(Lauf):
    """Der feste Ablauf. Alle Namen tragen die Nummer des Laufs, so genügt eine Datenbank für alle."""

    def __init__(self, hass, freezer, nr: str) -> None:
        super().__init__(hass, freezer, random.Random(1), _Netz(), {
            "startsperre": 0, "fehler_entitaeten": True, "logbuch_aktiv": True, "logbuch_db": LOGDB,
            "attribute_speichern": True, "attribute_muster": ["sensor.e2e_a1_*"],
            "markieren_entitaeten": [f"sensor.e2e_n2_{nr}"]})
        self.nr = nr
        self.logbuch_spaet = False
        self.attribute: dict[str, list] = defaultdict(list)      # eid -> [(zeit, Stufe)]
        self.einheit: dict[str, str | None] = {}

    def wert(self, name: str, wert: str, einheit: str | None = "W", **attr) -> None:
        eid = f"{'binary_sensor' if name.startswith('b') else 'sensor'}.e2e_{name}_{self.nr}"
        self.tick(0.25)
        alt = self.hass.states.get(eid)
        a = {**({"unit_of_measurement": einheit} if einheit else {}), **attr}
        self.hass.states.async_set(eid, wert, a)
        neu = self.hass.states.get(eid)
        if alt is not None and alt.state == wert:
            return
        z = neu.last_updated
        if wert in ("unknown", "unavailable"):
            c = 1 if wert == "unknown" else 2
        else:
            c = 0
            zahl = einheit is not None
            self.werte[eid].append((z, (1.0 if wert == "on" else 0.0) if name.startswith("b") else float(wert) if zahl else None,
                                    None if zahl or name.startswith("b") else wert))
            self.einheit.setdefault(eid, einheit)      # im Register bleibt die erste, die andere meldet lzs und das Logbuch
            if name.startswith("a"):
                self.attribute[eid].append((z, attr.get("stufe")))
        vor = self.code.get(eid)
        if c != vor and not (vor is None and c == 0):
            self.fehler[eid].append((z, c))
        if c and not vor and name == "n2":
            self.werte[eid].append((z, None, None))    # Ausfall zusätzlich als Markierung
        self.code[eid] = c

    async def einrichten(self) -> None:
        self.entry = MockConfigEntry(domain=DOMAIN, data=h.daten(DBN, SCH), options={**DEFAULT_OPTIONS, **self.optionen},
                                     unique_id=f"e2es_{self.nr}")
        self.entry.add_to_hass(self.hass)
        assert await self.bis_fertig(self.hass.config_entries.async_setup(self.entry.entry_id), "einrichten")
        await self.setzen_lassen()
        self.geladen = True
        self.offline_gesehen = self.offline_gesehen or self.s.offline
        await self.start_abwarten()

    async def lauf(self) -> None:
        self.wert("n1", "1.5"); self.wert("t1", "Sonnig", None); self.wert("a1", "10", stufe=1)
        await self.einrichten()
        self.unsicher = False
        for i in range(3):
            self.wert("n1", str(2 + i)); self.wert("n2", str(20.5 + i)); self.wert("b1", "on" if i % 2 else "off", None)
            await self.zeit(6)
            await self.leeren()
        self.wert("t1", "Regen", None); self.wert("a1", "11", stufe=1); self.wert("a1", "12", stufe=2)
        self.wert("n2", "unavailable")
        await self.zeit(6)
        await self.leeren()
        await self.zeit(61)                                       # Lebenszeichen
        self.wert("n2", "33"); self.wert("n3", "7")               # neue Entität
        await self.zeit(6)
        await self.leeren()
        # Einstellungen ändern: Ausnahme für Ausfälle und Notfall-API freigeben
        self.hass.config_entries.async_update_entry(self.entry, options={
            **self.entry.options, "fehler_ausnahmen": [f"sensor.weg_{self.nr}"], "notfall_api_frei": True})
        await self.setzen_lassen()
        for _ in range(4):                                        # Logbuch: Einschwingen und Stabilität
            await self.zeit(62)
            await self.leeren()
        self.logbuch_spaet = f"sensor.e2e_n3_{self.nr}" not in self.entry.runtime_data.logbuch._stand   # erst nach 60 s
        self.wert("n3", "8.25", "kW")                             # andere Einheit
        self.wert("n1", "9")
        await self.zeit(6)
        await self.leeren()
        await self.zeit(62)
        await self.zeit(62)
        await self.zeit(601)                                      # Zustand der Datenbank abfragen
        self.wert("n1", "unknown")
        self.wert("a1", "13", stufe=2)
        await self.zeit(6)
        await self.neu_laden()
        self.wert("n1", "10"); self.wert("n2", "34"); self.wert("t1", "Nebel", None)
        await self.zeit(6)
        await self.leeren()
        self.wert("n3", "9.5", "kW")
        await self.alles_liefern()
        for _ in range(5):
            await self.zeit(62)
        await self.zeit(601)
        await self.alles_liefern()
        await self.zeit(62)

    async def beenden(self) -> None:
        self.wert("n1", "11"); self.wert("n2", "unavailable")     # noch im Puffer, geht mit dem letzten Versuch
        assert await self.bis_fertig(self.hass.config_entries.async_unload(self.entry.entry_id), "entladen am Ende")
        await self.setzen_lassen()
        self.geladen = False


async def _pruefen(l: Ablauf, stoerung: bool) -> list[str]:
    befund: list[str] = []
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    log = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=LOGDB)
    try:
        m = f"%\\_{l.nr}"
        zeilen = await con.fetch(
            f"SELECT e.entity_id, m.zeit, m.wert_num, m.wert_text, a.attribute FROM {SCH}.messung m "
            f"JOIN {SCH}.entitaet e ON e.id = m.entitaet_id LEFT JOIN {SCH}.attribut_satz a ON a.id = m.attribut_id "
            f"WHERE e.entity_id LIKE $1 OR e.entity_id LIKE $2 ORDER BY 1, 2", m, m + "#f1g")
        ist_w, ist_f, ist_a = defaultdict(list), defaultdict(list), defaultdict(list)
        for eid, zeit, num, text, attr in zeilen:
            if eid.endswith("#f1g"):
                ist_f[eid[:-4]].append((zeit, int(num) if num is not None else None))
                continue
            ist_w[eid].append((zeit, num, text))
            if ".e2e_a" in eid:
                vor = ist_a[eid][-1][1] if ist_a[eid] else None
                import json
                ist_a[eid].append((zeit, json.loads(attr).get("stufe") if attr else vor))
        for eid in sorted(set(l.werte) | set(ist_w)):
            if sorted(l.werte.get(eid, [])) != sorted(ist_w.get(eid, [])):
                soll, ist = l.werte.get(eid, []), ist_w.get(eid, [])
                befund.append(f"WERTE {eid}: fehlt {[r for r in soll if r not in ist][:4]}, zu viel "
                              f"{[r for r in ist if r not in soll][:4]}, doppelt {len(ist) - len(set(ist))}")
        for eid in l.attribute:
            if l.attribute[eid] != ist_a.get(eid, []):
                befund.append(f"ATTRIBUTE {eid}: soll {l.attribute[eid]}, ist {ist_a.get(eid)}")
        for eid in sorted(set(l.fehler) | set(ist_f)):
            soll, ist = l.fehler.get(eid, []), ist_f.get(eid, [])
            if l.offline_gesehen or l.unsicher:
                if (ist[-1][1] if ist else 0) != l.code[eid]:
                    befund.append(f"FEHLER-ENDSTAND {eid}: soll {l.code[eid]}, ist {ist[-3:]}")
            elif soll != ist:
                befund.append(f"FEHLER {eid}: soll {soll}, ist {ist}")
        lw = {r["entity_id"]: r for r in await con.fetch(
            f"SELECT e.entity_id, e.einheit, l.* FROM {SCH}.letzter_wert l JOIN {SCH}.entitaet e ON e.id = l.entitaet_id "
            f"WHERE e.entity_id LIKE $1", m)}
        for eid, w in l.werte.items():
            r, (z, num, text) = lw.get(eid), max((x for x in w if x[1:] != (None, None)), key=lambda x: x[0])
            if r is None or (r["zeit"], r["wert_num"], r["wert_text"]) != (z, num, text):
                befund.append(f"LETZTER_WERT {eid}: soll {(z, num, text)}, ist {dict(r) if r else None}")
            elif ".e2e_n2" in eid and (r["ausfall_seit"] is not None) != (l.code[eid] != 0):
                befund.append(f"AUSFALL {eid}: Code {l.code[eid]}, ausfall_seit {r['ausfall_seit']}")
            if r is not None and r["einheit"] != l.einheit[eid]:
                befund.append(f"EINHEIT {eid}: soll {l.einheit[eid]}, ist {r['einheit']}")
        for r in await con.fetch(f"SELECT id, zeilen_soll, zeilen_ist, summe_soll, summe_ist FROM {SCH}.lieferung "
                                 f"WHERE zeilen_soll IS DISTINCT FROM zeilen_ist OR abs(summe_soll - summe_ist) > 1e-6"):
            befund.append(f"LIEFERUNG {tuple(r)}")
        aus = [r[0] for r in await con.fetch(f"SELECT muster FROM {SCH}.fehler_ausnahme")]
        if aus != [f"sensor.weg_{l.nr}"]:
            befund.append(f"AUSNAHMEN {aus}")
        if not await con.fetchval(f"SELECT frei FROM {SCH}_notfall.notfall_sperre"):
            befund.append("NOTFALL-API nicht freigegeben")
        lb = [(r["entity_id"].split("_" + l.nr)[0], r["art"], r["alt"], r["neu"]) for r in await log.fetch(
            f"SELECT entity_id, art, alt, neu FROM {SCH}.index_logbuch WHERE entity_id LIKE $1 ORDER BY id", m)]
        einheit = [x for x in lb if x[1] == "einheit"]
        # Verliert das Logbuch in den ersten Minuten seine Datenbank, kommt es nach zehn Minuten wieder: Die neue Entität
        # kennt es dann nur schon mit kW
        spaet = stoerung and l.logbuch_spaet and not einheit
        if einheit != [("sensor.e2e_n3", "einheit", "W", "kW")] and not spaet:
            befund.append(f"LOGBUCH Einheit: {einheit}")
        neu = sorted(x[0] for x in lb if x[1] == "neu")
        if len(neu) != len(set(neu)):
            befund.append(f"LOGBUCH doppelt: {neu}")
        stand = {r["entity_id"]: r["einheit"] for r in await log.fetch(
            f"SELECT entity_id, einheit FROM {SCH}.index_stand WHERE entity_id LIKE $1", m)}
        for eid in l.werte:
            soll = "kW" if ".e2e_n3" in eid else l.einheit[eid]
            if stand.get(eid, "fehlt") != soll:
                befund.append(f"LOGBUCH-STAND {eid}: soll {soll}, ist {stand.get(eid, 'fehlt')}")
        offen = [tuple(r) for r in await con.fetch(
            "SELECT datname, application_name, state, left(query, 60) FROM pg_stat_activity WHERE usename = $1", f"{SCH}_writer")]
        if offen:
            befund.append(f"VERBINDUNGEN offen: {offen}")
    finally:
        await con.close()
        await log.close()
    return befund


@pytest.fixture(scope="module")
def datenbank():
    h.psql("postgres", f"DROP DATABASE IF EXISTS {LOGDB} WITH (FORCE);")      # Rest eines abgebrochenen Laufs
    h.schema_neu(DBN, SCH)
    h.psql(DBN, datei=h.SQL / "842_fehler_ausnahmen.sql", schema=SCH)
    h.psql(DBN, datei=h.SQL / "843_fehler_ausnahmen_ha.sql", schema=SCH)
    h.psql(DBN, datei=h.SQL / "880_notfall_api.sql", schema=SCH)
    h.psql("postgres", f"CREATE DATABASE {LOGDB};")
    for n in ("logbuch_001_einrichten", "logbuch_002_ereignis_id"):
        h.psql(LOGDB, datei=h.SQL / f"{n}.sql", schema=SCH, nutzer=f"{SCH}_writer")
    yield
    h.psql("postgres", f"DROP DATABASE IF EXISTS {DBN} WITH (FORCE);")
    h.psql("postgres", f"DROP DATABASE IF EXISTS {LOGDB} WITH (FORCE);")


async def _einmal(hass, freezer, stoerer: Stoerer, nr: str, ziel: int | None, art: str) -> tuple[Ablauf, list[str]]:
    freezer.move_to(BASIS)
    for st in list(hass.states.async_all()):
        hass.states.async_remove(st.entity_id)
    l = Ablauf(hass, freezer, nr)
    stoerer.n, stoerer.liste, stoerer.ziel, stoerer.art, stoerer.getroffen = 0, [], ziel, art, ""
    stoerer.an = True
    try:
        await l.lauf()
        zwischen = [f"QUARANTÄNE {l.s.quarantaene_zeilen}"] if l.s.quarantaene_zeilen else []
        if l.s._fehler_in_folge or l.s.offline or l.s.schema_sperre:
            zwischen.append(f"ZUSTAND fehler {l.s._fehler_in_folge}, offline {l.s.offline}, sperre {l.s.schema_sperre}")
        zwischen += [f"MELDUNG {i.issue_id}" for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]
        await l.beenden()
    finally:
        stoerer.an = False
        if l.entry is not None and l.geladen:
            await l.bis_fertig(hass.config_entries.async_unload(l.entry.entry_id), "aufräumen")
    befund = zwischen + await _pruefen(l, ziel is not None)
    if befund and not await _nachliefern(hass, l):
        befund.append("(lässt sich danach nicht mehr laden)")
    elif befund:
        # Was beim Beenden nicht mehr hinausging, liegt gesichert auf der Platte: Nach dem nächsten Laden muss alles stimmen
        spaeter = await _pruefen(l, True)
        if not spaeter:
            h.ergebnis(f"erst nach dem nächsten Laden vollständig: {art} an Stelle {ziel} ({stoerer.getroffen}): "
                       + "; ".join(b[:60] for b in befund))
        befund = befund + ["NACH LADEN:"] + spaeter if spaeter else []
    await hass.config_entries.async_remove(l.entry.entry_id)
    return l, befund


async def _nachliefern(hass, l: Ablauf) -> bool:
    """Was beim Beenden nicht mehr ging, liegt gesichert auf der Platte und kommt beim nächsten Laden."""
    if not await l.bis_fertig(hass.config_entries.async_setup(l.entry.entry_id), "noch einmal laden"):
        return False
    l.geladen = True
    await l.start_abwarten()
    await l.alles_liefern()
    lb = l.entry.runtime_data.logbuch
    for _ in range(18):        # ging dabei ein Verbindungsversuch schief (die Uhr springt), kommt der nächste nach 10 Minuten
        await l.zeit(62)
        if lb._bereit and not lb._kandidaten and not lb.offen:
            break
    await l.bis_fertig(hass.config_entries.async_unload(l.entry.entry_id), "entladen")
    l.geladen = False
    return True


async def test_ohne_stoerung(hass: HomeAssistant, freezer, monkeypatch, datenbank) -> None:
    st = Stoerer()
    st.einbauen(monkeypatch)
    h.stoerungen_dulden(hass)
    l, befund = await _einmal(hass, freezer, st, "ruhig", None, "")
    h.ergebnis(f"ohne Störung: {st.n} Aufrufe, {sum(map(len, l.werte.values()))} Werte")
    if os.environ.get("STELLEN_LISTE"):
        with open(os.environ["STELLEN_LISTE"], "w", encoding="utf-8") as f:
            f.write("\n".join(f"{i} {x}" for i, x in enumerate(st.liste)))
    assert not befund, "\n".join(befund)


@pytest.mark.parametrize("art", ARTEN)
@pytest.mark.parametrize("block", range(VON, BIS, BLOCK * SCHRITT))
async def test_jede_stelle(hass: HomeAssistant, freezer, monkeypatch, datenbank, block: int, art: str) -> None:
    st = Stoerer()
    st.einbauen(monkeypatch)
    h.stoerungen_dulden(hass)
    alle: list[str] = []
    for ziel in range(block, min(block + BLOCK * SCHRITT, BIS), SCHRITT):
        l, befund = await _einmal(hass, freezer, st, f"{art[:3]}{ziel}", ziel, art)
        if not st.getroffen:
            break                                                 # so viele Aufrufe gab es nicht
        if befund:
            h.ergebnis(f"BEFUND {art} an Stelle {ziel} ({st.getroffen}):\n  " + "\n  ".join(befund))
            alle.append(f"{art} {ziel} ({st.getroffen}): " + "; ".join(befund))
    assert not alle, "\n".join(alle)
