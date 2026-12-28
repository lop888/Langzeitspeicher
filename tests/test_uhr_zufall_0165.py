"""0.1.65: Die Uhr von Home Assistant geht falsch, wird berichtigt, der Rechner steht still, HA startet neu oder stürzt ab, der
db-server ist weg – in zufälliger Folge.

Geprüft wird, was der Nutzer sieht:
  1. Jeder Wert kommt genau einmal an, mit der Uhrzeit, die HA ihm gab. Bei einem Absturz fehlt höchstens die letzte Minute.
  2. Ein Lebenszeichen („bis hier ist alles da“) kommt erst, wenn das stimmt, und reicht nie über das hinaus, was die Uhr schon zeigte.
  3. Zeiten, in denen HA aus war oder stillstand, deckt es nicht ab: Dort steht eine Lücke, keine gerade Linie.
  4. Stimmt die Uhr, liegt kein Wert in einer Lücke. (Bis 0.1.64 stand nach einer berichtigten Uhr stundenlang alles in einer.)
  5. Zwischen dem letzten Wert vor und dem ersten nach jeder Zeit ohne HA beginnt eine Lücke. (Bis 0.1.64 begann sie nach einem
     Absturz bis zu einer Minute vor dem letzten Wert, und der feine Verlauf zog von ihm eine gerade Linie über die ganze Zeit.)

Die Zeit gibt es hier zweimal: wahr und wie HA sie sieht (wahr + versatz).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
import random
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import LUECKE_ABSTAND_S

from test_fehler_zufall_0164 import ZufallsDB, uhr_der_pakete
from test_profile_0129 import _einrichten

SAATEN = int(os.environ.get("LZS_SAATEN", "60"))
SAAT_AB = int(os.environ.get("LZS_SAAT_AB", "0"))
SPERRE = 60
SEK = timedelta(seconds=1)
TAKT = 6 * SEK
GRENZE = timedelta(seconds=LUECKE_ABSTAND_S)
T0 = datetime(2026, 11, 10, 8, 0, 3, tzinfo=UTC)


class UhrDB(ZufallsDB):
    """Merkt sich jedes Lebenszeichen und prüft es im Augenblick, in dem es ankommt."""

    def __init__(self, welt: Welt) -> None:
        super().__init__()
        self.welt, self.zeichen, self.geliefert = welt, [], []
        self.falsche: list[tuple[datetime, datetime]] = []          # Lebenszeichen mit falscher Uhr: Sie gelten für eine andere Zeit

    async def lebenszeichen(self, von: datetime, bis: datetime) -> None:
        self._pruefen()
        self.zeichen.append((von, bis))
        if self.welt.versatz or von < self.welt.berichtigt or any(w[1] and von <= w[2] <= bis for w in self.welt.werte):
            self.falsche.append((von, bis))
        self.welt.zeichen_pruefen(von, bis)

    async def liefern(self, lief) -> str:
        self.welt.wert_waehrend_der_lieferung()
        aus = await super().liefern(lief)
        self.geliefert.append((lief.von, lief.bis))
        return aus

    async def nach_dem_lebenszeichen(self) -> tuple[datetime, datetime] | None:
        """Wie db.nach_dem_lebenszeichen (gegen die echte Datenbank: test_absturz_luecke_pg.py)."""
        self._pruefen()
        z = max((b for _a, b in self.zeichen if b <= self.welt.wahr), default=None)
        d = [(a, b) for a, b in self.geliefert if z is not None and z < b <= self.welt.wahr and a >= z - timedelta(hours=1)]
        if not d:
            return None
        n = max(b for _a, b in d)
        return max(z, n - 90 * SEK, min(a for a, b in d if b > n - 90 * SEK)), n


class Welt:
    def __init__(self, hass: HomeAssistant, stoerungen: bool) -> None:
        self.hass, self.db, self.entry, self.n = hass, UhrDB(self), None, 0
        self.wahr, self.versatz = T0, timedelta(0)
        self.mit_db_stoerung = stoerungen
        self.weiteste = T0                                  # das Späteste, was die Uhr von HA je zeigte
        self.an_seit = T0                                   # HA läuft und erfasst seit (wahre Zeit, nach der Startsperre)
        self.berichtigt = T0                                # seit wann die Uhr stimmt (oder falsch geht)
        self.werte: list[tuple[datetime, timedelta, datetime, str, float]] = []     # (wahr, Versatz, Zeitstempel, Entität, Wert)
        self.spruenge: list[datetime] = []                  # wahre Zeit jeder verstellten Uhr
        self.aus: list[tuple[datetime, datetime]] = []      # HA aus oder angehalten
        self.abgestuerzt: list[datetime] = []
        self.nebenher = random.Random(stoerungen + 7)
        self.befunde: list[str] = []

    @property
    def uhr(self) -> datetime:
        return self.wahr + self.versatz

    @property
    def s(self):
        return self.entry.runtime_data.schreiber

    def da(self) -> set:
        nr = {v[0]: k for k, v in self.db.register.items()}
        return {(r[0], nr[r[1]], r[2]) for r in self.db.messung}

    def zeichen_pruefen(self, von: datetime, bis: datetime) -> None:
        if bis > self.weiteste or von > bis:
            self.befunde.append(f"2: Lebenszeichen {von:%d. %H:%M:%S} bis {bis:%d. %H:%M:%S} um {self.uhr:%d. %H:%M:%S}")
        da = self.da()
        for w in self.werte:
            _w, _v, t, e, x = w
            if von <= t <= bis and (t, e, x) not in da and not self._verloren(w):
                self.befunde.append(f"2: Lebenszeichen {von:%H:%M:%S} bis {bis:%H:%M:%S}, aber {e} = {x} von {t:%H:%M:%S} fehlt noch")
                break
        if self.versatz or von < self.berichtigt or any(w[1] and von <= w[2] <= bis for w in self.werte):
            return                          # Zeiten vor und nach einer Berichtigung lassen sich nicht vergleichen
        for a, b in self.aus:
            zuviel = min(b, bis) - max(a, von)
            if zuviel > GRENZE:
                self.befunde.append(f"3: Lebenszeichen {von:%H:%M:%S} bis {bis:%H:%M:%S} deckt {a:%H:%M:%S} bis {b:%H:%M:%S} ab, da stand HA still")

    async def laufen(self, sekunden: int, z: random.Random, dichte: float = 0.4) -> None:
        for _ in range(sekunden // 5):
            self.wahr += 5 * SEK
            # Was in der Startsperre geschah, zeichnet lzs nicht auf. Hier käme sonst ein Wert mit einer Uhrzeit von kurz vor ihrem Ende an
            if z.random() < dichte and (self.s._start_bis is None or not timedelta(0) <= self.uhr - self.s._start_bis < 4 * SEK):
                self.n += 1
                e = f"sensor.u{z.randrange(3)}"
                stempel = self.uhr - timedelta(milliseconds=z.randrange(1, 4000))
                if not self.s._in_startsperre():
                    self.werte.append((self.wahr, self.versatz, stempel, e, float(self.n)))
                self.hass.states.async_set(e, str(self.n), timestamp=stempel.timestamp())
                await self.hass.async_block_till_done()
            if self.s._sperre_ende is not None and self.uhr >= self.s._start_bis:
                self.s._sperre_ende()
                self.s._startsperre_ende(self.uhr)
            self.weiteste = max(self.weiteste, self.uhr)
            await self.s._takt(self.uhr)

    def wert_waehrend_der_lieferung(self) -> None:
        """Eine Lieferung dauert ein paar Millisekunden. Was darin geschieht, nimmt derselbe Takt oft noch mit (so fiel es im Zeitraffer auf)."""
        if self.db.ausfall or self.nebenher.random() > 0.2 or self.s._in_startsperre() or self.s._beendet:
            return                          # beim Beenden hört lzs vor der letzten Lieferung auf zuzuhören
        self.wahr += timedelta(milliseconds=self.nebenher.randrange(2, 60))
        self.n += 1
        e, stempel = f"sensor.u{self.nebenher.randrange(3)}", self.uhr - timedelta(milliseconds=1)
        self.weiteste = max(self.weiteste, self.uhr)
        self.werte.append((self.wahr, self.versatz, stempel, e, float(self.n)))
        self.hass.states.async_set(e, str(self.n), timestamp=stempel.timestamp())

    async def starten(self) -> None:
        with patch("custom_components.lzs.Datenbank", return_value=self.db):
            assert await self.hass.config_entries.async_setup(self.entry.entry_id)
            await self.hass.async_block_till_done()
        self.an_seit = self.wahr + SPERRE * SEK

    async def neustart(self, aus: int, versatz: timedelta | None, absturz: bool = False) -> None:
        a = self.wahr
        self.weiteste = max(self.weiteste, self.uhr)
        if absturz:
            self.abgestuerzt.append(a)
            with patch.object(self.s, "_letzter_versuch"), patch.object(self.s, "_sichern"):      # HA ist weg, bevor es noch etwas tun konnte
                assert await self.hass.config_entries.async_unload(self.entry.entry_id)
                await self.hass.async_block_till_done()
            self.db.neu_verbunden()
        else:
            self.hass.set_state(CoreState.final_write)
            await self.s._beim_beenden(None)
            self.db.neu_verbunden()
            with patch("custom_components.lzs.Datenbank", return_value=self.db):
                assert await self.hass.config_entries.async_unload(self.entry.entry_id)
                await self.hass.async_block_till_done()
        for e in self.hass.states.async_entity_ids("sensor"):       # nach einem Start hat HA nur, was neu gemeldet wird
            self.hass.states.async_remove(e)
        await self.hass.async_block_till_done()
        self.wahr += aus * SEK
        if versatz is not None and versatz != self.versatz:
            self.versatz, self.berichtigt = versatz, self.wahr
            self.spruenge.append(self.wahr)
        self.hass.set_state(CoreState.running)
        await self.starten()
        self.aus.append((a, self.an_seit))

    def luecken(self) -> list[tuple[datetime, datetime]]:
        """Was der db-server daraus macht (_luecken_festschreiben aus 862): fünf Minuten ohne Lebenszeichen. Zeichen in der Zukunft zählen
        noch nicht."""
        aus, bis = [], None
        for von, ende in sorted(z for z in self.db.zeichen if z[0] <= self.wahr):
            if bis is not None and von > bis + GRENZE:
                aus.append((bis, von))
            bis = ende if bis is None else max(bis, ende)
        return aus

    def _verloren(self, w: tuple) -> bool:
        """Ein Absturz nimmt mit, was noch nicht angekommen oder auf der Platte ist: höchstens die letzte Minute, in der HA lief. Stand
        der Rechner kurz davor still, ist sie länger her."""
        return any(w[0] <= a <= w[0] + 70 * SEK + sum((min(b, a) - max(x, w[0]) for x, b in self.aus if x < a and b > w[0]), timedelta(0))
                   for a in self.abgestuerzt)

    def _uhr_eben(self, w: tuple) -> bool:
        """Die Minute um einen Uhrsprung, danach ein Absturz: Was diese Minute belegt, wusste nur der alte Lauf."""
        return any(abs(w[0] - t) <= 70 * SEK and t <= a for t in self.spruenge for a in self.abgestuerzt)

    def ende_pruefen(self) -> None:
        da = [(r[0], r[1], r[2]) for r in self.db.messung]
        doppelt = len(da) - len(set(da))
        if doppelt:
            self.befunde.append(f"1: {doppelt} Zeilen doppelt")
        da = self.da()
        fehlt = [w for w in self.werte if (w[2], w[3], w[4]) not in da and not self._verloren(w)]
        if fehlt:
            self.befunde.append(f"1: {len(fehlt)} von {len(self.werte)} Werten fehlen, zuerst {fehlt[0][3]} von {fehlt[0][2]:%H:%M:%S}")
        gut = [w for w in self.werte if not w[1] and (w[2], w[3], w[4]) in da and not self._uhr_eben(w)]
        luecken = self.luecken()
        for a, b in luecken:
            # So viel älter als sein Eintreffen kann ein Zeitstempel hier sein. Nach einem Absturz endet die Lücke bis zu einer Minute zu
            # spät; das sieht niemand: Der Verlauf ist schon unterbrochen, und die Werte dahinter hängen zusammen
            # Und ging die Uhr vorher vor, gibt es Lebenszeichen für diese Zeit schon: Dann findet lzs den abgebrochenen Lauf nicht
            ab, bis = a + (70 if self.abgestuerzt and self.db.falsche else 0) * SEK, b - (70 if self.abgestuerzt else 4) * SEK
            drin = [w for w in gut if ab < w[2] < bis]
            if drin:
                self.befunde.append(f"4: Lücke {a:%d. %H:%M:%S} bis {b:%d. %H:%M:%S}, darin {len(drin)} Werte bei richtiger Uhr, zuerst {drin[0][2]:%d. %H:%M:%S}")
        for e in sorted({w[3] for w in gut}):
            reihe = sorted((w for w in gut if w[3] == e), key=lambda w: w[2])
            for w1, w2 in zip(reihe, reihe[1:]):
                ohne = max((min(b, w2[0]) - max(a, w1[0]) for a, b in self.aus), default=timedelta(0))
                if ohne <= GRENZE + 2 * TAKT or any(a < w2[2] and b > w1[2] for a, b in self.db.falsche):
                    continue
                if not any(w1[2] < a <= w2[2] for a, _b in luecken):
                    self.befunde.append(f"5: gerade Linie bei {e} von {w1[2]:%d. %H:%M:%S} bis {w2[2]:%d. %H:%M:%S}, HA war {ohne} aus")
                    break


VERSATZ = [timedelta(hours=1), timedelta(hours=2), timedelta(hours=-1), timedelta(minutes=7), timedelta(minutes=-7), timedelta(seconds=-12), timedelta(seconds=40), timedelta(hours=11), timedelta(hours=-11)]
# Mehr als einen Tag auf einmal nimmt die Warteschlange nicht: Ein Paket mit Werten so weit nach seiner Erstellung legt sie beiseite (0.1.57)


async def _ablauf(hass: HomeAssistant, saat: int, db_stoerungen: bool, uhr: bool = True) -> tuple[Welt, list[str]]:
    z = random.Random(saat)
    w = Welt(hass, db_stoerungen)
    folge = []
    if uhr and z.random() < 0.4:
        w.versatz = z.choice(VERSATZ)       # Die Uhr geht schon beim Start falsch
        folge.append(f"Start mit {w.versatz}")
    with (patch("custom_components.lzs.PLATFORMS", []), patch.object(dt_util, "utcnow", lambda: w.uhr), uhr_der_pakete(lambda: w.uhr),
          patch.object(dt_util, "now", lambda tz=None: w.uhr.astimezone(tz or dt_util.get_default_time_zone()))):
        w.entry = await _einrichten(hass, w.db, startsperre=0)
        hass.config_entries.async_update_entry(w.entry, options={**w.entry.options, "startsperre": SPERRE})
        await hass.async_block_till_done()
        try:
            await w.laufen(z.choice([30, 90, 400]), z)
            for _ in range(z.randint(3, 9)):
                x = z.random()
                if x < 0.35 and uhr:
                    neu = timedelta(0) if w.versatz else z.choice(VERSATZ)
                    folge.append(f"{w.wahr:%H:%M:%S} Uhr {neu - w.versatz}")
                    w.versatz, w.berichtigt = neu, w.wahr
                    w.spruenge.append(w.wahr)
                elif x < 0.5:
                    a, dauer = w.wahr, z.choice([20, 290, 400, 3000])
                    folge.append(f"{a:%H:%M:%S} steht still {dauer} s")
                    w.wahr += dauer * SEK
                    w.aus.append((a, w.wahr))
                elif x < 0.7 and db_stoerungen:
                    w.db.ausfall = not w.db.ausfall
                    folge.append(f"{w.wahr:%H:%M:%S} db-server {'weg' if w.db.ausfall else 'da'}")
                elif x < 0.95:
                    aus, versatz = z.choice([20, 200, 900]), z.choice([None, None, timedelta(0), z.choice(VERSATZ)]) if uhr else None
                    folge.append(f"{w.wahr:%H:%M:%S} {'Absturz' if x > 0.85 else 'Neustart'}, {aus} s aus, Uhr danach {versatz}")
                    await w.neustart(aus, versatz, x > 0.85)
                await w.laufen(z.choice([5, 20, 65, 130, 400, 900]), z)
            w.db.ausfall = False
            if w.versatz:
                folge.append(f"{w.wahr:%H:%M:%S} Uhr berichtigt")
                w.versatz, w.berichtigt = timedelta(0), w.wahr
                w.spruenge.append(w.wahr)
            w.s._naechster_versuch = None
            folge.append(f"{w.wahr:%H:%M:%S} Ruhe")
            await w.laufen(900, z)
            w.db.ausfall, w.nebenher = False, random.Random(-1)
            w.nebenher.random = lambda: 1.0                                  # der letzte Takt: Jetzt kommt nichts mehr dazu
            await w.s.leeren()
            w.ende_pruefen()
        finally:
            with patch("custom_components.lzs.Datenbank", return_value=w.db):
                await hass.config_entries.async_unload(w.entry.entry_id)
                await hass.async_block_till_done()
    return w, folge


@pytest.mark.parametrize("saat", range(SAAT_AB, SAAT_AB + SAATEN))
async def test_uhr_zufall(hass: HomeAssistant, saat: int) -> None:
    """Der db-server ist immer da."""
    w, folge = await _ablauf(hass, saat, False)
    assert not w.befunde, "\n".join([*w.befunde[:6], "Ablauf:", *folge])


@pytest.mark.parametrize("saat", range(SAAT_AB, SAAT_AB + SAATEN))
async def test_uhr_zufall_mit_ausfall_des_db_servers(hass: HomeAssistant, saat: int) -> None:
    w, folge = await _ablauf(hass, 100_000 + saat, True)
    assert not w.befunde, "\n".join([*w.befunde[:6], "Ablauf:", *folge])


@pytest.mark.parametrize("saat", range(SAAT_AB, SAAT_AB + SAATEN))
async def test_uhr_stimmt_immer(hass: HomeAssistant, saat: int) -> None:
    """Der gewöhnliche Fall: Abstürze, Neustarts, Stillstand und Ausfälle, aber eine richtige Uhr. Hier gelten alle Regeln ohne Abstriche."""
    w, folge = await _ablauf(hass, 200_000 + saat, True, uhr=False)
    assert not w.befunde, "\n".join([*w.befunde[:6], "Ablauf:", *folge])
