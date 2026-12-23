"""0.1.54: Notfall-API (server/notfall_api) gegen PostgreSQL mit TimescaleDB und SQL 880.

Startet den echten Dienst im Test-Prozess und ruft ihn über HTTP auf. Läuft nur mit LZS_PG_HOST
(Wegwerf-Instanz) und psycopg2.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import importlib.util
import json
import pathlib
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from test_880_pg import API, DB, HOST, NS, PORT, S, S2, _setzen, fehler, grund, q  # noqa: F401

psycopg2 = pytest.importorskip("psycopg2")
pytestmark = [pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
              pytest.mark.usefixtures("socket_enabled")]

_PFAD = pathlib.Path(__file__).resolve().parent.parent / "server" / "notfall_api" / "lzs_notfall_api.py"
_spec = importlib.util.spec_from_file_location("lzs_notfall_api", _PFAD)
napi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(napi)


@pytest.fixture
def dienst(socket_enabled, grund, tmp_path):
    ini = tmp_path / "notfall.ini"
    ini.write_text(f"""[server]
adresse = 127.0.0.1
port = 0
erlaubt = 127.0.0.0/8
db_host = {HOST}
db_port = {PORT}
db_rolle = {API}

[quelle beta]
name = Beta
datenbank = {DB}
schema = {S}

[quelle zwei]
name = Zweite
datenbank = {DB}
schema = {S2}
""", encoding="utf-8")
    e = napi.Einstellungen(str(ini))
    httpd = napi.server_bauen(e)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", e
    httpd.shutdown()
    httpd.server_close()


def holen(basis: str, pfad: str, **p) -> tuple[int, object, dict]:
    url = basis + pfad + ("?" + urllib.parse.urlencode(p) if p else "")
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            roh, status, kopf = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as err:
        roh, status, kopf = err.read(), err.code, dict(err.headers)
    art = kopf.get("Content-Type", "")
    return status, (json.loads(roh) if "json" in art else roh.decode()), kopf


def _zweite_quelle_da():
    if q(f"SELECT count(*) FROM pg_namespace WHERE nspname = '{S2}_notfall'") == "0":
        from test_880_pg import _880, _schema  # noqa: PLC0415
        _schema(S2)
        _880(S2)


# ------------------------------------------------------------------ gesperrt

def test_gesperrt_liefert_nichts(dienst) -> None:
    basis, _e = dienst
    _setzen(False)
    for pfad, p in (("/api/wert", {"eid": "sensor.wp_leistung"}), ("/api/suche", {"q": "leistung"}),
                    ("/api/verlauf", {"eid": "sensor.wp_leistung", "zeitraum": "tag"})):
        status, d, _k = holen(basis, pfad, quelle="beta", **p)
        assert status == 423 and d["gesperrt"] is True and d["fehler"] == "Abfrage gesperrt", (pfad, d)
        assert "Notfall-API" in d["hinweis"]


def test_fehlende_zeile_gesperrt(dienst) -> None:
    basis, _e = dienst
    q(f"DELETE FROM {NS}.notfall_sperre")
    status, d, _k = holen(basis, "/api/wert", quelle="beta", eid="sensor.wp_leistung")
    assert status == 423
    status, d, _k = holen(basis, "/api/quellen")
    assert status == 200 and d[0]["kennung"] == "beta" and d[0]["frei"] is False


# ------------------------------------------------------------------ frei

@pytest.fixture
def frei(dienst):
    _setzen(True)
    yield dienst
    _setzen(False)


def test_quellen_zeigen_den_stand_je_quelle(frei) -> None:
    basis, _e = frei
    _zweite_quelle_da()
    status, d, _k = holen(basis, "/api/quellen")
    assert status == 200
    stand = {x["kennung"]: x["frei"] for x in d}
    assert stand == {"beta": True, "zwei": False}
    assert {x["kennung"]: x["zustand"] for x in d} == {"beta": "frei", "zwei": "gesperrt"}
    # die zweite Quelle bleibt gesperrt, auch wenn die erste frei ist
    status, d, _k = holen(basis, "/api/suche", quelle="zwei", q="leistung")
    assert status == 423


def test_suche_wert_verlauf(frei) -> None:
    basis, _e = frei
    status, d, _k = holen(basis, "/api/suche", quelle="beta", q="wp leist")
    assert status == 200 and d == [{"entity_id": "sensor.wp_leistung", "einheit": "W"}]
    status, d, _k = holen(basis, "/api/wert", quelle="beta", eid="sensor.wp_leistung")
    assert status == 200 and d["wert"] == 1234.5 and d["einheit"] == "W" and d["ausfall_seit"] is None
    for z in ("stunde", "tag", "woche", "monat", "jahr"):
        status, d, _k = holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung", zeitraum=z)
        assert status == 200 and len(d["punkte"]) <= 400, z
    # Lücken kommen als Lücken: in den letzten 2 Stunden kein erfundener Wert
    status, d, _k = holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung", zeitraum="tag")
    spaet = [p for p in d["punkte"] if datetime.fromisoformat(p[0]) > datetime.now(UTC) - timedelta(minutes=110)]
    assert spaet and all(p[3] != "wert" for p in spaet)
    # von–bis
    bis = datetime.now(UTC) - timedelta(hours=3)
    von = bis - timedelta(minutes=30)
    status, d, _k = holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung",
                          von=von.isoformat(), bis=bis.isoformat())
    assert status == 200 and 55 <= len(d["punkte"]) <= 62 and all(p[1] is not None for p in d["punkte"])


def test_kurze_suche_fragt_die_datenbank_nicht(frei, monkeypatch) -> None:
    basis, _e = frei
    aufrufe = []
    echt = napi._abfrage
    monkeypatch.setattr(napi, "_abfrage", lambda *a: aufrufe.append(a) or echt(*a))
    status, d, _k = holen(basis, "/api/suche", quelle="beta", q="wp")
    assert status == 200 and d == [] and aufrufe == []


def test_eingaben_werden_geprueft(frei) -> None:
    basis, _e = frei
    assert holen(basis, "/api/wert", quelle="gibt_es_nicht", eid="sensor.a")[0] == 400
    assert holen(basis, "/api/wert", quelle="beta", eid="kein punkt")[0] == 400
    assert holen(basis, "/api/wert", quelle="beta", eid="sensor.gibt_es_nicht")[0] == 400
    assert holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung", von="gestern", bis="heute")[0] == 400
    assert holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung",
                 von="2026-12-02T00:00:00+00:00", bis="2026-12-01T00:00:00+00:00")[0] == 400
    assert holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung",
                 von="2026-12-01T00:00:00", bis="2026-12-02T00:00:00")[0] == 400     # ohne Zeitzone
    assert holen(basis, "/gibt/es/nicht")[0] == 404


def test_nur_lesen_und_sichere_kopfzeilen(frei) -> None:
    basis, _e = frei
    status, seite, k = holen(basis, "/")
    assert status == 200 and "Notfall-Abfrage" in seite
    assert "default-src 'self'" in k["Content-Security-Policy"] and k["Cache-Control"] == "no-store"
    req = urllib.request.Request(basis + "/api/wert", method="POST", data=b"x")
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("POST hätte abgelehnt werden müssen")
    except urllib.error.HTTPError as err:
        assert err.code == 405
    for pfad in ("/app.js", "/app.css"):
        assert holen(basis, pfad)[0] == 200


def test_fremdes_netz_abgelehnt(frei) -> None:
    _basis, e = frei
    assert e.erlaubt_fuer("127.0.0.1") and e.erlaubt_fuer("::ffff:127.0.0.1")
    assert not e.erlaubt_fuer("192.168.1.10") and not e.erlaubt_fuer("unsinn")


def test_db_weg_meldet_sich_sauber(frei, monkeypatch) -> None:
    basis, e = frei
    monkeypatch.setattr(e, "db_port", 1)
    status, d, _k = holen(basis, "/api/wert", quelle="beta", eid="sensor.wp_leistung")
    assert status == 503 and "nicht erreichbar" in d["fehler"]
    status, d, _k = holen(basis, "/api/quellen")
    assert status == 200 and d[0]["frei"] is False and d[0]["fehler"]
    assert d[0]["zustand"] == "nicht_erreichbar"      # Datenbank weg ist etwas anderes als „SQL 880 fehlt“


def test_https(socket_enabled, grund, tmp_path) -> None:
    """Mit Zertifikat und Schlüssel spricht der Dienst nur HTTPS."""
    import ssl  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-keyout", str(key), "-out", str(crt), "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"], check=True, capture_output=True)
    ini = tmp_path / "n.ini"
    ini.write_text(f"[server]\nadresse = 127.0.0.1\nport = 0\nerlaubt = 127.0.0.0/8\ndb_host = {HOST}\n"
                   f"db_port = {PORT}\ndb_rolle = {API}\nzertifikat = {crt}\nschluessel = {key}\n\n"
                   f"[quelle beta]\ndatenbank = {DB}\nschema = {S}\n", encoding="utf-8")
    httpd = napi.server_bauen(napi.Einstellungen(str(ini)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        ctx = ssl.create_default_context(cafile=str(crt))
        with urllib.request.urlopen(f"https://127.0.0.1:{port}/api/quellen", context=ctx, timeout=10) as r:
            assert r.status == 200 and json.loads(r.read())[0]["kennung"] == "beta"
        with pytest.raises(Exception):  # noqa: B017 – unverschlüsselt geht nicht
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/quellen", timeout=5).read()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_quelle_ohne_880_klare_meldung(socket_enabled, grund, tmp_path) -> None:
    ini = tmp_path / "n.ini"
    ini.write_text(f"[server]\nadresse = 127.0.0.1\nport = 0\nerlaubt = 127.0.0.0/8\ndb_host = {HOST}\n"
                   f"db_port = {PORT}\ndb_rolle = {API}\n\n[quelle alt]\ndatenbank = {DB}\nschema = ohne880\n",
                   encoding="utf-8")
    httpd = napi.server_bauen(napi.Einstellungen(str(ini)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        basis = f"http://127.0.0.1:{httpd.server_address[1]}"
        status, d, _k = holen(basis, "/api/quellen")
        assert d[0]["frei"] is False and "SQL 880" in d[0]["fehler"] and d[0]["zustand"] == "sql_fehlt"
        status, d, _k = holen(basis, "/api/wert", quelle="alt", eid="sensor.wp_leistung")
        assert status == 503 and "SQL 880" in d["fehler"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_unsinnige_angaben_bekommen_eine_antwort(frei) -> None:
    """0.1.61: Zu viele Felder beendeten die Verbindung ohne Antwort, das Jahr 1 ergab „Unerwarteter Fehler“."""
    basis, _e = frei
    status, d, _k = holen(basis + "/api/suche?" + "&".join(f"q{i}=1" for i in range(15)), "")
    assert status == 400 and d["fehler"]
    for von, bis in (("0001-01-01T00:00:00+14:00", "2026-12-01T00:00:00+00:00"),
                     ("2026-12-01T00:00:00+00:00", "9999-12-31T23:59:59-14:00")):
        assert holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung", von=von, bis=bis)[0] == 400


def test_viele_abrufe_gleichzeitig_warten_statt_zu_scheitern(frei) -> None:
    """0.1.61: Die Rolle erlaubt 5 Verbindungen – der sechste gleichzeitige Abruf meldete „nicht erreichbar“."""
    basis, _e = frei
    aus: list[int] = []

    def abruf() -> None:
        for _ in range(4):
            aus.append(holen(basis, "/api/verlauf", quelle="beta", eid="sensor.wp_leistung", zeitraum="jahr")[0])

    faeden = [threading.Thread(target=abruf) for _ in range(16)]
    for f in faeden:
        f.start()
    for f in faeden:
        f.join()
    assert aus == [200] * 64
