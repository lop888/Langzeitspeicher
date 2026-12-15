"""Nur für den Test: eine kleine asyncpg-Fassade vor einer lokalen SQLite-Datei.

Commit gilt erst am erfolgreichen Transaktionsende. Der Prüfer liest mit einer
anderen Verbindung; er sieht weder vorbereitete SQL-Parameter noch offene Writes.
"""
from contextlib import asynccontextmanager, closing
from datetime import datetime
import sqlite3


BASISZEIT = "2025-01-01T00:00:00+00:00"
ALT = "sensor.qa_alt"
NEU = "sensor.qa_neu"
SPAET = "sensor.qa_spaet"


def initialisieren(pfad):
    with closing(sqlite3.connect(pfad)) as db, db:
        db.executescript("""
            CREATE TABLE journal (zeit TEXT, entity_id TEXT, art TEXT, alt TEXT,
                                  neu TEXT, notiz TEXT, quelle TEXT);
            CREATE TABLE stand (entity_id TEXT PRIMARY KEY, einheit TEXT,
                                device_class TEXT, state_class TEXT);
            CREATE TABLE messindex (entity_id TEXT PRIMARY KEY, nr INTEGER, art TEXT, einheit TEXT);
        """)
        db.execute("INSERT INTO journal VALUES (?, '*', 'basis', NULL, '1', 'Testbestand', 'lzs')", (BASISZEIT,))
        db.execute("INSERT INTO stand VALUES (?, 'W', NULL, NULL)", (ALT,))
        db.execute("INSERT INTO messindex VALUES (?, 1, 'mittel', 'W')", (ALT,))


def lesen(pfad):
    with closing(sqlite3.connect(pfad)) as db:
        db.row_factory = sqlite3.Row
        return {
            "journal": [dict(r) for r in db.execute("SELECT * FROM journal ORDER BY rowid")],
            "stand": [dict(r) for r in db.execute("SELECT * FROM stand ORDER BY entity_id")],
            "messindex": [dict(r) for r in db.execute("SELECT * FROM messindex ORDER BY nr")],
        }


class LogDB:
    def __init__(self, pfad, netz):
        self.pfad = pfad
        self.netz = netz
        self.con = None
        self.pool = self

    async def verbinden(self):
        self.netz["versuche"] += 1
        if not self.netz["online"]:
            raise ConnectionError("Logbuch-DB im Test offline")
        self.con = sqlite3.connect(self.pfad, isolation_level=None)
        self.con.row_factory = sqlite3.Row

    def aufraeumen(self):
        if self.con is not None:
            self.con.close()
            self.con = None

    async def schliessen(self):
        self.aufraeumen()

    @asynccontextmanager
    async def acquire(self):
        assert self.con is not None
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.con.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.con.rollback()
            raise
        else:
            self.con.commit()

    async def fetchval(self, sql, schema):
        assert "to_regclass" in sql and schema == "lzs"
        return True

    async def fetchrow(self, sql):
        assert "count(*)" in sql and "index_logbuch" in sql
        n, zuletzt = self.con.execute("SELECT count(*), max(zeit) FROM journal").fetchone()
        return {"n": n, "zuletzt": datetime.fromisoformat(zuletzt) if zuletzt else None}

    async def fetch(self, sql):
        if "FROM index_stand" in sql:
            return list(self.con.execute("SELECT * FROM stand"))
        assert "FROM index_logbuch" in sql and "LIMIT 10" in sql
        rows = self.con.execute("SELECT * FROM journal ORDER BY zeit DESC, rowid DESC LIMIT 10")
        return [{**dict(r), "zeit": datetime.fromisoformat(r["zeit"])} for r in rows]

    async def executemany(self, sql, rows):
        assert self.con.in_transaction
        if sql.startswith("INSERT INTO index_logbuch "):
            self.con.executemany("INSERT INTO journal VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 [(t.isoformat(), *rest) for t, *rest in rows])
        else:
            assert sql.startswith("INSERT INTO index_stand ")
            self.con.executemany("INSERT OR REPLACE INTO stand VALUES (?, ?, ?, ?)", rows)

    async def execute(self, sql, ids):
        assert self.con.in_transaction and sql.startswith("DELETE FROM index_stand ")
        self.con.executemany("DELETE FROM stand WHERE entity_id = ?", [(k,) for k in ids])


def mess_db(pfad):
    # Die Mess-DB-Attrappe stammt aus dem geprüften Release. Keine Verbindung zu PG.
    from test_integration import FalscheDB

    class MessDB(FalscheDB):
        async def lebenszeichen(self, *_):
            pass

        async def entitaeten_registrieren(self, neue):
            register = await super().entitaeten_registrieren(neue)
            with closing(sqlite3.connect(pfad)) as db, db:
                db.executemany("INSERT OR REPLACE INTO messindex VALUES (?, ?, ?, ?)",
                               [(eid, *row) for eid, row in register.items()])
            return register

    db = MessDB()
    db.register = {r["entity_id"]: (r["nr"], r["art"], r["einheit"]) for r in lesen(pfad)["messindex"]}
    return db
