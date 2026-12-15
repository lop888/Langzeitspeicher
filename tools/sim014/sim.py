#!/usr/bin/env python3
"""Regressionstests für sql/014 auf PostgreSQL 16 ohne TimescaleDB (nachgebildete Stufen).

Aufruf: python3 tools/sim014/sim.py <014-alt> <014-neu>   (PostgreSQL auf 127.0.0.1:55432, Benutzer postgres ohne Passwort)
Jedes Szenario läuft auf einem frischen Schema; 014 wird je Szenario zweimal eingespielt
(Wiederholbarkeit). Ergebnis je Szenario: alt / neu / erwartet (für neu).
"""
import random, subprocess, sys

ALT, NEU = sys.argv[1], sys.argv[2]
STUB = open(__file__.rsplit("/", 1)[0] + "/stub.sql").read()
PSQL = ["psql", "-h", "127.0.0.1", "-p", "55432", "-U", "postgres", "-X", "-q", "-tA",
        "-v", "ON_ERROR_STOP=1", "-F", "|"]


def sql(text, schema="lzs_test"):
    r = subprocess.run(PSQL + ["-c", f"SET search_path TO {schema}, public; SET timezone TO 'UTC';", "-c", text],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr)
    return [z for z in r.stdout.strip().splitlines() if z]


def einrichten(datei014, schema="lzs_test"):
    st = STUB.replace("lzs_test", schema)
    r = subprocess.run(PSQL, input=st, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    for _ in range(2):   # zweimal: muss wiederholbar sein
        r = subprocess.run(PSQL + ["-v", f"schema={schema}", "-f", datei014], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


B = "date_trunc('hour', now()) - INTERVAL '12 hours'"   # Basis: 12 h zurück, volle Stunde


def ent(name):
    return sql(f"INSERT INTO entitaet (entity_id) VALUES ('{name}') RETURNING id")[0]


def wert(eid, minuten, w="NULL"):
    sql(f"INSERT INTO messung VALUES ({B} + INTERVAL '{minuten} minutes', {eid}, {w}, NULL, NULL)")


def lieferung(von_min, bis_min, zeilen=1):
    sql(f"INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) VALUES "
        f"(gen_random_uuid(), {B} + INTERVAL '{von_min} minutes', {B} + INTERVAL '{bis_min} minutes', "
        f"{zeilen}, 0, {zeilen}, 0)")


def lebenszeichen(von_min, bis_min):
    """Kette wie die Integration: jede Minute, von = Ende des vorigen."""
    sql(f"INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist) "
        f"SELECT gen_random_uuid(), {B} + g * INTERVAL '1 minute', {B} + (g + 1) * INTERVAL '1 minute', 0, 0, 0, 0 "
        f"FROM generate_series({von_min}, {bis_min} - 1) g")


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


@szenario("1 Ruhezeit ohne Lebenszeichen (Befund)", ["wert", "unveraendert", "unveraendert", "unveraendert"])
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


@szenario("4 offene Lücke am Ende (seit 1:05 nichts) mit Lebenszeichen", ["wert", "unveraendert", "keine_daten", "keine_daten"])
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


@szenario("7 Fehler-Entität: Ausfall vor dem Zeitraum begonnen, 2:30 beendet", ["ausfall", "ausfall", "ausfall", "unveraendert"])
def s7():
    e = ent("sensor.a"); f = ent("sensor.a#f1g")
    wert(e, -180, 5); wert(f, -120, 3); wert(f, 150, 0); lebenszeichen(-200, 240)
    return stati("sensor.a")


@szenario("8 Rohdaten: Abriss nur bei belegter Lücke (mit Lebenszeichen)", ["00:05|5|wert", "01:05|-|keine_daten"])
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


def aequivalenz():
    """Ausfall-Ergebnis von _luecken alt (alle Ereignisse bis p_bis) gegen neu (begrenzt)."""
    random.seed(7)
    einrichten(ALT, "lzs_alt"); einrichten(NEU, "lzs_neu")
    for sch in ("lzs_alt", "lzs_neu"):
        e = sql("INSERT INTO entitaet (entity_id) VALUES ('sensor.a') RETURNING id", sch)[0]
        f = sql("INSERT INTO entitaet (entity_id) VALUES ('sensor.a#f1g') RETURNING id", sch)[0]
    rnd = random.Random(1)
    zeilen = []
    for i in range(400):
        m = rnd.randint(-3000, 3000)
        art = rnd.random()
        if art < 0.35:
            zeilen.append(f"INSERT INTO messung VALUES ({B} + INTERVAL '{m} minutes', {f}, {rnd.choice([0, 0, 2, 5])}, NULL, NULL)")
        elif art < 0.5:
            zeilen.append(f"INSERT INTO roh_behalten VALUES ({B} + INTERVAL '{m} minutes', {f}, {rnd.choice([0, 3])}, NULL, NULL)")
        elif art < 0.7:
            zeilen.append(f"INSERT INTO messung VALUES ({B} + INTERVAL '{m} minutes', {e}, NULL, NULL, NULL)")
        else:
            zeilen.append(f"INSERT INTO messung VALUES ({B} + INTERVAL '{m} minutes', {e}, {rnd.random()}, NULL, NULL)")
    for sch in ("lzs_alt", "lzs_neu"):
        sql(";".join(zeilen), sch)
        sql(f"INSERT INTO einstellung VALUES ('roh_behalten_bis', ({B} - INTERVAL '10 hours')::text)", sch)
    fehler = 0
    for k in range(60):
        a = rnd.randint(-2800, 2800); b = a + rnd.randint(1, 900)
        q = (f"SELECT greatest(beginn, {B} + INTERVAL '{a} minutes'), ende FROM _luecken({e}, 'sensor.a', "
             f"{B} + INTERVAL '{a} minutes', {B} + INTERVAL '{b} minutes') WHERE status = 'ausfall' ORDER BY 1")
        if sql(q, "lzs_alt") != sql(q, "lzs_neu"):
            fehler += 1
            print("   Abweichung", a, b, sql(q, "lzs_alt"), sql(q, "lzs_neu"))
    return fehler


ok = True
for name, f, erw in SZEN:
    erg = {}
    for tag, datei in (("alt", ALT), ("neu", NEU)):
        einrichten(datei)
        erg[tag] = f()
    passt = erg["neu"] == erw
    ok &= passt
    print(f"{'OK ' if passt else 'FEHLER'} {name}\n      alt: {erg['alt']}\n      neu: {erg['neu']}"
          + ("" if passt else f"\n      erwartet: {erw}"))
n = aequivalenz()
print(f"{'OK ' if n == 0 else 'FEHLER'} 13 Ausfall-Erkennung alt = neu (begrenzte Ereignisse), 60 Zufallsfenster, {n} Abweichungen")
ok &= n == 0
sys.exit(0 if ok else 1)
