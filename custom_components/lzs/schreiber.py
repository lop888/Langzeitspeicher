"""Schreiber: Events filtern, puffern und gebündelt an den db-server liefern.

Hier stehen der ganze Zustand (__init__), die Optionen, Start und Ende. Seit 0.1.60 ist der Rest nach Themen auf
eigene Dateien verteilt (vorher rund 2.700 Zeilen in dieser einen), am Ablauf hat sich dabei nichts geändert:

  schreiber_ereignisse.py   Zustandsänderung -> Zeile im Puffer
  schreiber_regeln.py       Wird die Entität gespeichert? (auch für Board und Import)
  schreiber_profile.py      Profile: Sperren und Freigaben mit Zeitfenster
  schreiber_ausfaelle.py    Fehler-Entitäten, Mindestdauer, Ausnahmen
  schreiber_lieferung.py    Puffer -> Lieferung -> db-server, Wartezeiten, Lebenszeichen
  schreiber_register.py     Nummern der Entitäten und Attributsätze, Art, DB-Wechsel
  schreiber_sicherung.py    Warteschlange auf der HA-Platte, Sicherung beim Beenden
  schreiber_quarantaene.py  nicht schreibbare und zu alte Lieferungen
  schreiber_start.py        nach dem HA-Start: Startsperre, Startbestand
  schreiber_verbindung.py   Verbindung nachholen, Schema-Wächter, Notfall-API
  schreiber_zeile.py        Zeile (eine gepufferte Messung)

Die Teile sind Basisklassen von Schreiber und haben keinen eigenen Zustand. Neue Felder gehören in __init__.
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import date, datetime, timedelta
import logging
import uuid

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_change, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .ablage import Ablage
from .const import (
    BETA,
    DOMAIN,
    LETZTER_VERSUCH_SEKUNDEN,
    OPT_ART_LETZTER,
    OPT_ART_MITTEL,
    OPT_BETA_ACTIVE,
    OPT_FEHLER_AUSNAHMEN,
    OPT_IMMER,
    OPT_INTERVAL,
    OPT_INVALID_STATES,
    OPT_NIE,
    OPT_NOTFALL_FREI,
    OPT_PROFILE,
    SIGNAL_STATS,
)
from .db import Datenbank, Lieferung, hoechstens
from .logik import (
    AttributRegeln,
    AusfallVerfolger,
    Fakten,
    FehlerVerfolger,
    ModusRegeln,
    Profil,
    Regeln,
    profile_laden,
    ziel_gueltig,
)
from .schreiber_ausfaelle import AusfallTeil
from .schreiber_ereignisse import EreignisTeil
from .schreiber_lieferung import LieferTeil
from .schreiber_profile import ProfilTeil
from .schreiber_quarantaene import QuarantaeneTeil
from .schreiber_regeln import RegelTeil
from .schreiber_register import RegisterTeil
from .schreiber_sicherung import SicherungsTeil
from .schreiber_start import StartTeil
from .schreiber_verbindung import VerbindungsTeil
from .schreiber_zeile import Zeile, _rest_id, _rest_id_039
from .warteschlange import Paket, Warteschlange

_LOGGER = logging.getLogger(__name__)


class Schreiber(
    EreignisTeil,
    RegelTeil,
    ProfilTeil,
    AusfallTeil,
    LieferTeil,
    RegisterTeil,
    SicherungsTeil,
    QuarantaeneTeil,
    StartTeil,
    VerbindungsTeil,
):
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
        self._uhr_gemeldet = False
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
        self._karenz: dict[str, float] = {}           # 0.1.64: siehe _nach_aenderung
        self._vor_registry: tuple[set[str], set[str]] = (set(), set())
        self._vorschau_frist = 0.0
        self._verschwunden_ab: float | None = None    # 0.1.64: siehe _verschwundene_schliessen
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
        self._letzter_attr: dict[str, tuple[bytes, date, datetime]] = {}   # Satz, Tag, Zeit der Zeile, die ihn trägt
        self._einheit_gewarnt: set[str] = set()
        self._puffer_voll_gemeldet: datetime | None = None
        self._puffer_verworfen_offen = 0
        # 0.1.61: Puffer oder Warteschlange voll, Momentanwerte verworfen. Was davon übrig bleibt (_verwerfen):
        # aus welchen Zeiten sie sind (das Lebenszeichen lässt sie aus) und je Entität die letzte Zeile (geht
        # nach dem Rückstand noch mit, damit der Stand nach der Lücke stimmt).
        self._verworfen_zeiten: list[tuple[datetime, datetime]] = []
        self._verworfen_stand: dict[str, Zeile] = {}
        # 0.1.63: letzter Takt (steht HA still, oder wurde die Uhr verstellt? siehe _uhr_pruefen) und Zeiten, in denen
        # HA stillstand – auch die lässt das Lebenszeichen aus
        self._takt_zuletzt: datetime | None = None
        self._stillstand: list[tuple[datetime, datetime]] = []
        # 0.1.63: Zeiten vor diesem Start, in denen HA während eines Ausfalls des db-servers lief (_fruehere_zeiten)
        self._lebend_frueher: list[tuple[datetime, datetime]] = []
        # 0.1.65: die Zeiten, die laut Sicherung auf der Platte lückenlos sind (siehe _warteschlange_begrenzen)
        self._lebend_gesichert: list[tuple[datetime, datetime]] = []
        self._ungueltige_profile: list[str] = []     # 0.1.66: schon gemeldet
        self._lose_in_datei = False       # 0.1.65: Die Sicherung enthält Zeilen ohne feste ID (siehe _mit_id_sichern)
        self._pakete_in_datei = False     # 0.1.66: Die Sicherung enthält Pakete, die noch keine Datei hatten (siehe _sichern)
        # 0.1.63: Zustände beim Start, solange der Startbestand noch aussteht (siehe _startwerte_nachtragen)
        self._start_staende: dict[str, State] = {}

        self.puffer: list[Zeile] = []
        self.offen: Lieferung | None = None
        # Vom letzten Beenden wiederhergestellt: bleiben gespeichert, bis jede
        # einzelne Lieferung bestätigt ist (Absturz vorher -> beim Start erneut)
        self.nachliefern: list[Lieferung] = []
        self.quarantaene: list[Lieferung] = []
        self._store = Ablage(hass, 1, f"{DOMAIN}_{entry_id}_quarantaene")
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
        # 0.1.63: Pakete, deren zu alter oder unbrauchbarer Teil sonst nur im Speicher steht, solange die Sicherung nicht gelingt.
        # Nur ihre Dateien bleiben so lange liegen; alle anderen gelieferten machen auf der vollen Platte gleich wieder Platz.
        self._nur_in_datei: set[uuid.UUID] = set()
        self._warteschlange_voll_gemeldet = False
        self._warteschlange_verworfen_gemeldet: datetime | None = None
        self._warteschlange_verworfen_offen = 0
        self._aufgeraeumt: datetime | None = None   # 0.1.61: nicht löschbare Paketdateien, letzter Versuch
        # 0.1.61: Art (Endwert/Mittel) nicht an die DB gegeben, z. B. während eines Ausfalls geändert
        self._art_offen = False
        self._art_naechster: datetime | None = None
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
        self._verpasst_ab: dict[str, datetime] = {}      # 0.1.64: siehe _fehler_melden
        self._abgemeldet = False
        self._gestartet = False
        self._startbestand_offen = False
        # Lebenszeichen (0.1.35): ab wann HA nachweislich alle Änderungen erfasst
        # (Ende der Startsperre) und wann zuletzt eins bestätigt wurde
        self._lebend_bis: datetime | None = None
        self._geliefert_bis: datetime | None = None      # 0.1.65: jüngster Wert der letzten Lieferung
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
                self._startbestand_ansetzen()
                self._fehler_verpasst = True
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
        self._ungueltige_profile_melden()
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

    async def optionen_anwenden(self, optionen: dict) -> None:
        art_vorher = [self.opt.get(k) for k in (OPT_ART_LETZTER, OPT_ART_MITTEL)]
        war_passiv = self.passiv
        vorher = ([], []) if war_passiv else self._nicht_erfasst()    # eben eingeschaltet: siehe optionen_setzen
        self.optionen_setzen(optionen)
        self._nach_aenderung(*vorher)        # gleich, ohne await davor: Dazwischen könnte der Minutentakt laufen
        if war_passiv and not self.passiv:
            art_vorher = None    # 0.1.58: beim Start ausgelassen, jetzt nachholen
            jetzt = dt_util.utcnow()     # laufende Ausfälle zählen ab jetzt, auch wenn der db-server erst später da ist
            self._verpasst_ab = {st.entity_id: jetzt for st in self.hass.states.async_all()
                                 if st.state in self.ungueltig and self._ausfall_erlaubt(st.entity_id)}
        # Arten nur an die DB geben, wenn sie sich geändert haben (nicht bei jeder Board-Änderung)
        if [self.opt.get(k) for k in (OPT_ART_LETZTER, OPT_ART_MITTEL)] != art_vorher:
            await self._art_uebernehmen()
        self.vorschau_aktualisieren()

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
        gespeichert = await self._gespeichertes_lesen()
        self.quarantaene = gespeichert["lieferungen"]
        ziel_vorher = gespeichert["ziel"]
        if self.quarantaene:
            _LOGGER.warning("%d Lieferungen in Quarantäne (Dienst %s.quarantaene_wiederholen)",
                            len(self.quarantaene), DOMAIN)
        # Beim letzten Beenden nicht ausgelieferte Daten zurückholen. Alles wird zu
        # Lieferungen mit fester ID, die gespeichert bleiben, bis jede einzeln
        # bestätigt ist: Ein Absturz vorher verliert nichts, und eine schon
        # angekommene Lieferung erkennt die DB an ihrer ID (kein Doppelschreiben).
        self.nachliefern = gespeichert["nachliefern"]
        ws = await self.warteschlange.laden()
        pakete = gespeichert.get("pakete") or []        # 0.1.66
        ws += sum(self.warteschlange.uebernehmen(p) for p in pakete)
        self._pakete_in_datei = bool(pakete)
        if ws:
            _LOGGER.warning("%d Zeilen in der Warteschlange auf der Platte (%d Pakete), werden nachgeliefert",
                            ws, len(self.warteschlange.pakete))
        if gespeichert["offen"]:
            self.nachliefern += gespeichert["offen"]
        self._zielwechsel_sperren(ziel_vorher)
        self._lebend_gesichert = gespeichert["lebend"]
        self._lebend_frueher = self._fruehere_zeiten(gespeichert["lebend"], ziel_vorher)
        if not offline:
            await self._abgebrochenes_ende()
        rest = gespeichert["puffer"]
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
            if rest or gespeichert["offen"]:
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
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._device_registry_geaendert)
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
        self._fehler_faellig()
        await self._letzter_versuch()

    async def _beim_beenden(self, _event: Event) -> None:
        # HA entlädt den Eintrag beim Stopp nicht: Timer und Listener selbst lösen,
        # sonst liefert ein Takt nach der Sicherung weiter (Audit Runde 5, Befund 2)
        self.abmelden()
        try:
            # 0.1.64: Was die Mindestdauer noch nicht erreicht hat, wird nicht mehr geschrieben (vorher schon: Damit stand
            # nach einem Neustart genau das in der Liste, was das Profil heraushalten soll). Verloren geht dabei kein
            # echter Ausfall: Besteht er nach dem Start noch, erfasst ihn die Prüfung am Ende der Startsperre.
            self._fehler_faellig()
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
            # 0.1.63: aufgeben, ohne zu warten, bis sich der Versuch abbrechen lässt – sonst blieb bei einem db-server, der nur
            # noch schweigt, vor dem Ende von HA keine Zeit zum Sichern. Was unterwegs ist, steht in _in_arbeit bzw. offen.
            await hoechstens(self.hass.async_create_background_task(
                self.leeren(letzter=True), f"{DOMAIN}_letzter_versuch"), LETZTER_VERSUCH_SEKUNDEN)
        except TimeoutError:
            _LOGGER.warning("Letzter Lieferversuch nach %d s abgebrochen", LETZTER_VERSUCH_SEKUNDEN)
        except Exception as err:  # noqa: BLE001 – Sichern geht vor
            _LOGGER.warning("Letzter Lieferversuch fehlgeschlagen: %s", err)
        if self.warteschlange.ungesichert:
            # 0.1.66: z. B. brach HA beim Beenden einen Takt ab, der gerade ein Paket schrieb: Gibt es dessen Datei? Was dann noch offen ist,
            # steht mit seiner ID in der Sicherung – für die muss Zeit bleiben, auch wenn die Platte klemmt
            try:
                await hoechstens(self.hass.async_create_background_task(
                    self._platte_nachholen(), f"{DOMAIN}_platte_nachholen"), LETZTER_VERSUCH_SEKUNDEN)
            except TimeoutError:
                _LOGGER.warning("Warteschlange: Platte antwortet seit %d s nicht", LETZTER_VERSUCH_SEKUNDEN)
        # Immer sichern: Auch "alles ausgeliefert" muss eine ältere Sicherung ersetzen,
        # sonst käme deren Puffer beim nächsten Start ein zweites Mal
        try:
            await self._sichern(mit_puffer=True)
        except Exception as err:  # noqa: BLE001
            # 0.1.61: Platte voll o. ä. Vorher galt das Entladen damit als gescheitert: Die Verbindung zur Datenbank blieb
            # offen, und HA lud den Eintrag bis zu seinem Neustart nicht wieder – so lange wurde nichts aufgezeichnet.
            n = self.puffer_laenge + sum(q.zeilen for q in self.quarantaene)
            if n:
                _LOGGER.error("Beim Beenden nicht gesichert (%s): bis zu %d noch nicht gelieferte Zeilen gehen verloren", err, n)
            else:
                _LOGGER.warning("Beim Beenden nicht gesichert (%s). Es stand nichts aus, verloren geht nichts", err)
            return
        if self.puffer or self._in_arbeit or self._verworfen_stand or self.offen is not None or self.nachliefern:
            _LOGGER.warning("%d Zeilen nicht ausgeliefert, gesichert für den nächsten Start",
                            self.puffer_laenge)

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
        return (len(self.puffer) + len(self._in_arbeit) + len(self._zurueck) + len(self._verworfen_stand) + offen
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
