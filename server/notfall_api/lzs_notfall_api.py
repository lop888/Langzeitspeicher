#!/usr/bin/env python3
"""lzs Notfall-API – Werte aus dem Langzeitspeicher abfragen, wenn Home Assistant nicht läuft.

Eine Seite im Browser: Entität suchen, aktueller Wert, auf Knopfdruck Verlauf (Stunde, Tag, Woche,
Monat, von–bis) als Graph. Lücken bleiben Lücken.

Sicherheit und Last:
  * Jede Quelle (Beta, stabil) ist die Datenbank, in die die zugehörige Integration schreibt. Die
    Integration gibt die API frei (Konfigurieren › Notfall-API); Standard ist gesperrt.
  * Gelesen wird nur über die Funktionen aus SQL 880 im Schema "<schema>_notfall". Jede prüft
    zuerst die Sperre in der Datenbank und bricht sonst mit "Abfrage gesperrt" ab. Die Rolle
    lzs_notfall_api sieht das lzs-Schema selbst nicht.
  * Ohne Aufruf passiert nichts: keine offene Verbindung, kein Nachfragen im Hintergrund. Je Abruf
    eine kurze Verbindung über den lokalen Socket, eine Funktion, wieder zu.
  * Nur aus den Netzen unter "erlaubt"; HTTPS, wenn Zertifikat und Schlüssel eingetragen sind.

Braucht nur Python 3.11+ und psycopg2 (Debian: apt install python3-psycopg2).

    python3 lzs_notfall_api.py /etc/lzs-notfall-api/notfall.ini
"""

from __future__ import annotations

import configparser
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import re
import ssl
import sys
import threading
from urllib.parse import parse_qs, urlsplit

VERSION = "0.1.61"
_LOG = logging.getLogger("lzs_notfall_api")
_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,54}$")
_ENTITAET_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[^\s]{1,200}$")
# 0.1.61: Die Rolle lässt höchstens 5 Verbindungen zu (SQL 880). Mehr Abrufe gleichzeitig warten kurz, statt
# „Datenbank nicht erreichbar“ zu melden.
_PLAETZE = threading.BoundedSemaphore(4)
_PLATZ_WARTEN_S = 20
ZEITRAEUME = {"stunde": timedelta(hours=1), "tag": timedelta(days=1), "woche": timedelta(days=7),
              "monat": timedelta(days=30), "jahr": timedelta(days=365)}


class Gesperrt(Exception):
    """Die Datenbank meldet LZ001: Abfrage gesperrt."""


class Nicht(Exception):
    """Datenbank nicht erreichbar oder anderer Fehler."""


class Fehlt(Nicht):
    """SQL 880 ist in dieser Quelle nicht (vollständig) eingespielt."""


# ---------------------------------------------------------------- Einstellungen

class Quelle:
    def __init__(self, kennung: str, name: str, datenbank: str, schema: str) -> None:
        if not _NAME_RE.match(kennung) or not _NAME_RE.match(schema):
            raise ValueError(f"Quelle {kennung!r}: Name oder Schema ungültig (nur a–z, 0–9, _)")
        if not re.match(r"^[A-Za-z0-9_\-]{1,63}$", datenbank):
            raise ValueError(f"Quelle {kennung!r}: Datenbank-Name ungültig")
        self.kennung, self.name, self.datenbank, self.schema = kennung, name, datenbank, schema
        self.nschema = schema + "_notfall"


class Einstellungen:
    def __init__(self, pfad: str) -> None:
        c = configparser.ConfigParser(interpolation=None)
        if not c.read(pfad, encoding="utf-8"):
            raise SystemExit(f"Einstellungen nicht lesbar: {pfad}")
        s = c["server"] if c.has_section("server") else {}
        self.adresse = s.get("adresse", "0.0.0.0")
        self.port = int(s.get("port", "8765"))
        self.erlaubt = [ipaddress.ip_network(n.strip(), strict=False)
                        for n in s.get("erlaubt", "127.0.0.0/8, ::1/128").split(",") if n.strip()]
        self.zertifikat = (s.get("zertifikat") or "").strip()
        self.schluessel = (s.get("schluessel") or "").strip()
        self.db_host = s.get("db_host", "/var/run/postgresql")
        self.db_port = int(s.get("db_port", "5432"))
        self.db_rolle = s.get("db_rolle", "lzs_notfall_api")
        self.quellen: dict[str, Quelle] = {}
        for abschnitt in c.sections():
            if abschnitt.startswith("quelle "):
                k = abschnitt[len("quelle "):].strip()
                q = c[abschnitt]
                self.quellen[k] = Quelle(k, q.get("name", k), q["datenbank"], q["schema"])
        if not self.quellen:
            raise SystemExit("Keine Quelle eingetragen ([quelle beta] / [quelle stabil])")

    def erlaubt_fuer(self, adresse: str) -> bool:
        try:
            ip = ipaddress.ip_address(adresse.split("%")[0])
        except ValueError:
            return False
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return any(ip in netz for netz in self.erlaubt)


# ---------------------------------------------------------------- Datenbank

def _abfrage(e: Einstellungen, q: Quelle, sql: str, args: tuple) -> list[tuple]:
    """Eine Verbindung, eine Funktion, zu. Nur lesend."""
    if not _PLAETZE.acquire(timeout=_PLATZ_WARTEN_S):
        raise Nicht("Gerade laufen zu viele Abfragen, bitte noch einmal versuchen")
    try:
        return _abfrage_ausfuehren(e, q, sql, args)
    finally:
        _PLAETZE.release()


def _abfrage_ausfuehren(e: Einstellungen, q: Quelle, sql: str, args: tuple) -> list[tuple]:
    import psycopg2  # noqa: PLC0415 – erst hier, damit --pruefen ohne psycopg2 läuft

    try:
        conn = psycopg2.connect(host=e.db_host, port=e.db_port, dbname=q.datenbank, user=e.db_rolle,
                                connect_timeout=5, application_name="lzs_notfall_api")
    except psycopg2.Error as err:
        raise Nicht(f"Datenbank {q.datenbank} nicht erreichbar: {str(err).strip()}") from err
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()
    except psycopg2.Error as err:
        code = getattr(err, "pgcode", None)
        if code == "LZ001":
            raise Gesperrt(str(getattr(err.diag, "message_hint", None) or "")) from err
        if code in ("3F000", "42883", "42501"):   # Schema/Funktion fehlt, keine Rechte
            raise Fehlt(f"{q.name}: SQL 880 ist in {q.datenbank}/{q.schema} nicht (vollständig) eingespielt "
                        "– die Quelle bleibt gesperrt") from err
        text = (getattr(err.diag, "message_primary", None) or str(err)).strip()
        raise Nicht(f"{q.name}: {text}") from err
    finally:
        conn.close()


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat() if t is not None else None


def _zeit(text: str) -> datetime:
    t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("Zeit ohne Zeitzone")
    try:
        return t.astimezone(UTC)
    except OverflowError as err:   # 0.1.61: Jahr 1 oder 9999 mit Verschiebung – eine falsche Angabe, kein Fehler hier
        raise ValueError("Zeit außerhalb des Bereichs") from err


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "lzs-notfall-api/" + VERSION
    sys_version = ""
    timeout = 20
    e: Einstellungen  # wird beim Start gesetzt

    def log_message(self, fmt: str, *args) -> None:  # nur Fehler ins Journal
        return

    def _senden(self, status: int, inhalt: bytes, art: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", art)
        self.send_header("Content-Length", str(len(inhalt)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(inhalt)

    def _json(self, status: int, daten) -> None:
        self._senden(status, json.dumps(daten, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"fehler": "nur lesen"})

    do_PUT = do_DELETE = do_PATCH = do_POST  # noqa: N815

    def do_GET(self) -> None:  # noqa: N802
        if not self.e.erlaubt_fuer(self.client_address[0]):
            self._json(HTTPStatus.FORBIDDEN, {"fehler": "Zugriff aus diesem Netz nicht erlaubt"})
            return
        teile = urlsplit(self.path)
        if len(self.path) > 2000:
            self._json(HTTPStatus.REQUEST_URI_TOO_LONG, {"fehler": "Anfrage zu lang"})
            return
        try:
            # 0.1.61: im try – zu viele Felder beendeten die Verbindung ohne Antwort
            p = {k: v[0] for k, v in parse_qs(teile.query, max_num_fields=10).items()}
            if teile.path in ("/", "/index.html"):
                self._senden(200, SEITE.encode("utf-8"), "text/html; charset=utf-8")
            elif teile.path == "/app.js":
                self._senden(200, SKRIPT.encode("utf-8"), "text/javascript; charset=utf-8")
            elif teile.path == "/app.css":
                self._senden(200, STIL.encode("utf-8"), "text/css; charset=utf-8")
            elif teile.path == "/api/quellen":
                self._json(200, self._quellen())
            elif teile.path == "/api/suche":
                self._json(200, self._suche(p))
            elif teile.path == "/api/wert":
                self._json(200, self._wert(p))
            elif teile.path == "/api/verlauf":
                self._json(200, self._verlauf(p))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"fehler": "gibt es nicht"})
        except Gesperrt as err:
            self._json(HTTPStatus.LOCKED, {"gesperrt": True, "fehler": "Abfrage gesperrt", "hinweis": str(err)})
        except ValueError as err:
            self._json(HTTPStatus.BAD_REQUEST, {"fehler": str(err)})
        except Nicht as err:
            _LOG.warning("%s", err)
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"fehler": str(err)})
        except Exception as err:  # noqa: BLE001
            _LOG.exception("Unerwarteter Fehler bei %s", teile.path)
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"fehler": f"{type(err).__name__}"})

    # -------------------------------------------------- Endpunkte

    def _quelle(self, p: dict) -> Quelle:
        q = self.e.quellen.get(p.get("quelle", ""))
        if q is None:
            raise ValueError("Unbekannte Quelle")
        return q

    @staticmethod
    def _entitaet(p: dict) -> str:
        eid = (p.get("eid") or "").strip()
        if not _ENTITAET_RE.match(eid):
            raise ValueError("Entität ungültig")
        return eid

    def _quellen(self) -> list[dict]:
        aus = []
        for q in self.e.quellen.values():
            # zustand: frei | gesperrt | sql_fehlt (880 nicht eingespielt) | nicht_erreichbar (Datenbank weg)
            d = {"kennung": q.kennung, "name": q.name, "frei": False, "seit": None, "fehler": None,
                 "zustand": "gesperrt"}
            try:
                frei, seit, _von = _abfrage(self.e, q, f'SELECT * FROM "{q.nschema}".notfall_status()', ())[0]
                d.update(frei=bool(frei), seit=_iso(seit), zustand="frei" if frei else "gesperrt")
            except (Nicht, Gesperrt) as err:
                d["fehler"] = str(err) or "nicht erreichbar"
                d["zustand"] = "sql_fehlt" if isinstance(err, Fehlt) else "nicht_erreichbar"
            aus.append(d)
        return aus

    def _suche(self, p: dict) -> list[dict]:
        q = self._quelle(p)
        text = (p.get("q") or "").strip()[:100]
        if len(text) < 3:
            return []          # ohne Datenbank
        zeilen = _abfrage(self.e, q, f'SELECT * FROM "{q.nschema}".notfall_suche(%s, 20)', (text,))
        return [{"entity_id": z[0], "einheit": z[1]} for z in zeilen]

    def _wert(self, p: dict) -> dict:
        q = self._quelle(p)
        zeilen = _abfrage(self.e, q, f'SELECT * FROM "{q.nschema}".notfall_wert(%s)', (self._entitaet(p),))
        if not zeilen:
            raise ValueError("Entität nicht im Langzeitspeicher")
        eid, einheit, zeit, wert, text, ausfall = zeilen[0]
        return {"entity_id": eid, "einheit": einheit, "zeit": _iso(zeit), "wert": wert, "text": text,
                "ausfall_seit": _iso(ausfall)}

    def _verlauf(self, p: dict) -> dict:
        q = self._quelle(p)
        eid = self._entitaet(p)
        jetzt = datetime.now(UTC)
        if p.get("zeitraum") in ZEITRAEUME:
            von, bis = jetzt - ZEITRAEUME[p["zeitraum"]], jetzt
        else:
            try:
                von, bis = _zeit(p.get("von", "")), _zeit(p.get("bis", ""))
            except ValueError as err:
                raise ValueError("Zeitraum: von und bis mit Zeitzone angeben") from err
            if bis <= von:
                raise ValueError("Zeitraum leer: bis liegt nicht nach von")
        zeilen = _abfrage(self.e, q, f'SELECT * FROM "{q.nschema}".notfall_verlauf(%s, %s, %s)', (eid, von, bis))
        return {"entity_id": eid, "von": _iso(von), "bis": _iso(min(bis, jetzt)),
                "punkte": [[_iso(z), w, t, s] for z, w, t, s in zeilen]}


# ---------------------------------------------------------------- Start

class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        """Abgebrochene Verbindungen und Klartext an den HTTPS-Port: eine Zeile statt Traceback."""
        err = sys.exc_info()[1]
        if isinstance(err, (ssl.SSLError, ConnectionError, TimeoutError)):
            _LOG.info("Verbindung von %s abgebrochen: %s", client_address[0], type(err).__name__)
            return
        super().handle_error(request, client_address)


def server_bauen(e: Einstellungen) -> ThreadingHTTPServer:
    Handler.e = e
    klasse = _Server
    if ":" in e.adresse:
        import socket  # noqa: PLC0415

        class V6(_Server):
            address_family = socket.AF_INET6
        klasse = V6
    httpd = klasse((e.adresse, e.port), Handler)
    httpd.daemon_threads = True
    if e.zertifikat and e.schluessel:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(e.zertifikat, e.schluessel)
        # Handshake erst im Arbeits-Thread: ein langsamer Client hält den Rest nicht auf
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
    return httpd


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    pfad = argv[1] if len(argv) > 1 and not argv[1].startswith("-") else "/etc/lzs-notfall-api/notfall.ini"
    e = Einstellungen(pfad)
    if "--pruefen" in argv:
        for q in e.quellen.values():
            print(f"Quelle {q.kennung}: {q.name} – Datenbank {q.datenbank}, Schema {q.nschema}")
        print(f"Adresse {e.adresse}:{e.port}, {'HTTPS' if e.zertifikat else 'HTTP'}, erlaubt: "
              + ", ".join(map(str, e.erlaubt)))
        return 0
    httpd = server_bauen(e)
    _LOG.info("lzs Notfall-API %s auf %s:%s (%s), Quellen: %s", VERSION, e.adresse, e.port,
              "HTTPS" if e.zertifikat else "HTTP", ", ".join(e.quellen))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


# ---------------------------------------------------------------- Seite

SEITE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>lzs Notfall-Abfrage</title>
<link rel="stylesheet" href="app.css">
<script src="app.js" defer></script>
</head>
<body>
<header>
  <div class="titel"><h1>Notfall-Abfrage</h1><span class="unter">Langzeitspeicher · liest direkt aus der Datenbank</span></div>
  <nav id="quellen" aria-label="Quelle"></nav>
</header>
<main>
  <div id="sperre" class="sperre" hidden>
    <strong>Abfrage gesperrt.</strong>
    <span>Freigeben in Home Assistant: Langzeitspeicher › Konfigurieren › Notfall-API.</span>
  </div>
  <div id="meldung" class="meldung" hidden></div>
  <section class="suche">
    <label for="eingabe">Entität</label>
    <input id="eingabe" type="search" autocomplete="off" spellcheck="false"
           placeholder="mindestens 3 Zeichen, z. B. gas zaehler" maxlength="100">
    <ul id="vorschlaege" role="listbox" hidden></ul>
  </section>
  <section id="wertbox" class="wertbox" hidden>
    <div class="eid" id="w_eid"></div>
    <div class="zahl"><span id="w_wert"></span><span class="einheit" id="w_einheit"></span></div>
    <div class="zeit" id="w_zeit"></div>
    <div class="ausfall" id="w_ausfall" hidden></div>
  </section>
  <section id="verlaufbox" hidden>
    <div class="knoepfe" role="group" aria-label="Zeitraum">
      <button data-z="stunde">Stunde</button><button data-z="tag">Tag</button><button data-z="woche">Woche</button><button data-z="monat">Monat</button><button data-z="jahr">Jahr</button><button data-z="frei">von – bis</button>
    </div>
    <div id="frei" class="frei" hidden>
      <label>von <input type="datetime-local" id="von"></label>
      <label>bis <input type="datetime-local" id="bis"></label>
      <button id="abrufen" class="haupt">Abrufen</button>
    </div>
    <div id="graphbox" class="graphbox" hidden>
      <div class="kopf"><span id="g_titel"></span><span id="g_info" class="info"></span></div>
      <div class="flaeche"><canvas id="graph"></canvas><div id="tipp" class="tipp" hidden></div></div>
      <div class="legende"><span class="l-wert">Wert</span><span class="l-ausfall">Ausfall</span><span class="l-leer">keine Daten</span><span class="l-teil">teilweise Lücken</span></div>
      <div id="g_stat" class="stat"></div>
      <table id="g_text" class="texte" hidden><thead><tr><th>Zeit</th><th>Wert</th></tr></thead><tbody></tbody></table>
    </div>
  </section>
</main>
<footer>Daten werden nur auf Knopfdruck gelesen. Lücken bleiben Lücken.</footer>
</body>
</html>
"""

STIL = """
:root{--grund:#f4f6f8;--flaeche:#ffffff;--text:#16202a;--leise:#5b6875;--rand:#d9dee4;--akzent:#1f6feb;
--akzent-text:#ffffff;--linie:#1f6feb;--ausfall:rgba(207,34,46,.16);--ausfall-rand:#cf222e;--leer:rgba(91,104,117,.10);
--teil:#bf8700;--gut:#1a7f37;--schlecht:#cf222e;--schatten:0 1px 2px rgba(0,0,0,.06),0 4px 14px rgba(0,0,0,.05)}
@media (prefers-color-scheme:dark){:root{--grund:#0e1116;--flaeche:#161b22;--text:#e6edf3;--leise:#8d96a0;
--rand:#30363d;--akzent:#4493f8;--akzent-text:#0e1116;--linie:#58a6ff;--ausfall:rgba(248,81,73,.20);
--ausfall-rand:#f85149;--leer:rgba(141,150,160,.12);--teil:#d29922;--gut:#3fb950;--schlecht:#f85149;--schatten:none}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--grund);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;padding:14px 20px;
background:var(--flaeche);border-bottom:1px solid var(--rand)}
h1{font-size:18px;margin:0}.unter{color:var(--leise);font-size:13px;margin-left:10px}
nav{display:flex;gap:8px;flex-wrap:wrap}
.quelle{display:flex;align-items:center;gap:8px;border:1px solid var(--rand);background:var(--grund);color:var(--text);
border-radius:999px;padding:6px 12px;cursor:pointer;font:inherit}
.quelle[aria-pressed=true]{background:var(--flaeche);color:var(--text);border-color:var(--akzent);box-shadow:0 0 0 1px var(--akzent) inset}
.punkt{width:9px;height:9px;border-radius:50%;background:var(--leise)}.punkt.frei{background:var(--gut)}.punkt.zu{background:var(--schlecht)}
.quelle small{color:var(--leise)}
main{max-width:980px;margin:0 auto;padding:20px 16px 40px}
.sperre,.meldung{border-radius:10px;padding:12px 14px;margin-bottom:16px;display:flex;gap:8px;flex-wrap:wrap}
.sperre{background:var(--ausfall);border:1px solid var(--ausfall-rand)}.meldung{background:var(--leer);border:1px solid var(--rand)}
.suche{position:relative;margin-bottom:16px}
.suche label{display:block;font-size:13px;color:var(--leise);margin-bottom:4px}
input[type=search],input[type=datetime-local]{width:100%;font:inherit;color:var(--text);background:var(--flaeche);
border:1px solid var(--rand);border-radius:10px;padding:11px 13px}
input:focus,button:focus-visible{outline:2px solid var(--akzent);outline-offset:1px}
#vorschlaege{position:absolute;z-index:5;left:0;right:0;margin:4px 0 0;padding:4px;list-style:none;background:var(--flaeche);
border:1px solid var(--rand);border-radius:10px;box-shadow:var(--schatten);max-height:320px;overflow:auto}
#vorschlaege li{padding:8px 10px;border-radius:7px;cursor:pointer;display:flex;justify-content:space-between;gap:10px}
#vorschlaege li[aria-selected=true],#vorschlaege li:hover{background:var(--grund)}
#vorschlaege li small{color:var(--leise)}
.wertbox,.graphbox{background:var(--flaeche);border:1px solid var(--rand);border-radius:12px;padding:16px 18px;
box-shadow:var(--schatten);margin-bottom:16px}
.eid{color:var(--leise);font-size:13px;word-break:break-all}
.zahl{font-size:40px;font-weight:650;letter-spacing:-.5px;font-variant-numeric:tabular-nums;margin:2px 0}
.einheit{font-size:20px;font-weight:500;color:var(--leise);margin-left:6px}
.zeit{color:var(--leise);font-size:13px}.ausfall{color:var(--schlecht);font-weight:600;margin-top:6px}
.knoepfe{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
button{font:inherit;color:var(--text);background:var(--flaeche);border:1px solid var(--rand);border-radius:8px;padding:7px 13px;cursor:pointer}
button[aria-pressed=true],button.haupt{background:var(--akzent);border-color:var(--akzent);color:var(--akzent-text)}
button:disabled{opacity:.55;cursor:progress}
.frei{display:grid;grid-template-columns:1fr 1fr auto;gap:8px;align-items:end;margin-bottom:12px}
.frei label{font-size:13px;color:var(--leise)}
.kopf{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px;font-weight:600}
.info{color:var(--leise);font-weight:400;font-size:13px}
.flaeche{position:relative;height:300px}canvas{width:100%;height:100%;display:block}
.tipp{position:absolute;pointer-events:none;background:var(--flaeche);border:1px solid var(--rand);border-radius:8px;
padding:6px 9px;font-size:13px;box-shadow:var(--schatten);white-space:nowrap}
.legende{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--leise);margin-top:8px}
.legende span::before{content:"";display:inline-block;width:14px;height:10px;margin-right:5px;vertical-align:-1px;border-radius:2px}
.l-wert::before{background:var(--linie);height:3px!important;vertical-align:3px!important}
.l-ausfall::before{background:var(--ausfall);border:1px solid var(--ausfall-rand)}.l-leer::before{background:var(--leer);border:1px dashed var(--leise)}
.l-teil::before{background:var(--teil);width:8px!important;height:8px!important;border-radius:50%!important}
.stat{display:flex;gap:18px;flex-wrap:wrap;margin-top:10px;font-size:13px;color:var(--leise)}.stat b{color:var(--text);font-variant-numeric:tabular-nums}
.texte{width:100%;border-collapse:collapse;margin-top:10px;font-size:14px}.texte td,.texte th{text-align:left;padding:5px 6px;border-bottom:1px solid var(--rand)}
footer{text-align:center;color:var(--leise);font-size:12px;padding:0 16px 24px}
@media (max-width:620px){.frei{grid-template-columns:1fr}.zahl{font-size:32px}.unter{display:block;margin:2px 0 0}.flaeche{height:240px}}
"""

SKRIPT = r"""
"use strict";
const $ = (id) => document.getElementById(id);
const Z = new Intl.DateTimeFormat("de-DE", {dateStyle: "medium", timeStyle: "medium"});
const ZK = new Intl.DateTimeFormat("de-DE", {day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"});
const ZT = new Intl.DateTimeFormat("de-DE", {day: "2-digit", month: "2-digit", year: "2-digit"});
const ZH = new Intl.DateTimeFormat("de-DE", {hour: "2-digit", minute: "2-digit"});
// Ohne n: bis zu 3 Nachkommastellen. Mit n: genau n – im Graph richtet sich n nach der Spanne (siehe skala).
const zahl = (w, n) => w == null ? "–" : w.toLocaleString("de-DE", n == null ? {maximumFractionDigits: 3}
  : {minimumFractionDigits: n, maximumFractionDigits: n});
const ZUSTAND = {frei: "frei", gesperrt: "gesperrt", sql_fehlt: "SQL 880 fehlt", nicht_erreichbar: "nicht erreichbar"};
let quelle = null, gewaehlt = null, einheit = "", daten = null, zuletzt = null, laufnr = 0;

async function holen(pfad) {
  // 0.1.58: Eine Antwort zur vorigen Wahl (andere Quelle, andere Entität) ändert Sperre und Meldung nicht mehr
  const auftrag = laufnr;
  const r = await fetch(pfad, {cache: "no-store"});
  let d = null;
  try { d = await r.json(); } catch (_) { /* leer */ }
  const gilt = auftrag === laufnr;
  if (r.status === 423) { if (gilt) sperre(true); throw new Error("gesperrt"); }
  if (!r.ok) { if (gilt) meldung((d && d.fehler) || ("Fehler " + r.status)); throw new Error("fehler"); }
  if (gilt) { sperre(false); meldung(null); }
  return d;
}
function sperre(an) { $("sperre").hidden = !an; if (an) markieren(quelle, false); }
function meldung(t) { $("meldung").hidden = !t; $("meldung").textContent = t || ""; }

function markieren(k, frei) {
  const b = document.querySelector(`.quelle[data-k="${k}"] .punkt`);
  if (b) { b.classList.toggle("frei", frei); b.classList.toggle("zu", !frei); }
}

async function quellenLaden() {
  let liste = [];
  try { liste = await holen("api/quellen"); } catch (_) { return; }
  const nav = $("quellen"); nav.textContent = "";
  for (const q of liste) {
    const b = document.createElement("button");
    b.className = "quelle"; b.dataset.k = q.kennung; b.type = "button";
    const p = document.createElement("span"); p.className = "punkt " + (q.fehler ? "" : (q.frei ? "frei" : "zu"));
    const n = document.createElement("span"); n.textContent = q.name;
    const s = document.createElement("small"); s.textContent = ZUSTAND[q.zustand] || (q.fehler ? "nicht erreichbar" : (q.frei ? "frei" : "gesperrt"));
    b.append(p, n, s);
    b.addEventListener("click", () => quelleWaehlen(q));
    nav.append(b);
  }
  // Vorwahl: eine freie Quelle, sonst eine erreichbare (gesperrte), erst zuletzt eine ohne SQL 880
  const erste = liste.find((q) => q.frei) || liste.find((q) => !q.fehler) || liste[0];
  if (erste) quelleWaehlen(erste);
}
function quelleWaehlen(q) {
  quelle = q.kennung;
  document.querySelectorAll(".quelle").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.k === quelle)));
  sperre(!q.fehler && !q.frei);
  meldung(q.fehler);
  laufnr++; clearTimeout(warten); gewaehlt = null; $("wertbox").hidden = true; $("verlaufbox").hidden = true; $("eingabe").value = ""; vorschlaege([]);
}

// ---------------------------------------------------------------- Suche
let warten = null, auswahl = -1, treffer = [];
$("eingabe").addEventListener("input", () => {
  clearTimeout(warten);
  const t = $("eingabe").value.trim();
  if (t.length < 3 || !quelle) { vorschlaege([]); return; }
  warten = setTimeout(async () => {
    const auftrag = laufnr;
    let liste = [];
    try { liste = await holen(`api/suche?quelle=${encodeURIComponent(quelle)}&q=${encodeURIComponent(t)}`); }
    catch (_) { /* Meldung steht schon da */ }
    // 0.1.58: Inzwischen weitergetippt, gewählt oder die Quelle gewechselt? Dann gilt diese Antwort nicht mehr.
    if (auftrag === laufnr && $("eingabe").value.trim() === t) vorschlaege(liste);
  }, 400);
});
$("eingabe").addEventListener("keydown", (ev) => {
  if (!treffer.length) return;
  if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
    auswahl = (auswahl + (ev.key === "ArrowDown" ? 1 : -1) + treffer.length) % treffer.length; zeigen(); ev.preventDefault();
  } else if (ev.key === "Enter") { waehlen(treffer[Math.max(auswahl, 0)]); ev.preventDefault(); }
  else if (ev.key === "Escape") { vorschlaege([]); }
});
function vorschlaege(liste) { treffer = liste || []; auswahl = -1; zeigen(); }
function zeigen() {
  const ul = $("vorschlaege"); ul.textContent = "";
  treffer.forEach((t, i) => {
    const li = document.createElement("li"); li.setAttribute("role", "option");
    li.setAttribute("aria-selected", String(i === auswahl));
    const a = document.createElement("span"); a.textContent = t.entity_id;
    const b = document.createElement("small"); b.textContent = t.einheit || "";
    li.append(a, b); li.addEventListener("mousedown", (ev) => { ev.preventDefault(); waehlen(t); });
    ul.append(li);
  });
  ul.hidden = treffer.length === 0;
}

// ---------------------------------------------------------------- Wert
async function waehlen(t) {
  clearTimeout(warten); vorschlaege([]); $("eingabe").value = t.entity_id;
  gewaehlt = t.entity_id; einheit = t.einheit || "";
  // 0.1.58: Solange der neue Wert lädt, darf der alte nicht unter dem neuen Namen stehen bleiben
  $("wertbox").hidden = true; $("verlaufbox").hidden = true; $("graphbox").hidden = true;
  const auftrag = ++laufnr;
  let w;
  try { w = await holen(`api/wert?quelle=${encodeURIComponent(quelle)}&eid=${encodeURIComponent(gewaehlt)}`); }
  catch (_) { return; }
  if (auftrag !== laufnr) return;        // inzwischen etwas anderes gewählt
  $("w_eid").textContent = w.entity_id;
  $("w_wert").textContent = w.wert != null ? zahl(w.wert) : (w.text != null ? w.text : "–");
  $("w_einheit").textContent = w.wert != null ? (w.einheit || "") : "";
  $("w_zeit").textContent = w.zeit ? "Stand " + Z.format(new Date(w.zeit)) + " (" + alter(w.zeit) + ")" : "noch kein Wert gespeichert";
  $("w_ausfall").hidden = !w.ausfall_seit;
  $("w_ausfall").textContent = w.ausfall_seit ? "Ausfall seit " + Z.format(new Date(w.ausfall_seit)) : "";
  $("wertbox").hidden = false; $("verlaufbox").hidden = false; $("graphbox").hidden = true;
  document.querySelectorAll(".knoepfe button").forEach((b) => b.setAttribute("aria-pressed", "false"));
  $("frei").hidden = true;
}
function alter(iso) {
  const s = Math.max(0, (Date.now() - new Date(iso)) / 1000);
  if (s < 90) return "gerade eben";
  if (s < 5400) return "vor " + Math.round(s / 60) + " min";
  if (s < 172800) return "vor " + Math.round(s / 3600) + " h";
  return "vor " + Math.round(s / 86400) + " Tagen";
}

// ---------------------------------------------------------------- Verlauf
const NAMEN = {stunde: "letzte Stunde", tag: "letzter Tag", woche: "letzte Woche", monat: "letzter Monat", jahr: "letztes Jahr"};
document.querySelectorAll(".knoepfe button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".knoepfe button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  if (b.dataset.z === "frei") {
    $("frei").hidden = false;
    if (!$("von").value) {
      const j = new Date(), v = new Date(j - 86400000), f = (d) => new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      $("von").value = f(v); $("bis").value = f(j);
    }
    return;
  }
  $("frei").hidden = true;
  verlauf(`zeitraum=${b.dataset.z}`, NAMEN[b.dataset.z]);
}));
$("abrufen").addEventListener("click", () => {
  const v = new Date($("von").value), b = new Date($("bis").value);
  if (isNaN(v) || isNaN(b) || b <= v) { meldung("Zeitraum prüfen: bis muss nach von liegen"); return; }
  verlauf(`von=${encodeURIComponent(v.toISOString())}&bis=${encodeURIComponent(b.toISOString())}`,
          ZK.format(v) + " – " + ZK.format(b));
});
async function verlauf(parameter, titel) {
  if (!gewaehlt) return;
  const knoepfe = document.querySelectorAll(".knoepfe button, #abrufen");
  knoepfe.forEach((b) => (b.disabled = true));
  const auftrag = laufnr;
  let neu;
  try {
    neu = await holen(`api/verlauf?quelle=${encodeURIComponent(quelle)}&eid=${encodeURIComponent(gewaehlt)}&${parameter}`);
  } catch (_) { return; } finally { knoepfe.forEach((b) => (b.disabled = false)); }
  if (auftrag !== laufnr) return;        // 0.1.58: sonst stand der Verlauf der vorigen Entität unter der neuen
  daten = neu;
  daten.punkte = daten.punkte.map((p) => ({t: new Date(p[0]).getTime(), w: p[1], x: p[2], s: p[3]}));
  daten.t0 = new Date(daten.von).getTime(); daten.t1 = new Date(daten.bis).getTime();
  $("g_titel").textContent = titel;
  $("graphbox").hidden = false;
  const zahlen = daten.punkte.filter((p) => p.w != null);
  const texte = daten.punkte.filter((p) => p.x != null);
  $("g_info").textContent = daten.punkte.length ? `${daten.punkte.length} Punkte · ${aufloesung(daten.punkte)}` : "keine Daten im Zeitraum";
  const tb = $("g_text").querySelector("tbody"); tb.textContent = "";
  $("g_text").hidden = !(texte.length && !zahlen.length);
  if (texte.length && !zahlen.length) {
    texte.slice(-60).reverse().forEach((p) => {
      const tr = document.createElement("tr"), a = document.createElement("td"), b = document.createElement("td");
      a.textContent = Z.format(new Date(p.t)); b.textContent = p.x; tr.append(a, b); tb.append(tr);
    });
  }
  daten.skala = skala(zahlen.map((p) => p.w));
  daten.nk = Math.min(8, daten.skala.stellen + 1);   // Werte: eine Stelle genauer als die Achse
  if (zahlen.length) {
    const w = zahlen.map((p) => p.w), luecken = daten.punkte.filter((p) => p.w == null && p.x == null).length;
    $("g_stat").innerHTML = "";
    const add = (n, v) => { const s = document.createElement("span"); s.append(n + " "); const b = document.createElement("b"); b.textContent = v; s.append(b); $("g_stat").append(s); };
    add("Min", zahl(Math.min(...w), daten.nk) + " " + einheit); add("Max", zahl(Math.max(...w), daten.nk) + " " + einheit);
    add("Letzter", zahl(w[w.length - 1], daten.nk) + " " + einheit);
    if (luecken) add("Lücken", String(luecken) + " Punkte");
  } else { $("g_stat").textContent = ""; }
  zeichnen();
}
function aufloesung(pkt) {
  if (pkt.length < 3) return "Rohwerte";
  const d = [];
  for (let i = 1; i < pkt.length; i++) d.push(pkt[i].t - pkt[i - 1].t);
  d.sort((a, b) => a - b);
  const m = d[Math.floor(d.length / 2)], min = 60000;
  const raster = pkt.every((p) => p.t % (15 * min) === 0);
  if (!raster || m < 15 * min - 1) return "Rohwerte";
  if (m < 60 * min - 1) return "15-Minuten-Werte";
  if (m < 1440 * min - 3600000) return "Stundenwerte";
  if (m < 2 * 1440 * min) return "Tageswerte";
  return "zusammengefasst (je " + Math.round(m / (1440 * min)) + " Tage)";
}

// ---------------------------------------------------------------- Graph
function farbe(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }
// Achse: Bereich mit etwas Rand, Marken auf runden Werten (1, 2, 5 × 10^k). Die Nachkommastellen folgen
// dem Abstand der Marken – ein Zähler, der sich in einer Woche um 0,2 kWh bewegt, bekommt 2 Stellen.
function skala(werte) {
  let lo = werte.length ? Math.min(...werte) : 0, hi = werte.length ? Math.max(...werte) : 1;
  if (hi === lo) { hi += Math.abs(hi) * 0.05 || 1; lo -= Math.abs(lo) * 0.05 || 1; }
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const roh = (hi - lo) / 5, p = Math.pow(10, Math.floor(Math.log10(roh))), f = roh / p;
  // auf den nächsten runden Schritt: ergibt 3 bis 8 Marken
  const schritt = (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * p;
  const stellen = Math.min(8, Math.max(0, -Math.floor(Math.log10(schritt) + 1e-9)));
  const marken = [];
  // "+ 0": aus -0 wird 0 (sonst stünde "-0,000" an der Achse)
  for (let i = Math.ceil(lo / schritt - 1e-9); i * schritt <= hi + schritt * 1e-9 && marken.length < 20; i++) marken.push(i * schritt + 0);
  return {lo, hi, schritt, stellen, marken};
}
function zeichnen() {
  if (!daten || $("graphbox").hidden) return;
  const cv = $("graph"), r = cv.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(r.width * dpr); cv.height = Math.round(r.height * dpr);
  const g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, r.width, r.height);
  const pkt = daten.punkte, zahlen = pkt.filter((p) => p.w != null);
  const sk = daten.skala || skala(zahlen.map((p) => p.w)), lo = sk.lo, hi = sk.hi;
  g.font = "12px system-ui, sans-serif"; g.fillStyle = farbe("--leise"); g.strokeStyle = farbe("--rand"); g.lineWidth = 1;
  // linker Rand nach der breitesten Beschriftung
  const breit = Math.max(0, ...sk.marken.map((w) => g.measureText(zahl(w, sk.stellen)).width));
  const L = Math.max(58, Math.ceil(breit) + 14), R = 12, O = 10, U = 26, B = r.width - L - R, H = r.height - O - U;
  const t0 = daten.t0, t1 = Math.max(daten.t1, t0 + 1);
  const X = (t) => L + (t - t0) / (t1 - t0) * B, Y = (w) => O + (1 - (w - lo) / (hi - lo)) * H;
  daten.X = X; daten.Y = Y; daten.L = L; daten.B = B;
  // Raster und Achsen
  for (const w of sk.marken) {
    const y = Y(w);
    g.beginPath(); g.moveTo(L, y + 0.5); g.lineTo(L + B, y + 0.5); g.stroke();
    g.textAlign = "right"; g.textBaseline = "middle"; g.fillText(zahl(w, sk.stellen), L - 6, y);
  }
  const spanne = t1 - t0, fmt = spanne <= 36 * 3600000 ? ZH : (spanne <= 40 * 86400000 ? ZK : ZT);
  g.textAlign = "center"; g.textBaseline = "top";
  const marken = B < 420 ? 2 : 4;
  for (let i = 0; i <= marken; i++) { const t = t0 + spanne * i / marken; g.fillText(fmt.format(new Date(t)), Math.min(Math.max(X(t), L + 30), L + B - 30), O + H + 7); }
  // Lücken als Flächen: von ihrem Zeitpunkt bis zum nächsten Punkt
  for (let i = 0; i < pkt.length; i++) {
    const p = pkt[i]; if (p.w != null || p.x != null) continue;
    const ende = i + 1 < pkt.length ? pkt[i + 1].t : t1;
    g.fillStyle = farbe(p.s === "ausfall" ? "--ausfall" : "--leer");
    g.fillRect(X(p.t), O, Math.max(1, X(ende) - X(p.t)), H);
  }
  // Linie als Stufe (ein Wert gilt bis zum nächsten), Unterbrechung bei Lücken
  g.strokeStyle = farbe("--linie"); g.lineWidth = 2; g.lineJoin = "round"; g.beginPath();
  let offen = false;
  for (let i = 0; i < pkt.length; i++) {
    const p = pkt[i];
    if (p.w == null) { offen = false; continue; }
    const ende = i + 1 < pkt.length ? pkt[i + 1].t : t1;
    if (!offen) { g.moveTo(X(p.t), Y(p.w)); offen = true; } else { g.lineTo(X(p.t), Y(p.w)); }
    g.lineTo(X(ende), Y(p.w));
  }
  g.stroke();
  g.fillStyle = farbe("--teil");
  for (const p of pkt) if (p.s === "teilweise" && p.w != null) { g.beginPath(); g.arc(X(p.t), Y(p.w), 3, 0, 7); g.fill(); }
  if (zuletzt != null) {
    g.strokeStyle = farbe("--leise"); g.lineWidth = 1; g.setLineDash([3, 3]);
    g.beginPath(); g.moveTo(zuletzt + 0.5, O); g.lineTo(zuletzt + 0.5, O + H); g.stroke(); g.setLineDash([]);
  }
}
const STATUS = {wert: "", unveraendert: "unverändert", ausfall: "Ausfall", keine_daten: "keine Daten", teilweise: "teilweise Lücken"};
$("graph").addEventListener("mousemove", (ev) => {
  if (!daten || !daten.punkte.length) return;
  const r = $("graph").getBoundingClientRect(), x = ev.clientX - r.left;
  if (x < daten.L || x > daten.L + daten.B) { $("tipp").hidden = true; zuletzt = null; zeichnen(); return; }
  let best = null;
  for (const p of daten.punkte) { if (daten.X(p.t) <= x) best = p; else break; }
  best = best || daten.punkte[0];
  zuletzt = x; zeichnen();
  const tipp = $("tipp");
  const wert = best.w != null ? zahl(best.w, daten.nk) + " " + einheit : (best.x != null ? best.x : "–");
  tipp.textContent = Z.format(new Date(best.t)) + "  ·  " + wert + (STATUS[best.s] ? "  ·  " + STATUS[best.s] : "");
  tipp.hidden = false;
  tipp.style.left = Math.min(x + 12, r.width - tipp.offsetWidth - 4) + "px"; tipp.style.top = "8px";
});
$("graph").addEventListener("mouseleave", () => { $("tipp").hidden = true; zuletzt = null; zeichnen(); });
window.addEventListener("resize", zeichnen);
document.addEventListener("click", (ev) => { if (!$("vorschlaege").contains(ev.target) && ev.target !== $("eingabe")) vorschlaege([]); });
quellenLaden();
"""

if __name__ == "__main__":
    sys.exit(main(sys.argv))
