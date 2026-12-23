"""Warteschlange auf der HA-Platte (ab 0.1.31, Punkt 4).

Ist der db-server nicht erreichbar, wird der Puffer etwa jede Minute zu einem Paket
versiegelt und als eigene Datei abgelegt. Jedes Paket hat ab dem Versiegeln eine feste
UUID; geliefert wird es genau unter dieser UUID (db.Lieferung.id). Ein Paket, das schon
angekommen ist, dessen Datei aber wegen Absturz/Stromausfall noch liegt, erkennt die DB
an der UUID im Lieferprotokoll ("schon_erhalten") – es gibt also keine Doppelten.

Gespeichert werden die Zeilen noch mit entity_id und Attributsatz (nicht mit DB-Nummern):
Neue Entitäten und Attributsätze lassen sich während des Ausfalls nicht registrieren.

Eine Datei je Paket: Das Ablegen schreibt nur das neue Paket (nicht jedes Mal die ganze
Warteschlange), geliefert wird die Datei gelöscht. Schreiben atomar (tmp + fsync + replace).
"""

from __future__ import annotations

from collections.abc import Iterator

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import logging
import os
import uuid

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

ENDUNG = ".json"


@dataclass
class Paket:
    """Versiegelte Zeilen mit fester Lieferungs-ID."""

    zeilen: list
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    erstellt: datetime = field(default_factory=dt_util.utcnow)
    groesse: int = 0   # Bytes der Datei
    # 0.1.61: wie weit gekürzt (0 = voll, 1 = ein Wert je Minute, 2 = nur noch Zählerstände und Ausfälle). Fertige
    # Pakete werden beim Kürzen übersprungen. Vorher ging jede Minute wieder jede Zeile durch die Hauptschleife –
    # bei 100 MB rund 800.000 Zeilen, bis über eine Sekunde am Stück.
    stufe: int = 0
    # 0.1.44: (ältester Zeitpunkt, Zahl wichtiger Zeilen), einmal je Zeilenstand gerechnet.
    # Vorher liefen die Sensor-Attribute bei jeder Meldung über alle Zeilen auf der Platte.
    _kennzahlen: tuple | None = field(default=None, repr=False, compare=False)

    @property
    def dateiname(self) -> str:
        # Zeit vorne: Sortieren nach Name = nach Alter
        return f"{self.erstellt:%Y%m%dT%H%M%S%f}_{self.id}{ENDUNG}"

    def _kennzahlen_holen(self) -> tuple:
        if self._kennzahlen is None:
            self._kennzahlen = (min((z.zeit for z in self.zeilen), default=None),
                                sum(1 for z in self.zeilen if z.wichtig))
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

    def als_json(self) -> dict:
        return {"id": str(self.id), "erstellt": self.erstellt.isoformat(),
                "zeilen": [z.als_json() for z in self.zeilen]}


def _schreiben(pfad: str, text: str) -> int:
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    tmp = pfad + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, pfad)
    except BaseException:
        # 0.1.34: Platte voll o. ä. – keine halbe .tmp-Datei liegen lassen (belegt sonst
        # genau den Platz, der fehlt); das Original (falls da) ist unverändert
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return os.path.getsize(pfad)


def _paket_schreiben(pfad: str, p_id: uuid.UUID, erstellt: datetime, zeilen: list) -> int:
    """Im Executor (0.1.35): JSON bauen und schreiben. Vorher lief json.dumps() in der
    HA-Hauptschleife – bei 20.000 Zeilen je Paket spürbar blockierend."""
    text = json.dumps({"id": str(p_id), "erstellt": erstellt.isoformat(),
                       "zeilen": [z.als_json() for z in zeilen]}, separators=(",", ":"))
    return _schreiben(pfad, text)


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
            d = json.loads(text)
            p = Paket(zeilen=[zeile_aus_json(z) for z in d["zeilen"]], id=uuid.UUID(d["id"]),
                      erstellt=datetime.fromisoformat(d["erstellt"]), groesse=groesse)
            _paket_pruefen(p, name)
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
            groesse = os.path.getsize(pfad)
        except (OSError, UnicodeDecodeError) as err:
            try:
                groesse = os.path.getsize(pfad) if os.path.isfile(pfad) else 0
            except OSError:
                groesse = 0
            yield name, err, groesse   # 0.1.36: Größe auch für unlesbare Dateien
            continue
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

    def _pfad(self, p: Paket) -> str:
        return os.path.join(self.ordner, p.dateiname)

    async def laden(self) -> int:
        """Pakete vom letzten Lauf einlesen. Unlesbare Dateien bleiben liegen (nichts löschen)."""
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

    async def ablegen(self, zeilen: list, pid: uuid.UUID | None = None) -> Paket:
        """Neues Paket versiegeln und sicher speichern. Fehler gehen an den Aufrufer.

        pid (0.1.39): feste Lieferungs-ID, z. B. für beim Beenden gerettete Zeilen.
        """
        p = Paket(zeilen=zeilen, id=pid) if pid is not None else Paket(zeilen=zeilen)
        p.groesse = await self.hass.async_add_executor_job(
            _paket_schreiben, self._pfad(p), p.id, p.erstellt, list(zeilen))
        self.pakete.append(p)
        return p

    async def ersetzen(self, p: Paket, zeilen: list) -> None:
        """Paket nach dem Kürzen neu schreiben (gleiche UUID). Leer -> Datei weg."""
        if not zeilen:
            await self.entfernen(p)
            return
        # 0.1.36: erst schreiben, dann den Speicherstand ändern. Vorher war p.zeilen schon
        # gekürzt, wenn das Schreiben scheiterte (Platte voll) – die Datei hatte noch alles,
        # ausgeliefert und gelöscht wurde aber das gekürzte Paket, ungezählt.
        groesse = await self.hass.async_add_executor_job(
            _paket_schreiben, self._pfad(p), p.id, p.erstellt, list(zeilen))
        p.zeilen_setzen(zeilen)
        p.groesse = groesse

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
