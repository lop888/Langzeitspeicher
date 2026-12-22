#!/bin/bash
# Umstieg Schema 12 -> 18 auf einer großen Datenbank: Dauer je Skript und Prüfsummen aller Datentabellen vorher/nachher.
# Nur gegen einen Wegwerf-Cluster.   umstieg_gross.sh <port> <sql-ordner> <ausgabe-ordner> [entitaeten] [tage]
set -u
PORT=$1; SQL=$2; AUS=$3; N=${4:-600}; TAGE=${5:-12}
DB=lzs_test_gross; S=lzsb
P="psql -X -q -h 127.0.0.1 -p $PORT -U postgres -v ON_ERROR_STOP=1"
Q="$P -d $DB -A -t"
mkdir -p $AUS; : > $AUS/protokoll.txt; : > $AUS/jobs.err
log() { echo "$(date +%H:%M:%S) $*" | tee -a $AUS/protokoll.txt; }
$P -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE)" -c "DROP ROLE IF EXISTS ${S}_writer" -c "DROP ROLE IF EXISTS ${S}_reader" -c "CREATE DATABASE $DB" || exit 1
$P -d $DB -c "CREATE EXTENSION timescaledb" -c "ALTER DATABASE $DB SET timezone = 'Europe/Berlin'" -c "ALTER DATABASE $DB SET search_path = $S, public" || exit 1
for f in $SQL/0*.sql; do n=$(basename $f); [ ${n:0:3} -le 012 ] || continue; $P -d $DB -v schema=$S -v writer_pw=pw1 -v reader_pw=pw2 -f $f > /dev/null 2>$AUS/ein_$n.err || { log "FEHLER beim Einrichten: $n"; tail -3 $AUS/ein_$n.err; exit 1; }; done
log "Schema $($Q -c "SELECT max(version) FROM schema_version") eingerichtet"
$Q -c "SELECT alter_job(job_id, scheduled => false) FROM timescaledb_information.jobs WHERE job_id >= 1000" > /dev/null
# Start vor TAGE+2 Tagen (wie bei der Übernahme: start_neu = erster Wert der neuen Integration)
$Q -c "UPDATE einstellung SET wert = date_trunc('hour', now() - INTERVAL '$((TAGE + 2)) days')::text WHERE name = 'start_neu'" > /dev/null
$Q -c "SELECT count(*) FROM (SELECT register_entitaet('sensor.g' || i, CASE WHEN i % 10 = 9 THEN NULL ELSE 'W' END, CASE WHEN i % 10 IN (7, 8, 9) THEN 'letzter' ELSE 'mittel' END) FROM generate_series(1, $N) i) x" > /dev/null
log "$N Entitäten angelegt"
for d in $(seq $TAGE -1 1); do
  $Q -c "INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text, attribut_id)
         SELECT t + (e.id % 50) * INTERVAL '1 second', e.id,
                CASE WHEN e.entity_id ~ '9\$' THEN NULL WHEN e.art = 'letzter' THEN extract(epoch FROM t) / 60 + e.id ELSE 500 + 400 * sin(extract(epoch FROM t) / 7000 + e.id) END,
                CASE WHEN e.entity_id ~ '9\$' THEN (ARRAY['on','off','heat','idle'])[1 + (extract(epoch FROM t)::bigint / 600 + e.id) % 4] END, NULL
         FROM generate_series(date_trunc('day', now()) - INTERVAL '$d days', date_trunc('day', now()) - INTERVAL '$d days' + INTERVAL '1 day' - INTERVAL '60 seconds', INTERVAL '60 seconds') t
         CROSS JOIN entitaet e" > /dev/null || exit 1
done
$Q -c "INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text) SELECT DISTINCT ON (entitaet_id) entitaet_id, zeit, wert_num, wert_text FROM messung WHERE zeit >= date_trunc('day', now()) - INTERVAL '1 day' ORDER BY entitaet_id, zeit DESC ON CONFLICT (entitaet_id) DO UPDATE SET zeit = EXCLUDED.zeit, wert_num = EXCLUDED.wert_num, wert_text = EXCLUDED.wert_text" > /dev/null
# Lieferprotokoll wie im Betrieb der 0.1.22 (alle 5 s eine Lieferung, keine Lebenszeichen)
$Q -c "INSERT INTO lieferung (id, empfangen, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
       SELECT gen_random_uuid(), t, t - INTERVAL '5 seconds', t, 100, 1, 100, 1, 'ha' FROM generate_series(now() - INTERVAL '$TAGE days', now() - INTERVAL '1 hour', INTERVAL '5 seconds') t" > /dev/null
# Altdaten wie nach 800: Stundenwerte direkt ins Archiv, Tageswerte einmal ganz
$Q -c "INSERT INTO archiv_stunde (zeit, entitaet_id, summe, anzahl, letzter, letzter_text, quelle)
       SELECT h, e.id, 100 + e.id, 1, 100 + e.id, NULL, 'ltss_60'
       FROM generate_series(start_neu() - INTERVAL '400 days', start_neu() - INTERVAL '1 hour', INTERVAL '1 hour') h CROSS JOIN entitaet e WHERE e.id % 2 = 0" > /dev/null
$P -d $DB -c "CALL refresh_continuous_aggregate('archiv_tag', NULL, NULL)" > /dev/null
log "Daten: $($Q -c "SELECT (SELECT count(*) FROM messung) || ' Rohzeilen, ' || (SELECT count(*) FROM lieferung) || ' Lieferungen, ' || (SELECT count(*) FROM archiv_stunde) || ' Archivstunden'")"
# Jobs wie im Betrieb
for j in $($Q -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'policy_refresh_continuous_aggregate' ORDER BY schedule_interval"); do $P -d $DB -c "CALL run_job($j)" > /dev/null 2>>$AUS/jobs.err; done
log "Stufen gerechnet"
JZ=$($Q -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'lzs_zeitmittel'"); JA=$($Q -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'lzs_aufraeumen'"); JL=$($Q -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'lieferung_aufraeumen'")
for i in $(seq 1 80); do vor=$($Q -c "SELECT string_agg(name || wert, ',' ORDER BY name) FROM einstellung WHERE name LIKE 'zm\_%'"); $P -d $DB -c "CALL run_job($JZ)" > /dev/null 2>>$AUS/jobs.err; [ "$vor" = "$($Q -c "SELECT string_agg(name || wert, ',' ORDER BY name) FROM einstellung WHERE name LIKE 'zm\_%'")" ] && break; done
log "Zeitmittel nach $i Läufen: $($Q -c "SELECT string_agg(name || '=' || left(wert, 16), ' ' ORDER BY name) FROM einstellung WHERE name LIKE 'zm\_%'")"
for j in $($Q -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'policy_compression'"); do $P -d $DB -c "CALL run_job($j)" > /dev/null 2>>$AUS/jobs.err; done
$P -d $DB -c "CALL run_job($JA)" > /dev/null 2>>$AUS/jobs.err
$P -d $DB -c "CALL run_job($JL)" > /dev/null 2>>$AUS/jobs.err
[ -s $AUS/jobs.err ] && { log "Job-Fehler beim Aufbau:"; head -5 $AUS/jobs.err | tee -a $AUS/protokoll.txt; }
log "komprimiert/aufgeräumt: $($Q -c "SELECT (SELECT count(*) FROM messung) || ' Rohzeilen, Blöcke komprimiert ' || (SELECT count(*) FILTER (WHERE is_compressed) || '/' || count(*) FROM timescaledb_information.chunks WHERE hypertable_schema = '$S' AND hypertable_name = 'messung') || ', DB ' || pg_size_pretty(pg_database_size(current_database()))")"
# Prüfsummen: je Tabelle Zeilenzahl und Summe über die Spalten des Stands 12 (spätere Skripte dürfen Spalten ergänzen)
TAB="messung stufe_15 stufe_60 stufe_tag zeitmittel_15 zeitmittel_60 zeitmittel_tag archiv_stunde archiv_tag letzter_wert entitaet entitaet_alias attribut lieferung roh_behalten einstellung"
: > $AUS/spalten.txt
for t in $TAB; do c=$($Q -c "SELECT string_agg(format('%I', attname), ', ' ORDER BY attnum) FROM pg_attribute WHERE attrelid = to_regclass('$S.$t') AND attnum > 0 AND NOT attisdropped"); [ -n "$c" ] && echo "$t|$c" >> $AUS/spalten.txt; done
summen() { while IFS='|' read t c; do
    w=""; [ $t = einstellung ] && w="WHERE name NOT LIKE 'archiv\_tag\_%'"
    echo "$t $($Q -c "SELECT count(*) || ' ' || coalesce(sum(hashtextextended(row($c)::text, 0)::numeric), 0) FROM (SELECT $c FROM $t $w) x")"; done < $AUS/spalten.txt; }
summen > $AUS/vorher.txt; log "Prüfsummen vorher: $(wc -l < $AUS/vorher.txt) Tabellen"
$Q -c "SELECT md5(string_agg(w::text, '|')) FROM werte('sensor.g1', now() - INTERVAL '11 days', now() - INTERVAL '2 hours', '60') w" > $AUS/werte_vorher.txt
# Umstieg: 013..018, je Skript die Dauer
for f in $SQL/0*.sql; do n=$(basename $f); [ ${n:0:3} -gt 012 ] || continue
  t0=$(date +%s.%N); $P -d $DB -v schema=$S -v writer_pw=pw1 -v reader_pw=pw2 -f $f > $AUS/um_$n.out 2>$AUS/um_$n.err; rc=$?; t1=$(date +%s.%N)
  log "$(printf '%-28s %7.2f s  rc=%s  %s' $n $(echo "$t1 - $t0" | bc) $rc "$(grep -c 'WARNING\|WARNUNG' $AUS/um_$n.err) Warnungen")"
  [ $rc -eq 0 ] || { tail -5 $AUS/um_$n.err | tee -a $AUS/protokoll.txt; exit 1; }
done
log "Schema $($Q -c "SELECT max(version) FROM schema_version")"
summen > $AUS/nachher.txt
if diff $AUS/vorher.txt $AUS/nachher.txt > $AUS/diff.txt; then log "Prüfsummen nachher: alle $(wc -l < $AUS/nachher.txt) Tabellen unverändert"; else log "Prüfsummen GEÄNDERT:"; cat $AUS/diff.txt | tee -a $AUS/protokoll.txt; fi
log "Archiv-Blöcke: $($Q -c "SELECT string_agg(CASE WHEN hypertable_name = 'archiv_stunde' THEN 'stunde' ELSE 'tag' END || ':' || is_compressed, ' ') FROM timescaledb_information.chunks WHERE (hypertable_schema = '$S' AND hypertable_name = 'archiv_stunde') OR hypertable_name IN (SELECT materialization_hypertable_name FROM timescaledb_information.continuous_aggregates WHERE view_schema = '$S' AND view_name = 'archiv_tag')")"
for st in 60 tag 15; do t0=$(date +%s.%N); n=$($Q -c "SELECT count(*) FROM werte('sensor.g1', now() - INTERVAL '11 days', now() - INTERVAL '2 hours', '$st')"); t1=$(date +%s.%N); log "$(printf 'werte() Stufe %-3s nach dem Umstieg: %s Zeilen in %.2f s' $st $n $(echo "$t1 - $t0" | bc))"; done
t0=$(date +%s.%N); n=$($Q -c "SELECT count(*) FROM werte('sensor.g2', now() - INTERVAL '300 days', now(), NULL, 800)"); t1=$(date +%s.%N); log "$(printf 'werte() 300 Tage mit Archiv: %s Zeilen in %.2f s' $n $(echo "$t1 - $t0" | bc))"
log "Lücken festgehalten: $($Q -c "SELECT count(*) FROM luecke"), Ausfall-Marken: $($Q -c "SELECT count(*) FROM ausfall_marke" 2>/dev/null)"
log fertig
