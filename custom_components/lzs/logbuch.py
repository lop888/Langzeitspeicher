"""Index-Gedächtnis (Logbuch): Änderungen am Entitäten-Index des Langzeitspeichers.

Hält fest, wann sich an einer gespeicherten Entität etwas Grundlegendes ändert:
Einheit, device_class, state_class, Art (mittel/letzter), Umbenennung der
entity_id, Entfernen und Neuaufnahme in den Index. Beispiel: "sensor.x, Einheit
am 06.12.2026 von W auf kW".

Das Logbuch liegt in einer eigenen Datenbank (Standard lzs_logbuch, Schema wie
die Integration) und wird nie verdichtet oder gekürzt. Die Messdaten-DB wird
dabei nicht angefasst. Jeder Fehler bleibt hier: Ist die Logbuch-DB nicht
erreichbar oder fehlen ihre Tabellen, sammelt das Logbuch Einträge (auch über
einen Neustart, in .storage) und liefert sie nach - der Schreiber merkt davon nichts.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
import uuid

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .ablage import Ablage
from .const import DOMAIN, LOGBUCH_FELDER, LOGBUCH_MAX_OFFEN, LOGBUCH_TAKT_S, SIGNAL_STATS, UHR_SPRUNG_S
from .db import Datenbank, Verbindungsdaten, hoechstens
from .logik import merkmal_text

_LOGGER = logging.getLogger(__name__)

ART_BASIS = "basis"
ART_NEU = "neu"
ART_UMBENANNT = "umbenannt"
ART_ENTFERNT = "entfernt"
ART_ART = "art"
NEU_VERBINDEN_S = 600      # Tabellen fehlen
VERBINDUNG_WEG_S = 60      # 0.1.63: db-server nicht erreichbar – vorher wartete das Logbuch auch dann zehn Minuten
EINSCHWING_S = 180   # nach dem HA-Start warten, bis alle Integrationen ihre Attribute gesetzt haben
ABSCHLUSS_S = 10     # so lange darf der letzte Schreibversuch beim Beenden dauern
STABIL_S = 60        # eine Änderung zählt erst, wenn sie so lange unverändert besteht
WARTET = "verbunden, wartet auf vollständigen HA-Start"
NUR_LESEN = "nur lesen (dieser Eintrag zeichnet nicht auf)"


def _merkmale(state) -> dict[str, str | None]:
    """Die beobachteten Merkmale einer Entität aus ihrem aktuellen Zustand."""
    a = state.attributes if state is not None else {}
    # 0.1.57: nur bereinigter Text (wie im Schreiber) – eine Liste oder ein Null-Zeichen nimmt die Datenbank nicht an
    return {
        "einheit": merkmal_text(a.get("unit_of_measurement")),
        "device_class": merkmal_text(a.get("device_class")),
        "state_class": merkmal_text(a.get("state_class")),
    }


def _gueltig(state) -> bool:
    """Nur echte Zustände vergleichen: beim Start (Integration noch nicht geladen) oder bei Ausfall
    fehlen Einheit/Klassen, das wäre sonst eine Scheinänderung."""
    return (state is not None and state.state != "unavailable"
            and not state.attributes.get("restored"))


def _text(v) -> str | None:
    return None if v is None else str(v)


def _mit_id(e: dict) -> dict:
    """0.1.40: feste Ereignis-ID je Eintrag (doppelsicheres Einfügen). Einträge aus einer älteren
    Sicherung ohne ID bekommen eine aus ihrem Inhalt abgeleitete – dieselbe bei jedem Laden."""
    if not e.get("id"):
        roh = json.dumps([e.get(k) for k in ("zeit", "entity_id", "art", "alt", "neu", "notiz")], ensure_ascii=False)
        e = {**e, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "lzs-logbuch:" + roh))}
    return e


class Logbuch:
    def __init__(self, hass: HomeAssistant, daten: Verbindungsdaten, logbuch_db: str,
                 entry_id: str, im_index, nur_lesen=None) -> None:
        """im_index: () -> Menge/Dict der entity_ids im Index der Messdaten-DB (Register).

        nur_lesen (0.1.58): () -> True, solange der Eintrag nicht aufzeichnet (Schreiber.passiv). Dann liest das
        Logbuch nur den Stand (für den Export) und trägt nichts ein: Die Entitäten im gemeinsamen Index gehören
        dem Eintrag, der aufzeichnet – sonst stünde eine auf einer Test-HA entfernte Entität gleichen Namens dort
        als „entfernt“, und ihr Stand wäre gelöscht.
        """
        self._nur_lesen = nur_lesen
        self.hass = hass
        self.entry_id = entry_id
        self.datenbank_name = logbuch_db
        self._daten = replace(daten, database=logbuch_db)
        self._im_index = im_index
        self._db: Datenbank | None = None
        self._stand: dict[str, dict[str, str | None]] = {}
        self._offen: list[dict] = []                    # noch nicht geschriebene Einträge
        self._stand_offen: dict[str, dict | None] = {}  # None = Stand löschen
        # 0.1.65: umbenannt, bevor der Stand geladen war: neuer Name -> der, unter dem er in der Datenbank steht
        self._umbenannt: dict[str, str] = {}
        self._bereit = False                            # Stand geladen und Erstabgleich gemacht
        self._leer = False                              # DB-Stand leer -> Ausgangsstand anlegen
        self._ruhig_ab: datetime | None = None          # seit wann HA vollständig läuft
        # Kandidaten: entity_id -> {"m": Merkmale, "seit": seit wann so, "notiz": ...}
        self._kandidaten: dict[str, dict] = {}
        self._naechster_versuch: datetime | None = None
        self._verbindet = False
        self._lock = asyncio.Lock()
        self._gestoppt = False   # nach stoppen(): keine neue Verbindung mehr anhängen
        self._abmelden: list = []
        self._store = Ablage(hass, 1, f"{DOMAIN}_{entry_id}_logbuch")
        self.status = "startet"
        self.letzte: list[dict] = []
        self.letzte_aenderung: datetime | None = None
        self.gesamt: int | None = None
        self.gesamt_veraltet = False   # 0.1.40: Zählen nach dem Schreiben scheiterte – beim nächsten Takt erneut
        self.verworfen = 0
        self._im_flug: set[str] = set()   # 0.1.40: IDs der gerade geschriebenen Einträge
        self._mit_ereignis = False        # Spalte ereignis (logbuch_002) vorhanden
        self._ungesichert = False         # offline gesammelt, noch nicht in .storage
        self._lesend = False              # 0.1.58: zuletzt nur gelesen (siehe nur_lesen)
        self._stopp_task: asyncio.Task | None = None
        self._takt_zuletzt: datetime | None = None   # 0.1.63: siehe _uhr_pruefen

    @property
    def nur_lesen(self) -> bool:
        return bool(self._nur_lesen is not None and self._nur_lesen())

    # ------------------------------------------------------------------ Ablauf

    async def starten(self) -> None:
        """Nie werfen: Der Langzeitspeicher läuft auch ohne Logbuch."""
        try:
            gespeichert = await self._store.async_load() or {}
            self._offen = [_mit_id(e) for e in gespeichert.get("offen", [])]
            self._stand_offen = dict(gespeichert.get("stand_offen", {}))
            self._umbenannt = dict(gespeichert.get("umbenannt", {}))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Logbuch: gespeicherte Einträge nicht lesbar: %s", err)
        self._abmelden.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._zustand))
        self._abmelden.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry))
        self._abmelden.append(async_track_time_interval(self.hass, self._takt, timedelta(seconds=LOGBUCH_TAKT_S)))
        # Verbinden im Hintergrund: ein nicht erreichbarer Server verzögert den Start nicht
        self._abmelden.append(self._start_task_abbrechen)
        self._start_task = self.hass.async_create_background_task(self._takt(), f"{DOMAIN}_logbuch_start")

    def _start_task_abbrechen(self) -> None:
        t = getattr(self, "_start_task", None)
        if t is not None and not t.done():
            t.cancel()

    async def stoppen(self) -> None:
        """Abschluss bei Entladen UND beim normalen HA-Stopp (0.1.40: vom Schreiber nach seinem letzten
        Lieferversuch aufgerufen). Mehrfacher Aufruf wartet auf denselben Abschluss statt erneut zu schreiben."""
        if self._stopp_task is None:
            self._stopp_task = asyncio.ensure_future(self._abschluss())
        await asyncio.shield(self._stopp_task)

    async def _abschluss(self) -> None:
        self._gestoppt = True
        for ab in self._abmelden:
            ab()
        self._abmelden.clear()
        try:
            try:
                await hoechstens(self.hass.async_create_background_task(self._schreiben(), f"{DOMAIN}_logbuch_ende"), ABSCHLUSS_S)
            except Exception:  # noqa: BLE001 – Rest bleibt in .storage
                pass
        finally:
            try:
                # immer sichern: auch "alles geschrieben" ersetzt eine ältere Sicherung
                await self._sichern()
            finally:   # 0.1.61: auch wenn das Sichern scheitert (Platte voll)
                if self._db is not None:
                    db, self._db = self._db, None
                    try:
                        await db.schliessen()
                    except Exception:  # noqa: BLE001
                        pass

    async def _sichern(self) -> None:
        try:
            await self._store.async_save({"offen": list(self._offen), "stand_offen": dict(self._stand_offen),
                                          **({"umbenannt": dict(self._umbenannt)} if self._umbenannt else {})})
            self._ungesichert = False
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Logbuch: offene Einträge nicht gesichert: %s", err)

    async def _takt(self, _now=None) -> None:
        if self._gestoppt:
            return
        self._uhr_pruefen()
        if self._db is None and not self._verbindet and (
                self._naechster_versuch is None or dt_util.utcnow() >= self._naechster_versuch):
            # 0.1.64: immer nur ein Versuch zugleich. Sprang die Uhr vor, während einer lief, begann im nächsten Takt ein
            # zweiter; gelangen beide, blieb die erste Verbindung stehen, ohne dass sie noch jemand benutzte oder schloss
            self._verbindet = True
            try:
                await self._verbinden()
            finally:
                self._verbindet = False
        if self._db is None and self._ungesichert and (self._offen or self._stand_offen) and self._store.darf_wieder:
            # 0.1.40: offline jeden Takt sichern, nicht nur beim fälligen Verbindungsversuch –
            # vorher ging ein Eintrag aus der 600-s-Wartezeit bei einem Neustart verloren
            await self._sichern()
        if self._db is not None and self.gesamt_veraltet:
            await self._zaehlen()
        if self.nur_lesen:
            if self._bereit or not self._lesend:
                # Aufzeichnung (inzwischen) aus: nichts mehr vergleichen; schon Erfasstes geht unten noch raus
                self._bereit, self._lesend = False, True
                self._kandidaten.clear()
            if self._db is not None:
                self._status(NUR_LESEN)
        elif self._db is not None and not self._bereit and self._eingeschwungen():
            if self._lesend:
                await self.stand_auffrischen()   # der andere Eintrag kann ihn weitergeführt haben
                self._lesend = False
            self._erstabgleich()
        if self._bereit:
            self._kandidaten_pruefen()
        await self._schreiben()

    def _uhr_pruefen(self) -> None:
        """0.1.63: Wurde die Uhr zurückgestellt, wandern alle Wartezeiten mit (wie Schreiber._uhr_pruefen)."""
        jetzt = dt_util.utcnow()
        vor, self._takt_zuletzt = self._takt_zuletzt, jetzt
        if vor is None or (jetzt - vor).total_seconds() >= -UHR_SPRUNG_S:
            return
        for name in ("_naechster_versuch", "_ruhig_ab"):
            if getattr(self, name) is not None:
                setattr(self, name, getattr(self, name) + (jetzt - vor))
        for k in self._kandidaten.values():
            k["seit"] += jetzt - vor

    def _eingeschwungen(self) -> bool:
        jetzt = dt_util.utcnow()
        if self._ruhig_ab is None:
            if not self.hass.is_running:
                return False
            self._ruhig_ab = jetzt
        return (jetzt - self._ruhig_ab).total_seconds() >= EINSCHWING_S

    def _erstabgleich(self) -> None:
        if self._leer:
            self._basis()
        else:
            self._abgleich(notiz="beim Start erkannt")
        self._bereit = True
        self._status("ok")

    async def _verbinden(self) -> None:
        self._naechster_versuch = dt_util.utcnow() + timedelta(seconds=NEU_VERBINDEN_S)
        db = Datenbank(self._daten, quelle=f"ha_{DOMAIN}_logbuch")
        try:
            await db.verbinden()
            # genau im konfigurierten Schema prüfen, nicht über den Suchpfad (wie db.schema_pruefen)
            ok = await db.pool.fetchval(
                "SELECT to_regclass(format('%I.index_logbuch', $1::text)) IS NOT NULL "
                "AND to_regclass(format('%I.index_stand', $1::text)) IS NOT NULL", self._daten.schema)
            if not ok:
                await db.schliessen()
                self._status(f"Tabellen fehlen in {self.datenbank_name}/{self._daten.schema} – Skript logbuch_001 einspielen")
                return
            # 0.1.40: Ereignis-ID (logbuch_002) – ohne sie wie bisher, nur ohne Doppelschutz. 0.1.63: Scheitert die Frage,
            # gilt das als „nicht erreichbar“. Vorher schrieb lzs dann ohne den Schutz weiter, obwohl es die Spalte gab.
            self._mit_ereignis = bool(await db.pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = $1 "
                "AND table_name = 'index_logbuch' AND column_name = 'ereignis')", self._daten.schema))
            stand = await self._stand_lesen(db)
            await self._kopf_laden(db)
        except asyncio.CancelledError:
            await db.schliessen()
            raise
        except Exception as err:  # noqa: BLE001
            await db.schliessen()
            self._naechster_versuch = dt_util.utcnow() + timedelta(seconds=VERBINDUNG_WEG_S)
            self._status(f"nicht erreichbar: {err}")
            return
        if self._gestoppt:
            # stoppen() lief, während hier noch verbunden wurde: nicht anhängen, sonst
            # bliebe ein Pool offen, den niemand mehr schließt
            await db.schliessen()
            return
        self._db = db
        self._naechster_versuch = None      # reißt die Verbindung später, geht es im nächsten Takt weiter
        if not self._bereit:
            # Ausgangsstand, solange das Logbuch noch keinen einzigen Eintrag hat
            self._leer = not self.gesamt and not any(e["art"] == ART_BASIS for e in self._offen)
        # 0.1.65: Der Stand geht beim Umbenennen mit, auch wenn er da noch nicht geladen war. Vorher begann er unter dem neuen Namen
        # neu, und eine Änderung aus der Zeit davor fehlte
        for neu, alt in self._umbenannt.items():
            if alt in stand and self._stand_offen.get(neu) is None:
                self._stand_offen[neu] = stand[alt]
        self._umbenannt.clear()
        self._offenen_stand_anwenden(stand)
        if self._bereit:
            # Wiederverbindung: Was seit dem Start beobachtet wurde, gilt
            stand.update(self._stand)
        self._stand = stand
        self._status(NUR_LESEN if self.nur_lesen else "ok" if self._bereit else WARTET)

    async def stand_auffrischen(self) -> None:
        """0.1.58: Beim bloßen Lesen den Stand neu holen – ein anderer Eintrag führt ihn weiter. Wirft nie."""
        if self._db is None:
            return
        try:
            stand = await self._stand_lesen(self._db)
        except Exception as err:  # noqa: BLE001 – der bisherige Stand gilt weiter
            _LOGGER.debug("Logbuch: Stand nicht aufgefrischt: %s", err)
            return
        self._offenen_stand_anwenden(stand)
        self._stand = stand

    def _offenen_stand_anwenden(self, stand: dict[str, dict[str, str | None]]) -> None:
        """Noch nicht geschriebene Stand-Änderungen gelten vor dem DB-Stand."""
        for eid, s in self._stand_offen.items():
            if s is None:
                stand.pop(eid, None)
            else:
                stand[eid] = s

    @staticmethod
    async def _stand_lesen(db: Datenbank) -> dict[str, dict[str, str | None]]:
        return {r["entity_id"]: {"einheit": r["einheit"], "device_class": r["device_class"],
                                 "state_class": r["state_class"]}
                for r in await db.pool.fetch("SELECT entity_id, einheit, device_class, state_class FROM index_stand")}

    async def _kopf_laden(self, db: Datenbank) -> None:
        zeile = await db.pool.fetchrow("SELECT count(*) AS n, max(zeit) AS zuletzt FROM index_logbuch")
        rows = await db.pool.fetch(
            "SELECT zeit, entity_id, art, alt, neu, notiz FROM index_logbuch ORDER BY zeit DESC, id DESC LIMIT 10")
        self.gesamt = zeile["n"]
        self.letzte_aenderung, self.letzte = zeile["zuletzt"], []
        for r in reversed(rows):
            self._zeigen(r["zeit"], dict(r))
        # 0.1.65: Was noch zu schreiben ist, gehört dazu. Vorher fehlte am Sensor, was sich vor dem Verbinden geändert hatte
        for e in self._offen:
            self._zeigen(dt_util.parse_datetime(e["zeit"]), e)

    def _zeigen(self, zeit: datetime, e: dict) -> None:
        """Einen Eintrag in die Anzeige am Sensor: die zehn neuesten nach ihrer Zeit, jeder einmal."""
        z = {"zeit": zeit.isoformat(timespec="seconds"), **{k: e[k] for k in ("entity_id", "art", "alt", "neu", "notiz")}}
        if z not in self.letzte:
            self.letzte = sorted([z, *self.letzte], key=lambda x: x["zeit"], reverse=True)[:10]
        if self.letzte_aenderung is None or zeit > self.letzte_aenderung:
            self.letzte_aenderung = zeit

    # -------------------------------------------------------------- Erkennen

    def _basis(self) -> None:
        """Erster Start: heutigen Stand festhalten, ohne für jede Entität einen Eintrag."""
        n = spaeter = 0
        for eid in list(self._im_index()):
            st = self.hass.states.get(eid)
            if not _gueltig(st):
                spaeter += 1   # kommt still in den Stand, sobald die Entität verfügbar und stabil ist
                continue
            m = _merkmale(st)
            self._stand[eid] = m
            self._stand_offen[eid] = m
            n += 1
        notiz = f"Ausgangsstand: {n} Entitäten im Index"
        if spaeter:
            notiz += f", {spaeter} noch nicht verfügbar (werden still nachgetragen)"
        self._eintrag("*", ART_BASIS, None, str(n), notiz)

    def _abgleich(self, notiz: str | None = None) -> None:
        """Start: alle Index-Entitäten gegen den Stand prüfen (Änderungen, während HA aus war).
        Läuft über die Kandidaten, zählt also erst nach STABIL_S."""
        jetzt = dt_util.utcnow()
        for eid in list(self._im_index()):
            st = self.hass.states.get(eid)
            if _gueltig(st):
                self._kandidaten[eid] = {"m": _merkmale(st), "seit": jetzt, "notiz": notiz}

    def _kandidaten_pruefen(self) -> None:
        """Nur stabile Zustände vergleichen: kurze Zwischenzustände (Integration lädt neu,
        Attribute kommen nacheinander) erzeugen so keine Scheinänderungen."""
        if not self._kandidaten:
            return
        jetzt = dt_util.utcnow()
        index = self._im_index()
        for eid, k in list(self._kandidaten.items()):
            if (jetzt - k["seit"]).total_seconds() < STABIL_S:
                continue
            del self._kandidaten[eid]
            if eid not in self._stand:
                if eid in index:   # war beim Ausgangsstand/Aufnehmen noch nicht verfügbar: still nachtragen
                    self._stand[eid] = k["m"]
                    self._stand_offen[eid] = k["m"]
                    self._ungesichert = True
                continue
            self._vergleichen(eid, k["m"], k["notiz"], k["seit"])

    def _vergleichen(self, eid: str, neu: dict, notiz: str | None = None, zeit: datetime | None = None) -> None:
        alt = self._stand.get(eid)
        if alt is None:
            return
        geaendert = False
        for feld in LOGBUCH_FELDER:
            if _text(alt.get(feld)) != _text(neu[feld]):
                self._eintrag(eid, feld, _text(alt.get(feld)), _text(neu[feld]), notiz, zeit)
                geaendert = True
        if geaendert:
            self._stand[eid] = neu
            self._stand_offen[eid] = neu
            self._ungesichert = True

    @callback
    def _zustand(self, event: Event) -> None:
        if not self._bereit:
            return  # der Abgleich nach dem Einschwingen holt das nach
        neu = event.data.get("new_state")
        if not _gueltig(neu):
            return
        eid = neu.entity_id
        alt = event.data.get("old_state")
        if alt is not None and alt.attributes is neu.attributes and _gueltig(alt):
            # 0.1.63: nur, wenn schon der vorige Zustand zählte. Meldet sich ein Sensor zuerst als „unavailable“ mit neuer
            # Einheit und dann mit einem Wert, sind die Attribute dieselben – die Änderung fehlte bis zum nächsten HA-Start.
            return
        k = self._kandidaten.get(eid)
        if eid in self._stand:
            m = _merkmale(neu)
            if k is None and m == self._stand[eid]:
                return
        elif eid in self._im_index():
            m = _merkmale(neu)
        else:
            return
        if k is None or k["m"] != m:
            self._kandidaten[eid] = {"m": m, "seit": dt_util.utcnow(), "notiz": k["notiz"] if k else None}

    @callback
    def _registry(self, event: Event) -> None:
        if self.nur_lesen:
            return
        d = event.data
        aktion = d.get("action")
        eid = d.get("entity_id", "")
        if aktion == "update" and d.get("old_entity_id"):
            alt = d["old_entity_id"]
            if alt in self._stand or alt in self._im_index():
                self._eintrag(eid, ART_UMBENANNT, alt, eid)
                m = self._stand.pop(alt, None) or self._stand_offen.get(alt)
                self._stand_offen[alt] = None
                if m is None and not self.stand_geladen:
                    self._umbenannt[eid] = self._umbenannt.pop(alt, alt)
                elif m is None and _gueltig(st := self.hass.states.get(eid)):
                    m = _merkmale(st)
                if m is not None:
                    self._stand[eid] = m
                    self._stand_offen[eid] = m
                if (k := self._kandidaten.pop(alt, None)) is not None:
                    self._kandidaten[eid] = k
        elif aktion == "remove" and (eid in self._stand or eid in self._im_index()):
            # 0.1.63: auch, solange der Stand noch nicht geladen ist (nach dem HA-Start, Logbuch-DB nicht erreichbar).
            # Vorher fehlte dann der Eintrag, und die entfernte Entität blieb für immer im Stand.
            self._eintrag(eid, ART_ENTFERNT, None, None)
            self._stand.pop(eid, None)
            self._umbenannt.pop(eid, None)
            self._kandidaten.pop(eid, None)
            self._stand_offen[eid] = None

    # ------------------------------------------------------- Auskunft

    @property
    def stand_geladen(self) -> bool:
        """Der letzte bekannte Stand je Entität (index_stand) ist aus der Logbuch-DB geladen."""
        return self._db is not None or self._bereit

    def merkmale(self, eid: str) -> dict[str, str | None] | None:
        """Letzter bekannter Stand einer Entität (Einheit, device_class, state_class) – oder
        None, wenn das Logbuch sie nicht kennt. Für den Export: Art einer Statistik, wenn HA die Entität
        nicht (mehr) kennt. Nur lesen."""
        m = self._stand.get(eid)
        return dict(m) if m is not None else None

    # ------------------------------------------------------- Hooks Schreiber

    @callback
    def neu(self, entity_ids: list[str]) -> None:
        """Vom Schreiber: Entitäten wurden neu in den Index der Messdaten-DB aufgenommen."""
        if self.nur_lesen:
            return
        for eid in entity_ids:
            if eid in self._stand:
                continue
            st = self.hass.states.get(eid)
            m = _merkmale(st) if _gueltig(st) else None
            if m is not None:   # Stand erst, wenn die Merkmale STABIL_S bestehen
                self._kandidaten[eid] = {"m": m, "seit": dt_util.utcnow(), "notiz": None}
            self._eintrag(eid, ART_NEU, None, m["einheit"] if m else None, "in den Index aufgenommen")

    @callback
    def art(self, eid: str, alt: str, neu: str) -> None:
        """Vom Schreiber: Art (mittel/letzter) einer Index-Entität geändert."""
        if self.nur_lesen:
            return
        self._eintrag(eid, ART_ART, alt, neu)

    # ---------------------------------------------------------------- Schreiben

    def _eintrag(self, eid: str, art: str, alt, neu, notiz: str | None = None,
                 zeit: datetime | None = None) -> None:
        e = {"zeit": (zeit or dt_util.utcnow()).isoformat(), "entity_id": eid, "art": art,
             "alt": _text(alt), "neu": _text(neu), "notiz": notiz, "id": str(uuid.uuid4())}
        self._offen.append(e)
        self._ungesichert = True
        self._begrenzen()
        self._zeigen(dt_util.parse_datetime(e["zeit"]), e)
        _LOGGER.info("Logbuch: %s %s %s -> %s", eid, art, alt, neu)
        self._melden()

    def _begrenzen(self) -> None:
        """Höchstens LOGBUCH_MAX_OFFEN Einträge sammeln (die ältesten fallen weg). 0.1.40: nie während
        eines Schreibvorgangs – vorher löschte das vorn aus der laufenden Liste, und die Bestätigung
        entfernte danach pauschal die Batchlänge: ein neuer Eintrag ging verloren (10.000 + 1)."""
        if self._im_flug or len(self._offen) <= LOGBUCH_MAX_OFFEN:
            return
        weg = len(self._offen) - LOGBUCH_MAX_OFFEN
        del self._offen[:weg]
        self.verworfen += weg

    async def _zaehlen(self) -> None:
        try:
            zeile = await self._db.pool.fetchrow("SELECT count(*) AS n FROM index_logbuch")
            self.gesamt = zeile["n"]
            self.gesamt_veraltet = False
        except Exception as err:  # noqa: BLE001 – nur die Anzeige; nächster Takt versucht es erneut
            self.gesamt_veraltet = True
            _LOGGER.debug("Logbuch: Anzahl nicht abrufbar: %s", err)
        self._melden()

    async def _schreiben(self) -> None:
        if self._db is None or not (self._offen or self._stand_offen):
            return
        async with self._lock:
            # erneut prüfen: Ein zweiter Aufruf (Takt + Stopp) wartet am Lock, während der
            # erste nach einem Fehler die Verbindung schließt
            if self._db is None:
                return
            self._offen = [e if e.get("id") else _mit_id(e) for e in self._offen]
            eintraege = list(self._offen)
            stand = dict(self._stand_offen)
            if not eintraege and not stand:
                return
            quelle = DOMAIN
            ids = {e["id"] for e in eintraege}
            self._im_flug = ids
            bestaetigt = False
            try:
                try:
                    async with self._db.pool.acquire() as con:
                        async with con.transaction():
                            if eintraege and self._mit_ereignis:
                                # 0.1.40: feste Ereignis-ID – ein Eintrag, der schon in der DB steht (Bestätigung
                                # verloren, Neustart mit alter Sicherung), wird nicht ein zweites Mal geschrieben
                                await con.executemany(
                                    "INSERT INTO index_logbuch (zeit, entity_id, art, alt, neu, notiz, quelle, ereignis) "
                                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::uuid) ON CONFLICT (ereignis) DO NOTHING",
                                    [(dt_util.parse_datetime(e["zeit"]), e["entity_id"], e["art"], e["alt"], e["neu"],
                                      e["notiz"], quelle, e["id"]) for e in eintraege])
                            elif eintraege:
                                await con.executemany(
                                    "INSERT INTO index_logbuch (zeit, entity_id, art, alt, neu, notiz, quelle) "
                                    "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                                    [(dt_util.parse_datetime(e["zeit"]), e["entity_id"], e["art"], e["alt"], e["neu"],
                                      e["notiz"], quelle) for e in eintraege])
                            hoch = [(k, v.get("einheit"), v.get("device_class"), v.get("state_class"))
                                    for k, v in stand.items() if v is not None]
                            if hoch:
                                await con.executemany(
                                    "INSERT INTO index_stand (entity_id, einheit, device_class, state_class, geaendert) "
                                    "VALUES ($1, $2, $3, $4, now()) ON CONFLICT (entity_id) DO UPDATE SET "
                                    "einheit = EXCLUDED.einheit, device_class = EXCLUDED.device_class, "
                                    "state_class = EXCLUDED.state_class, geaendert = now()", hoch)
                            weg = [k for k, v in stand.items() if v is None]
                            if weg:
                                await con.execute("DELETE FROM index_stand WHERE entity_id = ANY($1::text[])", weg)
                        bestaetigt = True   # Transaktion committet – ab hier zählt es als geschrieben
                except Exception as err:  # noqa: BLE001
                    db, self._db = self._db, None
                    if db is not None:
                        try:
                            await db.schliessen()
                        except Exception:  # noqa: BLE001
                            pass
                    if not bestaetigt:   # bleibt offen, nächster Takt / nach Neuverbindung
                        self._status(f"nicht erreichbar: {err}")
                        self._ungesichert = True
                        await self._sichern()
                        return
                    # 0.1.40: Commit gelungen, nur die Rückgabe der Verbindung scheiterte – vorher blieb der
                    # Eintrag offen und kam ein zweites Mal in die DB
                    _LOGGER.warning("Logbuch: geschrieben, Verbindung danach verworfen: %s", err)
                # Bestätigt: genau die geschriebenen Einträge entfernen (nach ID, nicht nach Anzahl –
                # während des Schreibens kann Neues dazugekommen und Altes begrenzt worden sein)
                self._offen = [e for e in self._offen if e["id"] not in ids]
                for k, v in stand.items():
                    if self._stand_offen.get(k, "x") == v:
                        self._stand_offen.pop(k, None)
            finally:
                self._im_flug = set()
                self._begrenzen()
            if self._db is not None:
                await self._zaehlen()
            else:
                self.gesamt_veraltet = True
            self._status(NUR_LESEN if self.nur_lesen else "ok" if self._bereit else WARTET)
            await self._sichern()

    # ---------------------------------------------------------------- Anzeige

    def _status(self, text: str) -> None:
        if text != self.status:
            # 0.1.58: Das Warten nach jedem HA-Start ist kein Fehler (stand sonst bei jedem Start als Warnung im Log)
            (_LOGGER.info if text in ("ok", WARTET, NUR_LESEN) else _LOGGER.warning)("Logbuch: %s", text)
        self.status = text
        self._melden()

    @callback
    def _melden(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_STATS.format(self.entry_id))

    @property
    def offen(self) -> int:
        return len(self._offen)
