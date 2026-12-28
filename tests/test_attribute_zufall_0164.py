"""0.1.64: Attribute im Zufallstest. Sie stehen nur an der Zeile, an der sie sich ändern (und einmal am Tag).

Wer zu einer Zeile die Attribute wissen will, geht zur letzten Zeile mit Attributsatz zurück. Dort muss stehen, was die
Entität in dem Augenblick wirklich trug – auch nach vollem Puffer, Ausfall des db-servers, Neustart, Ausfall des Sensors,
Tageswechsel und Zeitfenstern.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
import random
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from test_fehler_zufall_0164 import ZufallsDB, uhr_der_pakete
from test_profile_0129 import P, _einrichten

SAATEN = int(os.environ.get("LZS_SAATEN", "30"))
SAAT_AB = int(os.environ.get("LZS_SAAT_AB", "0"))
EIDS = ("climate.bad", "climate.flur", "sensor.wetter")
UNGUELTIG = ("unknown", "unavailable")


class AttrDB(ZufallsDB):
    """Merkt sich zu jeder Nummer den Satz selbst."""

    def __init__(self) -> None:
        super().__init__()
        self.satz: dict[int, dict] = {}

    async def attribute_registrieren(self, neue):
        nummern = await super().attribute_registrieren(neue)
        for h, text in neue:
            self.satz[nummern[h]] = json.loads(text)
        return nummern


@pytest.mark.parametrize("saat", [*range(SAAT_AB, SAAT_AB + SAATEN), 1147])       # 1147: ein Satz überholte den anderen
async def test_attribute_zu_jeder_zeile(hass: HomeAssistant, saat: int) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    z = random.Random(saat)
    db = AttrDB()
    jetzt = datetime(2026, 11, 3, 18, tzinfo=UTC) + timedelta(seconds=z.randrange(86400 * 3))
    wahr: dict[str, list[tuple[datetime, str, dict]]] = {e: [] for e in EIDS}
    profile = []
    if z.random() < 0.4:
        a = z.randrange(24)
        profile = [P(id="w", name="W", prio=5, was=z.choice(("entitaet", "attribute")), ziele=["climate.*"], wann={
            "typ": "fenster", "beginn": {"bezug": "uhr", "zeit": f"{a:02d}:00"}, "ende": {"bezug": "uhr", "zeit": f"{(a + 3) % 24:02d}:00"}})]
    optionen = {"attribute_muster": ["*"], "puffer_max": z.choice((5, 12, 200_000)), "profile": profile,
                "ungueltig_modus": z.choice(("verwerfen", "null", "uebergang")), "fehler_entitaeten": z.random() < 0.5}
    satz = {e: {"soll": 20, "modus": "auto"} for e in EIDS}
    protokoll: list[str] = []

    async def einrichten():
        return await _einrichten(hass, db, startsperre=0, **optionen)

    with (patch.object(dt_util, "utcnow", lambda: jetzt), uhr_der_pakete(lambda: jetzt),
          patch.object(dt_util, "now", lambda tz=None: jetzt.astimezone(tz or dt_util.get_default_time_zone()))):
        entry = await einrichten()
        for i in range(120):
            w = z.random()
            s = entry.runtime_data.schreiber
            if w < 0.70:
                jetzt += timedelta(milliseconds=z.randrange(1, 20_000))
                e = z.choice(EIDS)
                alt = hass.states.get(e)
                if z.random() < 0.5:
                    satz[e] = {"soll": z.choice((18, 20, 21, 22)), "modus": z.choice(("auto", "hand"))}
                wert = z.choice((str(i), "heat", "heat", alt.state if alt else "heat", "unavailable", "unknown"))
                hass.states.async_set(e, wert, dict(satz[e]), timestamp=jetzt.timestamp())
                await hass.async_block_till_done()
                wahr[e].append((jetzt, wert, dict(satz[e])))
                protokoll.append(f"{jetzt:%d. %H:%M:%S.%f} {e} = {wert} {satz[e]}")
            elif w < 0.88:
                n = z.choice((5, 5, 30, 70, 400, 7000, 40_000))
                for _ in range(max(1, n // 60) if n < 1000 else 5):
                    jetzt += timedelta(seconds=min(n, 60) if n < 1000 else n / 5)
                    s._naechster_versuch = None
                    s._profil_minute(dt_util.as_local(jetzt))
                    await s._takt(jetzt)
                protokoll.append(f"{jetzt:%d. %H:%M:%S} gewartet {n}")
            elif w < 0.94:
                db.ausfall = z.random() < 0.6
                protokoll.append(f"{jetzt:%d. %H:%M:%S} db-server {'weg' if db.ausfall else 'da'}")
            else:
                protokoll.append(f"{jetzt:%d. %H:%M:%S} HA-Neustart")
                hass.set_state(CoreState.final_write)
                await s._beim_beenden(None)
                hass.set_state(CoreState.running)
                db.neu_verbunden()
                jetzt += timedelta(seconds=30)
                with patch("custom_components.lzs.Datenbank", return_value=db), patch.object(type(s), "stoppen", return_value=None):
                    assert await hass.config_entries.async_unload(entry.entry_id)
                    await hass.async_block_till_done()
                    assert await hass.config_entries.async_setup(entry.entry_id)
                    await hass.async_block_till_done()
        db.ausfall = False
        for _ in range(12):
            jetzt += timedelta(seconds=61)
            s = entry.runtime_data.schreiber
            s._naechster_versuch = None
            await s._takt(jetzt)
        fehler = []
        for e in EIDS:
            nr = db.register.get(e, (None,))[0]
            letzter = None
            for zeit, _nr, num, text, attr in sorted((r for r in db.messung if r[1] == nr), key=lambda r: r[0]):
                if attr is not None:
                    letzter = db.satz[attr]
                if num is None and text is None:
                    continue
                soll = next((a for t, _w, a in reversed(wahr[e]) if t <= zeit), None)
                erlaubt = s._attribute_erlaubt(s.fakten(e), zeit)
                if erlaubt and soll != letzter:
                    fehler.append(f"{e} {zeit:%d. %H:%M:%S.%f} {num if text is None else text}: gespeichert {letzter}, war {soll}")
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert not fehler, f"Saat {saat} {optionen}\n" + "\n".join(fehler[:6]) + "\n---\n" + "\n".join(protokoll)
