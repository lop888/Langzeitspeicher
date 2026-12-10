"""Datenbankzugriff: Verbindung, Schema-Prüfung, Register, Lieferung."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import logging
import ssl as ssl_module
import uuid

import asyncpg

from .const import (
    SCHEMA_VERSION_AUSFALL,
    SCHEMA_VERSION_FEHLER,
    SCHEMA_VERSION_MAX,
    SCHEMA_VERSION_MIN,
    SCHEMA_VERSION_RUECKSTAND,
)
from .logik import schema_gueltig, summe_stimmt

_LOGGER = logging.getLogger(__name__)

SPALTEN = ("zeit", "entitaet_id", "wert_num", "wert_text", "attribut_id")
_EPOCHE = datetime(1970, 1, 1, tzinfo=UTC)
_MIKRO = timedelta(microseconds=1)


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


def ist_datenfehler(err: BaseException) -> bool:
    """Fehler, die an den Daten liegen und sich durch Wiederholen nicht lösen.

    Alles andere (Verbindung weg, Zeitüberschreitung, Rechte, Server neu
    gestartet) gilt als vorübergehend und wird mit Wartezeit wiederholt.
    """
    return isinstance(err, (LieferFehler, asyncpg.exceptions.DataError,
                            asyncpg.exceptions.IntegrityConstraintViolationError))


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
        }

    @classmethod
    def aus_json(cls, d: dict) -> Lieferung:
        return cls(
            datensaetze=[(datetime.fromisoformat(r[0]), r[1], r[2], r[3], r[4]) for r in d["datensaetze"]],
            id=uuid.UUID(d["id"]),
            versuche=d.get("versuche", 0),
            datenfehler=d.get("datenfehler", 0),
            letzter_fehler=d.get("letzter_fehler"),
        )


SSL_BEVORZUGT = "bevorzugt"
SSL_ERZWUNGEN = "erzwungen"
SSL_AUS = "aus"
SSL_MODI = (SSL_BEVORZUGT, SSL_ERZWUNGEN, SSL_AUS)


def ssl_kontext() -> ssl_module.SSLContext:
    """TLS-Kontext wie libpq 'prefer'/'require': verschlüsselt, Zertifikat nicht geprüft.

    Wird einmal im Executor gebaut und dann für alle Verbindungen genutzt. Ohne
    fertigen Kontext baut asyncpg bei jeder Verbindung selbst einen und sucht
    dabei in der Hauptschleife nach ~/.postgresql/postgresql.crt (HA meldet
    das als blockierenden Aufruf).
    """
    ctx = ssl_module.SSLContext(ssl_module.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl_module.CERT_NONE
    ctx.minimum_version = ssl_module.TLSVersion.TLSv1_2
    return ctx


@dataclass
class Verbindungsdaten:
    host: str
    port: int
    database: str
    user: str
    password: str
    schema: str
    ssl: str = SSL_BEVORZUGT


class Datenbank:
    """Dünne Schicht über asyncpg. Alle Schemaänderungen passieren auf dem db-server."""

    def __init__(self, daten: Verbindungsdaten, quelle: str) -> None:
        if not schema_gueltig(daten.schema):
            raise SchemaFehler(f"Ungültiger Schemaname: {daten.schema!r}", art="ungueltig")
        self._d = daten
        self._quelle = quelle
        self._pool: asyncpg.Pool | None = None
        self.version: int | None = None
        # 0.1.33: zuletzt auf dem Server gelesene Version, auch wenn sie nicht passt
        self.version_server: int | None = None
        self.schema_info: dict = {}
        # 843 vorhanden (Ausnahmen-Abgleich möglich); None = noch nicht geprüft
        self.mit_ausnahmen: bool | None = None
        self.verschluesselt: bool | None = None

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

    async def verbinden(self) -> None:
        if self._d.ssl == SSL_AUS:
            self._pool = await self._pool_anlegen(False)
            self.verschluesselt = False
            return
        ctx = await asyncio.get_running_loop().run_in_executor(None, ssl_kontext)
        try:
            self._pool = await self._pool_anlegen(ctx)
            self.verschluesselt = True
        except ConnectionError as err:
            # Nur die eindeutige Ablehnung durch den Server ("rejected SSL upgrade")
            # erlaubt bei "bevorzugt" den Rückfall; Störungen beim TLS-Aufbau nicht.
            if self._d.ssl != SSL_BEVORZUGT or "rejected ssl upgrade" not in str(err).lower():
                raise
            _LOGGER.info("Server %s bietet kein SSL an, Verbindung unverschlüsselt", self._d.host)
            self._pool = await self._pool_anlegen(False)
            self.verschluesselt = False

    async def _pool_anlegen(self, ssl) -> asyncpg.Pool:
        return await asyncpg.create_pool(
            ssl=ssl,
            host=self._d.host,
            port=self._d.port,
            database=self._d.database,
            user=self._d.user,
            password=self._d.password,
            min_size=1,
            max_size=2,
            # Verbindungsaufbau: nicht 60 s (asyncpg-Standard) hängen, wenn der db-server
            # nicht antwortet – mit SSL-Rückfall wären es sonst bis zu 2 × 60 s
            timeout=10,
            command_timeout=60,
            server_settings={
                # Schemaname ist geprüft (nur [a-z0-9_]); public: TimescaleDB-Funktionen
                "search_path": f'"{self._d.schema}", public',
                "application_name": self._quelle,
            },
            init=self._init_verbindung,
        )

    @staticmethod
    async def _init_verbindung(con: asyncpg.Connection) -> None:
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
                await asyncio.wait_for(pool.close(), timeout=10)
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

    async def register_laden(self) -> dict[str, tuple[int, str, str | None]]:
        """entity_id/Alias -> (Nummer, Art, Einheit)."""
        reg: dict[str, tuple[int, str, str | None]] = {}
        for r in await self.pool.fetch("SELECT entity_id, id, art, einheit FROM entitaet"):
            reg[r["entity_id"]] = (r["id"], r["art"], r["einheit"])
        for r in await self.pool.fetch(
            "SELECT a.alias, e.id, e.art, e.einheit FROM entitaet_alias a JOIN entitaet e ON e.id = a.entitaet_id"
        ):
            reg[r["alias"]] = (r["id"], r["art"], r["einheit"])
        return reg

    async def art_fest_laden(self) -> set[str]:
        """Entitäten, deren Art festgelegt ist (wird nie automatisch geändert)."""
        return {r["entity_id"] for r in await self.pool.fetch(
            """SELECT entity_id FROM entitaet WHERE art_fest
               UNION SELECT a.alias FROM entitaet_alias a
                     JOIN entitaet e ON e.id = a.entitaet_id WHERE e.art_fest""")}

    async def alias_laden(self) -> dict[str, str]:
        """Alias -> eigentliche entity_id (setze_art kennt nur diese)."""
        return {r["alias"]: r["entity_id"] for r in await self.pool.fetch(
            "SELECT a.alias, e.entity_id FROM entitaet_alias a JOIN entitaet e ON e.id = a.entitaet_id")}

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

    async def entitaeten_registrieren(
        self, neue: list[tuple[str, str | None, str]]
    ) -> dict[str, tuple[int, str, str | None]]:
        """Mehrere Entitäten in einem Aufruf anlegen oder nachschlagen."""
        if not neue:
            return {}
        rows = await self.pool.fetch(
            """SELECT u.e AS entity_id, r.e_id, r.e_art, u.einheit
               FROM unnest($1::text[], $2::text[], $3::text[]) AS u(e, einheit, art)
               CROSS JOIN LATERAL register_entitaet(u.e, u.einheit, u.art) r""",
            [n[0] for n in neue], [n[1] for n in neue], [n[2] for n in neue],
        )
        ergebnis = {r["entity_id"]: (r["e_id"], r["e_art"], r["einheit"]) for r in rows}
        fehlt = [n[0] for n in neue if ergebnis.get(n[0], (None,))[0] is None]
        if fehlt:
            raise RuntimeError(f"Register lieferte keine Nummer für {fehlt[:5]}")
        return ergebnis

    async def attribute_registrieren(self, neue: list[tuple[bytes, str]]) -> dict[bytes, int]:
        """Mehrere Attributsätze in einem Aufruf anlegen oder nachschlagen."""
        if not neue:
            return {}
        rows = await self.pool.fetch(
            """SELECT u.h, register_attribut(u.h, u.a::jsonb) AS id
               FROM unnest($1::bytea[], $2::text[]) AS u(h, a)""",
            [n[0] for n in neue], [n[1] for n in neue],
        )
        ergebnis = {bytes(r["h"]): r["id"] for r in rows}
        if any(ergebnis.get(n[0]) is None for n in neue):
            raise RuntimeError("Register lieferte keine Nummer für einen Attributsatz")
        return ergebnis

    async def fehler_ausnahmen_lesen(self) -> list[str]:
        """Ausnahmen der Ausfall-Liste aus der DB (SQL 843)."""
        return list(await self.pool.fetchval("SELECT fehler_ausnahmen_lesen()") or [])

    async def fehler_ausnahmen_setzen(self, muster: list[str]) -> int:
        """DB-Tabelle fehler_ausnahme genau auf diese Muster bringen (SQL 843)."""
        return await self.pool.fetchval("SELECT setze_fehler_ausnahmen($1::text[])", muster)

    async def art_setzen(self, entities: list[str], art: str) -> int:
        if not entities:
            return 0
        return await self.pool.fetchval("SELECT setze_art($1::text[], $2)", entities, art)

    async def liefern(self, lief: Lieferung) -> str:
        """Handschlag: anmelden, senden, nachzählen, bestätigen.

        Rückgabe "ok" oder "schon_erhalten". Bei Abweichung LieferFehler,
        die Transaktion wird dann vollständig zurückgerollt.
        """
        soll = lief.kontrollwerte()
        async with self.pool.acquire() as con, con.transaction():
            angenommen = await con.fetchval(
                """INSERT INTO lieferung (id, von, bis, zeilen_soll, summe_soll, quelle)
                   VALUES ($1, $2, $3, $4, $5, $6)
                   ON CONFLICT (id) DO NOTHING
                   RETURNING id""",
                lief.id, lief.von, lief.bis, lief.zeilen, lief.summe, self._quelle,
            )
            if angenommen is None:
                return "schon_erhalten"

            await con.execute(
                "CREATE TEMP TABLE IF NOT EXISTS lzs_eingang "
                "(LIKE messung INCLUDING DEFAULTS) ON COMMIT DELETE ROWS"
            )
            # Falls ein früherer Versuch auf dieser Verbindung abgebrochen ist
            await con.execute("TRUNCATE lzs_eingang")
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
        return "ok"

    async def zustand(self) -> dict:
        """Kennzahlen für die Diagnose-Sensoren (leichtgewichtig)."""
        jobs = await self.pool.fetch(
            "SELECT proc_name, hypertable_name, last_run_status, last_successful_finish, total_failures "
            "FROM system_zustand"
        )
        l24 = await self.pool.fetchrow("SELECT * FROM lieferung_24h")
        fehler = [dict(j) for j in jobs if j["last_run_status"] not in (None, "Success")]
        rueckstand: dict[str, float | None] = {}
        if self.version is not None and self.version >= SCHEMA_VERSION_RUECKSTAND:
            for row in await self.pool.fetch(
                "SELECT stufe, extract(epoch FROM rueckstand) / 3600.0 AS h FROM verdichtung_rueckstand"
            ):
                rueckstand[row["stufe"]] = None if row["h"] is None else round(float(row["h"]), 1)
        return {
            "verdichtung_rueckstand_h": rueckstand,
            "jobs": len(jobs),
            "jobs_fehler": len(fehler),
            "jobs_fehler_liste": fehler,
            "lieferungen_24h": l24["lieferungen"] if l24 else 0,
            "zeilen_24h": l24["zeilen"] if l24 else 0,
            "abweichungen_24h": l24["abweichungen"] if l24 else 0,
        }

    async def groessen(self) -> list[dict]:
        return [dict(r) for r in await self.pool.fetch("SELECT * FROM groessen()")]
