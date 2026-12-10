"""Zeitgewichtete Mittelwerte (009) auf einfachem PostgreSQL.

Ohne TimescaleDB: messung, stufe_60 und die Zeitmittel-Tabellen sind einfache Tabellen,
time_bucket ist nachgebildet (gleicher Ursprung 2000-01-03; Tag nach Berliner Zeit).
Die Funktionen _zm_raster, _zm_ende, _zeitmittel_rechnen, zeitmittel_neu_ab und
lzs_zeitmittel sowie werte() und ltss_kompat kommen unverändert aus sql/009.
Gegenprobe ist eine unabhängige Rechnung in Python.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random
import re
from zoneinfo import ZoneInfo

import asyncpg
import pytest

from test_db_pg import HOST, PORT, SQL, _psql
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

SCHEMA = "lzs_zm"
BERLIN = ZoneInfo("Europe/Berlin")
SKRIPT = "009_zeitmittel.sql"


def _block(name: str, art: str = "FUNCTION") -> str:
    text = (SQL / SKRIPT).read_text()
    m = re.search(rf"CREATE OR REPLACE {art} {name}\(.*?\n\$\$;", text, re.S)
    assert m, name
    return m.group(0)


def _view(name: str) -> str:
    text = (SQL / SKRIPT).read_text()
    return re.search(rf"CREATE OR REPLACE VIEW {name} AS.*?;\n", text, re.S).group(0)


def _anlegen() -> None:
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        CREATE SCHEMA {SCHEMA};
        SET search_path TO {SCHEMA}, public;
        CREATE FUNCTION time_bucket(i interval, ts timestamptz) RETURNS timestamptz
            LANGUAGE sql IMMUTABLE AS $f$ SELECT date_bin(i, ts, '2000-01-03 00:00+00') $f$;
        CREATE FUNCTION time_bucket(i interval, ts timestamptz, tz text) RETURNS timestamptz
            LANGUAGE sql STABLE AS $f$ SELECT date_trunc('day', ts AT TIME ZONE tz) AT TIME ZONE tz $f$;
        CREATE FUNCTION tag_ende(ts timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE
            AS $f$ SELECT ((ts AT TIME ZONE 'Europe/Berlin') + INTERVAL '1 day') AT TIME ZONE 'Europe/Berlin' $f$;
        CREATE TABLE entitaet (id int PRIMARY KEY, entity_id text, art text);
        CREATE TABLE messung (zeit timestamptz, entitaet_id int, wert_num float8, wert_text text, attribut_id int);
        CREATE TABLE stufe_60 (zeit timestamptz, entitaet_id int, letzter float8);
        CREATE TABLE einstellung (name text PRIMARY KEY, wert text NOT NULL);
        
        CREATE TABLE lieferung (id serial, empfangen timestamptz DEFAULT now(), von timestamptz, bis timestamptz);
        CREATE TABLE zeitmittel_15 (zeit timestamptz NOT NULL, entitaet_id int NOT NULL,
                                    integral float8 NOT NULL, dauer float8 NOT NULL);
        CREATE TABLE zeitmittel_60 (LIKE zeitmittel_15);
        CREATE TABLE zeitmittel_tag (LIKE zeitmittel_15);
        CREATE UNIQUE INDEX ON zeitmittel_15 (entitaet_id, zeit);
        CREATE UNIQUE INDEX ON zeitmittel_60 (entitaet_id, zeit);
        CREATE UNIQUE INDEX ON zeitmittel_tag (entitaet_id, zeit);
        {_block('_zm_raster')}
        {_block('_zm_ende')}
        {_block('_zeitmittel_rechnen')}
        {_block('zeitmittel_neu_ab')}
        {_block('lzs_zeitmittel', 'PROCEDURE')}
        CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT wert::timestamptz FROM einstellung WHERE name = 'start_neu' $f$;
    """)


@pytest.fixture
async def con():
    _anlegen()
    c = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                              server_settings={"search_path": f"{SCHEMA}, public"})
    yield c
    await c.close()


# --------------------------------------------------------------- Python-Gegenrechnung

def _raster(stufe: str, t: datetime) -> datetime:
    if stufe == "tag":
        lokal = t.astimezone(BERLIN)
        return datetime(lokal.year, lokal.month, lokal.day, tzinfo=BERLIN).astimezone(UTC)
    breite = 900 if stufe == "15" else 3600
    ursprung = datetime(2000, 1, 3, tzinfo=UTC)
    return ursprung + timedelta(seconds=((t - ursprung).total_seconds() // breite) * breite)


def _ende(stufe: str, r: datetime) -> datetime:
    if stufe == "tag":
        lokal = r.astimezone(BERLIN)
        naechster = (lokal.replace(tzinfo=None) + timedelta(days=1))
        return naechster.replace(tzinfo=BERLIN).astimezone(UTC)
    return r + timedelta(seconds=900 if stufe == "15" else 3600)


def _soll(stufe, zeilen, von, bis, stufe60=None) -> dict:
    """zeilen: (zeit, e, wert_num|None, text|None). Ergebnis {(raster, e): (integral, dauer)}."""
    stufe60 = stufe60 or {}
    ergebnis = {}
    for e in sorted({z[1] for z in zeilen if von <= z[0] < bis}):
        eigene = [z for z in zeilen if z[1] == e]
        davor = [z for z in eigene if z[0] < von]
        if davor:
            start = max(davor, key=lambda z: (z[0], z[2] is not None, z[2] or 0))[2]
        else:
            start = stufe60.get(e)
        punkte = [(von, 0, start)] + sorted(
            ((z[0], 1, z[2]) for z in eigene if von <= z[0] < bis),
            key=lambda p: (p[0], p[1], p[2] is not None, p[2] or 0))
        belegt = {_raster(stufe, z[0]) for z in eigene if von <= z[0] < bis}
        for i, (t, _k, v) in enumerate(punkte):
            ende = punkte[i + 1][0] if i + 1 < len(punkte) else bis
            if v is None or ende <= t:
                continue
            r = _raster(stufe, t)
            while r < ende:
                re_ = _ende(stufe, r)
                sek = (min(ende, re_) - max(t, r)).total_seconds()
                if r in belegt and sek > 0:
                    a, d = ergebnis.get((r, e), (0.0, 0.0))
                    ergebnis[(r, e)] = (a + v * sek, d + sek)
                r = re_
    return ergebnis


async def _ist(con, stufe) -> dict:
    return {(r["zeit"], r["entitaet_id"]): (r["integral"], r["dauer"])
            for r in await con.fetch(f"SELECT * FROM zeitmittel_{stufe}")}


def _gleich(a: dict, b: dict) -> None:
    assert a.keys() == b.keys(), (sorted(set(a) ^ set(b))[:5])
    for k in a:
        assert abs(a[k][0] - b[k][0]) <= 1e-6 * max(1, abs(a[k][0])), (k, a[k], b[k])
        assert abs(a[k][1] - b[k][1]) <= 1e-6, (k, a[k], b[k])


async def _schreiben(con, zeilen):
    await con.executemany("INSERT INTO messung VALUES ($1, $2, $3, $4, NULL)", zeilen)


def T(h, m=0, s=0, tag=27):
    return datetime(2026, 11, tag, h, m, s, tzinfo=BERLIN).astimezone(UTC)


# --------------------------------------------------------------- Handrechnung

async def test_beispiel_haushaltsverbrauch(con) -> None:
    """Lange 300 W, kurz unruhig: das Wechsel-Mittel ist weit weg, das Zeitmittel stimmt."""
    zeilen = [(T(12, 50), 1, 300.0, None)]                          # gilt ab 12:50
    zeilen += [(T(13, 40, s), 1, 3000.0 + s, None) for s in range(0, 60, 2)]  # 30 Werte in einer Minute
    zeilen += [(T(13, 41), 1, 300.0, None)]
    await _schreiben(con, zeilen)
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(13), T(14))
    r = await con.fetchrow("SELECT integral / dauer AS mittel, dauer FROM zeitmittel_60")
    zeitgewichtet = (40 * 60 * 300 + sum((3000 + s) * 2 for s in range(0, 60, 2)) + 19 * 60 * 300) / 3600
    assert r["dauer"] == 3600
    assert abs(r["mittel"] - zeitgewichtet) < 1e-9
    wechsel = (sum(3000 + s for s in range(0, 60, 2)) + 300) / 31
    assert wechsel > 5 * r["mittel"]   # so groß war der Fehler vorher


async def test_luecke_und_text_beenden_gueltigkeit(con) -> None:
    await _schreiben(con, [(T(10, 0), 1, 10.0, None), (T(10, 15), 1, None, None),   # Lücke ab 10:15
                           (T(10, 30), 1, 20.0, None), (T(10, 45), 1, None, "aus")])  # Text ab 10:45
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10), T(11))
    r = await con.fetchrow("SELECT integral, dauer FROM zeitmittel_60")
    assert r["dauer"] == 1800 and r["integral"] == 10 * 900 + 20 * 900


async def test_wert_von_vorher_und_leere_raster(con) -> None:
    """Wert aus 09:05 gilt weiter; Raster ohne Eintrag bekommen keine Zeile."""
    await _schreiben(con, [(T(9, 5), 1, 50.0, None), (T(10, 20), 1, 80.0, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('15', $1, $2)", T(10), T(11))
    rows = await con.fetch("SELECT zeit, integral, dauer FROM zeitmittel_15 ORDER BY zeit")
    assert [(r["zeit"], r["integral"], r["dauer"]) for r in rows] == [(T(10, 15), 50 * 300 + 80 * 600, 900)]


async def test_ohne_rohdaten_davor_aus_stufe_60(con) -> None:
    await con.execute("INSERT INTO stufe_60 VALUES ($1, 1, 7.0)", T(3))
    await _schreiben(con, [(T(10, 30), 1, 9.0, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10), T(11))
    r = await con.fetchrow("SELECT integral, dauer FROM zeitmittel_60")
    assert r["integral"] == 7 * 1800 + 9 * 1800 and r["dauer"] == 3600


async def test_neue_entitaet_ohne_vorwert(con) -> None:
    """Kein Wert davor bekannt: nur die Zeit ab dem ersten Wert zählt (nichts erfunden)."""
    await _schreiben(con, [(T(10, 45), 1, 4.0, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10), T(11))
    r = await con.fetchrow("SELECT integral, dauer FROM zeitmittel_60")
    assert r["dauer"] == 900 and r["integral"] == 3600


async def test_gleiche_zeit_gueltiger_wert_gewinnt(con) -> None:
    await _schreiben(con, [(T(10, 0), 1, 5.0, None), (T(10, 0), 1, None, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10), T(11))
    r = await con.fetchrow("SELECT integral, dauer FROM zeitmittel_60")
    assert r["dauer"] == 3600 and r["integral"] == 5 * 3600


async def test_nicht_auf_raster_ist_fehler(con) -> None:
    with pytest.raises(asyncpg.RaiseError, match="Rastergrenzen"):
        await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10, 5), T(11))


async def test_neu_rechnen_ersetzt(con) -> None:
    await _schreiben(con, [(T(10, 0), 1, 5.0, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10), T(11))
    await _schreiben(con, [(T(10, 30), 1, 15.0, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('60', $1, $2)", T(10), T(11))
    rows = await con.fetch("SELECT integral, dauer FROM zeitmittel_60")
    assert [(r["integral"], r["dauer"]) for r in rows] == [(5 * 1800 + 15 * 1800, 3600)]


# --------------------------------------------------------------- Zufall gegen Python

@pytest.mark.parametrize("stufe", ["15", "60", "tag"])
@pytest.mark.parametrize("tag", [27, 25])   # 25.10.2026: 25-Stunden-Tag (Zeitumstellung)
async def test_zufall_gegen_python(con, stufe, tag) -> None:
    rnd = random.Random(f"{stufe}-{tag}")
    monat = 10 if tag == 25 else 11
    start = datetime(2026, monat, tag, tzinfo=BERLIN).astimezone(UTC)
    ende = (datetime(2026, monat, tag, tzinfo=BERLIN).replace(tzinfo=None) + timedelta(days=1)).replace(
        tzinfo=BERLIN).astimezone(UTC)
    zeilen = []
    for e in range(1, 9):
        n = rnd.choice([1, 3, 20, 200])
        for _ in range(n):
            t = start - timedelta(hours=3) + timedelta(seconds=rnd.uniform(0, (ende - start).total_seconds() + 3 * 3600))
            t = t.replace(microsecond=rnd.choice([0, 0, 0, rnd.randint(0, 999999)]))
            art = rnd.random()
            if art < 0.08:
                zeilen.append((t, e, None, None))          # Lücke
            elif art < 0.12:
                zeilen.append((t, e, None, "text"))        # Text
            else:
                zeilen.append((t, e, round(rnd.uniform(-50, 5000), 3), None))
        if rnd.random() < 0.3:                             # gleicher Zeitstempel doppelt
            t0 = zeilen[-1][0]
            zeilen.append((t0, e, None, None))
    stufe60 = {e: float(e * 11) for e in range(1, 9)}
    await con.executemany("INSERT INTO stufe_60 VALUES ($1, $2, $3)",
                          [(start - timedelta(days=2), e, v) for e, v in stufe60.items()])
    await _schreiben(con, zeilen)
    await con.fetchval("SELECT _zeitmittel_rechnen($1, $2, $3)", stufe, start, ende)
    ist = await _ist(con, stufe)
    _gleich(ist, _soll(stufe, zeilen, start, ende, stufe60))


async def test_tag_der_zeitumstellung_hat_25_stunden(con) -> None:
    start = datetime(2026, 10, 25, tzinfo=BERLIN).astimezone(UTC)
    await _schreiben(con, [(start, 1, 1.0, None)])
    await con.fetchval("SELECT _zeitmittel_rechnen('tag', $1, $2)", start, start + timedelta(hours=25))
    r = await con.fetchrow("SELECT dauer FROM zeitmittel_tag")
    assert r["dauer"] == 25 * 3600


async def test_wert_ueber_mehrere_tage_und_zeitumstellung(con) -> None:
    """Ein Wert gilt vom 24.10. 00:00 bis 26.10. 12:00, über die Zeitumstellung hinweg.

    Der 25.10. (25 Stunden) hat keinen Eintrag und bekommt keine Zeile; der 26.10.
    beginnt mit dem weiter gültigen Wert (00:00–12:00) und ist voll abgedeckt.
    """
    t24 = datetime(2026, 10, 24, tzinfo=BERLIN).astimezone(UTC)
    t26_12 = datetime(2026, 10, 26, 12, tzinfo=BERLIN).astimezone(UTC)
    t27 = datetime(2026, 10, 27, tzinfo=BERLIN).astimezone(UTC)
    zeilen = [(t24, 1, 2.0, None), (t26_12, 1, 4.0, None)]
    await _schreiben(con, zeilen)
    await con.fetchval("SELECT _zeitmittel_rechnen('tag', $1, $2)", t24, t27)
    rows = await con.fetch("SELECT zeit, integral, dauer FROM zeitmittel_tag ORDER BY zeit")
    assert [(r["dauer"] / 3600, r["integral"] / 3600) for r in rows] == [(24, 48), (24, 2 * 12 + 4 * 12)]
    _gleich(await _ist(con, "tag"), _soll("tag", zeilen, t24, t27))


# --------------------------------------------------------------- Job

async def _job(con):
    await con.execute("CALL lzs_zeitmittel(0, NULL)")


async def _wm(con, stufe):
    return await con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = $1", f"zm_{stufe}")


async def test_job_erstlauf_in_etappen(con) -> None:
    jetzt = await con.fetchval("SELECT now()")
    beginn = jetzt - timedelta(days=5)
    await _schreiben(con, [(beginn + timedelta(hours=h), 1, float(h), None) for h in range(0, 5 * 24, 3)])
    await _job(con)
    tag0 = _raster("tag", beginn)
    wm1 = await _wm(con, "15")
    assert tag0 < wm1 <= tag0 + timedelta(days=3, hours=1)   # höchstens drei Tage je Lauf
    for _ in range(3):
        await _job(con)
    for stufe in ("15", "60", "tag"):
        assert await _wm(con, stufe) == _raster(stufe, jetzt - timedelta(minutes=2))
    # alles gerechnet und gleich der Gegenrechnung
    zeilen = [(r["zeit"], 1, r["wert_num"], None) for r in await con.fetch("SELECT * FROM messung")]
    for stufe in ("15", "60", "tag"):
        bis = _raster(stufe, jetzt - timedelta(minutes=2))
        _gleich(await _ist(con, stufe), _soll(stufe, zeilen, tag0, bis))


async def test_job_nachlieferung_rechnet_neu(con) -> None:
    jetzt = await con.fetchval("SELECT now()")
    alt = _raster("60", jetzt - timedelta(days=2))
    await _schreiben(con, [(alt, 1, 10.0, None), (alt + timedelta(hours=5), 1, 20.0, None)])
    for _ in range(2):
        await _job(con)
    vorher = await con.fetchval("SELECT integral FROM zeitmittel_60 WHERE zeit = $1", alt)
    assert vorher == 10 * 3600
    # Nachlieferung: Wert mitten in die alte Stunde, mit Eintrag im Lieferprotokoll
    await _schreiben(con, [(alt + timedelta(minutes=30), 1, 30.0, None)])
    await con.execute("INSERT INTO lieferung (von, bis) VALUES ($1, $1)", alt + timedelta(minutes=30))
    await _job(con)
    for _ in range(2):
        await _job(con)
    nachher = await con.fetchval("SELECT integral FROM zeitmittel_60 WHERE zeit = $1", alt)
    assert nachher == 10 * 1800 + 30 * 1800
    tag = await con.fetchrow("SELECT integral, dauer FROM zeitmittel_tag WHERE zeit = $1", _raster("tag", alt))
    assert tag is not None
    zeilen = [(r["zeit"], 1, r["wert_num"], None) for r in await con.fetch("SELECT * FROM messung")]
    t0 = _raster("tag", alt)
    _gleich(await _ist(con, "tag"), _soll("tag", zeilen, t0, _raster("tag", jetzt - timedelta(minutes=2))))


async def test_job_ohne_daten_tut_nichts(con) -> None:
    await _job(con)
    assert await _wm(con, "15") is None
    assert await con.fetchval("SELECT count(*) FROM zeitmittel_15") == 0


async def test_job_zweiter_aufruf_gleichzeitig_uebersprungen(con) -> None:
    jetzt = await con.fetchval("SELECT now()")
    await _schreiben(con, [(jetzt - timedelta(hours=3), 1, 1.0, None)])
    zweite = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                                   server_settings={"search_path": f"{SCHEMA}, public"})
    try:
        tr = con.transaction()
        await tr.start()
        await con.execute(f"SELECT pg_advisory_xact_lock(hashtext('{SCHEMA}.lzs_zeitmittel'))")
        await zweite.execute("CALL lzs_zeitmittel(0, NULL)")     # bekommt die Sperre nicht
        assert await zweite.fetchval("SELECT wert FROM einstellung WHERE name = 'zm_15'") is None
        await tr.rollback()
    finally:
        await zweite.close()


async def test_neu_ab_setzt_zurueck(con) -> None:
    jetzt = await con.fetchval("SELECT now()")
    await _schreiben(con, [(jetzt - timedelta(hours=3), 1, 1.0, None)])
    for _ in range(2):
        await _job(con)
    ab = jetzt - timedelta(days=4, minutes=7)
    await con.execute("SELECT zeitmittel_neu_ab($1)", ab)
    assert await _wm(con, "15") == _raster("15", ab)
    assert await _wm(con, "tag") == _raster("tag", ab)


# --------------------------------------------------------------- Abfragen

async def test_ltss_kompat_und_werte_nutzen_zeitmittel() -> None:
    """Die Abfragen nehmen für Art "mittel" das Zeitmittel, sonst den bisherigen Wert."""
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA}_q CASCADE;
        CREATE SCHEMA {SCHEMA}_q;
        SET search_path TO {SCHEMA}_q, public;
        CREATE TABLE entitaet (id int PRIMARY KEY, entity_id text, art text);
        INSERT INTO entitaet VALUES (1, 'sensor.leistung', 'mittel'), (2, 'sensor.zaehler', 'letzter');
        CREATE TABLE messung (zeit timestamptz, entitaet_id int, wert_num float8, wert_text text, attribut_id int);
        CREATE TABLE attribut_satz (id int PRIMARY KEY, attribute jsonb);
        CREATE TABLE stufe_15 (zeit timestamptz, entitaet_id int, summe float8, anzahl bigint,
                               letzter float8, letzter_text text);
        CREATE TABLE stufe_60 (LIKE stufe_15);
        CREATE TABLE stufe_tag (LIKE stufe_15);
        CREATE TABLE archiv_stunde (LIKE stufe_15);
        CREATE TABLE archiv_tag (LIKE stufe_15);
        CREATE TABLE zeitmittel_15 (zeit timestamptz, entitaet_id int, integral float8, dauer float8);
        CREATE TABLE zeitmittel_60 (LIKE zeitmittel_15);
        CREATE TABLE zeitmittel_tag (LIKE zeitmittel_15);
        CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT now() - INTERVAL '5 years' $f$;
        CREATE FUNCTION entitaet_nummer(p text) RETURNS int LANGUAGE sql STABLE
            AS $f$ SELECT id FROM entitaet WHERE entity_id = p $f$;
        CREATE FUNCTION tag_ende(ts timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE
            AS $f$ SELECT ((ts AT TIME ZONE 'Europe/Berlin') + INTERVAL '1 day') AT TIME ZONE 'Europe/Berlin' $f$;
        {_view('ltss_kompat')}
        {_block('werte')}
    """)
    c = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                              server_settings={"search_path": f"{SCHEMA}_q, public"})
    try:
        h = await c.fetchval("SELECT date_trunc('hour', now() - INTERVAL '40 days')")
        offen = await c.fetchval("SELECT date_trunc('hour', now() - INTERVAL '41 days')")
        for e in (1, 2):
            await c.execute("INSERT INTO stufe_60 VALUES ($1, $2, 2501.3, 142, 300, NULL)", h, e)
            await c.execute("INSERT INTO stufe_60 VALUES ($1, $2, 900, 3, 300, NULL)", offen, e)
            await c.execute("INSERT INTO zeitmittel_60 VALUES ($1, $2, 1437.9 * 3600, 3600)", h, e)
        k = {(r["entity_id"], r["time"]): float(r["state"])
             for r in await c.fetch("SELECT * FROM ltss_kompat")}
        assert abs(k[("sensor.leistung", h)] - 1437.9) < 1e-9          # Zeitmittel
        assert k[("sensor.leistung", offen)] == 900 / 3                   # ohne Zeitmittel: wie bisher
        assert k[("sensor.zaehler", h)] == 300                            # Art letzter unverändert
        w = await c.fetch("SELECT * FROM werte('sensor.leistung', $1, $2, '60')", offen, h + timedelta(hours=1))
        assert [round(r["wert"], 6) for r in w] == [300.0, 1437.9]
        w = await c.fetch("SELECT * FROM werte('sensor.zaehler', $1, $2, '60')", offen, h + timedelta(hours=1))
        assert [r["wert"] for r in w] == [300.0, 300.0]
    finally:
        await c.close()


@pytest.mark.parametrize("stufe", ["15", "60", "tag"])
@pytest.mark.parametrize("seed", range(4))
async def test_zufall_mehrere_tage_um_zeitumstellung(con, stufe, seed) -> None:
    """Wenige Werte über drei Tage (24.–27.10.): lange Abschnitte über Raster- und Tagesgrenzen."""
    rnd = random.Random(f"lang-{stufe}-{seed}")
    start = datetime(2026, 10, 24, tzinfo=BERLIN).astimezone(UTC)
    ende = datetime(2026, 10, 27, tzinfo=BERLIN).astimezone(UTC)
    zeilen = []
    for e in range(1, 7):
        for _ in range(rnd.choice([1, 2, 4, 8])):
            t = start - timedelta(hours=12) + timedelta(seconds=rnd.uniform(0, (ende - start).total_seconds() + 12 * 3600))
            art = rnd.random()
            zeilen.append((t, e, None, None) if art < 0.15 else (t, e, round(rnd.uniform(0, 100), 2), None))
    await _schreiben(con, zeilen)
    await con.fetchval("SELECT _zeitmittel_rechnen($1, $2, $3)", stufe, start, ende)
    _gleich(await _ist(con, stufe), _soll(stufe, zeilen, start, ende))


# --------------------------------------------------------------- Prüfung nach 0.1.16

def _aufraeumen_anlegen(pruefung_wirft: bool) -> None:
    """lzs_aufraeumen aus 009 mit Ersatz für Stufen-Wasserstand, Prüfung und drop_chunks."""
    _psql(f"""
        SET search_path TO {SCHEMA}, public;
        CREATE TABLE IF NOT EXISTS geloescht (tabelle text, bis timestamptz);
        CREATE TABLE IF NOT EXISTS stufe_15 (zeit timestamptz);
        CREATE OR REPLACE FUNCTION stufe_wasserstand(p text) RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT now() - INTERVAL '20 minutes' $f$;
        CREATE OR REPLACE FUNCTION _lzs_pruefen_und_grenze(q text, s text, r interval, b timestamptz)
            RETURNS timestamptz LANGUAGE plpgsql AS $f$
            BEGIN
                IF {str(pruefung_wirft).lower()} AND q = 'messung' THEN
                    RAISE EXCEPTION 'lzs_aufraeumen: stufe_15 am X (UTC) unvollständig verdichtet';
                END IF;
                RETURN b;
            END $f$;
        CREATE OR REPLACE FUNCTION drop_chunks(t regclass, older_than timestamptz) RETURNS SETOF text
            LANGUAGE sql AS $f$ INSERT INTO geloescht VALUES (t::text, older_than) RETURNING t::text $f$;
        {_block('lzs_aufraeumen', 'PROCEDURE')}
    """)


async def test_aufraeumen_meldet_luecke_auch_ohne_zeitmittel(con) -> None:
    """Fehlen die Zeitmittel noch, muss die Verdichtungsprüfung trotzdem laufen."""
    _aufraeumen_anlegen(pruefung_wirft=True)
    with pytest.raises(asyncpg.RaiseError, match="unvollständig verdichtet"):
        await con.execute("CALL lzs_aufraeumen(0, NULL)")


async def test_aufraeumen_ohne_zeitmittel_loescht_keine_rohdaten(con) -> None:
    _aufraeumen_anlegen(pruefung_wirft=False)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    assert await con.fetchval("SELECT count(*) FROM geloescht WHERE tabelle = 'messung'") == 0


async def test_aufraeumen_grenze_durch_zeitmittel(con) -> None:
    _aufraeumen_anlegen(pruefung_wirft=False)
    jetzt = await con.fetchval("SELECT now()")
    zm = jetzt - timedelta(days=15)
    await con.execute("INSERT INTO einstellung VALUES ('zm_15', $1), ('zm_60', $1), ('zm_tag', $1)", str(zm))
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    bis = await con.fetchval("SELECT bis FROM geloescht WHERE tabelle = 'messung'")
    assert bis <= zm - timedelta(days=1)
    # merkt sich die Grenze für lzs_zeitmittel
    assert await con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'roh_geloescht_bis'") == bis


async def test_datenbeginn_mitten_am_tag_wird_neu_gerechnet(con) -> None:
    """Beginnen die Daten erst mittags (nichts gelöscht), rechnet eine Nachlieferung den Tag neu."""
    jetzt = await con.fetchval("SELECT now()")
    tag = _raster("tag", jetzt - timedelta(days=3))
    await _schreiben(con, [(tag + timedelta(hours=12), 1, 10.0, None)])
    for _ in range(3):
        await _job(con)
    await _schreiben(con, [(tag + timedelta(hours=18), 1, 40.0, None)])
    await con.execute("INSERT INTO lieferung (von, bis) VALUES ($1, $1)", tag + timedelta(hours=18))
    for _ in range(3):
        await _job(con)
    r = await con.fetchrow("SELECT integral, dauer FROM zeitmittel_tag WHERE zeit = $1", tag)
    assert (r["integral"], r["dauer"]) == (10 * 6 * 3600 + 40 * 6 * 3600, 12 * 3600)


async def test_tag_nicht_neu_rechnen_wenn_rohdaten_am_anfang_fehlen(con) -> None:
    """Löschen nach UTC-Tagen nimmt dem Berliner Tag die erste Stunde: sein Tageswert bleibt."""
    jetzt = await con.fetchval("SELECT now()")
    tag = _raster("tag", jetzt - timedelta(days=4))
    # vollständiger Tag: 00:00–00:30 Berlin = 50, danach 10
    await _schreiben(con, [(tag, 1, 50.0, None), (tag + timedelta(minutes=30), 1, 10.0, None),
                           (tag + timedelta(hours=12), 1, 10.0, None)])
    for _ in range(3):
        await _job(con)
    richtig = await con.fetchval("SELECT integral / dauer FROM zeitmittel_tag WHERE zeit = $1", tag)
    # Rohdaten bis Mitternacht UTC gelöscht (erste Stunde des Berliner Tags weg)
    utc0 = datetime.combine((tag + timedelta(hours=3)).date(), datetime.min.time(), UTC)
    await con.execute("DELETE FROM messung WHERE zeit < $1", utc0)
    await con.execute("INSERT INTO einstellung VALUES ('roh_geloescht_bis', $1)", str(utc0))  # wie lzs_aufraeumen
    # Nachlieferung mittags in diesen Tag
    await _schreiben(con, [(tag + timedelta(hours=13), 1, 10.0, None)])
    await con.execute("INSERT INTO lieferung (von, bis) VALUES ($1, $1)", tag + timedelta(hours=13))
    for _ in range(3):
        await _job(con)
    nachher = await con.fetchval("SELECT integral / dauer FROM zeitmittel_tag WHERE zeit = $1", tag)
    assert nachher == richtig
    # Stunden ab der Grenze werden trotzdem neu gerechnet
    assert await con.fetchval("SELECT count(*) FROM zeitmittel_60 WHERE zeit = $1",
                              tag + timedelta(hours=13)) == 1


async def test_nichts_vor_der_loeschgrenze_neu_rechnen(con) -> None:
    """Auch eine Lieferung weit vor der Löschgrenze rechnet nichts davor neu (alle Stufen)."""
    jetzt = await con.fetchval("SELECT now()")
    grenze = datetime.combine((jetzt - timedelta(days=2)).date(), datetime.min.time(), UTC)
    await _schreiben(con, [(grenze + timedelta(hours=2), 1, 1.0, None)])
    for _ in range(3):
        await _job(con)
    await con.execute("INSERT INTO einstellung VALUES ('roh_geloescht_bis', $1)", str(grenze))
    alt = grenze - timedelta(days=3)
    for stufe in ("15", "60", "tag"):   # Merker vor der Grenze: dürfen nicht verschwinden
        await con.execute(f"INSERT INTO zeitmittel_{stufe} VALUES ($1, 99, -1, 1)", _raster(stufe, alt))
        await con.execute(f"INSERT INTO zeitmittel_{stufe} VALUES ($1, 99, -1, 1)",
                          _raster(stufe, grenze - timedelta(minutes=1)))
    await con.execute("INSERT INTO lieferung (von, bis) VALUES ($1, $1)", alt)
    for _ in range(3):
        await _job(con)
    for stufe in ("15", "60", "tag"):
        assert await con.fetchval(f"SELECT count(*) FROM zeitmittel_{stufe} WHERE entitaet_id = 99") == 2, stufe


# ------------------------------------------------- 800: Zeitmittel für übernommene Tage

def _block_800() -> str:
    text = (SQL / "800_uebernahme_ltss.sql").read_text()
    m = re.search(r"DO \$\$\nBEGIN\n    IF to_regprocedure\('zeitmittel_neu_ab.*?END \$\$;", text, re.S)
    assert m
    return m.group(0)


async def test_800_uebernommene_tage_bekommen_zeitmittel(con) -> None:
    """HA schreibt schon ins Zielschema (Job steht bei jetzt), dann übernimmt 800 alte
    Rohdaten ohne Lieferprotokoll. Ohne Anstoß blieben diese Tage ohne Zeitmittel."""
    jetzt = await con.fetchval("SELECT now()")
    await _schreiben(con, [(jetzt - timedelta(minutes=50), 1, 7.0, None)])
    for _ in range(2):
        await _job(con)
    wm_vorher = await _wm(con, "15")
    assert wm_vorher >= _raster("15", jetzt - timedelta(minutes=50))
    # Übernahme: 5 Tage Rohdaten, start_neu = Beginn (volle Stunde)
    beginn = _raster("60", jetzt - timedelta(days=5))
    await _schreiben(con, [(beginn + timedelta(hours=h, minutes=7), 1, float(h % 11), None)
                           for h in range(0, 4 * 24, 2)])
    await con.execute("INSERT INTO einstellung VALUES ('start_neu', $1)", beginn.isoformat())
    await con.execute(_block_800())
    for stufe in ("15", "60", "tag"):
        assert await _wm(con, stufe) == _raster(stufe, beginn)
    for _ in range(4):   # 3 Tage je Lauf
        await _job(con)
    zeilen = [(r["zeit"], 1, r["wert_num"], None) for r in await con.fetch("SELECT * FROM messung")]
    for stufe in ("15", "60", "tag"):
        von = _raster(stufe, beginn)
        bis = _raster(stufe, jetzt - timedelta(minutes=2))
        assert await _wm(con, stufe) == bis
        _gleich(await _ist(con, stufe), _soll(stufe, zeilen, von, bis))
    # ein Tag mitten in der Übernahme ist wirklich gerechnet
    assert await con.fetchval("SELECT count(*) FROM zeitmittel_tag WHERE zeit = $1",
                              _raster("tag", beginn + timedelta(days=2))) == 1


async def test_800_setzt_nur_zurueck_nie_vor(con) -> None:
    await con.execute("INSERT INTO einstellung VALUES ('zm_15', $1), ('zm_60', $1), ('zm_tag', $1)",
                      T(0, tag=20).isoformat())
    await con.execute("INSERT INTO einstellung VALUES ('start_neu', $1)", T(0, tag=22).isoformat())
    await con.execute(_block_800())
    for stufe in ("15", "60", "tag"):
        assert await _wm(con, stufe) == T(0, tag=20)


async def test_800_ohne_009_oder_ohne_rohdaten_kein_fehler(con) -> None:
    await con.execute(_block_800())                    # start_neu fehlt
    assert await _wm(con, "15") is None
    await con.execute("INSERT INTO einstellung VALUES ('start_neu', $1)", T(0).isoformat())
    await con.execute("DROP FUNCTION zeitmittel_neu_ab(timestamptz)")
    await con.execute(_block_800())                    # 009 fehlt
    assert await _wm(con, "15") is None
