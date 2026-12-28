"""Tests der Datenbankschicht gegen ein echtes PostgreSQL (ohne TimescaleDB).

Laufen nur, wenn LZS_PG_HOST gesetzt ist (Socket-Verzeichnis oder Host),
optional LZS_PG_PORT (Standard 5432). Der Benutzer postgres muss ohne
Passwort anmelden dürfen (z. B. eine Wegwerf-Instanz mit trust).

Die Skripte 001 und 005 werden dafür ohne die TimescaleDB-Teile eingespielt
(Hypertable, Kompression, Jobs). Alles andere ist das echte SQL aus sql/.
Die Stufen (002) und Abfrage-Views (003) brauchen TimescaleDB und werden auf
dem db-server mit 990_selbsttest.sql geprüft.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import re
import subprocess
import time

import asyncpg
import pytest

from custom_components.lzs.const import SCHEMA_VERSION_MAX
from custom_components.lzs.db import (
    Datenbank,
    LieferFehler,
    Lieferung,
    SchemaFehler,
    Verbindungsdaten,
    ist_datenfehler,
    ist_zertifikatsfehler,
)

HOST = os.environ.get("LZS_PG_HOST")
PORT = int(os.environ.get("LZS_PG_PORT", "5432"))
SQL = Path(__file__).resolve().parent.parent / "sql"
SCHEMA = "lzs_t"

pytestmark = [
    pytest.mark.skipif(not HOST, reason="LZS_PG_HOST nicht gesetzt"),
    # Die HA-Testumgebung sperrt Netzwerkzugriffe; hier ist er gewollt.
    pytest.mark.usefixtures("socket_enabled"),
]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    """Überschreibt die HA-Fixture aus conftest: diese Tests brauchen keine HA-Instanz."""
    yield


def _psql(sql: str, *variablen: str) -> None:
    subprocess.run(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-q",
         "-v", "ON_ERROR_STOP=1", *[a for v in variablen for a in ("-v", v)]],
        input=sql, text=True, check=True, capture_output=True,
    )


def _ohne_timescale(sql: str) -> str:
    sql = sql.replace("CREATE EXTENSION IF NOT EXISTS timescaledb;", "")
    sql = re.sub(r"SELECT create_hypertable\(.*?\);", "", sql, flags=re.S)
    sql = re.sub(r"ALTER TABLE messung SET \(.*?\);", "", sql, flags=re.S)
    sql = re.sub(r"SELECT add_(compression|retention)_policy\(.*?\);", "", sql, flags=re.S)
    sql = re.sub(r"SELECT add_job\(.*?\);", "", sql, flags=re.S)
    return sql


def _schema_anlegen(version_005: bool = True) -> None:
    _psql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; DROP TABLE IF EXISTS public.schema_version;")
    _psql(_ohne_timescale((SQL / "001_grundschema.sql").read_text()), f"schema={SCHEMA}")
    # Versionen 2 bis 4 so eintragen, als wären 002–004 eingespielt
    _psql(f"INSERT INTO {SCHEMA}.schema_version VALUES (2,'002'),(3,'003'),(4,'004');")
    if version_005:
        _psql((SQL / "005_ausfall.sql").read_text(), f"schema={SCHEMA}")
    w = f"{SCHEMA}_writer"
    _psql(f"""
        DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{w}')
        THEN CREATE ROLE {w} LOGIN; END IF; END $$;
        GRANT CONNECT, TEMPORARY ON DATABASE postgres TO {w};
        GRANT USAGE ON SCHEMA {SCHEMA} TO {w};
        GRANT SELECT ON {SCHEMA}.schema_version, {SCHEMA}.entitaet, {SCHEMA}.entitaet_alias,
              {SCHEMA}.attribut_satz TO {w};
        GRANT SELECT, INSERT ON {SCHEMA}.messung TO {w};
        GRANT SELECT, INSERT, UPDATE ON {SCHEMA}.letzter_wert, {SCHEMA}.lieferung TO {w};
        GRANT EXECUTE ON FUNCTION {SCHEMA}.register_entitaet(text, text, text) TO {w};
        GRANT EXECUTE ON FUNCTION {SCHEMA}.register_attribut(bytea, jsonb) TO {w};
        GRANT EXECUTE ON FUNCTION {SCHEMA}.setze_art(text[], text) TO {w};
    """)


@pytest.fixture
async def db():
    _schema_anlegen()
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", f"{SCHEMA}_writer", "", SCHEMA), "test")
    await d.verbinden()
    await d.schema_pruefen()
    yield d
    await d.schliessen()


async def _abfrage(sql: str, *args):
    con = await asyncpg.connect(host=HOST, port=PORT, user="postgres", database="postgres")
    try:
        return await con.fetch(sql, *args)
    finally:
        await con.close()


def _t(minuten: int) -> datetime:
    return datetime(2026, 11, 23, 12, 0, tzinfo=UTC) + timedelta(minutes=minuten)


# --------------------------------------------------------------- Schema

async def test_bestaetigt_heisst_gesichert(db) -> None:
    """0.1.61: unabhängig davon, was am db-server eingestellt ist (gefunden mit einem Testserver, auf dem es aus war)."""
    for _ in range(3):
        async with db.pool.acquire() as con:
            assert await con.fetchval("SHOW synchronous_commit") == "on"


async def test_schema_version_und_ausfall(db) -> None:
    assert db.version == 5 and db.mit_ausfall


async def test_schema_ohne_005_laeuft_weiter() -> None:
    _schema_anlegen(version_005=False)
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", f"{SCHEMA}_writer", "", SCHEMA), "test")
    await d.verbinden()
    try:
        assert await d.schema_pruefen() == 4 and not d.mit_ausfall
    finally:
        await d.schliessen()


async def test_schema_fehlt_wird_nicht_von_public_verdeckt() -> None:
    """Audit 14: eine schema_version in public darf ein fehlendes Schema nicht verdecken."""
    _psql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;"
          "CREATE TABLE IF NOT EXISTS public.schema_version (version int); "
          "INSERT INTO public.schema_version VALUES (4);")
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", "postgres", "", SCHEMA), "test")
    await d.verbinden()
    try:
        with pytest.raises(SchemaFehler, match="fehlt"):
            await d.schema_pruefen()
    finally:
        await d.schliessen()
        _psql("DROP TABLE IF EXISTS public.schema_version;")


async def test_schema_leer_oder_falsche_version() -> None:
    _schema_anlegen(version_005=False)
    _psql(f"DELETE FROM {SCHEMA}.schema_version;")
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", "postgres", "", SCHEMA), "test")
    await d.verbinden()
    try:
        with pytest.raises(SchemaFehler, match="leer"):
            await d.schema_pruefen()
        _psql(f"INSERT INTO {SCHEMA}.schema_version VALUES ({SCHEMA_VERSION_MAX + 1}, 'zukunft');")
        with pytest.raises(SchemaFehler, match=str(SCHEMA_VERSION_MAX + 1)):
            await d.schema_pruefen()
    finally:
        await d.schliessen()


def test_ungueltiger_schemaname() -> None:
    with pytest.raises(SchemaFehler):
        Datenbank(Verbindungsdaten("h", 1, "d", "u", "p", 'lzs", public'), "test")


# -------------------------------------------------------------- Register

async def test_register_gesammelt_und_alias(db) -> None:
    reg = await db.entitaeten_registrieren([("sensor.a", "W", "mittel"), ("sensor.z", "kWh", "letzter")])
    assert reg["sensor.a"][1:] == ("mittel", "W") and reg["sensor.z"][1] == "letzter"
    _psql(f"INSERT INTO {SCHEMA}.entitaet_alias VALUES ('sensor.a_2', {reg['sensor.a'][0]});")
    reg2 = await db.entitaeten_registrieren([("sensor.a_2", "W", "mittel"), ("sensor.a", None, "mittel")])
    assert reg2["sensor.a_2"][0] == reg["sensor.a"][0] == reg2["sensor.a"][0]
    geladen = await db.register_laden()
    assert geladen["sensor.a_2"][0] == reg["sensor.a"][0]


async def test_attribute_gesammelt_dedupliziert(db) -> None:
    ids = await db.attribute_registrieren([(b"h1", '{"a":1}'), (b"h2", '{"a":2}')])
    ids2 = await db.attribute_registrieren([(b"h1", '{"a":1}')])
    assert ids[b"h1"] == ids2[b"h1"] and ids[b"h1"] != ids[b"h2"]


async def test_art_setzen(db) -> None:
    await db.entitaeten_registrieren([("sensor.w", "°", "mittel")])
    assert await db.art_setzen(["sensor.w"], "letzter") == 1
    r = await _abfrage(f"SELECT art, art_fest FROM {SCHEMA}.entitaet WHERE entity_id = 'sensor.w'")
    assert (r[0]["art"], r[0]["art_fest"]) == ("letzter", True)


async def test_art_fest_und_alias_laden(db) -> None:
    """Hochstufen braucht: festgelegte (auch über Alias) und Alias -> echter Name."""
    reg = await db.entitaeten_registrieren([("sensor.k", "kWh", "mittel"), ("sensor.f", "kWh", "mittel")])
    _psql(f"INSERT INTO {SCHEMA}.entitaet_alias VALUES ('sensor.k_neu', {reg['sensor.k'][0]}),"
          f" ('sensor.f_neu', {reg['sensor.f'][0]});")
    assert await db.art_fest_laden() == set()
    assert await db.art_setzen(["sensor.f"], "mittel") == 1   # festlegen ohne Artwechsel
    assert await db.art_fest_laden() == {"sensor.f", "sensor.f_neu"}
    alias = await db.alias_laden()
    assert alias == {"sensor.k_neu": "sensor.k", "sensor.f_neu": "sensor.f"}
    # setze_art kennt nur echte Namen: Alias liefert 0, übersetzt 1
    assert await db.art_setzen(["sensor.k_neu"], "letzter") == 0
    assert await db.art_setzen([alias["sensor.k_neu"]], "letzter") == 1
    assert (await db.register_laden())["sensor.k_neu"][1] == "letzter"


# --------------------------------------------------------------- Lieferung

async def test_lieferung_und_kontrolle(db) -> None:
    reg = await db.entitaeten_registrieren([("sensor.a", "W", "mittel"), ("sensor.b", None, "mittel")])
    a, b = reg["sensor.a"][0], reg["sensor.b"][0]
    lief = Lieferung([(_t(0), a, 1.5, None, None), (_t(1), a, 2.5, None, None), (_t(1), b, None, "Sonnig", None)])
    assert await db.liefern(lief) == "ok"
    m = await _abfrage(f"SELECT count(*) n FROM {SCHEMA}.messung")
    l = await _abfrage(f"SELECT zeilen_soll, zeilen_ist, summe_ist FROM {SCHEMA}.lieferung")
    assert m[0]["n"] == 3 and (l[0]["zeilen_soll"], l[0]["zeilen_ist"], l[0]["summe_ist"]) == (3, 3, 4.0)
    lw = await _abfrage(f"SELECT entitaet_id, wert_num, wert_text FROM {SCHEMA}.letzter_wert ORDER BY 1")
    assert [(r["wert_num"], r["wert_text"]) for r in lw] == [(2.5, None), (None, "Sonnig")]


async def test_bestaetigte_uuid_nicht_doppelt(db) -> None:
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    lief = Lieferung([(_t(0), a, 1.0, None, None)])
    assert await db.liefern(lief) == "ok"
    assert await db.liefern(lief) == "schon_erhalten"
    m = await _abfrage(f"SELECT count(*) n FROM {SCHEMA}.messung")
    assert m[0]["n"] == 1


async def test_fehler_im_copy_rollt_alles_zurueck(db) -> None:
    """Datenfehler (hier ein Null-Zeichen am Integrationsfilter vorbei): nichts bleibt halb stehen."""
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    lief = Lieferung([(_t(0), a, 1.0, None, None), (_t(1), a, None, "x\x00y", None)])
    with pytest.raises(asyncpg.exceptions.DataError) as info:
        await db.liefern(lief)
    assert ist_datenfehler(info.value)
    for tabelle in ("messung", "lieferung", "letzter_wert"):
        r = await _abfrage(f"SELECT count(*) n FROM {SCHEMA}.{tabelle}")
        assert r[0]["n"] == 0, tabelle


async def test_kontrollfehler_in_transaktion_rollt_zurueck(db, monkeypatch) -> None:
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    lief = Lieferung([(_t(0), a, 1.0, None, None)])
    falsch = dict(lief.kontrollwerte(), id_summe=999)
    monkeypatch.setattr(Lieferung, "kontrollwerte", lambda self: falsch)
    with pytest.raises(LieferFehler, match="Entitäten"):
        await db.liefern(lief)
    assert ist_datenfehler(LieferFehler("x"))
    r = await _abfrage(f"SELECT (SELECT count(*) FROM {SCHEMA}.messung) m, (SELECT count(*) FROM {SCHEMA}.lieferung) l")
    assert (r[0]["m"], r[0]["l"]) == (0, 0)
    # dieselbe Lieferung geht danach durch: die ID war nie vergeben
    monkeypatch.undo()
    assert await db.liefern(lief) == "ok"


async def test_eingang_ohne_truncate_immer_leer(db, monkeypatch) -> None:
    """0.1.44: kein TRUNCATE mehr vor dem COPY. Nach einem abgebrochenen Versuch (Kontrolle nach dem
    COPY gescheitert, Zeilen schon in lzs_eingang) muss die nächste Lieferung auf derselben
    Verbindung trotzdem genau ihre eigenen Zeilen sehen – der Rollback verwirft die Zeilen."""
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    echt = Lieferung.kontrollwerte
    for runde in range(4):
        lief = Lieferung([(_t(runde * 10 + i), a, float(i), None, None) for i in range(runde + 2)])
        falsch = dict(echt(lief), id_summe=-1)
        monkeypatch.setattr(Lieferung, "kontrollwerte", lambda self, f=falsch: f)
        with pytest.raises(LieferFehler):
            await db.liefern(lief)
        monkeypatch.undo()
        assert await db.liefern(lief) == "ok"   # Zeilenzahl/Summen stimmen exakt
    r = await _abfrage(f"SELECT count(*) n FROM {SCHEMA}.messung")
    assert r[0]["n"] == 2 + 3 + 4 + 5
    r = await _abfrage(f"SELECT count(*) n FROM {SCHEMA}.lieferung WHERE zeilen_ist IS DISTINCT FROM zeilen_soll")
    assert r[0]["n"] == 0


async def test_zuordnung_und_zeit_werden_kontrolliert(db) -> None:
    """Audit 15: vertauschte Entitäten oder Zeiten ergeben dieselbe Summe, aber andere Kontrollwerte."""
    l1 = Lieferung([(_t(0), 1, 10.0, None, None), (_t(1), 2, 20.0, None, None)])
    l2 = Lieferung([(_t(0), 2, 10.0, None, None), (_t(1), 1, 20.0, None, None)])
    l3 = Lieferung([(_t(5), 1, 10.0, None, None), (_t(1), 2, 20.0, None, None)])
    assert l1.summe == l2.summe == l3.summe
    assert l1.kontrollwerte()["gewichtet"] != l2.kontrollwerte()["gewichtet"]
    assert l1.kontrollwerte()["zeit_summe"] != l3.kontrollwerte()["zeit_summe"]


async def test_null_markierung_und_ausfall_seit(db) -> None:
    """Audit 7: letzter_wert bleibt der letzte gültige Wert, ausfall_seit zeigt den Ausfall."""
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]

    async def lw():
        r = await _abfrage(f"SELECT wert_num, zeit, ausfall_seit FROM {SCHEMA}.letzter_wert WHERE entitaet_id = $1", a)
        return r[0]["wert_num"], r[0]["zeit"], r[0]["ausfall_seit"]

    # NULL innerhalb einer Lieferung
    await db.liefern(Lieferung([(_t(0), a, 25.0, None, None), (_t(1), a, None, None, None)]))
    assert await lw() == (25.0, _t(0), _t(1))
    # weitere NULL in der nächsten Lieferung: Beginn des Ausfalls bleibt
    await db.liefern(Lieferung([(_t(2), a, None, None, None)]))
    assert await lw() == (25.0, _t(0), _t(1))
    # wieder gültig: Ausfall gelöscht
    await db.liefern(Lieferung([(_t(3), a, 26.0, None, None)]))
    assert await lw() == (26.0, _t(3), None)
    # gleicher Zeitstempel gültig und NULL: der gültige gewinnt, kein Ausfall
    await db.liefern(Lieferung([(_t(4), a, None, None, None), (_t(4), a, 27.0, None, None)]))
    assert await lw() == (27.0, _t(4), None)
    # verspätet eintreffende alte NULL überschreibt nichts
    await db.liefern(Lieferung([(_t(-10), a, None, None, None)]))
    assert await lw() == (27.0, _t(4), None)


async def test_ohne_005_bleibt_lieferung_kompatibel() -> None:
    _schema_anlegen(version_005=False)
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", f"{SCHEMA}_writer", "", SCHEMA), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()
        a = (await d.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
        assert await d.liefern(Lieferung([(_t(0), a, 1.0, None, None), (_t(1), a, None, None, None)])) == "ok"
    finally:
        await d.schliessen()


async def test_letzte_werte_laden(db) -> None:
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    await db.liefern(Lieferung([(_t(0), a, 7.0, None, None)]))
    assert (await db.letzte_werte_laden())["sensor.a"] == (_t(0), 7.0, None, None)


async def test_writer_darf_nicht_loeschen(db) -> None:
    with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
        await db.pool.execute("DELETE FROM messung")
    with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
        await db.pool.execute("DROP TABLE messung")


async def test_viele_zeilen_eine_lieferung(db) -> None:
    reg = await db.entitaeten_registrieren([(f"sensor.s{i}", None, "mittel") for i in range(200)])
    zeilen = [(_t(i % 60) + timedelta(microseconds=i), reg[f"sensor.s{i % 200}"][0], i * 0.1, None, None)
              for i in range(20_000)]
    assert await db.liefern(Lieferung(zeilen)) == "ok"
    r = await _abfrage(f"SELECT count(*) n FROM {SCHEMA}.messung")
    assert r[0]["n"] == 20_000


# ------------------------------------------------------------------ SSL

def _ssl_setzen(an: bool) -> None:
    _psql(f"ALTER SYSTEM SET ssl = {'on' if an else 'off'}; SELECT pg_reload_conf();")
    # Neue Verbindungen sehen den Wert erst, wenn der Hauptprozess die Einstellungen gelesen hat (unter Last nicht sofort)
    for _ in range(100):
        r = subprocess.run(["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-X", "-q", "-A", "-t",
                            "-c", "SHOW ssl"], capture_output=True, text=True, check=True)
        if r.stdout.strip() == ("on" if an else "off"):
            return
        time.sleep(0.05)


def _ssl_auto_conf() -> str | None:
    """ssl-Eintrag in postgresql.auto.conf (ALTER SYSTEM) oder None, wenn es keinen gibt."""
    r = subprocess.run(
        ["psql", "-h", HOST, "-p", str(PORT), "-U", "postgres", "-d", "postgres", "-X", "-q", "-A", "-t", "-c",
         "SELECT setting FROM pg_file_settings WHERE name = 'ssl' AND sourcefile LIKE '%postgresql.auto.conf' "
         "ORDER BY seqno DESC LIMIT 1"],
        capture_output=True, text=True, check=True)
    return r.stdout.strip() or None


@pytest.fixture(scope="module", autouse=True)
def _ssl_zurueck():
    """0.1.36: ssl nach den TLS-Tests so hinterlassen, wie es vorher war.

    Vorher stand ssl danach immer auf off (per ALTER SYSTEM), egal wie der Cluster vorher
    eingestellt war. Jetzt: vorherigen ALTER-SYSTEM-Eintrag wiederherstellen oder – wenn
    es keinen gab – zurücksetzen (dann gilt wieder postgresql.conf).
    """
    vorher = _ssl_auto_conf()
    yield
    ziel = f"ALTER SYSTEM SET ssl = '{vorher}'" if vorher in ("on", "off", "true", "false") else "ALTER SYSTEM RESET ssl"
    _psql(f"{ziel}; SELECT pg_reload_conf();")


async def _verbunden_mit(modus: str) -> tuple[bool, bool]:
    """Verbindet als postgres, gibt (verschluesselt laut Integration, laut Server) zurück."""
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", "postgres", "", SCHEMA, ssl=modus), "test")
    await d.verbinden()
    try:
        server = await d.pool.fetchval("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
        return d.verschluesselt, server
    finally:
        await d.schliessen()


async def test_ssl_bevorzugt_ohne_server_ssl() -> None:
    _ssl_setzen(False)
    assert await _verbunden_mit("bevorzugt") == (False, False)


async def test_ssl_erzwungen_ohne_server_ssl_scheitert() -> None:
    _ssl_setzen(False)
    with pytest.raises(ConnectionError):
        await _verbunden_mit("erzwungen")


async def test_ssl_bevorzugt_kein_rueckfall_bei_tls_stoerung(monkeypatch) -> None:
    """Runde 3, Befund 5: nur die Ablehnung durch den Server erlaubt den Rückfall."""
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", "postgres", "", SCHEMA, ssl="bevorzugt"), "test")
    versuche = []

    async def stoerung(ssl):
        versuche.append(ssl)
        raise ConnectionError("SSL handshake abgebrochen: connection reset")

    monkeypatch.setattr(d, "_pool_anlegen", stoerung)
    with pytest.raises(ConnectionError):
        await d.verbinden()
    assert len(versuche) == 1 and versuche[0] is not False  # kein unverschlüsselter Versuch


async def test_ssl_aus() -> None:
    _ssl_setzen(True)
    try:
        assert await _verbunden_mit("aus") == (False, False)
    finally:
        _ssl_setzen(False)


async def test_ssl_bevorzugt_mit_server_ssl_ohne_blockierenden_aufruf(monkeypatch) -> None:
    """Der Fall aus dem HA-Log: asyncpg darf kein load_cert_chain mehr aufrufen."""
    import ssl as ssl_module

    def verboten(*_a, **_k):
        raise AssertionError("load_cert_chain in der Hauptschleife aufgerufen")

    _ssl_setzen(True)
    monkeypatch.setattr(ssl_module.SSLContext, "load_cert_chain", verboten)
    try:
        assert await _verbunden_mit("bevorzugt") == (True, True)
        assert await _verbunden_mit("erzwungen") == (True, True)
    finally:
        _ssl_setzen(False)


# ------------------------------------------- 0.1.35: Zertifikatsprüfung
# Braucht zusätzlich LZS_PG_SSL_CA (CA, die das Serverzertifikat signiert hat) und
# LZS_PG_SSL_NAME (Name im Zertifikat, z. B. localhost); HOST sollte ein anderer Name/eine
# IP für denselben Server sein, damit der Namensabgleich geprüft werden kann.

SSL_CA = os.environ.get("LZS_PG_SSL_CA")
SSL_NAME = os.environ.get("LZS_PG_SSL_NAME")
mit_zertifikat = pytest.mark.skipif(not (SSL_CA and SSL_NAME), reason="LZS_PG_SSL_CA/LZS_PG_SSL_NAME nicht gesetzt")


async def _verbinden_als(host: str, modus: str, ca: str = "") -> Datenbank:
    d = Datenbank(Verbindungsdaten(host, PORT, "postgres", "postgres", "", SCHEMA, ssl=modus, ssl_ca=ca), "test")
    await d.verbinden()
    return d


def _fremde_ca(pfad: Path) -> str:
    """Selbst signierte CA, die mit dem Server nichts zu tun hat."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fremde CA")])
    jetzt = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(jetzt - timedelta(days=1)).not_valid_after(jetzt + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    datei = pfad / "fremd.pem"
    datei.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(datei)


@mit_zertifikat
async def test_ssl_pruefen_voll_mit_passender_ca() -> None:
    _ssl_setzen(True)
    try:
        d = await _verbinden_als(SSL_NAME, "pruefen_voll", SSL_CA)
        try:
            assert await d.pool.fetchval("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()") is True
            assert (d.verschluesselt, d.zertifikat_geprueft) == (True, True)
        finally:
            await d.schliessen()
    finally:
        _ssl_setzen(False)


@mit_zertifikat
async def test_ssl_pruefen_voll_falscher_name_scheitert() -> None:
    import ssl as ssl_module
    if HOST == SSL_NAME or HOST.startswith("/"):
        pytest.skip("HOST muss ein anderer Name/eine IP als im Zertifikat sein")
    _ssl_setzen(True)
    try:
        with pytest.raises(ssl_module.SSLCertVerificationError) as fehler:
            await _verbinden_als(HOST, "pruefen_voll", SSL_CA)
        assert ist_zertifikatsfehler(fehler.value)
        d = await _verbinden_als(HOST, "pruefen_ca", SSL_CA)   # verify-ca: Name egal
        assert (d.verschluesselt, d.zertifikat_geprueft) == (True, True)
        await d.schliessen()
    finally:
        _ssl_setzen(False)


@mit_zertifikat
async def test_ssl_pruefen_fremde_ca_scheitert_ohne_rueckfall(tmp_path, monkeypatch) -> None:
    import ssl as ssl_module
    fremd = _fremde_ca(tmp_path)
    _ssl_setzen(True)
    try:
        for modus in ("pruefen_ca", "pruefen_voll"):
            d = Datenbank(Verbindungsdaten(SSL_NAME, PORT, "postgres", "postgres", "", SCHEMA,
                                           ssl=modus, ssl_ca=fremd), "test")
            versuche = []
            orig = d._pool_anlegen

            async def zaehlen(ssl, _orig=orig):
                versuche.append(ssl)
                return await _orig(ssl)

            monkeypatch.setattr(d, "_pool_anlegen", zaehlen)
            with pytest.raises(ssl_module.SSLCertVerificationError):
                await d.verbinden()
            assert len(versuche) == 1 and versuche[0] is not False   # kein unverschlüsselter Versuch
        # erzwungen prüft nicht: dieselbe fremde CA stört nicht – verschlüsselt, aber nicht geprüft
        d = await _verbinden_als(SSL_NAME, "erzwungen", fremd)
        assert (d.verschluesselt, d.zertifikat_geprueft) == (True, False)
        await d.schliessen()
    finally:
        _ssl_setzen(False)


@mit_zertifikat
async def test_ssl_pruefen_ohne_server_ssl_scheitert() -> None:
    _ssl_setzen(False)
    for modus in ("pruefen_ca", "pruefen_voll"):
        with pytest.raises(ConnectionError):
            await _verbinden_als(SSL_NAME, modus, SSL_CA)


# ------------------------------------------- Runde 2 (ChatGPT, 24.11.)

async def test_erster_zustand_ist_ausfall(db) -> None:
    """Befund 7: neue Entität, erster Zustand ungültig -> in letzter_wert/aktuell sichtbar."""
    a = (await db.entitaeten_registrieren([("sensor.neu", None, "mittel")]))["sensor.neu"][0]
    await db.liefern(Lieferung([(_t(0), a, None, None, None), (_t(1), a, None, None, None)]))
    r = await _abfrage(f"SELECT zeit, wert_num, ausfall_seit FROM {SCHEMA}.letzter_wert WHERE entitaet_id = $1", a)
    assert (r[0]["zeit"], r[0]["wert_num"], r[0]["ausfall_seit"]) == (_t(0), None, _t(0))
    v = await _abfrage(f"SELECT entity_id, ausfall_seit FROM {SCHEMA}.aktuell WHERE entity_id = 'sensor.neu'")
    assert v[0]["ausfall_seit"] == _t(0)
    # danach gültig: Ausfall beendet, Wert da
    await db.liefern(Lieferung([(_t(2), a, 4.0, None, None)]))
    r = await _abfrage(f"SELECT zeit, wert_num, ausfall_seit FROM {SCHEMA}.letzter_wert WHERE entitaet_id = $1", a)
    assert (r[0]["zeit"], r[0]["wert_num"], r[0]["ausfall_seit"]) == (_t(2), 4.0, None)


async def test_letzte_werte_mit_ausfall(db) -> None:
    """Befund 6: Startbestand muss einen offenen Ausfall sehen."""
    a = (await db.entitaeten_registrieren([("sensor.x", None, "mittel")]))["sensor.x"][0]
    await db.liefern(Lieferung([(_t(0), a, 100.0, None, None), (_t(1), a, None, None, None)]))
    assert (await db.letzte_werte_laden())["sensor.x"] == (_t(0), 100.0, None, _t(1))


async def test_fehlende_datensaetze_einzeln(db) -> None:
    """Runde 3, Befund 2: nicht die erste Zeile entscheidet, sondern jeder Datensatz."""
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    lief = Lieferung([(_t(0), a, 1.0, None, None), (_t(1), a, 2.0, None, None), (_t(1), a, 2.0, None, None)])
    assert await db.fehlende_datensaetze(lief) == lief.datensaetze
    await db.liefern(lief)
    assert await db.fehlende_datensaetze(lief) == []          # Lieferprotokoll
    _psql(f"DELETE FROM {SCHEMA}.lieferung;")                  # wie nach 30 Tagen
    db._bestaetigt = None                                      # 0.1.65: nach so langer Zeit fragt lzs nicht mehr danach
    assert await db.fehlende_datensaetze(lief) == []          # Abgleich der Datensätze
    # gleiche erste Zeile, Rest fehlt
    teil = Lieferung([(_t(0), a, 1.0, None, None), (_t(5), a, 3.0, None, None), (_t(6), a, None, "x", None)])
    assert await db.fehlende_datensaetze(teil) == teil.datensaetze[1:]
    # gleiche Zeit, anderer Wert -> fehlt
    anders = Lieferung([(_t(0), a, 9.0, None, None)])
    assert await db.fehlende_datensaetze(anders) == anders.datensaetze
    # Anzahl zählt: dreimal vorhanden gewünscht, zweimal in der DB
    dreimal = Lieferung([(_t(1), a, 2.0, None, None)] * 3)
    assert await db.fehlende_datensaetze(dreimal) == [dreimal.datensaetze[2]]
    # gleicher Wert, anderer Attributsatz -> fehlt (Runde 4)
    attr = await db.attribute_registrieren([(b"h1", '{"x": 1}'), (b"h2", '{"x": 2}')])
    await db.liefern(Lieferung([(_t(8), a, 4.0, None, attr[b"h1"])]))
    _psql(f"DELETE FROM {SCHEMA}.lieferung;")
    db._bestaetigt = None
    assert await db.fehlende_datensaetze(Lieferung([(_t(8), a, 4.0, None, attr[b"h1"])])) == []
    mit_anderem = Lieferung([(_t(8), a, 4.0, None, attr[b"h2"])])
    assert await db.fehlende_datensaetze(mit_anderem) == mit_anderem.datensaetze
    # Ausfall-Zeile (beide Werte leer)
    await db.liefern(Lieferung([(_t(7), a, None, None, None)]))
    _psql(f"DELETE FROM {SCHEMA}.lieferung;")
    assert await db.fehlende_datensaetze(Lieferung([(_t(7), a, None, None, None)])) == []


async def test_startbestand_sieht_gerade_gelieferte_zeile(db) -> None:
    """Gegenprobe zum Integrationstest: letzter_wert wird in derselben Transaktion gepflegt."""
    a = (await db.entitaeten_registrieren([("sensor.a", None, "mittel")]))["sensor.a"][0]
    await db.liefern(Lieferung([(_t(3), a, 1.0, None, None)]))
    assert (await db.letzte_werte_laden())["sensor.a"][:3] == (_t(3), 1.0, None)
