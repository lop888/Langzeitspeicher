"""0.1.65: Alle kurzen Abläufe statt zufälliger – jede Regel, jedes Ereignis, jede Reihenfolge.

Die Zufallstests (test_fehler_zufall_0164) treffen seltene Kombinationen fast nie: Am 25.12.2026 fiel erst beim Nachdenken auf,
dass ein Freigabe-Profil mit Zeitfenster nie geprüft war. Darum hier jede Kombination aus Anfangsregel (30), Anfangszustand (2)
und zwei Ereignissen (47 × 47), zusammen 132.540 Abläufe, geprüft mit demselben Modell, dazu jeder Wert und Beginn und Ende
jedes Ausfalls. Normal läuft jeder 97. Alle: LZS_JEDER=1 (45 Minuten; LZS_TEIL=0/2 ist die erste Hälfte). Mit drei Ereignissen
(LZS_TIEFE=3) sind es sechs Millionen, davon nur eine Stichprobe: LZS_JEDER=101.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
import itertools
import os
import pathlib
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import BOOL_DOMAINS, SPERRE_KARENZ_S
from custom_components.lzs.logik import wert_aufteilen
import test_fehler_zufall_0164 as modell
from test_fehler_zufall_0164 import STARTSPERRE, UNGUELTIG, Lauf, _ausfall, _gespeichert, ablauf, kuerzen_text
from test_profile_0129 import P

E = "sensor.c1"
KONTROLLE = "switch.b1"       # ohne jede Regel: muss immer stimmen
START = datetime(2026, 11, 10, 11, 0, 5, tzinfo=UTC)        # 12:00:05 Uhr
AN = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "10:00"}, "ende": {"bezug": "uhr", "zeit": "12:20"}}
AUS = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "12:20"}, "ende": {"bezug": "uhr", "zeit": "14:00"}}
LEER = {"profile": [], "nie_senden": [], "immer_senden": [], "fehler_ausnahmen": [], "exc_globs": [], "fehler_entitaeten": True}


def _p(prio: int, art: str, was: str, wann: dict | None = None, dauer: int = 0) -> dict:
    return P(id=f"p{prio}", name=f"P{prio}", prio=prio, art=art, was=was, wann=wann or {"typ": "immer"}, mindestdauer=dauer, ziele=[E])


def regeln() -> dict[str, dict]:
    aus: dict[str, dict] = {
        "nichts": {}, "Ausnahme": {"fehler_ausnahmen": [E]}, "Ausschluss": {"exc_globs": [E]}, "nie": {"nie_senden": [E]},
        "immer trotz Ausschluss": {"immer_senden": [E], "exc_globs": [E]},
        "immer trotz Sperre": {"immer_senden": [E], "profile": [_p(5, "sperre", "fehler"), _p(6, "sperre", "entitaet")]},
        "Fehler aus": {"fehler_entitaeten": False},
        "Sperre Fehler": {"profile": [_p(5, "sperre", "fehler")]},
        "Sperre Werte": {"profile": [_p(5, "sperre", "entitaet")]},
        "Mindestdauer": {"profile": [_p(5, "sperre", "fehler", dauer=90)]},
        "Freigabe Fehler trotz Ausnahme": {"fehler_ausnahmen": [E], "profile": [_p(5, "freigabe", "fehler")]},
        "Freigabe Werte trotz Ausschluss": {"exc_globs": [E], "profile": [_p(5, "freigabe", "entitaet")]}}
    for n, w in (("an", AN), ("aus", AUS)):
        aus |= {
            f"Sperre Fehler, Fenster {n}": {"profile": [_p(5, "sperre", "fehler", w)]},
            f"Sperre Werte, Fenster {n}": {"profile": [_p(5, "sperre", "entitaet", w)]},
            f"Mindestdauer, Fenster {n}": {"profile": [_p(5, "sperre", "fehler", w, 90)]},
            f"Mindestdauer, Fenster {n}, sonst Sperre": {"profile": [_p(5, "sperre", "fehler", w, 90), _p(9, "sperre", "fehler")]},
            f"Freigabe Fehler, Fenster {n}, sonst Ausnahme": {"fehler_ausnahmen": [E], "profile": [_p(5, "freigabe", "fehler", w)]},
            f"Freigabe Fehler, Fenster {n}, sonst Sperre": {"profile": [_p(5, "freigabe", "fehler", w), _p(9, "sperre", "fehler")]},
            f"Freigabe Werte, Fenster {n}, sonst Ausschluss": {"exc_globs": [E], "profile": [_p(5, "freigabe", "entitaet", w)]},
            f"Freigabe Werte, Fenster {n}, sonst Sperre": {"profile": [_p(5, "freigabe", "entitaet", w), _p(9, "sperre", "entitaet")]}}
    aus["Werte bis 12:20 gesperrt, danach die Ausfälle"] = {"profile": [_p(5, "sperre", "entitaet", AN), _p(6, "sperre", "fehler", AUS)]}
    aus["Ausfälle bis 12:20 gesperrt, danach die Werte"] = {"profile": [_p(5, "sperre", "fehler", AN), _p(6, "sperre", "entitaet", AUS)]}
    return {n: {**LEER, **o} for n, o in aus.items()}


REGELN = regeln()
EREIGNISSE: dict[str, list[tuple]] = {
    "Wert": [("zustand", E, "wert")], "unbekannt": [("zustand", E, "unknown")], "weg": [("zustand", E, "unavailable")],
    "entfernt": [("entfernen", E)],
    "12 s": [("warten", 12)], "95 s": [("warten", 95)], "310 s": [("warten", 310)],
    "bis kurz vor die Grenze": [("grenze", 20)], "über die Grenze": [("grenze", 5), ("warten", 80)],
    "Neustart, trennt sich": [("neustart", True, {E: None, KONTROLLE: None})],
    "Neustart, danach weg": [("neustart", True, {E: "unavailable", KONTROLLE: None})],
    "Neustart ohne Trennen": [("neustart", False, {E: None, KONTROLLE: None})],
    "Neustart, danach da": [("neustart", False, {E: "wert", KONTROLLE: None})],
    "Neustart über die Grenze": [("grenze", 40), ("neustart", True, {E: "unavailable", KONTROLLE: None}), ("warten", 90)],
    "db-server weg": [("db", True)], "db-server da": [("db", False), ("warten", 65)],
    "Neustart ohne db-server": [("db", True), ("neustart", True, {E: None, KONTROLLE: None}), ("warten", 65)],
    **{f"Regel: {n}": [("optionen", o)] for n, o in REGELN.items()}}


class KurzLauf(Lauf):
    """Dazu jeder einzelne Wert und wann Ausfälle beginnen und enden."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self.verlauf: dict[str, list[tuple[datetime, str | None]]] = {e: [] for e in modell.EIDS}
        self.muss: list[tuple[str, datetime, str]] = []
        self.anlass: list[datetime] = []            # Einstellungen geändert, neu gestartet
        self.ohne_db = False
        self.weg = hass.bus.async_listen("state_changed", self._mitschreiben)

    def _mitschreiben(self, event) -> None:
        neu, eid = event.data["new_state"], event.data["entity_id"]
        if eid in self.verlauf:
            self.verlauf[eid].append((neu.last_updated if neu is not None else self.jetzt, neu.state if neu is not None else None))
            if neu is not None and neu.state not in UNGUELTIG and _gespeichert(self.opt, eid, self.jetzt):
                self.muss.append((eid, neu.last_updated, neu.state))

    def vor(self, schritt: tuple) -> None:
        self.ohne_db |= schritt == ("db", True)
        self.jetzt += timedelta(milliseconds=10)        # nichts geschieht im selben Augenblick

    async def optionen_setzen(self, neu: dict) -> None:
        self.anlass.append(self.jetzt)
        await super().optionen_setzen(neu)

    async def neustart(self, trennen: bool, danach: dict) -> None:
        self.anlass.append(self.jetzt)
        await super().neustart(trennen, danach)

    def durfte(self, e: str, seit: datetime) -> bool:
        bis = min((t for t, _w in self.verlauf[e] if t > seit), default=self.jetzt)
        for i, (t, o) in enumerate(self.optionen):
            von, ende = max(t, seit), min(self.optionen[i + 1][0] if i + 1 < len(self.optionen) else bis, bis)
            if von <= ende and any(_gespeichert(o, e, von + timedelta(minutes=n)) for n in range(int((ende - von).total_seconds() // 60) + 1)):
                return True
        return False

    def _regeln_am(self, t: datetime) -> dict:
        return [o for z, o in self.optionen if z <= t][-1]

    def beginn_soll(self, e: str, beginn: datetime, zu: datetime | None) -> datetime:
        """Frühester Zeitpunkt, ab dem der Ausfall, der bei beginn läuft, zählen durfte. zu: Eine Sperre dazwischen hat ihn beendet
        (ob zu Recht, prüft 10), dann erst wieder danach."""
        # Der Ausfall läuft, seit der Zustand zuletzt ungültig wurde …
        seit = beginn
        for t, w in self.verlauf[e]:
            if t <= beginn:
                seit = t if w in UNGUELTIG and (seit is None or not self._ungueltig_vor(e, t)) else seit if w in UNGUELTIG else None
        t = max(seit, zu or seit) if seit is not None else beginn
        # … und zählt ab der ersten Minute, zu der die Regeln es zulassen und HA läuft
        while t < beginn:
            frei = [b for a, b in self.stopp if a <= t < b]
            if frei:
                t = max(frei)
            elif self._zaehlt_ab(e, t, sofort=t == seit):
                return t
            else:
                t = min([t.replace(second=0, microsecond=0) + timedelta(minutes=1), *[z for z, _o in self.optionen if z > t]])
        return min(t, beginn)

    def frist(self, soll: datetime) -> datetime:
        """So spät darf er höchstens dastehen: nach der Wartezeit für verschobene Sperren und dem nächsten Minutentakt. Startet HA in
        dieser Zeit neu, dann nach dessen Startsperre."""
        bis = soll + timedelta(seconds=SPERRE_KARENZ_S + 61)
        for a, b in self.stopp:
            if a < bis and b > soll:
                bis = max(bis, b + timedelta(seconds=61))
        return bis

    def _zaehlt_ab(self, e: str, t: datetime, sofort: bool) -> bool:
        """Zählt ein Ausfall ab t? Dafür darf ihn bis dahin nichts wieder sperren: während seiner Mindestdauer und, wenn er nicht in
        diesem Augenblick begann (sofort), bis zur Frist – so lange kann eine Sperre in ein anderes Profil verschoben werden."""
        art, dauer = _ausfall(self._regeln_am(t), e, t)
        if art != "ja":
            return False
        ende = t + timedelta(seconds=dauer)
        if dauer and any(t <= a <= ende for a, _b in self.stopp):
            return False
        ende = max(ende, t if sofort else self.frist(t))
        minuten = (t.replace(second=0, microsecond=0) + timedelta(minutes=n) for n in range(1, int((ende - t).total_seconds() // 60) + 2))
        return all(_ausfall(self._regeln_am(z), e, z)[0] == "ja"
                   for z in (*minuten, *(z for z, _o in self.optionen)) if t < z <= ende)

    def _ungueltig_vor(self, e: str, t: datetime) -> bool:
        davor = [w for z, w in self.verlauf[e] if z < t]
        return bool(davor) and davor[-1] in UNGUELTIG

    async def ruhe(self) -> None:
        await super().ruhe()
        self.weg()
        for e in modell.EIDS:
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
            vorher, zu = 0, None
            for t, code in self.zeilen(e) and sorted(self.zeilen(e)):
                if code and not vorher and not self.ohne_db:
                    soll = self.beginn_soll(e, t, zu)
                    if t > self.frist(soll):
                        self.befunde.append(f"9: {e} Ausfall beginnt {t:%H:%M:%S}, er zählte schon ab {soll:%H:%M:%S}")
                elif not code:
                    zu = t
                    grund = [z for z, w in self.verlauf[e] if w not in UNGUELTIG and abs((z - t).total_seconds()) < 1]
                    grund += [z for z in self.anlass if abs((z - t).total_seconds()) < 1]
                    grund += [b for a, b in self.stopp if a <= t <= b + timedelta(seconds=STARTSPERRE)]
                    if not grund and not self.ohne_db and self.zustand(e) is not None:
                        self.befunde.append(f"10: {e} Ausfall endet {t:%H:%M:%S} ohne Anlass")
                vorher = code


def folgen(tiefe: int = 2):
    """(Name, Schritte) für jede Anfangsregel, jeden Anfangszustand und jede Reihenfolge von Ereignissen."""
    if NUR:
        alle = [tuple(z.split(" / ")) for z in pathlib.Path(NUR).read_text(encoding="utf-8").splitlines() if z]
    else:
        alle = ((rn, anfang, *namen) for rn, anfang in itertools.product(REGELN, ("wert", "unavailable"))
                for namen in itertools.product(EREIGNISSE, repeat=tiefe))
    for rn, anfang, *namen in alle:
        schritte = [("start", START, REGELN[rn]), ("zustand", KONTROLLE, "wert"), ("zustand", E, "wert")]
        schritte += [("zustand", E, anfang)] if anfang != "wert" else []
        for n in namen:
            schritte += EREIGNISSE[n]
        yield " / ".join((rn, anfang, *namen)), schritte


NUR = os.environ.get("LZS_NUR")         # Datei mit Abläufen, einer je Zeile, wie sie in den Befunden stehen
JEDER = int(os.environ.get("LZS_JEDER", "1" if NUR else "97"))
TEIL, TEILE = (int(x) for x in os.environ.get("LZS_TEIL", "0/1").split("/"))
BLOECKE = 8


@pytest.mark.parametrize("block", range(BLOECKE))
async def test_alle_kurzen_ablaeufe(hass: HomeAssistant, block: int) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    schlecht, n = [], 0
    with patch.object(modell, "EIDS", (E, KONTROLLE)):
        for i, (name, schritte) in enumerate(folgen(int(os.environ.get("LZS_TIEFE", "2")))):
            if i % JEDER or (i // JEDER) % BLOECKE != block or (i // JEDER // BLOECKE) % TEILE != TEIL:
                continue
            n += 1
            if befunde := await ablauf(hass, schritte, KurzLauf):
                schlecht.append(f"{name}\n    " + "\n    ".join(befunde[:4]))
                if len(schlecht) >= int(os.environ.get("LZS_HOECHSTENS", "5")):
                    break
    assert not schlecht, f"{len(schlecht)} von {n}:\n" + "\n".join(schlecht)
