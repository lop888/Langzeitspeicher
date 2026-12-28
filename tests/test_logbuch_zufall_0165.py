"""0.1.65: Das Index-Logbuch unter zufälligen Störungen. Am Ende muss die Kette stimmen.

Je Entität und Merkmal schließt jeder Eintrag an den davor an (alt = neu des vorigen), der letzte ist der heutige Stand, keiner
steht doppelt da, und die Liste am Sensor zeigt die zehn neuesten. Das braucht kein Modell des Ablaufs und gilt trotzdem immer, auch wenn
HA abstürzt, die Datenbank mitten im Schreiben wegbleibt oder die Uhr springt.
"""

from __future__ import annotations

from datetime import timedelta
import os
import random

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.lzs import logbuch as lbmod
from custom_components.lzs.const import DOMAIN, LOGBUCH_FELDER

from test_logbuch_ablauf_0163 import START, Haus, haus  # noqa: F401 – Fixture

SAATEN = int(os.environ.get("LZS_SAATEN", "60"))
AB = int(os.environ.get("LZS_SAAT_AB", "0"))
EINHEITEN = ("W", "kW", "°C", None)
STELLEN = ("INSERT INTO index_logbuch", "INSERT INTO index_stand", "COMMIT", "NACH-COMMIT", "RUECKGABE", "count(*)", "acquire",
           "verbinden", "to_regclass", "information_schema", "index_stand", "ORDER BY zeit", "DELETE")


class Zufall:
    def __init__(self, haus: Haus, saat: int) -> None:
        self.h, self.r, self.hass = haus, random.Random(saat), haus.hass
        self.namen = [f"sensor.s{i}" for i in range(5)]
        self.weiter = 5
        self.ist: dict[str, dict] = {}            # die Merkmale, die HA zuletzt gültig zeigte
        self.ablauf: list[str] = []
        self.arten = 0

    def merken(self, was: str) -> None:
        self.ablauf.append(f"{lbmod.dt_util.utcnow():%H:%M:%S} {was}")

    def merkmale(self) -> dict:
        return {"einheit": self.r.choice(EINHEITEN), "device_class": self.r.choice(("power", None)), "state_class": self.r.choice(("measurement", None))}

    def zeigen(self, eid: str, m: dict, wert: str | None = None) -> None:
        a = {k: v for k, v in (("unit_of_measurement", m["einheit"]), ("device_class", m["device_class"]), ("state_class", m["state_class"])) if v}
        wert = wert or str(self.r.randint(0, 99999))
        if wert == "unavailable" and self.r.random() < 0.5:
            a = {}
        self.hass.states.async_set(eid, wert, a)
        if wert != "unavailable":
            self.ist[eid] = m
        self.merken(f"{eid} {wert} {a}")

    async def schritt(self) -> None:
        r, h, lb = self.r, self.h, self.h.lb
        w = r.random()
        eid = r.choice(self.namen)
        if w < 0.35:
            self.zeigen(eid, self.merkmale())
        elif w < 0.42:
            self.zeigen(eid, self.ist.get(eid) or self.merkmale())
        elif w < 0.50:
            self.zeigen(eid, self.merkmale(), "unavailable")
        elif w < 0.56:
            h.s.weg = not h.s.weg
            self.merken(f"db-server {'weg' if h.s.weg else 'da'}")
        elif w < 0.64:
            h.s.fehler_bei = [r.choice(STELLEN)]
            self.merken(f"reißt bei {h.s.fehler_bei}")
        elif w < 0.69:
            self.umbenennen(eid)
        elif w < 0.72 and len(self.namen) > 2:
            self.entfernen(eid)
        elif w < 0.76:
            neu = f"sensor.s{self.weiter}"
            self.weiter += 1
            self.namen.append(neu)
            if r.random() < 0.7:
                self.zeigen(neu, self.merkmale())
            h.index[neu] = 1
            lb.neu([neu])
            self.merken(f"neu {neu}")
        elif w < 0.79 and lb._bereit:
            self.arten += 1
            lb.art(eid, "mittel", "letzter")
            self.merken(f"art {eid}")
        elif w < 0.83:
            await self.neustart(absturz=False)
        elif w < 0.86:
            await self.neustart(absturz=True)
        await self.warten(r.choice((1, 5, 20, 45, 60, 61, 90, 200, 700)))

    def umbenennen(self, alt: str) -> None:
        neu = f"sensor.s{self.weiter}"
        self.weiter += 1
        self.namen[self.namen.index(alt)] = neu
        st = self.hass.states.get(alt)
        if st is not None:
            self.hass.states.async_remove(alt)
        self.hass.bus.async_fire(er.EVENT_ENTITY_REGISTRY_UPDATED, {"action": "update", "entity_id": neu, "old_entity_id": alt, "changes": {}})
        if self.r.random() < 0.5 and st is not None:
            self.hass.states.async_set(neu, st.state, st.attributes)
        self.h.index[neu] = self.h.index.pop(alt, 1)
        if alt in self.ist:
            m = self.ist.pop(alt)
            self.ist[neu] = m
            if self.hass.states.get(neu) is None:
                self.zeigen(neu, m)
        self.merken(f"umbenannt {alt} -> {neu}")

    def entfernen(self, eid: str) -> None:
        self.namen.remove(eid)
        self.hass.states.async_remove(eid)
        self.hass.bus.async_fire(er.EVENT_ENTITY_REGISTRY_UPDATED, {"action": "remove", "entity_id": eid})
        self.h.index.pop(eid, None)
        self.ist.pop(eid, None)
        self.merken(f"entfernt {eid}")

    async def neustart(self, absturz: bool) -> None:
        lb = self.h.lb
        self.merken("Absturz" if absturz else "Neustart")
        if absturz:                               # nichts mehr sichern, nichts mehr schreiben: nur die Anmeldungen und die Verbindung weg
            lb._gestoppt = True
            for ab in lb._abmelden:
                ab()
            lb._abmelden.clear()
            if lb._db is not None:
                await lb._db.schliessen()
        else:
            await lb.stoppen()
        self.h.freezer.tick(self.r.choice((5, 120, 4000)))
        await self.h.starten()

    async def warten(self, s: float) -> None:
        await self.hass.async_block_till_done()
        await self.h.zeit(s)


def pruefen(z: Zufall, ausgangsstand: dict) -> None:
    s, lb = z.h.s, z.h.lb
    ids = [e.get("ereignis") for e in s.log if e.get("ereignis")]
    assert len(ids) == len(set(ids)), "doppelter Eintrag"
    assert lb.offen == 0 and not lb._stand_offen and lb.status == "ok" and lb.gesamt == len(s.log)
    for eid, m in z.ist.items():
        assert s.stand.get(eid) == m, f"{eid}: Stand {s.stand.get(eid)}, HA zeigt {m}"
    assert not [e for e in s.stand if e not in z.namen], "Stand von Entitäten, die es nicht mehr gibt"
    # die Kette je Entität: über Umbenennungen hinweg, in der Reihenfolge, in der sie eingetragen wurden
    stand = {e: dict(m) for e, m in ausgangsstand.items()}
    for e in s.log:
        eid, art = e["entity_id"], e["art"]
        if art == "umbenannt":
            stand[eid] = stand.pop(e["alt"], {})
        elif art == "entfernt":
            stand.pop(eid, None)
        elif art in LOGBUCH_FELDER:
            st = stand.setdefault(eid, {})
            assert art not in st or st[art] == e["alt"], f"{eid} {art}: {e['alt']} -> {e['neu']} schließt nicht an {st[art]} an"
            assert e["alt"] != e["neu"], f"{eid} {art}: Eintrag ohne Änderung"
            st[art] = e["neu"]
    for eid, st in stand.items():
        if eid in z.ist:
            assert {k: v for k, v in z.ist[eid].items() if k in st} == st, f"{eid}: Einträge enden bei {st}, HA zeigt {z.ist[eid]}"
    # die Anzeige am Sensor
    neueste = sorted((e["zeit"] for e in s.log), reverse=True)[:10]
    gezeigt = [lbmod.dt_util.parse_datetime(e["zeit"]) for e in lb.letzte]
    assert [x.replace(microsecond=0) for x in neueste] == gezeigt, f"Sensor zeigt {gezeigt}"
    assert lb.letzte_aenderung == neueste[0]


@pytest.mark.parametrize("saat", range(AB, AB + SAATEN))
async def test_kette(haus: Haus, saat: int) -> None:  # noqa: F811
    z = Zufall(haus, saat)
    haus.index = {n: i for i, n in enumerate(z.namen)}
    haus.s.log.append({"zeit": START - timedelta(days=9), "entity_id": "*", "art": "basis", "alt": None, "neu": "5", "notiz": None, "quelle": DOMAIN})
    for n in z.namen:
        z.zeigen(n, z.merkmale())
    haus.s.stand = {n: dict(z.ist[n]) for n in z.namen}
    anfang = {n: dict(z.ist[n]) for n in z.namen}
    await haus.starten()
    try:
        for _ in range(40):
            await z.schritt()
        haus.s.weg, haus.s.fehler_bei = False, []
        for n in z.namen:                          # zum Schluss ist alles verfügbar: Dann muss auch alles stimmen
            z.zeigen(n, z.ist.get(n) or z.merkmale(), "1")
        await z.warten(900)
        pruefen(z, anfang)
    except AssertionError as e:
        log = [f"{e['zeit']:%H:%M:%S} {e['entity_id']} {e['art']} {e['alt']} -> {e['neu']} ({e['notiz']})" for e in haus.s.log]
        raise AssertionError(f"Saat {saat}: {e}\n" + "\n".join(z.ablauf + ["Einträge:", *log])) from e
