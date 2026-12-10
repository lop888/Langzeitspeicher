"""010_roh_behalten.sql als Ganzes über psql, auf einfachem PostgreSQL.

Nachgebaut ist nur, was TimescaleDB liefert oder 001–009 anlegen: drop_chunks löscht
hier wirklich (DELETE), Stufen-Wasserstand und Verdichtungsprüfung sind steuerbar.
Geprüft: Kopieren vor dem Löschen (auch dass ein Fehler das Löschen verhindert),
keine Doppelungen über mehrere Läufe, Grenze mit Protokoll, Attribut-Aufräumen nur
ohne Verweis und nach 30 Tagen, werte() mit behaltenen Zeilen.
"""

from __future__ import annotations

from datetime import timedelta
import subprocess

import asyncpg
import pytest

from test_db_pg import HOST, PORT, SQL, _psql
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

SCHEMA = "lzs_rb010"


def _anlegen() -> None:
    _psql(f"""
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        CREATE SCHEMA {SCHEMA};
        SET search_path TO {SCHEMA}, public;
        CREATE TABLE schema_version (version int PRIMARY KEY, skript text);
        INSERT INTO schema_version VALUES (9, '009_zeitmittel.sql');
        CREATE TABLE entitaet (id int PRIMARY KEY, entity_id text UNIQUE, einheit text,
                               art text NOT NULL DEFAULT 'mittel');
        CREATE TABLE entitaet_alias (alias text PRIMARY KEY, entitaet_id int);
        CREATE TABLE attribut_satz (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                                    hash bytea NOT NULL UNIQUE, attribute jsonb NOT NULL,
                                    angelegt timestamptz NOT NULL DEFAULT now());
        CREATE TABLE messung (zeit timestamptz NOT NULL, entitaet_id int NOT NULL,
                              wert_num float8, wert_text text, attribut_id int);
        CREATE TABLE einstellung (name text PRIMARY KEY, wert text NOT NULL);
        INSERT INTO einstellung VALUES ('start_neu', '2000-01-01 00:00+00');
        CREATE FUNCTION start_neu() RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT wert::timestamptz FROM einstellung WHERE name = 'start_neu' $f$;
        CREATE FUNCTION tag_ende(ts timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE
            AS $f$ SELECT ts + INTERVAL '1 day' $f$;
        CREATE FUNCTION entitaet_nummer(p text) RETURNS int LANGUAGE sql STABLE
            AS $f$ SELECT id FROM entitaet WHERE entity_id = p
                   UNION ALL SELECT entitaet_id FROM entitaet_alias WHERE alias = p LIMIT 1 $f$;
        CREATE TABLE stufe_15 (zeit timestamptz, entitaet_id int, summe float8, anzahl bigint,
                               letzter float8, letzter_text text);
        CREATE TABLE stufe_60 (LIKE stufe_15); CREATE TABLE stufe_tag (LIKE stufe_15);
        CREATE TABLE archiv_stunde (LIKE stufe_15); CREATE TABLE archiv_tag (LIKE stufe_15);
        CREATE TABLE zeitmittel_15 (zeit timestamptz, entitaet_id int, integral float8, dauer float8);
        CREATE TABLE zeitmittel_60 (LIKE zeitmittel_15); CREATE TABLE zeitmittel_tag (LIKE zeitmittel_15);
        -- Aufräumen: Wasserstände, Prüfung (Grenze steuerbar), drop_chunks löscht wirklich
        CREATE TABLE geloescht (tabelle text, bis timestamptz);
        CREATE FUNCTION stufe_wasserstand(p text) RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT now() - INTERVAL '20 minutes' $f$;
        CREATE FUNCTION _lzs_pruefen_und_grenze(q text, s text, r interval, b timestamptz)
            RETURNS timestamptz LANGUAGE sql STABLE
            AS $f$ SELECT CASE WHEN q = 'messung'
                          THEN coalesce((SELECT wert::timestamptz FROM einstellung WHERE name = 'test_grenze'), b)
                          ELSE b END $f$;
        CREATE FUNCTION drop_chunks(t regclass, older_than timestamptz) RETURNS SETOF text
            LANGUAGE plpgsql AS $f$
            BEGIN
                INSERT INTO geloescht VALUES (t::text, older_than);
                IF t::text = 'messung' THEN DELETE FROM messung WHERE zeit < older_than; END IF;
                RETURN NEXT t::text;
            END $f$;
        INSERT INTO entitaet (id, entity_id) VALUES (1, 'sensor.gas'), (2, 'sensor.wasser'), (3, 'sensor.p');
        INSERT INTO entitaet_alias VALUES ('sensor.wasser_alt', 2);
        INSERT INTO einstellung SELECT 'zm_' || s, (now() + INTERVAL '1 day')::text
        FROM unnest(ARRAY['15', '60', 'tag']) s;
    """)


def _einspielen() -> subprocess.CompletedProcess:
    return subprocess.run(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q",
         "-v", f"schema={SCHEMA}", "-f", str(SQL / "010_roh_behalten.sql")],
        text=True, capture_output=True, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"},
    )


@pytest.fixture
async def con():
    _anlegen()
    r = _einspielen()
    assert r.returncode == 0, r.stderr
    c = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres",
                              server_settings={"search_path": f"{SCHEMA}, public", "timezone": "UTC"})
    yield c
    await c.close()


async def _messung_fuellen(con, tage: int = 14) -> None:
    """Je Entität alle 3 h ein Wert, über `tage` Tage bis jetzt."""
    jetzt = await con.fetchval("SELECT now()")
    await con.executemany(
        "INSERT INTO messung VALUES ($1, $2, $3, NULL, NULL)",
        [(jetzt - timedelta(hours=h), e, float(h)) for h in range(0, tage * 24, 3) for e in (1, 2, 3)])


async def _grenze(con, tage_zurueck: int):
    g = await con.fetchval("SELECT date_trunc('day', now() - make_interval(days => $1), 'UTC')", tage_zurueck)
    await con.execute("""INSERT INTO einstellung VALUES ('test_grenze', $1)
                         ON CONFLICT (name) DO UPDATE SET wert = EXCLUDED.wert""", g.isoformat())
    return g


async def test_einspielen_zweimal_und_bestand(con) -> None:
    await con.execute("INSERT INTO attribut_satz (hash, attribute) VALUES ('\\x01', '{}')")
    r = _einspielen()
    assert r.returncode == 0, r.stderr
    assert await con.fetchval("SELECT max(version) FROM schema_version") == 10
    assert await con.fetchval("SELECT count(*) FROM entitaet WHERE roh_behalten") == 0
    alter = await con.fetchval("SELECT now() - zuletzt FROM attribut_satz")
    assert alter < timedelta(minutes=1)


async def test_markieren_mit_alias_und_protokoll(con) -> None:
    assert await con.fetchval("SELECT setze_roh_behalten(ARRAY['sensor.gas', 'sensor.wasser_alt'], true)") == 2
    assert await con.fetchval("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)") == 0   # schon gesetzt
    assert await con.fetchval("SELECT entitaeten FROM roh_behalten_stand") == 2
    p = await con.fetchrow("SELECT aktion, zeilen, bemerkung FROM roh_behalten_protokoll")
    assert (p["aktion"], p["zeilen"], p["bemerkung"]) == ("markiert", 2, "sensor.gas, sensor.wasser")


async def test_aufraeumen_kopiert_vor_dem_loeschen_ohne_doppelung(con) -> None:
    await _messung_fuellen(con)
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)")
    vorher = {e: await con.fetch("SELECT zeit, wert_num FROM messung WHERE entitaet_id = $1 ORDER BY zeit", e)
              for e in (1, 3)}
    g1 = await _grenze(con, 12)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    assert await con.fetchval("SELECT count(*) FROM messung WHERE zeit < $1", g1) == 0
    alt_gas = [tuple(r) for r in vorher[1] if r["zeit"] < g1]
    assert [tuple(r) for r in await con.fetch(
        "SELECT zeit, wert_num FROM roh_behalten WHERE entitaet_id = 1 ORDER BY zeit")] == alt_gas
    assert await con.fetchval("SELECT count(*) FROM roh_behalten WHERE entitaet_id <> 1") == 0
    # zweiter Lauf, Grenze zwei Tage später: nur das neue Stück, nichts doppelt
    g2 = await _grenze(con, 10)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    alt_gas = [tuple(r) for r in vorher[1] if r["zeit"] < g2]
    assert [tuple(r) for r in await con.fetch(
        "SELECT zeit, wert_num FROM roh_behalten WHERE entitaet_id = 1 ORDER BY zeit")] == alt_gas
    # gleicher Lauf noch einmal: nichts Neues
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    assert await con.fetchval("SELECT count(*) FROM roh_behalten") == len(alt_gas)
    assert await con.fetchval("SELECT gesichert_bis FROM roh_behalten_stand") == g2
    # die nicht markierte Entität ist vor der Grenze wirklich weg
    assert await con.fetchval("SELECT count(*) FROM messung WHERE entitaet_id = 3 AND zeit < $1", g2) == 0
    assert await con.fetchval(
        "SELECT count(*) FROM roh_behalten_protokoll WHERE aktion = 'gesichert'") == 2


async def test_fehler_beim_kopieren_verhindert_loeschen(con) -> None:
    await _messung_fuellen(con)
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)")
    await con.execute("ALTER TABLE roh_behalten ADD CONSTRAINT test_zu_gross CHECK (wert_num < 200)")
    n = await con.fetchval("SELECT count(*) FROM messung")
    await _grenze(con, 10)
    with pytest.raises(asyncpg.CheckViolationError):
        await con.execute("CALL lzs_aufraeumen(0, NULL)")
    assert await con.fetchval("SELECT count(*) FROM messung") == n            # nichts gelöscht
    assert await con.fetchval("SELECT count(*) FROM roh_behalten") == 0
    assert await con.fetchval("SELECT count(*) FROM einstellung WHERE name = 'roh_behalten_bis'") == 0
    assert await con.fetchval("SELECT count(*) FROM einstellung WHERE name = 'roh_geloescht_bis'") == 0


async def test_werte_roh_mit_behaltenen_zeilen(con) -> None:
    await _messung_fuellen(con)
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)")
    soll = [tuple(r) for r in await con.fetch(
        "SELECT zeit, wert_num FROM messung WHERE entitaet_id = 1 ORDER BY zeit")]
    await _grenze(con, 10)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    jetzt = await con.fetchval("SELECT now()")
    ist = [(r["zeit"], r["wert"]) for r in await con.fetch(
        "SELECT * FROM werte('sensor.gas', $1, $2, 'roh')", jetzt - timedelta(days=20), jetzt + timedelta(hours=1))]
    assert ist == soll                                   # lückenlos, keine Doppelung
    # automatische Stufe: 1 Tag vor 12 Tagen -> roh, weil behalten
    von = jetzt - timedelta(days=12, hours=6)
    auto = await con.fetch("SELECT * FROM werte('sensor.gas', $1, $2)", von, von + timedelta(days=1))
    assert [(r["zeit"], r["wert"]) for r in auto] == [z for z in soll if von <= z[0] < von + timedelta(days=1)]
    # nicht markiert: dort liefert roh vor der Grenze nichts mehr
    assert await con.fetchval("SELECT count(*) FROM werte('sensor.p', $1, $2, 'roh')",
                              von, von + timedelta(days=1)) == 0


async def test_grenze_kuerzt_aelteste_tage_mit_protokoll(con) -> None:
    await _messung_fuellen(con)
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas', 'sensor.wasser'], true)")
    await _grenze(con, 10)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")          # Limit 500 MB: nichts gekürzt
    n = await con.fetchval("SELECT count(*) FROM roh_behalten")
    assert n > 40 and await con.fetchval("SELECT count(*) FROM roh_behalten_protokoll WHERE aktion = 'gekuerzt'") == 0
    zeiten = [r["zeit"] for r in await con.fetch("SELECT zeit FROM roh_behalten ORDER BY zeit")]
    # 0,004 MB -> 41 Zeilen max (100 Byte je Zeile), Ziel 90 % = 36
    await con.execute("UPDATE einstellung SET wert = '0.004' WHERE name = 'roh_behalten_limit_mb'")
    weg = await con.fetchval("SELECT _roh_behalten_begrenzen()")
    stand = await con.fetchrow("SELECT * FROM roh_behalten_stand")
    p = await con.fetchrow("SELECT * FROM roh_behalten_protokoll WHERE aktion = 'gekuerzt'")
    assert stand["max_zeilen"] == 41
    assert 0 < stand["zeilen"] <= 41 and weg == n - stand["zeilen"] == p["zeilen"]
    g = p["bis"]
    assert g == g.replace(hour=0, minute=0, second=0, microsecond=0)              # ganze Tage
    assert await con.fetchval("SELECT count(*) FROM roh_behalten WHERE zeit < $1", g) == 0
    assert all(z >= g for z in zeiten[n - stand["zeilen"]:])                      # genau die ältesten weg
    # genau die Regel: ab dem Tag der ersten Zeile, die bleiben soll (Ziel 90 %), dann
    # Tag für Tag weiter, solange über dem Limit – unabhängig nachgerechnet
    soll = zeiten[n - 41 * 9 // 10].replace(hour=0, minute=0, second=0, microsecond=0)
    while sum(1 for z in zeiten if z >= soll) > 41:
        soll += timedelta(days=1)
    assert g == soll
    assert p["von"] == zeiten[0]


async def test_warnung_ab_80_prozent(con) -> None:
    await con.execute("UPDATE einstellung SET wert = '0.001' WHERE name = 'roh_behalten_limit_mb'")  # 10 Zeilen
    await con.executemany("INSERT INTO roh_behalten VALUES (now() - make_interval(hours => $1), 1, 1, NULL, NULL)",
                          [(i,) for i in range(7)])
    assert not await con.fetchval("SELECT warnung FROM roh_behalten_stand")
    await con.execute("INSERT INTO roh_behalten VALUES (now(), 1, 1, NULL, NULL)")
    assert await con.fetchval("SELECT warnung FROM roh_behalten_stand")
    assert await con.fetchval("SELECT belegt_prozent FROM roh_behalten_stand") == 80


async def test_fehler_beim_begrenzen_haelt_loeschen_nicht_auf(con) -> None:
    await _messung_fuellen(con)
    await con.execute("UPDATE einstellung SET wert = 'kaputt' WHERE name = 'roh_behalten_limit_mb'")
    g = await _grenze(con, 10)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    assert await con.fetchval("SELECT count(*) FROM messung WHERE zeit < $1", g) == 0
    assert await con.fetchval("SELECT count(*) FROM roh_behalten_protokoll WHERE aktion = 'fehler'") == 1


async def test_attribute_nur_ohne_verweis_und_nach_30_tagen(con) -> None:
    ids = {}
    for name in ("alt_frei", "alt_messung", "alt_behalten", "neu_frei"):
        ids[name] = await con.fetchval(
            "INSERT INTO attribut_satz (hash, attribute) VALUES ($1, '{}') RETURNING id", name.encode())
    await con.execute("UPDATE attribut_satz SET zuletzt = now() - INTERVAL '31 days' WHERE hash <> 'neu_frei'")
    await con.execute("INSERT INTO messung VALUES (now(), 3, 1, NULL, $1)", ids["alt_messung"])
    await con.execute("INSERT INTO roh_behalten VALUES (now() - INTERVAL '40 days', 1, 1, NULL, $1)",
                      ids["alt_behalten"])
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    rest = {r["hash"].decode() for r in await con.fetch("SELECT hash FROM attribut_satz")}
    assert rest == {"alt_messung", "alt_behalten", "neu_frei"}
    assert await con.fetchval("SELECT zeilen FROM roh_behalten_protokoll WHERE aktion = 'attribute'") == 1


async def test_nachschlagen_haelt_frisch_hoechstens_einmal_am_tag(con) -> None:
    i = await con.fetchval("SELECT register_attribut('\\x0a', '{\"a\": 1}')")
    await con.execute("UPDATE attribut_satz SET zuletzt = now() - INTERVAL '40 days' WHERE id = $1", i)
    assert await con.fetchval("SELECT register_attribut('\\x0a', '{\"a\": 1}')") == i
    assert await con.fetchval("SELECT now() - zuletzt FROM attribut_satz WHERE id = $1", i) < timedelta(minutes=1)
    await con.execute("UPDATE attribut_satz SET zuletzt = now() - INTERVAL '12 hours' WHERE id = $1", i)
    await con.fetchval("SELECT register_attribut('\\x0a', '{\"a\": 1}')")
    alter = await con.fetchval("SELECT now() - zuletzt FROM attribut_satz WHERE id = $1", i)
    assert timedelta(hours=11) < alter < timedelta(hours=13)            # nicht neu geschrieben
    # nach dem Aufräumen eines Satzes vergibt das Nachschlagen eine neue Nummer
    await con.execute("UPDATE attribut_satz SET zuletzt = now() - INTERVAL '31 days' WHERE id = $1", i)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    neu = await con.fetchval("SELECT register_attribut('\\x0a', '{\"a\": 1}')")
    assert neu is not None and neu != i


async def test_werte_ohne_doppelung_wenn_block_nicht_geloescht(con) -> None:
    """Kopiert, aber der Zeitblock blieb liegen: werte() darf die Zeile nicht doppelt liefern."""
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)")
    jetzt = await con.fetchval("SELECT now()")
    t_alt = jetzt - timedelta(days=12)
    t_neu = jetzt - timedelta(days=2)
    await con.executemany("INSERT INTO messung VALUES ($1, 1, $2, NULL, NULL)", [(t_alt, 5.0), (t_neu, 6.0)])
    await con.execute("SELECT _roh_behalten_sichern($1)", jetzt - timedelta(days=10))   # ohne drop_chunks
    ist = [(r["zeit"], r["wert"]) for r in await con.fetch(
        "SELECT * FROM werte('sensor.gas', $1, $2, 'roh')", jetzt - timedelta(days=20), jetzt)]
    assert ist == [(t_alt, 5.0), (t_neu, 6.0)]
    # nicht markierte Entität mit liegengebliebener Zeile: bleibt sichtbar
    await con.execute("INSERT INTO messung VALUES ($1, 3, 7.0, NULL, NULL)", t_alt)
    assert await con.fetchval("SELECT count(*) FROM werte('sensor.p', $1, $2, 'roh')",
                              jetzt - timedelta(days=20), jetzt) == 1


async def test_sichern_zweimal_ohne_loeschen_keine_doppelung(con) -> None:
    """Bleibt ein Block nach dem Kopieren liegen, darf der nächste Lauf ihn nicht erneut kopieren."""
    await _messung_fuellen(con)
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)")
    jetzt = await con.fetchval("SELECT now()")
    n1 = await con.fetchval("SELECT _roh_behalten_sichern($1)", jetzt - timedelta(days=11))
    n2 = await con.fetchval("SELECT _roh_behalten_sichern($1)", jetzt - timedelta(days=10))
    assert n1 > 0 and n2 > 0
    soll = await con.fetchval("SELECT count(*) FROM messung WHERE entitaet_id = 1 AND zeit < $1",
                              jetzt - timedelta(days=10))
    assert await con.fetchval("SELECT count(*) FROM roh_behalten") == soll == n1 + n2
    assert await con.fetchval("SELECT _roh_behalten_sichern($1)", jetzt - timedelta(days=10)) == 0


async def test_kuerzen_behaelt_den_tag_wenn_er_noch_passt(con) -> None:
    """5 Tage zu je 10 Zeilen, Limit 41 (Ziel 36): Die 36. jüngste Zeile liegt am zweiten
    Tag; ab dessen Beginn sind es 40 Zeilen <= 41 – der Tag bleibt, nur Tag 1 fällt weg."""
    heute = await con.fetchval("SELECT date_trunc('day', now(), 'UTC')")
    tage = [heute - timedelta(days=d) for d in (6, 5, 4, 3, 2)]
    await con.executemany("INSERT INTO roh_behalten VALUES ($1, 1, 1, NULL, NULL)",
                          [(t + timedelta(hours=1 + i),) for t in tage for i in range(10)])
    await con.execute("UPDATE einstellung SET wert = '0.004' WHERE name = 'roh_behalten_limit_mb'")
    assert await con.fetchval("SELECT _roh_behalten_begrenzen()") == 10
    assert await con.fetchval("SELECT count(*) FROM roh_behalten") == 40
    assert await con.fetchval("SELECT min(zeit) FROM roh_behalten") == tage[1] + timedelta(hours=1)


def _995() -> str:
    r = subprocess.run(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-A", "-F", "|",
         "-v", f"schema={SCHEMA}", "-f", str(SQL / "995_pruefung_roh_behalten.sql")],
        text=True, capture_output=True, env={"PGTZ": "UTC", "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    return r.stdout


async def test_995_findet_nichts_und_dann_die_fehlende_zeile(con) -> None:
    await con.execute("""CREATE FUNCTION time_bucket(i interval, ts timestamptz) RETURNS timestamptz
                         LANGUAGE sql IMMUTABLE AS $f$ SELECT date_bin(i, ts, '2000-01-03 00:00+00') $f$""")
    await _messung_fuellen(con)
    await con.execute("""INSERT INTO stufe_15 (zeit, entitaet_id, anzahl)
                         SELECT time_bucket('15 minutes', zeit), entitaet_id, count(wert_num)
                         FROM messung GROUP BY 1, 2""")
    await con.execute("SELECT setze_roh_behalten(ARRAY['sensor.gas'], true)")
    await _grenze(con, 10)
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    zeile = next(z for z in _995().splitlines() if z.startswith("sensor.gas|"))
    _e, raster, gleich, fehlt, zu_viel = zeile.split("|")
    assert int(raster) > 0 and raster == gleich and fehlt == zu_viel == "0"
    await con.execute("DELETE FROM roh_behalten WHERE ctid = (SELECT ctid FROM roh_behalten ORDER BY zeit DESC LIMIT 1)")
    zeile = next(z for z in _995().splitlines() if z.startswith("sensor.gas|"))
    assert zeile.split("|")[3:] == ["1", "0"]


# --------------------------------------- mit der ECHTEN Verdichtungsprüfung aus 008

def _echte_pruefung() -> None:
    import re
    text = (SQL / "008_text_und_grenzen.sql").read_text()
    f = re.search(r"CREATE OR REPLACE FUNCTION _lzs_pruefen_und_grenze\(.*?\n\$\$;", text, re.S).group(0)
    _psql(f"""SET search_path TO {SCHEMA}, public;
              CREATE OR REPLACE FUNCTION time_bucket(i interval, ts timestamptz) RETURNS timestamptz
                  LANGUAGE sql IMMUTABLE AS $f$ SELECT date_bin(i, ts, '2000-01-03 00:00+00') $f$;
              DROP FUNCTION _lzs_pruefen_und_grenze(text, text, interval, timestamptz);
              {f}""")


async def _stufe_15_aus_messung(con) -> None:
    await con.execute("""INSERT INTO stufe_15 (zeit, entitaet_id, anzahl, letzter_text)
                         SELECT time_bucket('15 minutes', zeit), entitaet_id, count(wert_num), NULL
                         FROM messung GROUP BY 1, 2""")


async def test_junge_daten_werden_nicht_geloescht(con) -> None:
    """Fehler 009 (29.11.2026): Ist noch kein Tag älter als 10 Tage, liefert die Prüfung
    NULL; least(NULL, Zeitmittel − 1 Tag) ergab das Zeitmittel – gelöscht wurde bis
    vorgestern. Jetzt: nichts."""
    _echte_pruefung()
    await _messung_fuellen(con, tage=5)
    await _stufe_15_aus_messung(con)
    n = await con.fetchval("SELECT count(*) FROM messung")
    await con.execute("""UPDATE einstellung SET wert = (now() - INTERVAL '1 hour')::text
                         WHERE name IN ('zm_15', 'zm_60', 'zm_tag')""")      # Zeitmittel aktuell
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    assert await con.fetchval("SELECT count(*) FROM messung") == n
    assert await con.fetchval("SELECT count(*) FROM geloescht WHERE tabelle = 'messung'") == 0
    assert await con.fetchval("SELECT count(*) FROM einstellung WHERE name = 'roh_geloescht_bis'") == 0


async def test_alte_daten_bis_zur_10_tage_grenze(con) -> None:
    _echte_pruefung()
    await _messung_fuellen(con, tage=14)
    await _stufe_15_aus_messung(con)
    await con.execute("""UPDATE einstellung SET wert = (now() - INTERVAL '1 hour')::text
                         WHERE name IN ('zm_15', 'zm_60', 'zm_tag')""")
    await con.execute("CALL lzs_aufraeumen(0, NULL)")
    grenze = await con.fetchval("SELECT date_trunc('day', now() - INTERVAL '10 days', 'UTC')")
    assert await con.fetchval("SELECT bis FROM geloescht WHERE tabelle = 'messung'") == grenze
    assert await con.fetchval("SELECT min(zeit) FROM messung") >= grenze
    assert await con.fetchval("SELECT count(*) FROM messung WHERE zeit >= $1", grenze) > 0
