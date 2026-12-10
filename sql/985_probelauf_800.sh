#!/bin/bash
# Langzeitspeicher (lzs) – Probelauf der LTSS-Übernahme (800) und des Vergleichs (810)
#   sudo -u postgres bash /tmp/lzs_pruefung/985_probelauf_800.sh pruefen     # nur anzeigen
#   sudo -u postgres bash /tmp/lzs_pruefung/985_probelauf_800.sh start       # Probelauf
#   sudo -u postgres bash /tmp/lzs_pruefung/985_probelauf_800.sh entfernen   # danach wegräumen
#
# start: legt das Wegwerf-Schema lzs_import mit 001–011 an (ohne 004: keine Rollen),
# übernimmt mit 800 aus LTSS (luecken wie in der Integration: verwerfen) und vergleicht
# mit 810. Das Schema BLEIBT für eigene Abfragen stehen, bis "entfernen".
# LTSS wird nur gelesen; lzs_test und lzs werden nicht angefasst. HA schreibt nicht in
# lzs_import, es gibt also keine Live-Daten (Fall "Übernahme vor dem Umstieg").
# Platzbedarf grob: Rohdaten der letzten 10 Tage aus LTSS (unkomprimiert, bis 810 sie
# packt) plus Archiv – "pruefen" zeigt die Größen und den freien Platz.
set -u
DB=homeassistant
S=lzs_import
LUECKEN=verwerfen
D="$(cd "$(dirname "$0")" && pwd)"
LOG="/tmp/985_probelauf_$(date +%Y%m%d_%H%M%S).log"
q() { psql -d "$DB" -tAc "$1"; }

anzeigen() {
    echo "== Größen"
    psql -d "$DB" -c "SELECT h AS tabelle, pg_size_pretty(d.total_bytes) AS groesse
                      FROM unnest(ARRAY['public.ltss','public.ltss_15','public.ltss_60']) h,
                           LATERAL hypertable_detailed_size(h::regclass) d;"
    echo "   LTSS-Rohzeilen (10 Tage): $(q "SELECT count(*) FROM public.ltss")"
    echo "== Freier Platz (Datenverzeichnis)"
    df -h "$(q "SHOW data_directory")" | tail -n 1
    echo "== Schema $S vorhanden: $(q "SELECT count(*) FROM pg_namespace WHERE nspname = '$S'") (0 = nein)"
}

entfernen() {
    echo "== Entfernen: Jobs, Stufen, Schema $S über 978 (wartet bis 120 s auf laufende Jobs)"
    [ -f "$D/978_probe_entfernen.sql" ] || { echo "ABBRUCH: $D/978_probe_entfernen.sql fehlt"; return 1; }
    if psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/978_probe_entfernen.sql" 2>&1 | tee -a "$LOG" |
           grep -E "ENTFERNT|ABBRUCH|ERROR|FEHLER|Rest nach"; [ "${PIPESTATUS[0]}" = "0" ]; then
        echo "   Schema $S entfernt"
    else
        echo "   NICHT entfernt – Schema $S bleibt stehen. Später erneut: sudo -u postgres bash $0 entfernen"
        return 1
    fi
}

case "${1:-}" in
  pruefen)
    anzeigen ;;
  entfernen)
    entfernen; exit $? ;;
  start)
    if [ "$(q "SELECT count(*) FROM pg_namespace WHERE nspname = '$S'")" != "0" ]; then
        echo "ABBRUCH: Schema $S existiert schon – erst \"entfernen\"."; exit 1
    fi
    for f in 001_grundschema 002_stufen 003_abfrage 005_ausfall 006_aufraeumen_sicher \
             007_meldung_sicher 008_text_und_grenzen 009_zeitmittel 010_roh_behalten 011_kuerzen_utc \
             978_probe_entfernen 800_uebernahme_ltss 810_vergleich_ltss; do
        [ -f "$D/$f.sql" ] || { echo "ABBRUCH: $D/$f.sql fehlt"; exit 1; }
    done
    anzeigen
    echo "== Einspielen 001–011 in $S (Protokoll: $LOG)"
    for f in 001_grundschema 002_stufen 003_abfrage 005_ausfall 006_aufraeumen_sicher \
             007_meldung_sicher 008_text_und_grenzen 009_zeitmittel 010_roh_behalten 011_kuerzen_utc; do
        if ! psql -d "$DB" -q -v ON_ERROR_STOP=1 -v schema="$S" -f "$D/$f.sql" >>"$LOG" 2>&1; then
            echo "FEHLER bei $f.sql – letzte Zeilen:"; tail -n 15 "$LOG"
            echo "Schema bleibt zur Ansicht stehen; wegräumen mit: $0 entfernen"; exit 1
        fi
        echo "   $f ok"
    done
    echo "== 800 Übernahme (luecken=$LUECKEN), läuft tageweise mit Pausen – Fortschritt im Protokoll"
    START=$(date +%s)
    if ! psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -v luecken="$LUECKEN" -v pause=5 \
              -f "$D/800_uebernahme_ltss.sql" >>"$LOG" 2>&1; then
        echo "FEHLER in 800 – letzte Zeilen:"; tail -n 20 "$LOG"; exit 1
    fi
    echo "   800 ok nach $(( ($(date +%s) - START) / 60 )) min"
    echo "== 810 Vergleich"
    psql -d "$DB" -v ON_ERROR_STOP=1 -v schema="$S" -P pager=off -f "$D/810_vergleich_ltss.sql" 2>&1 | tee -a "$LOG"
    echo
    echo "Fertig. Schema $S bleibt stehen. Wegräumen: sudo -u postgres bash $0 entfernen"
    ;;
  *)
    echo "Aufruf: $0 pruefen | start | entfernen"; exit 1 ;;
esac
