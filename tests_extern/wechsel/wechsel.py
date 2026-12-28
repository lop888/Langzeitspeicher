"""0.1.66: Echtes HA mit lzs und lzs_beta wechselt die Version hin, zurück und wieder hin – jedes Mal, während die Datenbank weg ist.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=5432 python3 tests_extern/wechsel/wechsel.py ALT NEU ORDNER

ALT und NEU sind Projektordner (mit gebauter Beta unter dist/), ORDNER ist das HA-Verzeichnis dafür und wird neu angelegt. Braucht den Befehl
hass samt home-assistant-frontend und eine eigene Wegwerf-Instanz von PostgreSQL + TimescaleDB, nie den db-server. Dauert rund 15 Minuten,
mit KURZ=0.15 zwei (dann aber ohne Pakete auf der Platte).

Die neue Fassung übernimmt Warteschlange und Sicherung der alten, die alte die der neuen. Dazu ein harter Abbruch von HA mitten im Ausfall und eine
Datenbank, die ablehnt, trennt oder nur noch schweigt. Am Ende steht jedes Ereignis genau einmal in der Datenbank. Fehlen darf nur, was in der
Minute vor dem Abbruch bloß im Arbeitsspeicher stand.
"""
import asyncio
from collections import Counter
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

HIER = Path(__file__).resolve().parent
sys.path.insert(0, str(HIER.parent / "e2e"))
import e2e_hilfe as h  # noqa: E402
from proxy import Proxy  # noqa: E402

KURZ = float(os.environ.get("KURZ", "1"))
ZIELE = {"lzs": ("lzs_test_wechsel_stabil", "lzs"), "lzs_beta": ("lzs_test_wechsel_beta", "lzs_test")}
ABSTUERZE: list[datetime] = []
t0 = time.monotonic()


def sag(*a) -> None:
    print(f"[{time.monotonic() - t0:6.0f} s]", *a, flush=True)


class HA:
    def __init__(self, ordner: Path) -> None:
        self.cfg, self.p = ordner, None

    def einspielen(self, projekt: Path) -> None:
        for ziel, von in (("lzs", "custom_components/lzs"), ("lzs_beta", "dist/custom_components/lzs_beta")):
            shutil.rmtree(self.cfg / "custom_components" / ziel, ignore_errors=True)
            shutil.copytree(projekt / von, self.cfg / "custom_components" / ziel, ignore=shutil.ignore_patterns("__pycache__"))
        sag("eingespielt:", json.loads((projekt / "custom_components/lzs/manifest.json").read_text())["version"])

    def start(self) -> None:
        with open(self.cfg / "ausgabe.log", "a") as log:
            self.p = subprocess.Popen(["hass", "-c", str(self.cfg), "--skip-pip", "--log-no-color"], stdout=log, stderr=log)
        n = sum(1 for z in self.zeilen() if z[1] == "los")
        for _ in range(240):
            time.sleep(0.5)
            if sum(1 for z in self.zeilen() if z[1] == "los") > n:
                sag("HA läuft")
                return
            if self.p.poll() is not None:
                break
        raise SystemExit("HA startet nicht:\n" + (self.cfg / "ausgabe.log").read_text()[-3000:])

    def stopp(self) -> None:
        self.p.send_signal(signal.SIGTERM)
        self.p.wait(120)
        sag("HA beendet, Code", self.p.returncode)

    def absturz(self) -> None:
        self.p.kill()
        self.p.wait(20)
        ABSTUERZE.append(datetime.now().astimezone())
        sag("HA abgestürzt (kill -9)")

    def zeilen(self) -> list:
        pfad = self.cfg / "ereignisse.jsonl"
        return [json.loads(z) for z in pfad.read_text().splitlines() if z.endswith("]")] if pfad.exists() else []

    def pruefen(self, wann: str, ende: bool = False) -> bool:
        """Jedes Ereignis genau einmal, mit Zeit und Wert."""
        jetzt, gut = datetime.now().astimezone(), True
        alle = {(datetime.fromisoformat(z), e, w) for z, e, w in self.zeilen() if w is not None}
        soll = {x for x in alle if ende or jetzt - x[0] > timedelta(seconds=15)}
        for domain, (db, schema) in ZIELE.items():
            roh = h.psql(db, f"SELECT e.entity_id, to_char(m.zeit AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US') || '+00:00', m.wert_num "
                             f"FROM {schema}.messung m JOIN {schema}.entitaet e ON e.id = m.entitaet_id "
                             f"WHERE e.entity_id LIKE 'sensor.probe%' AND m.wert_num IS NOT NULL;")
            da = Counter((datetime.fromisoformat(z), e, int(float(w))) for e, z, w in (x.split("|") for x in roh.splitlines()))
            fehlt = sorted(soll - set(da))
            grundlos = [f for f in fehlt if not any(timedelta(0) <= a - f[0] <= timedelta(seconds=70) for a in ABSTUERZE)]
            doppelt = [k for k, n in da.items() if n > 1] + [k for k, n in Counter((e, w) for _z, e, w in da).items() if n > 1]
            fremd = sorted(set(da) - alle)
            lief = h.psql(db, f"SELECT count(*), count(DISTINCT id) FROM {schema}.lieferung;").split("|")
            ok = not grundlos and not doppelt and not fremd and lief[0] == lief[1]
            gut = gut and ok
            sag(f"PRÜFUNG {wann}, {domain}: {len(soll)} Ereignisse, {sum(da.values())} Zeilen, {lief[0]} Lieferungen, fehlen {len(fehlt)} (davon "
                f"{len(fehlt) - len(grundlos)} in der Minute vor einem Absturz), doppelt {len(doppelt)}, fremd {len(fremd)} -> {'GUT' if ok else 'FEHLER'}")
            if not ok:
                sag("   fehlt", grundlos[:5], "doppelt", doppelt[:5], "fremd", fremd[:5])
        return gut


def _db_anlegen() -> None:
    fremd = h.psql("postgres", "SELECT string_agg(datname, ', ') FROM pg_database WHERE datname NOT IN ('postgres', 'template0', 'template1') "
                               "AND datname !~ '^lzs_test_[a-z0-9_]+$';")
    if fremd:      # wie tests/pg_schranke.py
        raise SystemExit(f"{h.HOST}:{h.PORT} ist keine Wegwerf-Instanz (Datenbanken: {fremd})")
    for db, schema in ZIELE.values():
        h.schema_neu(db, schema)
        for skript in ("861_uhr_absichern", "862_lesen_schnell"):
            h.psql(db, datei=h.SQL / f"{skript}.sql", schema=schema)


async def main(alt: Path, neu: Path, ordner: Path) -> int:
    _db_anlegen()
    shutil.rmtree(ordner, ignore_errors=True)
    (ordner / "custom_components").mkdir(parents=True)
    shutil.copytree(HIER / "taktgeber", ordner / "custom_components/taktgeber", ignore=shutil.ignore_patterns("__pycache__"))
    (ordner / "configuration.yaml").write_text(
        "homeassistant:\n  name: Probe\n  time_zone: Europe/Berlin\nhttp:\n  server_port: 18123\n  server_host: 127.0.0.1\n"
        "logger:\n  default: warning\n  logs:\n    custom_components.lzs: info\n    custom_components.lzs_beta: info\ntaktgeber:\n")
    proxy = Proxy(h.HOST, h.PORT)
    await proxy.start()
    eintraege = {}
    for domain, (db, schema) in ZIELE.items():
        optionen = {"startsperre": 0, "logbuch_aktiv": False, **({"beta_aktiv": True, "beta_modus": "durchgehend"} if domain == "lzs_beta" else {})}
        eintraege[domain] = {"daten": {**h.daten(db, schema), "port": proxy.port, "ssl": "bevorzugt"}, "optionen": optionen}
    (ordner / "eintraege.json").write_text(json.dumps(eintraege))
    ha, gut = HA(ordner), []

    async def warten(s: float, was: str) -> None:
        sag(f"{was}, {s * KURZ:.0f} s")
        await asyncio.sleep(s * KURZ)

    try:
        ha.einspielen(alt)
        ha.start()
        await warten(40, "gewöhnlicher Betrieb")
        await proxy.stoeren("abweisen")
        await warten(150, "db-server weg")
        ha.stopp()

        ha.einspielen(neu)
        ha.start()
        await warten(100, "neue Fassung ohne db-server, mit Warteschlange und Sicherung der alten")
        ha.absturz()
        ha.start()
        await warten(20, "noch ohne db-server")
        await proxy.oeffnen()
        await warten(50, "db-server wieder da")
        gut.append(ha.pruefen("nach dem Update"))
        await proxy.stoeren("haengen")
        await warten(140, "db-server schweigt")
        ha.stopp()

        ha.einspielen(alt)
        ha.start()
        await warten(90, "zurück auf der alten, ohne db-server, mit Warteschlange und Sicherung der neuen")
        await proxy.oeffnen()
        await warten(50, "db-server wieder da")
        gut.append(ha.pruefen("nach dem Weg zurück"))
        await proxy.stoeren("schliessen")
        await warten(130, "db-server weg")
        ha.stopp()

        ha.einspielen(neu)
        ha.start()
        await warten(20, "wieder die neue, ohne db-server")
        await proxy.oeffnen()
        await warten(60, "db-server wieder da")
        ha.stopp()
        gut.append(ha.pruefen("am Ende", ende=True))
    finally:
        if ha.p is not None and ha.p.poll() is None:
            ha.p.kill()
        await proxy.stop()
    return 0 if all(gut) else 1


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    raise SystemExit(asyncio.run(main(*(Path(a).resolve() for a in sys.argv[1:]))))
