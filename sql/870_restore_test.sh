#!/bin/bash
# Restore-Test (Punkt 8): letzten lzs-Dump in eine Wegwerf-DB einspielen, Stichproben gegen die
# laufende DB lzs vergleichen, Ergebnis in lzs.public.restore_test ablegen, Wegwerf-DB löschen.
#   sudo bash /usr/local/bin/lzs_restore_test.sh
#   Gegenprobe (muss FEHLGESCHLAGEN melden): sudo GEGENPROBE=1 bash /usr/local/bin/lzs_restore_test.sh
# Wöchentlich per Root-Cron (Sonntag 05:30, nach Backup 03:30 und lzs_aufraeumen 04:45):
#   30 5 * * 0 /bin/bash /usr/local/bin/lzs_restore_test.sh >> /var/log/lzs_restore_test.log 2>&1
#
# Ablauf: Wegwerf-DB lzs_restore_test anlegen -> timescaledb_pre_restore -> pg_restore -> alle Jobs
# der Wegwerf-DB abschalten (sonst würden dort Verdichtung/Löschen anlaufen) -> post_restore ->
# Stichproben -> Ergebnis -> Wegwerf-DB löschen (immer, auch bei Fehler).
# Stichproben (nur Zeiträume VOR dem Dump-Zeitpunkt, die sich in der laufenden DB nicht mehr ändern):
#   schema_version, Entitäten bis zum Dump, Rohzeilen im Tag vor dem Dump, stufe_60 der zwei Tage
#   davor, Archiv gesamt, letzter Zählerstand vor dem Dump für 5 Kennzahlen-Zähler.
# Berührt die DB lzs nur lesend (plus eine Zeile in public.restore_test).
set -u
# Anpassen per Umgebung: ZIEL=/pfad/zu/den/dumps QUELLE=lzs bash 870_restore_test.sh
# Erwartet Dumps "lzs_<datum>.dump" (pg_dump -Fc) der DB $QUELLE mit Schema lzs.
QUELLE=${QUELLE:-lzs}
TEST=lzs_restore_test
ZIEL=${ZIEL:-/var/backups/postgresql}
BEGINN=$(date +%s)
FEHLER=""
PRUEF="[]"

p()  { sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -P pager=off "$@"; }
w()  { sudo -u postgres psql -X -At -v ON_ERROR_STOP=1 -d "$1" -c "$2"; }

aufraeumen() {
    w postgres "DROP DATABASE IF EXISTS $TEST WITH (FORCE)" >/dev/null 2>&1 \
        || echo "WARNUNG: $TEST konnte nicht gelöscht werden – bitte von Hand: DROP DATABASE $TEST WITH (FORCE)"
}

ablegen() {   # $1 = true/false
    if [ "${GEGENPROBE:-}" = "1" ]; then
        echo "   (Gegenprobe: Ergebnis wird nicht in restore_test eingetragen)"; return
    fi
    local dauer=$(( $(date +%s) - BEGINN ))
    w "$QUELLE" "SET client_min_messages = warning; CREATE TABLE IF NOT EXISTS public.restore_test (
                    zeit timestamptz NOT NULL DEFAULT now(), dump text, dump_zeit timestamptz,
                    ok boolean NOT NULL, fehler text, pruefungen jsonb, dauer_s int);
                 DO \$\$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'yaml') THEN
                    GRANT SELECT ON public.restore_test TO yaml; END IF; END \$\$;" >/dev/null
    sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -d "$QUELLE" \
        -v dump="${DUMP:-}" -v dz="${DUMPZEIT:-}" -v ok="$1" -v fehler="$FEHLER" -v pruef="$PRUEF" -v dauer="$dauer" <<'SQL'
INSERT INTO public.restore_test (dump, dump_zeit, ok, fehler, pruefungen, dauer_s)
VALUES (:'dump', nullif(:'dz', '')::timestamptz, :'ok'::boolean, nullif(:'fehler', ''), :'pruef'::jsonb, :'dauer'::int);
DELETE FROM public.restore_test WHERE zeit < now() - INTERVAL '1 year';
SQL
}

abbruch() {
    FEHLER="$1"
    echo "$(date '+%F %T') FEHLER: $FEHLER"
    aufraeumen
    ablegen false
    exit 1
}

echo "== $(date '+%F %T') Restore-Test lzs"
DUMP=$(ls -1 "$ZIEL"/lzs_*.dump 2>/dev/null | sort | tail -1)
[ -n "$DUMP" ] || abbruch "kein Dump lzs_*.dump in $ZIEL"
DUMPZEIT=$(date -d "@$(stat -c %Y "$DUMP")" '+%F %T%z')
ALTER_H=$(( ( $(date +%s) - $(stat -c %Y "$DUMP") ) / 3600 ))
echo "   Dump: $DUMP ($DUMPZEIT, vor $ALTER_H h, $(( $(stat -c %s "$DUMP") / 1048576 )) MB)"
[ "$ALTER_H" -le 48 ] || abbruch "letzter Dump ist $ALTER_H Stunden alt – nächtliches Backup prüfen"

# Platz: Daten der Wegwerf-DB etwa so groß wie lzs; mindestens doppelte Größe frei verlangen
PGDATA=$(w postgres "SHOW data_directory")
FREI_MB=$(( $(df --output=avail -k "$PGDATA" | tail -1) / 1024 ))
BRAUCHT_MB=$(( $(w "$QUELLE" "SELECT pg_database_size(current_database())") * 2 / 1048576 ))
[ "$FREI_MB" -ge "$BRAUCHT_MB" ] || abbruch "zu wenig Platz: frei $FREI_MB MB, gebraucht ca. $BRAUCHT_MB MB"

aufraeumen   # Reste eines abgebrochenen Laufs
trap aufraeumen EXIT

echo "== Einspielen in $TEST"
w postgres "CREATE DATABASE $TEST" >/dev/null || abbruch "CREATE DATABASE $TEST fehlgeschlagen"
w "$TEST" "CREATE EXTENSION IF NOT EXISTS timescaledb; SELECT timescaledb_pre_restore();" >/dev/null \
    || abbruch "timescaledb_pre_restore fehlgeschlagen"
RLOG=$(mktemp)
# seriell: paralleles Einspielen (-j) hat am 10.12.2026 die TimescaleDB-Kataloge zerlegt
# ("chunk ... has no dimension slices"), beim zweiten Lauf mit demselben Dump nicht
sudo -u postgres env LC_ALL=C.UTF-8 LC_MESSAGES=C pg_restore -d "$TEST" "$DUMP" >"$RLOG" 2>&1
RC=$?
# Jobs der Wegwerf-DB abschalten, bevor die Hintergrund-Worker wieder laufen dürfen
w "$TEST" "UPDATE _timescaledb_config.bgw_job SET scheduled = false;" >/dev/null \
    || abbruch "Jobs in $TEST nicht abschaltbar"
w "$TEST" "SELECT timescaledb_post_restore();" >/dev/null || abbruch "timescaledb_post_restore fehlgeschlagen"
NFEHL=$(grep -ciE "error:|fehler:" "$RLOG")
if [ "$RC" -ne 0 ] || [ "$NFEHL" -gt 0 ]; then
    echo "   pg_restore: Rückgabe $RC, $NFEHL Fehlerzeilen:"; grep -iE "error:|fehler:" "$RLOG" | head -5
    FEHLER="pg_restore: Rückgabe $RC, $NFEHL Fehler: $(grep -iE 'error:|fehler:' "$RLOG" | head -2 | tr '\n' ' ')"
fi
rm -f "$RLOG"

echo "== Stichproben (Zeiträume vor dem Dump)"
T="'$DUMPZEIT'::timestamptz"
if [ "${GEGENPROBE:-}" = "1" ]; then
    # Gegenprobe: in der WEGWERF-DB eine Rohzeile aus dem geprüften Zeitraum löschen -> muss auffallen
    echo "   GEGENPROBE: lösche in $TEST eine Rohzeile aus dem Tag vor dem Dump"
    # genau eine Zeile eines Sensors (feste Werte): entpackt nur dessen Abschnitt, nicht den ganzen Chunk
    ZE=$(w "$TEST" "SELECT entitaet_id || '|' || zeit FROM lzs.messung
                    WHERE zeit >= $T - INTERVAL '25 hours' AND zeit < $T - INTERVAL '1 hour' LIMIT 1")
    GN=$(w "$TEST" "SET timescaledb.max_tuples_decompressed_per_dml_transaction = 0;
                    WITH d AS (DELETE FROM lzs.messung WHERE entitaet_id = ${ZE%%|*}
                               AND zeit = '${ZE#*|}'::timestamptz RETURNING 1) SELECT count(*) FROM d" | tail -1)
    echo "   GEGENPROBE: $GN Zeile(n) gelöscht (Entität ${ZE%%|*}, ${ZE#*|})"
    [ "${GN:-0}" -ge 1 ] 2>/dev/null || abbruch "Gegenprobe wirkungslos: nichts gelöscht"
fi
declare -a NAMEN SQLS
NAMEN+=("schema_version");      SQLS+=("SELECT max(version) FROM lzs.schema_version")
NAMEN+=("entitaeten");          SQLS+=("SELECT count(*) FROM lzs.entitaet WHERE angelegt < $T - INTERVAL '1 hour'")
NAMEN+=("rohzeilen_tag_davor"); SQLS+=("SELECT count(*) FROM lzs.messung WHERE zeit >= $T - INTERVAL '25 hours' AND zeit < $T - INTERVAL '1 hour'")
NAMEN+=("summe_tag_davor");     SQLS+=("SELECT sum(wert_num::numeric) FROM lzs.messung WHERE zeit >= $T - INTERVAL '25 hours' AND zeit < $T - INTERVAL '1 hour'")
NAMEN+=("stufe_60_2_tage");     SQLS+=("SELECT count(*) FROM lzs.stufe_60 WHERE zeit >= date_trunc('hour', $T) - INTERVAL '3 days' AND zeit < date_trunc('hour', $T) - INTERVAL '1 day'")
NAMEN+=("archiv_stunde");       SQLS+=("SELECT count(*) FROM lzs.archiv_stunde")
for E in $(w "$QUELLE" "SELECT DISTINCT entity_id FROM public.ha_kennzahlen_def ORDER BY 1 LIMIT 5" 2>/dev/null); do
    NAMEN+=("stand $E")
    SQLS+=("SELECT m.wert_num FROM lzs.messung m JOIN lzs.entitaet e ON e.id = m.entitaet_id
            WHERE e.entity_id = '$E' AND m.wert_num IS NOT NULL AND m.zeit < $T - INTERVAL '1 hour'
              AND m.zeit >= $T - INTERVAL '3 days' ORDER BY m.zeit DESC LIMIT 1")
done

PRUEF="["
ABW=0
for i in "${!NAMEN[@]}"; do
    LIVE=$(w "$QUELLE" "${SQLS[$i]}" 2>&1)
    REST=$(w "$TEST" "${SQLS[$i]}" 2>&1)
    if [ "$LIVE" = "$REST" ] && [ -n "$LIVE" ]; then GL=true; else GL=false; ABW=$((ABW + 1)); fi
    printf '   %-45s live %-15s restore %-15s %s\n' "${NAMEN[$i]}" "$LIVE" "$REST" "$([ $GL = true ] && echo ok || echo ABWEICHUNG)"
    LJ=$(printf '%s' "$LIVE" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr '\n' ' ')
    RJ=$(printf '%s' "$REST" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr '\n' ' ')
    [ "$PRUEF" = "[" ] || PRUEF="$PRUEF,"
    PRUEF="$PRUEF{\"name\":\"${NAMEN[$i]}\",\"live\":\"$LJ\",\"restore\":\"$RJ\",\"gleich\":$GL}"
done
PRUEF="$PRUEF]"
[ "$ABW" -eq 0 ] || FEHLER="${FEHLER:+$FEHLER; }$ABW von ${#NAMEN[@]} Stichproben weichen ab"

aufraeumen
trap - EXIT
REST_DB=$(w postgres "SELECT count(*) FROM pg_database WHERE datname = '$TEST'")
[ "$REST_DB" = "0" ] || FEHLER="${FEHLER:+$FEHLER; }Wegwerf-DB $TEST nicht gelöscht"

if [ -z "$FEHLER" ]; then
    ablegen true
    echo "== RESTORE-TEST BESTANDEN ($(( $(date +%s) - BEGINN )) s, ${#NAMEN[@]} Stichproben gleich)"
else
    ablegen false
    echo "== RESTORE-TEST FEHLGESCHLAGEN: $FEHLER"
    exit 1
fi
