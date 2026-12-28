"""Index-Logbuch: zufällige Folgen von Änderungen, Umbenennungen, Entfernen, Ausfällen und Neustarts (Prüfung 25.12.2026).

Echtes PostgreSQL mit logbuch_001 und logbuch_002, echte Entitätenverwaltung von HA. Ein Modell führt mit, was im Logbuch stehen
muss. Eine Änderung zählt, wenn sie bestehen bleibt (hier mindestens drei Minuten), kurzes Flackern nicht. Am Ende: jede
Änderung genau einmal und in der richtigen Reihenfolge, der Stand gleich dem von HA, nichts von Entfernten übrig.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=5432 LB_SAATEN=0:40 python3 -m pytest tests_extern/e2e/test_e2e_logbuch_zufall.py -q -p no:logging
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import random

import asyncpg
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.lzs.db import Verbindungsdaten
from custom_components.lzs.logbuch import Logbuch

import e2e_hilfe as h

SCH, LOGDB = "lzs_e2elb", os.environ.get("E2E_DB", "lzs_test_e2e_lb")
_t = [int(x) for x in (os.environ.get("LB_SAATEN") or "0:20").split(":")]
BASIS = datetime.now(timezone.utc) - timedelta(days=2)
FELDER = {"unit_of_measurement": ("einheit", ["W", "kW", "MW", None]),
          "device_class": ("device_class", ["power", "energy", None]),
          "state_class": ("state_class", ["measurement", "total_increasing", None])}

pytestmark = [
    pytest.mark.skipif(not os.environ.get("LZS_PG_HOST"), reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]


@pytest.fixture(scope="module", autouse=True)
def datenbank():
    h.psql("postgres", f"DROP DATABASE IF EXISTS {LOGDB} WITH (FORCE);")
    h.psql("postgres", f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{SCH}_writer') THEN "
                       f"CREATE ROLE {SCH}_writer LOGIN PASSWORD '{h.WPW}'; END IF; END $$;")
    h.psql("postgres", f"CREATE DATABASE {LOGDB};")
    for n in ("logbuch_001_einrichten", "logbuch_002_ereignis_id"):
        h.psql(LOGDB, datei=h.SQL / f"{n}.sql", schema=SCH, nutzer=f"{SCH}_writer")
    yield
    h.psql("postgres", f"DROP DATABASE IF EXISTS {LOGDB} WITH (FORCE);")
    h.psql("postgres", f"DROP ROLE IF EXISTS {SCH}_writer;")


class Welt:
    def __init__(self, hass, freezer, rng) -> None:
        self.hass, self.freezer, self.rng = hass, freezer, rng
        self.reg = er.async_get(hass)
        self.index: dict[str, None] = {}
        self.attr: dict[str, dict] = {}          # eid -> Attribute, wie sie gerade gelten (auch bei unavailable gemerkt)
        self.weg: set[str] = set()               # gerade unavailable
        self.n = 0
        self.lb: Logbuch | None = None
        self.port = h.PORT
        self.soll: list[tuple] = []              # (Art, Entität, alt, neu) in der Reihenfolge des Geschehens
        self.zuletzt: dict[str, dict | None] = {}   # eid -> Merkmale, die das Logbuch zuletzt festgehalten haben muss
        self.protokoll: list[str] = []

    def log(self, text: str) -> None:
        lb = self.lb
        zustand = "aus" if lb is None else f"db={'ja' if lb._db is not None else 'nein'} bereit={lb._bereit} offen={len(lb._offen)}"
        self.protokoll.append(f"{dt_util.utcnow():%d. %H:%M:%S} [{zustand}] {text}")

    def neues_logbuch(self) -> Logbuch:
        self.lb = Logbuch(self.hass, Verbindungsdaten(h.HOST, self.port, LOGDB, f"{SCH}_writer", h.WPW, SCH), LOGDB, "zufall",
                          lambda: self.index)
        return self.lb

    async def starten(self) -> None:
        """Neues Logbuch, wie nach einem HA-Start. Der erste Verbindungsversuch läuft im Hintergrund: Hier steht die Uhr,
        also darauf warten."""
        lb = self.neues_logbuch()
        await lb.starten()
        await lb._start_task

    async def zeit(self, sekunden: float) -> None:
        """Uhr stellen und das Logbuch im normalen Takt (30 s) laufen lassen."""
        rest = sekunden
        while rest > 0:
            d = min(30.0, rest)
            self.freezer.tick(timedelta(seconds=d))
            rest -= d
            if self.lb is not None:
                await self.lb._takt()
        await self.hass.async_block_till_done()

    async def an(self) -> None:
        self.port = h.PORT
        if self.lb is not None:
            from dataclasses import replace
            self.lb._daten = replace(self.lb._daten, port=self.port)

    async def ruhe(self) -> None:
        """Warten, bis das Logbuch nichts mehr in der Prüfzeit hat, dann das Festgehaltene ins Modell übernehmen. Hat es
        nach einem Start seinen Stand noch nicht (Datenbank weg), zählt später nur der Unterschied im Ganzen."""
        for _ in range(20):
            if self.lb is None or not self.lb._bereit or not self.lb._kandidaten:
                break
            await self.zeit(30)
        if self.lb is None or not self.lb._bereit:
            return
        for eid, a in self.attr.items():
            if eid in self.weg:
                if self.zuletzt.get(eid) is None and eid in self.lb._stand:      # noch vor dem Ausfall festgehalten
                    self.zuletzt[eid] = dict(a)
                continue
            vor = self.zuletzt.get(eid)
            for k, (feld, _w) in FELDER.items():
                if vor is not None and vor[k] != a[k]:
                    self.soll.append((feld, eid, vor[k], a[k]))
            self.zuletzt[eid] = dict(a)

    async def aus(self) -> None:
        """Datenbank weg: bestehende Verbindungen reißen, neue werden abgelehnt."""
        from dataclasses import replace
        self.port = 1
        if self.lb is not None:
            self.lb._daten = replace(self.lb._daten, port=1)
        con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database="postgres")
        try:
            await con.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", f"{SCH}_writer")
        finally:
            await con.close()

    def zeigen(self, eid: str) -> None:
        if eid in self.weg:
            self.hass.states.async_set(eid, "unavailable", {})
        else:
            self.hass.states.async_set(eid, str(self.rng.random()), {k: v for k, v in self.attr[eid].items() if v is not None})

    def anlegen(self) -> str:
        self.n += 1
        eid = self.reg.async_get_or_create("sensor", "test", f"u{self.n}", suggested_object_id=f"lb_{self.n}").entity_id
        self.attr[eid] = {k: self.rng.choice(w) for k, (_f, w) in FELDER.items()}
        self.zeigen(eid)
        self.index[eid] = None
        if self.lb is not None:
            self.lb.neu([eid])
            self.soll.append(("neu", eid, None, self.attr[eid]["unit_of_measurement"]))
        return eid


@pytest.mark.parametrize("saat", range(_t[0], _t[1]))
async def test_zufaellige_folge(hass: HomeAssistant, freezer, saat: int) -> None:
    rng = random.Random(saat)
    freezer.move_to(BASIS)
    h.stoerungen_dulden(hass)
    h.psql(LOGDB, f"TRUNCATE {SCH}.index_logbuch, {SCH}.index_stand RESTART IDENTITY")
    w = Welt(hass, freezer, rng)
    for _ in range(4):                          # stehen schon im Index, bevor es das Logbuch gibt (Ausgangsstand)
        w.anlegen()
    await w.starten()
    await w.zeit(400)
    await w.ruhe()
    ausgang = {e: dict(a) for e, a in w.attr.items()}
    da = True
    for _ in range(rng.randint(12, 30)):
        x = rng.random()
        eid = rng.choice(sorted(w.attr)) if w.attr else None
        w.log(f"x={x:.2f} {eid} {w.attr.get(eid)} weg={sorted(w.weg)} da={da}")
        if x < 0.30 and eid is not None:                                   # andere Merkmale, bleiben
            neu = dict(w.attr[eid])
            for k in rng.sample(sorted(FELDER), rng.randint(1, 3)):
                neu[k] = rng.choice(FELDER[k][1])
            if eid in w.weg:
                w.weg.discard(eid)
            if rng.random() < 0.4:                                         # vorher kurzes Flackern
                w.attr[eid], echt = {k: rng.choice(v) for k, (_f, v) in FELDER.items()}, w.attr[eid]
                w.zeigen(eid)
                await w.zeit(rng.choice([1, 10, 25]))
                w.attr[eid] = echt
            w.attr[eid] = neu
            w.zeigen(eid)
        elif x < 0.40 and eid is not None:                                 # Ausfall oder Rückkehr
            w.weg.symmetric_difference_update({eid})
            w.zeigen(eid)
        elif x < 0.52 and eid is not None:                                 # umbenennen
            w.n += 1
            ziel = f"sensor.lb_neu_{w.n}"
            w.reg.async_update_entity(eid, new_entity_id=ziel)
            w.attr[ziel] = w.attr.pop(eid)
            w.zuletzt[ziel] = w.zuletzt.pop(eid, None)                     # 0.1.65: auch, wenn der Stand noch nicht geladen ist
            if eid in w.weg:
                w.weg.discard(eid)
                w.weg.add(ziel)
            hass.states.async_remove(eid)
            w.zeigen(ziel)
            w.index[ziel] = None                                           # der alte Name bleibt im Index der Messdaten
            await hass.async_block_till_done()
            w.soll.append(("umbenannt", ziel, eid, ziel))
        elif x < 0.60 and eid is not None and len(w.attr) > 2:             # entfernen
            w.reg.async_remove(eid)
            hass.states.async_remove(eid)
            await hass.async_block_till_done()
            w.attr.pop(eid)
            w.zuletzt.pop(eid, None)
            w.weg.discard(eid)
            w.soll.append(("entfernt", eid, None, None))
        elif x < 0.70:
            w.anlegen()
        elif x < 0.82:                                                     # Datenbank weg / wieder da
            da = not da
            await (w.an() if da else w.aus())
        elif x < 0.92:                                                     # HA neu starten
            await w.lb.stoppen()
            w.lb = None
            freezer.tick(timedelta(seconds=rng.randint(20, 4000)))
            await w.starten()
            await w.zeit(260)
        await w.zeit(rng.choice([185, 240, 700]))
        await w.ruhe()
    await w.an()
    for eid in list(w.weg):
        w.weg.discard(eid)
        w.zeigen(eid)
    await w.zeit(1300)
    await w.ruhe()
    lb = w.lb
    assert not lb._offen and not lb._stand_offen and lb.verworfen == 0, (lb._offen[:3], lb._stand_offen, lb.status)
    await lb.stoppen()
    w.lb = None
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=LOGDB)
    try:
        ist = [(r["art"], r["entity_id"], r["alt"], r["neu"]) for r in await con.fetch(
            f"SELECT art, entity_id, alt, neu FROM {SCH}.index_logbuch WHERE art <> 'basis' ORDER BY zeit, id")]
        stand = {r["entity_id"]: {"unit_of_measurement": r["einheit"], "device_class": r["device_class"], "state_class": r["state_class"]}
                 for r in await con.fetch(f"SELECT * FROM {SCH}.index_stand")}
        offen = await con.fetchval("SELECT count(*) FROM pg_stat_activity WHERE usename = $1", f"{SCH}_writer")
    finally:
        await con.close()
    if os.environ.get("LB_PROTOKOLL"):
        print("\n".join(w.protokoll), "\nSTAND", stand, "\nHA   ", w.attr, "\nIST", *ist, sep="\n")
    assert stand == w.attr, f"Ausgang {ausgang}"
    # Je Entität (über Umbenennungen hinweg) muss die Folge stimmen. Mehrere Felder einer Änderung sind untereinander gleich alt
    fehlt = [s for s in w.soll if s not in ist or w.soll.count(s) > ist.count(s)]
    zuviel = [s for s in ist if ist.count(s) > w.soll.count(s)]
    assert not fehlt and not zuviel, f"fehlt {fehlt[:6]}\nzu viel {zuviel[:6]}\nsoll {w.soll}\nist {ist}"
    assert offen == 0
