"""Umstieg der stabilen Datenbank, an jeder Stelle einmal abgebrochen (Prüfung 26.12.2026, 0.1.65).

Für jedes Skript, das umstieg_stabil.sh einspielt, und jede Anweisung darin: Die Verbindung endet genau dort (SSH weg, Strg+C, Strom weg).
Danach läuft umstieg_stabil.sh ganz normal. Am Ende muss alles stehen wie ohne Abbruch: Schema, Rechte, Jobs, Einstellungen, Daten.

    python3 umstieg_abbruch.py --vorlage lzs_mini [--nur 016] [--schritt 1]

Braucht einen Wegwerf-Cluster auf Port 5432 (örtlicher Socket) mit einer Vorlage im Stand 12 (Datenbank darf „lzs“ dort überschreiben).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import re
import subprocess
import sys
import time

HIER = pathlib.Path(__file__).resolve().parent
QUELLE = HIER.parent.parent
REIHE = ["013", "014", "015", "016", "017", "018", "842", "843", "844", "845", "846", "861", "862", "880"]


def anweisungen(text: str) -> list[int]:
    """Ende jeder Anweisung (Position im Text), wie psql sie sieht: Kommentare, Zeichenketten, $…$ und \\-Befehle beachtet."""
    aus, i, n, leer = [], 0, len(text), True
    while i < n:
        c = text[i]
        if text.startswith("--", i):
            i = text.find("\n", i)
            i = n if i < 0 else i
        elif text.startswith("/*", i):
            i = text.index("*/", i) + 2
        elif c == "'":
            i += 1
            while text[i] != "'" or text.startswith("''", i):
                i += 2 if text.startswith("''", i) else 1
            i, leer = i + 1, False
        elif c == '"':
            i, leer = text.index('"', i + 1) + 1, False
        elif c == "$" and (m := re.match(r"\$[A-Za-z_]*\$", text[i:])):
            i, leer = text.index(m.group(0), i + len(m.group(0))) + len(m.group(0)), False
        elif c == "\\" and leer:
            i = text.find("\n", i)
            i = n if i < 0 else i
            aus.append(i)
        elif c == ";":
            i += 1
            aus.append(i)
            leer = True
        else:
            leer = leer and c.isspace()
            i += 1
    return aus


def psql(sql: str | None = None, db: str = "lzs", eingabe: str | None = None, **var) -> subprocess.CompletedProcess:
    cmd = ["psql", "-X", "-q", "-A", "-t", "-h", "/var/run/postgresql", "-p", "5432", "-U", "postgres", "-d", db, "-v", "ON_ERROR_STOP=1"]
    for k, v in var.items():
        cmd += ["-v", f"{k}={v}"]
    return subprocess.run(cmd + (["-c", sql] if sql else ["-f", "-"]), input=eingabe, capture_output=True, text=True, timeout=300)


def frage(sql: str) -> str:
    r = psql(sql)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def neu(vorlage: str) -> None:
    for sql in ("DROP DATABASE IF EXISTS lzs WITH (FORCE)", f'CREATE DATABASE lzs TEMPLATE "{vorlage}"'):
        for versuch in range(20):
            r = psql(sql, db="postgres")
            if r.returncode == 0:
                break
            time.sleep(0.5)
        assert r.returncode == 0, r.stderr
    # wie die neue Integration: Lebenszeichen der letzten Minuten
    frage("INSERT INTO lzs.lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle) "
          "SELECT gen_random_uuid(), t, t - interval '1 minute', t, 0, 0, 0, 0, 'ha_lzs' FROM generate_series(now() - interval '4 minutes', now(), interval '1 minute') t")


def umstieg(skript: pathlib.Path) -> tuple[bool, str]:
    r = subprocess.run(["bash", str(skript)], env={**os.environ, "SICHERUNG": "/var/tmp/sich"}, capture_output=True, text=True, timeout=300)
    subprocess.run("rm -f /var/tmp/sich/*.dump /tmp/umstieg_stabil.*.log", shell=True)
    return r.returncode == 0 and "FERTIG" in r.stdout, r.stdout + r.stderr


def abdruck() -> dict[str, str]:
    """Alles, was nach dem Umstieg gleich sein muss: Teil -> Text."""
    # Der stündliche Job packt das Archiv, falls der Abbruch genau davor kam: Dieser Unterschied heilt von selbst
    r = psql("CALL lzs.lzs_archiv_tag(0, '{\"schema\": \"lzs\"}'::jsonb)")
    assert r.returncode == 0, r.stderr
    # Ebenso rechnet der Zeitmittel-Job je Lauf ein paar Tage nach: bis nichts mehr kommt, sonst hängt der Vergleich davon ab, wie oft er dran war
    for _ in range(200):
        vor = frage("SELECT (SELECT count(*) FROM lzs.zeitmittel_60) || ' ' || (SELECT count(*) FROM lzs.zeitmittel_tag) || ' ' "
                    "|| (SELECT string_agg(name || wert, ',' ORDER BY name) FROM lzs.einstellung WHERE name LIKE 'zm\\_%')")
        psql("CALL lzs.lzs_zeitmittel(0, '{\"schema\": \"lzs\"}'::jsonb)")
        if vor == frage("SELECT (SELECT count(*) FROM lzs.zeitmittel_60) || ' ' || (SELECT count(*) FROM lzs.zeitmittel_tag) || ' ' "
                        "|| (SELECT string_agg(name || wert, ',' ORDER BY name) FROM lzs.einstellung WHERE name LIKE 'zm\\_%')"):
            break
    schema = subprocess.run(["pg_dump", "-h", "/var/run/postgresql", "-p", "5432", "-U", "postgres", "--schema-only", "lzs"], capture_output=True, text=True, check=True).stdout
    schema = re.sub(r"^(--.*|\\(un)?restrict.*|SET .*|SELECT pg_catalog.*|)$\n", "", schema, flags=re.M)
    aus = {"schema": re.sub(r"_(hyper|materialized_hypertable|direct_view|partial_view|compressed_hypertable)_\d+(_\d+)?", r"_\1_N", schema)}
    aus["jobs"] = frage("SELECT string_agg(concat_ws(' ', j.proc_schema, j.proc_name, j.schedule_interval, j.scheduled, j.fixed_schedule, j.owner, "
                        "(j.config - 'mat_hypertable_id' - 'hypertable_id')::text, coalesce(ca.user_view_name, h.table_name), j.timezone, j.max_retries, j.max_runtime, "
                        "j.retry_period), E'\\n' ORDER BY j.proc_name, j.schedule_interval, coalesce(ca.user_view_name, h.table_name)) FROM _timescaledb_config.bgw_job j "
                        "LEFT JOIN _timescaledb_catalog.continuous_agg ca ON ca.mat_hypertable_id = coalesce((j.config ->> 'mat_hypertable_id')::int, (j.config ->> 'hypertable_id')::int) "
                        "LEFT JOIN _timescaledb_catalog.hypertable h ON h.id = coalesce((j.config ->> 'mat_hypertable_id')::int, (j.config ->> 'hypertable_id')::int) WHERE j.id >= 1000")
    for t in frage("SELECT string_agg(relname, ' ') FROM pg_class WHERE relnamespace = 'lzs'::regnamespace AND relkind IN ('r', 'p')").split():
        spalten = frage(f"SELECT string_agg(quote_ident(attname), ', ' ORDER BY attname) FROM pg_attribute WHERE attrelid = 'lzs.{t}'::regclass AND attnum > 0 AND NOT attisdropped "
                        "AND attname NOT IN ('eingespielt', 'gerechnet', 'erzeugt', 'geaendert', 'seit', 'angelegt', 'stand')")
        if t == "einstellung":        # Marken der Jobs wandern mit der Zeit: Da müssen sie sein, ihr Wert zählt nicht
            aus["tabelle einstellung"] = frage("SELECT string_agg(name || CASE WHEN name ~ '^zm_|_bis$|_seit$' THEN '' ELSE '=' || wert END, ' ' ORDER BY name) FROM lzs.einstellung")
            continue
        aus[f"tabelle {t}"] = frage(f"SELECT count(*) || ' ' || coalesce(sum(hashtextextended(row({spalten})::text, 0)::numeric), 0) FROM lzs.{t}"
                                    + (" WHERE zeilen_soll > 0" if t == "lieferung" else "")) if spalten else "?"
    for s in ("stufe_15", "stufe_60", "stufe_tag", "archiv_tag"):
        aus[f"sicht {s}"] = frage(f"SELECT count(*) || ' ' || coalesce(sum(hashtextextended(x::text, 0)::numeric), 0) FROM lzs.{s} x")
    return aus


def main() -> int:
    a = argparse.ArgumentParser()
    a.add_argument("--vorlage", default="lzs_mini")
    a.add_argument("--nur", default="")
    a.add_argument("--schritt", type=int, default=1)
    a.add_argument("--sql", default=str(QUELLE / "sql"))
    a.add_argument("--skript", default=str(QUELLE / "server" / "umstieg_stabil.sh"))
    o = a.parse_args()
    sql, skript = pathlib.Path(o.sql), pathlib.Path(o.skript)
    os.makedirs("/var/tmp/sich", exist_ok=True)
    texte = {n: next(iter(sql.glob(f"{n}_*.sql"))).read_text(encoding="utf-8") for n in REIHE if list(sql.glob(f"{n}_*.sql"))}
    neu(o.vorlage)
    ok, text = umstieg(skript)
    if not ok:
        print("Schon ohne Abbruch NICHT FERTIG:\n" + text)
        return 1
    soll = abdruck()
    neu(o.vorlage)
    ok, _ = umstieg(skript)
    noch = abdruck()
    unruhig = {k for k in soll if noch.get(k) != soll[k]}
    print(f"Maßstab steht ({len(soll)} Teile, {hashlib.md5(soll['schema'].encode()).hexdigest()[:8]}); auch ohne Abbruch nicht jedes Mal gleich: {sorted(unruhig) or 'nichts'}", flush=True)
    stellen = [(n, k, len(ends), e) for n, t in texte.items() if o.nur in ("", n) for ends in [anweisungen(t)] for k, e in enumerate(ends, 1)][:: o.schritt]
    schlecht, beginn = 0, time.monotonic()
    for nr, (n, k, von, e) in enumerate(stellen, 1):
        neu(o.vorlage)
        for m in texte:
            if m == n:
                r = psql(eingabe=texte[m][:e] + "\n", schema="lzs")
                break
            r = psql(eingabe=texte[m], schema="lzs")
            assert r.returncode == 0, (m, r.stderr[-500:])
        ok, text = umstieg(skript)
        ist = abdruck() if ok else {}
        anders = sorted(k2 for k2 in soll if ist.get(k2) != soll[k2] and k2 not in unruhig) if ok else ["NICHT FERTIG"]
        if anders:
            schlecht += 1
            zeile = texte[n][:e].count("\n") + 1
            print(f"{n} nach Anweisung {k} von {von} (Zeile {zeile}): {anders}", flush=True)
            if not ok:
                print("\n".join("      > " + z for z in text.splitlines()[-12:]), flush=True)
            else:
                import difflib
                for t in anders[:3]:
                    d = [z for z in difflib.unified_diff(soll[t].splitlines(), ist[t].splitlines(), lineterm="", n=0) if not z.startswith(("---", "+++", "@@"))]
                    print(f"      {t}: " + " | ".join(d)[:600], flush=True)
        if nr % 25 == 0:
            print(f"   {nr} von {len(stellen)} Stellen, {schlecht} mit Abweichung, {time.monotonic() - beginn:.0f} s", flush=True)
    print(f"FERTIG: {len(stellen)} Stellen, {schlecht} mit Abweichung, {time.monotonic() - beginn:.0f} s", flush=True)
    return 1 if schlecht else 0


if __name__ == "__main__":
    sys.exit(main())
