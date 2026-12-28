"""Warteschlange auf der HA-Platte (ab 0.1.31, Punkt 4).

Ist der db-server nicht erreichbar, wird der Puffer etwa jede Minute zu einem Paket
versiegelt und als eigene Datei abgelegt. Jedes Paket hat ab dem Versiegeln eine feste
UUID; geliefert wird es genau unter dieser UUID (db.Lieferung.id). Ein Paket, das schon
angekommen ist, dessen Datei aber wegen Absturz/Stromausfall noch liegt, erkennt die DB
an der UUID im Lieferprotokoll ("schon_erhalten") – es gibt also keine Doppelten.

Gespeichert werden die Zeilen noch mit entity_id und Attributsatz (nicht mit DB-Nummern):
Neue Entitäten und Attributsätze lassen sich während des Ausfalls nicht registrieren.

Eine Datei je Paket: Das Ablegen schreibt nur das neue Paket (nicht jedes Mal die ganze
Warteschlange), geliefert wird die Datei gelöscht. Schreiben atomar (tmp + fsync + replace + fsync des Ordners).

0.1.66: Was die Platte auch meldet, ein Paket behält seine UUID. Ab dem Versuch, die Datei umzubenennen, kann es sie geben. Dann
gehen seine Zeilen nie mehr zurück in den Puffer, wo sie eine andere UUID bekämen, sondern das Paket bleibt in der Reihe. Steht
seine Datei nicht sicher auf der Platte (Paket.stand), schreibt nachholen() sie noch einmal, unter demselben Namen.
"""

from __future__ import annotations

from collections.abc import Iterator

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import errno
import json
import logging
import os
import time
import uuid

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import FESTSCHREIBEN_VERSUCHE, SICHERN_WIEDER_MAX_S, SICHERN_WIEDER_S

_LOGGER = logging.getLogger(__name__)

ENDUNG = ".json"

# 0.1.66: Damit sagt ein Dateisystem, dass es einen Ordner nicht festschreiben kann (manche Netzlaufwerke und eingebundene Ordner,
# Windows). Das ist kein Fehler, dort bleibt es wie ohne – dieselbe Einteilung wie in PostgreSQL. Alles andere (EIO, ENOSPC, EROFS …)
# heißt: Der Name der Datei steht womöglich nicht auf der Platte.
ORDNER_GEHT_NICHT = frozenset({errno.EACCES, errno.EISDIR, errno.EBADF, errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})

# 0.1.66: Wie sicher steht ein Paket auf der Platte (Paket.stand)?
SICHER = 0           # die Datei ist da und festgeschrieben
GESCHRIEBEN = 1      # die Datei ist da, ihr Name aber womöglich noch nicht festgeschrieben: Fiele der Strom aus, könnte sie fehlen
OFFEN = 2            # ob es die Datei mit diesem Inhalt gibt, weiß niemand: Umbenennen gescheitert, oder HA brach das Schreiben ab


@dataclass
class Paket:
    """Versiegelte Zeilen mit fester Lieferungs-ID."""

    zeilen: list
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    erstellt: datetime = field(default_factory=dt_util.utcnow)
    groesse: int = 0   # Bytes der Datei (0.1.66: bei OFFEN die erwarteten, 0 = unbekannt)
    # 0.1.61: wie weit gekürzt (0 = voll, 1 = ein Wert je Minute, 2 = nur noch Zählerstände und Ausfälle). Fertige
    # Pakete werden beim Kürzen übersprungen. Vorher ging jede Minute wieder jede Zeile durch die Hauptschleife –
    # bei 100 MB rund 800.000 Zeilen, bis über eine Sekunde am Stück.
    stufe: int = 0
    # 0.1.44: (ältester Zeitpunkt, Zahl wichtiger Zeilen, 0.1.63: jüngster Zeitpunkt), einmal je Zeilenstand gerechnet.
    # Vorher liefen die Sensor-Attribute bei jeder Meldung über alle Zeilen auf der Platte.
    _kennzahlen: tuple | None = field(default=None, repr=False, compare=False)
    stand: int = field(default=SICHER, compare=False)            # 0.1.66: SICHER, GESCHRIEBEN oder OFFEN
    in_sicherung: bool = field(default=False, compare=False)     # 0.1.66: steht auch in .storage, und zwar bis die Datei SICHER ist

    @property
    def dateiname(self) -> str:
        # Zeit vorne: Sortieren nach Name = nach Alter
        return f"{self.erstellt:%Y%m%dT%H%M%S%f}_{self.id}{ENDUNG}"

    def _kennzahlen_holen(self) -> tuple:
        if self._kennzahlen is None:
            self._kennzahlen = (min((z.zeit for z in self.zeilen), default=None),
                                sum(1 for z in self.zeilen if z.wichtig),
                                max((z.zeit for z in self.zeilen), default=None))
        return self._kennzahlen

    def zeilen_setzen(self, zeilen: list) -> None:
        """Zeilen ersetzen (nur so, damit die Kennzahlen neu gerechnet werden)."""
        self.zeilen = zeilen
        self._kennzahlen = None

    @property
    def aeltester(self) -> datetime | None:
        return self._kennzahlen_holen()[0]

    @property
    def zaehler(self) -> int:
        return self._kennzahlen_holen()[1]

    @property
    def juengster(self) -> datetime | None:
        return self._kennzahlen_holen()[2]

    def als_json(self) -> dict:
        return {"id": str(self.id), "erstellt": self.erstellt.isoformat(),
                "zeilen": [z.als_json() for z in self.zeilen]}


def paket_aus_json(d: dict, zeile_aus_json, name: str | None = None) -> Paket:
    """Paket aus einer Datei (name) oder aus der Sicherung. Fehler, wenn etwas nicht stimmt."""
    p = Paket(zeilen=[zeile_aus_json(z) for z in d["zeilen"]], id=uuid.UUID(d["id"]), erstellt=datetime.fromisoformat(d["erstellt"]))
    _paket_pruefen(p, name or p.dateiname)
    return p


class NichtUmbenannt(OSError):
    """0.1.66: Der fertigen Datei ließ sich ihr endgültiger Name nicht geben. Meist gibt es sie dann nicht. Auf einem Netzlaufwerk
    kann es trotzdem geklappt haben, und nur die Antwort ging verloren."""

    groesse = 0      # Bytes, die sie hat, falls es sie doch gibt


class Geschrieben(int):
    """Größe der Datei in Byte. 0.1.66: Es gibt sie, unter ihrem endgültigen Namen. fehler: Festgeschrieben ist er womöglich noch nicht."""

    fehler: OSError | None = None


def _schreiben(pfad: str, text: str, leise: bool = False) -> Geschrieben:
    """Paketdatei schreiben: erst ganz unter einem vorläufigen Namen, dann umbenennen.

    0.1.66: Drei Ausgänge. Ein gewöhnlicher Fehler: Es gibt die Datei (oder ihren neuen Inhalt) sicher nicht. NichtUmbenannt: offen.
    Geschrieben: Es gibt sie, und danach scheitert hier nichts mehr, es wird nur noch gemeldet. Vorher fragte lzs nach dem Umbenennen noch
    die Größe ab. Ging das nicht, galt das Paket als nicht geschrieben: Seine Zeilen kamen zurück in den Puffer und eine Minute später
    unter neuer UUID in eine zweite Datei. Nach dem Ausfall standen sie doppelt in der Datenbank.
    leise: schon gemeldet, nicht jede Minute wieder.
    """
    ordner = os.path.dirname(pfad)
    os.makedirs(ordner, exist_ok=True)
    # 0.1.66: ein eigener Name je Versuch. Bricht HA das Schreiben ab, läuft es im Hintergrund womöglich noch
    tmp = f"{pfad}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            erg = Geschrieben(os.fstat(f.fileno()).st_size)
        try:
            os.replace(tmp, pfad)
        except OSError as err:
            offen = NichtUmbenannt(*err.args)
            offen.groesse = int(erg)
            raise offen from err
    except BaseException:
        # 0.1.34: Platte voll o. ä. – keine halbe .tmp-Datei liegen lassen (belegt sonst
        # genau den Platz, der fehlt); das Original (falls da) ist unverändert
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    # Ab hier gibt es die Datei, und nichts darf mehr scheitern, auch das Melden nicht
    erg.fehler = _ordner_festschreiben(ordner)
    if erg.fehler is not None and not leise:
        with suppress(Exception):
            _LOGGER.warning("Warteschlange: Paket geschrieben, aber noch nicht sicher auf der Platte (%s). Es wird normal geliefert. Fiele "
                            "jetzt der Strom aus, könnte es fehlen. Neuer Versuch folgt", erg.fehler)
    return erg


def _ordner_festschreiben(ordner: str) -> OSError | None:
    """0.1.65: Auch das Umbenennen muss auf die Platte. Bei Home Assistant OS bleibt es sonst bis zu 30 Sekunden im
    Arbeitsspeicher: Nach einem Stromausfall lag das fertige Paket noch unter seinem vorläufigen Namen da, und der nächste Start
    räumte es als abgebrochen weg. Netzlaufwerke können das nicht, dort bleibt es wie bisher.

    0.1.66: Rückgabe ist der Fehler, wenn es wirklich scheiterte. Vorher verschwand auch ein echter Fehler der Platte (EIO) hier."""
    try:
        fd = os.open(ordner, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as err:
        return None if err.errno in ORDNER_GEHT_NICHT else err
    except Exception as err:  # noqa: BLE001 – z. B. kein Arbeitsspeicher mehr: Die Datei ist trotzdem da
        return OSError(f"{type(err).__name__}: {err}")
    return None


def _paket_schreiben(pfad: str, p_id: uuid.UUID, erstellt: datetime, zeilen: list, leise: bool = False) -> Geschrieben:
    """Im Executor (0.1.35): JSON bauen und schreiben. Vorher lief json.dumps() in der
    HA-Hauptschleife – bei 20.000 Zeilen je Paket spürbar blockierend."""
    text = json.dumps({"id": str(p_id), "erstellt": erstellt.isoformat(),
                       "zeilen": [z.als_json() for z in zeilen]}, separators=(",", ":"))
    return _schreiben(pfad, text, leise)


def _nachschreiben(ordner: str, pakete: list[tuple[str, int, uuid.UUID, datetime, list]]) -> tuple[dict[uuid.UUID, int], Exception | None]:
    """Im Executor (0.1.66): Jedes dieser Pakete (Pfad, Größe, UUID, erstellt, Zeilen) muss als Datei da sein, festgeschrieben.

    Fehlt eine oder ist sie anders groß als zuletzt geschrieben, wird sie neu geschrieben – gleiche UUID, gleicher Name.
    Rückgabe: die Größen der Dateien, die jetzt da sind, und woran es noch hängt (None: alles steht fest).
    """
    da: dict[uuid.UUID, int] = {}
    for pfad, groesse, p_id, erstellt, zeilen in pakete:
        try:
            if groesse and os.path.getsize(pfad) == groesse:
                da[p_id] = groesse
                continue
        except OSError:
            pass
        try:
            da[p_id] = int(_paket_schreiben(pfad, p_id, erstellt, zeilen, True))
        except Exception as err:  # noqa: BLE001 – Platte voll o. ä.: Dann geht es auch bei den übrigen nicht
            return da, err
    return da, _ordner_festschreiben(ordner)


def _loeschen(pfad: str) -> None:
    try:
        os.remove(pfad)
    except FileNotFoundError:
        pass


def _alle_loeschen(pfade: list[str]) -> tuple[list[str], OSError | None]:
    """Im Executor (0.1.61). Rückgabe: was sich nicht löschen ließ, und der letzte Fehler dazu."""
    offen, fehler = [], None
    for pfad in pfade:
        try:
            _loeschen(pfad)
        except OSError as err:
            offen.append(pfad)
            fehler = err
    return offen, fehler


def _alle_laden(ordner: str, zeile_aus_json) -> list[tuple[str, Paket | Exception, int]]:
    """Im Executor (0.1.35): lesen und parsen, nicht erst json.loads in der Hauptschleife.
    0.1.36: mit Dateigröße je Eintrag, auch für unlesbare Dateien."""
    aus: list[tuple[str, Paket | Exception, int]] = []
    for name, text, groesse in _alle_lesen(ordner):
        try:
            if isinstance(text, Exception):
                raise text
            p = paket_aus_json(json.loads(text), zeile_aus_json, name)
            p.groesse = groesse
            p._kennzahlen_holen()       # hier im Executor statt später in der Hauptschleife
            aus.append((name, p, groesse))
        except Exception as err:  # noqa: BLE001
            aus.append((name, err, groesse))
    return aus


def _paket_pruefen(p: Paket, name: str) -> None:
    """0.1.56: Was sich lesen lässt, aber nicht verarbeiten, bleibt liegen und wird gemeldet (wie unlesbar).

    - Zeit ohne Zeitzone (Datei von Hand geändert oder beschädigt): Das Paket wurde angenommen und brach
      später beim Vergleichen mit einer Zeit mit Zeitzone ab. Eine Zeitzone wird nicht geraten.
    - Dateiname passt nicht zum Inhalt (kopiert oder umbenannt, z. B. „… - Kopie.json“): Gelöscht wird
      über den Namen, der sich aus dem Inhalt ergibt – die Datei blieb nach der Lieferung liegen und
      kam bei jedem Start wieder.
    Die Form der einzelnen Zeilen (Typen) prüft seit 0.1.57 schon das Lesen (Zeile.aus_json_geprueft).
    """
    if p.erstellt.utcoffset() is None:
        raise ValueError("Erstellzeit ohne Zeitzone")
    spaet = p.erstellt + timedelta(days=1)
    for z in p.zeilen:
        zeit = getattr(z, "zeit", None)
        if isinstance(zeit, datetime) and zeit.utcoffset() is None:
            raise ValueError("Zeile mit Zeit ohne Zeitzone")
        # 0.1.57: Ein Paket enthält nur, was vor dem Versiegeln erfasst wurde. Eine Zeile weit danach
        # (z. B. Jahr 9999 nach einem Eingriff von Hand) legte am db-server einen Block in ferner Zukunft an.
        if isinstance(zeit, datetime) and zeit > spaet:
            raise ValueError(f"Zeile mit Zeit nach dem Erstellen des Pakets ({zeit.isoformat()})")
    if name != p.dateiname:
        raise ValueError(f"Dateiname passt nicht zum Inhalt (erwartet {p.dateiname}) – kopiert oder umbenannt?")


def _alle_lesen(ordner: str) -> Iterator[tuple[str, str | Exception, int]]:
    """Alle Paketdateien lesen. Ein Fehler betrifft nur die eine Datei (0.1.34).

    Vorher brach eine einzige unlesbare Datei (kein UTF-8, keine Rechte, Ordner mit
    .json-Namen) das ganze Laden ab – und damit den Start der Integration.
    0.1.36: Generator – Datei für Datei; _alle_laden parst jede sofort, statt erst alle
    Texte zu sammeln (bei großem Rückstand lagen sonst alle JSON-Texte neben den Paketen).
    """
    if not os.path.isdir(ordner):
        return
    for name in sorted(os.listdir(ordner)):
        pfad = os.path.join(ordner, name)
        if name.endswith(".tmp"):
            try:
                if os.path.isfile(pfad):
                    os.remove(pfad)   # abgebrochenes Schreiben: das Original (falls da) ist unverändert
            except OSError as err:
                _LOGGER.warning("Warteschlange: %s nicht entfernbar: %s", name, err)
            continue
        if not name.endswith(ENDUNG):
            continue
        try:
            with open(pfad, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as err:
            try:
                groesse = os.path.getsize(pfad) if os.path.isfile(pfad) else 0
            except OSError:
                groesse = 0
            yield name, err, groesse   # 0.1.36: Größe auch für unlesbare Dateien
            continue
        try:
            groesse = os.path.getsize(pfad)
        except OSError:
            groesse = len(text.encode())    # 0.1.66: Gelesen ist gelesen. Vorher galt das ganze Paket als unlesbar und blieb liegen
        yield name, text, groesse


class Warteschlange:
    """Pakete auf der Platte, älteste zuerst."""

    def __init__(self, hass: HomeAssistant, ordner: str, zeile_aus_json) -> None:
        self.hass = hass
        self.ordner = ordner
        self._zeile_aus_json = zeile_aus_json
        self.pakete: list[Paket] = []
        self.unlesbar: list[str] = []
        self.unlesbar_groesse = 0   # 0.1.36: Bytes unlesbarer Dateien (liegen weiter auf der Platte)
        self.zu_loeschen: list[str] = []   # 0.1.61: Dateien erledigter Pakete, die noch auf der Platte liegen
        self._loeschen_gemeldet = False
        # 0.1.66: Pakete, die nicht sicher auf der Platte stehen: warum, wie oft schon versucht, wann wieder (siehe nachholen)
        self.festschreiben_fehler: str | None = None
        self.festschreiben_versuche = 0
        self._nachholen_ab = 0.0

    def _pfad(self, p: Paket) -> str:
        return os.path.join(self.ordner, p.dateiname)

    async def laden(self) -> int:
        """Pakete vom letzten Lauf einlesen. Unlesbare Dateien bleiben liegen (nichts löschen)."""
        self._festschreiben_gut()
        self.pakete = []
        self.unlesbar = []
        self.unlesbar_groesse = 0
        for name, p, groesse in await self.hass.async_add_executor_job(_alle_laden, self.ordner, self._zeile_aus_json):
            if isinstance(p, Exception):
                self.unlesbar.append(name)
                self.unlesbar_groesse += groesse
                _LOGGER.error("Warteschlange: Datei %s unlesbar, bleibt liegen: %s", name, p)
                continue
            self.pakete.append(p)
        return sum(len(p.zeilen) for p in self.pakete)

    def uebernehmen(self, p: Paket) -> int:
        """0.1.66: Paket aus der Sicherung (fuer_sicherung), nach laden(). Gibt es seine Datei doch, gilt sie: gleiche UUID, nichts doppelt.

        Rückgabe: Zahl der übernommenen Zeilen."""
        if any(q.id == p.id for q in self.pakete):
            return 0
        p.stand, p.groesse, p.in_sicherung = OFFEN, 0, True
        self.pakete = sorted([*self.pakete, p], key=lambda q: q.dateiname)       # älteste zuerst, wie beim Laden
        return len(p.zeilen)

    async def ablegen(self, zeilen: list, pid: uuid.UUID | None = None) -> Paket:
        """Neues Paket versiegeln und speichern. Fehler gehen an den Aufrufer.

        pid (0.1.39): feste Lieferungs-ID für beim Beenden gerettete Zeilen (die stehen noch in der Sicherung).
        0.1.66: Ein Fehler (Exception) heißt: Es gibt die Datei sicher nicht, und das Paket steht nicht in der Reihe. Nur dann darf
        der Aufrufer die Zeilen anders weiterverwenden. In jedem anderen Fall steht es mit seiner UUID darin, auch wenn HA hier
        abbricht (CancelledError) und niemand weiß, wie weit das Schreiben kam.
        """
        p = Paket(zeilen=zeilen, id=pid, in_sicherung=True) if pid is not None else Paket(zeilen=zeilen)
        self.pakete.append(p)
        try:
            erg = await self._auf_die_platte(p, zeilen)
        except NichtUmbenannt as err:
            p.groesse = err.groesse
            if self.festschreiben_versuche == 1:
                _LOGGER.warning("Warteschlange: Paket womöglich noch nicht auf der Platte (%s). Es wird normal geliefert, neuer Versuch "
                                "folgt", err)
            return p
        except Exception:
            self.pakete = [q for q in self.pakete if q is not p]
            raise
        self._geschrieben(p, erg)       # nach dem try: Die Datei gibt es, was jetzt noch kommt, darf das Paket nicht mehr herausnehmen
        return p

    async def _auf_die_platte(self, p: Paket, zeilen: list) -> Geschrieben:
        """0.1.66: Datei des Pakets mit diesen Zeilen schreiben, unter seiner UUID. Fehler gehen an den Aufrufer (siehe _schreiben)."""
        if not self.ungesichert:
            self._festschreiben_gut()          # was einmal war, ist inzwischen geliefert: ein neuer Fall
        vorher, p.stand = p.stand, OFFEN
        try:
            return await self.hass.async_add_executor_job(
                _paket_schreiben, self._pfad(p), p.id, p.erstellt, list(zeilen), self.festschreiben_versuche > 0)
        except NichtUmbenannt as err:
            self._festschreiben_schlecht(err)
            raise
        except Exception:
            p.stand = vorher                   # auf der Platte ist es sicher wie zuvor
            raise

    def _geschrieben(self, p: Paket, erg: Geschrieben) -> None:
        """0.1.66: Die Datei des Pakets gibt es jetzt. Steht auch ihr Name fest?"""
        fehler = getattr(erg, "fehler", None)
        p.groesse, p.stand = int(erg), SICHER if fehler is None else GESCHRIEBEN
        if fehler is not None:
            self._festschreiben_schlecht(fehler)
            return
        self._nachholen_ab = 0.0               # die Platte geht (wieder): Was noch aussteht, gleich nachholen
        self.festschreiben_versuche = min(self.festschreiben_versuche, 1)

    async def ersetzen(self, p: Paket, zeilen: list) -> None:
        """Paket nach dem Kürzen neu schreiben (gleiche UUID). Leer -> Datei weg."""
        if not zeilen:
            await self.entfernen(p)
            return
        # 0.1.36: erst schreiben, dann den Speicherstand ändern. Vorher war p.zeilen schon
        # gekürzt, wenn das Schreiben scheiterte (Platte voll) – die Datei hatte noch alles,
        # ausgeliefert und gelöscht wurde aber das gekürzte Paket, ungezählt.
        # 0.1.66: Danach steht der neue Stand auf der Platte, dann gilt er sofort auch hier
        erg = await self._auf_die_platte(p, zeilen)
        p.zeilen_setzen(zeilen)
        self._geschrieben(p, erg)

    @property
    def ungesichert(self) -> list[Paket]:
        """0.1.66: Pakete, die nicht sicher auf der Platte stehen. Geliefert werden sie wie alle anderen."""
        return [p for p in self.pakete if p.stand != SICHER]

    @property
    def ohne_datei(self) -> list[Paket]:
        """0.1.66: Pakete, deren Datei es womöglich nicht gibt."""
        return [p for p in self.pakete if p.stand == OFFEN]

    @property
    def fuer_sicherung(self) -> list[Paket]:
        """0.1.66: Pakete, die mit ihrer UUID in die Sicherung (.storage) gehören: Es gibt sie womöglich nur im Speicher. Oder sie standen
        schon dort, und ihre Datei ist noch nicht festgeschrieben – dann nicht gegen etwas Unsicheres tauschen."""
        return [p for p in self.pakete if p.stand == OFFEN or (p.stand == GESCHRIEBEN and p.in_sicherung)]

    @property
    def darf_nachholen(self) -> bool:
        """0.1.66: Steht ein Paket nicht sicher auf der Platte, und ist es Zeit für einen neuen Versuch?

        Der erste kommt gleich, dann mit wachsendem Abstand, zusammen höchstens FESTSCHREIBEN_VERSUCHE. Danach zeigt erst das
        nächste Paket, ob die Platte wieder geht (_auf_die_platte)."""
        return (self.festschreiben_versuche < FESTSCHREIBEN_VERSUCHE and time.monotonic() >= self._nachholen_ab
                and bool(self.ungesichert))

    async def nachholen(self) -> bool:
        """0.1.66: Ungesicherte Pakete auf die Platte bringen, mit derselben UUID. Rückgabe: Steht jetzt alles fest?"""
        offen = self.ungesichert
        if not offen:
            self._festschreiben_gut()
            return True
        da, fehler = await self.hass.async_add_executor_job(
            _nachschreiben, self.ordner, [(self._pfad(p), p.groesse, p.id, p.erstellt, list(p.zeilen)) for p in offen])
        for p in offen:
            if p.id in da:
                p.groesse, p.stand = da[p.id], GESCHRIEBEN if fehler is not None else SICHER
        if fehler is not None:
            self._festschreiben_schlecht(fehler)
            return False
        if self.festschreiben_versuche:
            _LOGGER.warning("Warteschlange: %d Pakete stehen jetzt sicher auf der Platte", len(offen))
        self._festschreiben_gut()
        return True

    def _festschreiben_gut(self) -> None:
        self.festschreiben_fehler, self.festschreiben_versuche, self._nachholen_ab = None, 0, 0.0

    def _festschreiben_schlecht(self, fehler: Exception) -> None:
        self.festschreiben_fehler = str(fehler) or type(fehler).__name__
        self.festschreiben_versuche += 1
        n = self.festschreiben_versuche
        self._nachholen_ab = time.monotonic() + (0 if n == 1 else min(SICHERN_WIEDER_S * 2 ** min(n - 2, 10), SICHERN_WIEDER_MAX_S))
        if n == FESTSCHREIBEN_VERSUCHE:
            _LOGGER.warning("Warteschlange: %d Pakete nach %d Versuchen nicht sicher auf der Platte (%s), der nächste kommt mit dem "
                            "nächsten Paket", len(self.ungesichert), n, self.festschreiben_fehler)

    async def entfernen(self, p: Paket) -> None:
        await self.hass.async_add_executor_job(_loeschen, self._pfad(p))
        self.pakete = [q for q in self.pakete if q is not p]

    async def erledigen(self, p: Paket, loeschen: bool = True) -> None:
        """Paket ist angekommen oder sicher in der Quarantäne: aus der Reihe nehmen, Datei löschen.

        0.1.61: Das Löschen darf scheitern (Platte nur noch lesbar, Rechte). Vorher blieb das Paket dann vorn in der
        Warteschlange: Es ging in jedem Takt erneut an den db-server, und nichts dahinter kam mehr dran – auch keine
        neuen Werte. Jetzt wird später weiter gelöscht (aufraeumen). Startet HA vorher neu, erkennt der db-server das
        Paket an seiner ID.
        loeschen=False: Datei vorerst liegen lassen, weil eine andere Sicherung noch nicht auf der Platte steht.
        """
        self.pakete = [q for q in self.pakete if q is not p]
        self.zu_loeschen += await self._dateien_weg([self._pfad(p)]) if loeschen else [self._pfad(p)]

    async def aufraeumen(self) -> None:
        """Dateien erledigter Pakete löschen, bei denen es bisher nicht ging. Was wieder scheitert, bleibt vorgemerkt."""
        self.zu_loeschen = await self._dateien_weg(self.zu_loeschen)

    async def _dateien_weg(self, pfade: list[str]) -> list[str]:
        """Löschen; Rückgabe: was noch liegt. Gemeldet wird einmal, bis wieder etwas gelöscht werden kann."""
        offen, fehler = await self.hass.async_add_executor_job(_alle_loeschen, pfade)
        if offen and not self._loeschen_gemeldet:
            _LOGGER.warning("Warteschlange: Datei eines gelieferten Pakets nicht löschbar, wird jede Minute erneut "
                            "versucht: %s", fehler)
        self._loeschen_gemeldet = bool(offen)
        return offen

    @property
    def zeilen(self) -> int:
        return sum(len(p.zeilen) for p in self.pakete)

    @property
    def groesse(self) -> int:
        """Belegter Platz – 0.1.36 mit unlesbaren Dateien (zählen gegen die MB-Grenze)."""
        return sum(p.groesse for p in self.pakete) + self.unlesbar_groesse

    @property
    def zaehler(self) -> int:
        return sum(p.zaehler for p in self.pakete)

    @property
    def aeltester(self) -> datetime | None:
        return min((p.aeltester for p in self.pakete if p.aeltester is not None), default=None)
