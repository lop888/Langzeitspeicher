#!/bin/bash
# Langzeitspeicher (lzs) – Selbsttest 990 in einem Wegwerf-Schema
#   sudo -u postgres bash /tmp/980_selbsttest_probe.sh
#
# 1. legt das Schema lzs_probe mit 001–011 an (Rollen lzs_probe_writer/_reader mit
#    Zufallspasswort, nur für den Test),
# 2. führt 990_selbsttest.sql aus, spielt dann 012–014 ein und führt 998_selbsttest_014.sql aus,
#    spielt 015 ein und führt 999_selbsttest_015.sql aus (0.1.44), dann 016 und 996_selbsttest_016.sql (0.1.45),
#    dann 017 und 994_selbsttest_017.sql (0.1.49), dann 018 und 993_selbsttest_018.sql (0.1.50),
# 3. entfernt danach ALLES wieder: Jobs, Schema, beide Rollen – auch bei einem Fehler.
#    Über 978_probe_entfernen.sql: Läuft ein Job des Schemas noch (nach 120 s Warten),
#    wird NICHTS gelöscht und das Schema bleibt stehen (fail closed). Später erneut:
#      sudo -u postgres bash /tmp/980_selbsttest_probe.sh entfernen
# Berührt lzs_test und lzs nicht. Bricht ab, wenn lzs_probe oder die Rollen schon
# existieren (dann wird nichts angefasst).
set -u
DB=homeassistant
S=lzs_probe
D="$(cd "$(dirname "$0")" && pwd)"
LOG="/tmp/980_selbsttest_$(date +%Y%m%d_%H%M%S).log"

q() { psql -d "$DB" -tAc "$1"; }

aufraeumen() {
    echo "== Aufräumen (Jobs, Schema $S, Rollen) über 978"
    if [ "$(q "SELECT count(*) FROM pg_namespace WHERE nspname = '$S'")" != "0" ]; then
        if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/978_probe_entfernen.sql" >>"$LOG" 2>&1; then
            echo "   NICHT entfernt – letzte Zeilen:"
            grep -E "ABBRUCH|FEHLER|ERROR|Rest nach" "$LOG" | tail -n 3
            echo "   Schema $S und Rollen bleiben stehen. Später: sudo -u postgres bash $0 entfernen"
            return 1
        fi
    fi
    psql -d "$DB" -q -v ON_ERROR_STOP=0 >>"$LOG" 2>&1 <<SQL
DO \$\$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${S}_writer') THEN
        EXECUTE 'DROP OWNED BY ${S}_writer'; EXECUTE 'DROP ROLE ${S}_writer';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${S}_reader') THEN
        EXECUTE 'DROP OWNED BY ${S}_reader'; EXECUTE 'DROP ROLE ${S}_reader';
    END IF;
END \$\$;
SQL
    echo "   Rest: Schema $(q "SELECT count(*) FROM pg_namespace WHERE nspname = '$S'"), Rollen $(q "SELECT count(*) FROM pg_roles WHERE rolname LIKE '${S}\\_%'") (0 erwartet; Jobs prüft 978 selbst)"
}
if [ "${1:-}" = "entfernen" ]; then
    [ -f "$D/978_probe_entfernen.sql" ] || { echo "ABBRUCH: $D/978_probe_entfernen.sql fehlt"; exit 1; }
    aufraeumen; exit $?
fi
if [ "$(q "SELECT count(*) FROM pg_namespace WHERE nspname = '$S'")" != "0" ] ||
   [ "$(q "SELECT count(*) FROM pg_roles WHERE rolname IN ('${S}_writer', '${S}_reader')")" != "0" ]; then
    echo "ABBRUCH: Schema $S oder Rollen ${S}_writer/_reader existieren schon – nichts angefasst."
    exit 1
fi
for f in 001_grundschema 002_stufen 003_abfrage 004_rechte 005_ausfall 006_aufraeumen_sicher \
         007_meldung_sicher 008_text_und_grenzen 009_zeitmittel 010_roh_behalten 011_kuerzen_utc \
         012_erstellt 013_fehler_entitaeten 014_werte_luecken 015_luecken_schnell 016_import \
         017_korrekturen 018_markierungen \
         978_probe_entfernen 990_selbsttest 998_selbsttest_014 999_selbsttest_015 996_selbsttest_016 \
         994_selbsttest_017 993_selbsttest_018; do
    [ -f "$D/$f.sql" ] || { echo "ABBRUCH: $D/$f.sql fehlt – nichts angefasst."; exit 1; }
done

trap aufraeumen EXIT

PW1="probe_$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
PW2="probe_$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
echo "== Einspielen 001–011 in $S (Protokoll: $LOG)"
for f in 001_grundschema 002_stufen 003_abfrage 004_rechte 005_ausfall 006_aufraeumen_sicher \
         007_meldung_sicher 008_text_und_grenzen 009_zeitmittel 010_roh_behalten 011_kuerzen_utc; do
    if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -v writer_pw="$PW1" -v reader_pw="$PW2" \
              -f "$D/$f.sql" >>"$LOG" 2>&1; then
        echo "FEHLER beim Einspielen von $f.sql – letzte Zeilen:"
        tail -n 15 "$LOG"
        exit 1
    fi
    echo "   $f ok"
done
echo "== Selbsttest 990"
if psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/990_selbsttest.sql" >>"$LOG" 2>&1; then
    # deutsch "HINWEIS", englisch "NOTICE": nur die OK-Zeilen und das Ergebnis zeigen
    grep -E "OK [0-9]+|Testdaten|BESTANDEN" "$LOG" | sed -E 's/^psql:[^ ]+ (HINWEIS|NOTICE): +//'

else
    echo "SELBSTTEST FEHLGESCHLAGEN – letzte Zeilen:"
    tail -n 20 "$LOG"
    exit 1
fi
echo "== Einspielen 012–014 in $S"
for f in 012_erstellt 013_fehler_entitaeten 014_werte_luecken; do
    if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/$f.sql" >>"$LOG" 2>&1; then
        echo "FEHLER beim Einspielen von $f.sql – letzte Zeilen:"
        tail -n 15 "$LOG"
        exit 1
    fi
    echo "   $f ok"
done
echo "== Selbsttest 998 (014)"
if psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/998_selbsttest_014.sql" >>"$LOG" 2>&1; then
    grep -E "OK 20|014 BESTANDEN" "$LOG" | sed -E 's/^psql:[^ ]+ (HINWEIS|NOTICE): +//'
else
    echo "SELBSTTEST 014 FEHLGESCHLAGEN – letzte Zeilen:"
    tail -n 20 "$LOG"
    exit 1
fi
echo "== Einspielen 015 in $S"
if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/015_luecken_schnell.sql" >>"$LOG" 2>&1; then
    echo "FEHLER beim Einspielen von 015_luecken_schnell.sql – letzte Zeilen:"
    tail -n 15 "$LOG"
    exit 1
fi
echo "   015_luecken_schnell ok"
echo "== Selbsttest 999 (015)"
if psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/999_selbsttest_015.sql" >>"$LOG" 2>&1; then
    grep -E "OK 3[0-9]|015 BESTANDEN" "$LOG" | sed -E 's/^psql:[^ ]+ (HINWEIS|NOTICE): +//'
else
    echo "SELBSTTEST 015 FEHLGESCHLAGEN – letzte Zeilen:"
    tail -n 20 "$LOG"
    exit 1
fi
echo "== Einspielen 016 in $S"
if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/016_import.sql" >>"$LOG" 2>&1; then
    echo "FEHLER beim Einspielen von 016_import.sql – letzte Zeilen:"
    tail -n 15 "$LOG"
    exit 1
fi
echo "   016_import ok"
echo "== Selbsttest 996 (016)"
if psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/996_selbsttest_016.sql" >>"$LOG" 2>&1; then
    grep -E "OK 4[0-9]|016 BESTANDEN" "$LOG" | sed -E 's/^psql:[^ ]+ (HINWEIS|NOTICE): +//'
else
    echo "SELBSTTEST 016 FEHLGESCHLAGEN – letzte Zeilen:"
    tail -n 20 "$LOG"
    exit 1
fi
echo "== Einspielen 017 in $S"
if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/017_korrekturen.sql" >>"$LOG" 2>&1; then
    echo "FEHLER beim Einspielen von 017_korrekturen.sql – letzte Zeilen:"
    tail -n 15 "$LOG"
    exit 1
fi
echo "   017_korrekturen ok"
echo "== Selbsttest 994 (017)"
if psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/994_selbsttest_017.sql" >>"$LOG" 2>&1; then
    grep -E "OK 5[0-9]|017 BESTANDEN" "$LOG" | sed -E 's/^psql:[^ ]+ (HINWEIS|NOTICE): +//'
else
    echo "SELBSTTEST 017 FEHLGESCHLAGEN – letzte Zeilen:"
    tail -n 20 "$LOG"
    exit 1
fi
echo "== Einspielen 018 in $S"
if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/018_markierungen.sql" >>"$LOG" 2>&1; then
    echo "FEHLER beim Einspielen von 018_markierungen.sql – letzte Zeilen:"
    tail -n 15 "$LOG"
    exit 1
fi
echo "   018_markierungen ok"
echo "== Selbsttest 993 (018)"
if psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/993_selbsttest_018.sql" >>"$LOG" 2>&1; then
    grep -E "OK 6[0-9]|018 BESTANDEN" "$LOG" | sed -E 's/^psql:[^ ]+ (HINWEIS|NOTICE): +//'
else
    echo "SELBSTTEST 018 FEHLGESCHLAGEN – letzte Zeilen:"
    tail -n 20 "$LOG"
    exit 1
fi
