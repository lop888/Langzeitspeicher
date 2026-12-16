#!/usr/bin/env python3
"""Regressionstests für sql/015 auf PostgreSQL 16 ohne TimescaleDB (Stub aus tools/sim014).

Aufruf: python3 tools/sim015/sim.py   (PostgreSQL auf 127.0.0.1:55432, Benutzer postgres ohne Passwort)
alt = Stub + 014, neu = Stub + 014 + 015 (beide je zweimal eingespielt: wiederholbar).
Szenarien 1–12 wie sim014 (müssen unverändert bleiben), 13–16 neu für 015.
"""
import random, subprocess, sys, time
from pathlib import Path

W = Path(__file__).resolve().parent.parent.parent
S014, S015 = str(W / "sql/014_werte_luecken.sql"), str(W / "sql/015_luecken_schnell.sql")
STUB = (W / "tools/sim014/stub.sql").read_text()
PSQL = ["psql", "-h", "127.0.0.1", "-p", "55432", "-U", "postgres", "-X", "-q", "-tA",
        "-v", "ON_ERROR_STOP=1", "-F", "|"]


def sql(text, schema="lzs_test"):
    r = subprocess.run(PSQL + ["-c", f"SET search_path TO {schema}, public; SET timezone TO 'UTC';", "-c", text],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr)
    return [z for z in r.stdout.strip().splitlines() if z]


def einrichten(neu, schema="lzs_test"):
    r = subprocess.run(PSQL, input=STUB.replace("lzs_test", schema), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    dateien = [S014, S014] + ([S015, S015] if neu else [])
    for d in dateien:
        r = subprocess.run(PSQL + ["-v", f"schema={schema}", "-f", d], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


B = "date_trunc('hour', now()) - INTERVAL '12 hours'"


def ent(name, schema="lzs_test"):
    return sql(f"INSERT INTO entitaet (entity_id) VALUES ('{name}') RETURNING id", schema)[0]


def wert(eid, minuten, w="NULL"):
    sql(f"INSERT INTO messung VALUES ({B} + INTERVAL '{minuten} minutes', {eid}, {w}, NULL, NULL)")


def lieferung(von_min, bis_min, zeilen=1, schema="lzs_test"):
    sql(f"INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) VALUES "
        f"(gen_random_uuid(), {B} + INTERVAL '{von_min} minutes', {B} + INTERVAL '{bis_min} minutes', "
        f"{zeilen}, 0, {zeilen}, 0)", schema)


def lebenszeichen(von_min, bis_min, schema="lzs_test"):
    sql(f"INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) "
        f"SELECT gen_random_uuid(), {B} + g * INTERVAL '1 minute', {B} + (g + 1) * INTERVAL '1 minute', 0, 0, 0, 0 "
        f"FROM generate_series({von_min}, {bis_min} - 1) g", schema)


def stati(entity, stufe="60", stunden=4):
    return [z.split("|")[-1] for z in sql(
        f"SELECT * FROM werte('{entity}', {B}, {B} + INTERVAL '{stunden} hours', '{stufe}')")]


def roh(entity, stunden=4):
    return sql(f"SELECT to_char(zeit - ({B}), 'HH24:MI'), coalesce(wert::text, '-'), status "
               f"FROM werte('{entity}', {B}, {B} + INTERVAL '{stunden} hours', 'roh')")


SZEN = []


def szenario(name, erwartet):
    def deko(f):
        SZEN.append((name, f, erwartet))
        return f
    return deko


@szenario("1 Ruhezeit ohne Lebenszeichen", ["wert", "unveraendert", "unveraendert", "unveraendert"])
def s1():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5)
    return stati("sensor.a")


@szenario("2 Ruhezeit mit Lebenszeichen", ["wert", "unveraendert", "unveraendert", "unveraendert"])
def s2():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 240)
    return stati("sensor.a")


@szenario("3 echte Lücke (HA aus 1:05–3:00) mit Lebenszeichen", ["wert", "unveraendert", "keine_daten", "unveraendert"])
def s3():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65); lebenszeichen(180, 240)
    return stati("sensor.a")


@szenario("4 offene Lücke am Ende mit Lebenszeichen", ["wert", "unveraendert", "keine_daten", "keine_daten"])
def s4():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65)
    return stati("sensor.a")


@szenario("5 offene Lücke am Ende ohne Lebenszeichen (Altdaten)", ["wert", "unveraendert", "unveraendert", "unveraendert"])
def s5():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5)
    sql(f"INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll) VALUES "
        f"(gen_random_uuid(), {B} + INTERVAL '60 minutes', {B} + INTERVAL '65 minutes', 3, 0)")
    return stati("sensor.a")


@szenario("6 Ausfall-Markierung bleibt Ausfall", ["wert", "unveraendert", "ausfall", "wert"])
def s6():
    e = ent("sensor.a"); wert(e, 5, 5); wert(e, 130); wert(e, 200, 7)
    lieferung(5, 5); lieferung(130, 130); lieferung(200, 200); lebenszeichen(0, 240)
    return stati("sensor.a")


@szenario("7 Fehler-Entität: Ausfall vor dem Zeitraum begonnen", ["ausfall", "ausfall", "ausfall", "unveraendert"])
def s7():
    e = ent("sensor.a"); f = ent("sensor.a#f1g")
    wert(e, -180, 5); wert(f, -120, 3); wert(f, 150, 0); lebenszeichen(-200, 240)
    return stati("sensor.a")


@szenario("8 Rohdaten: Abriss nur bei belegter Lücke", ["00:05|5|wert", "01:05|-|keine_daten"])
def s8():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65); lebenszeichen(180, 240)
    return roh("sensor.a")


@szenario("9 Rohdaten: Ruhezeit ohne Lebenszeichen – kein Abriss", ["00:05|5|wert"])
def s9():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5)
    return roh("sensor.a")


@szenario("10 lieferung_24h zählt Lebenszeichen nicht", ["2"])
def s10():
    sql("INSERT INTO lieferung (id, zeilen_soll, summe_soll, zeilen_ist) VALUES "
        "(gen_random_uuid(), 3, 0, 3), (gen_random_uuid(), 1, 0, 1)")
    sql("INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) "
        "SELECT gen_random_uuid(), now(), now(), 0, 0, 0, 0 FROM generate_series(1, 100)")
    return sql("SELECT lieferungen FROM lieferung_24h")


@szenario("11 15-min-Stufe, Ruhezeit ohne Lebenszeichen", ["wert"] + ["unveraendert"] * 7)
def s11():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5)
    return stati("sensor.a", "15", 2)


@szenario("12 noch kein Wert bekannt bleibt keine_daten", ["keine_daten", "keine_daten", "wert", "unveraendert"])
def s12():
    e = ent("sensor.a"); wert(e, 125, 5); lieferung(125, 125)
    return stati("sensor.a")


def protokoll_aufraeumen():
    """Wie der Job nach 30 Tagen: alles älter löschen (neu: über lieferung_aufraeumen, mit Festhalten)."""
    sql("UPDATE lieferung SET empfangen = now() - INTERVAL '31 days'")
    if sql("SELECT to_regprocedure('lieferung_aufraeumen(int, jsonb)') IS NOT NULL")[0] == "t":
        sql("CALL lieferung_aufraeumen(0, NULL)")
    else:
        sql("DELETE FROM lieferung WHERE empfangen < now() - INTERVAL '30 days'")


@szenario("13 Lücke bleibt nach dem Aufräumen des Protokolls sichtbar", ["wert", "unveraendert", "keine_daten", "unveraendert"])
def s13():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65); lebenszeichen(180, 240)
    protokoll_aufraeumen()
    return stati("sensor.a")


@szenario("14 Rohdaten: Abriss auch nach dem Aufräumen", ["00:05|5|wert", "01:05|-|keine_daten"])
def s14():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65); lebenszeichen(180, 240)
    protokoll_aufraeumen()
    return roh("sensor.a")


@szenario("15 breite Lieferung (alter Startbestand) überdeckt keine echte Lücke", ["wert", "unveraendert", "keine_daten", "unveraendert"])
def s15():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65); lebenszeichen(180, 240)
    lieferung(-3000, 230, 50)   # von 2 Tage alt bis nach der Lücke
    return stati("sensor.a")


@szenario("16 Lücke im Protokoll und festgehalten: Rohdaten nur ein Abriss", ["00:05|5|wert", "01:05|-|keine_daten"])
def s16():
    e = ent("sensor.a"); wert(e, 5, 5); lieferung(5, 5); lebenszeichen(0, 65); lebenszeichen(180, 240)
    if sql("SELECT to_regprocedure('_luecken_festschreiben()') IS NOT NULL")[0] == "t":
        sql("SELECT _luecken_festschreiben()")
    return roh("sensor.a")


def aequivalenz():
    """keine_daten alt = neu, wenn Lieferungen nur in erfassten Zeiten liegen (Normalbetrieb)."""
    rnd = random.Random(3)
    einrichten(False, "lzs_alt"); einrichten(True, "lzs_neu")
    ids = {s: (ent("sensor.a", s), ent("sensor.a#f1g", s)) for s in ("lzs_alt", "lzs_neu")}
    # Kette über 4 Tage mit zufälligen HA-Auszeiten
    t, abschnitte = -3000, []
    while t < 3000:
        laenge = rnd.randint(30, 600)
        abschnitte.append((t, t + laenge))
        t += laenge + rnd.choice([0, 0, 0, 2, 7, 40, 180])   # 0–2 min: keine Lücke (unter 5 min)
    for s in ("lzs_alt", "lzs_neu"):
        e, f = ids[s]
        for a, b in abschnitte:
            lebenszeichen(a, b, s)
            for _ in range(3):   # Datenlieferungen nur innerhalb erfasster Zeit
                x = rnd.randint(a, b); y = rnd.randint(x, b)
                lieferung(x, y, 5, s)
        sql(f"INSERT INTO messung SELECT {B} + g * INTERVAL '17 minutes', {e}, g, NULL, NULL "
            f"FROM generate_series(-170, 170) g", s)
    fehler = 0
    for _ in range(80):
        a = rnd.randint(-2900, 2900); b = a + rnd.randint(1, 1500)
        q = (f"SELECT beginn, coalesce(ende::text, 'offen') FROM _luecken({ids['lzs_alt'][0]}, 'sensor.a', "
             f"{B} + INTERVAL '{a} minutes', {B} + INTERVAL '{b} minutes') ORDER BY 1, 2")
        alt, neu = sql(q, "lzs_alt"), sql(q, "lzs_neu")
        if alt != neu:
            fehler += 1
            print("   Abweichung", a, b, alt, neu)
    return fehler


def laufzeit():
    """30 Tage wie auf dem db-server: Lieferung alle 5 s, Lebenszeichen jede Minute."""
    ms = {}
    for tag, neu in (("alt", False), ("neu", True)):
        s = f"lzs_{tag}"
        einrichten(neu, s)
        e = ent("sensor.gw", s)
        sql("INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) "
            "SELECT gen_random_uuid(), x, x - INTERVAL '4 seconds', x, 20, 0, 20, 0 "
            "FROM generate_series(now() - INTERVAL '30 days', now(), INTERVAL '5 seconds') x", s)
        sql("INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) "
            "SELECT gen_random_uuid(), x, x - INTERVAL '1 minute', x, 0, 0, 0, 0 "
            "FROM generate_series(now() - INTERVAL '30 days', now(), INTERVAL '1 minute') x", s)
        sql("ANALYZE lieferung", s)
        q = (f"SELECT count(*) FROM _luecken({e}, 'sensor.gw', now() - INTERVAL '30 days', now())")
        sql(q, s)   # Cache warm
        t0 = time.perf_counter()
        for _ in range(3):
            sql(q, s)
        ms[tag] = (time.perf_counter() - t0) / 3 * 1000
    return ms


ok = True
for name, f, erw in SZEN:
    erg = {}
    for tag, neu in (("alt", False), ("neu", True)):
        einrichten(neu)
        erg[tag] = f()
    passt = erg["neu"] == erw
    ok &= passt
    print(f"{'OK ' if passt else 'FEHLER'} {name}\n      alt: {erg['alt']}\n      neu: {erg['neu']}"
          + ("" if passt else f"\n      erwartet: {erw}"))
n = aequivalenz()
print(f"{'OK ' if n == 0 else 'FEHLER'} 17 keine_daten alt = neu im Normalbetrieb, 80 Zufallsfenster, {n} Abweichungen")
ok &= n == 0
ms = laufzeit()
print(f"INFO 18 Laufzeit _luecken über 30 Tage (~560.000 Protokollzeilen): alt {ms['alt']:.0f} ms, neu {ms['neu']:.0f} ms")
sys.exit(0 if ok else 1)
