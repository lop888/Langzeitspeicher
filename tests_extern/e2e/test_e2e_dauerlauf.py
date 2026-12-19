"""Ende-zu-Ende-Dauerlauf (Prüfung 19.12.2026, 0.1.48).

Echte HA-Testinstanz + echte Integration + echtes PostgreSQL/TimescaleDB mit dem vollen Schema 001–016.
Zufällige Zustandsänderungen (10 % ungültig), Netzstörungen über ein TCP-Zwischenstück (Port zu, Verbindung
hart beendet, Verbindung hängt), Neuladen der Integration, Zeitsprünge. Am Ende muss jeder Wert genau einmal
in messung stehen, jede Lieferung vollständig bestätigt und die Quarantäne leer sein.

Zwei Varianten je Zufallsfolge (seed):
  offline=False  Neuladen nur ohne Störung -> die Fehler-Entitäten müssen Zeile für Zeile stimmen
  offline=True   Neuladen auch während einer Störung (Start ohne db-server) -> die Fehler-Entität muss am
                 Ende zum Sensor passen (in der Zeit ohne db-server schreibt lzs bewusst keine)

Nur gegen einen Wegwerf-Cluster mit TimescaleDB (dieselbe Schranke wie tests/*_pg.py), aus dem Projektordner:
    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=5432 python3 -m pytest tests_extern/e2e -q -p no:logging
Einstellungen: E2E_SEEDS=1,2,3  E2E_SCHRITTE=1500  E2E_ARTEN=abweisen,schliessen,haengen
               E2E_ERGEBNIS=datei (Zusammenfassung je Lauf)  E2E_DETAIL=datei (jeder Schritt)
               E2E_HAENGER=datei (Stapel aller Tasks, falls der Test selbst stehen bleibt)
Dauer: etwa 20 s je Lauf. 0.1.47: offline=True schlägt fehl (laufender Ausfall nach Offline-Start fehlt).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import asyncio
import logging
import os
import random
import time

import asyncpg
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

import e2e_hilfe as h
from proxy import Proxy

_LOGGER = logging.getLogger("e2e")
DBN, SCH = os.environ.get("E2E_DB", "lzs_test_e2e"), os.environ.get("E2E_SCHEMA", "lzs_e2e")
DETAIL = bool(os.environ.get("E2E_DETAIL"))
DETAIL_DATEI = os.environ.get("E2E_DETAIL", "")
ARTEN = os.environ.get("E2E_ARTEN", "abweisen,schliessen,haengen").split(",")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("LZS_PG_HOST"), reason="LZS_PG_HOST nicht gesetzt"),
    pytest.mark.usefixtures("socket_enabled"),
]

UNGUELTIG = {"unknown": 1, "unavailable": 2}
SCHRITTE = int(os.environ.get("E2E_SCHRITTE", "1200"))


async def _db_zeilen():
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        z = await con.fetch(f"SELECT e.entity_id, m.zeit, m.wert_num, m.wert_text FROM {SCH}.messung m "
                            f"JOIN {SCH}.entitaet e ON e.id = m.entitaet_id ORDER BY 1, 2")
        lief = await con.fetch(f"SELECT id, zeilen_soll, zeilen_ist, summe_soll, summe_ist FROM {SCH}.lieferung")
        return z, lief
    finally:
        await con.close()


class Lauf:
    """Treibt HA, merkt sich jede Zustandsänderung (Referenz) und vergleicht am Ende mit der DB."""

    def __init__(self, hass: HomeAssistant, freezer, rng: random.Random, proxy: Proxy, optionen: dict) -> None:
        self.hass, self.freezer, self.rng, self.proxy = hass, freezer, rng, proxy
        self.optionen = optionen
        self.entry: MockConfigEntry | None = None
        self.geladen = False
        self.werte: dict[str, list] = defaultdict(list)     # eid -> [(zeit, num, text)]
        self.fehler: dict[str, list] = defaultdict(list)    # eid -> [(zeit, code)]
        self.code: dict[str, int | None] = {}
        self.protokoll: list[str] = []
        self.gestoert = False
        self.offline_gesehen = False
        self.unsicher = False     # Neuladen während einer Störung: Fehler-Entitäten nur noch am Endstand prüfen
        self.hinweise: list[str] = []

    @property
    def s(self):
        return self.entry.runtime_data.schreiber

    def log(self, text: str) -> None:
        self.protokoll.append(f"{dt_util.utcnow():%H:%M:%S.%f} {text}")
        if DETAIL:
            _LOGGER.warning("E2E %s %s", f"{dt_util.utcnow():%H:%M:%S.%f}", text)

    async def echt(self, sekunden: float) -> None:
        """Echte Zeit vergehen lassen (die Uhr der Ereignisschleife ist eingefroren)."""
        await self.hass.loop.run_in_executor(None, time.sleep, sekunden)

    async def setzen_lassen(self) -> None:
        for _ in range(3):
            await asyncio.sleep(0)
        await self.echt(0.002)
        for _ in range(3):
            await asyncio.sleep(0)

    async def bis_fertig(self, coro, was: str, grenze_s: float = 1800.0):
        """Etwas ausführen, das auf den db-server warten kann. Hängt die Verbindung, vergeht dabei
        (gestellte) Zeit, bis die Zeitlimits von lzs greifen – wie in echt, nur schneller."""
        t = asyncio.ensure_future(coro)
        virt, n = 0.0, 0
        while not t.done():
            await self.echt(0.003)
            n += 1
            if t.done():
                break
            if self.proxy.modus == "haengen" or n > 150:
                self.tick(7)
                async_fire_time_changed(self.hass, dt_util.utcnow())
                virt += 7
                if virt > grenze_s:
                    bild = h.stapel()
                    t.cancel()
                    raise AssertionError(f"{was}: nach {grenze_s:.0f} s (gestellter Zeit) nicht fertig, Störung {self.proxy.modus}\n{bild}")
        return t.result()

    async def leeren(self) -> None:
        self.s._naechster_versuch = None
        await self.bis_fertig(self.s.leeren(), "leeren")
        await self.setzen_lassen()

    async def einrichten(self) -> None:
        self.entry = MockConfigEntry(domain=DOMAIN, data={**h.daten(DBN, SCH), "port": self.proxy.port},
                                     options={**DEFAULT_OPTIONS, **self.optionen}, unique_id="e2e")
        self.entry.add_to_hass(self.hass)
        assert await self.bis_fertig(self.hass.config_entries.async_setup(self.entry.entry_id), "einrichten")
        await self.setzen_lassen()
        self.geladen = True
        await self.start_abwarten()

    async def neu_laden(self) -> None:
        self.log("neu laden")
        assert await self.bis_fertig(self.hass.config_entries.async_unload(self.entry.entry_id), "entladen")
        await self.setzen_lassen()
        self.geladen = False
        self.tick(self.rng.uniform(0.5, 20))
        assert await self.bis_fertig(self.hass.config_entries.async_setup(self.entry.entry_id), "einrichten")
        await self.setzen_lassen()
        self.geladen = True
        self.offline_gesehen = self.offline_gesehen or self.s.offline
        await self.start_abwarten()

    async def start_abwarten(self) -> None:
        """Ohne Störung: warten, bis der Start durch ist (Startbestand geladen, Ende der Startsperre gelaufen).
        In echt dauert das Millisekunden; der Test setzt sonst schon in dieser Zeit Zustände und Störungen."""
        if not self.gestoert:
            for _ in range(400):
                if self.s._gestartet and not self.s._startbestand_offen:
                    break
                await self.echt(0.003)
            else:
                self.unsicher = True     # Startbestand kam nicht durch: Fehler-Entitäten nicht mehr exakt prüfbar
        else:
            self.unsicher = True
        await self.zeit(0.05)   # Ende der Startsperre (async_call_later 0) laufen lassen

    def tick(self, sekunden: float) -> None:
        self.freezer.tick(timedelta(seconds=sekunden))

    async def zeit(self, sekunden: float) -> None:
        self.tick(sekunden)
        async_fire_time_changed(self.hass, dt_util.utcnow())
        await self.setzen_lassen()

    def setzen(self, eid: str, wert: str) -> None:
        self.tick(self.rng.choice([0.001, 0.01, 0.2, 1.0]))
        alt = self.hass.states.get(eid)
        self.hass.states.async_set(eid, wert, {"unit_of_measurement": "W"} if eid.startswith("sensor.e2e_n") else {})
        neu = self.hass.states.get(eid)
        if DETAIL:
            self.log(f"setze {eid} = {wert}  ({neu.last_updated:%H:%M:%S.%f})")
        if alt is not None and alt.state == neu.state:
            return
        assert self.geladen, "Referenz: Änderungen nur, solange die Integration zuhört"
        z = neu.last_updated
        if wert in UNGUELTIG:
            c = UNGUELTIG[wert]
        else:
            c = 0
            if eid.startswith("binary_sensor."):
                self.werte[eid].append((z, 1.0 if wert == "on" else 0.0, None))
            elif eid.startswith("sensor.e2e_n"):
                self.werte[eid].append((z, float(wert), None))
            else:
                self.werte[eid].append((z, None, wert))
        vor = self.code.get(eid)
        if c != vor and not (vor is None and c == 0):
            self.fehler[eid].append((z, c))
        self.code[eid] = c

    async def alles_liefern(self) -> None:
        await self.proxy.oeffnen()
        s = self.s
        for _ in range(120):
            await self.zeit(7)
            s = self.s
            await self.leeren()
            if (s.puffer_laenge == 0 and not s.nachliefern and not s.warteschlange.pakete and s.offen is None
                    and not s._fehler_wartet and not s.offline and s._fehler_in_folge == 0
                    and not s._startbestand_offen and not s._lock.locked()):
                break
        else:
            raise AssertionError(f"nicht alles geliefert: puffer={s.puffer_laenge} nachliefern={len(s.nachliefern)} "
                                 f"pakete={len(s.warteschlange.pakete)} offline={s.offline} fehler={s.stats['letzter_fehler']}")

    async def vergleichen(self) -> list[str]:
        zeilen, lief = await _db_zeilen()
        ist_w: dict[str, list] = defaultdict(list)
        ist_f: dict[str, list] = defaultdict(list)
        for eid, zeit, num, text in zeilen:
            if eid.endswith("#f1g"):
                ist_f[eid[:-4]].append((zeit, int(num) if num is not None else None))
            else:
                ist_w[eid].append((zeit, num, text))
        befund: list[str] = []
        for eid in sorted(set(self.werte) | {e for e in ist_w if ".e2e_" in e}):
            soll, ist = sorted(self.werte.get(eid, []), key=lambda r: r[0]), sorted(ist_w.get(eid, []), key=lambda r: r[0])
            if soll != ist:
                fehlt = [r for r in soll if r not in ist]
                zuviel = [r for r in ist if r not in soll]
                doppelt = len(ist) - len(set(ist))
                befund.append(f"WERTE {eid}: soll {len(soll)}, ist {len(ist)}, fehlt {len(fehlt)}, zu viel {len(zuviel)}, "
                              f"doppelt {doppelt}; fehlt z. B. {fehlt[:3]}; zu viel z. B. {zuviel[:3]}")
        for eid in sorted(set(self.fehler) | set(ist_f) | set(self.code)):
            soll, ist = sorted(self.fehler.get(eid, [])), sorted(ist_f.get(eid, []))
            if not self.offline_gesehen and not self.unsicher:
                if soll != ist:
                    befund.append(f"FEHLER {eid}: soll {soll[:8]} … ({len(soll)}), ist {ist[:8]} … ({len(ist)})")
                continue
            # Offline-Start im Lauf (dort schreibt lzs bewusst keine Fehler-Entitäten): nur Invarianten
            codes = [c for _z, c in ist]
            if any(a == b for a, b in zip(codes, codes[1:])):
                # harmlos: die Auswertung auf dem Server fasst gleiche Codes zu einem Ausfall zusammen
                self.hinweise.append(f"{eid}: gleicher Code zweimal hintereinander")
            ende = self.code.get(eid)
            letzter = codes[-1] if codes else 0
            if ende is not None and letzter != ende:
                befund.append(f"FEHLER-ENDSTAND {eid}: Sensor am Ende Code {ende}, Fehler-Entität steht auf {letzter} "
                              f"(letzte Zeilen {ist[-3:]})")
        for lid, zs, zi, ss, si in lief:
            if zs and (zi != zs or abs((si or 0) - (ss or 0)) > 1e-6 * max(1.0, abs(ss or 0))):
                befund.append(f"LIEFERUNG {lid}: soll {zs}/{ss}, ist {zi}/{si}")
        fremd = sorted({e for e in ist_w if ".e2e_" not in e})
        if fremd:
            self.log(f"andere Entitäten in messung: {fremd[:10]}")
        return befund


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("seed", [int(x) for x in os.environ.get("E2E_SEEDS", "1,2,3").split(",")])
async def test_dauerlauf_genau_einmal(hass: HomeAssistant, freezer, seed: int, offline: bool) -> None:
    rng = random.Random(seed)
    h.schema_neu(DBN, SCH)
    proxy = Proxy(h.HOST, h.PORT)
    await proxy.start()
    freezer.move_to(datetime.now(timezone.utc) - timedelta(hours=6))
    lauf = Lauf(hass, freezer, rng, proxy, {"startsperre": 0, "fehler_entitaeten": True})
    h.stoerungen_dulden(hass)
    wh = h.Wachhund(f"dauerlauf seed {seed} offline={offline}")

    def _info() -> str:
        hx = f":{proxy.port:04X} "
        zeilen = []
        for z in open("/proc/net/tcp", encoding="ascii").read().splitlines()[1:]:
            t = z.split()
            if hx.strip() in (t[1][-5:], t[2][-5:]):
                zeilen.append(f"{t[1]} -> {t[2]} st={t[3]} tx/rx={t[4]}")
        return (f"proxy modus={proxy.modus} sock={proxy._sock is not None} port={proxy.port} verbindungen={proxy.verbindungen} "
                f"paare={len(proxy._paare)} tasks={len(proxy._tasks)} fds={len(os.listdir('/proc/self/fd'))}\n"
                + "ss:\n  " + "\n  ".join(zeilen[:30]) + "\nProtokoll:\n  " + "\n  ".join(lauf.protokoll[-12:]))
    wh.info = _info
    eids = [f"sensor.e2e_n{i}" for i in range(8)] + [f"sensor.e2e_t{i}" for i in range(3)] + \
           [f"binary_sensor.e2e_b{i}" for i in range(3)]
    vergangen = 0.0
    try:
        await lauf.einrichten()
        stoer_ende = None
        for schritt in range(SCHRITTE):
            x = rng.random()
            wh.lebt(f"schritt {schritt}")
            if lauf.gestoert and stoer_ende is not None and schritt >= stoer_ende:
                await proxy.oeffnen()
                lauf.gestoert, stoer_ende = False, None
                lauf.log("Störung vorbei")
            if DETAIL and x >= 0.70:
                lauf.log(f"schritt {schritt}: x={x:.3f}")
            if x < 0.70:
                eid = rng.choice(eids)
                y = rng.random()
                if y < 0.10:
                    wert = rng.choice(list(UNGUELTIG))
                elif eid.startswith("binary_sensor."):
                    wert = rng.choice(["on", "off"])
                elif eid.startswith("sensor.e2e_n"):
                    wert = str(round(rng.uniform(-50, 5000), rng.choice([0, 1, 3])))
                else:
                    wert = rng.choice(["Sonnig", "Regen", "bewölkt", "Nebel", "x" * rng.randint(1, 40)])
                lauf.setzen(eid, wert)
                if rng.random() < 0.3:
                    await lauf.setzen_lassen()
            elif x < 0.85:
                d = rng.uniform(1, 30)
                vergangen += d
                await lauf.zeit(d)
            elif x < 0.90:
                if not lauf.gestoert:
                    art = rng.choice(ARTEN)
                    await proxy.stoeren(art)
                    lauf.gestoert, stoer_ende = True, schritt + rng.randint(3, 120)
                    lauf.log(f"Störung {art}")
            elif x < 0.93:
                if offline or not lauf.gestoert:
                    await lauf.neu_laden()
            elif x < 0.95 and vergangen < 4 * 3600:
                d = rng.uniform(90, 600)
                vergangen += d
                await lauf.zeit(d)
            else:
                await lauf.leeren()
        wh.lebt("alles_liefern")
        await lauf.alles_liefern()
        wh.lebt("vergleichen")
        befund = await lauf.vergleichen()
        stats = lauf.s.stats
        if befund:
            h.ergebnis(f"BEFUND dauerlauf seed {seed} offline={offline}:\n  " + "\n  ".join(befund[:12])
                       + "\n  Protokoll: " + " | ".join(lauf.protokoll[-25:]))
        if DETAIL:
            with open(DETAIL_DATEI, "w", encoding="utf-8") as f:
                f.write("\n".join(lauf.protokoll))
        assert not befund, "\n".join(befund[:20]) + "\n--- Protokoll (Ende):\n" + "\n".join(lauf.protokoll[-40:])
        assert lauf.s.quarantaene_zeilen == 0, f"Quarantäne nicht leer: {lauf.s.quarantaene_zeilen}"
        assert stats["verworfen_puffer"] == 0 and stats["verworfen_warteschlange"] == 0
        h.ergebnis(f"dauerlauf seed {seed} offline={offline}: {sum(len(v) for v in lauf.werte.values())} Werte, "
              f"{sum(len(v) for v in lauf.fehler.values())} Fehlerzeilen, versiegelt {stats['versiegelt']}, "
              f"wiederhergestellt {stats['wiederhergestellt']}, schreibfehler {stats['schreibfehler']}")
    finally:
        wh.stop()
        if lauf.entry is not None and lauf.geladen:
            await proxy.oeffnen()
            await lauf.bis_fertig(hass.config_entries.async_unload(lauf.entry.entry_id), "entladen am Ende")
            await lauf.setzen_lassen()
        await proxy.stop()
