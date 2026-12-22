"""Schreiber: Events filtern, puffern und gebündelt an den db-server liefern."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import math
import logging
import time
import uuid

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_change, async_track_time_interval
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ART_LETZTER,
    ATTR_CACHE_MAX,
    ATTR_CACHE_TAGE,
    ART_MITTEL,
    BETA,
    BOOL_DOMAINS,
    DATENFEHLER_VERSUCHE,
    DEFAULT_OPTIONS,
    DOMAIN,
    HALBIEREN_MAX_AUFRUFE,
    LEBENSZEICHEN_S,
    LETZTER_VERSUCH_SEKUNDEN,
    LIEFERUNG_MAX_ALTER_TAGE,
    NACHSENDEN_MAX_LIEFERUNGEN,
    NACHSENDEN_MAX_S,
    OPT_WARTESCHLANGE_MB,
    VERSIEGELN_S,
    VERSIEGELN_ZEILEN,
    ZURUECK_MAX_ZEILEN,
    ZURUECK_VERSUCH_S,
    OPT_ART_LETZTER,
    OPT_ART_MITTEL,
    OPT_BETA_ACTIVE,
    OPT_BETA_LABEL,
    OPT_BETA_MODE,
    OPT_BETA_WINDOW_LEN,
    OPT_BETA_WINDOW_START,
    OPT_BUFFER_MAX,
    OPT_FEHLER_AUSNAHMEN,
    OPT_NOTFALL_FREI,
    NOTFALL_WIEDERHOLEN_S,
    OPT_FEHLER_ENTITAETEN,
    FEHLER_AUSNAHMEN_WIEDERHOLEN_S,
    OPT_IGNORE_ATTR_ONLY,
    OPT_INTERVAL,
    OPT_IMMER,
    OPT_INVALID_STATES,
    OPT_NIE,
    OPT_PROFILE,
    OPT_STARTSPERRE,
    ROHDATEN_MIN_TAGE,
    STARTBESTAND_MAX_ALTER_TAGE,
    SIGNAL_STATS,
)
from .db import Datenbank, Lieferung, SchemaFehler, ist_datenfehler, ist_eingabefehler
from .warteschlange import Paket, Warteschlange

# 0.1.39: feste ID für beim Beenden gerettete lose Zeilen. Aus dem Inhalt abgeleitet, damit
# derselbe Rest nach einem Absturz dieselbe Lieferungs-ID bekommt – die DB erkennt ihn dann.
_REST_NS = uuid.UUID("6f1c2a4e-0d3b-4c1e-9a7b-5e2f8c0d1a39")


def _rest_id_039(zeilen: list) -> uuid.UUID:
    return uuid.uuid5(_REST_NS, json.dumps([z.als_json() for z in zeilen], default=str, sort_keys=True))


def _rest_id(zeilen: list, quelle: str) -> uuid.UUID:
    """0.1.41: die Quelle (Eintrag) gehört zur ID – zwei unabhängige Schreiber mit zufällig gleichem
    Rest sind zwei Lieferungen, nicht eine."""
    return uuid.uuid5(_REST_NS, quelle + "|" + json.dumps([z.als_json() for z in zeilen], default=str, sort_keys=True))
from .logik import (
    AKTION_NULL,
    ART_FREIGABE,
    AKTION_VERWERFEN,
    KEIN_PROFIL,
    WAS_ATTRIBUTE,
    WAS_ENTITAET,
    WAS_FEHLER,
    Entscheid,
    Profil,
    fenster_aktiv,
    merkmal_text,
    profil_entscheiden,
    profil_hinweise,
    profil_kurztext,
    profile_laden,
    text_bereinigen,
    ziel_gueltig,
    ziel_pruefen,
    ziel_trifft,
    FEHLER_OK,
    AttributRegeln,
    AusfallVerfolger,
    ausduennen,
    ausgeblendet,
    ausnahme_gueltig,
    Fakten,
    FehlerVerfolger,
    ModusRegeln,
    Regeln,
    art_ermitteln,
    attribute_json,
    beta_erlaubt,
    entscheide,
    entscheide_grund,
    fehler_code,
    fehler_entitaet,
    ist_fehler_entitaet,
    ist_zaehler,
    puffer_kuerzen,
    wartezeit,
    wert_aufteilen,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class Zeile:
    """Eine gepufferte Messung, noch mit entity_id statt Nummer."""

    zeit: datetime
    entity_id: str
    wert_num: float | None
    wert_text: str | None
    attr_hash: bytes | None
    attr_json: str | None
    art: str
    einheit: str | None
    zaehler: bool = False

    @property
    def ist_null(self) -> bool:
        return self.wert_num is None and self.wert_text is None

    @property
    def wichtig(self) -> bool:
        """Bei vollem Puffer zuletzt verwerfen: Zähler, Ausfall-Markierungen, Fehler-Entitäten."""
        return self.zaehler or self.ist_null

    def als_json(self) -> list:
        return [self.zeit.isoformat(), self.entity_id, self.wert_num, self.wert_text,
                self.attr_hash.hex() if self.attr_hash else None, self.attr_json,
                self.art, self.einheit, self.zaehler]

    @classmethod
    def aus_json(cls, d: list) -> Zeile:
        # 0.1.57: Textwert und Einheit so bereinigen wie beim Erfassen. Eine Sicherung oder ein Paket aus
        # einer älteren Version kann eine Zahl als Einheit oder ein halbes Unicode-Zeichen enthalten (damit
        # stand die Lieferung dort still) – diese Zeilen sollen nach dem Update ankommen, nicht liegen bleiben.
        return cls(datetime.fromisoformat(d[0]), d[1], d[2],
                   text_bereinigen(d[3]) if isinstance(d[3], str) else d[3],
                   bytes.fromhex(d[4]) if d[4] else None, d[5], d[6],
                   d[7] if isinstance(d[7], (list, dict)) else merkmal_text(d[7]), d[8])

    @classmethod
    def aus_json_geprueft(cls, d: list) -> Zeile:
        """Wie aus_json, aber jeder Wert muss die Form haben, in der diese Integration ihn schreibt (0.1.57).

        Für Paketdateien der Warteschlange: Eine von Hand veränderte Datei mit gültigem JSON, aber
        z. B. einer Liste als Messwert oder einer Zahl als Name wurde vorher geladen und hielt dann
        die Lieferung an (jeder Versuch scheiterte an derselben Zeile). Jetzt gilt so eine Datei als
        unlesbar: Sie bleibt liegen und wird gemeldet.
        """
        if not isinstance(d, list) or len(d) < 9:
            raise ValueError("Zeile hat nicht die erwarteten 9 Felder")
        zeit, eid, num, text, ahash, ajson, art, einheit, zaehler = d[:9]
        if not isinstance(zeit, str):
            raise ValueError("Zeit ist kein Text")
        if not isinstance(eid, str) or not eid or "\x00" in eid:
            raise ValueError("Name der Entität fehlt oder ist kein Text")
        if num is not None and (isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(num)):
            raise ValueError(f"Messwert von {eid} ist keine endliche Zahl")
        if text is not None and not isinstance(text, str):
            raise ValueError(f"Textwert von {eid} ist kein Text")
        if (ahash is None) != (ajson is None) or (ahash is not None and not (isinstance(ahash, str) and isinstance(ajson, str))):
            raise ValueError(f"Attributsatz von {eid} unvollständig oder kein Text")
        if ajson is not None and not isinstance(json.loads(ajson), dict):
            raise ValueError(f"Attributsatz von {eid} ist kein JSON-Objekt")
        if art not in (ART_MITTEL, ART_LETZTER):
            raise ValueError(f"Art von {eid} unbekannt")
        if einheit is not None and not isinstance(einheit, (str, bool, int, float)):
            # Zahl oder wahr/falsch als Einheit konnte eine ältere Version selbst schreiben: wird zu Text
            raise ValueError(f"Einheit von {eid} ist weder Text noch Zahl")
        if not isinstance(zaehler, bool):
            raise ValueError(f"Zähler-Angabe von {eid} ist weder true noch false")
        z = cls.aus_json(d)           # bereinigt Textwert und Einheit
        for s in (z.entity_id, z.attr_json):
            if s is not None:
                s.encode("utf-8")     # halbe Unicode-Zeichen: UnicodeEncodeError ist ein ValueError
        return z


class _IndexSicht:
    """Register-Namen ohne Fehler-Entitäten, ohne Kopie (Prüfen in O(1) bei jedem Event)."""

    __slots__ = ("_reg",)

    def __init__(self, reg: dict) -> None:
        self._reg = reg

    def __contains__(self, eid: object) -> bool:
        return eid in self._reg and not ist_fehler_entitaet(str(eid))

    def __iter__(self):
        return (e for e in self._reg if not ist_fehler_entitaet(e))


class Schreiber:
    """Hängt am Event-Bus, entscheidet pro Event, liefert in Paketen."""

    def __init__(self, hass: HomeAssistant, db: Datenbank, optionen: dict, entry_id: str) -> None:
        self.hass = hass
        self.db = db
        self.entry_id = entry_id
        # 0.1.41: geretteter loser Rest vom letzten Beenden (feste ID, Zeilen-Objekte), solange er
        # nicht geliefert, versiegelt oder als Nachlieferung gesichert ist
        self._rest: tuple[uuid.UUID, list] | None = None
        # 0.1.48: Zeilen, die gerade zu einer Lieferung werden (aus dem Puffer genommen, die Lieferung steht
        # noch nicht, weil der db-server erst neue Entitäten/Attributsätze nummerieren muss). Hängt die
        # Verbindung genau dann und wird HA beendet, standen sie vorher in keiner Sicherung.
        self._in_arbeit: list[Zeile] = []
        self._meta: tuple[dict | None, dict | None] = (None, None)   # 0.1.41: zu _datensaetze
        self.logbuch = None   # Index-Gedächtnis (0.1.23), gesetzt von __init__
        self.opt: dict = {}
        self.regeln = Regeln()
        self.attr_regeln = AttributRegeln()
        self.modus = ModusRegeln()
        self.ungueltig: frozenset[str] = frozenset()
        self.verfolger = AusfallVerfolger()
        # Fehler-Entitäten (0.1.24): letzter geschriebener Code je Entität
        self.fehler = FehlerVerfolger()
        # Ausnahmen der Ausfall-Liste (0.1.26): in die DB spiegeln, sobald möglich
        self._ausnahmen_offen = True
        self._ausnahmen_naechster: datetime | None = None
        self._ausnahmen_gemeldet = False
        # Notfall-API (0.1.54): Sperre in die DB spiegeln – nach dem Verbinden, bei jeder Änderung der
        # Option und sobald SQL 880 auftaucht. HA ist führend.
        self._notfall_offen = True
        self._notfall_naechster: datetime | None = None
        self._notfall_gemeldet = False
        self._notfall_mit_vorher = False
        # 0.1.58: Einstellungen, die der Nutzer in diesem Eintrag geändert hat (gehen auch ohne Aufzeichnung in
        # die DB, siehe passiv)
        self._ausnahmen_gewollt = False
        self._ausnahmen_aus_db: list[str] | None = None
        self._notfall_gewollt = False
        # Profile (0.1.29): Treffer je Entität (ohne Zeitbezug, darum zwischenspeicherbar),
        # Sonnenzeiten je Tag, Fehler in Wartezeit (Mindestdauer), im Fenster unterdrückte
        # Fehler und gesperrte Werte (beides wird zum Fensterende nachgeholt)
        self.profile: list[Profil] = []
        self._immer: list[str] = []
        self._nie: list[str] = []
        self._profil_treffer: dict[str, tuple] = {}
        self._sonne: dict[tuple[str, date], datetime | None] = {}
        self._fehler_wartet: dict[str, list] = {}
        self._fehler_unterdrueckt: dict[str, str | None] = {}
        self._werte_gesperrt: dict[str, str | None] = {}
        self._profil_aktiv: frozenset[str] = frozenset()
        self.profil_zaehler: dict[str, dict[str, int]] = {}
        self.profil_info: dict = {"profile": {}, "listen": {}, "konflikte": []}
        self._minute = None

        self._fakten: dict[str, Fakten] = {}
        self._entscheidung: dict[str, bool] = {}
        # 0.1.44: eigene Entität der Integration? (vorher je Event eine Registry-Abfrage)
        self._eigen: dict[str, bool] = {}
        self._register: dict[str, tuple[int, str, str | None]] = {}
        # Art in der DB festgelegt (art_fest) / automatisch auf "letzter" hochzustufen
        self._art_fest: set[str] = set()
        self._art_hoch: set[str] = set()
        self._alias: dict[str, str] = {}
        self._attr_ids: dict[bytes, int] = {}
        self._attr_ids_seit = dt_util.utcnow()
        # Letzter gesendeter Attributsatz je Entität und der UTC-Tag, an dem er zuletzt
        # mitging: Er geht mindestens einmal pro Tag erneut mit, sonst verschwindet ein
        # lange unveränderter Satz mit seiner Rohzeile nach 10 Tagen aus der DB.
        self._letzter_attr: dict[str, tuple[bytes, date]] = {}
        self._einheit_gewarnt: set[str] = set()
        self._puffer_voll_gemeldet: datetime | None = None
        self._puffer_verworfen_offen = 0

        self.puffer: list[Zeile] = []
        self.offen: Lieferung | None = None
        # Vom letzten Beenden wiederhergestellt: bleiben gespeichert, bis jede
        # einzelne Lieferung bestätigt ist (Absturz vorher -> beim Start erneut)
        self.nachliefern: list[Lieferung] = []
        self.quarantaene: list[Lieferung] = []
        self._store: Store = Store(hass, 1, f"{DOMAIN}_{entry_id}_quarantaene")
        # Warteschlange auf der HA-Platte (0.1.31): versiegelte Pakete bei DB-Ausfall
        self.warteschlange = Warteschlange(
            hass, hass.config.path(".storage", f"{DOMAIN}_{entry_id}_warteschlange"), Zeile.aus_json_geprueft)
        self._offen_paket: Paket | None = None   # Paket, aus dem self.offen gebildet ist
        # 0.1.57: Zeilen von Entitäten, die der db-server nicht registriert (Datenfehler an genau dieser
        # Entität). Sie warten hier, alles andere läuft weiter; alle ZURUECK_VERSUCH_S ein neuer Versuch.
        # Vorher hielt eine einzige solche Entität die ganze Lieferung an.
        self._zurueck: list[Zeile] = []
        self._zurueck_grund: dict[str, str] = {}      # Entität -> Meldung des db-servers
        self._zurueck_gemeldet: dict[str, str] = {}   # schon gemeldet (nicht bei jedem Versuch erneut)
        self._zurueck_probe: set[str] = set()         # gerade wieder eingereiht: klappt es diesmal?
        self._zurueck_versuch: datetime | None = None
        self._zuletzt_versiegelt: datetime | None = None
        self._versiegeln_pause_bis: datetime | None = None
        # 0.1.39: eine Sicherung (Quarantäne/Nachlieferungen) ist gescheitert und steht noch aus
        self._sicherung_offen = False
        self._warteschlange_voll_gemeldet = False
        self._lock = asyncio.Lock()
        self._abmelden: list = []
        self._timer = None
        self._vorschau_spaeter = None
        self._zuletzt_gemeldet: datetime | None = None
        self._fehler_in_folge = 0
        self._naechster_versuch: datetime | None = None
        self._start_bis: datetime | None = None
        # 0.1.44: Prüfung am Ende der Startsperre (wer dann noch ungültig ist, ist ausgefallen)
        self._sperre_ende = None
        # 0.1.48: wann die Startsperre endete (die Prüfung dort ist gelaufen) und ob seither Ausfälle
        # verworfen wurden, weil der db-server noch keine Fehler-Entitäten kannte (siehe _fehler_nachpruefen)
        self._sperre_vorbei: datetime | None = None
        self._fehler_verpasst = False
        self._abgemeldet = False
        self._gestartet = False
        self._startbestand_offen = False
        # Lebenszeichen (0.1.35): ab wann HA nachweislich alle Änderungen erfasst
        # (Ende der Startsperre) und wann zuletzt eins bestätigt wurde
        self._lebend_bis: datetime | None = None
        self._lebenszeichen_zuletzt: datetime | None = None
        # Gesetzt mit Beginn des letzten Lieferversuchs beim Beenden: Ab dann liefert
        # kein Takt mehr, und jede Sicherung ist eine volle Sicherung.
        self._beendet = False
        # Schema-Wächter (0.1.30): passt das Schema im laufenden Betrieb nicht mehr zur
        # Integration, wird nicht geliefert (Text = Grund). Gemessen wird weiter in den
        # Puffer; passt es wieder, geht die Lieferung von selbst weiter.
        self.schema_sperre: str | None = None
        # 0.1.33: beim Start war der db-server nicht erreichbar – puffern, bis er da ist
        self.offline = False
        self.schema_stand: dict = {"status": "ok", "fehlt": [], "meldung": None, "geprueft": None}
        # 0.1.38: TLS-Stand der DB-Verbindung für die TLS-Ampel
        self.tls_stand: dict = {}

        self.stats = {
            "zeilen_gesamt": 0,
            "lieferungen": 0,
            "schreibfehler": 0,
            "verworfen_puffer": 0,
            "verworfen_ungueltig": 0,
            "verworfen_start": 0,
            "null_markiert": 0,
            "fehler_geschrieben": 0,
            "fehler_geschlossen_start": 0,
            "ausfall_nach_startsperre": 0,
            "fehler_nachgetragen": 0,
            "fehler_ausnahmen_db": None,
            "notfall_api": None,   # 0.1.54: gesperrt / freigegeben / SQL 880 fehlt / Fehler
            "fehler_verzoegert": 0,
            "fehler_kurz_verworfen": 0,
            "fehler_im_fenster": 0,
            "werte_im_fenster": 0,
            "startbestand": 0,
            "startbestand_beobachtet": 0,
            "zu_alt_abgetrennt": 0,
            "verworfen_warteschlange": 0,
            "versiegelt": 0,
            "wiederhergestellt": 0,
            "letzte_lieferung": None,
            "letzter_fehler": None,
            "gespeicherte_entitaeten": 0,
            "nach_regeln": 0,
            "entitaeten_gesamt": 0,
            "einheit_abweichend": [],
            "nicht_registrierbar": [],   # 0.1.57: Entitäten, deren Werte zurückgestellt sind
            "zurueckgestellt": 0,
            "verworfen_zurueck": 0,
            "db_zustand": {},
        }
        self.fehler_log: deque[str] = deque(maxlen=20)
        self.optionen_setzen(optionen)

    # ------------------------------------------------------------------ Setup

    def optionen_setzen(self, optionen: dict) -> None:
        """Regeln neu aufbauen. Wirkt sofort, ohne Neustart."""
        if self.opt and BETA and self.passiv and optionen.get(OPT_BETA_ACTIVE):
            # 0.1.58: Aufzeichnung eingeschaltet – ab jetzt ist dieser Eintrag für das Gemeinsame zuständig
            self._ausnahmen_offen = self._notfall_offen = True
            self._ausnahmen_naechster = self._notfall_naechster = None
            jetzt = dt_util.utcnow()
            if self._lebend_bis is not None:
                self._lebend_bis = max(jetzt, self._lebend_bis)   # davor wurde nichts aufgezeichnet
            if self._gestartet:
                # wie beim HA-Start: heutigen Stand abgleichen, offene Ausfälle aus der DB übernehmen (und
                # schließen, was wieder gültig ist), laufende Ausfälle ab jetzt nachtragen
                self._startbestand_offen = self._fehler_verpasst = True
                if self._sperre_vorbei is not None:
                    self._sperre_vorbei = jetzt
        if self.opt and optionen.get(OPT_FEHLER_AUSNAHMEN) != self.opt.get(OPT_FEHLER_AUSNAHMEN):
            self._ausnahmen_offen = True
            # nur Geändertes, nicht das eben aus der DB Übernommene (_ausnahmen_abgleichen)
            self._ausnahmen_gewollt = optionen.get(OPT_FEHLER_AUSNAHMEN) != self._ausnahmen_aus_db
            self._ausnahmen_naechster = None
        if self.opt and bool(optionen.get(OPT_NOTFALL_FREI)) != bool(self.opt.get(OPT_NOTFALL_FREI)):
            self._notfall_offen = True
            self._notfall_gewollt = True
            self._notfall_naechster = None
            self._notfall_gemeldet = False
        self.opt = optionen
        self.regeln = Regeln.aus_optionen(optionen)
        self.modus = ModusRegeln.aus_optionen(optionen)
        self.attr_regeln = AttributRegeln.aus_optionen(optionen)
        self.ungueltig = frozenset(str(s) for s in optionen.get(OPT_INVALID_STATES) or [])
        self.profile = profile_laden(optionen.get(OPT_PROFILE))
        self._immer = [z for z in optionen.get(OPT_IMMER) or [] if ziel_gueltig(z)]
        self._nie = [z for z in optionen.get(OPT_NIE) or [] if ziel_gueltig(z)]
        bekannt = {p.id for p in self.profile}
        self.profil_zaehler = {k: v for k, v in self.profil_zaehler.items() if k in bekannt}
        self._profil_aktiv = self._aktive_profile()
        # Ausnahmen der Ausfall-Liste (0.1.27): für diese Entitäten keine Fehler-Entitäten
        self._ausgenommen_cache: dict[str, bool] = {}
        # Art-Listen als Mengen: _art_fuer läuft bei jedem geschriebenen Event
        self._art_letzter_ui = frozenset(optionen.get(OPT_ART_LETZTER) or [])
        self._art_mittel_ui = frozenset(optionen.get(OPT_ART_MITTEL) or [])
        self._cache_leeren()
        if self._timer is not None:
            self._timer()
            self._timer = async_track_time_interval(
                self.hass, self._takt, timedelta(seconds=int(self.opt[OPT_INTERVAL]))
            )

    @property
    def passiv(self) -> bool:
        """0.1.58: Beta-Kanal mit ausgeschalteter Aufzeichnung („Beta aktiv“ aus).

        So ein Eintrag schreibt keine Messwerte – er teilt sich das Schema aber womöglich mit einem anderen, der
        aufzeichnet (z. B. eine Test-HA, die nur exportiert). Was für das ganze Schema gilt, gehört dann dem
        anderen: Vorher setzte jeder Start des passiven Eintrags die Sperre der Notfall-API und die Ausnahmen der
        Ausfall-Liste auf seine eigenen Werte, meldete dort Lebenszeichen (ein Ausfall des anderen sah dann nicht
        wie eine Lücke aus), führte das gemeinsame Logbuch mit seinen Entitäten weiter und konnte offene Ausfälle
        des anderen schließen. Jetzt geht von ihm nur in die DB, was der Nutzer in ihm ausdrücklich ändert oder
        startet.
        """
        return BETA and not bool(self.opt.get(OPT_BETA_ACTIVE))

    async def starten(self, offline_grund: str | None = None) -> None:
        """Register laden und an den Event-Bus hängen. Fehler gehen an den Aufrufer.

        offline_grund (0.1.33): Der db-server war beim Start nicht erreichbar. Dann ohne
        Register starten, puffern und nach 60 s auf die Platte versiegeln wie bei jedem
        Ausfall; leeren() baut die Verbindung mit wachsendem Abstand nach.
        """
        offline = offline_grund is not None
        if not offline:
            self._register = await self.db.register_laden()
            self._art_fest = await self.db.art_fest_laden()
            self._alias = await self.db.alias_laden()
        gespeichert = await self._store.async_load() or {}
        self.quarantaene = [Lieferung.aus_json(d) for d in gespeichert.get("lieferungen", [])]
        ziel_vorher = gespeichert.get("ziel")
        if self.quarantaene:
            _LOGGER.warning("%d Lieferungen in Quarantäne (Dienst %s.quarantaene_wiederholen)",
                            len(self.quarantaene), DOMAIN)
        # Beim letzten Beenden nicht ausgelieferte Daten zurückholen. Alles wird zu
        # Lieferungen mit fester ID, die gespeichert bleiben, bis jede einzeln
        # bestätigt ist: Ein Absturz vorher verliert nichts, und eine schon
        # angekommene Lieferung erkennt die DB an ihrer ID (kein Doppelschreiben).
        self.nachliefern = [Lieferung.aus_json(d) for d in gespeichert.get("nachliefern", [])]
        ws = await self.warteschlange.laden()
        if ws:
            _LOGGER.warning("%d Zeilen in der Warteschlange auf der Platte (%d Pakete), werden nachgeliefert",
                            ws, len(self.warteschlange.pakete))
        if gespeichert.get("offen"):
            self.nachliefern.append(Lieferung.aus_json(gespeichert["offen"]))
        self._zielwechsel_sperren(ziel_vorher)
        rest = [Zeile.aus_json(d) for d in gespeichert.get("puffer", [])]
        rest_id = None
        if rest:
            rest_id = _rest_id(rest, self.entry_id)
            alt_id = _rest_id_039(rest)
            if any(p.id == alt_id for p in self.warteschlange.pakete):
                rest_id = alt_id   # Paket aus 0.1.39 mit der alten ID: dieselbe ID weiterverwenden
        versiegelt_rest = 0
        if rest and offline:
            # 0.1.39: sofort als Paket mit fester ID versiegeln statt lose im Puffer. Vorher
            # blieben die Zeilen nach der Lieferung lose in der Sicherung; ein Absturz danach
            # lieferte sie beim nächsten Start unter neuer ID ein zweites Mal.
            try:
                if not any(p.id == rest_id for p in self.warteschlange.pakete):
                    await self.warteschlange.ablegen(rest, pid=rest_id)
                versiegelt_rest = len(rest)
            except Exception as err:  # noqa: BLE001 – Platte: wie bisher lose im Puffer behalten
                self._fehler(f"Gerettete Zeilen nicht versiegelt ({err}), bleiben im Puffer")
                self.puffer = rest
                # 0.1.41: als eigener Rest mit fester ID weiterführen – vorher ging er mit neuen Zeilen
                # unter neuer ID raus und kam nach einem Neustart aus der alten Sicherung ein zweites Mal
                self._rest = (rest_id, list(rest))
        elif rest:
            self.puffer = rest
            self._rest = (rest_id, list(rest))   # Lieferung und zu alter Teil bekommen feste IDs
            if not await self._lieferung_bilden():
                # Register nicht erreichbar: Start scheitern lassen, Gespeichertes bleibt
                raise ConnectionError(self.stats["letzter_fehler"] or "Register nicht erreichbar")
            if self.offen is not None:
                self.nachliefern.append(self.offen)
                self.offen = None
        n = sum(l.zeilen for l in self.nachliefern) + versiegelt_rest
        if n:
            self.stats["wiederhergestellt"] = n
            _LOGGER.warning("%d Zeilen vom letzten Beenden wiederhergestellt, werden nachgeliefert", n)
            if rest or gespeichert.get("offen"):
                # Puffer -> feste Lieferungen; offline bleibt der Puffer lose und gesichert
                try:
                    await self._sichern(mit_puffer=offline)
                except Exception as err:  # noqa: BLE001
                    # 0.1.41: nicht am Start scheitern – die alte Sicherung bleibt gültig (feste IDs,
                    # Paket schon auf der Platte); nachgeholt im nächsten Takt
                    self._fehler(f"Sicherung beim Start nicht geschrieben ({err}), wird nachgeholt")
        if offline:
            self.offline = True
            self.schema_stand = {"status": "offline", "fehlt": [], "geprueft": None,
                                 "meldung": "db-server beim Start nicht erreichbar – Werte werden gepuffert"}
            self._fehlschlag(f"db-server beim Start nicht erreichbar: {offline_grund}")
        elif not self.passiv:
            await self._art_uebernehmen()
        self._abmelden.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._ereignis))
        self._abmelden.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._entity_registry_geaendert)
        )
        self._abmelden.append(
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_geaendert)
        )
        self._abmelden.append(
            self.hass.bus.async_listen(EVENT_HOMEASSISTANT_FINAL_WRITE, self._beim_beenden)
        )
        self._abmelden.append(async_at_started(self.hass, self._ha_gestartet))
        self._timer = async_track_time_interval(
            self.hass, self._takt, timedelta(seconds=int(self.opt[OPT_INTERVAL]))
        )
        self._minute = async_track_time_change(self.hass, self._profil_minute, second=0)
        self.vorschau_aktualisieren()
        _LOGGER.info("Langzeitspeicher gestartet, %d Entitäten im Register", len(self._register))

    def abmelden(self) -> None:
        """Listener und Timer lösen (auch nach fehlgeschlagenem Start)."""
        self._abgemeldet = True
        for ab in self._abmelden:
            ab()
        self._abmelden.clear()
        if self._timer is not None:
            self._timer()
            self._timer = None
        if self._minute is not None:
            self._minute()
            self._minute = None
        if self._vorschau_spaeter is not None:
            self._vorschau_spaeter()
            self._vorschau_spaeter = None
        if self._sperre_ende is not None:
            self._sperre_ende()
            self._sperre_ende = None

    async def stoppen(self) -> None:
        self.abmelden()
        self._fehler_faellig(alle=True)
        await self._letzter_versuch()

    async def _beim_beenden(self, _event: Event) -> None:
        # HA entlädt den Eintrag beim Stopp nicht: Timer und Listener selbst lösen,
        # sonst liefert ein Takt nach der Sicherung weiter (Audit Runde 5, Befund 2)
        self.abmelden()
        try:
            # Fehler in der Wartezeit (Mindestdauer) nicht verlieren: Ob er kurz geblieben
            # wäre, weiß niemand mehr – lieber ein kurzer Ausfall zu viel als ein echter zu wenig
            self._fehler_faellig(alle=True)
            await self._letzter_versuch()
        finally:
            # 0.1.40: Index-Logbuch erst NACH dem letzten Lieferlauf abschließen (der kann noch eine
            # Neuaufnahme melden) – vorher hatte das Logbuch beim normalen HA-Stopp gar keinen Abschluss
            # und offene Einträge gingen verloren (nur beim Entladen wurden sie gesichert)
            lb = self.logbuch
            if lb is not None:
                try:
                    await lb.stoppen()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Logbuch beim Beenden nicht abgeschlossen: %s", err)

    async def _letzter_versuch(self) -> None:
        """Beim Beenden: einmal begrenzt liefern, Rest dauerhaft sichern.

        Ohne Sicherung ginge bei nicht erreichbarer DB der ganze Puffer verloren.
        """
        self._naechster_versuch = None
        self._startbestand_offen = False  # nicht beim Beenden; läuft beim nächsten Start
        self._beendet = True  # wartende oder laufende Takte liefern nicht mehr (Schleife in leeren)
        try:
            await asyncio.wait_for(self.leeren(letzter=True), timeout=LETZTER_VERSUCH_SEKUNDEN)
        except TimeoutError:
            _LOGGER.warning("Letzter Lieferversuch nach %d s abgebrochen", LETZTER_VERSUCH_SEKUNDEN)
        except Exception as err:  # noqa: BLE001 – Sichern geht vor
            _LOGGER.warning("Letzter Lieferversuch fehlgeschlagen: %s", err)
        # Immer sichern: Auch "alles ausgeliefert" muss eine ältere Sicherung ersetzen,
        # sonst käme deren Puffer beim nächsten Start ein zweites Mal
        await self._sichern(mit_puffer=True)
        if self.puffer or self._in_arbeit or self.offen is not None or self.nachliefern:
            _LOGGER.warning("%d Zeilen nicht ausgeliefert, gesichert für den nächsten Start",
                            self.puffer_laenge)

    async def _ha_gestartet(self, _hass: HomeAssistant) -> None:
        """HA ist vollständig gestartet: Startsperre setzen und Startbestand erfassen."""
        sperre = int(self.opt.get(OPT_STARTSPERRE, 0) or 0)
        self._start_bis = dt_util.utcnow() + timedelta(seconds=sperre) if sperre > 0 else None
        self._gestartet = True
        # Erst ab Ende der Startsperre werden Änderungen erfasst: ab dann reicht das Lebenszeichen
        self._lebend_bis = self._start_bis or dt_util.utcnow()
        self._startbestand_offen = True
        await self.leeren()
        # 0.1.44: am Ende der Startsperre (nach dem Startbestand, der offene Ausfälle aus der DB
        # kennt) prüfen, wer noch ungültig ist. Nicht mehr, wenn inzwischen abgemeldet wurde.
        if not self._abgemeldet and not self._beendet:
            rest = (0.0 if self._start_bis is None
                    else max(0.0, (self._start_bis - dt_util.utcnow()).total_seconds()))
            if self._sperre_ende is not None:
                self._sperre_ende()
                self._sperre_ende = None
            if rest <= 0:
                # 0.1.48: ohne Startsperre (oder schon abgelaufen) gleich prüfen statt über einen Timer mit 0 s –
                # der lief je nach HA-Version erst einen Schleifendurchlauf später
                self._startsperre_ende(dt_util.utcnow())
            else:
                self._sperre_ende = async_call_later(self.hass, rest, self._startsperre_ende)

    @callback
    def _startsperre_ende(self, _now: datetime) -> None:
        """0.1.44: Nach der Startsperre noch ungültige Entitäten als Ausfall erfassen.

        In der Startsperre werden ungültige Zustände verworfen. Bleibt ein Sensor danach
        ungültig, kommt kein neues Event: Ohne diese Prüfung fehlte der Ausfall ganz
        (Fehler-Entität, Ausfall-Markierung, ausfall_seit), und werte() zeigte tagelang den
        alten Wert als "unveraendert". Behandelt wie ein Event genau am Ende der Sperre –
        Lücken-Modus, Profile, Mindestdauer und Ausnahmen gelten wie sonst auch.
        """
        self._sperre_ende = None
        if self._beendet:
            return
        zeit = self._start_bis or dt_util.utcnow()
        n = 0
        for st in self.hass.states.async_all():
            if st.state not in self.ungueltig:
                continue
            eid = st.entity_id
            if not self.wird_geschrieben(eid):
                continue
            n += 1
            self._fehler_melden(st, fehler_code(st.state), zeit=zeit)
            f = self.fakten(eid)
            if self.verfolger.behandeln(eid, self.modus.modus(f), True) == AKTION_NULL:
                self.stats["null_markiert"] += 1
                self._zeile_anhaengen(st, f, None, None, zeit=zeit)
        self.stats["ausfall_nach_startsperre"] = n
        self._sperre_vorbei = zeit
        if n:
            _LOGGER.info("Ende der Startsperre: %d Entitäten weiterhin ungültig, als Ausfall erfasst", n)
        # 0.1.48: Kannte der db-server hier noch keine Fehler-Entitäten (offline gestartet) oder kam die
        # Verbindung schon vor dem Ende der Sperre zurück, wird jetzt bzw. nach dem Startbestand nachgeprüft
        self._fehler_nachpruefen()

    def _fehler_nachpruefen(self) -> None:
        """0.1.48: Ausfälle nachtragen, die verworfen wurden, solange der db-server keine Fehler-Entitäten kannte.

        Beim Start ohne db-server (0.1.33) ist unbekannt, ob er Fehler-Entitäten behält (SQL 013): In dieser
        Zeit schreibt lzs keine. Blieb ein Sensor danach ungültig, kam kein neues Event mehr – die
        Fehler-Entität stand weiter auf 0 bzw. ihrem alten Code, und Ausfall-Liste, Rangliste und Board
        zeigten den laufenden Ausfall nicht, bis sich der Sensor wieder änderte oder HA neu startete.
        Jetzt wird einmal nachgeprüft, sobald der db-server erreichbar, der Stand aus der DB bekannt
        (Startbestand) und die Startsperre vorbei ist. Zeitpunkt: seit wann der Sensor so steht, frühestens
        das Ende der Startsperre. Profile, Mindestdauer und Ausnahmen gelten wie bei einem Event.
        Ausfälle, die in der Zeit ohne db-server begannen UND endeten, fehlen weiterhin (wie dokumentiert).
        """
        if (not self._fehler_verpasst or self._sperre_vorbei is None or self._startbestand_offen
                or self._beendet or not self.fehler_aktiv):
            return
        self._fehler_verpasst = False
        jetzt = dt_util.utcnow()
        grenze = jetzt - timedelta(days=STARTBESTAND_MAX_ALTER_TAGE)
        n = 0
        for st in self.hass.states.async_all():
            if st.state not in self.ungueltig or not self.wird_geschrieben(st.entity_id):
                continue
            zeit = max(st.last_changed, self._sperre_vorbei)
            if zeit < grenze:
                zeit = jetzt    # wie beim Startbestand: älter als 7 Tage läge in der Quarantäne
            if self._fehler_melden(st, fehler_code(st.state), zeit=zeit):
                n += 1
        self.stats["fehler_nachgetragen"] = n
        if n:
            _LOGGER.info("Fehler-Entitäten: %d laufende Ausfälle aus der Zeit ohne db-server nachgetragen", n)

    async def _startbestand_versuchen(self) -> None:
        """Startbestand erfassen; bei DB-Fehler bleibt er offen und wird wiederholt."""
        try:
            await self.startbestand()
        except Exception as err:  # noqa: BLE001
            self._fehler(f"Startbestand nicht erfasst, wird wiederholt: {err}", laut=self._fehler_in_folge == 0)
            return
        self._startbestand_offen = False
        self._fehler_nachpruefen()   # 0.1.48: der Stand aus der DB ist jetzt bekannt

    async def startbestand(self) -> None:
        """Werte, die sich während einer HA-Pause geändert haben, nachtragen.

        Beim Start setzen Integrationen ihre Zustände oft, bevor diese Integration
        zuhört. Ein Sensor, der sich danach lange nicht ändert (Gas, Wasser),
        würde sonst erst bei der nächsten Änderung erfasst. Verglichen wird mit
        dem letzten gültigen Wert in der DB, geschrieben wird nur bei echter
        Abweichung, immer mit dem echten Zeitstempel last_updated.
        """
        letzte = await self.db.letzte_werte_laden()
        # Fehler-Entitäten: offenen Stand aus der DB übernehmen (bekannte Stände gehen vor)
        fehler_zeit: dict[str, datetime] = {}
        # 0.1.58: nicht, solange dieser Eintrag nicht aufzeichnet (passiv) – die offenen Ausfälle gehören dem, der
        # aufzeichnet. Vorher schloss sie der passive Eintrag mit 0: alle bei jeder Änderung seiner Einstellungen,
        # einzelne, sobald eine gleichnamige Entität auf seiner HA einen gültigen Wert meldete oder verschwand.
        if self.fehler_aktiv and not self.passiv:
            for name, (f_zeit, f_num, _t, _a) in letzte.items():
                if ist_fehler_entitaet(name):
                    basis = name[: -len(fehler_entitaet(""))]
                    self.fehler.laden(basis, int(f_num) if f_num is not None else FEHLER_OK)
                    fehler_zeit[basis] = f_zeit
        geschlossen = 0
        im_puffer: dict[str, datetime] = {}
        # 0.1.57: auch zurückgestellte Zeilen (Entität noch nicht registrierbar) – sonst käme ihr letzter
        # Wert nach einem Neustart ein zweites Mal dazu
        for z in (*self.puffer, *self._zurueck):
            if z.zeit > im_puffer.get(z.entity_id, z.zeit - timedelta(1)):
                im_puffer[z.entity_id] = z.zeit
        if self.offen is not None:
            nr_zu_eid = {v[0]: k for k, v in self._register.items()}
            for r in self.offen.datensaetze:
                eid = nr_zu_eid.get(r[1])
                if eid and r[0] > im_puffer.get(eid, r[0] - timedelta(1)):
                    im_puffer[eid] = r[0]
        neu = jetzt_geschrieben = 0
        jetzt = dt_util.utcnow()
        grenze = jetzt - timedelta(days=STARTBESTAND_MAX_ALTER_TAGE)
        for st in self.hass.states.async_all():
            eid = st.entity_id
            if st.state in self.ungueltig or not self.wird_geschrieben(eid):
                continue
            self.verfolger.gueltig_merken(eid)
            if self.fehler.code(eid) not in (None, FEHLER_OK):
                # In der DB offener Ausfall, der Sensor ist wieder gültig: mit 0 schließen.
                # Zeitpunkt: wann der Wert gültig wurde, sonst (Zustand älter als der
                # Fehlereintrag, z. B. wiederhergestellt) der Zeitpunkt der Beobachtung.
                # Wie beim Wert selbst: älter als 7 Tage -> jetzt (sonst landete die 0 als
                # "zu alt" in der Quarantäne und der Ausfall bliebe in der DB offen).
                f_zeit = fehler_zeit.get(eid)
                zu = st.last_updated if f_zeit is None or st.last_updated > f_zeit else jetzt
                if zu < grenze:
                    zu = jetzt
                if self._fehler_melden(st, FEHLER_OK, zeit=zu):
                    geschlossen += 1
            if eid in im_puffer and im_puffer[eid] >= st.last_updated:
                continue
            f = self.fakten(eid)
            wert_num, wert_text = wert_aufteilen(f.domain, st.state, BOOL_DOMAINS)
            alt = letzte.get(eid)
            if alt is not None:
                alt_zeit, alt_num, alt_text, ausfall_seit = alt
                if ausfall_seit is not None:
                    # Laufender Ausfall: ein gültiger Wert, der danach gemeldet wurde,
                    # beendet ihn, auch wenn es derselbe Wert wie vorher ist.
                    if st.last_updated <= ausfall_seit:
                        continue
                else:
                    if st.last_updated <= alt_zeit:
                        continue
                    if alt_num == wert_num and alt_text == wert_text:
                        continue
            if st.last_updated < grenze:
                # Wert seit über 7 Tagen unverändert, aber nicht in der DB (z. B. Integration
                # bei laufendem HA neu geladen): mit dem Zeitpunkt der Beobachtung schreiben.
                # Der Wert ist jetzt nachweislich gültig; der alte Zeitstempel läge in einem
                # Zeitraum, dessen Rohdaten nicht mehr nachgeliefert werden dürfen.
                self._zeile_anhaengen(st, f, wert_num, wert_text, zeit=jetzt)
                jetzt_geschrieben += 1
            else:
                self._zeile_anhaengen(st, f, wert_num, wert_text)
            neu += 1
        self.stats["startbestand"] = neu
        self.stats["fehler_geschlossen_start"] = geschlossen
        self.stats["startbestand_beobachtet"] = jetzt_geschrieben
        if neu:
            _LOGGER.info("Startbestand: %d geänderte Werte nachgetragen", neu)
        if jetzt_geschrieben:
            _LOGGER.warning("Startbestand: %d Werte waren älter als %d Tage und wurden mit dem "
                            "Zeitpunkt des Starts geschrieben", jetzt_geschrieben, STARTBESTAND_MAX_ALTER_TAGE)

    async def _art_uebernehmen(self, nur: set[str] | None = None) -> None:
        """In der UI festgelegte Arten an die DB geben und lokal übernehmen."""
        for art, key in ((ART_LETZTER, OPT_ART_LETZTER), (ART_MITTEL, OPT_ART_MITTEL)):
            liste = [e for e in (self.opt.get(key) or []) if nur is None or e in nur]
            if not liste:
                continue
            try:
                await self.db.art_setzen(list(dict.fromkeys(self._alias.get(e, e) for e in liste)), art)
            except Exception as err:  # noqa: BLE001 – Diagnose, kein Abbruch
                self._fehler(f"Art setzen fehlgeschlagen: {err}")
                continue
            for eid in liste:
                self._art_fest.add(eid)
                self._art_hoch.discard(eid)
                if eid in self._register:
                    nr, alt, einheit = self._register[eid]
                    self._register[eid] = (nr, art, einheit)
                    # Nur echte Wechsel ins Logbuch (beim Start steht die Art schon so in der DB)
                    if alt != art and self.logbuch is not None and not ist_fehler_entitaet(eid):
                        self.logbuch.art(eid, alt, art)

    async def optionen_anwenden(self, optionen: dict) -> None:
        art_vorher = [self.opt.get(k) for k in (OPT_ART_LETZTER, OPT_ART_MITTEL)]
        war_passiv = self.passiv
        self.optionen_setzen(optionen)
        if war_passiv and not self.passiv:
            art_vorher = None    # 0.1.58: beim Start ausgelassen, jetzt nachholen
        # Arten nur an die DB geben, wenn sie sich geändert haben (nicht bei jeder Board-Änderung)
        if [self.opt.get(k) for k in (OPT_ART_LETZTER, OPT_ART_MITTEL)] != art_vorher:
            await self._art_uebernehmen()
        self._ausfaelle_ohne_aufzeichnung_schliessen()
        self.vorschau_aktualisieren()

    def _ausfaelle_ohne_aufzeichnung_schliessen(self) -> None:
        """0.1.47: Wird eine Entität nach einer Regeländerung nicht mehr gespeichert (Ausschluss,
        „Nie senden“, dauerhaftes Sperr-Profil, Beta-Modus), endet ihr offener Ausfall jetzt.

        Wie 0.1.27 bei den Ausnahmen: einmal mit 0 schließen, danach ist die Entität vergessen.
        Vorher blieb der Ausfall offen, solange der Sensor ungültig war – bei einem toten Sensor
        (der übliche Grund für den Ausschluss) für immer, auch über Neustarts. Nur gerade durch
        ein Zeitfenster gesperrte Entitäten bleiben: Dort läuft die Aufzeichnung weiter.
        """
        if not self.fehler_aktiv:
            return
        jetzt = dt_util.utcnow()
        # auch Ausfälle in der Mindestdauer bzw. im Sperrfenster: Sie würden sonst später noch
        # geschrieben (Takt, Fensterende), ohne dass sie je jemand schließt
        for eid in {*self.fehler.offene(), *self._fehler_wartet, *self._fehler_unterdrueckt}:
            if self.wird_geschrieben(eid, zeitfenster_pruefen=False):
                continue
            e = self.profil(eid, WAS_ENTITAET)
            if e.erlaubt is False and e.profil is not None and any(
                    p.id == e.profil and p.zeitabhaengig for p in self.profile):
                continue
            offen = self.fehler.offen(eid)
            self.fehler.vergessen(eid)
            self._fehler_wartet.pop(eid, None)
            self._fehler_unterdrueckt.pop(eid, None)
            if offen:
                self._fehler_zeile(eid, FEHLER_OK, jetzt)

    # ------------------------------------------------------------ Entscheidung

    def _cache_leeren(self) -> None:
        self._fakten.clear()
        self._entscheidung.clear()
        self._eigen.clear()
        self._profil_treffer.clear()

    def aufraeumen(self, entity_id: str) -> None:
        """Alles vergessen, was an einer entfernten oder umbenannten Entität hängt.

        Register- und Attribut-IDs bleiben: die DB-Nummer gilt weiter.
        0.1.47: Ein offener Ausfall wird vorher mit 0 geschlossen. Sonst blieb die Fehler-Entität
        für immer auf ihrem Code stehen (unter dem alten Namen bzw. bis zum nächsten HA-Neustart),
        und Ausfall-Liste, Rangliste und Board zeigten einen Ausfall, der endlos weiterläuft.
        """
        if self.fehler.offen(entity_id) and self.fehler_aktiv:
            self._fehler_zeile(entity_id, FEHLER_OK, dt_util.utcnow())
        self._fakten.pop(entity_id, None)
        self._entscheidung.pop(entity_id, None)
        self._eigen.pop(entity_id, None)
        self._letzter_attr.pop(entity_id, None)
        self._einheit_gewarnt.discard(entity_id)
        self.verfolger.vergessen(entity_id)
        self.fehler.vergessen(entity_id)
        self._profil_treffer.pop(entity_id, None)
        self._fehler_wartet.pop(entity_id, None)
        self._fehler_unterdrueckt.pop(entity_id, None)
        self._werte_gesperrt.pop(entity_id, None)

    @callback
    def _entity_registry_geaendert(self, event: Event) -> None:
        data = event.data
        if data.get("action") == "remove":
            self.aufraeumen(data.get("entity_id", ""))
        elif data.get("old_entity_id"):
            self.aufraeumen(data["old_entity_id"])
        self._registry_geaendert(event)

    @callback
    def _registry_geaendert(self, _event: Event) -> None:
        self._cache_leeren()
        # Vorschau entprellt neu zählen (beim Start kommen Registry-Events in Massen)
        if self._vorschau_spaeter is not None:
            self._vorschau_spaeter()
        self._vorschau_spaeter = async_call_later(self.hass, 10, self._vorschau_verzoegert)

    @callback
    def _vorschau_verzoegert(self, _now: datetime) -> None:
        self._vorschau_spaeter = None
        self.vorschau_aktualisieren()

    def fakten(self, entity_id: str) -> Fakten:
        f = self._fakten.get(entity_id)
        if f is not None:
            return f
        ent_reg = er.async_get(self.hass)
        eintrag = ent_reg.async_get(entity_id)
        labels: frozenset[str] = frozenset()
        device_id = area_id = None
        if eintrag is not None:
            labels = frozenset(eintrag.labels)
            device_id = eintrag.device_id
            area_id = eintrag.area_id
            if device_id:
                geraet = dr.async_get(self.hass).async_get(device_id)
                if geraet is not None:
                    if area_id is None:
                        area_id = geraet.area_id
                    # Labels am Gerät gelten für alle seine Entitäten
                    labels = labels | frozenset(geraet.labels)
        f = Fakten(entity_id=entity_id, labels=labels, device_id=device_id, area_id=area_id)
        self._fakten[entity_id] = f
        return f

    def index_entitaeten(self):
        """entity_ids im Index der Messdaten-DB (Register samt Aliasen), fürs Logbuch.

        Ohne Fehler-Entitäten: Sie sind Buchführung der Integration, kein Sensor.
        """
        return _IndexSicht(self._register)

    def eigene_entitaet(self, entity_id: str) -> bool:
        e = self._eigen.get(entity_id)
        if e is None:
            eintrag = er.async_get(self.hass).async_get(entity_id)
            e = eintrag is not None and eintrag.config_entry_id == self.entry_id
            if len(self._eigen) > 20_000:
                self._eigen.clear()
            self._eigen[entity_id] = e
        return e

    def soll_speichern(self, entity_id: str) -> bool:
        """Entscheidung nach den Filterregeln (ohne Beta), eigene Entitäten nie."""
        e = self._entscheidung.get(entity_id)
        if e is None:
            e = (not self.eigene_entitaet(entity_id)) and entscheide(self.regeln, self.fakten(entity_id))
            self._entscheidung[entity_id] = e
        return e

    def erklaeren(self, entity_id: str) -> dict:
        """Warum wird eine Entität (nicht) gespeichert? Für das Board (Dienst regel_erklaeren)."""
        f = self.fakten(entity_id)
        st = self.hass.states.get(entity_id)
        if self.eigene_entitaet(entity_id):
            nach_regeln, grund = False, "eigene Entität der Integration (nie gespeichert)"
        else:
            nach_regeln, grund = entscheide_grund(self.regeln, f)
        modus, modus_grund = self.modus.modus_grund(f)
        attr, attr_grund = self.attr_regeln.grund(f)
        # Profile (0.1.29): je Bereich die greifende Regel, None = bisherige Regeln
        pw, pa, pf = (self.profil(entity_id, w) for w in (WAS_ENTITAET, WAS_ATTRIBUTE, WAS_FEHLER))
        if pw.erlaubt is not None:
            grund = f"{pw.grund}{' – sonst: ' + grund if pw.profil else ''}"
            nach_regeln = pw.erlaubt
        if pa.erlaubt is not None:
            attr, attr_grund = pa.erlaubt, pa.grund
        antwort = {
            "entity_id": entity_id,
            "vorhanden": st is not None,
            "nach_regeln": nach_regeln,
            "grund": grund,
            "wird_geschrieben": self.wird_geschrieben(entity_id, zeitfenster_pruefen=False),
            "luecken": modus,
            "luecken_grund": modus_grund,
            "attribute": attr,
            "attribute_grund": attr_grund,
            "art": self._art_fuer(entity_id, f.domain,
                                  merkmal_text(st.attributes.get("state_class")) if st else None,
                                  merkmal_text(st.attributes.get("unit_of_measurement")) if st else None,
                                  merkmal_text(st.attributes.get("device_class")) if st else None),
            "fehler_code": self.fehler.code(entity_id),
            "labels": sorted(f.labels),
            "geraet": f.device_id,
            "bereich": f.area_id,
        }
        # Fehler-Entität nur, wo sie wirklich geschrieben wird: Entität gespeichert, Option an
        # (Schema 13) und nicht ausgenommen. Sonst gibt es nichts zu zählen (None).
        aus = pf.erlaubt is None and ausgeblendet(entity_id, self.opt.get(OPT_FEHLER_AUSNAHMEN))
        zaehlt = self.fehler_aktiv and antwort["wird_geschrieben"]
        antwort["fehler_ausgeblendet"] = aus if zaehlt else None
        antwort["fehler_entitaet"] = fehler_entitaet(entity_id) if zaehlt and not aus else None
        antwort["profil_werte"] = pw.grund if pw.erlaubt is not None else None
        antwort["profil_attribute"] = pa.grund if pa.erlaubt is not None else None
        antwort["profil_fehler"] = (None if pf.erlaubt is None else
                                    ("gesperrt – " if pf.erlaubt is False else "") + pf.grund)
        antwort["profile_treffer"] = [f"{p.name} (Prio {p.prio}, {p.was}{', gerade aktiv' if self.profil_aktiv(p) else ', gerade nicht aktiv'})"
                                      for p in self.profile if p.trifft(entity_id)]
        if BETA:
            antwort["beta_modus"] = self.opt.get(OPT_BETA_MODE)
        return antwort

    def wird_geschrieben(self, entity_id: str, zeitfenster_pruefen: bool = True) -> bool:
        """Die eine Entscheidung für Schreiben UND Anzeige.

        Eigene Entitäten sind immer ausgeschlossen, egal welcher Beta-Modus gilt.
        """
        if self.eigene_entitaet(entity_id):
            return False
        p = self.profil(entity_id, WAS_ENTITAET)
        if p.erlaubt is False:
            return False   # Nie senden / Sperre: auch im Beta-Betrieb
        if not BETA:
            return True if p.erlaubt else self.soll_speichern(entity_id)
        return beta_erlaubt(
            aktiv=bool(self.opt.get(OPT_BETA_ACTIVE)),
            modus=self.opt.get(OPT_BETA_MODE),
            test_label=self.opt.get(OPT_BETA_LABEL),
            labels=self.fakten(entity_id).labels,
            minute=dt_util.now().minute if zeitfenster_pruefen else None,
            fenster_start=int(self.opt.get(OPT_BETA_WINDOW_START, 0)),
            fenster_laenge=int(self.opt.get(OPT_BETA_WINDOW_LEN, 5)),
            nach_regeln=(lambda: True) if p.erlaubt else (lambda: self.soll_speichern(entity_id)),
        )

    @callback
    def vorschau_aktualisieren(self) -> None:
        self.profil_hinweise_berechnen()
        alle = self.hass.states.async_entity_ids()
        self.stats["entitaeten_gesamt"] = len(alle)
        self.stats["nach_regeln"] = sum(1 for e in alle if self.soll_speichern(e))
        self.stats["gespeicherte_entitaeten"] = sum(
            1 for e in alle if self.wird_geschrieben(e, zeitfenster_pruefen=False)
        )
        self._melden()

    def _in_startsperre(self) -> bool:
        if not self._gestartet:
            return True
        return self._start_bis is not None and dt_util.utcnow() < self._start_bis

    # ------------------------------------------------------------------ Events

    @callback
    def _ereignis(self, event: Event[EventStateChangedData]) -> None:
        neu = event.data["new_state"]
        if neu is None:
            self.aufraeumen(event.data["entity_id"])
            return
        eid = neu.entity_id
        if not self.wird_geschrieben(eid):
            # Aufzeichnung pausiert für diese Entität: Vorzustand gilt danach als unbekannt,
            # damit nach der Pause keine verspätete Lücke markiert wird.
            self.verfolger.vergessen(eid)
            if (neu.state not in self.ungueltig and (self.fehler.offen(eid) or eid in self._fehler_wartet
                                                    or eid in self._fehler_unterdrueckt)):
                # 0.1.47: "Eine 0 geht immer durch" gilt auch hier. Vorher blieb ein Ausfall von vor
                # der Pause (Sperr-Profil, Ausschluss, „Nie senden“) offen, obwohl der Sensor längst
                # wieder da war – bei einem Ausschluss für immer. Ein Ausfall in der Mindestdauer,
                # der in der Pause endet, fällt weg, statt danach noch geschrieben zu werden.
                self._fehler_melden(neu, FEHLER_OK, pause=True)
            self._werte_im_fenster(eid)
            return

        f = self.fakten(eid)
        alt = event.data["old_state"]
        if (self.opt.get(OPT_IGNORE_ATTR_ONLY, True) and alt is not None and alt.state == neu.state
                and not self._neuer_attributsatz(neu, f)):
            # Nur Attribute geändert: ignorieren, außer bei Entitäten mit Attributauswahl
            # und wirklich neuem Satz (z. B. Thermostat-Sollwert bei gleichbleibend "heat")
            return
        if neu.state in self.ungueltig:
            if self._in_startsperre():
                # Ausfälle der Startsperre zählen nicht (jeder Neustart wäre sonst einer),
                # auch nicht als Fehler-Entität. Der Fehler-Stand bleibt unverändert.
                self.verfolger.vergessen(eid)
                self.stats["verworfen_start"] += 1
                _LOGGER.debug("Startsperre: %s = %r verworfen", eid, neu.state)
                return
            self._fehler_melden(neu, fehler_code(neu.state))
            aktion = self.verfolger.behandeln(eid, self.modus.modus(f), True)
        else:
            self._fehler_melden(neu, FEHLER_OK)
            aktion = self.verfolger.behandeln(eid, self.modus.modus(f), False)

        if aktion == AKTION_VERWERFEN:
            self.stats["verworfen_ungueltig"] += 1
            _LOGGER.debug("Ungültig verworfen: %s = %r", eid, neu.state)
            return
        if aktion == AKTION_NULL:
            self.stats["null_markiert"] += 1
            _LOGGER.debug("Ausfall markiert: %s = %r", eid, neu.state)
            self._zeile_anhaengen(neu, f, None, None)
            return
        wert_num, wert_text = wert_aufteilen(f.domain, neu.state, BOOL_DOMAINS)
        self._zeile_anhaengen(neu, f, wert_num, wert_text)

    @property
    def fehler_aktiv(self) -> bool:
        """Fehler-Entitäten schreiben: Option an UND der db-server behält sie (SQL 013)."""
        return bool(self.opt.get(OPT_FEHLER_ENTITAETEN)) and bool(getattr(self.db, "mit_fehler", False))

    def _fehler_melden(self, st: State, code: int, zeit: datetime | None = None, pause: bool = False) -> bool:
        """Fehlercode in die Fehler-Entität, nur bei einem Wechsel (siehe FehlerVerfolger).

        Profile (0.1.29) für den Bereich Fehler:
          Sperre (gerade aktiv)       -> kein neuer Ausfall; zum Fensterende nachgeholt, wenn
                                         der Sensor dann noch ungültig ist
          Sperre mit Mindestdauer     -> erst nach so vielen Sekunden am Stück, dann mit dem
                                         ursprünglichen Zeitpunkt; kürzere fallen weg
          Freigabe / Immer senden     -> normal (auch wenn die alte Ausnahme-Liste greift)
        Eine 0 (wieder gültig) geht immer durch: ein offener Ausfall wird nie festgehalten.
        """
        if not self.fehler_aktiv:
            if self.opt.get(OPT_FEHLER_ENTITAETEN):
                # 0.1.48: nur verworfen, weil der db-server (noch) keine Fehler-Entitäten kennt
                self._fehler_verpasst = True
            return False
        eid = st.entity_id
        e = self.profil(eid, WAS_FEHLER)
        if e.erlaubt is None and self._ausgenommen(eid):
            # Ausgenommen (0.1.27): nichts mehr schreiben. Ein beim Ausnehmen noch offener
            # Ausfall wird einmal mit 0 geschlossen, danach ist die Entität vergessen
            # (wird die Ausnahme entfernt, beginnt die Zählung frisch).
            vorher = self.fehler.code(eid)
            self.fehler.vergessen(eid)
            self._fehler_wartet.pop(eid, None)
            if vorher in (None, FEHLER_OK):
                return False
            return self._fehler_zeile(eid, FEHLER_OK, zeit or st.last_updated)
        if code == FEHLER_OK:
            wartend = self._fehler_wartet.pop(eid, None)
            if wartend is not None and not pause and (zeit or st.last_updated) >= wartend[2]:
                # 0.1.53: Mindestdauer erreicht, nur der Takt (Standard: alle 5 s) hatte den Ausfall noch
                # nicht geschrieben. Vorher fiel er hier als „zu kurz“ weg. Jetzt wie im Takt: mit dem
                # ursprünglichen Beginn schreiben, die 0 schließt ihn gleich danach (wie beim Import).
                c = self.fehler.uebergang(eid, wartend[0])
                if c is not None and self._fehler_zeile(eid, c, wartend[1]):
                    self.stats["fehler_verzoegert"] += 1
                    self._zaehlen(wartend[3], "fehler_lang")
            elif wartend is not None:
                # kürzer als die Mindestdauer: fällt weg, es war nie etwas geschrieben
                # (pause: endet er, während die Entität nicht geschrieben wird, fällt er immer weg)
                self.stats["fehler_kurz_verworfen"] += 1
                self._zaehlen(wartend[3], "fehler_kurz")
            self._fehler_unterdrueckt.pop(eid, None)
        elif e.erlaubt is False:
            if self.fehler.code(eid) in (None, FEHLER_OK) and eid not in self._fehler_unterdrueckt:
                self.stats["fehler_im_fenster"] += 1
                self._zaehlen(e.profil, "fehler_gesperrt")
                self._fehler_unterdrueckt[eid] = e.profil
            return False
        elif e.mindestdauer > 0 and self.fehler.code(eid) in (None, FEHLER_OK):
            w = self._fehler_wartet.get(eid)
            if w is None:
                faellig = dt_util.utcnow() + timedelta(seconds=e.mindestdauer)
                self._fehler_wartet[eid] = [code, zeit or st.last_updated, faellig, e.profil]
            else:
                w[0] = code   # unknown -> unavailable: Beginn bleibt, Code ist der letzte
            return False
        c = self.fehler.uebergang(eid, code)
        if c is None:
            return False
        return self._fehler_zeile(eid, c, zeit or st.last_updated)

    def _fehler_zeile(self, eid: str, c: int, zeit: datetime) -> bool:
        self.puffer.append(Zeile(
            zeit=zeit,
            entity_id=fehler_entitaet(eid),
            wert_num=float(c),
            wert_text=None,
            attr_hash=None,
            attr_json=None,
            art=ART_LETZTER,
            einheit=None,
            zaehler=True,   # bei vollem Puffer zuletzt verwerfen (wenige, wichtige Zeilen)
        ))
        self.stats["fehler_geschrieben"] += 1
        self._puffer_begrenzen()
        return True

    @callback
    def _fehler_faellig(self, alle: bool = False) -> None:
        """Fehler, deren Mindestdauer abgelaufen ist, mit dem ursprünglichen Zeitpunkt schreiben."""
        if not self._fehler_wartet:
            return
        jetzt = dt_util.utcnow()
        for eid, (code, beginn, faellig, pid) in list(self._fehler_wartet.items()):
            if not alle and jetzt < faellig:
                continue
            del self._fehler_wartet[eid]
            c = self.fehler.uebergang(eid, code)
            if c is not None and self._fehler_zeile(eid, c, beginn):
                self.stats["fehler_verzoegert"] += 1
                self._zaehlen(pid, "fehler_lang")

    # ------------------------------------------------------------- Profile

    def _zaehlen(self, pid: str | None, was: str) -> None:
        if pid:
            z = self.profil_zaehler.setdefault(pid, {})
            z[was] = z.get(was, 0) + 1

    def _sonnenzeit(self, ereignis: str, tag: date) -> datetime | None:
        k = (ereignis, tag)
        if k not in self._sonne:
            if len(self._sonne) > 60:
                self._sonne.clear()
            t = get_astral_event_date(self.hass, ereignis, tag)
            self._sonne[k] = dt_util.as_local(t) if t is not None else None
        return self._sonne[k]

    def profil_aktiv(self, p: Profil, jetzt: datetime | None = None) -> bool:
        if not p.zeitabhaengig:
            return True
        return fenster_aktiv(p.wann, jetzt or dt_util.now(), self._sonnenzeit)

    def _aktive_profile(self) -> frozenset[str]:
        jetzt = dt_util.now()
        return frozenset(p.id for p in self.profile if self.profil_aktiv(p, jetzt))

    def profil(self, entity_id: str, was: str, zeit: datetime | None = None) -> Entscheid:
        """Profil-Entscheidung für eine Entität und einen Bereich (Werte/Attribute/Fehler).

        Die Treffer (welche Listen/Profile passen) sind zwischengespeichert, ob ein
        Zeitfenster gerade offen ist, wird bei jedem Aufruf frisch ausgewertet.
        zeit (0.1.45, Import): Zeitfenster zu diesem Zeitpunkt statt jetzt prüfen.
        """
        if not (self.profile or self._immer or self._nie):
            return KEIN_PROFIL
        tr = self._profil_treffer.get(entity_id)
        if tr is None:
            tr = (
                [z for z in self._immer if ziel_trifft(z, entity_id)],
                [z for z in self._nie if ziel_trifft(z, entity_id)],
                [p for p in self.profile if p.trifft(entity_id)],
            )
            if len(self._profil_treffer) > 20_000:
                self._profil_treffer.clear()
            self._profil_treffer[entity_id] = tr
        immer, nie, prof = tr
        if not (immer or nie or prof):
            return KEIN_PROFIL
        jetzt: list = [dt_util.as_local(zeit)] if zeit is not None else []

        def aktiv(p: Profil) -> bool:
            if not p.zeitabhaengig:
                return True
            if not jetzt:
                jetzt.append(dt_util.now())
            return self.profil_aktiv(p, jetzt[0])

        return profil_entscheiden(entity_id, was, immer, nie, prof, aktiv)

    def _attribute_erlaubt(self, f: Fakten, zeit: datetime | None = None) -> bool:
        e = self.profil(f.entity_id, WAS_ATTRIBUTE, zeit)
        return self.attr_regeln.erlaubt(f) if e.erlaubt is None else e.erlaubt

    # ------------------------------------------------------------- Import (0.1.45)

    def import_nach_regeln(self, entity_id: str) -> bool:
        """Würde lzs diese Entität nach Regeln und Profilen (überhaupt, zu irgendeiner Zeit) speichern?

        Anders als wird_geschrieben ohne Zeitbezug: Zeitabhängige Profile entscheiden beim Import je
        Zeile (werte_erlaubt). Nie senden schließt aus, Immer senden und Freigabe-Profile schließen ein.
        """
        if self.eigene_entitaet(entity_id) or ist_fehler_entitaet(entity_id):
            return False
        if any(ziel_trifft(z, entity_id) for z in self._nie):
            return False
        if any(ziel_trifft(z, entity_id) for z in self._immer) or any(
                p.was == WAS_ENTITAET and p.art == ART_FREIGABE and p.trifft(entity_id) for p in self.profile):
            return True
        return self._nach_regeln_ohne_zeit(entity_id)

    def _nach_regeln_ohne_zeit(self, entity_id: str) -> bool:
        if not BETA:
            return self.soll_speichern(entity_id)
        return beta_erlaubt(
            aktiv=bool(self.opt.get(OPT_BETA_ACTIVE)),
            modus=self.opt.get(OPT_BETA_MODE),
            test_label=self.opt.get(OPT_BETA_LABEL),
            labels=self.fakten(entity_id).labels,
            minute=None,
            fenster_start=int(self.opt.get(OPT_BETA_WINDOW_START, 0)),
            fenster_laenge=int(self.opt.get(OPT_BETA_WINDOW_LEN, 5)),
            nach_regeln=lambda: self.soll_speichern(entity_id),
        )

    def import_werte_erlaubt(self, entity_id: str, zeit: datetime, explizit: bool, nie_beachten: bool) -> bool:
        """Wert einer Entität zum Zeitpunkt zeit importieren? (Profile zu diesem Zeitpunkt)

        explizit: vom Nutzer ausgewählt (Filter alle/Auswahl) – dann zählen die Filterregeln nicht.
        nie_beachten: Nie senden und gerade gesperrte Profile beachten (für Regel-Entitäten immer).
        """
        e = self.profil(entity_id, WAS_ENTITAET, zeit)
        if e.erlaubt is False:
            return not (nie_beachten or not explizit)
        if e.erlaubt or explizit:
            return True
        return self._nach_regeln_ohne_zeit(entity_id)

    def import_attribute_erlaubt(self, entity_id: str, zeit: datetime) -> bool:
        return self._attribute_erlaubt(self.fakten(entity_id), zeit)

    def import_attribute_moeglich(self, entity_id: str) -> bool:
        """Können zu irgendeiner Zeit Attribute gespeichert werden? (sonst liest der Import sie gar nicht)"""
        if self.attr_regeln.erlaubt(self.fakten(entity_id)):
            return True
        return any(p.was == WAS_ATTRIBUTE and p.art == ART_FREIGABE and p.trifft(entity_id) for p in self.profile)

    def import_fehler(self, entity_id: str, zeit: datetime) -> tuple[bool | None, int]:
        """(erlaubt, Mindestdauer) für Fehler-Entitäten zum Zeitpunkt zeit; ausgenommen = (False, 0)."""
        e = self.profil(entity_id, WAS_FEHLER, zeit)
        if e.erlaubt is None and self._ausgenommen(entity_id):
            return False, 0
        return e.erlaubt, e.mindestdauer

    def import_art(self, entity_id: str, attribute: dict) -> tuple[str, str | None, bool]:
        """(Art, Einheit, Zähler) einer Entität aus ihren Attributen, wie im Live-Betrieb."""
        f = self.fakten(entity_id)
        sc = merkmal_text(attribute.get("state_class"))
        einheit = merkmal_text(attribute.get("unit_of_measurement"))
        return (self._art_fuer(entity_id, f.domain, sc, einheit, merkmal_text(attribute.get("device_class"))),
                einheit, ist_zaehler(sc))

    def ausstehend(self, eids: set[str], von: datetime, bis: datetime) -> dict[str, set[datetime]]:
        """Zeitpunkte in [von, bis) noch nicht in der DB angekommener Zeilen dieser Entitäten (Puffer,
        offene Lieferung, Nachlieferungen, Quarantäne, Warteschlange) – der Import darf sie nicht doppeln."""
        aus: dict[str, set[datetime]] = {}

        def zeilen(liste) -> None:
            for z in liste:
                if z.entity_id in eids and von <= z.zeit < bis:
                    aus.setdefault(z.entity_id, set()).add(z.zeit)

        zeilen(self.puffer)
        zeilen(self._in_arbeit)   # 0.1.58: aus dem Puffer genommen, die Lieferung wird gerade gebildet
        zeilen(self._zurueck)
        for p in self.warteschlange.pakete:
            if p.aeltester is not None and p.aeltester < bis:
                zeilen(p.zeilen)
        nr_eid: dict | None = None
        for lf in (self.offen, *self.nachliefern, *self.quarantaene):
            if lf is None or not lf.datensaetze or lf.von >= bis or lf.bis < von:
                continue
            namen = lf.namen
            if not namen and nr_eid is None:
                nr_eid = {v[0]: k for k, v in self._register.items()}
            for d in lf.datensaetze:
                if not von <= d[0] < bis:
                    continue
                eid = (namen.get(d[1]) or [None])[0] if namen else nr_eid.get(d[1])
                if eid in eids:
                    aus.setdefault(eid, set()).add(d[0])
        return aus

    async def nummern(self, eintraege: dict[str, tuple[str | None, str]]) -> dict[str, int]:
        """Nummern der Entitäten (entity_id -> (Einheit, Art)); fehlende werden registriert."""
        await self._registrieren({e: (e, v[0], v[1]) for e, v in eintraege.items() if e not in self._register})
        return {e: self._register[e][0] for e in eintraege}

    async def _registrieren(self, neue_ent: dict[str, tuple[str, str | None, str]]) -> None:
        if not neue_ent:
            return
        self._register.update(await self.db.entitaeten_registrieren(list(neue_ent.values())))
        if self.logbuch is not None:
            sensoren = [e for e in neue_ent if not ist_fehler_entitaet(e)]
            if sensoren:
                self.logbuch.neu(sensoren)
        await self._art_uebernehmen(nur=set(neue_ent))

    def _werte_im_fenster(self, eid: str) -> None:
        """Werte gerade durch ein zeitabhängiges Profil gesperrt: zum Fensterende nachholen."""
        if not self.profile:
            return
        e = self.profil(eid, WAS_ENTITAET)
        if e.erlaubt is False and e.profil is not None:
            p = next((x for x in self.profile if x.id == e.profil), None)
            if p is not None and p.zeitabhaengig:
                if eid not in self._werte_gesperrt:
                    self.stats["werte_im_fenster"] += 1
                self._werte_gesperrt[eid] = e.profil
                self._zaehlen(e.profil, "werte_gesperrt")

    @callback
    def _profil_minute(self, _now: datetime) -> None:
        """Jede Minute: Fensterwechsel erkennen, Gesperrtes zum Fensterende nachholen."""
        aktiv = self._aktive_profile()
        gewechselt = aktiv != self._profil_aktiv
        self._profil_aktiv = aktiv
        jetzt = dt_util.utcnow()
        for eid in list(self._fehler_unterdrueckt):
            if self.profil(eid, WAS_FEHLER).erlaubt is False:
                continue
            del self._fehler_unterdrueckt[eid]
            st = self.hass.states.get(eid)
            if st is not None and st.state in self.ungueltig and self.wird_geschrieben(eid, zeitfenster_pruefen=False):
                # noch ungültig: Ausfall ab Fensterende (Mindestdauer gilt dann auch hier)
                self._fehler_melden(st, fehler_code(st.state), zeit=jetzt)
        for eid in list(self._werte_gesperrt):
            if self.profil(eid, WAS_ENTITAET).erlaubt is False:
                continue
            del self._werte_gesperrt[eid]
            st = self.hass.states.get(eid)
            if st is None or not self.wird_geschrieben(eid, zeitfenster_pruefen=False):
                continue
            f = self.fakten(eid)
            if st.state in self.ungueltig:
                self._fehler_melden(st, fehler_code(st.state), zeit=jetzt)
                continue
            # aktuellen Wert mit dem Zeitpunkt des Fensterendes, sonst fehlte er bis zur
            # nächsten Änderung (Zähler ändern sich nachts oft gar nicht)
            self.verfolger.gueltig_merken(eid)
            wert_num, wert_text = wert_aufteilen(f.domain, st.state, BOOL_DOMAINS)
            self._zeile_anhaengen(st, f, wert_num, wert_text, zeit=jetzt)
        if gewechselt:
            self.vorschau_aktualisieren()
        elif _now.minute % 5 == 0:
            # Treffer der Profile auch ohne Registry-Ereignis frisch halten
            # (Entitäten ohne Registry-Eintrag tauchen nur als Zustand auf)
            self.profil_hinweise_berechnen()

    def profil_hinweise_berechnen(self) -> None:
        alle = sorted(e for e in self.hass.states.async_entity_ids() if not self.eigene_entitaet(e))
        try:
            self.profil_info = profil_hinweise(self.profile, self._immer, self._nie, alle)
        except Exception as err:  # noqa: BLE001 – nur Anzeige
            self._fehler(f"Profil-Übersicht nicht berechnet: {err}")

    def profile_anzeige(self) -> list[dict]:
        """Profile mit Kurztext, Zustand, Treffern und Zählern fürs Board."""
        aus = []
        roh = {str(d.get("id")): d for d in self.opt.get(OPT_PROFILE) or [] if isinstance(d, dict)}
        gueltig = {p.id for p in self.profile}
        jetzt = dt_util.now()
        for pid, d in sorted(roh.items(), key=lambda kv: (int(kv[1].get("prio", 999)) if str(kv[1].get("prio", "")).isdigit() else 999)):
            p = next((x for x in self.profile if x.id == pid), None)
            info = self.profil_info.get("profile", {}).get(pid, {})
            aus.append({
                **{k: d.get(k) for k in ("id", "name", "prio", "art", "was", "wann", "mindestdauer", "ziele")},
                "gueltig": pid in gueltig,
                "kurz": profil_kurztext(d) if pid in gueltig else "ungültig – wird nicht angewendet",
                "aktiv": self.profil_aktiv(p, jetzt) if p is not None else False,
                "treffer": info.get("treffer", 0),
                "treffer_liste": info.get("treffer_liste", [])[:100],
                "ueberdeckt": info.get("ueberdeckt", {}),
                "ueberdeckt_anzahl": info.get("ueberdeckt_anzahl", 0),
                "feste_liste": info.get("feste_liste", []),
                "doppelt": info.get("doppelt", []),
                "leer": info.get("leer", []),
                "zaehler": dict(self.profil_zaehler.get(pid, {})),
            })
        return aus

    def ziel_pruefen(self, ziel: str, profil_id: str | None, liste: str | None) -> dict:
        alle = [e for e in self.hass.states.async_entity_ids() if not self.eigene_entitaet(e)]
        return ziel_pruefen(ziel, profil_id, self.profile, self._immer, self._nie, sorted(alle), liste)

    def _ausgenommen(self, entity_id: str) -> bool:
        a = self._ausgenommen_cache.get(entity_id)
        if a is None:
            a = ausgeblendet(entity_id, self.opt.get(OPT_FEHLER_AUSNAHMEN))
            if len(self._ausgenommen_cache) > 10_000:
                self._ausgenommen_cache.clear()
            self._ausgenommen_cache[entity_id] = a
        return a

    async def _ausnahmen_abgleichen(self) -> None:
        """Ausnahmen der Ausfall-Liste: HA ist führend, die DB-Tabelle wird gespiegelt.

        Noch nie in HA gesetzt (None): einmalig aus der DB übernehmen (z. B. die Vorgaben aus
        SQL 842), danach gilt nur noch HA. Fehlt die DB-Funktion (SQL 843), alle 10 Minuten
        neu versuchen, gemeldet wird das nur einmal.
        """
        liste = self.opt.get(OPT_FEHLER_AUSNAHMEN)
        if self.passiv and liste is not None and not self._ausnahmen_gewollt:
            self._ausnahmen_offen = False
            self.stats["fehler_ausnahmen_db"] = "nicht gesetzt (dieser Eintrag zeichnet nicht auf)"
            return
        if getattr(self.db, "mit_ausnahmen", None) is False:
            # 0.1.30: Die Schema-Prüfung weiß, dass SQL 843 fehlt – nicht alle 10 min
            # gegen eine fehlende Funktion laufen; nach dem Einspielen erkennt das der
            # nächste Prüftakt, dann wird abgeglichen.
            self.stats["fehler_ausnahmen_db"] = "SQL 843 fehlt"
            if not self._ausnahmen_gemeldet:
                self._fehler("Fehler-Ausnahmen nicht in die DB übernommen: SQL 843 ist nicht eingespielt")
                self._ausnahmen_gemeldet = True
            self._ausnahmen_naechster = dt_util.utcnow() + timedelta(seconds=FEHLER_AUSNAHMEN_WIEDERHOLEN_S)
            return
        try:
            if liste is None:
                aus_db = await self.db.fehler_ausnahmen_lesen()
                self._ausnahmen_offen = False
                self._ausnahmen_aus_db = aus_db
                self.stats["fehler_ausnahmen_db"] = f"aus DB übernommen ({len(aus_db)})"
                eintrag = self.hass.config_entries.async_get_entry(self.entry_id)
                if eintrag is not None:
                    self.hass.config_entries.async_update_entry(
                        eintrag, options={**DEFAULT_OPTIONS, **eintrag.options, OPT_FEHLER_AUSNAHMEN: aus_db})
                return
            gueltig = [m for m in liste if ausnahme_gueltig(m)]
            falsch = [m for m in liste if not ausnahme_gueltig(m)]
            if falsch:
                self._fehler(f"Fehler-Ausnahmen ungültig und nicht übernommen: {', '.join(falsch)} "
                             "(Form domain.objekt, Platzhalter nur *)")
            await self.db.fehler_ausnahmen_setzen(gueltig)
        except Exception as err:  # noqa: BLE001 – Betrieb geht vor, später erneut
            self._ausnahmen_naechster = dt_util.utcnow() + timedelta(seconds=FEHLER_AUSNAHMEN_WIEDERHOLEN_S)
            self.stats["fehler_ausnahmen_db"] = f"Fehler: {err}"
            self._fehler(f"Fehler-Ausnahmen nicht in die DB übernommen (SQL 843 eingespielt?): {err}",
                         laut=not self._ausnahmen_gemeldet)
            self._ausnahmen_gemeldet = True
            return
        self._ausnahmen_offen = self._ausnahmen_gewollt = False
        self._ausnahmen_gemeldet = False
        self.stats["fehler_ausnahmen_db"] = f"ok ({len(gueltig)})"

    async def _notfall_abgleichen(self) -> None:
        """Notfall-API (0.1.54): die Option „freigeben“ in die DB spiegeln (SQL 880), HA ist führend.

        Standard und jeder Zweifel: gesperrt. Fehlt SQL 880, ist die API ohnehin gesperrt – das ist kein
        Fehler (die API ist ein Zusatz); gemeldet wird nur, wenn sie freigegeben werden soll und es nicht
        geht. Beim Beenden von HA bleibt der Wert stehen: Die API ist gerade für die Zeit ohne HA da.
        """
        if self.passiv and not self._notfall_gewollt:
            self._notfall_offen = False
            self.stats["notfall_api"] = "nicht gesetzt (dieser Eintrag zeichnet nicht auf)"
            return
        frei = bool(self.opt.get(OPT_NOTFALL_FREI, False))
        mit = getattr(self.db, "mit_notfall", None)
        if mit is None:
            return  # Schema noch nicht geprüft – beim nächsten Takt
        if mit is False:
            self._notfall_offen = False   # kommt wieder, sobald die Schema-Prüfung SQL 880 findet
            self._notfall_mit_vorher = False
            self.stats["notfall_api"] = "SQL 880 fehlt – gesperrt"
            if frei and not self._notfall_gemeldet:
                self._fehler("Notfall-API freigegeben, aber SQL 880 ist nicht eingespielt – sie bleibt gesperrt")
                self._notfall_gemeldet = True
            return
        self._notfall_mit_vorher = True   # SQL 880 ist da – ein Fehler beim Setzen ist etwas anderes
        try:
            await self.db.notfall_setzen(frei)
        except Exception as err:  # noqa: BLE001 – Betrieb geht vor, später erneut
            self._notfall_naechster = dt_util.utcnow() + timedelta(seconds=NOTFALL_WIEDERHOLEN_S)
            self.stats["notfall_api"] = f"Fehler: {err}"
            self._fehler(f"Sperre der Notfall-API nicht gesetzt: {err}", laut=not self._notfall_gemeldet)
            self._notfall_gemeldet = True
            return
        self._notfall_offen = self._notfall_gewollt = False
        self._notfall_gemeldet = False
        self._notfall_mit_vorher = True
        self.stats["notfall_api"] = "freigegeben" if frei else "gesperrt"

    def _neuer_attributsatz(self, st: State, f: Fakten) -> bool:
        """Trägt der Zustand einen Attributsatz, der gespeichert würde und neu ist?

        Nur für gültige Werte: Eine reine Attributänderung an einem ungültigen
        Zustand bleibt ignoriert (sonst entstünden wiederholte Ausfall-Meldungen).
        """
        if st.state in self.ungueltig or not st.attributes or not self._attribute_erlaubt(f):
            return False
        try:
            _json, h = attribute_json(st.attributes)
        except (TypeError, ValueError):
            return False
        return self._letzter_attr.get(st.entity_id, (None,))[0] != h

    def _zeile_anhaengen(self, st: State, f: Fakten, wert_num: float | None, wert_text: str | None,
                         zeit: datetime | None = None) -> None:
        """zeit: abweichender Zeitstempel (nur Startbestand), sonst last_updated."""
        eid = st.entity_id
        zeit = zeit or st.last_updated
        attr_hash = attr_json = None
        if (wert_num is not None or wert_text is not None) and st.attributes \
                and self._attribute_erlaubt(f):
            try:
                attr_json, attr_hash = attribute_json(st.attributes)
            except (TypeError, ValueError) as err:
                self._fehler(f"Attribute von {eid} nicht serialisierbar: {err}")
            else:
                tag = dt_util.as_utc(zeit).date()
                if self._letzter_attr.get(eid) == (attr_hash, tag):
                    attr_hash = attr_json = None
                else:
                    self._letzter_attr[eid] = (attr_hash, tag)

        # 0.1.57: Einheit und Klassen nur als bereinigter Text (siehe merkmal_text)
        state_class = merkmal_text(st.attributes.get("state_class"))
        einheit = merkmal_text(st.attributes.get("unit_of_measurement"))
        art = self._art_fuer(eid, f.domain, state_class, einheit, merkmal_text(st.attributes.get("device_class")))
        self._einheit_pruefen(eid, einheit)
        self.puffer.append(Zeile(
            zeit=zeit,
            entity_id=eid,
            wert_num=wert_num,
            wert_text=wert_text,
            attr_hash=attr_hash,
            attr_json=attr_json,
            art=art,
            einheit=einheit,
            zaehler=ist_zaehler(state_class),
        ))
        self._puffer_begrenzen()

    def _art_fuer(self, eid: str, domain: str, state_class: str | None,
                  einheit: str | None = None, device_class: str | None = None) -> str:
        """In der UI festgelegt > in der DB registriert > automatisch.

        Ausnahme: Eine registrierte, nicht festgelegte Entität mit "mittel", die nach
        der heutigen Regel "letzter" ist (z. B. kWh-Zähler ohne state_class), wird
        hochgestuft (_art_hoch_senden). Nie automatisch zurück auf "mittel".
        """
        if eid in self._art_letzter_ui:
            return ART_LETZTER
        if eid in self._art_mittel_ui:
            return ART_MITTEL
        auto = art_ermitteln(domain, state_class, BOOL_DOMAINS, einheit, device_class, eid)
        reg = self._register.get(eid)
        if reg is None:
            return auto
        if reg[1] == ART_MITTEL and auto == ART_LETZTER and eid not in self._art_fest:
            self._art_hoch.add(eid)
        return reg[1]

    async def _art_hoch_senden(self) -> None:
        """Gesammelte Hochstufungen in einem Aufruf an die DB (wirkt auch rückwirkend
        auf die Abfragen, denn die Stufen führen Mittel und Endwert nebeneinander)."""
        if not self._art_hoch:
            return
        liste = sorted(self._art_hoch)
        try:
            await self.db.art_setzen(sorted({self._alias.get(e, e) for e in liste}), ART_LETZTER)
        except Exception as err:  # noqa: BLE001 – nächster Takt versucht es wieder
            self._fehler(f"Art hochstufen fehlgeschlagen: {err}")
            return
        self._art_hoch.difference_update(liste)
        for eid in liste:
            self._art_fest.add(eid)  # setze_art legt die Art fest
            if eid in self._register:
                nr, _alt, einheit = self._register[eid]
                self._register[eid] = (nr, ART_LETZTER, einheit)
            if self.logbuch is not None:
                self.logbuch.art(eid, ART_MITTEL, ART_LETZTER)
        _LOGGER.info("Art auf 'letzter' (Endwert) umgestellt: %d Entitäten, z. B. %s",
                     len(liste), ", ".join(liste[:5]))

    def _einheit_pruefen(self, eid: str, einheit: str | None) -> None:
        """Einheitenwechsel (z. B. W -> kW) verfälscht Mittelwerte: melden, nicht umrechnen."""
        reg = self._register.get(eid)
        if reg is None or reg[2] is None or einheit is None or einheit == reg[2]:
            return
        if eid in self._einheit_gewarnt:
            return
        self._einheit_gewarnt.add(eid)
        self.stats["einheit_abweichend"] = sorted(self._einheit_gewarnt)
        self._fehler(f"Einheit von {eid} ist jetzt {einheit!r}, im Register {reg[2]!r} – "
                     "Werte werden unverändert gespeichert, bitte prüfen")

    def _puffer_begrenzen(self) -> None:
        maximum = int(self.opt.get(OPT_BUFFER_MAX, 200_000))
        if self.offen is not None:
            maximum -= self.offen.zeilen
        if len(self.puffer) <= maximum:
            return
        self.puffer, verworfen = puffer_kuerzen(self.puffer, max(maximum, 0), lambda z: z.wichtig)
        self._attribute_retten(verworfen)
        self.stats["verworfen_puffer"] += len(verworfen)
        # Bei vollem Puffer kommt das bei jeder Meldung vor: höchstens einmal pro
        # Minute ins Log, mit der Zahl seit der letzten Meldung (nichts wird verschwiegen)
        self._puffer_verworfen_offen += len(verworfen)
        jetzt = dt_util.utcnow()
        if self._puffer_voll_gemeldet is None or (jetzt - self._puffer_voll_gemeldet).total_seconds() >= 60:
            self._fehler(f"Puffer voll, {self._puffer_verworfen_offen} Zeilen verworfen (Momentanwerte "
                         f"zuerst; seit Start {self.stats['verworfen_puffer']})")
            self._puffer_voll_gemeldet = jetzt
            self._puffer_verworfen_offen = 0

    def _attribute_retten(self, verworfen: list[Zeile]) -> None:
        """Attributsätze verworfener Zeilen dürfen nicht verloren gehen.

        Hat eine verworfene Zeile einen neuen Attributsatz getragen, wandert er
        auf die nächste noch gepufferte gültige Zeile derselben Entität. Gibt es
        keine, wird der Merker gelöscht, damit der Satz beim nächsten Event
        erneut gesendet wird.
        """
        mit_attr = [z for z in verworfen if z.attr_hash is not None]
        if not mit_attr:
            return
        betroffen = {v.entity_id for v in mit_attr}
        naechste: dict[str, list[Zeile]] = {}
        for z in self.puffer:
            if z.entity_id in betroffen and not z.ist_null:
                naechste.setdefault(z.entity_id, []).append(z)
        # Neueste zuerst: Fallen mehrere Sätze vor dieselbe Zielzeile, gilt der
        # zuletzt gültige (A -> B -> C verworfen: die Zielzeile bekommt C, nicht A).
        for v in sorted(mit_attr, key=lambda z: z.zeit, reverse=True):
            ziel = next((z for z in naechste.get(v.entity_id, []) if z.zeit >= v.zeit), None)
            if ziel is not None:
                if ziel.attr_hash is None:
                    ziel.attr_hash, ziel.attr_json = v.attr_hash, v.attr_json
            elif self._letzter_attr.get(v.entity_id, (None,))[0] == v.attr_hash:
                del self._letzter_attr[v.entity_id]

    # ----------------------------------------------------------------- Liefern

    async def _takt(self, _now: datetime) -> None:
        self._fehler_faellig()
        if self._lock.locked():
            # 0.1.44: läuft noch ein Lieferlauf (z. B. DB hängt bis zum Zeitlimit), nicht alle 5 s
            # einen weiteren dahinter einreihen – der nächste freie Takt erledigt es
            return
        await self.leeren()

    async def leeren(self, letzter: bool = False) -> None:
        """Offene Lieferung wiederholen, dann den Puffer als neue Lieferung senden.

        letzter=True nur für den letzten Versuch beim Beenden.
        """
        async with self._lock:
            jetzt = dt_util.utcnow()
            # 0.1.33: offline gestartet – Verbindung nach der Wartezeit erneut versuchen
            if (self.offline and not self._beendet
                    and (self._naechster_versuch is None or jetzt >= self._naechster_versuch)):
                await self._verbinden_nachholen()
            # Schema passt nicht (0.1.30): nichts an den db-server, auch nicht beim
            # Beenden – der Puffer wird dann gesichert und beim nächsten Start nachgeliefert
            if not self.offline and self.schema_sperre is None and (
                    self._naechster_versuch is None or jetzt >= self._naechster_versuch):
                beginn = time.monotonic()
                for runde in range(NACHSENDEN_MAX_LIEFERUNGEN):
                    # Normal: alte Lieferung + eine neue. Mit Rückstand (Nachlieferungen,
                    # Warteschlange) mehr je Takt, aber zeitlich begrenzt (0.1.31)
                    if runde >= 2 and (not (self.nachliefern or self.warteschlange.pakete)
                                       or time.monotonic() - beginn > NACHSENDEN_MAX_S):
                        break
                    if self._beendet and not letzter:
                        break  # Beenden lief an, während dieser Takt schon lieferte
                    if self.offen is None:
                        if self.nachliefern:
                            self.offen = self.nachliefern[0]
                        elif self.warteschlange.pakete:
                            if not await self._paket_bilden(self.warteschlange.pakete[0]):
                                break
                        elif not self.puffer:
                            break
                        elif not await self._lieferung_bilden():
                            break
                        if self.offen is None:
                            continue  # nur zu alte Zeilen: liegen in der Quarantäne
                        if self._beendet and not letzter:
                            # 0.1.48: Das Beenden begann, während diese Lieferung gebildet wurde. Ihre Zeilen
                            # stehen dann schon als Puffer in der Sicherung – hier nicht mehr senden, sonst
                            # kämen sie nach dem Neustart unter anderer ID ein zweites Mal.
                            break
                    if not await self._senden():
                        break
                if self._art_hoch and self._fehler_in_folge == 0 and not self.passiv:
                    await self._art_hoch_senden()
                if (self._ausnahmen_offen and self._fehler_in_folge == 0 and self.fehler_aktiv
                        and (self._ausnahmen_naechster is None or jetzt >= self._ausnahmen_naechster)):
                    await self._ausnahmen_abgleichen()
                if (self._notfall_offen and self._fehler_in_folge == 0
                        and (self._notfall_naechster is None or jetzt >= self._notfall_naechster)):
                    await self._notfall_abgleichen()
                if (self._startbestand_offen and self._gestartet and self._fehler_in_folge == 0
                        and not self.nachliefern and not self.warteschlange.pakete):
                    await self._startbestand_versuchen()
                await self._lebenszeichen_senden(jetzt, letzter)
            # DB nicht erreichbar oder Schema gesperrt: Puffer auf die Platte (0.1.31)
            if (self._fehler_in_folge > 0 or self.schema_sperre is not None) and not self._beendet:
                await self._versiegeln(jetzt)
            elif self._sicherung_offen and not self._beendet:
                # 0.1.39: eine gescheiterte Sicherung (z. B. Quarantäne) im nächsten Takt nachholen
                try:
                    await self._sichern(mit_puffer=False)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Sicherung weiter nicht möglich: %s", err)
            # Sensoren höchstens einmal pro Minute aktualisieren, damit sie
            # nicht selbst alle paar Sekunden neue Zeilen erzeugen
            if self._zuletzt_gemeldet is None or (jetzt - self._zuletzt_gemeldet).total_seconds() >= 60:
                self._melden()

    async def _lebenszeichen_senden(self, jetzt: datetime, letzter: bool = False) -> None:
        """Höchstens alle LEBENSZEICHEN_S (beim Beenden immer) ein Lebenszeichen senden.

        Nur wenn HA nachweislich erfasst (nach der Startsperre) und nichts aus der Vergangenheit
        mehr aussteht (Nachlieferungen, Warteschlange): Das Lebenszeichen sagt "bis hier ist
        alles da". Ein Fehler zählt nicht als Lieferfehler – fehlt es, zeigt werte() die Zeit
        als Lücke, und das nächste deckt sie ab, solange HA nicht neu gestartet wurde.
        """
        if (self._lebend_bis is None or self._fehler_in_folge or self.offen is not None
                or self.nachliefern or self.warteschlange.pakete or jetzt <= self._lebend_bis):
            return
        if self.passiv:
            # 0.1.58: Er zeichnet nichts auf, also ist auch nichts „lückenlos da“
            self._lebend_bis = jetzt
            return
        if (not letzter and self._lebenszeichen_zuletzt is not None
                and (jetzt - self._lebenszeichen_zuletzt).total_seconds() < LEBENSZEICHEN_S):
            return
        if not letzter and any(z.zeit <= jetzt for z in self.puffer):
            # 0.1.44: Zeilen bis "jetzt" liegen noch im Puffer (z. B. nach einem Ausfall: die Schleife
            # in leeren endet nach dem letzten Paket, der Puffer geht erst im nächsten Takt raus).
            # Sonst sagte das Lebenszeichen "bis hier ist alles da", und ein Absturz in diesen
            # Sekunden verlöre Daten ohne sichtbare Lücke. Beim Beenden wird der Puffer gesichert.
            return
        try:
            await self.db.lebenszeichen(self._lebend_bis, jetzt)
        except Exception as err:  # noqa: BLE001 – die nächste Lieferung zeigt einen echten DB-Fehler
            _LOGGER.debug("Lebenszeichen nicht geschrieben: %s", err)
            return
        self._lebend_bis = jetzt
        self._lebenszeichen_zuletzt = jetzt

    async def _lieferung_bilden(self) -> bool:
        if (len(self._attr_ids) > ATTR_CACHE_MAX
                or dt_util.utcnow() - self._attr_ids_seit > timedelta(days=ATTR_CACHE_TAGE)):
            # Obergrenze und Alter: Der db-server kennt jeden Satz an seinem Hash, ein
            # geleerter Merker kostet nur ein erneutes Nachschlagen, nie einen doppelten
            # Satz. Das Nachschlagen hält den Satz auf dem Server frisch (010).
            self._attr_ids.clear()
            self._attr_ids_seit = dt_util.utcnow()
        self._zurueck_einreihen()
        rid = None
        rz = self._rest_vorn()
        if rz is not None:
            # 0.1.41: geretteter Rest als eigene Lieferung mit seiner festen ID
            rid = self._rest[0]
            zeilen, self.puffer = self.puffer[:len(rz)], self.puffer[len(rz):]
        else:
            zeilen, self.puffer = self.puffer, []

        def rest_anpassen() -> None:
            # 0.1.57: Ist der gerettete Rest um zurückgestellte Zeilen kleiner geworden, gilt der kleinere als
            # der Rest – er bleibt so vorn im Puffer erkennbar und behält seine feste ID (kein zweites Mal
            # nach einem Absturz). Ein leerer Rest ist erledigt.
            if rid is not None and self._rest is not None and len(self._rest[1]) != len(zeilen):
                self._rest = (rid, zeilen) if zeilen else None

        zeilen = self._bekannte_zurueckstellen(zeilen)
        rest_anpassen()
        self._in_arbeit = zeilen   # 0.1.48: für eine Sicherung beim Beenden sichtbar, solange gewartet wird
        try:
            try:
                datensaetze = await self._datensaetze(zeilen)
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                # 0.1.57: liegt es an einzelnen Entitäten oder Attributsätzen, nur diese herausnehmen
                zeilen, weg = await self._aussondern(zeilen)
                self._zurueckstellen(weg)
                rest_anpassen()
                self._in_arbeit = zeilen
                datensaetze = await self._datensaetze(zeilen)
            self._zurueck_erholt()
            # Zu alte Zeilen (wie _zu_alt) getrennt halten: Sonst ginge die ganze Lieferung
            # samt aller frischen Zeilen in die Quarantäne.
            grenze = self._alter_grenze()
            alt = [d for d in datensaetze if d[0] < grenze]
        except Exception as err:  # noqa: BLE001 – DB nicht erreichbar: Zeilen zurück in den Puffer
            self._in_arbeit = []
            self.puffer = zeilen + self.puffer
            self._fehlschlag(f"Register nicht erreichbar: {err}")
            return False
        except BaseException:
            # Abbruch (z. B. Zeitlimit beim Beenden): Zeilen nicht verlieren
            self._in_arbeit = []
            self.puffer = zeilen + self.puffer
            raise
        self._in_arbeit = []       # ab hier stehen sie in self.offen bzw. in der Quarantäne
        if alt:
            alt_ids = {id(d) for d in alt}
            datensaetze = [d for d in datensaetze if id(d) not in alt_ids]
        # 0.1.39: frische Zeilen zuerst übernehmen – scheiterte vorher die Quarantäne-Sicherung,
        # waren sie weder im Puffer noch in der offenen Lieferung
        namen, attr = self._meta
        self.offen = (Lieferung(datensaetze=datensaetze, id=rid, namen=namen, attr=attr) if rid
                      else Lieferung(datensaetze=datensaetze, namen=namen, attr=attr)) if datensaetze else None
        if alt:
            lief_alt = (Lieferung(datensaetze=alt, id=uuid.uuid5(rid, "zu_alt"), namen=namen, attr=attr) if rid
                        else Lieferung(datensaetze=alt, namen=namen, attr=attr))
            try:
                await self._alt_in_quarantaene(lief_alt)
            except Exception as err:  # noqa: BLE001 – Platte: in der Quarantäne im Speicher halten
                if not any(q is lief_alt for q in self.quarantaene):
                    self.quarantaene.append(lief_alt)
                self._sicherung_offen = True
                self._fehler(f"Quarantäne nicht auf die Platte gesichert ({err}), wird nachgeholt")
        return True

    def _rest_vorn(self) -> list | None:
        """Zeilen des geretteten Rests, wenn sie noch vorn im Puffer stehen (sonst None)."""
        if self._rest is None:
            return None
        rz = self._rest[1]
        if len(self.puffer) >= len(rz) and all(a is b for a, b in zip(self.puffer, rz)):
            return rz
        return None

    def _rest_ausstehend(self) -> list | None:
        """0.1.41: Rest, der nur im Speicher existiert (Puffer oder offene Lieferung, noch nicht als
        Nachlieferung gesichert) – gehört in jede Sicherung, damit er einen Neustart übersteht."""
        if self._rest is None:
            return None
        if self._rest_vorn() is not None:
            return self._rest[1]
        if self.offen is not None and self.offen.id == self._rest[0] and not self._ist_nachlieferung(self.offen):
            return self._rest[1]
        return None

    async def _alt_in_quarantaene(self, lief_alt: Lieferung) -> None:
        if any(q.id == lief_alt.id for q in self.quarantaene):
            # Paket nach Absturz erneut gebildet: Teil liegt schon in der Quarantäne. 0.1.41: aber
            # erst dann wirklich sicher, wenn die Quarantäne auch auf der Platte steht
            if self._sicherung_offen:
                await self._sichern(mit_puffer=False)
            return
        lief_alt.letzter_fehler = (f"zu alt (Daten ab {lief_alt.von:%d.%m.%Y %H:%M} UTC), getrennt von "
                                   "den frischen Zeilen und nicht automatisch gesendet – siehe README, "
                                   "Abschnitt Quarantäne")
        self.stats["zu_alt_abgetrennt"] += lief_alt.zeilen
        await self._in_quarantaene(lief_alt)

    async def _paket_bilden(self, p: Paket) -> bool:
        """Paket aus der Warteschlange zur Lieferung machen – mit der UUID des Pakets.

        Das Paket bleibt auf der Platte, bis die Lieferung bestätigt (oder in der
        Quarantäne gesichert) ist. Ein zu alter Teil geht unter einer aus der Paket-ID
        abgeleiteten, festen ID in die Quarantäne (auch nach Absturz nur einmal).
        """
        try:
            zeilen = p.zeilen
            if self._zurueck_grund and any(z.entity_id in self._zurueck_grund for z in zeilen):
                # 0.1.57: Zeilen schon bekannter, nicht registrierbarer Entitäten ohne neuen Versuch herausnehmen.
                # Erst die Platte, dann der Speicher: Scheitert das Schreiben, bleibt das Paket ganz (nichts doppelt).
                weg = [z for z in zeilen if z.entity_id in self._zurueck_grund]
                zeilen = [z for z in zeilen if z.entity_id not in self._zurueck_grund]
                await self.warteschlange.ersetzen(p, zeilen)
                self._zurueckstellen(weg)
                if not zeilen:
                    return True   # das ganze Paket bestand aus zurückgestellten Zeilen: Datei ist weg
            try:
                datensaetze = await self._datensaetze(zeilen)
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                zeilen, weg = await self._aussondern(zeilen)
                if weg:
                    await self.warteschlange.ersetzen(p, zeilen)
                    self._zurueckstellen(weg)
                    if not zeilen:
                        return True
                datensaetze = await self._datensaetze(zeilen)
            self._zurueck_erholt()
        except Exception as err:  # noqa: BLE001 – DB weg: Paket bleibt einfach liegen
            self._fehlschlag(f"Register nicht erreichbar: {err}")
            return False
        grenze = self._alter_grenze()
        alt = [d for d in datensaetze if d[0] < grenze]
        if alt:
            datensaetze = [d for d in datensaetze if d[0] >= grenze]
            try:
                await self._alt_in_quarantaene(Lieferung(datensaetze=alt, id=uuid.uuid5(p.id, "zu_alt"),
                                                         namen=self._meta[0], attr=self._meta[1]))
            except Exception as err:  # noqa: BLE001
                # 0.1.41: Quarantäne nicht auf der Platte – Paket bleibt liegen, nächster Takt versucht es
                # erneut (vorher galt der Teil beim nächsten Takt als gesichert, die Datei wurde gelöscht)
                self._fehler(f"Quarantäne nicht gesichert ({err}), Paket bleibt auf der Platte")
                return False
        if not datensaetze:
            await self.warteschlange.entfernen(p)
            return True
        self.offen = Lieferung(datensaetze=datensaetze, id=p.id, namen=self._meta[0], attr=self._meta[1])
        self._offen_paket = p
        return True

    async def _paket_erledigt(self, lief: Lieferung) -> None:
        """Lieferung aus einem Paket ist angekommen oder sicher in der Quarantäne: Datei weg."""
        p, self._offen_paket = self._offen_paket, None
        if p is not None and p.id == lief.id:
            if self._sicherung_offen:
                # 0.1.41: Datei erst löschen, wenn alles andere (z. B. abgetrennte Quarantäne) auf der Platte steht
                try:
                    await self._sichern(mit_puffer=False)
                except Exception as err:  # noqa: BLE001 – Paket bleibt, wird erneut (doppelsicher) geliefert
                    self._fehler(f"Sicherung vor dem Löschen des Pakets fehlgeschlagen ({err}), Paket bleibt")
                    return
            await self.warteschlange.entfernen(p)

    # ------------------------------------------------------------ nicht registrierbare Entitäten (0.1.57)

    def _zurueckstellen(self, zeilen: list[Zeile]) -> None:
        """Zeilen beiseitelegen, deren Entität der db-server nicht registriert. Sie bleiben im Speicher
        (und in jeder Sicherung beim Beenden), bis das Registrieren gelingt oder sie zu alt sind."""
        if not zeilen:
            return
        self._zurueck.extend(zeilen)
        self._zurueck, weg = puffer_kuerzen(self._zurueck, ZURUECK_MAX_ZEILEN, lambda z: z.wichtig)
        if weg:
            self.stats["verworfen_zurueck"] += len(weg)
            self._fehler(f"Mehr als {ZURUECK_MAX_ZEILEN} zurückgestellte Zeilen: {len(weg)} älteste verworfen "
                         f"(Momentanwerte zuerst; seit Start {self.stats['verworfen_zurueck']})")
        self.stats["zurueckgestellt"] = len(self._zurueck)

    def _bekannte_zurueckstellen(self, zeilen: list[Zeile]) -> list[Zeile]:
        """Zeilen schon bekannter, nicht registrierbarer Entitäten gleich beiseitelegen – ohne bei jedem
        Takt erneut am db-server zu scheitern."""
        if not self._zurueck_grund:
            return zeilen
        gut = [z for z in zeilen if z.entity_id not in self._zurueck_grund]
        if len(gut) != len(zeilen):
            self._zurueckstellen([z for z in zeilen if z.entity_id in self._zurueck_grund])
        return gut

    def _zurueck_einreihen(self) -> None:
        """Alle ZURUECK_VERSUCH_S: zurückgestellte Zeilen wieder in den Puffer, das Registrieren wird neu
        versucht. Was inzwischen älter ist als die Liefergrenze, wird verworfen und gemeldet."""
        if (not self._zurueck_grund or self._beendet or self._zurueck_versuch is None
                or dt_util.utcnow() < self._zurueck_versuch):
            return
        grenze = self._alter_grenze()
        alt = [z for z in self._zurueck if z.zeit < grenze]
        if alt:
            self.stats["verworfen_zurueck"] += len(alt)
            self._fehler(f"{len(alt)} zurückgestellte Zeilen sind älter als {LIEFERUNG_MAX_ALTER_TAGE} Tage und wurden "
                         f"verworfen ({', '.join(sorted({z.entity_id for z in alt})[:5])})")
        self.puffer.extend(z for z in self._zurueck if z.zeit >= grenze)
        self._zurueck = []
        self._zurueck_probe = set(self._zurueck_grund)
        self._zurueck_grund = {}
        self._zurueck_versuch = None
        self.stats["zurueckgestellt"] = 0

    def _zurueck_erholt(self) -> None:
        """Nach gelungenem Registrieren: Was eben noch zurückgestellt war und jetzt im Register steht, melden."""
        if not self._zurueck_probe and len(self.stats["nicht_registrierbar"]) == len(self._zurueck_grund):
            return
        wieder = sorted(e for e in self._zurueck_probe if e in self._register)
        if wieder:
            for e in wieder:
                self._zurueck_gemeldet.pop(e, None)
            _LOGGER.warning("Wieder registrierbar: %s – zurückgestellte Werte werden geliefert", ", ".join(wieder[:10]))
        self._zurueck_probe = set()
        self.stats["nicht_registrierbar"] = sorted(self._zurueck_grund)

    async def _aussondern(self, zeilen: list[Zeile]) -> tuple[list[Zeile], list[Zeile]]:
        """Nach einem Datenfehler beim Registrieren: jede neue Entität und jeden neuen Attributsatz einzeln
        versuchen. Rückgabe (Zeilen, die weiterlaufen; Zeilen nicht registrierbarer Entitäten).

        Ein Attributsatz, den der db-server nicht annimmt, wird weggelassen – der Messwert selbst wird
        geliefert. Fällt dabei die Verbindung aus, geht der Fehler an den Aufrufer (alles bleibt, wie es war).
        Ließ sich einzeln alles registrieren, kommt alles zurück und der Aufrufer versucht es noch einmal.
        """
        neue_ent: dict[str, tuple[str, str | None, str]] = {}
        for z in zeilen:
            if z.entity_id not in self._register and z.entity_id not in neue_ent:
                neue_ent[z.entity_id] = (z.entity_id, z.einheit, z.art)
        schlecht: dict[str, str] = {}
        for eid, eintrag in neue_ent.items():
            try:
                await self._registrieren({eid: eintrag})
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                schlecht[eid] = " ".join(str(err).split())[:200]
        neue_attr: dict[bytes, tuple[bytes, str]] = {}
        for z in zeilen:
            if z.attr_hash is not None and z.attr_hash not in self._attr_ids and z.entity_id not in schlecht:
                neue_attr[z.attr_hash] = (z.attr_hash, z.attr_json)
        attr_schlecht: dict[bytes, str] = {}
        for h, eintrag in neue_attr.items():
            try:
                self._attr_ids.update(await self.db.attribute_registrieren([eintrag]))
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                attr_schlecht[h] = " ".join(str(err).split())[:200]
        if attr_schlecht:
            betroffen = set()
            for z in zeilen:
                if z.attr_hash in attr_schlecht:
                    z.attr_hash = z.attr_json = None
                    betroffen.add(z.entity_id)
            self._fehler(f"Attribute von {', '.join(sorted(betroffen)[:5])} nimmt der db-server nicht an "
                         f"({next(iter(attr_schlecht.values()))}) – die Werte werden ohne Attribute geliefert")
        if not schlecht:
            return zeilen, []
        for eid, grund in schlecht.items():
            if self._zurueck_gemeldet.get(eid) != grund:
                self._zurueck_gemeldet[eid] = grund
                self._fehler(f"{eid} lässt sich am db-server nicht registrieren ({grund}) – die Werte dieser Entität "
                             f"werden zurückgestellt, alle anderen laufen weiter. Neuer Versuch alle "
                             f"{ZURUECK_VERSUCH_S // 60} min")
        self._zurueck_grund.update(schlecht)
        if self._zurueck_versuch is None:
            self._zurueck_versuch = dt_util.utcnow() + timedelta(seconds=ZURUECK_VERSUCH_S)
        self.stats["nicht_registrierbar"] = sorted(self._zurueck_grund)
        return ([z for z in zeilen if z.entity_id not in schlecht], [z for z in zeilen if z.entity_id in schlecht])

    async def _datensaetze(self, zeilen: list[Zeile]) -> list[tuple]:
        """Zeilen in DB-Datensätze umsetzen (Entitäten/Attributsätze bei Bedarf registrieren)."""
        neue_ent: dict[str, tuple[str, str | None, str]] = {}
        neue_attr: dict[bytes, tuple[bytes, str]] = {}
        for z in zeilen:
            if z.entity_id not in self._register and z.entity_id not in neue_ent:
                neue_ent[z.entity_id] = (z.entity_id, z.einheit, z.art)
            if z.attr_hash is not None and z.attr_hash not in self._attr_ids:
                neue_attr[z.attr_hash] = (z.attr_hash, z.attr_json)
        await self._registrieren(neue_ent)
        if neue_attr:
            self._attr_ids.update(await self.db.attribute_registrieren(list(neue_attr.values())))
        # 0.1.41: Bedeutung der Nummern für _ziel_pruefen (gilt für die nächste gebildete Lieferung)
        namen: dict = {}
        attr: dict = {}
        for z in zeilen:
            nr, art, einheit = self._register[z.entity_id][:3]
            namen.setdefault(nr, [z.entity_id, einheit, art])
            if z.attr_hash is not None:
                attr.setdefault(self._attr_ids[z.attr_hash], [z.attr_hash.hex(), z.attr_json])
        self._meta = (namen or None, attr or None)
        return [
            (z.zeit, self._register[z.entity_id][0], z.wert_num, z.wert_text,
             self._attr_ids[z.attr_hash] if z.attr_hash is not None else None)
            for z in zeilen
        ]

    async def _versiegeln(self, jetzt: datetime) -> None:
        """Bei DB-Ausfall: Puffer als Paket auf die HA-Platte legen (0.1.31).

        Erst nach VERSIEGELN_S seit Beginn des Ausfalls (kurze Ausfälle nie auf die Platte),
        dann höchstens so oft, außer der Puffer wird groß. Eine schon gebildete Lieferung
        (mit DB-Nummern) wird als Nachlieferung gesichert und behält ihre ID.
        """
        if self._zuletzt_versiegelt is None:
            self._zuletzt_versiegelt = jetzt   # Uhr startet mit dem Ausfall
            return
        if self._versiegeln_pause_bis is not None and jetzt < self._versiegeln_pause_bis:
            return   # 0.1.34: nach Schreibfehler (Platte voll) nicht bei jedem Takt erneut
        if (len(self.puffer) < VERSIEGELN_ZEILEN
                and (jetzt - self._zuletzt_versiegelt).total_seconds() < VERSIEGELN_S):
            return
        if (self.offen is not None and self._offen_paket is None
                and not self._ist_nachlieferung(self.offen)):
            self.nachliefern.insert(0, self.offen)
            self._sicherung_offen = True   # 0.1.39: vorgemerkt ist noch nicht gesichert
        if self._sicherung_offen:
            try:
                await self._sichern(mit_puffer=False)
            except Exception as err:  # noqa: BLE001
                self._fehler(f"Offene Lieferung nicht auf die Platte gesichert: {err}")
        self._zuletzt_versiegelt = jetzt
        if not self.puffer:
            return
        zeilen, self.puffer = self.puffer, []
        try:
            await self.warteschlange.ablegen(zeilen)
        except Exception as err:  # noqa: BLE001 – Platte voll/defekt: im Speicher behalten
            self.puffer = zeilen + self.puffer
            # 0.1.34: Pause wie beim normalen Versiegeln, sonst bei großem Puffer jeder Takt
            # (alle 5 s) ein neuer Schreibversuch samt Log-Warnung
            self._versiegeln_pause_bis = jetzt + timedelta(seconds=VERSIEGELN_S)
            self._fehler(f"Warteschlange: Paket nicht auf die Platte geschrieben ({err}), Werte bleiben im Speicher")
            return
        self._versiegeln_pause_bis = None
        self.stats["versiegelt"] += len(zeilen)
        await self._warteschlange_begrenzen()

    async def _warteschlange_begrenzen(self) -> None:
        """Warteschlange auf die MB-Grenze bringen. Zählerstände und Ausfälle bleiben immer.

        1. Momentanwerte der ältesten Pakete ausdünnen (je Entität und Minute der letzte Wert).
        2. Reicht das nicht: Momentanwerte der ältesten Pakete ganz verwerfen.
        Jedes Verwerfen wird gezählt und gemeldet (Sensor "Werte in Warteschlange").
        """
        grenze = int(self.opt.get(OPT_WARTESCHLANGE_MB, 100) or 100) * 1024 * 1024
        ws = self.warteschlange
        # 0.1.56: einmal zusammenzählen und nach jedem Kürzen um den Unterschied fortschreiben. Vorher wurde
        # je Paket über alle Pakete summiert (zweimal quadratisch: 5.000 Pakete = über 1 s in der Hauptschleife).
        belegt = ws.groesse
        if belegt <= grenze:
            self._warteschlange_voll_gemeldet = False
            return
        weg_gesamt = 0
        stufen = (
            lambda zs: ausduennen(zs, lambda z: z.wichtig,
                                  lambda z: (z.entity_id, z.zeit.replace(second=0, microsecond=0))),
            lambda zs: ([z for z in zs if z.wichtig], [z for z in zs if not z.wichtig]),
        )
        for stufe in stufen:
            for p in list(ws.pakete):
                if belegt <= grenze:
                    break
                if p is self._offen_paket:
                    continue
                behalten, weg = stufe(p.zeilen)
                if not weg:
                    continue
                vorher = p.groesse
                await ws.ersetzen(p, behalten)       # scheitert das Schreiben, geht der Fehler an den Aufrufer
                belegt += (p.groesse if behalten else 0) - vorher
                weg_gesamt += len(weg)
                self._attr_merker_vergessen(weg)
            if belegt <= grenze:
                break
        if weg_gesamt:
            self.stats["verworfen_warteschlange"] += weg_gesamt
            self._fehler(f"Warteschlange über {grenze // 1048576} MB: {weg_gesamt} Momentanwerte verworfen "
                         f"(älteste zuerst; Zählerstände und Ausfälle bleiben; seit Start "
                         f"{self.stats['verworfen_warteschlange']})")
        if ws.groesse > grenze and not self._warteschlange_voll_gemeldet:
            self._warteschlange_voll_gemeldet = True
            unl = (f"; davon {ws.unlesbar_groesse // 1048576} MB in unlesbaren Dateien ({len(ws.unlesbar)}), "
                   f"die liegen bleiben" if ws.unlesbar_groesse else "")
            self._fehler(f"Warteschlange enthält nur noch Zählerstände/Ausfälle und ist trotzdem über "
                         f"{grenze // 1048576} MB – es wird nichts davon verworfen{unl}")

    def _attr_merker_vergessen(self, verworfen: list[Zeile]) -> None:
        """Ging ein Attributsatz mit verworfenen Zeilen verloren, beim nächsten Event neu senden."""
        for v in verworfen:
            if v.attr_hash is not None and self._letzter_attr.get(v.entity_id, (None,))[0] == v.attr_hash:
                del self._letzter_attr[v.entity_id]

    @staticmethod
    def _alter_grenze() -> datetime:
        return dt_util.utcnow() - timedelta(days=LIEFERUNG_MAX_ALTER_TAGE)

    def _zu_alt(self, lief: Lieferung) -> bool:
        return lief.von is not None and lief.von < self._alter_grenze()

    @staticmethod
    def _rohdatengrenze() -> datetime:
        """Ab hier sind die Rohdaten auf dem db-server sicher noch vollständig.

        lzs_aufraeumen löscht nur ganze UTC-Tage vor date_trunc('day', now() - 10 Tage).
        Diese Grenze rückt nur vor; ein Tag ab hier wurde also nie gelöscht.
        """
        return (dt_util.utcnow() - timedelta(days=ROHDATEN_MIN_TAGE)).replace(
            hour=0, minute=0, second=0, microsecond=0)

    async def _senden(self) -> bool:
        lief = self.offen
        assert lief is not None
        if self._zu_alt(lief):
            # Nicht blind senden: Die Verdichtung würde so alte Daten nicht mehr erfassen,
            # und nach 30 Tagen schützt das Lieferprotokoll nicht mehr vor Doppelschreiben.
            lief.letzter_fehler = (f"zu alt (Daten ab {lief.von:%d.%m.%Y %H:%M} UTC), nicht automatisch "
                                   "gesendet – siehe README, Abschnitt Quarantäne")
            try:
                await self._in_quarantaene(lief)
            except Exception as err:  # noqa: BLE001
                # 0.1.41: offen bleibt (Nachlieferung bleibt in der alten Sicherung), nächster Takt
                self._fehler(f"Quarantäne nicht gesichert ({err}), wird erneut versucht")
                return False
            self._aus_nachliefern(lief)
            self.offen = None
            await self._paket_erledigt(lief)
            return True
        lief.versuche += 1
        try:
            await self._ziel_pruefen(lief)
            ergebnis = await self.db.liefern(lief)
        except Exception as err:  # noqa: BLE001
            lief.letzter_fehler = f"{type(err).__name__}: {err}"
            if ist_datenfehler(err):
                lief.datenfehler += 1
                if lief.datenfehler >= DATENFEHLER_VERSUCHE:
                    # Erst ganz sichern, dann halbieren: Bricht das Halbieren ab, holt der
                    # Dienst später per Einzelabgleich nur das Fehlende nach (kein Doppel).
                    try:
                        await self._in_quarantaene(lief)
                    except Exception as err2:  # noqa: BLE001
                        # 0.1.44: Platte voll o. ä. – wie beim Zu-alt-Pfad: offen und als
                        # Nachlieferung bleibt sie, wo sie ist; nächster Takt mit Wartezeit
                        # (vorher brach jeder Takt mit einer Ausnahme ab, ohne Versiegeln)
                        self._fehlschlag(f"Quarantäne für Lieferung {lief.id} nicht gesichert ({err2}), "
                                         "wird erneut versucht")
                        return False
                    self._aus_nachliefern(lief)
                    self.offen = None
                    await self._paket_erledigt(lief)
                    await self._isolieren(lief)
                    # weitermachen: die nächste Lieferung darf nicht blockiert werden
                    return True
            self._fehlschlag(f"Lieferung {lief.id} (Versuch {lief.versuche}) fehlgeschlagen: {lief.letzter_fehler}")
            return False
        if ergebnis == "schon_erhalten":
            _LOGGER.info("Lieferung %s war bereits angekommen, wird nicht doppelt geschrieben", lief.id)
        else:
            self.stats["zeilen_gesamt"] += lief.zeilen
        self.stats["lieferungen"] += 1
        self.stats["letzte_lieferung"] = dt_util.utcnow()
        self.offen = None
        if self._rest is not None and lief.id == self._rest[0]:
            self._rest = None
        await self._paket_erledigt(lief)
        if self._aus_nachliefern(lief):
            try:
                await self._sichern(mit_puffer=False)
            except Exception as err:  # noqa: BLE001 – geliefert ist geliefert; alte Sicherung ist doppelsicher
                self._fehler(f"Sicherung nach Lieferung fehlgeschlagen ({err}), wird nachgeholt")
        self._erfolg()
        return True

    @property
    def _ziel(self) -> str | None:
        return getattr(self.db, "ziel", None)

    def _zielwechsel_sperren(self, ziel_vorher: str | None) -> None:
        """0.1.43: DB seit der letzten Sicherung gewechselt? Lieferungen ohne Namen (vor 0.1.42 gesichert)
        lassen sich dann nicht prüfen – sie kommen gesperrt in die Quarantäne statt blind gesendet zu werden.
        Vorher landete so ein alter Wert unter der Entität, die im neuen Ziel dieselbe Nummer hat."""
        ziel = self._ziel
        if not ziel_vorher or not ziel or ziel_vorher == ziel:
            return
        gesperrt = 0
        for lief in [l for l in self.nachliefern if not l.namen]:
            self.nachliefern.remove(lief)
            if not any(q.id == lief.id for q in self.quarantaene):
                self.quarantaene.append(lief)
            lief.ziel_alt = ziel_vorher
            gesperrt += lief.zeilen
        for q in self.quarantaene:
            if not q.namen and not q.ziel_alt:
                q.ziel_alt = ziel_vorher
        for q in self.quarantaene:
            if q.ziel_alt and "DB gewechselt" not in (q.letzter_fehler or ""):
                q.letzter_fehler = (f"DB gewechselt ({q.ziel_alt} → {ziel}), Lieferung ohne Entitätsnamen gesichert: "
                                    "Nummern nicht prüfbar, wird nicht gesendet")
        if gesperrt:
            self._sicherung_offen = True
            self._fehler(f"DB gewechselt ({ziel_vorher} → {ziel}): {gesperrt} Zeilen aus älteren Lieferungen ohne "
                         "Entitätsnamen gesperrt (Quarantäne) – sie würden sonst unter fremden Entitäten landen")

    async def _ziel_pruefen(self, lief: Lieferung) -> None:
        """0.1.41: Bedeuten die Nummern der Lieferung im aktuellen Ziel noch dasselbe?

        Nach einem Wechsel der DB (Reconfigure, Restore) kann dieselbe Nummer eine andere Entität sein –
        vorher landete ein offener Gaswert unter Wasser. Jetzt werden die Nummern über die mitgesicherten
        Namen (und Attribut-Hashes) im aktuellen Register nachgeschlagen, fehlende dort angelegt, und nur
        bei Abweichung umgeschrieben. Lieferungen ohne diese Angaben (vor 0.1.41 gesichert) bleiben wie sie sind.
        """
        if not lief.namen:
            if lief.ziel_alt and lief.ziel_alt != self._ziel:
                raise ValueError(f"DB gewechselt ({lief.ziel_alt} → {self._ziel}), Lieferung ohne Entitätsnamen: "
                                 "Nummern nicht prüfbar, wird nicht gesendet")
            return
        fehlt = [m for m in lief.namen.values() if m[0] not in self._register]
        if fehlt:
            self._register.update(await self.db.entitaeten_registrieren([(n, e, a) for n, e, a in fehlt]))
        ekarte = {int(nr): self._register[m[0]][0] for nr, m in lief.namen.items()}
        akarte: dict = {}
        if lief.attr:
            neu = [(bytes.fromhex(h), j) for h, j in lief.attr.values() if bytes.fromhex(h) not in self._attr_ids]
            if neu:
                self._attr_ids.update(await self.db.attribute_registrieren(neu))
            akarte = {int(a): self._attr_ids[bytes.fromhex(h)] for a, (h, _j) in lief.attr.items()}
        if all(k == v for k, v in ekarte.items()) and all(k == v for k, v in akarte.items()):
            return
        lief.datensaetze = [(d[0], ekarte.get(d[1], d[1]), d[2], d[3],
                             akarte.get(d[4], d[4]) if d[4] is not None else None) for d in lief.datensaetze]
        lief.namen = {ekarte[int(nr)]: m for nr, m in lief.namen.items()}
        if lief.attr:
            lief.attr = {akarte[int(a)]: v for a, v in lief.attr.items()}
        self.stats["zielwechsel_umgeschrieben"] = self.stats.get("zielwechsel_umgeschrieben", 0) + lief.zeilen
        _LOGGER.warning("Lieferung %s: Nummern bedeuten im aktuellen Ziel etwas anderes (DB gewechselt?) – "
                        "über die Entitätsnamen neu zugeordnet (%d Datensätze)", lief.id, lief.zeilen)

    def _aus_nachliefern(self, lief: Lieferung) -> bool:
        for i, l in enumerate(self.nachliefern):
            if l is lief:
                del self.nachliefern[i]
                return True
        return False

    def _ist_nachlieferung(self, lief: Lieferung | None) -> bool:
        return lief is not None and any(l is lief for l in self.nachliefern)

    def _fehlschlag(self, text: str) -> None:
        """Fehler zählen, Wartezeit verlängern, Log nicht fluten."""
        self.stats["schreibfehler"] += 1
        self._fehler_in_folge += 1
        warte = wartezeit(self._fehler_in_folge, basis=float(self.opt.get(OPT_INTERVAL, 5)))
        self._naechster_versuch = dt_util.utcnow() + timedelta(seconds=warte)
        n = self._fehler_in_folge
        # 1., 2., 3., dann 10., 20., ... Fehler in Folge ins Log
        laut = n <= 3 or n % 10 == 0
        self._fehler(f"{text} – nächster Versuch in {warte:.0f} s ({n}. Fehler in Folge)", laut=laut)

    def _erfolg(self) -> None:
        if self._fehler_in_folge:
            _LOGGER.warning("Lieferung wieder erfolgreich nach %d Fehlern in Folge", self._fehler_in_folge)
        self._fehler_in_folge = 0
        self._naechster_versuch = None
        self._zuletzt_versiegelt = None
        self._versiegeln_pause_bis = None

    async def _in_quarantaene(self, lief: Lieferung) -> None:
        """Nicht schreibbare Lieferung beiseitelegen statt alles zu blockieren. Nichts geht verloren."""
        if not any(q.id == lief.id for q in self.quarantaene):   # 0.1.41: bei Wiederholung nicht mehrfach
            self.quarantaene.append(lief)
        await self._quarantaene_speichern()
        self.stats["schreibfehler"] += 1
        self._fehler(
            f"Lieferung {lief.id} ({lief.zeilen} Zeilen) nach {lief.datenfehler} Datenfehlern in "
            f"Quarantäne: {lief.letzter_fehler}"
        )
        _LOGGER.error("Lieferung %s in Quarantäne. Nach Behebung: Dienst %s.quarantaene_wiederholen",
                      lief.id, DOMAIN)

    async def _halbierend_liefern(self, lief: Lieferung, budget: list[int],
                                  erst_ganz: bool = True) -> list[Lieferung]:
        """Liefern; bei Datenfehler in Hälften. Rückgabe: Teile, die weiter scheitern.

        Andere Fehler (Verbindung, Zeitlimit) gehen an den Aufrufer: Was bis dahin
        geliefert ist, steht in der DB, der Rest wird per Einzelabgleich nachgeholt.
        budget[0] = verbleibende DB-Aufrufe; ist es aufgebraucht, bleibt ein Teil ganz.
        Scheitern alle Datensätze, kommt die Lieferung unverändert zurück.
        """
        if erst_ganz:
            if budget[0] <= 0:
                return [lief]
            budget[0] -= 1
            try:
                await self.db.liefern(lief)
                return []
            except Exception as err:  # noqa: BLE001
                if not ist_datenfehler(err):
                    raise
                lief.letzter_fehler = f"{type(err).__name__}: {err}"
                if lief.zeilen <= 1:
                    return [lief]
        mitte = lief.zeilen // 2
        teile: list[Lieferung] = []
        for haelfte in (lief.datensaetze[:mitte], lief.datensaetze[mitte:]):
            teil = Lieferung(datensaetze=haelfte, datenfehler=lief.datenfehler,
                             letzter_fehler=lief.letzter_fehler).mit_meta(lief)
            teile += await self._halbierend_liefern(teil, budget)
        if sum(t.zeilen for t in teile) == lief.zeilen:
            return [lief]  # nichts ging durch: zusammenlassen
        return teile

    async def _isolieren(self, lief: Lieferung) -> None:
        """Quarantäne-Eintrag halbieren: gute Datensätze liefern, nur fehlerhafte behalten."""
        if lief.zeilen <= 1:
            return
        try:
            teile = await self._halbierend_liefern(lief, [HALBIEREN_MAX_AUFRUFE], erst_ganz=False)
        except Exception as err:  # noqa: BLE001 – Eintrag bleibt ganz, Dienst holt den Rest nach
            self._fehler(f"Halbieren von {lief.id} abgebrochen, bleibt ganz in der Quarantäne: {err}")
            return
        if teile == [lief]:
            return
        for i, q in enumerate(self.quarantaene):
            if q is lief:
                self.quarantaene[i:i + 1] = teile
                break
        await self._quarantaene_speichern()
        geliefert = lief.zeilen - sum(t.zeilen for t in teile)
        _LOGGER.warning("Quarantäne %s: %d Datensätze geliefert, %d mit Datenfehler bleiben",
                        lief.id, geliefert, lief.zeilen - geliefert)

    async def _quarantaene_speichern(self) -> None:
        await self._sichern(mit_puffer=False)

    async def _sichern(self, mit_puffer: bool) -> None:
        """Quarantäne und Nachlieferungen immer, offene Lieferung und Puffer nur beim Beenden.

        Im laufenden Betrieb wird der Puffer bewusst nicht gespeichert: nach einem
        Absturz würde ein veralteter Stand sonst doppelt geliefert.
        """
        if self._beendet:
            # Nach dem Beenden ist jede Sicherung die letzte: immer mit Puffer und
            # offener Lieferung (sonst überschreibt ein laufender Takt die Sicherung)
            mit_puffer = True
        daten: dict = {
            "lieferungen": [l.als_json() for l in self.quarantaene],
            "nachliefern": [l.als_json() for l in self.nachliefern],
        }
        if self._ziel:
            daten["ziel"] = self._ziel   # 0.1.43: erkennt beim nächsten Start einen DB-Wechsel
        rz = self._rest_ausstehend()
        if mit_puffer:
            offen = self.offen if not self._ist_nachlieferung(self.offen) else None
            if self._offen_paket is not None:
                offen = None   # liegt schon als Paket auf der Platte
            daten["offen"] = offen.als_json() if offen is not None else None
            # 0.1.48: samt der Zeilen, aus denen ein noch laufender Takt gerade eine Lieferung bildet
            # 0.1.57: und der zurückgestellten (kommen nach dem Start mit dem Puffer wieder)
            daten["puffer"] = [z.als_json() for z in (*self._in_arbeit, *self.puffer, *self._zurueck)]
            if offen is not None and self._rest is not None and offen.id == self._rest[0]:
                rz = None   # steckt als "offen" mit seiner ID in der Sicherung
        elif rz is not None:
            # 0.1.41: geretteter Rest nur im Speicher – mit in die Sicherung (feste ID, doppelsicher).
            # Vorher ersetzte z. B. die Quarantäne-Sicherung beim Start den einzigen vollständigen Stand.
            daten["puffer"] = [z.als_json() for z in rz]
        self._sicherung_offen = True   # 0.1.41: erst nach gelungenem Schreiben gilt es als gesichert
        await self._store.async_save(daten)
        self._sicherung_offen = False
        if rz is None and self._rest is not None and not mit_puffer:
            self._rest = None   # Rest ist geliefert oder als Nachlieferung/Quarantäne gesichert

    async def quarantaene_wiederholen(self, auch_alte: bool = False) -> dict:
        """Lieferungen aus der Quarantäne erneut senden.

        Schon angekommene Datensätze werden einzeln erkannt (Lieferprotokoll oder
        Abgleich jedes Datensatzes) und nicht doppelt geschrieben; fehlt nur ein Teil,
        wird nur dieser Teil geliefert. Zu alte Lieferungen nur mit auch_alte; danach müssen die
        Stufen für diesen Zeitraum auf dem db-server nachgerechnet werden.

        Daten vor der Rohdatengrenze werden auch mit auch_alte NICHT gesendet: Die
        Rohdaten dieser Tage sind schon gelöscht, und ein Nachrechnen der Stufen aus
        den dann unvollständigen Rohdaten würde Stufenwerte aller Entitäten löschen.
        Solche Lieferungen bleiben in der Quarantäne (Ergebnis "gesperrt").
        """
        ok, schon, teil, gesperrt, fehlerhaft, rest = 0, 0, 0, 0, 0, []
        if self.schema_sperre is not None:
            # 0.1.30: nicht in ein unpassendes Schema schreiben, Quarantäne bleibt unverändert
            return {"geliefert": 0, "schema_passt_nicht": self.schema_sperre,
                    "verbleibend": len(self.quarantaene)}
        async with self._lock:
            grenze = self._rohdatengrenze()
            for lief in self.quarantaene:
                # Je Datensatz nach der Rohdatengrenze trennen: Nur was davor liegt, bleibt
                # gesperrt. Eine Lieferung über mehrere Tage (z. B. nach einem DB-Ausfall oder
                # aus einer älteren Version) blockiert so nicht ihre jüngeren Datensätze.
                vor = [d for d in lief.datensaetze if d[0] < grenze]
                arbeit = lief
                if vor:
                    gesperrt_lief = lief if len(vor) == lief.zeilen else Lieferung(
                        datensaetze=vor, versuche=lief.versuche, datenfehler=lief.datenfehler).mit_meta(lief)
                    gesperrt_lief.letzter_fehler = (
                        f"vor der Rohdatengrenze (Daten ab {gesperrt_lief.von:%d.%m.%Y %H:%M} UTC, Grenze "
                        f"{grenze:%d.%m.%Y} 00:00 UTC): Rohdaten dieses Zeitraums sind auf dem db-server "
                        "schon gelöscht; Nachliefern ist gesperrt, Daten bleiben in der Quarantäne")
                    _LOGGER.warning("Quarantäne-Lieferung %s: %d Datensätze nicht gesendet: %s",
                                    lief.id, len(vor), gesperrt_lief.letzter_fehler)
                    gesperrt += 1
                    rest.append(gesperrt_lief)
                    if gesperrt_lief is lief:
                        continue
                    # Der jüngere Teil behält die ID: War die Lieferung schon angekommen,
                    # erkennt das Lieferprotokoll sie weiterhin (kein Doppelschreiben)
                    arbeit = Lieferung(datensaetze=[d for d in lief.datensaetze if d[0] >= grenze],
                                       id=lief.id, versuche=lief.versuche, datenfehler=lief.datenfehler,
                                       letzter_fehler=lief.letzter_fehler).mit_meta(lief)
                if self._zu_alt(arbeit) and not auch_alte:
                    rest.append(arbeit)
                    continue
                try:
                    await self._ziel_pruefen(arbeit)
                    fehlend = await self.db.fehlende_datensaetze(arbeit)
                    if not fehlend:
                        schon += 1
                        continue
                    kandidat = arbeit if len(fehlend) == arbeit.zeilen else Lieferung(
                        datensaetze=fehlend, datenfehler=lief.datenfehler).mit_meta(arbeit)
                    # Bei Datenfehler halbieren: Gutes geht in die DB, nur Fehlerhaftes bleibt
                    uebrig = await self._halbierend_liefern(kandidat, [HALBIEREN_MAX_AUFRUFE])
                    if uebrig:
                        rest.extend(uebrig)
                        fehlerhaft += sum(t.zeilen for t in uebrig)
                        if sum(t.zeilen for t in uebrig) == kandidat.zeilen:
                            continue  # nichts geliefert
                    if kandidat is not lief:
                        teil += 1
                    ok += 1
                except Exception as err:  # noqa: BLE001
                    # nur den nicht gesperrten Teil zurücklegen (der gesperrte liegt schon in rest)
                    arbeit.letzter_fehler = f"{type(err).__name__}: {err}"
                    rest.append(arbeit)
            self.quarantaene = rest
            await self._quarantaene_speichern()
        self._melden()
        return {"geliefert": ok, "davon_teilweise": teil, "schon_vorhanden": schon, "verbleibend": len(rest),
                "gesperrt": gesperrt, "zeilen_mit_datenfehler": fehlerhaft}

    async def schema_nachpruefen(self) -> SchemaFehler | None:
        """Schema im laufenden Betrieb erneut prüfen (Takt alle 10 min).

        Rückgabe: der Fehler, wenn das Schema nicht passt (Lieferung angehalten), sonst
        None. Ist der db-server nicht erreichbar, bleibt der bisherige Stand – das ist
        ein Ausfall, kein Schemafehler (dafür gibt es Wartezeit und Puffer).
        """
        async with self._lock:   # keine Lieferung gleichzeitig mit der Prüfung
            try:
                await self.db.schema_pruefen()
            except SchemaFehler as err:
                self.schema_sperren(err)
                return err
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Schema-Prüfung nicht möglich (db-server nicht erreichbar?): %s", err)
                return None if self.schema_sperre is None else SchemaFehler(
                    self.schema_sperre, self.schema_stand["status"], self.schema_stand["fehlt"])
            self.schema_freigeben()
            self._fehler_nachpruefen()   # 0.1.48: SQL 013 inzwischen eingespielt
            return None

    async def _verbinden_nachholen(self) -> bool:
        """Offline gestartet (0.1.33): verbinden, Schema prüfen, Register laden.

        Erst wenn alles klappt, wird geliefert. Passt das Schema nicht, bleibt die
        Lieferung gesperrt wie im Betrieb (Meldung kommt mit dem 10-Minuten-Takt).
        """
        try:
            if not getattr(self.db, "verbunden", False):
                await self.db.verbinden()
            await self.db.schema_pruefen()
        except SchemaFehler as err:
            self.schema_sperren(err)
            self._fehlschlag(f"Schema passt nicht, Lieferung bleibt angehalten: {err}")
            return False
        except Exception as err:  # noqa: BLE001 – weiter puffern
            self._fehlschlag(f"db-server weiterhin nicht erreichbar: {err}")
            return False
        try:
            register = await self.db.register_laden()
            art_fest = await self.db.art_fest_laden()
            alias = await self.db.alias_laden()
        except Exception as err:  # noqa: BLE001
            self._fehlschlag(f"Register nicht ladbar: {err}")
            return False
        self._register, self._art_fest, self._alias = register, art_fest, alias
        self.offline = False
        # 0.1.41: Verbindung steht – Fehlerfolge zurücksetzen, auch wenn nichts zu liefern ist (vorher blieben
        # Startbestand und Lebenszeichen gesperrt, bis die erste Lieferung kam)
        self._erfolg()
        self.schema_freigeben()
        if not self.passiv:
            await self._art_uebernehmen()
        _LOGGER.warning("db-server wieder erreichbar, Register geladen (%d Entitäten) – "
                        "Gepuffertes wird nachgeliefert", len(self._register))
        return True

    def schema_sperren(self, err: SchemaFehler) -> None:
        """Lieferung anhalten, weil Schema und Integration nicht zusammenpassen."""
        neu = self.schema_sperre != str(err)
        self.schema_sperre = str(err)
        self.schema_stand = {"status": err.art, "fehlt": err.fehlt, "meldung": str(err),
                             "geprueft": dt_util.utcnow()}
        if neu:
            self.stats["letzter_fehler"] = f"Schema passt nicht, Lieferung angehalten: {err}"
            self.fehler_log.append(f"{dt_util.now().isoformat(timespec='seconds')} "
                                   f"{self.stats['letzter_fehler']}")
            _LOGGER.error("Schema passt nicht zur Integration, es wird nichts mehr geschrieben "
                          "(Werte bleiben im Puffer): %s", err)
        self._melden()

    def schema_freigeben(self) -> None:
        """Schema passt (wieder): Lieferung freigeben."""
        if self.schema_sperre is not None:
            _LOGGER.warning("Schema passt wieder (Version %s), Lieferung läuft weiter", self.db.version)
        self.schema_sperre = None
        self.schema_stand = {"status": "ok", "fehlt": [], "meldung": None, "geprueft": dt_util.utcnow()}
        if self.offline:
            # Schema passt, aber Register noch nicht geladen: weiter "offline"
            self.schema_stand.update(status="offline",
                                     meldung="Register noch nicht geladen – Werte werden gepuffert")
        if getattr(self.db, "mit_ausnahmen", None) is False:
            self.schema_stand["hinweis"] = "SQL 843 fehlt: Ausfall-Ausnahmen werden nicht in die DB übernommen"
        # 0.1.54: SQL 880 neu eingespielt – die Sperre der Notfall-API jetzt setzen
        mit_notfall = getattr(self.db, "mit_notfall", None) is True
        if mit_notfall and not self._notfall_mit_vorher:
            self._notfall_offen = True
            self._notfall_naechster = None
        self._notfall_mit_vorher = mit_notfall
        self._melden()

    async def zustand_abfragen(self) -> None:
        try:
            self.stats["db_zustand"] = await self.db.zustand()
        except Exception as err:  # noqa: BLE001
            # Keine veralteten Werte stehen lassen: Sensoren zeigen dann "unbekannt"
            self.stats["db_zustand"] = {"fehler": str(err)}
            self._fehler(f"Zustand nicht abrufbar: {err}")
        # TLS-Ampel (0.1.38): darf den Betrieb nie stören – alles im Schutzblock
        try:
            if getattr(self.db, "verbunden", False) and not self.offline:
                self.tls_stand = await self.db.tls_abfragen()
            else:
                self.tls_stand = {}
        except Exception as err:  # noqa: BLE001
            self.tls_stand = {"fehler": str(err), "modus": getattr(self.db, "ssl_modus", None)}
        self._melden()

    # ----------------------------------------------------------------- Diagnose

    def _fehler(self, text: str, laut: bool = True) -> None:
        self.stats["letzter_fehler"] = text
        self.fehler_log.append(f"{dt_util.now().isoformat(timespec='seconds')} {text}")
        if laut:
            _LOGGER.warning("%s", text)
        else:
            _LOGGER.debug("%s", text)

    @callback
    def _melden(self) -> None:
        self._zuletzt_gemeldet = dt_util.utcnow()
        async_dispatcher_send(self.hass, SIGNAL_STATS.format(self.entry_id))

    @property
    def puffer_laenge(self) -> int:
        offen = (self.offen.zeilen if self.offen is not None and not self._ist_nachlieferung(self.offen)
                 and self._offen_paket is None else 0)
        return (len(self.puffer) + len(self._in_arbeit) + len(self._zurueck) + offen
                + sum(l.zeilen for l in self.nachliefern) + self.warteschlange.zeilen)

    @property
    def quarantaene_zeilen(self) -> int:
        return sum(l.zeilen for l in self.quarantaene)

    def cache_groessen(self) -> dict:
        return {
            "register": len(self._register),
            "attributsaetze": len(self._attr_ids),
            "letzter_attributsatz": len(self._letzter_attr),
            "fakten": len(self._fakten),
            "entscheidungen": len(self._entscheidung),
            "ausfall_verfolgung": len(self.verfolger),
            "fehler_verfolgung": len(self.fehler),
        }
