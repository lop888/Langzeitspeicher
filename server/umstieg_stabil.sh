#!/bin/bash
# Langzeitspeicher – die stabile Datenbank "lzs" vom Stand der Integration 0.1.22 (Schema 12) auf den heutigen heben (Schema 18)
#
#   sudo bash umstieg_stabil.sh pruefen    nur nachsehen, ändert nichts
#   sudo bash umstieg_stabil.sh            nachsehen, sichern, einspielen, kontrollieren
#
# VORHER in Home Assistant: Integration "lzs" ab 0.1.64 einspielen, HA neu starten, drei Minuten warten. Das Skript erkennt an den
# Lebenszeichen im Lieferprotokoll, ob sie schon schreibt, und bricht sonst ab: Die alte 0.1.22 kennt den neuen Stand nicht und
# würde nach dem nächsten Start von HA nichts mehr schreiben.
#
# HA läuft dabei weiter, es geht nichts verloren. Messdaten werden nicht verändert – das Skript vergleicht sie vorher und nachher.
# Bricht es ab, bleibt alles auf dem letzten fertigen Stand. Ein zweiter Aufruf macht dort weiter.
#
# Eingespielt werden 013 bis 018, dazu 842 bis 846 (Ausfall-Liste, Größen), 861 (falsche Uhr am db-server), 862 (schneller lesen)
# und 880 (Notfall-API, bleibt gesperrt): Danach stimmt die stabile Datenbank mit der Beta überein, gegen die alles geprüft ist.
#
# Abweichende Orte: DB=… SCHEMA=… SICHERUNG=/pfad sudo -E bash umstieg_stabil.sh
set -uo pipefail
DB=${DB:-lzs}
SCHEMA=${SCHEMA:-lzs}
SICHERUNG=${SICHERUNG:-/var/backups/postgresql/archiv}
STAND_NEU=18
ende() { echo; echo "ABBRUCH: $*"; exit 1; }
case "${1:-}" in
    "") NUR_PRUEFEN=nein;;
    pruefen) NUR_PRUEFEN=ja;;
    *) ende "Unbekannte Angabe $1 – erlaubt ist nur: pruefen";;
esac
[ "$(id -u)" = 0 ] || ende "Bitte mit sudo starten: sudo bash $0"

HIER=$(cd "$(dirname "$0")" && pwd)
SQL=
for d in "$HIER/sql" "$HIER/../sql"; do [ -f "$d/018_markierungen.sql" ] && { SQL=$(cd "$d" && pwd); break; }; done
[ -n "$SQL" ] || ende "Der Ordner sql mit den Skripten fehlt neben $0"
cd / || exit 1                      # postgres darf in fremde Benutzerordner nicht hinein, sudo meckert sonst bei jedem Aufruf

PG=(sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -P pager=off -d "$DB")
frage() { "${PG[@]}" -A -t -c "SET search_path TO \"$SCHEMA\", public" -c "$1" 2>/dev/null; }
LOG=$(mktemp /tmp/umstieg_stabil.XXXXXX.log) || exit 1

echo "== 1. Nachsehen"
[ "$(frage "SELECT 1")" = 1 ] || ende "Die Datenbank $DB antwortet nicht (läuft PostgreSQL?)"
STAND=$(frage "SELECT max(version) FROM schema_version")
[[ "$STAND" =~ ^[0-9]+$ ]] || ende "In der Datenbank $DB gibt es kein Schema $SCHEMA vom Langzeitspeicher"
echo "   Datenbank $DB: Stand $STAND, $(frage "SELECT pg_size_pretty(pg_database_size(current_database()))"), $(frage "SELECT count(*) FROM entitaet") Entitäten"
[ "$STAND" -ge 12 ] || ende "Erwartet ist Stand 12 (Integration 0.1.22). Von einem älteren aus zuerst die Skripte bis 012 einspielen"
[ "$STAND" -le "$STAND_NEU" ] || ende "Die Datenbank ist schon neuer als dieses Paket ($STAND_NEU)"

if [ "$STAND" -lt "$STAND_NEU" ]; then
    # Lebenszeichen (Zeilen ohne Datensätze) schreibt die Integration seit 0.1.35 jede Minute, die 0.1.22 nie
    read -r LIEF LEBEN < <(frage "SELECT count(*) || ' ' || count(*) FILTER (WHERE zeilen_soll = 0) FROM lieferung
                                  WHERE empfangen > now() - INTERVAL '5 minutes'")
    [ "${LIEF:-0}" -gt 0 ] || ende "Seit fünf Minuten kommt aus Home Assistant nichts an. Läuft HA, und ist die Integration geladen?"
    [ "${LEBEN:-0}" -gt 0 ] || ende "In Home Assistant schreibt noch die alte Integration (oder HA läuft noch keine drei Minuten).
         Zuerst die neue Fassung einspielen, HA neu starten, drei Minuten warten, dann noch einmal aufrufen. Nichts geändert."
    echo "   Home Assistant schreibt mit der neuen Integration ($LIEF Lieferungen in fünf Minuten)"
fi
FEHLJOBS=$(frage "SELECT string_agg(j.proc_name || ' (' || j.job_id || ')', ', ') FROM timescaledb_information.job_stats s
                  JOIN timescaledb_information.jobs j USING (job_id) WHERE s.last_run_status = 'Failed' AND j.scheduled")
[ -z "$FEHLJOBS" ] || echo "   HINWEIS: Diese Jobs sind zuletzt gescheitert: $FEHLJOBS"

# Welche Skripte fehlen? Die Zusatz-Skripte dürfen mehrfach laufen und kommen immer dazu
LISTE=()
for ((n = STAND + 1; n <= STAND_NEU; n++)); do
    f=$(ls "$SQL"/0"$n"_*.sql 2>/dev/null | head -1); [ -n "$f" ] || ende "sql/0${n}_*.sql fehlt im Paket"; LISTE+=("$f")
done
for n in 842 843 844 845 846 861 862 880; do
    [ "$n" = 846 ] && [ -z "$(frage "SELECT to_regprocedure('groessen_mb()')")" ] && continue
    f=$(ls "$SQL/${n}"_*.sql 2>/dev/null | head -1); [ -n "$f" ] || ende "sql/${n}_*.sql fehlt im Paket"; LISTE+=("$f")
done
echo "   Einzuspielen: $(for f in "${LISTE[@]}"; do basename "$f" | cut -c1-3; done | tr '\n' ' ')"

ORT=$SICHERUNG; while [ ! -d "$ORT" ] && [ "$ORT" != / ]; do ORT=$(dirname "$ORT"); done
FREI=$(df --output=avail -B1 "$ORT" | tail -1); GROSS=$(frage "SELECT pg_database_size(current_database())")
[ "$FREI" -gt "$GROSS" ] || ende "Zu wenig Platz für die Sicherung in $SICHERUNG (frei $((FREI / 1048576)) MB, Datenbank $((GROSS / 1048576)) MB)"
echo "   Platz für die Sicherung ist da ($((FREI / 1073741824)) GB frei)"
if [ "$NUR_PRUEFEN" = ja ]; then echo; echo "Alles bereit. Nichts geändert. Los geht es mit: sudo bash $0"; rm -f "$LOG"; exit 0; fi

echo "== 2. Sichern"
DATEI="$SICHERUNG/${DB}_vor_schema_${STAND_NEU}_$(date +%Y-%m-%d_%H%M).dump"
mkdir -p "$SICHERUNG" || ende "$SICHERUNG lässt sich nicht anlegen"
trap 'rm -f "$DATEI.tmp"' EXIT
sudo -u postgres pg_dump -Fc "$DB" > "$DATEI.tmp" 2>>"$LOG" || { tail -5 "$LOG"; ende "Die Sicherung ist gescheitert. Nichts geändert."; }
TEILE=$(pg_restore -l "$DATEI.tmp" 2>/dev/null | grep -c "TABLE DATA") || TEILE=0
[ "$TEILE" -gt 0 ] || ende "Die Sicherung ist unvollständig (keine Tabellendaten). Nichts geändert."
mv "$DATEI.tmp" "$DATEI"; echo "   $DATEI ($(du -h "$DATEI" | cut -f1), $TEILE Tabellen)"

# Prüfsummen über alles, was älter als zwei Tage ist: Neuere Tage rechnen die Jobs im Betrieb noch nach
BIS="date_trunc('day', now(), 'UTC') - INTERVAL '2 days'"
GRENZE=$(frage "SELECT $BIS"); declare -A SPALTEN
for t in messung stufe_60 stufe_tag zeitmittel_60 zeitmittel_tag archiv_stunde archiv_tag; do
    SPALTEN[$t]=$(frage "SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) FROM pg_attribute
                         WHERE attrelid = to_regclass('$t') AND attnum > 0 AND NOT attisdropped")
done
summen() {
    local t ab
    for t in messung stufe_60 stufe_tag zeitmittel_60 zeitmittel_tag archiv_stunde archiv_tag; do
        ab="-infinity"; [ "$t" = messung ] && ab=$(frage "SELECT '$GRENZE'::timestamptz - INTERVAL '2 days'")
        echo "$t $(frage "SELECT count(*) || ' ' || coalesce(sum(hashtextextended(row(${SPALTEN[$t]})::text, 0)::numeric), 0)
                          FROM $t WHERE zeit >= '$ab' AND zeit < '$GRENZE'")"
    done
}
VORHER=$(summen)
vollstaendig() { [ "$(echo "$1" | grep -cE '^[a-z0-9_]+ [0-9]+ -?[0-9]+$')" = 7 ]; }
vollstaendig "$VORHER" || ende "Die Prüfsummen lassen sich nicht bilden. Nichts geändert, die Sicherung liegt in $DATEI"

echo "== 3. Einspielen (Home Assistant schreibt weiter)"
for f in "${LISTE[@]}"; do
    n=$(basename "$f"); t0=$(date +%s%N)
    if ! "${PG[@]}" -v schema="$SCHEMA" -f - < "$f" >> "$LOG" 2>&1; then
        echo "   $n  FEHLER:"; grep -v "^$" "$LOG" | tail -6 | sed 's/^/      /'
        ende "$n ließ sich nicht einspielen. Die Datenbank steht auf Stand $(frage "SELECT max(version) FROM schema_version"), Home Assistant
         schreibt weiter. Die ganze Ausgabe steht in $LOG"
    fi
    ms=$((($(date +%s%N) - t0) / 1000000)); printf '   %-36s ok  %3d,%d s\n' "$n" $((ms / 1000)) $((ms % 1000 / 100))
done

echo "== 4. Kontrolle"
FEHLER=0
STAND=$(frage "SELECT max(version) FROM schema_version")
if [ "$STAND" = "$STAND_NEU" ]; then echo "   Stand $STAND"; else echo "   FEHLER: Stand $STAND statt $STAND_NEU"; FEHLER=1; fi
NACHHER=$(summen)
if [ "$VORHER" = "$NACHHER" ] && vollstaendig "$NACHHER"; then
    echo "   Messdaten bis $(frage "SELECT to_char('$GRENZE'::timestamptz, 'DD.MM. HH24:MI')") Uhr unverändert," \
         "$(echo "$VORHER" | awk '{s += $2} END {print s}') Zeilen verglichen"
else
    echo "   FEHLER: Messdaten sehen anders aus als vorher:"; diff <(echo "$VORHER") <(echo "$NACHHER") | sed 's/^/      /'; FEHLER=1
fi
ABGLEICH=$("${PG[@]}" -v schema="$SCHEMA" -f - < "$SQL/997_abgleich_skripte.sql" 2>>"$LOG"); echo "$ABGLEICH" >> "$LOG"
ANDERS=$(echo "$ABGLEICH" | grep -E "\.sql +\| (abweichend|fehlt) " || true)
# kein "echo | grep -q": grep hört beim ersten Treffer auf, echo bekommt dann manchmal ein SIGPIPE, und mit pipefail gälte
# das als „nicht gefunden“ (0.1.63: etwa jedes 300. Mal meldete das Skript deshalb einen Fehler, den es nicht gab)
if [[ "$ABGLEICH" == *"| gleich "* ]] && [ -z "$ANDERS" ]; then
    echo "   Funktionen: alle $(echo "$ABGLEICH" | grep -c "| gleich ") wie in den Skripten"
else
    echo "   FEHLER: Funktionen weichen von den Skripten ab:"; echo "$ANDERS" | sed 's/^/      /'; FEHLER=1
fi
FEHLJOBS=$(frage "SELECT string_agg(j.proc_name || ' (' || j.job_id || ')', ', ') FROM timescaledb_information.job_stats s
                  JOIN timescaledb_information.jobs j USING (job_id) WHERE s.last_run_status = 'Failed' AND j.scheduled")
# 0.1.65: Sind alle Jobs da? Ohne sie wird nichts verdichtet oder aufgeräumt, und niemand merkt es
OHNEJOB=$(frage "SELECT string_agg(n, ', ') FROM unnest(ARRAY['lzs_zeitmittel', 'lzs_aufraeumen', 'lieferung_aufraeumen', 'lzs_archiv_tag',
                 'fehler_board_rechnen']) n WHERE NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs j
                 WHERE j.proc_schema = current_schema() AND j.proc_name = n AND j.scheduled)")
if [ -n "$OHNEJOB" ]; then echo "   FEHLER: Diese Jobs fehlen oder sind abgeschaltet: $OHNEJOB"; FEHLER=1
elif [ -z "$FEHLJOBS" ]; then echo "   Jobs: alle da, keiner gescheitert"
else echo "   HINWEIS: Diese Jobs sind zuletzt gescheitert: $FEHLJOBS"; fi
echo
if [ "$FEHLER" = 0 ]; then
    echo "FERTIG. Jetzt in Home Assistant: Einstellungen → Geräte & Dienste → Langzeitspeicher (nicht die Beta) → ⋮ → Neu laden."
    echo "Danach zeigt der Sensor \"Schema-Status\" ok und Stand $STAND_NEU."
else
    echo "NICHT IN ORDNUNG, siehe oben. Home Assistant schreibt weiter. Bitte nichts wiederholen, sondern die Ausgabe schicken."
fi
echo "Ganze Ausgabe: $LOG"
exit $FEHLER
