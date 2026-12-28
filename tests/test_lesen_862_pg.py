"""0.1.65: SQL 862 liest Verläufe schneller. Es darf dabei nichts anderes liefern als vorher.

Die Daten hier sind absichtlich unbequem: zwei Zustände zur selben Mikrosekunde, Markierungen neben gültigen Werten, hunderte
Markierungen hintereinander, umbenannte Entitäten, Ausfälle über alle Grenzen (behaltene Rohdaten, festgehaltene Markierungen,
komprimierte Tage), Lücken vor und nach dem nächtlichen Festhalten. Mit Zufallsdaten und gestellter Uhr dasselbe in
tests_extern/zufall (sim.py --schnell), mit einer Datenbank in echter Größe in tests_extern/tempo.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests/test_lesen_862_pg.py
"""

from __future__ import annotations

import os
import pathlib
import random
import re
import subprocess

import pytest

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = pathlib.Path(__file__).resolve().parent.parent / "sql"
DB, S, PW = "lzs_test_862", "lzs862", "pw_862"
pytestmark = pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt")

ENTITAETEN = ["sensor.dicht", "sensor.marken", "sensor.flattert", "sensor.fehler", "sensor.neuer_name", "sensor.alter_name", "sensor.beides", "sensor.text",
              "sensor.behalten", "sensor.lang_weg", "sensor.still", "sensor.gibt_es_nicht"]


def _psql(sql: str | None = None, db: str = DB, datei: str | None = None, pruefen: bool = True, rolle: str = "postgres", ordner: pathlib.Path = SQL) -> str:
    cmd = ["psql", "-h", HOST, "-p", str(PORT), "-U", rolle, "-d", db, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
           "-v", f"schema={S}", "-v", f"writer_pw={PW}", "-v", f"reader_pw={PW}r"]
    r = subprocess.run([*cmd, "-f", str(ordner / datei)] if datei else cmd, input=None if datei else f"SET search_path = {S}, public;\n{sql}",
                       capture_output=True, text=True, timeout=600, env={**os.environ, "PGPASSWORD": PW + "r"})
    if pruefen and r.returncode != 0:
        raise AssertionError(f"psql: {r.stderr[-2500:]}")
    return r.stdout.strip() if pruefen else r.stdout + r.stderr


FUELLEN = """
CREATE TABLE beginn_aufbau AS SELECT now() AS t;
UPDATE einstellung SET wert = date_trunc('hour', now() - INTERVAL '35 days')::text WHERE name = 'start_neu';
SELECT r.* FROM (VALUES ('sensor.dicht', 'W', 'mittel'), ('sensor.marken', 'W', 'mittel'), ('sensor.flattert', '°C', 'mittel'), ('sensor.fehler', 'kWh', 'letzter'),
    ('sensor.neuer_name', 'W', 'mittel'), ('sensor.beides', 'W', 'mittel'), ('sensor.text', NULL, 'letzter'), ('sensor.behalten', 'W', 'mittel'), ('sensor.lang_weg', 'W', 'mittel'),
    ('sensor.still', 'W', 'mittel'), ('sensor.fehler#f1g', NULL, 'letzter'), ('sensor.neuer_name#f1g', NULL, 'letzter'), ('sensor.alter_name#f1g', NULL, 'letzter'),
    ('sensor.beides#f1g', NULL, 'letzter'), ('sensor.behalten#f1g', NULL, 'letzter'), ('sensor.dicht#f1g', NULL, 'letzter'), ('sensor.lang_weg#f1g', NULL, 'letzter')) v(n, eh, a),
    LATERAL register_entitaet(v.n, v.eh, v.a) r;
INSERT INTO entitaet_alias (alias, entitaet_id) VALUES ('sensor.alter_name', entitaet_nummer('sensor.neuer_name'));
SELECT setze_roh_behalten(ARRAY['sensor.behalten'], true);
-- gewöhnliche Werte
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT t, entitaet_nummer('sensor.dicht'), extract(epoch FROM t)::int % 997 FROM generate_series(now() - INTERVAL '13 days', now() - INTERVAL '1 minute', INTERVAL '31 seconds') t;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT t, entitaet_nummer(n), extract(epoch FROM t)::int % 101
    FROM unnest(ARRAY['sensor.marken', 'sensor.fehler', 'sensor.neuer_name', 'sensor.beides', 'sensor.behalten']) n, generate_series(now() - INTERVAL '13 days', now() - INTERVAL '1 minute', INTERVAL '11 minutes') t;
INSERT INTO messung (zeit, entitaet_id, wert_text) SELECT t, entitaet_nummer('sensor.text'), 'z' || (extract(epoch FROM t)::int / 3000 % 7) FROM generate_series(now() - INTERVAL '13 days', now(), INTERVAL '50 minutes') t;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT t, entitaet_nummer('sensor.lang_weg'), 5 FROM generate_series(now() - INTERVAL '13 days', now() - INTERVAL '12 days', INTERVAL '10 minutes') t;
INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (now() - INTERVAL '6 days', entitaet_nummer('sensor.still'), 3);
-- Markierungen (Lücken-Modus null): einzelne, mehrere hintereinander, eine neben einem gültigen Wert zur selben Zeit, eine am Ende
INSERT INTO messung (zeit, entitaet_id) SELECT date_trunc('hour', now()) - k * INTERVAL '37 hours' + j * INTERVAL '4 minutes', entitaet_nummer('sensor.marken') FROM generate_series(1, 8) k, generate_series(0, 2) j;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT m.zeit, m.entitaet_id, 77 FROM messung m WHERE m.entitaet_id = entitaet_nummer('sensor.marken') AND m.wert_num IS NULL ORDER BY m.zeit DESC OFFSET 4 LIMIT 5;
INSERT INTO messung (zeit, entitaet_id) VALUES (now() - INTERVAL '30 seconds', entitaet_nummer('sensor.marken'));
-- flattert: 900 Markierungen im Wechsel mit Werten (mehr als die 500, ab denen anders gelesen wird)
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT now() - INTERVAL '3 days' + i * INTERVAL '3 minutes', entitaet_nummer('sensor.flattert'), CASE WHEN i % 2 = 0 THEN i END FROM generate_series(1, 1400) i;
-- Fehler-Entitäten: kurze und lange Ausfälle, Zustandswechsel, zwei Meldungen zur selben Zeit, einer läuft noch
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT now() - k * INTERVAL '29 hours' + j * INTERVAL '25 minutes', entitaet_nummer('sensor.fehler#f1g'), (ARRAY[1, 2, 0])[j + 1] FROM generate_series(1, 10) k, generate_series(0, 2) j;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT now() - INTERVAL '50 hours', entitaet_nummer('sensor.fehler#f1g'), w FROM (VALUES (0), (2)) v(w);
INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (now() - INTERVAL '20 minutes', entitaet_nummer('sensor.fehler#f1g'), 2);
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT now() - k * INTERVAL '41 hours' + j * INTERVAL '3 hours', entitaet_nummer('sensor.neuer_name#f1g'), 1 - j FROM generate_series(1, 5) k, generate_series(0, 1) j;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT now() - INTERVAL '9 days' - j * INTERVAL '5 hours', entitaet_nummer('sensor.alter_name#f1g'), j FROM generate_series(0, 1) j;
INSERT INTO messung (zeit, entitaet_id, wert_num) VALUES (now() - INTERVAL '12 days', entitaet_nummer('sensor.lang_weg#f1g'), 2);
-- beides: Fehler-Entität und Markierung im selben Sensor, auch zur selben Zeit wie ein gültiger Wert
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT m.zeit, entitaet_nummer('sensor.beides#f1g'), 1 FROM messung m WHERE m.entitaet_id = entitaet_nummer('sensor.beides') AND extract(minute FROM m.zeit)::int % 40 = 7;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT m.zeit + INTERVAL '13 minutes', m.entitaet_id, 0 FROM messung m WHERE m.entitaet_id = entitaet_nummer('sensor.beides#f1g');
INSERT INTO messung (zeit, entitaet_id) SELECT now() - k * INTERVAL '19 hours', entitaet_nummer('sensor.beides') FROM generate_series(1, 14) k;
INSERT INTO messung (zeit, entitaet_id, wert_num) SELECT now() - INTERVAL '11 days' + k * INTERVAL '31 hours' + j * INTERVAL '7 hours', entitaet_nummer('sensor.behalten#f1g'), 1 - j FROM generate_series(0, 7) k, generate_series(0, 1) j;
-- Altdaten
INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, letzter_text, quelle) SELECT t, e.id, e.id * 3, 3, e.id, CASE WHEN e.entity_id = 'sensor.text' THEN 'alt' END, 'test'
    FROM entitaet e, generate_series(start_neu() - INTERVAL '40 days', start_neu() - INTERVAL '1 hour', INTERVAL '1 hour') t WHERE e.entity_id !~ '#' AND extract(hour FROM t)::int % 5 <> e.id % 5;
CALL refresh_continuous_aggregate('archiv_tag', NULL, NULL);
-- Lebenszeichen über 34 Tage mit fünf Lücken: 3 h, 26 h (über Nacht), 6 min, 4 min (zählt nicht) und eine ganz frische
INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
SELECT gen_random_uuid(), t + INTERVAL '1 minute', t, t + INTERVAL '1 minute', 0, 0, 0, 0, 'ha' FROM generate_series(now() - INTERVAL '34 days', now() - INTERVAL '1 minute', INTERVAL '1 minute') t
WHERE NOT (t >= now() - INTERVAL '20 days' AND t < now() - INTERVAL '20 days' + INTERVAL '3 hours') AND NOT (t >= now() - INTERVAL '8 days' AND t < now() - INTERVAL '8 days' + INTERVAL '26 hours')
  AND NOT (t >= now() - INTERVAL '2 days' AND t < now() - INTERVAL '2 days' + INTERVAL '6 minutes 30 seconds') AND NOT (t >= now() - INTERVAL '30 hours' AND t < now() - INTERVAL '30 hours' + INTERVAL '4 minutes')
  AND NOT (t >= now() - INTERVAL '3 hours' AND t < now() - INTERVAL '3 hours' + INTERVAL '50 minutes');
INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
SELECT gen_random_uuid(), t, t - INTERVAL '5 seconds', t, 9, 1, 9, 1, 'ha' FROM generate_series(now() - INTERVAL '34 days', now(), INTERVAL '10 minutes') t;
INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text) SELECT DISTINCT ON (entitaet_id) entitaet_id, zeit, wert_num, wert_text FROM messung
    WHERE wert_num IS NOT NULL OR wert_text IS NOT NULL ORDER BY entitaet_id, zeit DESC ON CONFLICT (entitaet_id) DO NOTHING;
"""

ALTE_FASSUNGEN = r"""
DO $$
DECLARE f text;
BEGIN
    FOR f IN SELECT pg_get_functiondef(p.oid) FROM pg_proc p WHERE p.pronamespace = current_schema()::regnamespace AND p.proname IN ('_luecken', 'werte') LOOP
        f := regexp_replace(f, '\m_luecken\(', '_luecken_018(', 'g');
        EXECUTE regexp_replace(f, '\mwerte\(', 'werte_018(');
    END LOOP;
    EXECUTE 'CREATE VIEW ltss_kompat_018 AS ' || pg_get_viewdef('ltss_kompat'::regclass);
END $$;
"""


def weg() -> None:
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", db="postgres")
    for r in ("writer", "reader"):
        _psql(f"DROP ROLE IF EXISTS {S}_{r}", db="postgres")


def aufbauen() -> None:
    """Stand 018 mit Daten, die Fassungen von vorher unter eigenem Namen daneben. 862 ist noch nicht eingespielt."""
    weg()
    _psql(f"CREATE DATABASE {DB}", db="postgres")
    for f in sorted(SQL.glob("0*.sql")):
        _psql(datei=f.name)
    for n in ("842", "843", "844", "845", "861", "880"):
        _psql(datei=next(SQL.glob(f"{n}_*.sql")).name)
    _psql("SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000")
    _psql(FUELLEN)
    for s in ("stufe_15", "stufe_60", "stufe_tag"):
        _psql(f"CALL refresh_continuous_aggregate('{s}', NULL, date_trunc('hour', now()));")
    for _ in range(12):
        _psql("CALL lzs_zeitmittel(0, NULL);")
    # wie nach einer Nacht: aufräumen (behält, hält Markierungen fest, löscht), Lücken festhalten; danach kommen noch drei Stunden Lebenszeichen dazu
    _psql("CREATE TABLE spaeter AS SELECT * FROM lieferung WHERE bis > now() - INTERVAL '5 hours'; DELETE FROM lieferung WHERE bis > now() - INTERVAL '5 hours';")
    _psql("CALL lzs_aufraeumen(0, NULL); CALL lieferung_aufraeumen(0, NULL);")
    _psql("INSERT INTO lieferung SELECT * FROM spaeter; DROP TABLE spaeter;")
    _psql("SELECT count(compress_chunk(c, if_not_compressed => true)) FROM show_chunks('messung', older_than => now() - INTERVAL '2 days') c")
    _psql(ALTE_FASSUNGEN)
    assert int(_psql("SELECT count(*) FROM ausfall_marke")) >= 2 and int(_psql("SELECT count(*) FROM roh_behalten")) > 100
    assert int(_psql("SELECT count(*) FROM luecke")) == 3, "die ganz frische Lücke ist noch nicht festgehalten"


@pytest.fixture(scope="module")
def alt():
    if _psql("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'", db="postgres") != "1":
        pytest.skip("TimescaleDB im Test-Cluster nicht vorhanden")
    aufbauen()
    yield
    weg()


@pytest.fixture(scope="module")
def neu(alt):
    aus = _psql(datei="862_lesen_schnell.sql", pruefen=False)
    assert "Lücken: " in aus and "ltss_kompat: " in aus and "ERROR" not in aus, aus
    return aus


# ------------------------------------------------------------------ nichts anderes als vorher

UNTERSCHIED = """(SELECT string_agg(d::text, ' // ') FROM (SELECT * FROM ((SELECT 'nur alt' AS wer, a.* FROM a EXCEPT ALL SELECT 'nur alt', b.* FROM b) UNION ALL
                  (SELECT 'nur neu', b.* FROM b EXCEPT ALL SELECT 'nur neu', a.* FROM a)) d1 LIMIT 5) d)"""


def _zeitraeume(saat: int, n: int) -> list[tuple[str, str]]:
    z = random.Random(saat)
    aus = [("now() - INTERVAL '1 hour'", "now()"), ("now() - INTERVAL '1 day'", "now()"), ("now() - INTERVAL '30 days'", "now()"), ("now() - INTERVAL '60 days'", "now()"),
           ("now() - INTERVAL '8 days'", "now() - INTERVAL '6 days'"), ("now() - INTERVAL '20 days' + INTERVAL '1 hour'", "now() - INTERVAL '20 days' + INTERVAL '2 hours'"),
           ("now() - INTERVAL '3 days'", "now() + INTERVAL '2 days'")]
    while len(aus) < n:
        von = z.choice([1, 24, 300, 900]) * 3600 * z.random()
        aus.append((f"now() - INTERVAL '{von:.3f} seconds'", f"now() - INTERVAL '{von * z.random():.3f} seconds'"))
    return aus


@pytest.mark.parametrize("name", ENTITAETEN)
def test_luecken_gleich(neu, name) -> None:
    """Auch mit einem Beginn genau auf einem Eintrag und eine Mikrosekunde daneben."""
    fenster = _zeitraeume(sum(map(ord, name)), 40)
    werte = ", ".join(f"({i}, {v}, {b})" for i, (v, b) in enumerate(fenster))
    genau = f"""SELECT 1000 + row_number() OVER (), m.zeit + d * INTERVAL '1 microsecond', now() - INTERVAL '1 hour' FROM (SELECT DISTINCT zeit FROM messung
                 WHERE entitaet_id IN (SELECT id FROM entitaet WHERE entity_id LIKE '{name}%') AND zeit < now() - INTERVAL '2 hours' ORDER BY zeit DESC LIMIT 60) m, generate_series(-1, 1) d"""
    aus = _psql(f"""WITH f(i, von, bis) AS MATERIALIZED (SELECT * FROM (VALUES {werte}) v UNION ALL {genau}),
        a AS MATERIALIZED (SELECT f.i, l.* FROM f, LATERAL _luecken_018(entitaet_nummer('{name}'), '{name}', f.von, f.bis) l),
        b AS MATERIALIZED (SELECT f.i, l.* FROM f, LATERAL _luecken(entitaet_nummer('{name}'), '{name}', f.von, f.bis) l)
        SELECT (SELECT count(*) FROM f) || '|' || (SELECT count(*) FROM a) || '|' || (SELECT count(*) FROM a WHERE status = 'ausfall') || '|' || coalesce({UNTERSCHIED}, '')""")
    n, zeilen, ausfaelle, anders = aus.split("|", 3)
    assert anders == "", anders[:1500]
    assert int(n) >= 40 and int(zeilen) >= 20
    if name not in ("sensor.dicht", "sensor.text", "sensor.still", "sensor.gibt_es_nicht"):
        assert int(ausfaelle) > 20, "der Vergleich enthält wirklich Ausfälle"


@pytest.mark.parametrize("stufe", ["roh", "15", "60", "tag", None])
def test_werte_gleich(neu, stufe) -> None:
    st = "NULL" if stufe is None else f"'{stufe}'"
    for name in ENTITAETEN:
        for punkte in ("NULL", "400", "25"):
            if stufe is not None and punkte != "NULL":
                continue
            for von, bis in _zeitraeume(sum(map(ord, name)) + len(st), 14):
                anders = _psql(f"""WITH a AS MATERIALIZED (SELECT * FROM werte_018('{name}', {von}, {bis}, {st}, {punkte})), b AS MATERIALIZED (SELECT * FROM werte('{name}', {von}, {bis}, {st}, {punkte}))
                    SELECT {UNTERSCHIED}""")
                assert anders == "", (name, von, bis, stufe, punkte, anders[:900])


def test_ltss_kompat_gleich(neu) -> None:
    for wo in ("true", "x.entity_id = 'sensor.dicht'", "x.entity_id IN ('sensor.text', 'sensor.beides', 'sensor.gibt_es_nicht')", "x.entity_id LIKE 'sensor.%#f1g'",
               "x.time > now() - INTERVAL '1 day'", "x.time BETWEEN now() - INTERVAL '11 days' AND now() - INTERVAL '9 days'", "x.entity_id = 'sensor.behalten' AND x.state = '77'",
               "x.time < start_neu() + INTERVAL '3 hours' AND x.time > start_neu() - INTERVAL '3 hours'", "x.state IS NULL"):
        n, anders = _psql(f"""WITH a AS MATERIALIZED (SELECT x.time, x.entity_id, x.state, x.attributes FROM ltss_kompat_018 x WHERE {wo}),
            b AS MATERIALIZED (SELECT x.time, x.entity_id, x.state, x.attributes FROM ltss_kompat x WHERE {wo}) SELECT (SELECT count(*) FROM a) || '|' || coalesce({UNTERSCHIED}, '')""").split("|", 1)
        assert anders == "" and int(n) > 0, (wo, n, anders[:900])
    spalten = "SELECT string_agg(attname || ' ' || atttypid::regtype, ', ' ORDER BY attnum) FROM pg_attribute WHERE attrelid = '{}'::regclass AND attnum > 0"
    assert _psql(spalten.format("ltss_kompat")) == _psql(spalten.format("ltss_kompat_018")) == "time timestamp with time zone, entity_id text, state text, attributes jsonb"


# ------------------------------------------------------------------ und wirklich schneller

def _gelesen(sql: str) -> int:
    """8-kB-Seiten, die eine Abfrage anfasst (hängt nicht vom Rechner ab). Zweimal: Beim ersten Mal zählt das Planen mit."""
    aus = _psql(f"SELECT count(*) FROM ({sql}) x; EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT, COSTS OFF, TIMING OFF, SUMMARY OFF) {sql}")
    zeile = next(z for z in aus.splitlines() if "Buffers: shared" in z)
    return sum(int(x) for x in re.findall(r"(?:hit|read)=(\d+)", zeile))


def test_liest_viel_weniger(neu) -> None:
    """Gegenprobe im selben Test: Die Fassungen von vorher lesen ein Vielfaches."""
    f = "SELECT * FROM {}(entitaet_nummer('sensor.dicht'), 'sensor.dicht', now() - INTERVAL '10 days', now())"
    vorher, jetzt = _gelesen(f.format("_luecken_018")), _gelesen(f.format("_luecken"))
    assert jetzt * 5 < vorher, (vorher, jetzt)
    f = "SELECT x.time, x.state FROM {} x WHERE x.entity_id = 'sensor.text' AND x.time > now() - INTERVAL '30 days'"
    vorher, jetzt = _gelesen(f.format("ltss_kompat_018")), _gelesen(f.format("ltss_kompat"))
    plan = _psql("EXPLAIN (COSTS OFF) " + f.format("ltss_kompat"))
    assert jetzt <= vorher and "Hash Join" not in plan and "Nested Loop" in plan, (vorher, jetzt, plan[:1500])


def test_gewoehnliche_werte_stehen_nicht_im_neuen_index(neu) -> None:
    """Der Index für Markierungen kostet beim Schreiben nichts, solange es keine gibt."""
    seiten = _psql("SELECT max(pg_relation_size(i.indexrelid)) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname LIKE '%messung_marken' AND pg_get_expr(i.indpred, i.indrelid) IS NOT NULL")
    assert int(seiten) <= 5 * 8192, seiten


# ------------------------------------------------------------------ Lücken: vor und nach dem nächtlichen Festhalten

def _luecken(von: str, bis: str = "now()") -> str:
    """Beginn und Ende in Minuten vor dem Aufbau der Daten, gerundet."""
    return _psql(f"""SELECT coalesce(string_agg(round(extract(epoch FROM t - beginn) / 60)::text || '-' || coalesce(round(extract(epoch FROM t - ende) / 60)::text, 'offen'), ' ' ORDER BY beginn), '')
                     FROM beginn_aufbau, _luecken(entitaet_nummer('sensor.text'), 'sensor.text', {von}, {bis}) WHERE status = 'keine_daten'""")


def test_luecke_nach_dem_festhalten_erscheint_trotzdem(neu) -> None:
    assert _psql("SELECT count(*) FROM einstellung WHERE name = 'luecken_bis'") == "1"
    grund = _luecken("now() - INTERVAL '10 days'")
    assert grund.split()[:1] == ["11520-9960"] and "180-130" in grund.split(), grund
    skript = """BEGIN; {vorher} SELECT coalesce(string_agg(round(extract(epoch FROM now() - beginn) / 60)::text || '-' || coalesce(round(extract(epoch FROM now() - ende) / 60)::text, 'offen'), ' ' ORDER BY beginn), '')
                FROM _luecken{f}(entitaet_nummer('sensor.text'), 'sensor.text', now() - INTERVAL '10 days', now()) WHERE status = 'keine_daten'; ROLLBACK;"""
    zeichen = "INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) VALUES (gen_random_uuid(), now(), {}, {}, 0, 0, 0, 0, 'ha');"
    for was in (
        # HA ist seit 40 Minuten aus: offene Lücke, obwohl der Job gerade erst lief
        "DELETE FROM lieferung WHERE zeilen_soll = 0 AND bis > now() - INTERVAL '40 minutes'; SELECT NULL FROM _luecken_festschreiben();",
        # ... und kam vor fünf Minuten zurück
        "DELETE FROM lieferung WHERE zeilen_soll = 0 AND bis > now() - INTERVAL '40 minutes'; SELECT NULL FROM _luecken_festschreiben(); " + zeichen.format("now() - INTERVAL '5 minutes'", "now()"),
        # die Uhr von HA ging zurück: Lebenszeichen überlappen sich (die Fassung von vorher zeigt die Lücke daneben dann zweimal)
        "SELECT NULL FROM _luecken_festschreiben(); " + zeichen.format("now() - INTERVAL '3 days'", "now() - INTERVAL '2 days'") + zeichen.format("now() - INTERVAL '2 hours'", "now() - INTERVAL '1 minute'"),
        # der Job lief noch nie mit der neuen Fassung
        "DELETE FROM einstellung WHERE name = 'luecken_bis';",
        # HA war beim letzten Lauf schon drei Tage aus
        "DELETE FROM lieferung WHERE zeilen_soll = 0 AND bis > now() - INTERVAL '3 days'; SELECT NULL FROM _luecken_festschreiben();"):
        alt_, neu_ = (_psql(skript.format(vorher=was, f=f)) for f in ("_018", ""))
        einmal: dict[str, str] = {}
        for x in alt_.split():
            einmal.setdefault(x.split("-")[1], x)       # nach Beginn sortiert: zuerst steht die ganze Lücke, dann ein Teil davon
        assert neu_.split() == list(einmal.values()) != [], (was[:120], alt_, neu_)


_ZEICHEN = "INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) VALUES (gen_random_uuid(), now(), {}, {}, 0, 0, 0, 0, 'ha');"
# HA war von vor 40 bis vor 10 Minuten aus
_HA_AUS = ("DELETE FROM lieferung WHERE zeilen_soll = 0 AND bis > now() - INTERVAL '40 minutes';"
           + _ZEICHEN.format("now() - INTERVAL '1 hour'", "now() - INTERVAL '40 minutes'") + _ZEICHEN.format("now() - INTERVAL '10 minutes'", "now()"))


@pytest.mark.parametrize(("fall", "vorher", "danach"), [
    ("kam nach dem nächtlichen Lauf an", "", _ZEICHEN.format("now() - INTERVAL '45 minutes'", "now() - INTERVAL '5 minutes'")),
    ("nur zum Teil gedeckt", "20-10", _ZEICHEN.format("now() - INTERVAL '45 minutes'", "now() - INTERVAL '20 minutes'")),
    ("ein Stück mittendrin", "20-10 40-30", _ZEICHEN.format("now() - INTERVAL '30 minutes'", "now() - INTERVAL '20 minutes'")),
    ("nur bis an den Rand", "40-10", _ZEICHEN.format("now() - INTERVAL '50 minutes'", "now() - INTERVAL '40 minutes'")),
])
def test_festgehaltene_luecke_war_keine(neu, fall: str, vorher: str, danach: str) -> None:
    """Der nächtliche Job hielt eine Lücke fest, danach kommt doch noch ein Lebenszeichen aus dieser Zeit. Der nächste Lauf berichtigt sie;
    vorher blieb sie für immer stehen, obwohl alle Werte da sind."""
    lesen = """SELECT coalesce(string_agg(round(extract(epoch FROM now() - beginn) / 60)::text || '-' || round(extract(epoch FROM now() - ende) / 60)::text, ' ' ORDER BY beginn DESC), '')
               FROM luecke WHERE ende > now() - INTERVAL '1 hour'"""
    aus = _psql(f"BEGIN; {_HA_AUS} SELECT NULL FROM _luecken_festschreiben(); SELECT 'nachts ' || ({lesen}); {danach} SELECT NULL FROM _luecken_festschreiben(); SELECT 'naechste ' || ({lesen}); ROLLBACK;")
    zeilen = [z for z in aus.splitlines() if z.strip()]
    assert zeilen[0] == "nachts 40-10", (fall, aus)
    assert sorted(zeilen[1].split()[1:]) == vorher.split(), (fall, aus)


@pytest.mark.parametrize(("fall", "zeichen"), [
    ("Uhr von HA ging zwei Tage vor", _ZEICHEN.format("now() + INTERVAL '2 days'", "now() + INTERVAL '2 days 1 minute'")),
    ("Uhr von HA ging eine Stunde vor", _ZEICHEN.format("now() + INTERVAL '1 hour'", "now() + INTERVAL '61 minutes'")),
    ("Uhr von HA stand auf 2020", _ZEICHEN.format("'2020-01-01 00:00+00'", "'2020-01-01 00:01+00'")),
])
def test_falsche_uhr_von_ha_macht_keine_luecke(neu, fall: str, zeichen: str) -> None:
    """Ein paar Minuten lief HA mit falscher Uhr. Der nächtliche Job hielt daraufhin die Zeit bis zu diesem Lebenszeichen (oder ab ihm) als
    Lücke fest: zwei Tage oder sechs Jahre „keine Daten“, für immer."""
    aus = _psql(f"""BEGIN; CREATE TEMP TABLE vorher ON COMMIT DROP AS SELECT * FROM luecke; {zeichen} SELECT NULL FROM _luecken_festschreiben();
                    SELECT 'neu ' || count(*) FROM luecke WHERE beginn NOT IN (SELECT beginn FROM vorher);
                    SELECT 'bis ' || (wert::timestamptz <= now()) || ' ' || (wert::timestamptz > now() - INTERVAL '10 minutes') FROM einstellung WHERE name = 'luecken_bis';
                    {_HA_AUS} SELECT 'echte ' || count(*) FROM _luecken(entitaet_nummer('sensor.text'), 'sensor.text', now() - INTERVAL '1 hour', now()) WHERE status = 'keine_daten';
                    ROLLBACK;""")
    zeilen = [z for z in aus.splitlines() if z.strip()]
    assert zeilen[:2] == ["neu 0", "bis true true"], (fall, aus)


# ------------------------------------------------------------------ das Skript selbst

def test_rechte_und_haertung(neu) -> None:
    assert _psql("SELECT count(*) FROM pg_proc p WHERE p.pronamespace = current_schema()::regnamespace AND p.proname IN ('_luecken', '_luecken_festschreiben') "
                 "AND has_function_privilege('public', p.oid, 'EXECUTE')") == "0"
    assert _psql("SELECT prosecdef || ' ' || (SELECT string_agg(c, ' ' ORDER BY c) FROM unnest(proconfig) c) FROM pg_proc WHERE pronamespace = current_schema()::regnamespace AND proname = '_luecken'") == \
        f"true plan_cache_mode=force_generic_plan search_path={S}, public, pg_temp"
    assert _psql("SELECT array_to_string(proconfig, ' ') FROM pg_proc WHERE pronamespace = current_schema()::regnamespace AND proname = 'werte'").count("=") >= 3
    # der Lese-Benutzer sieht dasselbe wie vorher, die innere Funktion bleibt ihm verschlossen
    for sql, geht in (("SELECT count(*) FROM ltss_kompat WHERE entity_id = 'sensor.text'", True), ("SELECT count(*) FROM werte('sensor.text', now() - INTERVAL '1 day', now())", True),
                      ("SELECT * FROM _luecken(1, 'x', now(), now())", False)):
        aus = _psql(sql, rolle=f"{S}_reader", pruefen=False)
        assert ("permission denied" not in aus) is geht, (sql, aus)


def test_zweimal_einspielen_und_997(neu) -> None:
    vorher = _psql("SELECT count(*) FROM luecke")
    aus = _psql(datei="862_lesen_schnell.sql", pruefen=False)
    assert "ERROR" not in aus and _psql("SELECT count(*) FROM luecke") == vorher
    liste = _psql(datei="997_abgleich_skripte.sql")
    for f, skript in (("_luecken", "862_lesen_schnell"), ("_luecken_festschreiben", "862_lesen_schnell"), ("werte", "862_lesen_schnell"), ("lzs_zeitmittel", "861_uhr_absichern")):
        assert re.search(rf"^{f}\|{skript}\.sql\|gleich", liste, re.M), (f, liste)
    assert "abweichend" not in liste and "fehlt" not in liste.replace("nur_server", ""), liste


def test_weicht_etwas_ab_bleibt_alles_wie_es_war(neu) -> None:
    """Gegenprobe: Liefert die Fassung auf dem Server etwas anderes (von Hand geändert), bricht das Skript ab und ändert nichts."""
    md5 = "SELECT string_agg(md5(prosrc), ' ' ORDER BY proname) FROM pg_proc WHERE pronamespace = current_schema()::regnamespace AND proname IN ('_luecken', '_luecken_festschreiben', 'werte')"
    sicht = "SELECT md5(pg_get_viewdef('ltss_kompat'::regclass))"
    try:
        _psql("""CREATE OR REPLACE FUNCTION _luecken(p_id int, p_entity text, p_von timestamptz, p_bis timestamptz) RETURNS TABLE (beginn timestamptz, ende timestamptz, status text)
                 LANGUAGE sql STABLE SECURITY DEFINER SET search_path FROM CURRENT AS $$ SELECT l.beginn, l.ende + INTERVAL '1 second', l.status FROM _luecken_018(p_id, p_entity, p_von, p_bis) l $$;""")
        stand = _psql(md5) + _psql(sicht)
        aus = _psql(datei="862_lesen_schnell.sql", pruefen=False)
        assert "weicht ab – nichts geändert" in aus and _psql(md5) + _psql(sicht) == stand, aus
        _psql(datei="018_markierungen.sql")
        _psql("CREATE OR REPLACE VIEW ltss_kompat AS SELECT x.time, x.entity_id, x.state || '0' AS state, x.attributes FROM ltss_kompat_018 x")
        stand = _psql(md5) + _psql(sicht)
        aus = _psql(datei="862_lesen_schnell.sql", pruefen=False)
        assert "ltss_kompat weicht ab – nichts geändert" in aus and _psql(md5) + _psql(sicht) == stand, aus
    finally:
        _psql("CREATE OR REPLACE VIEW ltss_kompat AS SELECT x.time, x.entity_id, x.state, x.attributes FROM ltss_kompat_018 x")
        _psql(datei="018_markierungen.sql")
        assert "ERROR" not in _psql(datei="862_lesen_schnell.sql", pruefen=False)


_WERTE_ZURUECK = r"""DO $q$ BEGIN
    EXECUTE replace(regexp_replace(replace(pg_get_functiondef('werte_018(text, timestamptz, timestamptz, text, int)'::regprocedure), '_luecken_018(', '_luecken('), '\mwerte_018\(', 'werte('), {a}, {b});
END $q$;"""


def test_von_hand_geaenderte_werte_funktion_bleibt(neu) -> None:
    """862 ändert in werte() nur einzelne Stellen. Steht dort etwas anderes als in 018, bricht es ab, statt zu raten."""
    stand = ("SELECT md5(string_agg(p.proname || p.prosrc || array_to_string(p.proconfig, ' '), '' ORDER BY p.oid)) || md5(pg_get_viewdef('ltss_kompat'::regclass)) "
             "FROM pg_proc p WHERE p.pronamespace = current_schema()::regnamespace")
    fertig = _psql("SELECT md5(prosrc) FROM pg_proc WHERE proname = 'werte' AND pronamespace = current_schema()::regnamespace")
    _psql(_WERTE_ZURUECK.format(a="'s.zeit + INTERVAL ''1 hour'' <= v_start'", b="'s.zeit + INTERVAL ''2 hours'' <= v_start'"))
    vorher = _psql(stand)
    aus = _psql(datei="862_lesen_schnell.sql", pruefen=False)
    assert "werte() ist nicht die aus 018 (Stelle 4 passt nicht) – nichts geändert" in aus and _psql(stand) == vorher
    # ... und mit der aus 018 geht es wieder
    _psql(_WERTE_ZURUECK.format(a="''", b="''"))
    aus = _psql(datei="862_lesen_schnell.sql", pruefen=False)
    assert "ERROR" not in aus and "werte():" in aus
    assert _psql("SELECT md5(prosrc) FROM pg_proc WHERE proname = 'werte' AND pronamespace = current_schema()::regnamespace") == fertig
