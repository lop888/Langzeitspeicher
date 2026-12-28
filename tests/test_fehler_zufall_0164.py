"""0.1.64: Die Ausfall-Erfassung im Zufallstest gegen ein eigenes, einfaches Modell.

Zufällige Folgen aus Ausfällen, geänderten Profilen und Listen, Wartezeiten, HA-Neustarts und Störungen des db-servers.
Geprüft wird nicht, wie der Schreiber es macht, sondern was der Nutzer erwartet:

  1. Was dauerhaft gesperrt oder ausgenommen ist, bekommt keinen neuen Ausfall, und keiner bleibt offen.
  2. Wird eine Sperre entfernt und binnen SPERRE_KARENZ_S wieder gesetzt, entsteht dazwischen kein Ausfall.
  3. Herunterfahren und Hochlaufen von HA erzeugen keinen Ausfall.
  4. Kehrt Ruhe ein, stimmt die Ausfall-Liste: offen ist genau, was ungültig ist und erfasst werden soll.
  5. Die Codes wechseln immer, beginnen nie mit 0 und stehen in zeitlicher Reihenfolge.
  6. Kehrt Ruhe ein, steht von jeder gespeicherten Entität der jetzige Wert in der Datenbank.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
import os
import random
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs import warteschlange
from custom_components.lzs.const import BOOL_DOMAINS, SPERRE_KARENZ_S, VERSCHWUNDEN_S
from custom_components.lzs.logik import wert_aufteilen
from custom_components.lzs.schreiber_ausfaelle import AusfallTeil
from test_integration import FalscheDB
from test_profile_0129 import P, _einrichten

SAATEN = int(os.environ.get("LZS_SAATEN", "40"))
SAAT_AB = int(os.environ.get("LZS_SAAT_AB", "0"))

EIDS = ("switch.a1", "switch.a2", "switch.b1", "sensor.c1", "sensor.c2")
ZIELE = ("switch.a1", "switch.a*", "switch.*", "switch.b1", "sensor.c1", "sensor.c*", "sensor.*")
UNGUELTIG = {"unknown": 1, "unavailable": 2}
STARTSPERRE = 60


class ZufallsDB(FalscheDB):
    """Ob der db-server Fehler-Entitäten kennt, weiß die Integration erst, wenn sie ihn erreicht hat."""

    mit_fehler = False

    def neu_verbunden(self) -> None:
        self.mit_fehler = False

    async def verbinden(self) -> None:
        if self.ausfall:
            raise OSError("Connect call failed")

    async def schema_pruefen(self) -> int:
        self._pruefen()
        self.mit_fehler = True
        return 4


def _uhr(m: int) -> str:
    return f"{m // 60 % 24:02d}:{m % 60:02d}"


# ------------------------------------------------------------------ Modell: was der Nutzer eingestellt hat

def _trifft(ziele, eid) -> bool:
    return any(fnmatchcase(eid, z) for z in ziele)


def _im_fenster(wann: dict, t: datetime) -> bool:
    if wann["typ"] == "immer":
        return True
    lokal = dt_util.as_local(t)
    # Doppelte Stunde im Herbst, zweiter Durchgang: Was in ihr beginnt oder endet, tat es schon im ersten (0.1.58)
    jetzt = lokal.hour * 60 + (59 if lokal.fold else lokal.minute)
    a, b = (int(wann[k]["zeit"][:2]) * 60 + int(wann[k]["zeit"][3:]) for k in ("beginn", "ende"))
    return a <= jetzt < b if a < b else jetzt >= a or jetzt < b


def _regel(opt: dict, eid: str, was: str, t: datetime | None) -> tuple[str, dict | None]:
    """("gesperrt" | "erlaubt" | "offen", Profil). t=None: nur Regeln ohne Zeitfenster."""
    if _trifft(opt["nie_senden"], eid):
        return "gesperrt", None
    if _trifft(opt["immer_senden"], eid):
        return "erlaubt", None
    for p in sorted(opt["profile"], key=lambda p: p["prio"]):
        if p["was"] != was or not _trifft(p["ziele"], eid):
            continue
        if (p["wann"]["typ"] != "immer") if t is None else not _im_fenster(p["wann"], t):
            continue
        return ("erlaubt" if p["art"] == "freigabe" or p["mindestdauer"] else "gesperrt"), p
    return "offen", None


def _gespeichert(opt: dict, eid: str, t: datetime) -> bool:
    r, _p = _regel(opt, eid, "entitaet", t)
    return r != "gesperrt" and (r == "erlaubt" or not _trifft(opt["exc_globs"], eid))


def _ausfall(opt: dict, eid: str, t: datetime) -> tuple[str, int]:
    """("ja" | "fenster" | "nie", Mindestdauer): Soll ein Ausfall zu diesem Zeitpunkt erfasst werden?"""
    if not opt["fehler_entitaeten"]:
        return "nie", 0
    r, p = _regel(opt, eid, "fehler", t)
    if r == "offen":
        r = "gesperrt" if _trifft(opt["fehler_ausnahmen"], eid) else "erlaubt"
    if not _gespeichert(opt, eid, t):
        r, p = "gesperrt", None
    if r == "erlaubt":
        return "ja", p["mindestdauer"] if p else 0
    # gerade nicht – aber zu einer anderen Uhrzeit? (Zwei Sperrfenster, die zusammen den ganzen Tag füllen, bleiben Fenster)
    opt = {**opt, "profile": [p for p in opt["profile"] if p["wann"]["typ"] == "immer" or p["art"] == "freigabe" or p["mindestdauer"]]}
    tag = datetime(2026, 11, 10, tzinfo=UTC)         # ein gewöhnlicher Tag: am 29.3. gibt es 2 bis 3 Uhr nicht
    zeiten = [tag + timedelta(minutes=15 * i) for i in range(96)]
    if any(_gespeichert(opt, eid, z) for z in zeiten) and any(
            (q := _regel(opt, eid, "fehler", z)[0]) == "erlaubt" or q == "offen" and not _trifft(opt["fehler_ausnahmen"], eid)
            for z in zeiten):
        return "fenster", 0
    return "nie", 0


# ------------------------------------------------------------------ Zufall

def _profile(z: random.Random) -> list[dict]:
    aus = []
    for prio in z.sample(range(1, 90), z.choice((0, 1, 1, 2, 2, 3))):
        a = z.randrange(0, 96) * 15
        art = z.choice(("sperre", "sperre", "sperre", "freigabe"))
        was = z.choice(("fehler", "fehler", "fehler", "entitaet"))
        aus.append(P(id=f"p{prio}", name=f"P{prio}", prio=prio, art=art, was=was,
                     wann=z.choice(({"typ": "immer"}, {"typ": "immer"}, {
                         "typ": "fenster", "beginn": {"bezug": "uhr", "zeit": _uhr(a)},
                         "ende": {"bezug": "uhr", "zeit": _uhr(a + z.choice((15, 60, 600, 1200)))}})),
                     mindestdauer=z.choice((0, 0, 10, 90)) if (art, was) == ("sperre", "fehler") else 0,
                     ziele=z.sample(ZIELE, z.choice((1, 1, 2)))))
    return aus


def freigabe(z: random.Random, opt: dict) -> dict:
    """Sonst ausgeschlossen, ausgenommen oder dauerhaft gesperrt – aber ein Freigabe-Profil öffnet ein Zeitfenster."""
    ziel, was, a = z.choice(ZIELE), z.choice(("entitaet", "fehler")), z.randrange(0, 96) * 15
    fenster = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": _uhr(a)}, "ende": {"bezug": "uhr", "zeit": _uhr(a + z.choice((60, 600)))}}
    frei = P(id="frei", name="Frei", prio=91, art="freigabe", was=was, wann=fenster, ziele=[ziel])
    if z.random() < 0.4:
        return {**opt, "profile": [*_profile(z), frei, P(id="zu", name="Zu", prio=95, was=was, ziele=[ziel])]}
    return {**opt, "profile": [*_profile(z), frei], ("exc_globs" if was == "entitaet" else "fehler_ausnahmen"): [ziel]}


def beginn(z: random.Random) -> datetime:
    """Ein gewöhnlicher Tag oder die Nacht einer Zeitumstellung (29.3. und 25.10.2026, 1 Uhr UTC)."""
    tag, spanne = z.choice(((datetime(2026, 11, 3, tzinfo=UTC), 86400 * 20), (datetime(2026, 11, 3, tzinfo=UTC), 86400 * 20),
                            (datetime(2026, 3, 28, 20, tzinfo=UTC), 21600), (datetime(2026, 10, 24, 20, tzinfo=UTC), 21600)))
    return tag + timedelta(seconds=z.randrange(spanne))


def folge(saat: int, laenge: int = 45) -> list[tuple]:
    z = random.Random(saat)
    opt = {"profile": _profile(z), "nie_senden": [], "immer_senden": [], "fehler_ausnahmen": [], "exc_globs": [],
           "fehler_entitaeten": True}
    aus: list[tuple] = [("start", beginn(z), dict(opt))]
    for _ in range(laenge):
        w = z.random()
        if w < 0.42:
            aus.append(("zustand", z.choice(EIDS), z.choice(("wert", "unknown", "unavailable", "unavailable"))))
        elif w < 0.57:
            aus.append(("warten", z.choice((1, 3, 7, 12, 40, 61, 95, 200, 290, 310, 900, 4000, 14000))))
        elif w < 0.62:
            aus.append(("grenze", z.choice((1, 20, 45, 70, 100, 310))))
        elif w < 0.74:
            opt = freigabe(z, opt) if z.random() < 0.3 else {**opt, "profile": _profile(z)}
            aus.append(("optionen", opt))
        elif w < 0.80 and opt["profile"]:
            # eine Sperre verschieben: herausnehmen, kurz warten, anderswo eintragen
            i = z.randrange(len(opt["profile"]))
            ohne = [{**p, "ziele": ["switch.nichts"]} if j == i else p for j, p in enumerate(opt["profile"])]
            aus += [("optionen", {**opt, "profile": ohne}), ("warten", z.choice((5, 42, 70, 200)))]
            opt = {**opt, "profile": [{**p, "id": f"neu{len(aus)}"} if j == i else p for j, p in enumerate(opt["profile"])]}
            aus.append(("optionen", opt))
        elif w < 0.88:
            feld = z.choice(("nie_senden", "immer_senden", "fehler_ausnahmen", "exc_globs"))
            opt = {**opt, feld: z.sample(ZIELE, z.choice((0, 0, 1))), "fehler_entitaeten": z.random() < 0.93}
            aus.append(("optionen", opt))
        elif w < 0.91:
            aus.append(("entfernen", z.choice(EIDS)))
        elif w < 0.95:
            aus.append(("neustart", z.random() < 0.7, {e: z.choice(("wert", None, None, "unavailable")) for e in EIDS}))
        else:
            aus.append(("db", z.random() < 0.4))
    return aus


# ------------------------------------------------------------------ Ablauf

class Lauf:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass, self.db, self.entry, self.n = hass, ZufallsDB(), None, 0
        self.jetzt: datetime = None
        self.opt: dict = {}
        self.optionen: list[tuple[datetime, dict]] = []
        self.geschrieben: list[tuple[str, int, datetime]] = []
        self.aufgehoben: dict[str, datetime] = {}   # wann eine Einstellung die Fehler-Sperre eines laufenden Ausfalls aufhob
        self.ungueltig_seit: dict[str, datetime] = {}
        self.stopp: list[tuple[datetime, datetime]] = []
        self.befunde: list[str] = []

    @property
    def s(self):
        return self.entry.runtime_data.schreiber

    def einstellungen(self, opt: dict) -> dict:
        return opt

    def zustand(self, eid: str) -> str | None:
        st = self.hass.states.get(eid)
        return st.state if st is not None else None

    async def setzen(self, eid: str, wert: str) -> None:
        self.n += 1
        w = str(self.n) if wert == "wert" else wert
        if w in UNGUELTIG:
            self.ungueltig_seit.setdefault(eid, self.jetzt)
        else:
            self.ungueltig_seit.pop(eid, None)
        if w not in UNGUELTIG:
            self.aufgehoben.pop(eid, None)
        self.hass.states.async_set(eid, w, timestamp=self.jetzt.timestamp())
        await self.hass.async_block_till_done()
        self.merken(self.opt, self.opt)

    def merken(self, vorher: dict, jetzt: dict) -> None:
        """Buch führen, für wen der laufende Ausfall gerade nicht zählt."""
        for e in EIDS:
            if self.zustand(e) not in UNGUELTIG:
                continue
            a, b = _ausfall(vorher, e, self.jetzt)[0], _ausfall(jetzt, e, self.jetzt)[0]
            if a != "ja" and b == "ja" and vorher is not jetzt:
                self.aufgehoben.setdefault(e, self.jetzt)
            elif b != "ja" and vorher is not jetzt:
                self.aufgehoben.pop(e, None)

    def bis_grenze(self, davor: int) -> int:
        """Sekunden bis kurz vor den nächsten Beginn oder das nächste Ende eines Zeitfensters."""
        lokal = dt_util.as_local(self.jetzt)
        jetzt = lokal.hour * 3600 + lokal.minute * 60 + lokal.second + davor
        return min(((int(p["wann"][k]["zeit"][:2]) * 3600 + int(p["wann"][k]["zeit"][3:]) * 60 - jetzt) % 86400
                    for p in self.opt["profile"] if p["wann"]["typ"] == "fenster" for k in ("beginn", "ende")), default=davor)

    def termine(self) -> tuple[datetime, ...]:
        """Weitere Zeitpunkte, zu denen etwas geschieht (siehe test_label_zufall_0164)."""
        return ()

    def termin(self) -> None: ...

    async def warten(self, sekunden: float) -> None:
        """Die Zeit läuft: Takt mindestens jede Minute, zur vollen Minute der Profil-Takt."""
        ende = self.jetzt + timedelta(seconds=sekunden)
        while self.jetzt < ende:
            minute = self.jetzt.replace(second=0, microsecond=0) + timedelta(minutes=1)
            takt = self.jetzt + timedelta(seconds=5 if (ende - self.jetzt).total_seconds() < 400 else 60)
            sperre = self.s._start_bis if self.s._sperre_ende is not None else None
            faellig = [w[2] for w in self.s._fehler_wartet.values()]
            ziel = min(x for x in (minute, takt, ende, sperre, *faellig, *self.termine()) if x is not None and x > self.jetzt)
            schritt = (ziel - self.jetzt).total_seconds()
            self.s._karenz = {e: t - schritt for e, t in self.s._karenz.items()}
            if self.s._verschwunden_ab is not None:
                self.s._verschwunden_ab -= schritt
            self.jetzt = ziel
            if sperre is not None and ziel >= sperre:
                self.s._sperre_ende()
                self.s._startsperre_ende(ziel)
            self.termin()
            if ziel == minute:
                self.s._profil_minute(dt_util.as_local(ziel))
            await self.s._takt(ziel)
            self.pruefen()

    async def optionen_setzen(self, neu: dict) -> None:
        alt, self.opt = self.opt, neu
        self.optionen.append((self.jetzt, neu))
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, **self.einstellungen(neu)})
        await self.hass.async_block_till_done()
        self.merken(alt, neu)
        self.pruefen()

    async def sonst(self, schritt: tuple) -> None:
        raise AssertionError(schritt)

    def vor(self, schritt: tuple) -> None:
        """Vor jedem Schritt (zum Mitzählen, siehe test_kurze_folgen_0165)."""

    async def neustart(self, trennen: bool, danach: dict) -> None:
        """HA fährt herunter (die Integrationen trennen sich von ihren Geräten) und startet neu."""
        a = self.jetzt
        self.hass.set_state(CoreState.stopping)
        if trennen:
            vorher = {e: self.zustand(e) for e in EIDS}
            for e in EIDS:
                if vorher[e] is not None:
                    self.hass.states.async_set(e, "unavailable", timestamp=self.jetzt.timestamp())
            await self.hass.async_block_till_done()
        self.hass.set_state(CoreState.final_write)
        await self.s._beim_beenden(None)
        self.pruefen()
        self.jetzt += timedelta(seconds=25)
        self.db.neu_verbunden()
        self.hass.set_state(CoreState.running)
        with patch("custom_components.lzs.Datenbank", return_value=self.db):
            assert await self.hass.config_entries.async_unload(self.entry.entry_id)
            await self.hass.async_block_till_done()
            assert await self.hass.config_entries.async_setup(self.entry.entry_id)
            await self.hass.async_block_till_done()
        self.aufgehoben.clear()
        self.stopp.append((a, self.jetzt + timedelta(seconds=STARTSPERRE)))
        for e, w in danach.items():
            self.jetzt += timedelta(seconds=2)
            if w is not None and self.zustand(e) is not None:
                await self.setzen(e, w)
            elif trennen and self.zustand(e) is not None and vorher[e] not in UNGUELTIG:
                await self.setzen(e, "wert")
            elif self.zustand(e) in UNGUELTIG:
                self.ungueltig_seit.setdefault(e, self.jetzt)

    # -------------------------------------------------------------- Prüfen

    def zeilen(self, eid: str) -> list[tuple[datetime, int]]:
        nr = self.db.register.get(eid + "#f1g")
        return [] if nr is None else [(r[0], int(r[2])) for r in self.db.messung if r[1] == nr[0]]

    def mithoeren(self):
        """Jede Zeile einer Fehler-Entität im Augenblick des Schreibens mitnehmen (auch schon beim Einrichten)."""
        echt = AusfallTeil._fehler_zeile

        def zeile(schreiber, eid, code, zeit):
            self.geschrieben.append((eid, int(code), zeit))
            if code:
                self.zeile_pruefen(eid, zeit)
            return echt(schreiber, eid, code, zeit)

        return patch.object(AusfallTeil, "_fehler_zeile", zeile)

    def zeile_pruefen(self, e: str, zeit: datetime) -> None:
        regeln = [o for t, o in self.optionen if t <= zeit][-1]
        if self.hass.is_stopping or any(a <= zeit < b for a, b in self.stopp):
            self.befunde.append(f"3: {e} Ausfall {zeit:%H:%M:%S} stammt vom Neustart")
        if _ausfall(regeln, e, zeit)[0] != "ja":
            self.befunde.append(f"1: {e} Ausfall {zeit:%H:%M:%S}, da war er gesperrt ({_ausfall(regeln, e, zeit)})")
        if e in self.aufgehoben and (self.jetzt - self.aufgehoben[e]).total_seconds() < SPERRE_KARENZ_S:
            self.befunde.append(f"2: {e} Ausfall {self.jetzt:%H:%M:%S}, Sperre erst {self.aufgehoben[e]:%H:%M:%S} aufgehoben")
        self.aufgehoben.pop(e, None)

    def pruefen(self, eids: tuple[str, ...] | None = None) -> None:
        if not self.db.mit_fehler or self.s._startbestand_offen or self.befunde:
            return      # ohne db-server gestartet: was dort offen ist, weiß die Integration erst nach dem Verbinden
        for e in eids or EIDS:
            letzter = next((c for eid, c, _z in reversed(self.geschrieben) if eid == e), 0)
            if letzter and _ausfall(self.opt, e, self.jetzt)[0] == "nie":
                self.befunde.append(f"1: {e} offen um {self.jetzt:%H:%M:%S}, obwohl dauerhaft gesperrt")

    async def ruhe(self) -> None:
        """Nichts ändert sich mehr: Nach Wartezeit, Mindestdauer und Minutentakt muss die Liste stimmen."""
        self.db.ausfall = False
        self.s._naechster_versuch = None        # nach einem langen Ausfall fragt lzs nur noch alle paar Minuten nach
        await self.warten(SPERRE_KARENZ_S + 200 + (VERSCHWUNDEN_S if None in map(self.zustand, EIDS) else 0))
        for e in EIDS:
            z = sorted(self.zeilen(e), key=lambda r: r[0])
            codes = [c for _t, c in z]
            if codes and (codes[0] == 0 or any(a == b for a, b in zip(codes, codes[1:]))):
                self.befunde.append(f"5: {e} Codes {codes}")
            offen, w, (soll, _m) = codes[-1] if codes else 0, self.zustand(e), _ausfall(self.opt, e, self.jetzt)
            if w is not None and w not in UNGUELTIG and _gespeichert(self.opt, e, self.jetzt):
                nr = self.db.register.get(e, (None,))[0]
                letzte = max((r for r in self.db.messung if r[1] == nr), key=lambda r: r[0], default=(0,) * 5)
                if (letzte[2], letzte[3]) != wert_aufteilen(e.split(".")[0], w, BOOL_DOMAINS):
                    self.befunde.append(f"6: {e} = {w}, in der Datenbank steht {letzte[2:4]}")
            if w not in UNGUELTIG:
                if offen:
                    self.befunde.append(f"4: {e} = {w}, aber Ausfall offen")
            elif soll == "ja" and offen != UNGUELTIG[w]:
                self.befunde.append(f"4: {e} = {w}, in der Liste steht {offen}")
            elif soll == "nie" and offen:
                self.befunde.append(f"4: {e} dauerhaft gesperrt, aber Ausfall offen")


def uhr_der_pakete(jetzt):
    """Die Erstellzeit eines Pakets käme sonst von der echten Uhr: Die Klasse hat sich dt_util.utcnow beim Laden gemerkt."""
    echt = warteschlange.Paket
    return patch.object(warteschlange, "Paket", lambda **k: echt(**{"erstellt": jetzt(), **k}))


async def ablauf(hass: HomeAssistant, schritte: list[tuple], art: type[Lauf] = Lauf) -> list[str]:
    lauf = art(hass)
    (_, lauf.jetzt, lauf.opt), rest = schritte[0], schritte[1:]
    lauf.optionen.append((datetime(2020, 1, 1, tzinfo=UTC), lauf.opt))
    # ohne die Anzeige-Entitäten: Sie spielen hier keine Rolle, und jeder Ablauf braucht nur ein Drittel der Zeit
    with (lauf.mithoeren(), patch("custom_components.lzs.PLATFORMS", []), patch.object(dt_util, "utcnow", lambda: lauf.jetzt),
          uhr_der_pakete(lambda: lauf.jetzt),
          patch.object(dt_util, "now", lambda tz=None: lauf.jetzt.astimezone(tz or dt_util.get_default_time_zone()))):
        lauf.entry = await _einrichten(hass, lauf.db, startsperre=0, **lauf.einstellungen(lauf.opt))
        hass.config_entries.async_update_entry(lauf.entry, options={**lauf.entry.options, "startsperre": STARTSPERRE})
        await hass.async_block_till_done()
        try:
            for s in rest:
                lauf.vor(s)
                match s:
                    case ("zustand", e, w):
                        lauf.jetzt += timedelta(milliseconds=10)
                        await lauf.setzen(e, w)
                    case ("warten", n):
                        await lauf.warten(n)
                    case ("grenze", davor):
                        await lauf.warten(lauf.bis_grenze(davor))
                    case ("optionen", o):
                        await lauf.optionen_setzen(o)
                    case ("entfernen", e):
                        hass.states.async_remove(e)
                        await hass.async_block_till_done()
                        lauf.ungueltig_seit.pop(e, None)
                        lauf.aufgehoben.pop(e, None)
                    case ("neustart", trennen, danach):
                        await lauf.neustart(trennen, danach)
                    case ("db", weg):
                        lauf.db.ausfall = weg
                    case _:
                        await lauf.sonst(s)
                if lauf.befunde:
                    return lauf.befunde
            await lauf.ruhe()
        finally:
            with patch("custom_components.lzs.Datenbank", return_value=lauf.db):
                await hass.config_entries.async_unload(lauf.entry.entry_id)
                await hass.async_block_till_done()
            hass.config_entries._entries.pop(lauf.entry.entry_id, None)
            for e in EIDS:
                hass.states.async_remove(e)
            await hass.async_block_till_done()
    return lauf.befunde


def kuerzen_text(schritte) -> str:
    return "\n".join(f"  {s!r}" for s in schritte)


@pytest.mark.parametrize("saat", range(SAAT_AB, SAAT_AB + SAATEN))
async def test_ausfaelle_wie_eingestellt(hass: HomeAssistant, saat: int) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    schritte = folge(saat)
    befunde = await ablauf(hass, schritte)
    assert not befunde, f"Saat {saat}:\n" + "\n".join(befunde) + "\n" + kuerzen_text(schritte)
