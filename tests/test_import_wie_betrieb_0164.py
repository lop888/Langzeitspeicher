"""0.1.64: Der Import rechnet aus den Zuständen des Recorders dieselben Zeilen aus, die der Betrieb geschrieben hätte.

Zufällige Verläufe einer Entität mit Ausfällen, Zeitfenstern, Mindestdauer und Neustarts von HA laufen einmal durch den
Schreiber und einmal durch die Rechnung des Imports. Beide müssen dieselben Werte und dieselben Ausfälle ergeben.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
import random
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import BOOL_DOMAINS
from custom_components.lzs.einlesen_logik import Punkt, Strom, fehler_abschliessen, verarbeiten
from custom_components.lzs.logik import fehler_code, wert_aufteilen
from test_fehler_zufall_0164 import EIDS, STARTSPERRE, Lauf, _profile, beginn, freigabe, uhr_der_pakete
from test_profile_0129 import _einrichten

SAATEN = int(os.environ.get("LZS_SAATEN", "40"))
SAAT_AB = int(os.environ.get("LZS_SAAT_AB", "0"))


class Mitschrift(Lauf):
    """Lauf, der die Zustände so mitschreibt, wie sie im HA-Recorder stehen."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self.recorder: dict[str, list[Punkt]] = {e: [] for e in EIDS}
        self.neustarts: list[tuple[datetime, datetime]] = []

    async def setzen(self, eid: str, wert: str) -> None:
        vorher = self.hass.states.get(eid)
        await super().setzen(eid, wert)
        st = self.hass.states.get(eid)
        if st is not vorher:
            self.recorder[eid].append(Punkt(st.last_updated, st.state))

    def zeile_pruefen(self, e: str, zeit: datetime) -> None:
        """Hier zählt nur der Vergleich."""

    async def neustart(self, trennen: bool, danach: dict) -> None:
        while self.s._fehler_wartet:
            # Läuft beim Herunterfahren noch eine Mindestdauer, zählt der Betrieb ab dem Ende der Startsperre neu. Der
            # Import weiß es genauer (der Recorder kennt den Beginn), das ist gewollt.
            await self.warten(95)
        self.jetzt += timedelta(milliseconds=1)
        a = self.jetzt
        hoeren = self.hass.bus.async_listen("state_changed", self._beim_trennen)
        try:
            await super().neustart(trennen, danach)
        finally:
            hoeren()
        if self.neustarts and a <= self.neustarts[-1][1]:       # wie _rec_laeufe: kurz nacheinander gilt als einer
            self.neustarts[-1] = (self.neustarts[-1][0], self.stopp[-1][1])
        else:
            self.neustarts.append((a, self.stopp[-1][1]))

    def _beim_trennen(self, ev) -> None:
        if self.hass.is_stopping and (st := ev.data["new_state"]) is not None and st.entity_id in self.recorder:
            self.recorder[st.entity_id].append(Punkt(st.last_updated, st.state))


def _ohne_wiederholungen(zeilen: list[tuple]) -> list[tuple]:
    """Dasselbe hinter demselben sagt nichts Neues.

    Der Betrieb setzt eine Ausfall-Markierung nach jedem Neustart noch einmal. Und startet HA in einem Sperrfenster neu,
    schreibt er den Wert zum Fensterende auch, wenn er sich seither nicht geändert hat.
    """
    aus: list[tuple] = []
    for z in sorted(set(zeilen), key=lambda z: z[0]):
        if not aus or aus[-1][1:] != z[1:]:
            aus.append(z)
    return aus


@pytest.mark.parametrize("modus", ["verwerfen", "uebergang", "null"])
@pytest.mark.parametrize("saat", range(SAAT_AB, SAAT_AB + SAATEN))
async def test_import_wie_betrieb(hass: HomeAssistant, saat: int, modus: str) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    z = random.Random(saat)
    opt = {"profile": _profile(z), "nie_senden": [], "immer_senden": [], "fehler_ausnahmen": [], "exc_globs": [],
           "fehler_entitaeten": True}
    if z.random() < 0.3:
        opt = freigabe(z, opt)
    lauf = Mitschrift(hass)
    lauf.jetzt = beginn(z)
    lauf.opt = opt
    lauf.optionen.append((datetime(2020, 1, 1, tzinfo=UTC), opt))
    ab = lauf.jetzt
    with (lauf.mithoeren(), patch.object(dt_util, "utcnow", lambda: lauf.jetzt), uhr_der_pakete(lambda: lauf.jetzt),
          patch.object(dt_util, "now", lambda tz=None: lauf.jetzt.astimezone(tz or dt_util.get_default_time_zone()))):
        lauf.entry = await _einrichten(hass, lauf.db, startsperre=0, ungueltig_modus=modus, **opt)
        hass.config_entries.async_update_entry(lauf.entry, options={**lauf.entry.options, "startsperre": STARTSPERRE})
        await hass.async_block_till_done()
        for e in EIDS:
            lauf.jetzt += timedelta(seconds=1)
            await lauf.setzen(e, "wert")
        for _ in range(40):
            w = z.random()
            if w < 0.5:
                dt = timedelta(milliseconds=z.randrange(1, 900))
                if lauf.s._sperre_ende is not None and lauf.s._start_bis <= lauf.jetzt + dt:
                    await lauf.warten(dt.total_seconds())       # Dazwischen endet die Startsperre
                else:
                    lauf.jetzt += dt
                await lauf.setzen(z.choice(EIDS), z.choice(("wert", "wert", "unknown", "unavailable", "unavailable")))
            elif w < 0.93:
                await lauf.warten(z.choice((1, 3, 7, 12, 40, 61, 95, 200, 900, 4000, 14000)))
            else:
                if z.random() < 0.5:        # so, dass ein Zeitfenster gern mitten im Neustart beginnt oder endet
                    await lauf.warten(lauf.bis_grenze(z.choice((5, 25, 45, 65, 84))))
                await lauf.neustart(z.random() < 0.8, {e: z.choice(("wert", None, None, "unavailable")) for e in EIDS})
        await lauf.warten(200)
        ende = lauf.jetzt
        s = lauf.s
        abweichung = []
        for e in EIDS:
            strom = Strom()
            domain = e.split(".")[0]
            aus = verarbeiten(
                lauf.recorder[e], strom, ungueltig=s.ungueltig, modus=modus,
                wert_aufteilen=lambda state, d=domain: wert_aufteilen(d, state, BOOL_DOMAINS), nur_attribute_ignorieren=True,
                attribute=None, werte_erlaubt=lambda t, e=e: s.import_werte_erlaubt(e, t, False, True),
                fehler=lambda t, e=e: s.import_fehler(e, t), fehler_code=fehler_code, sperren=lauf.neustarts, bis=ende)
            fehler_abschliessen(strom, ende, aus)
            betrieb = [(t, c) for eid, c, t in lauf.geschrieben if eid == e]
            if sorted(betrieb) != sorted((t, c) for t, c in aus.fehler):
                abweichung.append((e, "Ausfälle", betrieb, aus.fehler))
            nr = lauf.db.register.get(e, (None,))[0]
            werte = _ohne_wiederholungen([(r[0], r[2], r[3]) for r in lauf.db.messung if r[1] == nr])
            imp = _ohne_wiederholungen([(t, n, x) for t, n, x, *_ in aus.werte])
            # Beginnt oder endet ein Fenster, während HA neu startet, kennt nur der Import die Minute. Der Betrieb nimmt den Augenblick
            # des Starts oder den nächsten Minutentakt
            werte, imp = ([(next((a for a, b in lauf.neustarts if a <= t < b + timedelta(minutes=1)), t), *x) for t, *x in liste]
                          for liste in (werte, imp))
            if werte != imp:
                abweichung.append((e, "Werte", [w for w in werte if w not in imp], [w for w in imp if w not in werte]))
        assert await hass.config_entries.async_unload(lauf.entry.entry_id)
        await hass.async_block_till_done()
    assert not abweichung, f"Saat {saat}, {modus}, ab {ab}, Neustarts {lauf.neustarts}, {opt['profile']}\n" + "\n".join(
        f"{a[0]} {a[1]}\n   Betrieb {a[2]}\n   Import  {a[3]}\n   Zustände {[(str(p.zeit), p.state) for p in lauf.recorder[a[0]]]}" for a in abweichung)
