#!/bin/bash
# =============================================================================
# pg_tls.sh – rollende TLS-Zertifikate für PostgreSQL auf dem db-server
#
# Aufbau:  eigene CA (200 Jahre)  →  aktives Zertifikat + Reserve-Zertifikat
#          Rotation alle ROTATE_DAYS Tage: Reserve rückt nach, wird geprüft,
#          erst danach wird das alte gelöscht und eine neue Reserve erzeugt.
#          Klappt die Prüfung nicht: zurück aufs alte, am nächsten Tag neu.
#
# Befehle (alle als root / mit sudo):
#   pruefen      nur anschauen, ändert nichts
#   einrichten   CA + Zertifikate anlegen, PostgreSQL umstellen, Cron + Startschutz
#   rotieren     täglich per Cron – rotiert nur, wenn fällig (oder mit --jetzt)
#   startcheck   läuft vor jedem PostgreSQL-Start, setzt bei Defekt die Reserve ein
#   status       zeigt den Stand und schreibt status.json fürs HA-Board
#
# 15.12.2026 (lzs 0.1.41): Rotation nur mit gesichertem aktivem Paar (sonst fehler_sicherung),
# Rückweg wird geprüft (fehler_rueckweg), Startschutz prüft erst unter der Sperre, fehlende Reserve
# hat eigene Zustände (ok_ohne_reserve, startschutz_ohne_reserve).
# 16.12.2026 (lzs 0.1.44): Die Servernamen (PG_TLS_SAN) werden bei "einrichten" gemerkt. Vorher galten sie
# nur für den Lauf, in dem sie gesetzt waren: Die tägliche Rotation per Cron erzeugte neue Reserven mit den
# Standardnamen – mit "Prüfen (CA + Name)" und einer IP in HA scheiterte dann die übernächste Rotation.
# =============================================================================
set -u

# ---------------------------------------------------------------- Einstellungen
PG_VER="${PG_VER:-17}"
PG_CLUSTER="${PG_CLUSTER:-main}"
PG_PORT="${PG_PORT:-5432}"
ROTATE_DAYS=10          # alle 10 Tage rollen
AKTIV_DAYS=60           # erstes aktives Zertifikat: 2 Monate
RESERVE_DAYS=120        # jede Reserve: 4 Monate
CA_DAYS=73000           # CA: ca. 200 Jahre
CN="db-server"
# Namen/Adressen, unter denen HA den Server erreicht (bei "Prüfen (CA + Name)" muss der in HA
# eingetragene Server hier stehen), z. B. PG_TLS_SAN="DNS:db-server,IP:192.168.1.10,IP:127.0.0.1"
SAN_STANDARD="DNS:db-server,IP:127.0.0.1"

TLS_DIR="${TLS_DIR:-/etc/postgresql/tls}"       # aktives Paar, für postgres lesbar
CA_DIR="${CA_DIR:-/root/pg-ca}"                 # CA-Schlüssel + Reserve, nur root
RES_DIR="$CA_DIR/reserve"
STATE_DIR="${STATE_DIR:-/var/lib/pg-tls}"       # Zähler, Zeitstempel, status.json
LOG="${LOG:-/var/log/pg_tls.log}"
CONF_D="${CONF_D:-/etc/postgresql/$PG_VER/$PG_CLUSTER/conf.d}"
CONF_FILE="$CONF_D/50-tls.conf"
UNIT="postgresql@${PG_VER}-${PG_CLUSTER}.service"
INSTALL_PATH="/usr/local/sbin/pg_tls.sh"
CRON_FILE="/etc/cron.d/pg_tls"
DROPIN_DIR="/etc/systemd/system/${UNIT}.d"
PG_RELOAD_CMD="${PG_RELOAD_CMD:-pg_ctlcluster $PG_VER $PG_CLUSTER reload}"
LOCK_FILE="${LOCK_FILE:-/run/lock/pg_tls.lock}"

# ---------------------------------------------------------------- Hilfsfunktionen
# Nur ein Lauf gleichzeitig (Cron, Hand, Startschutz). $1 = Wartezeit in Sekunden.
sperren() {
  exec 9>"$LOCK_FILE" || return 1
  flock -w "${1:-0}" 9
}

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG" >&2; }
now() { date +%s; }

state_get() { cat "$STATE_DIR/$1" 2>/dev/null || echo "${2:-}"; }
state_set() { mkdir -p "$STATE_DIR"; echo "$2" > "$STATE_DIR/$1"; }

fp()      { openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2; }
ablauf()  { openssl x509 -in "$1" -noout -enddate 2>/dev/null | cut -d= -f2; }
ablauf_epoch() { local d; d=$(ablauf "$1"); [ -n "$d" ] && date -d "$d" +%s || echo 0; }
nummer()  { openssl x509 -in "$1" -noout -subject 2>/dev/null | sed -n 's/.*OU *= *Zertifikat \([0-9]*\).*/\1/p'; }
# Servernamen eines Zertifikats im Format von PG_TLS_SAN ("DNS:x,IP:1.2.3.4"), leer wenn keine
san_aus() { openssl x509 -in "$1" -noout -ext subjectAltName 2>/dev/null | sed -n '2p' | sed 's/IP Address:/IP:/g; s/ //g'; }
# Servernamen für neue Zertifikate (0.1.44): ausdrücklich gesetzt > bei "einrichten" gemerkt >
# aus dem aktiven Zertifikat (Anlagen von vor 0.1.44) > Standard
san() {
  if [ -n "${PG_TLS_SAN:-}" ]; then echo "$PG_TLS_SAN"; return; fi
  local s; s=$(state_get san "")
  [ -n "$s" ] || s=$(san_aus "$TLS_DIR/server.crt")
  echo "${s:-$SAN_STANDARD}"
}

# Zertifikat + Schlüssel in Ordnung? (passen zusammen, von der CA, noch > 1 Tag gültig)
paar_ok() {
  local crt="$1" key="$2"
  [ -s "$crt" ] && [ -s "$key" ] || return 1
  openssl x509 -in "$crt" -noout -checkend 86400 >/dev/null 2>&1 || return 1
  openssl verify -CAfile "$CA_DIR/ca.crt" "$crt" >/dev/null 2>&1 || return 1
  local a b
  a=$(openssl x509 -in "$crt" -noout -pubkey 2>/dev/null | openssl sha256)
  b=$(openssl pkey -in "$key" -pubout 2>/dev/null | openssl sha256)
  [ -n "$a" ] && [ "$a" = "$b" ]
}

ca_ok() { [ -s "$CA_DIR/ca.key" ] && [ -s "$CA_DIR/ca.crt" ] && openssl x509 -in "$CA_DIR/ca.crt" -noout -checkend 86400 >/dev/null 2>&1; }

ca_anlegen() {
  if [ -s "$CA_DIR/ca.key" ]; then log "CA existiert bereits – wird nicht überschrieben"; return 0; fi
  install -d -m 700 "$CA_DIR"
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-384 -out "$CA_DIR/ca.key" 2>/dev/null || return 1
  chmod 600 "$CA_DIR/ca.key"
  openssl req -x509 -new -key "$CA_DIR/ca.key" -sha384 -days "$CA_DAYS" \
    -subj "/CN=db-server Heim-CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -out "$CA_DIR/ca.crt" 2>/dev/null || return 1
  log "CA angelegt, gültig bis $(ablauf "$CA_DIR/ca.crt")"
}

# neues Server-Paar in Verzeichnis $1 mit Laufzeit $2 Tagen
paar_erzeugen() {
  local dir="$1" days="$2" n tmp
  n=$(( $(state_get zaehler 0) + 1 ))
  tmp=$(mktemp -d) || return 1
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$tmp/server.key" 2>/dev/null &&
  openssl req -new -key "$tmp/server.key" -subj "/CN=$CN/OU=Zertifikat $n" -out "$tmp/server.csr" 2>/dev/null &&
  printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n' "$(san)" > "$tmp/ext" &&
  openssl x509 -req -in "$tmp/server.csr" -CA "$CA_DIR/ca.crt" -CAkey "$CA_DIR/ca.key" \
    -set_serial "0x$(openssl rand -hex 16)" -days "$days" -sha256 -extfile "$tmp/ext" \
    -out "$tmp/server.crt" 2>/dev/null || { rm -rf "$tmp"; return 1; }
  if ! paar_ok "$tmp/server.crt" "$tmp/server.key"; then rm -rf "$tmp"; return 1; fi
  if ! { install -d -m 700 "$dir" &&
          install -m 600 "$tmp/server.key" "$dir/server.key" &&
          install -m 644 "$tmp/server.crt" "$dir/server.crt" &&
          paar_ok "$dir/server.crt" "$dir/server.key"; }; then
    log "FEHLER: Zertifikat Nr. $n konnte nicht nach $dir geschrieben werden"
    rm -rf "$tmp"; return 1
  fi
  rm -rf "$tmp"
  state_set zaehler "$n"
  log "Zertifikat Nr. $n erzeugt ($days Tage, bis $(ablauf "$dir/server.crt")) → $dir"
}

# Paar aus $1 als aktives Zertifikat für PostgreSQL einsetzen
aktiv_setzen() {
  local src="$1"
  install -d -m 750 -o root -g postgres "$TLS_DIR" &&
  install -m 600 -o postgres -g postgres "$src/server.key" "$TLS_DIR/server.key.neu" &&
  install -m 644 -o postgres -g postgres "$src/server.crt" "$TLS_DIR/server.crt.neu" &&
  mv -f "$TLS_DIR/server.key.neu" "$TLS_DIR/server.key" &&
  mv -f "$TLS_DIR/server.crt.neu" "$TLS_DIR/server.crt" &&
  paar_ok "$TLS_DIR/server.crt" "$TLS_DIR/server.key"
}

pg_reload() { $PG_RELOAD_CMD >/dev/null 2>&1; }

# Welches Zertifikat liefert der laufende Server aus? Nur mit gültiger Kette gegen die CA.
server_fp() {
  timeout 15 openssl s_client -starttls postgres -connect "127.0.0.1:$PG_PORT" \
    -CAfile "$CA_DIR/ca.crt" -verify_return_error </dev/null 2>/dev/null \
    | openssl x509 -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2
}

# nach reload kurz warten und prüfen, ob das erwartete Zertifikat ausgeliefert wird
pruefe_ausgeliefert() {
  local soll="$1" ist i
  for i in 1 2 3 4 5; do
    sleep 2
    ist=$(server_fp)
    [ -n "$ist" ] && [ "$ist" = "$soll" ] && return 0
  done
  log "Prüfung: Server liefert '${ist:-nichts / Kette ungültig}', erwartet '$soll'"
  return 1
}

reserve_sicherstellen() {
  if paar_ok "$RES_DIR/server.crt" "$RES_DIR/server.key"; then return 0; fi
  log "Reserve fehlt oder ungültig – neue Reserve wird erzeugt"
  rm -rf "$RES_DIR"
  paar_erzeugen "$RES_DIR" "$RESERVE_DAYS"
}

status_schreiben() {
  local erg="$1" a_ablauf r_ablauf c_ablauf seit naechste
  mkdir -p "$STATE_DIR"; chmod 755 "$STATE_DIR"
  a_ablauf=$(ablauf_epoch "$TLS_DIR/server.crt")
  r_ablauf=$(ablauf_epoch "$RES_DIR/server.crt")
  c_ablauf=$(ablauf_epoch "$CA_DIR/ca.crt")
  seit=$(state_get aktiv_seit 0)
  naechste=$(( seit + ROTATE_DAYS*86400 ))
  state_set ergebnis "$erg"
  state_set letzter_versuch "$(now)"
  cat > "$STATE_DIR/status.json.neu" <<EOF
{"ergebnis":"$erg","letzter_versuch":$(now),"letzte_rotation":$(state_get letzte_rotation 0),"aktiv_nr":"$(nummer "$TLS_DIR/server.crt")","aktiv_seit":$seit,"aktiv_ablauf":$a_ablauf,"reserve_nr":"$(nummer "$RES_DIR/server.crt")","reserve_ablauf":$r_ablauf,"ca_ablauf":$c_ablauf,"naechste_rotation":$naechste,"fehlversuche":$(state_get fehlversuche 0),"rotationen":$(state_get rotationen 0)}
EOF
  chmod 644 "$STATE_DIR/status.json.neu"
  mv -f "$STATE_DIR/status.json.neu" "$STATE_DIR/status.json"
}

# ---------------------------------------------------------------- Befehle
cmd_pruefen() {
  local ok=1
  echo "== Prüflauf (ändert nichts) =="
  echo "-- Cluster:"; pg_lsclusters 2>/dev/null || { echo "pg_lsclusters fehlt"; ok=0; }
  echo "-- Konfig-Ordner $CONF_D:"; [ -d "$CONF_D" ] && echo "vorhanden" || { echo "FEHLT"; ok=0; }
  echo "-- include_dir in postgresql.conf:"
  grep -nE "^\s*include_dir" "/etc/postgresql/$PG_VER/$PG_CLUSTER/postgresql.conf" 2>/dev/null || { echo "KEIN include_dir aktiv"; ok=0; }
  echo "-- ssl-Zeilen in postgresql.auto.conf (sollten keine sein):"
  grep -n "ssl" "/var/lib/postgresql/$PG_VER/$PG_CLUSTER/postgresql.auto.conf" 2>/dev/null || echo "keine"
  echo "-- aktuelle ssl-Einstellungen:"
  sudo -u postgres psql -d homeassistant -P pager=off -Atc \
    "SELECT name||' = '||setting||'   ('||coalesce(sourcefile,'Standard')||')' FROM pg_settings WHERE name IN ('ssl','ssl_cert_file','ssl_key_file','ssl_ca_file','ssl_min_protocol_version') ORDER BY name;" 2>&1
  echo "-- OpenSSL:"; openssl version
  if timeout 5 openssl s_client -starttls postgres -connect 127.0.0.1:1 </dev/null 2>&1 | grep -qi "invalid value"; then
    echo "s_client kann starttls postgres: NEIN"; ok=0
  else
    echo "s_client kann starttls postgres: ja"
  fi
  echo "-- PostgreSQL liefert aktuell aus:"
  timeout 10 openssl s_client -starttls postgres -connect "127.0.0.1:$PG_PORT" </dev/null 2>/dev/null \
    | openssl x509 -noout -subject -enddate 2>/dev/null || echo "kein Zertifikat (ssl aus?)"
  echo "-- systemd-Unit $UNIT:"; systemctl cat "$UNIT" >/dev/null 2>&1 && echo "vorhanden" || { echo "FEHLT"; ok=0; }
  echo "-- bereits eingerichtet?"; [ -s "$CA_DIR/ca.key" ] && echo "CA vorhanden ($CA_DIR)" || echo "noch keine CA"
  echo
  [ $ok = 1 ] && echo "ERGEBNIS: alles da, einrichten kann laufen" || echo "ERGEBNIS: es fehlt etwas – bitte Ausgabe schicken"
  [ $ok = 1 ]
}

cmd_einrichten() {
  [ "$(id -u)" = 0 ] || { echo "bitte mit sudo starten"; exit 1; }
  cmd_pruefen >/dev/null 2>&1 || { echo "Prüflauf meldet Probleme – erst 'pruefen' ausführen und Ausgabe schicken"; exit 1; }
  sperren 30 || { echo "Ein anderer pg_tls-Lauf ist aktiv – später erneut versuchen"; exit 1; }
  log "=== Einrichtung startet ==="
  install -d -m 755 "$STATE_DIR"; touch "$LOG"; chmod 640 "$LOG"
  # 0.1.44: Servernamen merken, damit Cron-Rotationen dieselben Namen eintragen
  state_set san "$(san)"; log "Servernamen für alle Zertifikate: $(state_get san)"

  ca_anlegen || { log "FEHLER: CA konnte nicht angelegt werden"; exit 1; }

  # erstes aktives Paar + Reserve
  local tmp; tmp=$(mktemp -d)
  paar_erzeugen "$tmp/aktiv" "$AKTIV_DAYS" || { log "FEHLER: aktives Zertifikat"; exit 1; }
  reserve_sicherstellen || { log "FEHLER: Reserve"; exit 1; }

  # vorherige Dateien sichern (falls schon mal eingerichtet) – bei Fehlschlag zurück
  local tls_alt=""
  if [ -f "$TLS_DIR/server.crt" ]; then
    tls_alt="$STATE_DIR/tls_vor_einrichtung_$(date +%s)"
    cp -a "$TLS_DIR" "$tls_alt" || { log "FEHLER: bisherige Zertifikate nicht gesichert – Abbruch, nichts geändert"; exit 1; }
  fi
  aktiv_setzen "$tmp/aktiv" || {
    log "FEHLER: aktives Paar einsetzen"
    [ -n "$tls_alt" ] && aktiv_setzen "$tls_alt"
    exit 1; }
  local soll; soll=$(fp "$TLS_DIR/server.crt"); rm -rf "$tmp"

  # PostgreSQL auf die neuen Dateien zeigen lassen
  local conf_alt=""
  [ -f "$CONF_FILE" ] && { conf_alt=$(mktemp); cp "$CONF_FILE" "$conf_alt"; }
  cat > "$CONF_FILE" <<EOF
# rollende TLS-Zertifikate – verwaltet von $INSTALL_PATH, nicht von Hand ändern
ssl = on
ssl_cert_file = '$TLS_DIR/server.crt'
ssl_key_file = '$TLS_DIR/server.key'
EOF
  chmod 644 "$CONF_FILE"
  pg_reload
  if ! pruefe_ausgeliefert "$soll"; then
    log "FEHLER: PostgreSQL liefert das neue Zertifikat nicht aus – Konfiguration und Zertifikate werden zurückgenommen"
    if [ -n "$conf_alt" ]; then cp "$conf_alt" "$CONF_FILE"; else rm -f "$CONF_FILE"; fi
    if [ -n "$tls_alt" ]; then aktiv_setzen "$tls_alt" || log "WARNUNG: bisherige Zertifikate nicht zurückgespielt (Sicherung: $tls_alt)"; fi
    pg_reload
    exit 1
  fi
  [ -n "$conf_alt" ] && rm -f "$conf_alt"
  state_set aktiv_seit "$(now)"; state_set letzte_rotation "$(now)"; state_set fehlversuche 0
  log "PostgreSQL liefert Zertifikat Nr. $(nummer "$TLS_DIR/server.crt") aus – Kette gegen eigene CA geprüft"

  # Skript fest installieren, Cron + Startschutz
  if [ "$(readlink -f "$0")" != "$INSTALL_PATH" ]; then
    install -m 755 "$(readlink -f "$0")" "$INSTALL_PATH"
  fi
  cat > "$CRON_FILE" <<EOF
# rollende TLS-Zertifikate PostgreSQL: täglich prüfen, alle $ROTATE_DAYS Tage rotieren
15 4 * * * root $INSTALL_PATH rotieren >/dev/null 2>&1
EOF
  chmod 644 "$CRON_FILE"
  install -d -m 755 "$DROPIN_DIR"
  cat > "$DROPIN_DIR/tls-startcheck.conf" <<EOF
[Service]
# vor jedem Start: aktives Zertifikat prüfen, bei Defekt Reserve einsetzen (Fehler blockieren den Start nie)
ExecStartPre=-+$INSTALL_PATH startcheck
EOF
  systemctl daemon-reload
  status_schreiben ok
  log "=== Einrichtung fertig: Cron 04:15 täglich, Startschutz aktiv ==="
  cmd_status
}

cmd_rotieren() {
  local jetzt=0; [ "${1:-}" = "--jetzt" ] && jetzt=1
  sperren 0 || { log "Rotation übersprungen: ein anderer pg_tls-Lauf ist aktiv"; exit 0; }
  ca_ok || { log "FEHLER: CA fehlt oder abgelaufen – keine Rotation möglich"; status_schreiben fehler_ca; exit 1; }
  reserve_sicherstellen || { log "FEHLER: Reserve konnte nicht erzeugt werden"; status_schreiben fehler_reserve; exit 1; }

  local faellig=0 seit
  seit=$(state_get aktiv_seit 0)
  paar_ok "$TLS_DIR/server.crt" "$TLS_DIR/server.key" || { log "aktives Zertifikat ungültig – Rotation sofort"; faellig=1; }
  [ $(( $(now) - seit )) -ge $(( ROTATE_DAYS*86400 )) ] && faellig=1
  [ $jetzt = 1 ] && faellig=1
  if [ $faellig = 0 ]; then status_schreiben ok; exit 0; fi

  log "Rotation: Reserve Nr. $(nummer "$RES_DIR/server.crt") rückt nach (bisher aktiv: Nr. $(nummer "$TLS_DIR/server.crt"))"
  local vorher="$STATE_DIR/vorher"
  rm -rf "$vorher"; install -d -m 700 "$vorher"
  # 15.12.2026: Ohne Sicherung des aktiven Paares gibt es keinen Rückweg – dann nicht rotieren
  # (vorher wurde ein Fehler hier verschluckt; scheiterte danach der Reload, lagen auf der Platte und
  # im Server verschiedene Paare). Fehlt das aktive Paar ganz, gibt es nichts zu sichern.
  if [ -e "$TLS_DIR/server.crt" ] || [ -e "$TLS_DIR/server.key" ]; then
    if ! cp -a "$TLS_DIR/server.crt" "$TLS_DIR/server.key" "$vorher/" 2>/dev/null \
       || ! [ -s "$vorher/server.crt" ] || ! [ -s "$vorher/server.key" ]; then
      log "FEHLER: aktives Paar nicht gesichert – Rotation abgebrochen, nichts geändert"
      rm -rf "$vorher"
      state_set fehlversuche $(( $(state_get fehlversuche 0) + 1 ))
      status_schreiben fehler_sicherung
      exit 1
    fi
  fi

  local soll; soll=$(fp "$RES_DIR/server.crt")
  if aktiv_setzen "$RES_DIR" && pg_reload && pruefe_ausgeliefert "$soll"; then
    rm -rf "$vorher" "$RES_DIR"
    state_set aktiv_seit "$(now)"; state_set letzte_rotation "$(now)"; state_set fehlversuche 0
    state_set rotationen $(( $(state_get rotationen 0) + 1 ))
    if reserve_sicherstellen; then
      log "Rotation erfolgreich: aktiv Nr. $(nummer "$TLS_DIR/server.crt"), neue Reserve Nr. $(nummer "$RES_DIR/server.crt")"
      status_schreiben ok
    else
      # 15.12.2026: eigener Status – vorher "ok", obwohl der Startschutz keine Reserve mehr hatte
      log "WARNUNG: Rotation erfolgreich, aber keine neue Reserve – nächster Lauf versucht es erneut"
      status_schreiben ok_ohne_reserve
    fi
  else
    log "Rotation FEHLGESCHLAGEN – altes Zertifikat wird wieder eingesetzt, morgen neuer Versuch"
    local erg=fehler_rotation
    if [ -s "$vorher/server.crt" ]; then
      # 15.12.2026: Rückweg prüfen wie den Hinweg (vorher ungeprüft)
      local alt_fp; alt_fp=$(fp "$vorher/server.crt")
      if aktiv_setzen "$vorher" && pg_reload && pruefe_ausgeliefert "$alt_fp"; then
        log "Rückweg bestätigt: Server liefert wieder Nr. $(nummer "$TLS_DIR/server.crt")"
      else
        log "FEHLER: Rückweg NICHT bestätigt – Sicherung bleibt in $vorher, bitte 'status' prüfen"
        erg=fehler_rueckweg
      fi
    fi
    state_set fehlversuche $(( $(state_get fehlversuche 0) + 1 ))
    status_schreiben "$erg"
    exit 1
  fi
}

cmd_startcheck() {
  # läuft als root vor jedem PostgreSQL-Start – darf den Start niemals verhindern
  # 15.12.2026: erst die Sperre, dann prüfen – vorher wurde vor der Sperre geprüft: Eine gleichzeitige
  # Rotation konnte direkt danach tauschen, bzw. nach dem Warten wurde ein inzwischen repariertes Paar
  # trotzdem durch die Reserve ersetzt
  sperren 20 || log "Startschutz: Sperre nicht erhalten – arbeite trotzdem weiter (Start geht vor)"
  if paar_ok "$TLS_DIR/server.crt" "$TLS_DIR/server.key"; then
    if ! paar_ok "$RES_DIR/server.crt" "$RES_DIR/server.key"; then
      { ca_ok && reserve_sicherstellen; } || { log "Startschutz: aktives Zertifikat ok, aber keine Reserve"; status_schreiben ok_ohne_reserve; }
    fi
    exit 0
  fi
  log "Startschutz: aktives Zertifikat defekt/abgelaufen"
  if paar_ok "$RES_DIR/server.crt" "$RES_DIR/server.key"; then
    if aktiv_setzen "$RES_DIR"; then
      log "Startschutz: Reserve Nr. $(nummer "$TLS_DIR/server.crt") eingesetzt"
      # Reserve erst löschen, wenn sie nachweislich aktiv ist (vorher auch bei Fehlschlag gelöscht)
      rm -rf "$RES_DIR"; state_set aktiv_seit "$(now)"
      if ca_ok && reserve_sicherstellen; then status_schreiben startschutz_reserve
      else status_schreiben startschutz_ohne_reserve; fi
    else
      log "Startschutz: FEHLER – Reserve konnte nicht eingesetzt werden, Reserve bleibt erhalten"
      status_schreiben startschutz_fehler
    fi
  elif ca_ok; then
    local tmp; tmp=$(mktemp -d)
    if paar_erzeugen "$tmp/a" "$AKTIV_DAYS" && aktiv_setzen "$tmp/a"; then
      log "Startschutz: neues Zertifikat erzeugt und eingesetzt"
      state_set aktiv_seit "$(now)"
      if reserve_sicherstellen; then status_schreiben startschutz_neu
      else status_schreiben startschutz_ohne_reserve; fi
    else
      log "Startschutz: FEHLER – neues Zertifikat konnte nicht eingesetzt werden"
      status_schreiben startschutz_fehler
    fi
    rm -rf "$tmp"
  else
    log "Startschutz: weder Reserve noch CA brauchbar – PostgreSQL startet ggf. ohne gültiges Zertifikat"
    status_schreiben startschutz_fehler
  fi
  exit 0
}

cmd_status() {
  [ -f "$STATE_DIR/status.json" ] || status_schreiben unbekannt
  local seit a r c
  seit=$(state_get aktiv_seit 0)
  echo "Ergebnis letzter Lauf : $(state_get ergebnis -)"
  echo "Aktiv                 : Nr. $(nummer "$TLS_DIR/server.crt"), seit $(date -d "@$seit" '+%F %T'), gültig bis $(ablauf "$TLS_DIR/server.crt")"
  echo "Reserve               : Nr. $(nummer "$RES_DIR/server.crt"), gültig bis $(ablauf "$RES_DIR/server.crt")"
  echo "CA                    : gültig bis $(ablauf "$CA_DIR/ca.crt")"
  echo "Servernamen aktiv     : $(san_aus "$TLS_DIR/server.crt")"
  echo "Servernamen Reserve   : $(san_aus "$RES_DIR/server.crt")"
  echo "Servernamen künftig   : $(san)"
  echo "Nächste Rotation ab   : $(date -d "@$(( seit + ROTATE_DAYS*86400 ))" '+%F') (Cron täglich 04:15)"
  echo "Rotationen / Fehlvers.: $(state_get rotationen 0) / $(state_get fehlversuche 0)"
  echo "Server liefert aus    : $(server_fp | cut -c1-23)…  (leer = Kette ungültig)"
}

# Für Tests: nur die Funktionen laden (source pg_tls.sh), nichts ausführen
if [ "${BASH_SOURCE[0]}" != "$0" ]; then return 0 2>/dev/null; fi

case "${1:-}" in
  pruefen)    cmd_pruefen ;;
  einrichten) cmd_einrichten ;;
  rotieren)   shift; cmd_rotieren "${1:-}" ;;
  startcheck) cmd_startcheck ;;
  status)     cmd_status ;;
  *) echo "Benutzung: $0 pruefen|einrichten|rotieren [--jetzt]|startcheck|status"; exit 2 ;;
esac
