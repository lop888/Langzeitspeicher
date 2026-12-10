"""800_uebernahme_ltss.sql als Ganzes über psql, auf einfachem PostgreSQL.

Nachgebaut: LTSS-Tabellen in public (ltss, ltss_15, ltss_60, ltss_last), das Zielschema
nur mit dem, was 800 braucht, time_bucket und last() wie TimescaleDB. Das Skript selbst
läuft unverändert (pause=0).

Geprüft wird der mehrfache Start: zwei Läufe gleichzeitig, ein späterer zweiter Lauf
(LTSS hat dann ältere Rohdaten gelöscht) und HA, das schon in das Zielschema schreibt.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
import subprocess

import asyncpg
import pytest

from test_db_pg import HOST, PORT, SQL, _psql
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

SCHEMA = "lzs_imp800"


def _anlegen() -> None:
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        DROP TABLE IF EXISTS public.ltss, public.ltss_15, public.ltss_60, public.ltss_last;
        CREATE TABLE public.ltss (time timestamptz, entity_id text, state text, attributes jsonb);
        CREATE TABLE public.ltss_15 (time timestamptz, entity_id text, state text);
        CREATE TABLE public.ltss_60 (time timestamptz, entity_id text, state text);
        CREATE TABLE public.ltss_last (entity_id text);
        CREATE SCHEMA {SCHEMA};
        SET search_path TO {SCHEMA}, public;
        CREATE FUNCTION time_bucket(i interval, ts timestamptz) RETURNS timestamptz
            LANGUAGE sql IMMUTABLE AS $f$ SELECT date_bin(i, ts, '2000-01-03 00:00+00') $f$;
        CREATE TYPE _lf AS (v float8, t timestamptz);
        CREATE TYPE _lt AS (v text, t timestamptz);
        CREATE FUNCTION _lf_sf(s _lf, v float8, t timestamptz) RETURNS _lf LANGUAGE sql IMMUTABLE
            AS $f$ SELECT CASE WHEN s IS NULL OR t >= (s).t THEN ROW(v, t)::_lf ELSE s END $f$;
        CREATE FUNCTION _lt_sf(s _lt, v text, t timestamptz) RETURNS _lt LANGUAGE sql IMMUTABLE
            AS $f$ SELECT CASE WHEN s IS NULL OR t >= (s).t THEN ROW(v, t)::_lt ELSE s END $f$;
        CREATE FUNCTION _lf_ff(s _lf) RETURNS float8 LANGUAGE sql IMMUTABLE AS $f$ SELECT (s).v $f$;
        CREATE FUNCTION _lt_ff(s _lt) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT (s).v $f$;
        CREATE AGGREGATE last(float8, timestamptz) (sfunc = _lf_sf, stype = _lf, finalfunc = _lf_ff);
        CREATE AGGREGATE last(text, timestamptz) (sfunc = _lt_sf, stype = _lt, finalfunc = _lt_ff);
        CREATE TABLE schema_version (version int, skript text);
        INSERT INTO schema_version VALUES (3, 'nachbau');
        CREATE TABLE entitaet (id serial PRIMARY KEY, entity_id text UNIQUE, einheit text,
                               art text NOT NULL DEFAULT 'mittel');
        CREATE TABLE einstellung (name text PRIMARY KEY, wert text NOT NULL);
        INSERT INTO einstellung VALUES ('start_neu', date_trunc('hour', now())::text);
        CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT wert::timestamptz FROM einstellung WHERE name = 'start_neu' $f$;
        CREATE TABLE messung (zeit timestamptz NOT NULL, entitaet_id int NOT NULL,
                              wert_num float8, wert_text text, attribut_id int);
        CREATE TABLE lieferung (id serial, empfangen timestamptz DEFAULT now(),
                                von timestamptz, bis timestamptz);
        CREATE TABLE archiv_stunde (zeit timestamptz, entitaet_id int, summe float8, anzahl bigint,
                                    letzter float8, letzter_text text, quelle text,
                                    UNIQUE (entitaet_id, zeit));
    """)


def _lauf(extra: tuple[str, ...] = (), luecken: str | None = "verwerfen") -> subprocess.CompletedProcess:
    modus = ("-v", f"luecken={luecken}") if luecken is not None else ()
    return subprocess.run(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q",
         "-v", f"schema={SCHEMA}", "-v", "pause=0", *modus, *extra, "-f", str(SQL / "800_uebernahme_ltss.sql")],
        text=True, capture_output=True, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"},
    )


@pytest.fixture
async def con():
    _anlegen()
    c = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                              server_settings={"search_path": f"{SCHEMA}, public", "timezone": "UTC"})
    yield c
    await c.close()
    _psql("DROP TABLE IF EXISTS public.ltss, public.ltss_15, public.ltss_60, public.ltss_last;")


async def _heute(con) -> datetime:
    return await con.fetchval("SELECT date_trunc('day', now())")


async def _ltss_fuellen(con, heute: datetime, tage: int = 3) -> list[tuple]:
    """Rohdaten ab vor `tage` Tagen bis heute 00:30 (heute wird ausgelassen), alle 2 h."""
    zeilen = []
    t = heute - timedelta(days=tage)
    i = 0
    while t <= heute + timedelta(minutes=30):
        zeilen.append((t + timedelta(minutes=5), "sensor.p", str(float(i % 7))))
        zeilen.append((t + timedelta(minutes=5), "sensor.zaehler", str(100.0 + i)))
        if i % 5 == 0:
            zeilen.append((t + timedelta(minutes=6), "sensor.p", "unavailable"))
        t += timedelta(hours=2)
        i += 1
    await con.executemany("INSERT INTO public.ltss VALUES ($1, $2, $3, NULL)", zeilen)
    # Archiv: Stunden vor den Rohdaten
    alt = heute - timedelta(days=tage + 2)
    await con.executemany("INSERT INTO public.ltss_60 VALUES ($1, 'sensor.p', $2)",
                          [(alt + timedelta(hours=h), str(h)) for h in range(24)])
    await con.execute("INSERT INTO public.ltss_last VALUES ('sensor.zaehler')")
    return zeilen


def _gueltig_vor(zeilen, grenze) -> list[tuple]:
    return sorted((z[0], z[1], float(z[2])) for z in zeilen
                  if z[2] != "unavailable" and z[0] < grenze)


async def _messung(con) -> list[tuple]:
    return sorted((r["zeit"], r["entity_id"], r["wert_num"]) for r in await con.fetch(
        "SELECT m.zeit, e.entity_id, m.wert_num FROM messung m JOIN entitaet e ON e.id = m.entitaet_id"))


async def test_erster_lauf_uebernimmt_bis_heute(con) -> None:
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    r = _lauf()
    assert r.returncode == 0, r.stderr
    assert await _messung(con) == _gueltig_vor(zeilen, heute)
    assert await con.fetchval("SELECT start_neu()") == heute - timedelta(days=3)
    assert await con.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'uebernahme_roh_%'") == 3
    assert await con.fetchval("SELECT count(*) FROM archiv_stunde") == 24
    assert await con.fetchval("SELECT art FROM entitaet WHERE entity_id = 'sensor.zaehler'") == "letzter"


async def test_zweiter_lauf_schreibt_nichts_doppelt_und_start_neu_bleibt(con) -> None:
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    assert _lauf().returncode == 0
    start = await con.fetchval("SELECT start_neu()")
    # LTSS löscht inzwischen den ältesten Tag (Haltedauer)
    await con.execute("DELETE FROM public.ltss WHERE time < $1", heute - timedelta(days=2))
    r = _lauf()
    assert r.returncode == 0, r.stderr
    assert await con.fetchval("SELECT start_neu()") == start        # nicht nach vorn
    assert await _messung(con) == _gueltig_vor(zeilen, heute)       # nichts doppelt
    assert await con.fetchval("SELECT count(*) FROM archiv_stunde") == 24


async def test_gleichzeitiger_lauf_bricht_ab(con) -> None:
    heute = await _heute(con)
    await _ltss_fuellen(con, heute)
    await con.execute("SELECT pg_advisory_lock(hashtext($1))", f"{SCHEMA}.uebernahme_ltss")
    r = _lauf()
    assert r.returncode != 0
    assert "Übernahme läuft bereits" in r.stderr
    assert await con.fetchval("SELECT count(*) FROM messung") == 0
    assert await con.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'uebernahme%'") == 0
    await con.execute("SELECT pg_advisory_unlock(hashtext($1))", f"{SCHEMA}.uebernahme_ltss")
    assert _lauf().returncode == 0     # Sperre endet mit der Sitzung, danach geht es


async def test_live_daten_vorhanden_uebernahme_endet_davor(con) -> None:
    """HA schreibt seit gestern 13:00 ins Zielschema (mit Lieferprotokoll)."""
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    live_ab = heute - timedelta(hours=11)
    await con.execute("INSERT INTO entitaet (entity_id) VALUES ('sensor.p')")
    live = [(live_ab + timedelta(hours=h), 1, 50.0 + h, None) for h in range(14)]
    await con.executemany("INSERT INTO messung VALUES ($1, $2, $3, $4, NULL)", live)
    await con.execute("INSERT INTO lieferung (empfangen, von, bis) VALUES ($1, $1, $2)", live_ab, live[-1][0])
    r = _lauf()
    assert r.returncode == 0, r.stderr
    erwartet = sorted(_gueltig_vor(zeilen, live_ab) + [(z[0], "sensor.p", z[2]) for z in live])
    assert await _messung(con) == erwartet
    # Lieferprotokoll aufgeräumt (30 Tage) und neuer Live-Wert: Grenze bleibt, nichts doppelt
    await con.execute("DELETE FROM lieferung")
    r = _lauf()
    assert r.returncode == 0, r.stderr
    assert await _messung(con) == erwartet
    assert await con.fetchval("SELECT wert::timestamptz FROM einstellung WHERE name = 'uebernahme_live_ab'") \
        == live_ab


async def test_live_daten_ohne_lieferprotokoll_beim_ersten_lauf(con) -> None:
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    live_ab = heute - timedelta(days=1, hours=-3)
    await con.execute("INSERT INTO entitaet (entity_id) VALUES ('sensor.p')")
    await con.execute("INSERT INTO messung VALUES ($1, 1, 9.0, NULL, NULL)", live_ab)
    assert _lauf().returncode == 0
    erwartet = sorted(_gueltig_vor(zeilen, live_ab) + [(live_ab, "sensor.p", 9.0)])
    assert await _messung(con) == erwartet


async def test_abgebrochener_lauf_holt_spaeter_fehlende_tage(con) -> None:
    """Ohne Live-Daten gibt es keine feste Grenze: was beim ersten Lauf fehlte, kommt."""
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    # erster Lauf kam nur bis zum ersten Tag (als wäre er danach abgebrochen)
    erster = (heute - timedelta(days=3)).date()
    await con.execute("INSERT INTO entitaet (entity_id) VALUES ('sensor.p'), ('sensor.zaehler')")
    await con.execute(
        """INSERT INTO messung SELECT l.time, e.id, l.state::float8, NULL, NULL FROM public.ltss l
           JOIN entitaet e USING (entity_id) WHERE l.state <> 'unavailable' AND l.time::date = $1""", erster)
    await con.execute("INSERT INTO einstellung VALUES ($1, '1')", f"uebernahme_roh_{erster}")
    assert _lauf().returncode == 0
    assert await _messung(con) == _gueltig_vor(zeilen, heute)
    assert await con.fetchval("SELECT count(*) FROM einstellung WHERE name = 'uebernahme_live_ab'") == 0


async def test_zweiter_start_waehrend_der_erste_laeuft(con) -> None:
    """Die Sperre muss über die ganze Sitzung halten, nicht nur über eine Transaktion."""
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    erster = subprocess.Popen(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q",
         "-v", f"schema={SCHEMA}", "-v", "pause=1", "-v", "luecken=verwerfen",
         "-f", str(SQL / "800_uebernahme_ltss.sql")],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"})
    try:
        for _ in range(100):   # warten, bis der erste in den Rohdaten ist
            if await con.fetchval("SELECT count(*) FROM einstellung WHERE name LIKE 'uebernahme_roh_%'"):
                break
            await asyncio.sleep(0.05)
        zweiter = _lauf()
        assert zweiter.returncode != 0
        assert "Übernahme läuft bereits" in zweiter.stderr
    finally:
        _out, err = erster.communicate(timeout=30)
    assert erster.returncode == 0, err
    assert await _messung(con) == _gueltig_vor(zeilen, heute)


async def test_live_grenze_wird_nie_spaeter(con) -> None:
    """Abgebrochener Lauf (erst ein Tag übernommen), HA schreibt seit gestern 13:00.
    Inzwischen ist der erste Eintrag im Lieferprotokoll aufgeräumt, nur ein späterer
    bleibt: Die festgehaltene Grenze darf dadurch nicht später werden."""
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    live_ab = heute - timedelta(hours=11)
    await con.execute("INSERT INTO entitaet (entity_id) VALUES ('sensor.p'), ('sensor.zaehler')")
    erster = (heute - timedelta(days=3)).date()
    await con.execute(
        """INSERT INTO messung SELECT l.time, e.id, l.state::float8, NULL, NULL FROM public.ltss l
           JOIN entitaet e USING (entity_id) WHERE l.state <> 'unavailable' AND l.time::date = $1""", erster)
    await con.execute("INSERT INTO einstellung VALUES ($1, '1'), ('uebernahme_live_ab', $2)",
                      f"uebernahme_roh_{erster}", live_ab.isoformat())
    live = [(live_ab + timedelta(hours=h), 1, 50.0 + h, None) for h in range(14)]
    await con.executemany("INSERT INTO messung VALUES ($1, $2, $3, $4, NULL)", live)
    await con.execute("INSERT INTO lieferung (empfangen, von, bis) VALUES ($1, $1, $1)", live_ab + timedelta(hours=6))
    r = _lauf()
    assert r.returncode == 0, r.stderr
    erwartet = sorted(_gueltig_vor(zeilen, live_ab) + [(z[0], "sensor.p", z[2]) for z in live])
    assert await _messung(con) == erwartet


# ------------------------------------------------------------- Lücken wie die Integration

from custom_components.lzs.logik import AKTION_NULL, AKTION_VERWERFEN, AusfallVerfolger  # noqa: E402

_UNGUELTIG = {"unknown", "unavailable", "", "None"}


def _wie_integration(ltss: list[tuple], modus: str, bis) -> list[tuple]:
    """LTSS-Zeilen in Zeitfolge durch den AusfallVerfolger der Integration."""
    v = AusfallVerfolger()
    ergebnis = []
    for t, eid, state in sorted(ltss, key=lambda z: (z[0], z[1])):
        ungueltig = state in _UNGUELTIG
        aktion = v.behandeln(eid, {"verwerfen": "verwerfen", "uebergang": "uebergang", "null": "null"}[modus],
                             ungueltig)
        if t >= bis or aktion == AKTION_VERWERFEN:
            continue
        ergebnis.append((t, eid, None if aktion == AKTION_NULL else float(state)))
    return sorted(ergebnis, key=lambda z: (z[0], z[1], z[2] is not None, z[2] or 0))


async def _messung_mit_luecken(con) -> list[tuple]:
    rows = await _messung(con)
    return sorted(rows, key=lambda z: (z[0], z[1], z[2] is not None, z[2] or 0))


async def _ltss_mit_ausfaellen(con, heute) -> list[tuple]:
    """Ausfälle innerhalb eines Tages, über Mitternacht, mehrfach hintereinander und bei
    einer Entität, die über einen Tag lang still war (Vorzustand liegt weit zurück)."""
    z = []
    t0 = heute - timedelta(days=4)
    for h in range(0, 4 * 24, 3):
        t = t0 + timedelta(hours=h, minutes=1)
        if h % 13 == 0:
            z.append((t, "sensor.a", "unavailable"))
            z.append((t + timedelta(minutes=1), "sensor.a", "unknown"))
        else:
            z.append((t, "sensor.a", str(float(h))))
    # über Mitternacht: gültig 23:30, ungültig 00:10 und 00:20, gültig 01:00
    m = heute - timedelta(days=2)
    z += [(m - timedelta(minutes=30), "sensor.b", "5"), (m + timedelta(minutes=10), "sensor.b", "unavailable"),
          (m + timedelta(minutes=20), "sensor.b", "unavailable"), (m + timedelta(hours=1), "sensor.b", "6")]
    # still: letzter gültiger Wert vor 3 Tagen, dann Ausfall
    z += [(heute - timedelta(days=3, hours=20), "sensor.still", "1"),
          (heute - timedelta(hours=5), "sensor.still", "unavailable")]
    # Tag endet im Ausfall, nächster beginnt im Ausfall: keine zweite Lücke (der
    # maßgebliche Vorzustand ist der letzte, nicht der erste gültige davor)
    d = heute - timedelta(days=3)
    z += [(d + timedelta(hours=10), "sensor.d", "1"), (d + timedelta(hours=20), "sensor.d", "unavailable"),
          (d + timedelta(days=1, minutes=30), "sensor.d", "unavailable"),
          (d + timedelta(days=1, hours=2), "sensor.d", "2")]
    # Beginn der Rohdaten ungültig: kein Vorzustand
    z += [(t0, "sensor.c", "unavailable"), (t0 + timedelta(hours=2), "sensor.c", "3")]
    await con.executemany("INSERT INTO public.ltss VALUES ($1, $2, $3, NULL)", z)
    return z


@pytest.mark.parametrize("modus", ["verwerfen", "uebergang", "null"])
async def test_luecken_wie_integration(con, modus) -> None:
    heute = await _heute(con)
    ltss = await _ltss_mit_ausfaellen(con, heute)
    r = _lauf(luecken=modus)
    assert r.returncode == 0, r.stderr
    soll = _wie_integration(ltss, modus, heute)
    assert await _messung_mit_luecken(con) == soll
    luecken = sum(1 for x in soll if x[2] is None)
    assert luecken == {"verwerfen": 0, "uebergang": 5, "null": 12}[modus], luecken


async def test_uebergang_ueber_mitternacht_und_nach_langer_stille(con) -> None:
    heute = await _heute(con)
    await _ltss_mit_ausfaellen(con, heute)
    assert _lauf(luecken="uebergang").returncode == 0
    m = heute - timedelta(days=2)
    rows = await con.fetch("""SELECT m.zeit FROM messung m JOIN entitaet e ON e.id = m.entitaet_id
                              WHERE m.wert_num IS NULL AND e.entity_id = $1 ORDER BY 1""", "sensor.b")
    assert [r["zeit"] for r in rows] == [m + timedelta(minutes=10)]   # nur die erste
    still = await con.fetchval("""SELECT count(*) FROM messung m JOIN entitaet e ON e.id = m.entitaet_id
                                  WHERE m.wert_num IS NULL AND e.entity_id = 'sensor.still'""")
    assert still == 1
    c = await con.fetchval("""SELECT count(*) FROM messung m JOIN entitaet e ON e.id = m.entitaet_id
                              WHERE m.wert_num IS NULL AND e.entity_id = 'sensor.c'""")
    assert c == 0   # ohne Vorzustand nichts markieren
    d = await con.fetch("""SELECT m.zeit FROM messung m JOIN entitaet e ON e.id = m.entitaet_id
                           WHERE m.wert_num IS NULL AND e.entity_id = 'sensor.d'""")
    assert [r["zeit"] for r in d] == [heute - timedelta(days=3) + timedelta(hours=20)]


async def test_luecken_pflicht_und_gleich_bleiben(con) -> None:
    heute = await _heute(con)
    await _ltss_fuellen(con, heute)
    r = _lauf(luecken=None)
    assert r.returncode != 0 and "luecken=verwerfen|uebergang|null" in r.stderr
    r = _lauf(luecken="markieren")
    assert r.returncode != 0 and "„markieren“" in r.stderr
    assert await con.fetchval("SELECT count(*) FROM messung") == 0
    assert _lauf(luecken="uebergang").returncode == 0
    r = _lauf(luecken="null")
    assert r.returncode != 0 and "luecken=uebergang" in r.stderr


async def test_startbestand_mit_alten_zeitstempeln_verschiebt_grenze_nicht(con) -> None:
    """Die erste Lieferung (angekommen gestern 13:00) enthält den Startbestand mit dem
    Zeitpunkt der letzten Änderung – hier 2 Tage alt – und Puffer-Zeilen kurz vor der
    Ankunft. Grenze ist die Ankunft, nicht der älteste Zeitstempel; was gleich in LTSS
    steht, wird nicht doppelt geschrieben."""
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    ankunft = heute - timedelta(hours=11)
    await con.execute("INSERT INTO entitaet (entity_id) VALUES ('sensor.p'), ('sensor.zaehler')")
    nr = {r["entity_id"]: r["id"] for r in await con.fetch("SELECT id, entity_id FROM entitaet")}
    gueltig = [z for z in zeilen if z[2] != "unavailable"]
    alt = max((z for z in gueltig if z[0] < heute - timedelta(days=2)), key=lambda z: z[0])
    puffer = max((z for z in gueltig if z[0] < ankunft), key=lambda z: z[0])
    live = [(ankunft + timedelta(hours=h, minutes=30), nr["sensor.p"], 70.0 + h) for h in range(10)]
    for t, eid, st in (alt, puffer):
        await con.execute("INSERT INTO messung VALUES ($1, $2, $3, NULL, NULL)", t, nr[eid], float(st))
    await con.executemany("INSERT INTO messung VALUES ($1, $2, $3, NULL, NULL)", live)
    await con.execute("INSERT INTO lieferung (empfangen, von, bis) VALUES ($1, $2, $3)",
                      ankunft, alt[0], live[-1][0])
    r = _lauf()
    assert r.returncode == 0, r.stderr
    erwartet = sorted(_gueltig_vor(zeilen, ankunft) + [(t, "sensor.p", v) for t, _e, v in live])
    assert await _messung(con) == erwartet       # alles bis zur Ankunft, nichts doppelt


# ------------------------------------------------------- 810: Vergleich 3a (Zeilen pro Tag)

def _810_3a() -> list[dict]:
    """Abschnitt 3a aus 810 unverändert, mit der Grenze wie in 810 (\\gset)."""
    text = (SQL / "810_vergleich_ltss.sql").read_text()
    grenze = re.search(r"SELECT least\(date_trunc\('day', now\(\)\),.*?\\gset\n", text, re.S).group(0)
    block = re.search(r"-- 3a_anfang\n(.*?)-- 3a_ende", text, re.S).group(1)
    skript = (f"\\set ON_ERROR_STOP on\nSET search_path TO {SCHEMA}, public;\n{grenze}{block}"
              "\\echo ===CSV===\n\\copy (SELECT * FROM _vergleich_3a ORDER BY tag) TO STDOUT CSV HEADER\n")
    r = subprocess.run(["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q"],
                       input=skript, text=True, capture_output=True, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    zeilen = r.stdout.split("===CSV===\n", 1)[1].strip().splitlines()
    kopf = zeilen[0].split(",")
    return [dict(zip(kopf, z.split(","), strict=True)) for z in zeilen[1:]]


async def test_810_3a_ohne_differenz_mit_nan_und_luecken(con) -> None:
    heute = await _heute(con)
    await _ltss_mit_ausfaellen(con, heute)
    await con.execute("INSERT INTO public.ltss VALUES ($1, 'sensor.x', 'nan', NULL), ($2, 'sensor.x', 'inf', NULL)",
                      heute - timedelta(days=1, hours=3), heute - timedelta(days=1, hours=2))
    assert _lauf(luecken="uebergang").returncode == 0
    tage = _810_3a()
    assert tage and all(t["differenz"] == "0" for t in tage), tage
    assert sum(int(t["luecken"]) for t in tage) == 5
    assert sum(int(t["live"]) for t in tage) == 0
    # Gegenprobe: eine übernommene Zeile fehlt -> Differenz 1 an genau dem Tag
    await con.execute("""DELETE FROM messung WHERE ctid = (SELECT ctid FROM messung
                         WHERE wert_num IS NOT NULL ORDER BY zeit LIMIT 1)""")
    tage = _810_3a()
    assert [t["differenz"] for t in tage].count("1") == 1
    assert all(t["differenz"] in ("0", "1") for t in tage)


async def test_810_3a_mit_live_daten_und_startbestand(con) -> None:
    heute = await _heute(con)
    zeilen = await _ltss_fuellen(con, heute)
    ankunft = heute - timedelta(hours=11)
    await con.execute("INSERT INTO entitaet (entity_id) VALUES ('sensor.p'), ('sensor.zaehler')")
    nr = {r["entity_id"]: r["id"] for r in await con.fetch("SELECT id, entity_id FROM entitaet")}
    gueltig = [z for z in zeilen if z[2] != "unavailable"]
    alt = max((z for z in gueltig if z[0] < heute - timedelta(days=2)), key=lambda z: z[0])
    await con.execute("INSERT INTO messung VALUES ($1, $2, $3, NULL, NULL)", alt[0], nr[alt[1]], float(alt[2]))
    live = [(ankunft + timedelta(hours=h, minutes=30), nr["sensor.p"], 70.0 + h) for h in range(10)]
    await con.executemany("INSERT INTO messung VALUES ($1, $2, $3, NULL, NULL)", live)
    await con.execute("INSERT INTO lieferung (empfangen, von, bis) VALUES ($1, $2, $3)", ankunft, alt[0], live[-1][0])
    assert _lauf().returncode == 0
    tage = _810_3a()
    assert all(t["differenz"] == "0" for t in tage), tage
    assert sum(int(t["live"]) for t in tage) == 10
