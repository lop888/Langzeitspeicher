"""Datenbankzugriff: Verbindung, Schema-Prüfung, Register, Lieferung."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import functools
import inspect
import json
import logging
import math
import ssl as ssl_module
import time
import uuid

import asyncpg

from .const import (
    LEBENSZEICHEN_S,
    SCHEMA_VERSION_AUSFALL,
    SCHEMA_VERSION_FEHLER,
    SCHEMA_VERSION_IMPORT,
    SCHEMA_VERSION_MAX,
    SCHEMA_VERSION_MIN,
    SCHEMA_VERSION_RUECKSTAND,
    NOTFALL_SCHEMA_ZUSATZ,
    SCHEMA_VERSION_WERTE,
)
from .logik import schema_gueltig, summe_stimmt

_LOGGER = logging.getLogger(__name__)

SPALTEN = ("zeit", "entitaet_id", "wert_num", "wert_text", "attribut_id")
_EPOCHE = datetime(1970, 1, 1, tzinfo=UTC)
_MIKRO = timedelta(microseconds=1)

# 0.1.48: Obergrenze für jeden einzelnen Aufruf am db-server. asyncpg begrenzt den Verbindungsaufbau (10 s),
# jeden Befehl (60 s) und dessen Abbruch (60 s) – nicht aber das Schließen abgelaufener vorbereiteter Anweisungen
# (rund alle 5 min je Anweisung, in asyncpg ausdrücklich ohne Zeitlimit). Antwortet der db-server genau dort
# nicht mehr, ohne die Verbindung zu beenden (Server hängt, Netz verschluckt Pakete), wartete der Aufruf ohne
# Ende: Der Lieferlauf hielt seine Sperre, es wurde nichts mehr geliefert und nichts mehr auf die Platte
# versiegelt, bis die Verbindung von selbst abriss oder HA neu gestartet wurde. Die Grenze liegt weit über allem,
# was ein gesunder Aufruf braucht; läuft sie ab, endet der Aufruf mit TimeoutError wie bei jedem anderen Ausfall.
DB_ZEITLIMIT_S = 300


# So lange wartet das Schließen auf Aufrufe, die noch laufen, danach werden die Verbindungen getrennt
SCHLIESSEN_S = 3


def loslassen(task: asyncio.Task) -> None:
    """Abbrechen, ohne auf das Ende zu warten. Ein später Fehler daraus interessiert niemanden mehr."""
    if not task.done():
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        task.cancel()


async def hoechstens(task: asyncio.Task, sekunden: float):
    """Ergebnis von task, nach `sekunden` ein TimeoutError.

    0.1.63: asyncio.wait_for und asyncio.timeout genügen am db-server nicht: Sie warten, bis sich der Aufruf hat abbrechen
    lassen. Antwortet der db-server mitten in einem Aufruf nicht mehr (die Verbindung steht, es kommt nur nichts mehr),
    braucht asyncpg dafür noch einmal bis zu einer Minute. Beim Beenden von Home Assistant war danach keine Zeit mehr zum
    Sichern, und die Werte der letzten Sekunden gingen verloren.
    """
    try:
        await asyncio.wait({task}, timeout=sekunden)
    except asyncio.CancelledError:
        loslassen(task)
        raise
    if not task.done():
        loslassen(task)
        raise TimeoutError(f"nach {sekunden:g} s aufgegeben")
    return task.result()


def _begrenzt(fn):
    """Aufruf am db-server mit Obergrenze DB_ZEITLIMIT_S (siehe dort)."""
    @functools.wraps(fn)
    async def mit_limit(self, *args, **kwargs):
        grenze = asyncio.timeout(DB_ZEITLIMIT_S)
        try:
            async with grenze:
                return await fn(self, *args, **kwargs)
        except TimeoutError as err:
            if grenze.expired() and not str(err):
                raise TimeoutError(f"db-server antwortet nicht ({fn.__name__} nach {DB_ZEITLIMIT_S} s abgebrochen)") from err
            raise
        except (asyncpg.exceptions.SyntaxOrAccessError, SchemaFehler):
            # 0.1.65: Eine Tabelle oder Funktion fehlt. Vielleicht wird die Datenbank gerade aus einer Sicherung zurückgespielt, und diese
            # Verbindung stammt noch aus der Zeit, als sie leer war: Sie sähe nicht, wann das Einspielen fertig ist, und schriebe mittendrin.
            # Beim nächsten Mal neu verbinden, dann sieht _init_verbindung nach
            if self._pool is not None:
                await self._pool.expire_connections()
            raise
    return mit_limit


class SchemaFehler(Exception):
    """Schema fehlt, ist ungültig oder hat eine nicht passende Version.

    art: "ungueltig" (Name), "fehlt" (Schema/schema_version fehlt), "leer", "zu_alt",
    "zu_neu", "unvollstaendig" (Version passt, aber benötigte Objekte fehlen).
    """

    def __init__(self, text: str, art: str = "fehlt", fehlt: list[str] | None = None) -> None:
        super().__init__(text)
        self.art = art
        self.fehlt = list(fehlt or [])


# Objekte, ohne die nicht geschrieben werden darf (seit 0.1.30). Je Eintrag: ab welcher
# Schema-Version, Art (tabelle/funktion/spalte) und Name bzw. Signatur. Geprüft wird im
# eingestellten Schema über den Katalog (to_regclass/to_regprocedure, keine Rechte nötig).
PFLICHT_OBJEKTE: tuple[tuple[int, str, str], ...] = (
    (1, "tabelle", "entitaet"),
    (1, "tabelle", "entitaet_alias"),
    (1, "tabelle", "attribut_satz"),
    (1, "tabelle", "messung"),
    (1, "tabelle", "letzter_wert"),
    (1, "tabelle", "lieferung"),
    (1, "funktion", "register_entitaet(text,text,text)"),
    (1, "funktion", "register_attribut(bytea,jsonb)"),
    (1, "funktion", "setze_art(text[],text)"),
    (SCHEMA_VERSION_AUSFALL, "spalte", "letzter_wert.ausfall_seit"),
    # 013: behält die Fehler-Entitäten roh – ohne würden sie verdichtet
    (SCHEMA_VERSION_FEHLER, "tabelle", "roh_behalten"),
    (SCHEMA_VERSION_FEHLER, "funktion", "ausfaelle(timestamptz,timestamptz)"),
)
# Board-Skript 843 (kein eigener Schema-Stand): fehlt es, wird nur der Abgleich der
# Ausnahmen-Liste ausgelassen, geschrieben wird weiter.
AUSNAHMEN_OBJEKTE: tuple[str, ...] = (
    "fehler_ausnahmen_lesen()",
    "setze_fehler_ausnahmen(text[])",
)


class LieferFehler(Exception):
    """Die Datenbank hat andere Kontrollwerte bestätigt als gesendet."""


class RegisterFehler(RuntimeError):
    """0.1.57: Das Register lieferte für einen Eintrag keine Nummer – liegt an diesem Eintrag, nicht an der Verbindung."""


# So lange fragt lzs nach der letzten bestätigten Lieferung (der db-server hebt sie 30 Tage auf)
VORIGE_GILT_S = 20 * 86400


class Zurueckgespielt(RuntimeError):
    """0.1.65: Die Datenbank kennt die letzte bestätigte Lieferung nicht mehr – sie stammt aus einer Sicherung."""


def ist_eingabefehler(err: BaseException) -> bool:
    """Fehler, die an einzelnen Werten liegen – auch solche, die schon beim Verpacken für den Versand
    entstehen (falscher Typ, nicht als UTF-8 darstellbar).

    0.1.57: Beim Registrieren von Entitäten und Attributsätzen galt jeder Fehler als „db-server nicht
    erreichbar“. Eine einzige Entität, die der db-server nicht annimmt, hielt so die ganze Lieferung an.
    """
    if isinstance(err, (OSError, ConnectionError, TimeoutError)):
        return False
    return ist_datenfehler(err) or isinstance(err, (TypeError, ValueError, RegisterFehler))


def ist_datenfehler(err: BaseException) -> bool:
    """Fehler, die an den Daten liegen und sich durch Wiederholen nicht lösen.

    Alles andere (Verbindung weg, Zeitüberschreitung, Rechte, Server neu
    gestartet) gilt als vorübergehend und wird mit Wartezeit wiederholt.
    """
    return isinstance(err, (LieferFehler, asyncpg.exceptions.DataError,
                            asyncpg.exceptions.IntegrityConstraintViolationError))


def ist_unbekannte_nummer(err: BaseException) -> bool:
    """0.1.65: Die Entität zu einer Nummer gibt es in der Datenbank nicht (mehr)."""
    return isinstance(err, asyncpg.exceptions.ForeignKeyViolationError)


def ist_verbindungsfehler(err: BaseException) -> bool:
    """0.1.61: db-server nicht erreichbar, startet gerade oder hat die Verbindung beendet – es liegt nicht an dem,
    was gesendet wurde. Ein neuer Versuch kostet dann fast nichts."""
    return isinstance(err, (OSError, TimeoutError, asyncpg.exceptions.InterfaceError,
                            asyncpg.exceptions.PostgresConnectionError,
                            asyncpg.exceptions.OperatorInterventionError))


def _mikrosekunden(zeit: datetime) -> int:
    return (zeit - _EPOCHE) // _MIKRO


@dataclass
class Lieferung:
    """Ein abgeschlossenes Paket. Wird bis zur Bestätigung unverändert wiederholt."""

    datensaetze: list[tuple]
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    versuche: int = 0
    datenfehler: int = 0
    letzter_fehler: str | None = None
    # 0.1.41: Bedeutung der Nummern (Registeridentität): Nummer -> [entity_id, Einheit, Art],
    # Attributsatz-Nummer -> [Hash hex, JSON]. Damit wird vor dem Senden geprüft, ob die Nummern im
    # aktuellen Ziel dasselbe bedeuten – nach einem DB-Wechsel werden sie über die Namen neu zugeordnet.
    namen: dict | None = None
    attr: dict | None = None
    # 0.1.43: Lieferung ohne Namen aus einem anderen Ziel (DB gewechselt) – Nummern nicht prüfbar, nie senden
    ziel_alt: str | None = None
    # 0.1.65: liegt ganz in der Quarantäne, weil einzelne Zeilen nicht gehen; die brauchbaren stehen noch nicht alle in der DB
    teilen: bool = False

    @property
    def zeilen(self) -> int:
        return len(self.datensaetze)

    @property
    def summe(self) -> float:
        return float(sum(r[2] for r in self.datensaetze if r[2] is not None))

    @property
    def von(self) -> datetime | None:
        return min((r[0] for r in self.datensaetze), default=None)

    @property
    def bis(self) -> datetime | None:
        return max((r[0] for r in self.datensaetze), default=None)

    def kontrollwerte(self) -> dict:
        """Zusätzliche Kontrollwerte gegen falsche Zuordnung und falsche Zeiten.

        Die Summe allein erkennt keine vertauschten Werte. Die gewichtete Summe
        (Wert mal Entitätsnummer) erkennt Werte bei der falschen Entität, die
        Zeitsumme in Mikrosekunden falsche Zeitstempel. Beides ist exakt bzw.
        mit Fließkomma-Toleranz vergleichbar und kostet praktisch nichts.
        """
        return {
            "id_summe": sum(int(r[1]) for r in self.datensaetze),
            "gewichtet": float(sum(r[2] * r[1] for r in self.datensaetze if r[2] is not None)),
            "zeit_summe": sum(_mikrosekunden(r[0]) for r in self.datensaetze),
        }

    def als_json(self) -> dict:
        return {
            "id": str(self.id),
            "versuche": self.versuche,
            "datenfehler": self.datenfehler,
            "letzter_fehler": self.letzter_fehler,
            "datensaetze": [[r[0].isoformat(), r[1], r[2], r[3], r[4]] for r in self.datensaetze],
            **({"namen": {str(k): v for k, v in self.namen.items()}} if self.namen else {}),
            **({"attr": {str(k): v for k, v in self.attr.items()}} if self.attr else {}),
            **({"ziel_alt": self.ziel_alt} if self.ziel_alt else {}),
            **({"teilen": True} if self.teilen else {}),
        }

    @classmethod
    def aus_json(cls, d: dict) -> Lieferung:
        return cls(
            datensaetze=[(datetime.fromisoformat(r[0]), r[1], r[2], r[3], r[4]) for r in d["datensaetze"]],
            id=uuid.UUID(d["id"]),
            versuche=d.get("versuche", 0),
            datenfehler=d.get("datenfehler", 0),
            letzter_fehler=d.get("letzter_fehler"),
            namen={int(k): list(v) for k, v in d["namen"].items()} if d.get("namen") else None,
            attr={int(k): list(v) for k, v in d["attr"].items()} if d.get("attr") else None,
            ziel_alt=d.get("ziel_alt"),
            teilen=d.get("teilen") is True,
        )

    @classmethod
    def aus_json_geprueft(cls, d: dict) -> Lieferung:
        """0.1.63: Wie aus_json, aber jeder Wert muss die Form haben, in der diese Integration ihn schreibt (ValueError)."""
        if not isinstance(d, dict) or not isinstance(d.get("id"), str):
            raise ValueError("Lieferung ohne ID")
        zeilen = d.get("datensaetze")
        if not isinstance(zeilen, list) or not zeilen:
            raise ValueError("Lieferung ohne Datensätze")
        for r in zeilen:
            if not isinstance(r, list) or len(r) != 5:
                raise ValueError("Datensatz hat nicht die erwarteten 5 Felder")
            zeit, nr, num, text, attr = r
            if not isinstance(zeit, str) or datetime.fromisoformat(zeit).utcoffset() is None:
                raise ValueError(f"Zeit fehlt oder ist ohne Zeitzone: {zeit!r}")
            if type(nr) is not int or not 0 < nr < 2**31:
                raise ValueError(f"Nummer der Entität unbrauchbar: {nr!r}")
            if attr is not None and (type(attr) is not int or not 0 < attr < 2**31):
                raise ValueError(f"Nummer des Attributsatzes unbrauchbar: {attr!r}")
            if num is not None and (type(num) not in (int, float) or not math.isfinite(num)):
                raise ValueError(f"Messwert ist keine endliche Zahl: {num!r}")
            if text is not None:
                if not isinstance(text, str) or "\x00" in text:
                    raise ValueError("Textwert ist kein Text")
                text.encode("utf-8")
        for feld, laenge in (("namen", 3), ("attr", 2)):
            v = d.get(feld)
            if v and not (isinstance(v, dict) and all(
                    str(k).isdigit() and isinstance(m, list) and len(m) == laenge and isinstance(m[0], str)
                    and isinstance(m[-1], str) and (laenge == 2 or m[1] is None or isinstance(m[1], str)) for k, m in v.items())):
                raise ValueError(f"Angaben zu den Nummern ({feld}) unbrauchbar")
        for m in (d.get("attr") or {}).values():
            bytes.fromhex(m[0])
        text = {k: d.get(k) if isinstance(d.get(k), str) else None for k in ("letzter_fehler", "ziel_alt")}
        zahl = {k: d.get(k) if type(d.get(k)) is int else 0 for k in ("versuche", "datenfehler")}
        return cls.aus_json({**d, **text, **zahl})

    def mit_meta(self, quelle: Lieferung) -> Lieferung:
        """Bedeutung der Nummern von einer anderen Lieferung übernehmen (Teil-Lieferungen)."""
        self.namen, self.attr, self.ziel_alt = quelle.namen, quelle.attr, quelle.ziel_alt
        return self


# SSL-Modi (Werte wie in der Konfiguration gespeichert) und was sie garantieren:
#   aus           unverschlüsselt.
#   bevorzugt     wie libpq "prefer": verschlüsselt, wenn der Server TLS anbietet, sonst (nur bei
#                 ausdrücklicher Ablehnung durch den Server) unverschlüsselt. Server NICHT geprüft.
#   erzwungen     wie libpq "require": immer verschlüsselt. Server NICHT geprüft – schützt vor
#                 Mitlesen, nicht vor einem Angreifer, der sich als db-server ausgibt.
#   pruefen_ca    wie libpq "verify-ca" (0.1.35): verschlüsselt, das Serverzertifikat muss von der
#                 eingestellten CA (sonst den Stammzertifikaten des Systems) signiert sein.
#                 Der Servername wird nicht verglichen.
#   pruefen_voll  wie libpq "verify-full" (0.1.35): wie pruefen_ca, zusätzlich muss der
#                 eingestellte Server (Name oder IP) im Zertifikat stehen. Nur dieser Modus
#                 authentifiziert den Server vollständig.
SSL_BEVORZUGT = "bevorzugt"
SSL_ERZWUNGEN = "erzwungen"
SSL_PRUEFEN_CA = "pruefen_ca"
SSL_PRUEFEN_VOLL = "pruefen_voll"
SSL_AUS = "aus"
SSL_MODI = (SSL_BEVORZUGT, SSL_ERZWUNGEN, SSL_PRUEFEN_CA, SSL_PRUEFEN_VOLL, SSL_AUS)
SSL_GEPRUEFT = (SSL_PRUEFEN_CA, SSL_PRUEFEN_VOLL)


def ssl_kontext(modus: str = SSL_BEVORZUGT, ca_datei: str | None = None) -> ssl_module.SSLContext:
    """TLS-Kontext für den Modus (siehe SSL_MODI).

    Wird einmal im Executor gebaut (liest ggf. die CA-Datei) und dann für alle Verbindungen
    genutzt. Ohne fertigen Kontext baut asyncpg bei jeder Verbindung selbst einen und sucht
    dabei in der Hauptschleife nach ~/.postgresql/postgresql.crt (HA meldet das als
    blockierenden Aufruf). Eine fehlende oder ungültige CA-Datei wirft OSError/ssl.SSLError.
    """
    ctx = ssl_module.SSLContext(ssl_module.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl_module.TLSVersion.TLSv1_2
    if modus not in SSL_GEPRUEFT:
        ctx.check_hostname = False
        ctx.verify_mode = ssl_module.CERT_NONE
        return ctx
    ctx.check_hostname = modus == SSL_PRUEFEN_VOLL
    ctx.verify_mode = ssl_module.CERT_REQUIRED
    if ca_datei:
        ctx.load_verify_locations(cafile=ca_datei)
    else:
        ctx.load_default_certs(ssl_module.Purpose.SERVER_AUTH)
    return ctx


def ist_zertifikatsfehler(err: BaseException) -> bool:
    """Server-Zertifikat abgelehnt (nicht von der CA, Name passt nicht, abgelaufen)."""
    while err is not None:
        if isinstance(err, ssl_module.SSLCertVerificationError):
            return True
        err = err.__cause__ or err.__context__
    return False


TLS_WARN_TAGE = 30   # Ampel gelb, wenn das Serverzertifikat früher abläuft


def zertifikat_lesen(der: bytes) -> dict:
    """Kerndaten des Serverzertifikats (DER) für die Ampel; nie eine Ausnahme."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.x509.oid import NameOID

        cert = x509.load_der_x509_certificate(der)

        def _name(n, oid):
            werte = n.get_attributes_for_oid(oid)
            return werte[0].value if werte else None

        ou = _name(cert.subject, NameOID.ORGANIZATIONAL_UNIT_NAME) or ""
        nr = ou.rsplit(" ", 1)[-1] if ou.startswith("Zertifikat ") else None
        bis = cert.not_valid_after_utc
        fp = cert.fingerprint(hashes.SHA256()).hex().upper()
        return {
            "zertifikat_nr": int(nr) if nr and nr.isdigit() else None,
            "zertifikat_cn": _name(cert.subject, NameOID.COMMON_NAME),
            "aussteller": _name(cert.issuer, NameOID.COMMON_NAME),
            "gueltig_ab": cert.not_valid_before_utc.isoformat(),
            "gueltig_bis": bis.isoformat(),
            "tage_rest": int((bis - datetime.now(UTC)).total_seconds() // 86400),
            "fingerprint": ":".join(fp[i:i + 2] for i in range(0, 16, 2)) + "…",
        }
    except Exception as err:  # noqa: BLE001 – Anzeige darf nie den Betrieb stören
        return {"zertifikat_fehler": str(err)}


def tls_ampel(stand: dict, verbunden: bool) -> tuple[str, str]:
    """(gruen|gelb|rot, Grund) aus dem TLS-Stand."""
    if not verbunden:
        return "rot", "keine Verbindung zum db-server"
    if stand.get("fehler"):
        return "gelb", f"TLS-Stand nicht abfragbar: {stand['fehler']}"
    if not stand:
        return "gelb", "noch nicht geprüft"
    if stand.get("verschluesselt") is False or stand.get("server_ssl") is False:
        return "rot", "Verbindung unverschlüsselt"
    if not stand.get("zertifikat_geprueft"):
        return "gelb", f"verschlüsselt, Server aber nicht geprüft (Modus {stand.get('modus')})"
    # 0.1.39 (Prüfrunde 7): Grün nur mit vollständigen Angaben – fehlende Restlaufzeit,
    # TLS-Version oder ein Lesefehler beim Zertifikat sind gelb, nicht stillschweigend grün
    if stand.get("zertifikat_fehler"):
        return "gelb", f"Serverzertifikat nicht lesbar: {stand['zertifikat_fehler']}"
    tage = stand.get("tage_rest")
    if tage is None:
        return "gelb", "Restlaufzeit des Serverzertifikats unbekannt"
    if tage < TLS_WARN_TAGE:
        return "gelb", f"Serverzertifikat läuft in {tage} Tagen ab – Rotation prüfen"
    version = stand.get("tls_version")
    if not version:
        return "gelb", "TLS-Version unbekannt"
    if version != "TLSv1.3":
        return "gelb", f"nur {version}"
    nr = stand.get("zertifikat_nr")
    return "gruen", f"{version}, Zertifikat{f' Nr. {nr}' if nr else ''} von eigener CA geprüft"


@dataclass
class Verbindungsdaten:
    host: str
    port: int
    database: str
    user: str
    password: str
    schema: str
    ssl: str = SSL_BEVORZUGT
    ssl_ca: str = ""    # PEM-Datei (absoluter Pfad), nur für pruefen_ca/pruefen_voll


class Datenbank:
    """Dünne Schicht über asyncpg. Alle Schemaänderungen passieren auf dem db-server."""

    def __init__(self, daten: Verbindungsdaten, quelle: str) -> None:
        if not schema_gueltig(daten.schema):
            raise SchemaFehler(f"Ungültiger Schemaname: {daten.schema!r}", art="ungueltig")
        self._d = daten
        self._quelle = quelle
        # 0.1.43: Kennung des Ziels (ohne Zugangsdaten) – erkennt einen Wechsel der DB zwischen zwei Starts
        self.ziel = f"{daten.host}:{daten.port}/{daten.database}/{daten.schema}"
        self._pool: asyncpg.Pool | None = None
        self.version: int | None = None
        self._bestaetigt: tuple[uuid.UUID, float] | None = None      # 0.1.65: letzte bestätigte Lieferung und wann, siehe _vorige
        # 0.1.33: zuletzt auf dem Server gelesene Version, auch wenn sie nicht passt
        self.version_server: int | None = None
        self.schema_info: dict = {}
        # 843 vorhanden (Ausnahmen-Abgleich möglich); None = noch nicht geprüft
        self.mit_ausnahmen: bool | None = None
        # 0.1.54: SQL 880 vorhanden (Sperre der Notfall-API setzbar); None = noch nicht geprüft
        self.mit_notfall: bool | None = None
        self.verschluesselt: bool | None = None
        # 0.1.35: True nur in den Prüf-Modi nach erfolgreichem TLS-Handshake
        self.zertifikat_geprueft: bool | None = None

    @property
    def ssl_modus(self) -> str:
        return self._d.ssl

    @_begrenzt
    async def tls_abfragen(self) -> dict:
        """0.1.38: TLS-Stand einer Pool-Verbindung für die TLS-Ampel.

        Version/Cipher sagt der Server (pg_stat_ssl der eigenen Verbindung), das
        Serverzertifikat liest die Integration aus ihrer eigenen TLS-Sitzung. Pool-Verbindungen
        leben länger als ein Zertifikat: Nach einer Rotation zeigt die Ampel das neue erst,
        wenn die Verbindung erneuert wurde (spätestens beim HA-Neustart).
        """
        stand: dict = {"modus": self._d.ssl, "verschluesselt": self.verschluesselt,
                       "zertifikat_geprueft": self.zertifikat_geprueft,
                       "geprueft": datetime.now(UTC).isoformat(timespec="seconds")}
        async with self.pool.acquire() as con:
            row = await con.fetchrow(
                "SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
            roh = getattr(con, "_con", con)
            transport = getattr(roh, "_transport", None)
            ssl_obj = transport.get_extra_info("ssl_object") if transport is not None else None
        if row is not None:
            stand.update(server_ssl=row["ssl"], tls_version=row["version"], cipher=row["cipher"])
        der = None
        if ssl_obj is not None:
            try:
                der = ssl_obj.getpeercert(binary_form=True)
            except (ValueError, AttributeError):
                der = None
        if der:
            stand.update(zertifikat_lesen(der))
        return stand

    @property
    def schema(self) -> str:
        return self._d.schema

    @property
    def mit_ausfall(self) -> bool:
        return self.version is not None and self.version >= SCHEMA_VERSION_AUSFALL

    @property
    def mit_fehler(self) -> bool:
        """Fehler-Entitäten erst, wenn SQL 013 sie auf dem Server roh behält."""
        return self.version is not None and self.version >= SCHEMA_VERSION_FEHLER

    @property
    def mit_import(self) -> bool:
        """0.1.45: Import ins Archiv erst mit SQL 016 (Rohdaten gehen auch ohne)."""
        return self.version is not None and self.version >= SCHEMA_VERSION_IMPORT

    # ------------------------------------------------------------ Export (0.1.62)

    @property
    def mit_werte(self) -> bool:
        """Der Writer darf werte() erst mit SQL 014 aufrufen."""
        return self.version is not None and self.version >= SCHEMA_VERSION_WERTE

    @_begrenzt
    async def werte(self, entity_id: str, von: datetime, bis: datetime, stufe: str) -> list[tuple]:
        """Zeilen (zeit, wert, text_wert, status) aus werte() in der verlangten Stufe (roh, 15, 60, tag).

        Nur lesend. Alle fünf Argumente ausdrücklich: So ist der Aufruf eindeutig, auch wenn auf einem
        Server noch die ältere Fassung mit vier Argumenten liegt.
        """
        rows = await self.pool.fetch(
            "SELECT zeit, wert, text_wert, status FROM werte($1::text, $2::timestamptz, $3::timestamptz, "
            "$4::text, NULL::int)", entity_id, von, bis, stufe)
        return [(r["zeit"], r["wert"], r["text_wert"], r["status"]) for r in rows]

    # ------------------------------------------------------------ Import (0.1.45)

    @_begrenzt
    async def import_grenzen(self) -> tuple[datetime | None, datetime | None]:
        """(start_neu, roh_geloescht_bis). Ohne SQL 016 nur start_neu (der Writer darf die
        Tabelle einstellung nicht lesen, start_neu() aber aufrufen)."""
        if self.mit_import:
            r = await self.pool.fetchrow("SELECT start_neu, roh_geloescht_bis FROM import_grenzen()")
            return (r["start_neu"], r["roh_geloescht_bis"]) if r else (None, None)
        return await self.pool.fetchval("SELECT start_neu()"), None

    @_begrenzt
    async def datenluecken(self, von: datetime, bis: datetime) -> list[tuple[datetime, datetime]]:
        """Abgeschlossene Datenlücken (Beginn, Ende), die in (von, bis) enden oder beginnen: Lücken von mehr als
        5 Minuten in der Kette der Lebenszeichen – dieselbe Rechnung wie in werte() (_luecken, SQL 018), das nur den
        Beginn ausgibt. Das Lieferprotokoll reicht 30 Tage zurück, die Rohdaten rund zehn."""
        rows = await self.pool.fetch(
            """SELECT x.bis_vorher, x.von FROM (
                   SELECT l.von, max(l.bis) OVER (ORDER BY l.von ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
                          AS bis_vorher
                   FROM lieferung l
                   WHERE l.zeilen_soll = 0 AND l.von < $2
                     AND l.von >= coalesce((SELECT max(l2.von) FROM lieferung l2
                                            WHERE l2.zeilen_soll = 0 AND l2.von < $1::timestamptz - INTERVAL '1 day'),
                                           $1::timestamptz - INTERVAL '1 day')) x
               WHERE x.von > x.bis_vorher + INTERVAL '5 minutes' AND x.von > $1
               ORDER BY x.von""", von, bis)
        return [(r["bis_vorher"], r["von"]) for r in rows]

    @_begrenzt
    async def roh_zeiten(self, nummern: list[int], von: datetime, bis: datetime) -> list[tuple[int, datetime]]:
        """Zeitpunkte der schon vorhandenen Rohzeilen dieser Entitäten in [von, bis)."""
        if not nummern:
            return []
        rows = await self.pool.fetch(
            "SELECT entitaet_id, zeit FROM messung WHERE entitaet_id = ANY($1::int[]) AND zeit >= $2 AND zeit < $3",
            nummern, von, bis)
        return [(r["entitaet_id"], r["zeit"]) for r in rows]

    @_begrenzt
    async def roh_entitaeten(self, nummern: list[int], von: datetime, bis: datetime) -> list[int]:
        """Nummern der Entitäten, die in [von, bis) mindestens eine Rohzeile haben."""
        if not nummern:
            return []
        rows = await self.pool.fetch(
            "SELECT entitaet_id FROM messung WHERE entitaet_id = ANY($1::int[]) AND zeit >= $2 AND zeit < $3 "
            "GROUP BY entitaet_id", nummern, von, bis)
        return [r["entitaet_id"] for r in rows]

    @_begrenzt
    async def archiv_importieren(self, zeilen: list[tuple], quelle: str) -> int:
        """Stundenwerte (Nummer, Stunde, summe, anzahl, letzter, letzter_text) ins Archiv (SQL 016).
        Rückgabe: neu eingefügte Stunden; schon vorhandene bleiben unverändert."""
        if not zeilen:
            return 0
        return await self.pool.fetchval(
            "SELECT archiv_importieren($1::int[], $2::timestamptz[], $3::float8[], $4::bigint[], $5::float8[], "
            "$6::text[], $7)",
            [z[0] for z in zeilen], [z[1] for z in zeilen], [z[2] for z in zeilen], [z[3] for z in zeilen],
            [z[4] for z in zeilen], [z[5] for z in zeilen], quelle)

    @_begrenzt
    async def import_bestand(self, nummern: list[int], von: datetime, bis: datetime) -> tuple[int, int | None]:
        """Was lzs in [von, bis) schon hat: (Rohzeilen, Archivstunden – ohne SQL 016 unbekannt)."""
        if not nummern:
            return 0, 0
        if self.mit_import:
            r = await self.pool.fetchrow("SELECT roh, archiv FROM import_bestand($1::int[], $2, $3)", nummern, von, bis)
            return int(r["roh"]), int(r["archiv"])
        n = await self.pool.fetchval(
            "SELECT count(*) FROM messung WHERE entitaet_id = ANY($1::int[]) AND zeit >= $2 AND zeit < $3",
            nummern, von, bis)
        return int(n), None

    async def verbinden(self) -> None:
        if self._d.ssl == SSL_AUS:
            self._pool = await self._pool_anlegen(False)
            self.verschluesselt = self.zertifikat_geprueft = False
            return
        ctx = await asyncio.get_running_loop().run_in_executor(
            None, ssl_kontext, self._d.ssl, self._d.ssl_ca or None)
        try:
            self._pool = await self._pool_anlegen(ctx)
            self.verschluesselt = True
            self.zertifikat_geprueft = self._d.ssl in SSL_GEPRUEFT
        except ConnectionError as err:
            # Nur die eindeutige Ablehnung durch den Server ("rejected SSL upgrade")
            # erlaubt bei "bevorzugt" den Rückfall; Störungen beim TLS-Aufbau nicht.
            if self._d.ssl != SSL_BEVORZUGT or "rejected ssl upgrade" not in str(err).lower():
                raise
            _LOGGER.info("Server %s bietet kein SSL an, Verbindung unverschlüsselt", self._d.host)
            self._pool = await self._pool_anlegen(False)
            self.verschluesselt = self.zertifikat_geprueft = False

    async def _pool_anlegen(self, ssl) -> asyncpg.Pool:
        # 0.1.61: Seit asyncpg 0.32 hält der Pool min_size Verbindungen dauernd selbst offen. Fällt der db-server
        # aus, versuchte er es neben lzs her alle paar Sekunden erneut und schrieb jedes Mal eine Warnung samt
        # Traceback ins HA-Log. init_size öffnet wie bisher eine zum Start, danach verbindet nur lzs.
        neu = "init_size" in inspect.signature(asyncpg.create_pool).parameters
        groesse = {"init_size": 1, "min_size": 0} if neu else {"min_size": 1}
        return await asyncpg.create_pool(
            ssl=ssl,
            host=self._d.host,
            port=self._d.port,
            database=self._d.database,
            user=self._d.user,
            password=self._d.password,
            **groesse,
            max_size=2,
            # Verbindungsaufbau: nicht 60 s (asyncpg-Standard) hängen, wenn der db-server
            # nicht antwortet – mit SSL-Rückfall wären es sonst bis zu 2 × 60 s
            timeout=10,
            command_timeout=60,
            server_settings={
                # Schemaname ist geprüft (nur [a-z0-9_]); public: TimescaleDB-Funktionen
                "search_path": f'"{self._d.schema}", public',
                "application_name": self._quelle,
                # 0.1.61: Bestätigt heißt gesichert. Ist synchronous_commit am db-server ausgeschaltet (oft für mehr
                # Tempo empfohlen), meldet er eine Lieferung als fertig, bevor sie auf seiner Platte steht; stürzt er
                # in dieser halben Sekunde ab, ist sie weg – und in HA schon aus dem Puffer gelöscht.
                "synchronous_commit": "on",
            },
            init=self._init_verbindung,
        )

    @staticmethod
    async def _init_verbindung(con: asyncpg.Connection) -> None:
        # 0.1.65: Zwischen timescaledb_pre_restore() und timescaledb_post_restore() verteilt TimescaleDB neue Zeilen nicht, und die
        # Tabellen haben noch keine Schlüssel. Was lzs da schreibt, stört das Einspielen: warten wie bei einem Ausfall
        if await con.fetchval("SELECT current_setting('timescaledb.restoring', true)") == "on":
            raise ConnectionError("Die Datenbank wird gerade aus einer Sicherung zurückgespielt")
        await con.set_type_codec(
            "jsonb",
            encoder=lambda v: v if isinstance(v, str) else json.dumps(v, default=str),
            decoder=json.loads,
            schema="pg_catalog",
        )

    async def schliessen(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            try:
                await asyncio.wait_for(pool.close(), timeout=SCHLIESSEN_S)
            except Exception:  # noqa: BLE001 – beim Schließen nichts mehr retten
                pool.terminate()

    @property
    def verbunden(self) -> bool:
        return self._pool is not None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Keine Verbindung")
        return self._pool

    @_begrenzt
    async def schema_pruefen(self) -> int:
        """Version genau aus dem konfigurierten Schema lesen (nicht über den Suchpfad)."""
        vorhanden = await self.pool.fetchval(
            "SELECT to_regclass(format('%I.schema_version', $1::text)) IS NOT NULL", self._d.schema
        )
        if not vorhanden:
            raise SchemaFehler(f"Schema '{self._d.schema}' fehlt oder hat keine Tabelle schema_version")
        version = await self.pool.fetchval(f'SELECT max(version) FROM "{self._d.schema}".schema_version')
        self.version_server = version
        if version is None:
            raise SchemaFehler(f"schema_version in '{self._d.schema}' ist leer", art="leer")
        if version < SCHEMA_VERSION_MIN:
            raise SchemaFehler(
                f"Schema-Version {version} auf dem Server ist zu alt, diese Integration braucht "
                f"{SCHEMA_VERSION_MIN} bis {SCHEMA_VERSION_MAX} – fehlende SQL-Skripte einspielen",
                art="zu_alt",
            )
        if version > SCHEMA_VERSION_MAX:
            raise SchemaFehler(
                f"Schema-Version {version} auf dem Server ist neuer als diese Integration "
                f"({SCHEMA_VERSION_MIN} bis {SCHEMA_VERSION_MAX}) – Integration aktualisieren",
                art="zu_neu",
            )
        fehlt = await self._objekte_fehlend(
            [f"{a}:{n}" for ab, a, n in PFLICHT_OBJEKTE if version >= ab])
        if fehlt:
            raise SchemaFehler(
                f"Schema-Version {version}, aber in '{self._d.schema}' fehlt: {', '.join(fehlt)} "
                "– SQL-Skript unvollständig eingespielt?",
                art="unvollstaendig", fehlt=fehlt,
            )
        self.mit_ausnahmen = not await self._objekte_fehlend([f"funktion:{n}" for n in AUSNAHMEN_OBJEKTE])
        self.mit_notfall = await self._notfall_vorhanden()
        self.version = version
        # Seit 0.1.22: Angaben zum zuletzt eingespielten SQL-Skript fürs Board. Die Spalte
        # "erstellt" gibt es erst ab Skript 012 - to_jsonb liefert sonst einfach null.
        try:
            zeile = await self.pool.fetchrow(
                f'SELECT version, skript, eingespielt, to_jsonb(s) ->> \'erstellt\' AS erstellt '
                f'FROM "{self._d.schema}".schema_version s ORDER BY version DESC LIMIT 1'
            )
            self.schema_info = {
                "version": zeile["version"],
                "skript": zeile["skript"],
                "eingespielt": zeile["eingespielt"].isoformat() if zeile["eingespielt"] else None,
                "erstellt": zeile["erstellt"],
            } if zeile else {}
        except Exception as err:  # nur Anzeige - darf den Start nie verhindern
            self.schema_info = {"fehler": str(err)}
        return version

    async def _objekte_fehlend(self, objekte: list[str]) -> list[str]:
        """Welche der Objekte ("art:name") fehlen im eingestellten Schema? Reihenfolge bleibt."""
        if not objekte:
            return []
        rows = await self.pool.fetch(
            """SELECT u.o, u.i FROM unnest($2::text[]) WITH ORDINALITY AS u(o, i)
               WHERE NOT CASE split_part(u.o, ':', 1)
                   WHEN 'tabelle'  THEN to_regclass(format('%I.%I', $1::text, split_part(u.o, ':', 2))) IS NOT NULL
                   WHEN 'funktion' THEN to_regprocedure(format('%I.', $1::text) || split_part(u.o, ':', 2)) IS NOT NULL
                   WHEN 'spalte'   THEN EXISTS (
                       SELECT 1 FROM pg_attribute
                       WHERE attrelid = to_regclass(format('%I.%I', $1::text,
                                                           split_part(split_part(u.o, ':', 2), '.', 1)))
                         AND attname = split_part(split_part(u.o, ':', 2), '.', 2)
                         AND NOT attisdropped)
                   ELSE false END
               ORDER BY u.i""",
            self._d.schema, objekte,
        )
        return [r["o"].split(":", 1)[1] for r in rows]

    @_begrenzt
    async def register_laden(self) -> dict[str, tuple[int, str, str | None]]:
        """entity_id/Alias -> (Nummer, Art, Einheit)."""
        reg: dict[str, tuple[int, str, str | None]] = {}
        letzte = await self.pool.fetchval(
            "SELECT id FROM lieferung WHERE empfangen > now() - INTERVAL '10 days' ORDER BY empfangen DESC LIMIT 1")
        self._bestaetigt = (letzte, time.monotonic()) if letzte is not None else None
        for r in await self.pool.fetch("SELECT entity_id, id, art, einheit FROM entitaet"):
            reg[r["entity_id"]] = (r["id"], r["art"], r["einheit"])
        for r in await self.pool.fetch(
            "SELECT a.alias, e.id, e.art, e.einheit FROM entitaet_alias a JOIN entitaet e ON e.id = a.entitaet_id"
        ):
            reg[r["alias"]] = (r["id"], r["art"], r["einheit"])
        return reg

    @_begrenzt
    async def art_fest_laden(self) -> set[str]:
        """Entitäten, deren Art festgelegt ist (wird nie automatisch geändert)."""
        return {r["entity_id"] for r in await self.pool.fetch(
            """SELECT entity_id FROM entitaet WHERE art_fest
               UNION SELECT a.alias FROM entitaet_alias a
                     JOIN entitaet e ON e.id = a.entitaet_id WHERE e.art_fest""")}

    @_begrenzt
    async def alias_laden(self) -> dict[str, str]:
        """Alias -> eigentliche entity_id (setze_art kennt nur diese)."""
        return {r["alias"]: r["entity_id"] for r in await self.pool.fetch(
            "SELECT a.alias, e.entity_id FROM entitaet_alias a JOIN entitaet e ON e.id = a.entitaet_id")}

    @_begrenzt
    async def letzte_werte_laden(
        self,
    ) -> dict[str, tuple[datetime, float | None, str | None, datetime | None]]:
        """Letzter gültiger Wert je Entität plus Beginn eines laufenden Ausfalls (für den Startbestand)."""
        ausfall = "l.ausfall_seit" if self.mit_ausfall else "NULL::timestamptz"
        rows = await self.pool.fetch(
            f"SELECT e.entity_id, l.zeit, l.wert_num, l.wert_text, {ausfall} AS ausfall_seit "
            "FROM letzter_wert l JOIN entitaet e ON e.id = l.entitaet_id"
        )
        return {r["entity_id"]: (r["zeit"], r["wert_num"], r["wert_text"], r["ausfall_seit"]) for r in rows}

    @_begrenzt
    async def zeilen_bis(self, fragen: list[tuple[int, datetime]]) -> list[tuple | None]:
        """0.1.63: Je (Nummer, Zeit) die letzte Rohzeile bis dahin: (zeit, wert_num, wert_text) oder None. Gleiche
        Reihenfolge wie die Fragen."""
        if not fragen:
            return []
        rows = await self.pool.fetch(
            """SELECT m.zeit, m.wert_num, m.wert_text
               FROM unnest($1::int[], $2::timestamptz[]) WITH ORDINALITY AS u(e, z, i)
               LEFT JOIN LATERAL (SELECT zeit, wert_num, wert_text FROM messung
                                  WHERE entitaet_id = u.e AND zeit <= u.z ORDER BY zeit DESC LIMIT 1) m ON true
               ORDER BY u.i""", [f[0] for f in fragen], [f[1] for f in fragen])
        return [None if r["zeit"] is None else (r["zeit"], r["wert_num"], r["wert_text"]) for r in rows]

    @_begrenzt
    async def fehlende_datensaetze(self, lief: Lieferung) -> list[tuple]:
        """Welche Datensätze dieser Lieferung fehlen in der DB?

        Kennt das Lieferprotokoll die ID, ist alles da. Sonst wird jeder Datensatz
        einzeln gesucht (Entität, Zeit, Zahl, Text und Attributsatz gleich). Mehrfach gleiche
        Datensätze werden mit ihrer Anzahl verglichen. Ergebnis in der
        ursprünglichen Reihenfolge; leer = vollständig vorhanden.
        """
        if not lief.datensaetze:
            return []
        if await self.pool.fetchval("SELECT EXISTS (SELECT 1 FROM lieferung WHERE id = $1)", lief.id):
            return []
        ds = lief.datensaetze
        rows = await self.pool.fetch(
            """WITH l AS (
                   SELECT u.*, row_number() OVER (PARTITION BY u.z, u.e, u.n, u.t, u.a ORDER BY u.i) AS rn
                   FROM unnest($1::timestamptz[], $2::int[], $3::float8[], $4::text[], $5::int[])
                        WITH ORDINALITY AS u(z, e, n, t, a, i))
               SELECT l.i FROM l
               WHERE l.rn > (SELECT count(*) FROM messung m
                             WHERE m.entitaet_id = l.e AND m.zeit = l.z
                               AND m.wert_num IS NOT DISTINCT FROM l.n
                               AND m.wert_text IS NOT DISTINCT FROM l.t
                               AND m.attribut_id IS NOT DISTINCT FROM l.a)
               ORDER BY l.i""",
            [r[0] for r in ds], [int(r[1]) for r in ds], [r[2] for r in ds], [r[3] for r in ds],
            [r[4] for r in ds],
        )
        return [ds[r["i"] - 1] for r in rows]

    async def _noch_dieselbe(self, con: asyncpg.Connection) -> None:
        """0.1.65: Kennt die Datenbank die letzte bestätigte Lieferung noch? Auf derselben Verbindung wie das, was danach kommt.

        Stammt sie aus einer Sicherung, bekäme eine neue Entität hier eine Nummer, die im Speicher noch einer anderen gehört. Und vor
        jedem Lebenszeichen: Es kommt auch, wenn sich länger nichts ändert."""
        vorige = self._vorige
        if vorige is not None and not await con.fetchval("SELECT EXISTS (SELECT 1 FROM lieferung WHERE id = $1)", vorige):
            raise Zurueckgespielt(f"Lieferung {vorige} war bestätigt, die Datenbank kennt sie nicht mehr")

    @property
    def _vorige(self) -> uuid.UUID | None:
        """0.1.65: Die letzte bestätigte Lieferung. Nach 30 Tagen räumt der db-server sie weg, dann sagt ihr Fehlen nichts mehr."""
        if self._bestaetigt is None or time.monotonic() - self._bestaetigt[1] > VORIGE_GILT_S:
            return None
        return self._bestaetigt[0]

    @_begrenzt
    async def entitaeten_registrieren(
        self, neue: list[tuple[str, str | None, str]]
    ) -> dict[str, tuple[int, str, str | None]]:
        """Mehrere Entitäten in einem Aufruf anlegen oder nachschlagen."""
        if not neue:
            return {}
        async with self.pool.acquire() as con:
            await self._noch_dieselbe(con)
            rows = await con.fetch(
                """SELECT u.e AS entity_id, r.e_id, r.e_art, u.einheit
                   FROM unnest($1::text[], $2::text[], $3::text[]) AS u(e, einheit, art)
                   CROSS JOIN LATERAL register_entitaet(u.e, u.einheit, u.art) r""",
                [n[0] for n in neue], [n[1] for n in neue], [n[2] for n in neue],
            )
        ergebnis = {r["entity_id"]: (r["e_id"], r["e_art"], r["einheit"]) for r in rows}
        fehlt = [n[0] for n in neue if ergebnis.get(n[0], (None,))[0] is None]
        if fehlt:
            raise RegisterFehler(f"Register lieferte keine Nummer für {fehlt[:5]}")
        return ergebnis

    @_begrenzt
    async def attribute_registrieren(self, neue: list[tuple[bytes, str]]) -> dict[bytes, int]:
        """Mehrere Attributsätze in einem Aufruf anlegen oder nachschlagen."""
        if not neue:
            return {}
        async with self.pool.acquire() as con:
            await self._noch_dieselbe(con)
            rows = await con.fetch(
                """SELECT u.h, register_attribut(u.h, u.a::jsonb) AS id
                   FROM unnest($1::bytea[], $2::text[]) AS u(h, a)""",
                [n[0] for n in neue], [n[1] for n in neue],
            )
        ergebnis = {bytes(r["h"]): r["id"] for r in rows}
        if any(ergebnis.get(n[0]) is None for n in neue):
            raise RegisterFehler("Register lieferte keine Nummer für einen Attributsatz")
        return ergebnis

    @property
    def notfall_schema(self) -> str:
        return self._d.schema + NOTFALL_SCHEMA_ZUSATZ

    async def _notfall_vorhanden(self) -> bool:
        """0.1.54: SQL 880 eingespielt und für diese Rolle aufrufbar? Fehlt es, bleibt die API gesperrt."""
        try:
            return bool(await self.pool.fetchval(
                "SELECT to_regprocedure($1) IS NOT NULL "
                "AND has_function_privilege(to_regprocedure($1), 'EXECUTE')",
                f'"{self.notfall_schema}".notfall_sperre_setzen(boolean,text)'))
        except asyncpg.PostgresError as err:   # z. B. keine Rechte auf das Schema: wie fehlend
            _LOGGER.debug("Notfall-API nicht prüfbar: %s", err)
            return False

    @_begrenzt
    async def notfall_setzen(self, frei: bool) -> bool:
        """Sperre der Notfall-API in der DB setzen (SQL 880). True = freigegeben."""
        return bool(await self.pool.fetchval(
            f'SELECT "{self.notfall_schema}".notfall_sperre_setzen($1, $2)', bool(frei), "Home Assistant"))

    @_begrenzt
    async def fehler_ausnahmen_lesen(self) -> list[str]:
        """Ausnahmen der Ausfall-Liste aus der DB (SQL 843)."""
        return list(await self.pool.fetchval("SELECT fehler_ausnahmen_lesen()") or [])

    @_begrenzt
    async def fehler_ausnahmen_setzen(self, muster: list[str]) -> int:
        """DB-Tabelle fehler_ausnahme genau auf diese Muster bringen (SQL 843)."""
        return await self.pool.fetchval("SELECT setze_fehler_ausnahmen($1::text[])", muster)

    @_begrenzt
    async def art_setzen(self, entities: list[str], art: str) -> int:
        if not entities:
            return 0
        return await self.pool.fetchval("SELECT setze_art($1::text[], $2)", entities, art)

    @_begrenzt
    async def lebenszeichen(self, von: datetime, bis: datetime) -> None:
        """Lebenszeichen ins Lieferprotokoll (0.1.35): HA lief von..bis und hat alle Änderungen
        erfasst. Zeile ohne Datensätze (zeilen_soll = 0), damit werte() eine Ruhezeit nicht
        als Datenlücke zeigt."""
        async with self.pool.acquire() as con:
            await self._noch_dieselbe(con)
            await con.execute(
                """INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, zeilen_ist, summe_ist, quelle)
                   VALUES ($1, $2, $3, 0, 0, 0, 0, $4)""",
                uuid.uuid4(), von, bis, self._quelle,
            )

    @_begrenzt
    async def nach_dem_lebenszeichen(self) -> tuple[datetime, datetime] | None:
        """0.1.65: Kamen nach dem letzten Lebenszeichen noch Werte an? Dann ihre letzten anderthalb Minuten (Beginn, jüngster Wert).

        Ein Lebenszeichen kommt höchstens jede Minute. Bricht HA ab, sind die letzten Lieferungen jünger. Meist schließen sie an
        das Lebenszeichen an; stand HA kurz vor dem Abbruch still, liegt der Stillstand dazwischen und bleibt eine Lücke."""
        r = await self.pool.fetchrow(
            """WITH z AS (SELECT max(l.bis) AS bis FROM lieferung l WHERE l.zeilen_soll = 0 AND l.bis <= now()),
                    d AS MATERIALIZED (SELECT l.von, l.bis FROM lieferung l, z
                                       WHERE l.zeilen_soll > 0 AND l.von >= z.bis - INTERVAL '1 hour' AND l.bis > z.bis AND l.bis <= now()),
                    n AS (SELECT max(d.bis) AS bis FROM d)
               SELECT greatest(z.bis, n.bis - $1::interval, min(d.von)) AS von, n.bis
               FROM z, n, d WHERE d.bis > n.bis - $1::interval GROUP BY z.bis, n.bis""",
            timedelta(seconds=LEBENSZEICHEN_S + 30))
        return (r["von"], r["bis"]) if r else None

    @_begrenzt
    async def liefern(self, lief: Lieferung) -> str:
        """Handschlag: anmelden, senden, nachzählen, bestätigen.

        Rückgabe "ok" oder "schon_erhalten". Bei Abweichung LieferFehler,
        die Transaktion wird dann vollständig zurückgerollt.
        """
        soll, vorige = lief.kontrollwerte(), self._vorige
        async with self.pool.acquire() as con, con.transaction():
            kennt_vorige = await con.fetchval(
                """INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, quelle)
                   VALUES ($1, $2, $3, $4, $5, $6)
                   ON CONFLICT (id) DO NOTHING
                   RETURNING $7::uuid IS NULL OR EXISTS (SELECT 1 FROM lieferung v WHERE v.id = $7)""",
                lief.id, lief.von, lief.bis, lief.zeilen, lief.summe, self._quelle, vorige,
            )
            if kennt_vorige is None:
                return "schon_erhalten"
            if not kennt_vorige:
                raise Zurueckgespielt(f"Lieferung {vorige} war bestätigt, die Datenbank kennt sie nicht mehr")

            # Die Tabelle ist zu Beginn jeder Lieferung leer: ON COMMIT DELETE ROWS leert sie
            # beim Commit, ein Rollback (abgebrochener Versuch) verwirft ihre Zeilen ohnehin.
            # 0.1.44: kein TRUNCATE mehr – das legte alle 5 s eine neue Datei an und änderte pg_class.
            await con.execute(
                "CREATE TEMP TABLE IF NOT EXISTS lzs_eingang "
                "(LIKE messung INCLUDING DEFAULTS) ON COMMIT DELETE ROWS"
            )
            await con.copy_records_to_table("lzs_eingang", records=lief.datensaetze, columns=SPALTEN)

            ist = await con.fetchrow(
                """SELECT count(*) AS n,
                          coalesce(sum(wert_num), 0) AS s,
                          coalesce(sum(entitaet_id::bigint), 0) AS id_summe,
                          coalesce(sum(wert_num * entitaet_id), 0) AS gewichtet,
                          coalesce(sum((extract(epoch FROM zeit) * 1000000)::bigint), 0) AS zeit_summe
                   FROM lzs_eingang"""
            )
            abweichung = []
            if ist["n"] != lief.zeilen:
                abweichung.append(f"Zeilen {lief.zeilen}/{ist['n']}")
            if not summe_stimmt(lief.summe, float(ist["s"])):
                abweichung.append(f"Summe {lief.summe}/{ist['s']}")
            if int(ist["id_summe"]) != soll["id_summe"]:
                abweichung.append(f"Entitäten {soll['id_summe']}/{ist['id_summe']}")
            if not summe_stimmt(soll["gewichtet"], float(ist["gewichtet"])):
                abweichung.append("Zuordnung Wert/Entität")
            if int(ist["zeit_summe"]) != soll["zeit_summe"]:
                abweichung.append("Zeitstempel")
            if abweichung:
                raise LieferFehler(f"Lieferung {lief.id}: Kontrolle weicht ab ({', '.join(abweichung)})")

            await con.execute(
                "INSERT INTO messung (zeit, entitaet_id, wert_num, wert_text, attribut_id) "
                "SELECT zeit, entitaet_id, wert_num, wert_text, attribut_id FROM lzs_eingang"
            )
            # letzter_wert = letzter GÜLTIGER Wert. Bei gleicher Zeit gewinnt der gültige.
            await con.execute(
                """INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text)
                   SELECT DISTINCT ON (entitaet_id) entitaet_id, zeit, wert_num, wert_text
                   FROM lzs_eingang
                   WHERE wert_num IS NOT NULL OR wert_text IS NOT NULL
                   ORDER BY entitaet_id, zeit DESC, wert_num, wert_text
                   ON CONFLICT (entitaet_id) DO UPDATE
                     SET zeit = EXCLUDED.zeit, wert_num = EXCLUDED.wert_num, wert_text = EXCLUDED.wert_text
                     WHERE letzter_wert.zeit <= EXCLUDED.zeit"""
            )
            if self.mit_ausfall:
                # Erster Zustand einer Entität ist schon ein Ausfall: Zeile anlegen, damit
                # der Ausfall in "aktuell" sichtbar ist (Wert leer, zeit = Beginn).
                await con.execute(
                    """INSERT INTO letzter_wert (entitaet_id, zeit, wert_num, wert_text, ausfall_seit)
                       SELECT entitaet_id, min(zeit), NULL, NULL, min(zeit)
                       FROM lzs_eingang
                       WHERE wert_num IS NULL AND wert_text IS NULL
                       GROUP BY entitaet_id
                       ON CONFLICT (entitaet_id) DO NOTHING"""
                )
                # Ab Schema 5: Ausfall sichtbar machen, ohne den letzten gültigen Wert zu verlieren.
                # Ist die jüngste Zeile einer Entität in dieser Lieferung eine NULL-Markierung,
                # wird ausfall_seit gesetzt (falls noch nicht gesetzt); ist sie gültig, gelöscht –
                # aber nur, wenn sie nach dem Beginn des Ausfalls liegt. Eine ältere Lieferung
                # (z. B. aus der Quarantäne) beendet keinen laufenden Ausfall (Audit Runde 5, Befund 3).
                await con.execute(
                    """WITH letzte AS (
                           SELECT DISTINCT ON (entitaet_id) entitaet_id, zeit,
                                  (wert_num IS NULL AND wert_text IS NULL) AS ist_null
                           FROM lzs_eingang
                           ORDER BY entitaet_id, zeit DESC, (wert_num IS NULL AND wert_text IS NULL)
                       )
                       UPDATE letzter_wert l
                       SET ausfall_seit = CASE WHEN x.ist_null THEN coalesce(l.ausfall_seit, x.zeit) END
                       FROM letzte x
                       WHERE l.entitaet_id = x.entitaet_id
                         AND x.zeit >= l.zeit
                         AND (x.ist_null OR l.ausfall_seit IS NULL OR x.zeit > l.ausfall_seit)
                         AND l.ausfall_seit IS DISTINCT FROM
                             CASE WHEN x.ist_null THEN coalesce(l.ausfall_seit, x.zeit) END"""
                )
            await con.execute(
                "UPDATE lieferung SET zeilen_ist = $2, summe_ist = $3 WHERE id = $1",
                lief.id, ist["n"], float(ist["s"]),
            )
        self._bestaetigt = (lief.id, time.monotonic())
        return "ok"

    @_begrenzt
    async def zustand(self) -> dict:
        """Kennzahlen für die Diagnose-Sensoren (leichtgewichtig)."""
        # steht (0.1.65): Ging die Uhr des db-servers einmal vor, sind die nächsten Läufe erst für dieses falsche Datum
        # geplant. Bis dahin wird nichts verdichtet und nichts aufgeräumt, und bisher meldete das niemand.
        jobs = await self.pool.fetch(
            "SELECT proc_name, hypertable_name, last_run_status, last_successful_finish, total_failures, next_start, "
            "aktiv AND next_start > now() + schedule_interval + INTERVAL '1 hour' AS steht FROM system_zustand"
        )
        uhr = await self.pool.fetchval("SELECT clock_timestamp()") - datetime.now(UTC)
        l24 = await self.pool.fetchrow("SELECT * FROM lieferung_24h")
        fehler = [dict(j) for j in jobs if j["last_run_status"] not in (None, "Success")]
        fehler += [{**j, "last_run_status": f"steht bis {j['next_start']:%d.%m.%Y} (die Uhr des db-servers ging vor, siehe README)"}
                   for j in jobs if j["steht"] and j["last_run_status"] in (None, "Success")]
        rueckstand: dict[str, float | None] = {}
        if self.version is not None and self.version >= SCHEMA_VERSION_RUECKSTAND:
            for row in await self.pool.fetch(
                "SELECT stufe, extract(epoch FROM rueckstand) / 3600.0 AS h FROM verdichtung_rueckstand"
            ):
                rueckstand[row["stufe"]] = None if row["h"] is None else round(float(row["h"]), 1)
        return {
            "verdichtung_rueckstand_h": rueckstand,
            "uhr_abweichung_s": round(uhr.total_seconds()),
            "jobs": len(jobs),
            "jobs_fehler": len(fehler),
            "jobs_fehler_liste": fehler,
            "lieferungen_24h": l24["lieferungen"] if l24 else 0,
            "zeilen_24h": l24["zeilen"] if l24 else 0,
            "abweichungen_24h": l24["abweichungen"] if l24 else 0,
        }

    @_begrenzt
    async def groessen(self) -> list[dict]:
        return [dict(r) for r in await self.pool.fetch("SELECT * FROM groessen()")]
