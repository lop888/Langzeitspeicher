"""0.1.64: Zufallstest mit Labels, umbenannten Entitäten und dem Beta-Betrieb „nur Entitäten mit Test-Label“.

Dasselbe Modell wie in test_fehler_zufall_0164, dazu entscheidet hier die Entitäten-Liste von HA mit. Außerdem werden
alle Messwerte nachgerechnet, nicht nur der letzte:

  7. Jede Zeile trägt den Wert, den die Entität zu diesem Zeitpunkt hatte, und war da erlaubt.
  8. Jede Änderung einer gespeicherten Entität kommt an.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import random
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, label_registry as lr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import BOOL_DOMAINS
from custom_components.lzs.logik import wert_aufteilen
import test_fehler_zufall_0164 as modell
from schreiber_teile import im_schreiber
from test_fehler_zufall_0164 import (
    UNGUELTIG,
    ZIELE,
    Lauf,
    _ausfall,
    _profile,
    _regel,
    _trifft,
    ablauf,
    beginn,
    freigabe,
    kuerzen_text,
)

SAATEN = int(os.environ.get("LZS_SAATEN", "40"))
SAAT_AB = int(os.environ.get("LZS_SAAT_AB", "0"))
LISTE = [int(x) for x in os.environ.get("LZS_LISTE", "").split(",") if x] or range(SAAT_AB, SAAT_AB + SAATEN)

EIDS = ("switch.a1", "switch.a2", "switch.b1", "switch.b9", "sensor.c1", "sensor.c2")   # b1 heißt nach dem Umbenennen b9
LABELS = ("raus", "rein", "test", "egal")
NAMEN = {"labels", "geraet", "beta"}        # steht nicht in den Einstellungen, sondern in HA


def _labels(opt: dict, eid: str) -> set[str]:
    return {*opt["labels"][eid], *(opt["geraet"] if eid.startswith("sensor.") else ())}


def _gespeichert(opt: dict, eid: str, t: datetime | None) -> bool:
    r, _p = _regel(opt, eid, "entitaet", t)
    if r == "gesperrt":
        return False
    da = _labels(opt, eid)
    if opt["beta"]:
        if not opt["beta_aktiv"]:
            return False
        if opt["beta_modus"] == "nur_label":
            return "test" in da
    if r == "erlaubt":
        return True
    if "raus" in da:
        return False
    if "rein" in da:
        return True
    return not _trifft(opt["exc_globs"], eid) and opt["standard"] == "alles"


def folge(saat: int, laenge: int = 45) -> list[tuple]:
    z = random.Random(saat)

    def einige() -> list[str]:
        return sorted(z.sample(LABELS, z.choice((0, 0, 1, 1, 2))))

    opt = {"profile": _profile(z), "nie_senden": [], "immer_senden": [], "fehler_ausnahmen": [], "exc_globs": [],
           "fehler_entitaeten": True, "standard": z.choice(("alles", "alles", "nichts")), "exc_labels": ["raus"],
           "inc_labels": ["rein"], "beta": z.random() < 0.6, "beta_aktiv": True, "beta_label": "test",
           "beta_modus": z.choice(("durchgehend", "nur_label", "nur_label")),
           "labels": {e: einige() for e in EIDS}, "geraet": einige()}
    opt["labels"]["switch.b9"] = opt["labels"]["switch.b1"]
    aus: list[tuple] = [("start", beginn(z), opt)]
    name = "switch.b1"
    for _ in range(laenge):
        w = z.random()
        da = [e for e in EIDS if e not in ("switch.b1", "switch.b9") or e == name]
        if w < 0.40:
            aus.append(("zustand", z.choice(da), z.choice(("wert", "wert", "unknown", "unavailable", "unavailable"))))
        elif w < 0.56:
            aus.append(("warten", z.choice((1, 3, 7, 12, 40, 61, 95, 200, 290, 310, 900, 4000, 14000))))
        elif w < 0.60:
            aus.append(("grenze", z.choice((1, 20, 45, 70, 100, 310))))
        elif w < 0.76:
            # Labels ändern, an einer Entität oder am Gerät – auch kurz weg und wieder da
            wo = z.choice((*da, "geraet"))
            vorher = opt
            neu = einige()
            opt = {**opt, "geraet": neu} if wo == "geraet" else {**opt, "labels": {**opt["labels"], wo: neu}}
            if wo == name:
                opt["labels"] = {**opt["labels"], "switch.b1": neu, "switch.b9": neu}
            aus.append(("optionen", opt))
            if z.random() < 0.3:
                aus += [("warten", z.choice((2, 8, 30, 100))), ("optionen", vorher)]
                opt = vorher
        elif w < 0.84:
            opt = {**(freigabe(z, opt) if z.random() < 0.3 else {**opt, "profile": _profile(z)}),
                   "standard": z.choice(("alles", "alles", "nichts"))}
            aus.append(("optionen", opt))
        elif w < 0.89:
            feld = z.choice(("nie_senden", "immer_senden", "fehler_ausnahmen", "exc_globs"))
            opt = {**opt, feld: z.sample(ZIELE, z.choice((0, 0, 1))), "fehler_entitaeten": z.random() < 0.93}
            aus.append(("optionen", opt))
        elif w < 0.91:
            if z.random() < 0.5:
                opt = {**opt, "beta_modus": z.choice(("durchgehend", "nur_label"))}
            elif opt["beta"]:       # Aufzeichnung der Beta aus und später wieder an
                opt = {**opt, "beta_aktiv": not opt["beta_aktiv"]}
            aus.append(("optionen", opt))
        elif w < 0.94:
            neu = "switch.b9" if name == "switch.b1" else "switch.b1"
            aus.append(("umbenennen", name, neu))
            name = neu
        elif w < 0.97:
            aus.append(("neustart", z.random() < 0.7, {e: z.choice(("wert", None, None, "unavailable")) for e in da}))
        else:
            aus.append(("db", z.random() < 0.4))
    return aus


class LabelLauf(Lauf):
    """Führt Labels und Namen in der Entitäten-Liste von HA und schreibt den Verlauf jeder Entität mit."""

    registry_ab: datetime | None = None

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self.verlauf: dict[str, list[tuple[datetime, str | None]]] = {e: [] for e in EIDS}
        self.muss: list[tuple[str, datetime, str]] = []
        self.gesperrt: dict[str, tuple[datetime, datetime | None]] = {}
        self.ohne_stand = False
        for name in LABELS:
            assert lr.async_get(hass).async_create(name).label_id == name
        self.fremd = MockConfigEntry(domain="demo")
        self.fremd.add_to_hass(hass)
        self.geraet = dr.async_get(hass).async_get_or_create(config_entry_id=self.fremd.entry_id, identifiers={("demo", "g")})
        for e in EIDS[:3] + EIDS[4:]:
            d, n = e.split(".")
            er.async_get(hass).async_get_or_create(d, "demo", n, suggested_object_id=n, config_entry=self.fremd,
                                                   device_id=self.geraet.id if d == "sensor" else None)
        hass.bus.async_listen("state_changed", self._mitschreiben)

    def _mitschreiben(self, event) -> None:
        neu, eid = event.data["new_state"], event.data["entity_id"]
        if eid in self.verlauf:
            self.verlauf[eid].append((neu.last_updated if neu is not None else self.jetzt, neu.state if neu is not None else None))
            if neu is not None and neu.state not in UNGUELTIG and _gespeichert(self.opt, eid, self.jetzt):
                self.muss.append((eid, neu.last_updated, neu.state))

    def einstellungen(self, opt: dict) -> dict:
        reg, geraete = er.async_get(self.hass), dr.async_get(self.hass)
        for e in EIDS:
            if (r := reg.async_get(e)) is not None and r.labels != set(opt["labels"][e]):
                reg.async_update_entity(e, labels=set(opt["labels"][e]))
                self.registry_ab = self.jetzt + timedelta(seconds=10)
        if geraete.async_get(self.geraet.id).labels != set(opt["geraet"]):
            geraete.async_update_device(self.geraet.id, labels=set(opt["geraet"]))
            self.registry_ab = self.jetzt + timedelta(seconds=10)
        return {k: v for k, v in opt.items() if k not in NAMEN}

    def termine(self) -> tuple[datetime, ...]:
        if self.registry_ab is None and self.s._vorschau_spaeter is not None:
            self.registry_ab = self.jetzt + timedelta(seconds=10)       # beim Einrichten legt lzs selbst Entitäten an
        return () if self.registry_ab is None else (self.registry_ab,)

    def termin(self) -> None:
        if self.registry_ab is not None and self.jetzt >= self.registry_ab:
            self.registry_ab = None
            if (weg := self.s._vorschau_spaeter) is not None:
                weg()
                self.s._vorschau_verzoegert(self.jetzt)

    async def sonst(self, schritt: tuple) -> None:
        assert schritt[0] == "umbenennen"
        _, alt, neu = schritt
        wert = self.zustand(alt)
        self.jetzt += timedelta(milliseconds=10)
        er.async_get(self.hass).async_update_entity(alt, new_entity_id=neu)
        self.registry_ab = self.jetzt + timedelta(seconds=10)
        self.hass.states.async_remove(alt)
        await self.hass.async_block_till_done()
        self.ungueltig_seit.pop(alt, None)
        self.aufgehoben.pop(alt, None)
        if wert is not None:
            self.jetzt += timedelta(milliseconds=5)
            await self.setzen(neu, wert if wert in UNGUELTIG else "wert")

    def merken(self, vorher: dict, jetzt: dict) -> None:
        """Wie im Grundmodell, nur gilt ein Label, das binnen zehn Sekunden wieder weg ist, als nie gesetzt."""
        for e in EIDS:
            if vorher is jetzt or self.zustand(e) not in UNGUELTIG:
                continue
            a, b = _ausfall(vorher, e, self.jetzt)[0], _ausfall(jetzt, e, self.jetzt)[0]
            if a == "ja" != b:
                self.gesperrt[e] = (self.jetzt, self.aufgehoben.pop(e, None))
            elif a != "ja" == b:
                seit, davor = self.gesperrt.pop(e, (None, None))
                if vorher["beta"] and not vorher["beta_aktiv"]:
                    pass            # Aufzeichnung wieder eingeschaltet: wie ein Neustart, laufende Ausfälle zählen gleich
                elif seit is None or (self.jetzt - seit).total_seconds() > 10:
                    self.aufgehoben.setdefault(e, self.jetzt)
                elif davor is not None:
                    self.aufgehoben[e] = davor

    async def optionen_setzen(self, neu: dict) -> None:
        self.jetzt += timedelta(milliseconds=10)        # nichts geschieht im selben Augenblick
        # Bekannte Grenze: HA startet ohne db-server, und die Beta-Aufzeichnung geht aus, bevor er da ist. Was dort offen ist,
        # hat lzs dann nie erfahren, und solange es nicht aufzeichnet, rührt es die Liste nicht an (sie kann einem anderen gehören)
        self.ohne_stand = not neu["beta_aktiv"] and (self.ohne_stand or self.opt["beta_aktiv"] and self.s._startbestand_offen)
        await super().optionen_setzen(neu)

    async def neustart(self, trennen: bool, danach: dict) -> None:
        self.jetzt += timedelta(milliseconds=10)
        await super().neustart(trennen, danach)

    def pruefen(self) -> None:
        if self.registry_ab is None and not self.ohne_stand:        # Labels wirken nach 10 Sekunden
            # eine umbenannte Entität hat unter dem alten Namen kein Label mehr, ihr Ausfall endet als „verschwunden“
            super().pruefen(tuple(e for e in EIDS if self.zustand(e) is not None))

    def durfte(self, e: str, seit: datetime) -> bool:
        """War die Entität erlaubt, solange dieser Wert galt? Wird lzs neu geladen, kommt ein inzwischen erlaubter Wert mit
        dem Zeitpunkt seiner letzten Änderung nach – der kann noch in der Sperre liegen."""
        bis = min((t for t, _w in self.verlauf[e] if t > seit), default=self.jetzt)
        for i, (t, o) in enumerate(self.optionen):
            von, ende = max(t, seit), min(self.optionen[i + 1][0] if i + 1 < len(self.optionen) else bis, bis)
            if von <= ende and any(_gespeichert(o, e, von + timedelta(minutes=5 * n))
                                   for n in range(int((ende - von).total_seconds() // 300) + 1)):
                return True
        return False

    async def ruhe(self) -> None:
        await super().ruhe()
        if self.ohne_stand:
            self.befunde = [b for b in self.befunde if b[0] not in "14"]
        for e in EIDS:
            nr = self.db.register.get(e, (None,))[0]
            zeilen = sorted((r for r in self.db.messung if r[1] == nr), key=lambda r: r[0]) if nr is not None else []
            d = e.split(".")[0]
            for r in zeilen:
                damals = [w for t, w in self.verlauf[e] if t <= r[0]]
                if not damals or damals[-1] is None or wert_aufteilen(d, damals[-1], BOOL_DOMAINS) != (r[2], r[3]):
                    self.befunde.append(f"7: {e} {r[0]:%H:%M:%S} = {r[2:4]}, da war {damals[-1:]}")
                elif not self.durfte(e, r[0]):
                    self.befunde.append(f"7: {e} {r[0]:%H:%M:%S} = {r[2:4]}, da war die Entität gesperrt")
            da = {(r[0], r[2], r[3]) for r in zeilen}
            for eid, t, w in self.muss:
                if eid == e and (t, *wert_aufteilen(d, w, BOOL_DOMAINS)) not in da:
                    self.befunde.append(f"8: {e} {t:%H:%M:%S} = {w} fehlt")


@pytest.mark.parametrize("saat", LISTE)
async def test_labels_und_beta_betrieb(hass: HomeAssistant, saat: int) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    schritte = folge(saat)
    with (im_schreiber("BETA", schritte[0][2]["beta"]), patch.object(modell, "EIDS", EIDS),
          patch.object(modell, "_gespeichert", _gespeichert)):
        befunde = await ablauf(hass, schritte, LabelLauf)
    assert not befunde, f"Saat {saat}:\n" + "\n".join(befunde[:12]) + "\n" + kuerzen_text(schritte)
