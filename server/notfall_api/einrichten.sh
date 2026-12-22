#!/bin/bash
# lzs Notfall-API auf dem db-server einrichten (als root: sudo bash einrichten.sh)
# Kann gefahrlos mehrfach laufen. Ändert nichts an den Datenbanken – dafür ist SQL 880 da.
#   1. Paket python3-psycopg2   2. Systembenutzer lzs_notfall_api (gleicher Name wie die DB-Rolle)
#   3. Programm nach /opt/lzs-notfall-api, Einstellungen nach /etc/lzs-notfall-api (bleiben, wenn vorhanden)
#   4. HTTPS-Zertifikat aus deiner CA (/root/pg-ca), falls noch keins da ist
#   5. Dienst lzs-notfall-api starten   6. Anmeldung an jede Quelle prüfen
set -u
cd "$(dirname "$0")"
ZIEL=/opt/lzs-notfall-api
CONF=/etc/lzs-notfall-api
CA_DIR=${CA_DIR:-/root/pg-ca}
TAGE=825
# Namen/Adressen der Seite im Zertifikat, z. B. API_SAN="DNS:db-server,IP:192.168.1.10"
SAN=${API_SAN:-"DNS:$(hostname),IP:$(hostname -I | awk '{print $1}'),IP:127.0.0.1"}

[ "$(id -u)" = 0 ] || { echo "Bitte mit sudo starten"; exit 1; }

echo "== 1. psycopg2"
/usr/bin/python3 -c "import psycopg2" 2>/dev/null || apt-get install -y python3-psycopg2 || exit 1

echo "== 2. Benutzer"
id lzs_notfall_api >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin lzs_notfall_api || exit 1

echo "== 3. Programm und Einstellungen"
install -d -m 755 "$ZIEL" && install -m 644 lzs_notfall_api.py "$ZIEL/" || exit 1
install -d -m 750 -g lzs_notfall_api "$CONF"
if [ ! -e "$CONF/notfall.ini" ]; then
    install -m 640 -g lzs_notfall_api notfall.ini.beispiel "$CONF/notfall.ini"
    echo "   $CONF/notfall.ini angelegt"
else
    echo "   $CONF/notfall.ini bleibt wie sie ist"
fi

echo "== 4. HTTPS"
if [ -s "$CONF/tls/api.crt" ]; then
    echo "   Zertifikat vorhanden, gültig bis $(openssl x509 -in "$CONF/tls/api.crt" -noout -enddate | cut -d= -f2)"
elif [ -s "$CA_DIR/ca.key" ] && [ -s "$CA_DIR/ca.crt" ]; then
    install -d -m 750 -g lzs_notfall_api "$CONF/tls"
    tmp=$(mktemp -d)
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$tmp/api.key" 2>/dev/null &&
    openssl req -new -key "$tmp/api.key" -subj "/CN=db-server/OU=lzs Notfall-API" -out "$tmp/api.csr" 2>/dev/null &&
    printf "subjectAltName=%s\nextendedKeyUsage=serverAuth\nkeyUsage=digitalSignature\n" "$SAN" > "$tmp/ext" &&
    openssl x509 -req -in "$tmp/api.csr" -CA "$CA_DIR/ca.crt" -CAkey "$CA_DIR/ca.key" -CAcreateserial \
        -days "$TAGE" -sha256 -extfile "$tmp/ext" -out "$tmp/api.crt" 2>/dev/null &&
    openssl verify -CAfile "$CA_DIR/ca.crt" "$tmp/api.crt" >/dev/null || { echo "   Zertifikat fehlgeschlagen"; rm -rf "$tmp"; exit 1; }
    install -m 644 "$tmp/api.crt" "$CONF/tls/api.crt"
    install -m 640 -g lzs_notfall_api "$tmp/api.key" "$CONF/tls/api.key"
    rm -rf "$tmp"
    echo "   Zertifikat aus deiner CA angelegt, gültig $TAGE Tage"
else
    echo "   Keine CA unter $CA_DIR – HTTPS aus. In $CONF/notfall.ini zertifikat/schluessel leeren oder eintragen."
    sed -i 's#^zertifikat = .*#zertifikat =#; s#^schluessel = .*#schluessel =#' "$CONF/notfall.ini"
fi

echo "== 5. Dienst"
install -m 644 lzs-notfall-api.service /etc/systemd/system/lzs-notfall-api.service
systemctl daemon-reload
runuser -u lzs_notfall_api -- /usr/bin/python3 "$ZIEL/lzs_notfall_api.py" "$CONF/notfall.ini" --pruefen || exit 1
systemctl enable --now lzs-notfall-api >/dev/null && systemctl restart lzs-notfall-api
sleep 1
systemctl --no-pager --lines=3 status lzs-notfall-api | head -5

echo "== 6. Anmeldung an die Quellen (f = gesperrt, t = frei)"
/usr/bin/python3 - "$CONF/notfall.ini" <<'PY'
import configparser, subprocess, sys
c = configparser.ConfigParser(interpolation=None); c.read(sys.argv[1], encoding="utf-8")
for s in c.sections():
    if not s.startswith("quelle "):
        continue
    db, schema = c[s]["datenbank"], c[s]["schema"]
    r = subprocess.run(["runuser", "-u", "lzs_notfall_api", "--", "psql", "-X", "-A", "-t", "-d", db, "-P", "pager=off",
                        "-c", f'SELECT frei FROM "{schema}_notfall".notfall_status()'], capture_output=True, text=True)
    print(f"   {s[7:]:8} {db}/{schema}_notfall: " + (r.stdout.strip() or ("FEHLER " + r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "?")))
PY
schema=$(grep -E '^(zertifikat) *= *\S' "$CONF/notfall.ini" >/dev/null && echo https || echo http)
port=$(sed -n 's/^port *= *//p' "$CONF/notfall.ini" | head -1)
echo
echo "Fertig. Seite: $schema://$(hostname -I | awk '{print $1}'):${port:-8765}/"
[ "$schema" = https ] && echo "Damit der Browser nicht warnt: $CA_DIR/ca.crt einmal in Windows als vertrauenswürdige Stammzertifizierungsstelle importieren."
