"""Hilfen für die Ende-zu-Ende-Tests: volles Schema 001–017 auf PostgreSQL + TimescaleDB."""
from __future__ import annotations

import os
import pathlib
import subprocess
import time

HOST = os.environ.get("LZS_PG_HOST", "127.0.0.1")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent.parent / "sql"
SKRIPTE = ["001_grundschema", "002_stufen", "003_abfrage", "004_rechte", "005_ausfall", "006_aufraeumen_sicher",
           "007_meldung_sicher", "008_text_und_grenzen", "009_zeitmittel", "010_roh_behalten", "011_kuerzen_utc",
           "012_erstellt", "013_fehler_entitaeten", "014_werte_luecken", "015_luecken_schnell", "016_import",
           "017_korrekturen", "018_markierungen"]
WPW, RPW = "e2e_writer_pw", "e2e_reader_pw"


def psql(db: str, sql: str | None = None, datei: pathlib.Path | None = None, tz: str | None = None, **var) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", db, "-X", "-q", "-A", "-t",
           "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    if datei is not None:
        cmd += ["-f", str(datei)]
    env = {**os.environ, "PGOPTIONS": "-c client_min_messages=warning"}
    if tz:
        env["PGTZ"] = tz
    r = subprocess.run(cmd, input=sql if datei is None else None, text=True, capture_output=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"psql {datei or sql[:80]!r}: {r.stderr[-1500:]}")
    return r.stdout.strip()


def schema_neu(db: str, schema: str, bis: str | None = None, skripte: list[str] | None = None) -> None:
    """Datenbank db frisch anlegen und das Schema mit den echten Skripten einspielen."""
    psql("postgres", f"DROP DATABASE IF EXISTS {db} WITH (FORCE);")
    for rolle in (f"{schema}_writer", f"{schema}_reader"):
        psql("postgres", f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{rolle}') THEN "
                         f"EXECUTE 'DROP OWNED BY {rolle}'; EXECUTE 'DROP ROLE {rolle}'; END IF; END $$;")
    psql("postgres", f"CREATE DATABASE {db};")
    for name in skripte or SKRIPTE:
        psql(db, datei=SQL / f"{name}.sql", schema=schema, writer_pw=WPW, reader_pw=RPW)
        if bis and name.startswith(bis):
            break


def jobs_aus(db: str) -> None:
    """Hintergrund-Jobs der Datenbank abschalten. Läuft der Job einer Stufe mitten im Test, zeigt werte() später gelieferte
    ältere Werte erst nach seinem nächsten Lauf (15 min) – richtig so, aber der Test hinge dann vom Zufall ab."""
    psql(db, "SELECT x.job_id FROM timescaledb_information.jobs j, LATERAL alter_job(j.job_id, scheduled => false) x "
             "WHERE j.job_id >= 1000;")
    for _ in range(100):
        if psql(db, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND backend_type NOT IN ('client backend', 'TimescaleDB Background Worker Scheduler') "
                    "AND application_name ~ '\\[1[0-9]{3}\\]';") == "0":
            return
        time.sleep(0.1)
    raise RuntimeError("Hintergrund-Jobs laufen noch")


def daten(db: str, schema: str) -> dict:
    return {"host": HOST, "port": PORT, "database": db, "schema": schema,
            "username": f"{schema}_writer", "password": WPW}


def stoerungen_dulden(hass) -> None:
    """Die Tests trennen Verbindungen absichtlich und stellen die Uhr vor. asyncpg meldet dabei
    Verbindungsabbrüche an Futures, die niemand mehr abholt; die HA-Testumgebung wertet das sonst
    als Testfehler. Alles andere geht weiter an die Testumgebung."""
    import asyncpg
    alt = hass.loop.get_exception_handler()

    def filter_(loop, context):
        exc = context.get("exception")
        if isinstance(exc, (ConnectionError, TimeoutError, OSError, asyncpg.exceptions.PostgresConnectionError)):
            return
        if exc is None and str(context.get("message", "")).startswith("Resetting connection with an active transaction"):
            # 0.1.57 (Zufallswert 24, auch mit 0.1.56): Die Verbindung hängt mitten in einer Lieferung, das eigene
            # Zeitlimit bricht ab, das ROLLBACK kommt nicht mehr durch – asyncpg meldet beim Zurückgeben der
            # Verbindung, dass es die Transaktion selbst zurückrollt. Für die Daten folgenlos (die Lieferung wird
            # mit derselben ID wiederholt); in HA steht dann eine Zeile "Error doing job: Resetting connection …".
            return
        if alt is not None:
            alt(loop, context)
        else:
            loop.default_exception_handler(context)

    hass.loop.set_exception_handler(filter_)


def ergebnis(text: str) -> None:
    ziel = os.environ.get("E2E_ERGEBNIS")
    if ziel:
        with open(ziel, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)


class Wachhund:
    """Hängt der Test (Ereignisschleife wartet auf etwas, das nie kommt), die Stapel aller Tasks sichern.

    Eigener Thread mit echter Uhr: freezegun friert time.monotonic (und damit die Uhr der
    Ereignisschleife) ein, ein Wächter in der Schleife käme nie dran."""

    def __init__(self, name: str, grenze_s: float = 60.0) -> None:
        import asyncio
        import threading
        import time
        self.name, self.grenze = name, grenze_s
        self._zeit = lambda: time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        self.zuletzt = self._zeit()
        self.ort = "start"
        self._haupt = asyncio.current_task()
        self._loop = asyncio.get_running_loop()
        self._ende = threading.Event()
        self.ausgeloest = False
        self.info = None          # Zusatzangaben des Tests für den Hängerbericht
        threading.Thread(target=self._lauf, daemon=True).start()

    def lebt(self, ort: str = "") -> None:
        self.zuletzt = self._zeit()
        self.ort = ort

    def _lauf(self) -> None:
        while not self._ende.wait(2.0):
            if self._zeit() - self.zuletzt > self.grenze:
                self.ausgeloest = True
                self._loop.call_soon_threadsafe(self._sichern)
                return

    def _sichern(self) -> None:
        import asyncio
        import io
        puffer = io.StringIO()
        puffer.write(f"=== HAENGER {self.name} bei {self.ort!r}; loop.time()={self._loop.time()}\n")
        for t in asyncio.all_tasks():
            puffer.write(f"--- {t.get_name()} {t.get_coro()!r}\n")
            # ganze Kette der wartenden Coroutinen
            c = t.get_coro()
            tiefe = 0
            while c is not None and tiefe < 25:
                fr = getattr(c, "cr_frame", None) or getattr(c, "gi_frame", None) or getattr(c, "ag_frame", None)
                if fr is not None:
                    puffer.write(f"      {fr.f_code.co_filename.split('site-packages/')[-1]}:{fr.f_lineno} {fr.f_code.co_name}\n")
                c = getattr(c, "cr_await", None) or getattr(c, "gi_yieldfrom", None) or getattr(c, "ag_await", None)
                tiefe += 1
            puffer.write(f"      wartet auf: {getattr(t, '_fut_waiter', None)!r}\n")
        if self.info is not None:
            try:
                puffer.write(self.info() + "\n")
            except Exception as err:  # noqa: BLE001
                puffer.write(f"info fehlgeschlagen: {err!r}\n")
        with open(os.environ.get("E2E_HAENGER", "/tmp/haenger.txt"), "a", encoding="utf-8") as f:
            f.write(puffer.getvalue())
        self._haupt.cancel()

    def stop(self) -> None:
        self._ende.set()


def stapel() -> str:
    """Stapel aller laufenden Tasks (für Fehlermeldungen, wenn etwas nicht fertig wird)."""
    import asyncio
    import io
    puffer = io.StringIO()
    for t in asyncio.all_tasks():
        puffer.write(f"--- {t.get_name()} {t.get_coro()!r}\n")
        c = t.get_coro()
        tiefe = 0
        while c is not None and tiefe < 25:
            fr = getattr(c, "cr_frame", None) or getattr(c, "gi_frame", None) or getattr(c, "ag_frame", None)
            if fr is not None:
                puffer.write(f"      {fr.f_code.co_filename.split('site-packages/')[-1]}:{fr.f_lineno} {fr.f_code.co_name}\n")
            c = getattr(c, "cr_await", None) or getattr(c, "gi_yieldfrom", None) or getattr(c, "ag_await", None)
            tiefe += 1
    return puffer.getvalue()
