"""Export in die HA-Langzeitstatistik: Stundenwerte aus lzs zurück nach HA (seit 0.1.62).

Gegenstück zum Import (einlesen.py). Logik und Grundsätze siehe ausgeben_logik.py.

Ablauf:
  vorschau  ordnet die Entitäten ein, rechnet die ersten vollständig durch und zählt – schreibt nichts
  starten   speichert den Plan und arbeitet ihn im Hintergrund Entität für Entität ab
  abbrechen beendet den Lauf; was geschrieben ist, bleibt

Sicherheit:
  - Gelesen wird aus lzs nur über werte() (kein neues SQL, keine Schreibrechte nötig).
  - Geschrieben wird nur über den offiziellen Weg des Recorders (async_import_statistics), nie
    direkt in dessen Datenbank; nur die Langzeitstatistik (Stundenwerte), nie Zustände.
  - Standard "nur fehlende Stunden": vorhandene Zeilen bleiben. Beim Überschreiben werden die
    alten Werte vorher in eine Datei im HA-Konfigurationsordner gesichert.
  - Die Metadaten einer vorhandenen Statistik (Einheit, Art) werden unverändert übernommen;
    weicht die Einheit in lzs ab, wird die Entität übersprungen.
  - Die laufende und die vorige Stunde bleiben HA überlassen.
  - Nach dem Schreiben wird nachgelesen: Nur bestätigte Stunden zählen.
  - Eine Entität zu wiederholen ist gefahrlos (nach einem Neustart geht es bei der unterbrochenen
    weiter): Schon geschriebene Stunden sind dann vorhandene Zeilen und dienen als Anker.
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import logging
import math
import os
import uuid

from homeassistant.core import CoreState, HomeAssistant, callback, valid_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .ausgeben_logik import (
    ABWEICHUNG_SCHREIBEN,
    ABWEICHUNG_UEBERSPRINGEN,
    ABWEICHUNGEN,
    ART_MITTEL,
    ART_SUMME,
    MODUS_FEHLENDE,
    MODUS_UEBERSCHREIBEN,
    SCHREIBMODI,
    QUELLE_LOGBUCH,
    QUELLE_VORGABE,
    STATISTIK_DOMAINS,
    STATUS_KEINE_DATEN,
    STATUS_WERT,
    STUNDE,
    UNSICHER_FUELLSTAND,
    GRUND_LAST_RESET,
    UNSICHER_LAST_RESET,
    VORGABE_UEBERSPRINGEN,
    VORGABEN,
    Einordnung,
    Plan,
    RohLauf,
    RohZuwachs,
    Stunde,
    Vorhanden,
    brauchbar,
    delta,
    einordnen,
    exportgrenze,
    nah,
    ohne_nachlauf,
    ohne_unveraenderte,
    plan_mittel,
    plan_summe,
    rohstrecken,
    rohstunden,
    stunde_ab,
    stunde_auf,
)
from .const import (
    DOMAIN,
    EXPORT_ABSTAND_H,
    EXPORT_FEHLER_FOLGE,
    EXPORT_FENSTER_TAGE,
    EXPORT_LOGBUCH_TAKT_S,
    EXPORT_LOGBUCH_WARTEN_S,
    EXPORT_LUECKEN_ALTER_MIN,
    EXPORT_NEUPLANEN_MAX,
    EXPORT_ROH_VORLAUF_H,
    EXPORT_UEBERSPRUNGEN_BEISPIELE,
    EXPORT_NACHLESEN_S,
    EXPORT_NACHLESEN_VERSUCHE,
    EXPORT_PAUSE_S,
    EXPORT_PROTOKOLL_MAX,
    EXPORT_ROH_FENSTER_H,
    EXPORT_SCHREIB_MAX,
    EXPORT_SCHREIB_WARTEN_S,
    EXPORT_SICHERUNG_ORDNER,
    EXPORT_SPEICHERN_S,
    EXPORT_SUCHE_JAHRE_LEER,
    EXPORT_SUCHE_JAHRE_MAX,
    EXPORT_VERSUCHE,
    EXPORT_VORSCHAU_MAX,
    EXPORT_VORSCHAU_S,
    EXPORT_WARTEN_S,
    LAUF_ENDE_S,
    ROHDATEN_MIN_TAGE,
    SIGNAL_STATS,
)
from .db import ist_datenfehler
from .einlesen import zeitpunkt
from .einlesen_logik import (
    FILTER_NUR_AUSWAHL,
    FILTER_REGELN,
    MODUS_BIS,
    MODUS_SEIT,
    MODUS_VON_BIS,
    auswaehlen,
    fenster,
    zeitangaben_pruefen,
)
from .logik import ist_fehler_entitaet, merkmal_text, plan_pruefen
from .paar_logik import Staende, ist_paar, meinten_sie, naht_text, paar_angaben, staende_rechnen

_LOGGER = logging.getLogger(__name__)


def _unsicher_text(pl: Plan) -> str:
    """Warum die Summe eines Zählers nicht sicher nachzurechnen ist (Protokoll und Vorschau)."""
    if pl.unsicher_grund == UNSICHER_FUELLSTAND:
        return (f"Zähler sinkt, statt neu zu beginnen ({pl.ruecksprunge} Rückgänge der Stundenstände, die die Rohdaten "
                "nicht mehr klären) – vermutlich ein Füllstand, z. B. Akku-Inhalt: Aus Stundenständen lässt sich "
                "seine Summe nicht nachrechnen – nichts geschrieben")
    if pl.unsicher_grund == UNSICHER_LAST_RESET:
        return ("Zähler mit Rücksetzungen (state_class total, springt auf nahe 0 oder hat in HA ein last_reset; z. B. "
                "Kosten im Energie-Dashboard): lzs kennt die Rücksetzungen nicht, die Summe wäre falsch – nichts "
                "geschrieben")
    return (f"Zähler springt oft zurück ({pl.ruecksprunge} Rückgänge der Stundenstände, die die Rohdaten nicht mehr "
            "klären): Seine Summe lässt sich daraus nicht sicher nachrechnen – nichts geschrieben")


def _ohne_anschluss_text(n: int) -> str:
    return (f"{n} Stunden am Ende zurückgestellt: HA führt diesen Zähler selbst weiter, hat danach aber noch keine eigene "
            "Statistik-Zeile – ohne sie spränge die Summe. Später erneut exportieren (HA schreibt alle 5 Minuten)")


def _abweichung_text(a: dict) -> str:
    return (f"Summe passt nicht an die vorhandene Zeile {a['anschluss']:%d.%m.%Y %H:%M} UTC (Differenz "
            f"{a['differenz']:.6g}), {a['stunden']} Stunden "
            f"{'trotzdem geschrieben' if a['geschrieben'] else 'nicht geschrieben'}")


def _beginn_text(summe: float) -> str:
    """Stunden vor der allerersten HA-Zeile – die Reihe beginnt unter 0."""
    return (f"Die Reihe beginnt jetzt vor HAs erster Zeile mit der Summe {summe:.6g}. HA nimmt davor 0 an und zeigt im "
            "ersten Zeitabschnitt einmal diesen negativen Wert als Verbrauch; danach stimmt alles. Wegbekommen: "
            "Einstellungen → Werkzeuge → Statistik (früher Entwicklerwerkzeuge) → Summe anpassen, bei der ersten Stunde den richtigen Wert eintragen")


ZAEHLER = ("entitaeten_fertig", "entitaeten_uebersprungen", "entitaeten_ohne_daten", "stunden_geschrieben",
           "stunden_ueberschrieben", "schon_da", "gleich", "luecken", "negativ", "mit_minmax", "ohne_minmax",
           "abweichungen", "nicht_geschrieben", "ohne_anschluss", "unveraendert_ausgelassen", "nachlauf", "unsichere_zaehler", "statistik_neu",
           "nicht_statistikfaehig", "statistik_aus_logbuch", "statistik_nach_vorgabe",
           # Konflikte mit der HA-Statistik; geschrieben, aber nicht nachgelesen (Abbruch, Neustart)
           "konflikte", "stunden_ungeprueft",
           # wegen eines Fehlers ausgelassen (der Lauf geht weiter)
           "entitaeten_fehler")

ZUSTAND_BEREIT = "bereit"
ZUSTAND_LAEUFT = "laeuft"
ZUSTAND_WARTET = "wartet"
ZUSTAND_FERTIG = "fertig"
ZUSTAND_KONFLIKTE = "konflikte"   # fertig, aber mindestens eine Entität mit Konflikt (siehe Protokoll)
ZUSTAND_ABGEBROCHEN = "abgebrochen"
ZUSTAND_FEHLER = "fehler"

_FELDER = ("mean", "min", "max", "state", "sum")


class Pruefungsfehler(Exception):
    """Nach dem Schreiben fehlt in HA etwas, das geschrieben wurde (Statistik oder Stunde) – wiederholbar."""


class Konflikt(Exception):
    """In HA steht ein anderer Wert als der, den der Export geschrieben hat oder vorher gelesen hatte.

    Wird nie durch erneutes Planen „aufgelöst“: Beim nächsten Versuch sähe der Planer den fremden Wert nur noch
    als vorhanden an, und der Lauf meldete „fertig“. Die Entität wird ausgelassen und gemeldet.
    """

    def __init__(self, text: str, **mehr) -> None:
        super().__init__(text)
        self.mehr = mehr


class NeuPlanen(Exception):
    """Die HA-Statistik hat sich zwischen Lesen und Schreiben geändert (anderer Schreiber) – neu planen."""


def _voruebergehend(err: BaseException) -> bool:
    """Verbindungsprobleme (db-server, Recorder-DB): warten und wiederholen, beliebig oft."""
    import asyncpg  # noqa: PLC0415

    if isinstance(err, (OSError, ConnectionError, TimeoutError, asyncpg.exceptions.PostgresConnectionError,
                        asyncpg.exceptions.InterfaceError, asyncpg.exceptions.CannotConnectNowError,
                        asyncpg.exceptions.TooManyConnectionsError)):
        return True
    if isinstance(err, RuntimeError) and "Keine Verbindung" in str(err):
        return True
    return type(err).__name__ in ("OperationalError", "DisconnectionError")


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t is not None else None


def _dt(s: str | None) -> datetime | None:
    return dt_util.as_utc(datetime.fromisoformat(s)) if s else None


def _gruppen(liste: list, n: int) -> list[list]:
    return [liste[i:i + n] for i in range(0, len(liste), n)]


def _zahl(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


def _ts(x) -> datetime | None:
    return datetime.fromtimestamp(float(x), UTC) if x is not None else None


# ------------------------------------------------------------------ Recorder (Executor)

def _meta_kurz(meta: dict) -> dict:
    """Metadaten einer HA-Statistik auf das, was die Einordnung braucht (über HA-Versionen hinweg)."""
    art = meta.get("mean_type")
    if art is None:
        mittel, kreis = bool(meta.get("has_mean")), False
    else:
        mittel, kreis = int(art) == 1, int(art) == 2
    return {"summe": bool(meta.get("has_sum")), "mittel": mittel, "kreis": kreis,
            "einheit": meta.get("unit_of_measurement")}


def _rec_meta(hass: HomeAssistant, ids: list[str]) -> dict[str, tuple[int, dict]]:
    """Metadaten der vorhandenen Statistiken (nur Quelle Recorder): id -> (Nummer, Metadaten)."""
    from homeassistant.components.recorder import statistics  # noqa: PLC0415

    aus: dict[str, tuple[int, dict]] = {}
    for g in _gruppen(ids, 500):
        for sid, (nr, meta) in statistics.get_metadata(hass, statistic_ids=set(g)).items():
            if meta.get("source") == "recorder":
                aus[sid] = (nr, dict(meta))
    return aus


def _vorhanden(r) -> Vorhanden:
    return Vorhanden(mean=r.mean, min=r.min, max=r.max, state=r.state, sum=r.sum, last_reset=_ts(r.last_reset_ts))


def _rec_zeilen(hass: HomeAssistant, nr: int, von: datetime, bis: datetime,
                ) -> tuple[dict[datetime, Vorhanden], Vorhanden | None, tuple[datetime, Vorhanden] | None]:
    """Vorhandene Langzeitstatistik einer Statistik: Zeilen in [von, bis), die letzte davor, die erste danach.

    Gibt es danach keine Stundenzeile, zählt die erste Kurzzeit-Zeile (5 min) ab "bis": Von ihr rechnet
    HA beim nächsten Abschluss weiter – die Summe muss an sie anschließen.
    Gelesen werden die gespeicherten Werte (keine Umrechnung in eine Anzeige-Einheit).
    """
    from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm  # noqa: PLC0415
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415
    from sqlalchemy import select  # noqa: PLC0415

    def spalten(t):
        return select(t.start_ts, t.mean, t.min, t.max, t.state, t.sum, t.last_reset_ts)

    with session_scope(hass=hass, read_only=True) as s:
        zeilen = {_ts(r.start_ts): _vorhanden(r) for r in s.execute(
            spalten(Statistics).where(Statistics.metadata_id == nr, Statistics.start_ts >= von.timestamp(),
                                      Statistics.start_ts < bis.timestamp()))}
        r = s.execute(spalten(Statistics).where(Statistics.metadata_id == nr, Statistics.start_ts < von.timestamp())
                      .order_by(Statistics.start_ts.desc()).limit(1)).first()
        vor = replace(_vorhanden(r), zeit=_ts(r.start_ts)) if r is not None else None
        r = s.execute(spalten(Statistics).where(Statistics.metadata_id == nr, Statistics.start_ts >= bis.timestamp())
                      .order_by(Statistics.start_ts).limit(1)).first()
        kurz = r is None
        if kurz:
            r = s.execute(spalten(StatisticsShortTerm).where(
                StatisticsShortTerm.metadata_id == nr, StatisticsShortTerm.start_ts >= bis.timestamp())
                .order_by(StatisticsShortTerm.start_ts).limit(1)).first()
        nach = (_ts(r.start_ts), replace(_vorhanden(r), kurz=kurz)) if r is not None else None
    return zeilen, vor, nach


def _meta_neu(eid: str, art: str, einheit: str | None, device_class: str | None = None) -> dict:
    """Metadaten für eine Statistik, die HA noch nicht kennt – wie der Recorder sie selbst anlegt.

    Die Einheitenklasse wählt HA nach device_class und Einheit (ppm bei Kohlenmonoxid ist eine andere
    Klasse als ppm allgemein) – dieselbe Funktion wie HA, sonst wie bisher nur nach der Einheit.
    """
    meta: dict = {"statistic_id": eid, "source": "recorder", "name": None, "unit_of_measurement": einheit,
                  "has_sum": art == ART_SUMME}
    try:
        from homeassistant.components.recorder.models import StatisticMeanType  # noqa: PLC0415

        meta["mean_type"] = StatisticMeanType.ARITHMETIC if art == ART_MITTEL else StatisticMeanType.NONE
    except ImportError:   # ältere HA-Fassungen kennen nur has_mean
        meta["has_mean"] = art == ART_MITTEL
    try:
        from homeassistant.components.sensor.recorder import _get_unit_class  # noqa: PLC0415

        klasse = _get_unit_class(device_class, einheit)
        if klasse is not None or "mean_type" in meta:
            meta["unit_class"] = klasse
        return meta
    except ImportError:   # ältere oder spätere HA-Fassung ohne diese Funktion: wie bisher
        pass
    try:
        from homeassistant.components.recorder.statistics import STATISTIC_UNIT_TO_UNIT_CONVERTER  # noqa: PLC0415

        konv = STATISTIC_UNIT_TO_UNIT_CONVERTER.get(einheit)
        if konv is not None and hasattr(konv, "UNIT_CLASS"):
            meta["unit_class"] = konv.UNIT_CLASS
        elif "mean_type" in meta:
            meta["unit_class"] = None
    except ImportError:
        pass
    return meta


def _gleiche_zeile(a: Vorhanden, b: Vorhanden) -> bool:
    """Zwei HA-Zeilen gleich (Zahlen bis auf Rechenungenauigkeit, leer nur gleich leer)?"""
    for f in _FELDER:
        x, y = getattr(a, f), getattr(b, f)
        if (x is None) != (y is None) or (x is not None and not nah(x, y)):
            return False
    return a.last_reset == b.last_reset


def _sichern(pfad: str, zeilen: list[dict]) -> None:
    """Alte Werte vor dem Überschreiben anhängen (eine JSON-Zeile je Stunde).

    Vor jedem Schreibblock, unabhängig davon, ob für die Entität schon gesichert wurde: Nach einem Neustart fehlten
    sonst Stunden, die in der Pause dazugekommen sind. Steht eine
    Stunde dadurch mehrfach in der Datei, gilt die erste Zeile: Sie hält den Wert vor dem ersten Schreiben.
    """
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    with open(pfad, "a", encoding="utf-8") as f:
        for z in zeilen:
            f.write(json.dumps(z, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


# ------------------------------------------------------------------ Ausgeber

class Ausgeber:
    """Ein Export je Eintrag; Stand fürs Board im Sensor „Export"."""

    def __init__(self, hass: HomeAssistant, schreiber, entry_id: str) -> None:
        self.hass = hass
        self.s = schreiber
        self.entry_id = entry_id
        self._store: Store = Store(hass, 1, f"{DOMAIN}_{entry_id}_export")
        # Fortschritt getrennt vom Plan: Sonst würde nach jeder Entität der ganze Plan samt Entitätenliste
        # kopiert und gespeichert (bei 2431 Entitäten rund 5,9 Mio. Listeneinträge je Lauf)
        self._store_stand: Store = Store(hass, 1, f"{DOMAIN}_{entry_id}_export_stand")
        self.plan: dict | None = None
        self.stand: dict = {"zustand": ZUSTAND_BEREIT}
        self._task: asyncio.Task | None = None
        self._abbruch = False
        self._startet = False    # ein Start-Aufruf plant oder speichert gerade (siehe starten)
        self._gestoppt = False   # stoppen() lief – kein neuer Lauf mehr in diesem Eintrag
        self._gemeldet: datetime | None = None
        self._logbuch_gewartet = False   # in diesem Lauf schon auf das Logbuch gewartet
        self._luecken: tuple[datetime, datetime, list] | None = None    # (ab, gelesen um, Datenlücken)
        self._roh_grenze: tuple[datetime, datetime] | None = None       # (gelesen um, Rohdaten ab)
        self._fehler_folge = 0                          # gescheiterte Entitäten nacheinander
        self._letzter_fehler: Exception | None = None   # ... und woran die letzte scheiterte

    @property
    def db(self):
        return self.s.db

    @property
    def laeuft(self) -> bool:
        return self._task is not None and not self._task.done()

    def _melden(self, sofort: bool = True) -> None:
        jetzt = dt_util.utcnow()
        if not sofort and self._gemeldet is not None and jetzt - self._gemeldet < timedelta(seconds=2):
            return
        self._gemeldet = jetzt
        async_dispatcher_send(self.hass, SIGNAL_STATS.format(self.entry_id))

    # ------------------------------------------------------------ Planen

    async def _recorder(self):
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415

        if "recorder" not in self.hass.config.components:
            raise ValueError("Der HA-Recorder ist nicht geladen – ohne ihn gibt es kein Ziel für den Export")
        inst = get_instance(self.hass)
        await inst.async_db_ready
        return inst

    def _bereit_pruefen(self) -> None:
        if not self.db.verbunden or self.s.offline:
            raise ValueError("db-server nicht erreichbar – Export erst, wenn die Verbindung steht")
        if not getattr(self.db, "mit_werte", False):
            raise ValueError("Der Export liest über werte() – dafür muss auf dem db-server mindestens "
                             "014_werte_luecken.sql eingespielt sein")

    async def planen(self, p: dict) -> dict:
        """Plan aus den Dienst-Angaben (geprüft in angaben_pruefen). Schreibt nichts."""
        await self._recorder()
        self._bereit_pruefen()
        jetzt = dt_util.utcnow()
        grenze = exportgrenze(jetzt, EXPORT_ABSTAND_H)
        modus = p["zeitraum"]
        zeitangaben_pruefen(modus, p.get("von"), p.get("bis"))
        von = stunde_auf(p["von"]) if modus in (MODUS_VON_BIS, MODUS_SEIT) else None
        bis = min(stunde_ab(p["bis"]), grenze) if modus in (MODUS_VON_BIS, MODUS_BIS) else grenze
        if von is not None and bis <= von:
            raise ValueError("Zeitraum ist leer (keine ganze, abgeschlossene Stunde darin – die laufende "
                             "und die vorige Stunde bleiben HA überlassen)")
        kandidaten = {e for e in self.s._register if valid_entity_id(e) and not ist_fehler_entitaet(e)}
        if p.get("quelle_entitaet"):
            await self._einzeln_vorhanden(p, kandidaten)
        eids = auswaehlen(kandidaten, p["filter"], self.s.import_nach_regeln, p["auswahl"], p["ausschluss"],
                          self.s.eigene_entitaet)
        hinweise = []
        if ist_paar(p):
            # Bearbeitet und geschrieben wird die Ziel-Entität; gelesen wird aus lzs die Quelle (siehe _quelle)
            eids = [p["ziel_entitaet"]]
            hinweise.append(f"Aus {p['quelle_entitaet']} (lzs) nach {p['ziel_entitaet']} (Home Assistant)")
        if not eids:
            hinweise.append("Keine Entität in lzs passt zu Filter und Auswahl")
        if von is None:
            hinweise.append("Ohne 'von' beginnt der Export je Entität beim ältesten Wert in lzs")
        if not p.get("unveraendert", False):
            hinweise.append("Stunden ohne neuen Wert werden nicht geschrieben (unveraendert: true schreibt sie mit)")
        if p["modus"] == MODUS_UEBERSCHREIBEN:
            hinweise.append("Überschreiben: vorhandene Stunden werden ersetzt, die alten Werte vorher gesichert")
        if p.get("neu_anlegen", True) and not ist_paar(p) and not self._logbuch_bereit():
            hinweise.append("lzs-Logbuch nicht geladen (abgeschaltet oder nicht verbunden): Für Entitäten, die HA "
                            "nicht kennt, fehlt damit die state_class – sie werden übersprungen")
        if p.get("art_unbekannt", VORGABE_UEBERSPRINGEN) != VORGABE_UEBERSPRINGEN:
            hinweise.append(f"art_unbekannt = {p['art_unbekannt']}: Entitäten der Auswahl, deren Art weder HA noch "
                            "das lzs-Logbuch kennt, werden so angelegt – von Hand vorgegeben, nicht geprüft")
        return {
            "id": str(uuid.uuid4()),
            "angaben": {**p, "von": _iso(p.get("von")), "bis": _iso(p.get("bis"))},
            "von": _iso(von), "bis": _iso(bis), "erstellt": _iso(jetzt),
            "entitaeten": eids,
            "hinweise": hinweise,
        }

    # ------------------------------------------------------------ Eine einzelne Entität, auch unter anderem Namen

    @staticmethod
    def _quelle(eid: str, angaben: dict) -> str:
        """Aus welcher Entität von lzs die Werte für diese HA-Entität kommen."""
        return angaben["quelle_entitaet"] if ist_paar(angaben) else eid

    async def _einzeln_vorhanden(self, p: dict, kandidaten: set[str]) -> None:
        """Gibt es Quelle (in lzs) und Ziel (in HA)? Ein Tippfehler legte sonst eine Statistik an, die niemand führt."""
        q, z = p["quelle_entitaet"], p["ziel_entitaet"]
        for eid in {q, z}:
            if self.s.eigene_entitaet(eid):
                raise ValueError(f"{eid} gehört zu lzs selbst und wird nie gespeichert")
        if q not in kandidaten:
            raise ValueError(f"{q} gibt es in lzs nicht.{meinten_sie(q, kandidaten)}")
        if z == q or self.hass.states.get(z) is not None or er.async_get(self.hass).async_get(z) is not None:
            return
        inst = await self._recorder()
        if z not in await inst.async_add_executor_job(_rec_meta, self.hass, [z]):
            bekannt = set(self.hass.states.async_entity_ids()) | set(er.async_get(self.hass).entities)
            raise ValueError(f"{z} gibt es in Home Assistant nicht – die Entität erst einrichten."
                             f"{meinten_sie(z, bekannt)}")

    async def _einzeln_pruefen(self, plan: dict) -> dict:
        """Vor dem Start einer einzelnen Entität einmal ganz durchrechnen: Geht es nicht, steht der Grund gleich in der
        Antwort, statt nach einem Lauf ohne Ergebnis im Protokoll."""
        ang = plan["angaben"]
        eid = plan["entitaeten"][0]
        q = self._quelle(eid, ang)
        name = eid if q == eid else f"{q} → {eid}"
        await self._logbuch_auffrischen()
        inst = await self._recorder()
        e, m = (await self._einordnen(inst, [eid], ang))[eid]
        if e.art is None:
            warte = "" if self._logbuch_bereit() or getattr(self.s, "logbuch", None) is None else (
                " Das lzs-Logbuch hat seinen Stand noch nicht geladen, kurz nach einem HA-Start später noch einmal "
                "versuchen")
            raise ValueError(f"{name}: {e.grund}{warte}")
        self._roh_grenze = self._luecken = None
        erg = await self._rechnen(inst, eid, e, m, _dt(plan["von"]), _dt(plan["bis"]), ang)
        if erg is None or erg[0].ohne_daten:
            # Ohne Beginn sucht _erster in den Tageswerten, und die rechnet der db-server nach einem Import stündlich nach
            tipp = "" if plan["von"] is not None else (
                ". Kamen die Werte eben erst durch einen Import dazu: bis zu einer Stunde warten oder mit „von“ den Beginn "
                "angeben")
            raise ValueError(f"lzs hat für {q} in diesem Zeitraum keine Stunde mit einem Wert{tipp}")
        pl = erg[0]
        if pl.unsicher:
            raise ValueError(f"{name}: {_unsicher_text(pl)}")
        if pl.unklar is not None:
            raise ValueError(self._naht_text(pl, q, eid, e.einheit))
        if not pl.zeilen and pl.ohne_anschluss:
            raise ValueError(f"{name}: {_ohne_anschluss_text(pl.ohne_anschluss)}")
        if not pl.zeilen and pl.abweichungen:
            a = pl.abweichungen[0]
            raise ValueError(f"{name}: {_abweichung_text(a)}. Trotzdem schreiben: bei_abweichung schreiben (an dieser "
                             "Stelle bleibt dann ein Sprung in der Summe)")
        return {"stunden_schreiben": len(pl.zeilen), "schon_da": pl.schon_da + pl.gleich,
                "nicht_geschrieben": pl.nicht_geschrieben + pl.ohne_anschluss,
                **({"uebergang": [n.als_dict() for n in pl.naehte]} if q != eid else {})}

    @staticmethod
    def _naht_text(pl: Plan, q: str, z: str, einheit: str | None) -> str:
        return naht_text(pl.unklar, q, z, einheit, lambda t: f"{dt_util.as_local(t):%d.%m.%Y %H:%M}")

    def _logbuch_bereit(self) -> bool:
        lb = getattr(self.s, "logbuch", None)
        return lb is not None and bool(getattr(lb, "stand_geladen", False))

    def _gemerkt(self, eid: str) -> dict | None:
        """Letzter bekannter Stand der Entität aus dem lzs-Logbuch (state_class, Einheit)."""
        lb = getattr(self.s, "logbuch", None)
        if lb is None or not hasattr(lb, "merkmale"):
            return None
        try:
            return lb.merkmale(eid)
        except Exception as err:  # noqa: BLE001 – das Logbuch darf den Export nie stören
            _LOGGER.debug("Export: Logbuch-Stand für %s nicht lesbar: %s", eid, err)
            return None

    async def _logbuch_auffrischen(self) -> None:
        """Zeichnet dieser Eintrag nicht auf, führt ein anderer den Logbuch-Stand – dann erst neu holen."""
        lb = getattr(self.s, "logbuch", None)
        if lb is not None and getattr(lb, "nur_lesen", False):
            await lb.stand_auffrischen()

    async def _einordnen(self, inst, eids: list[str], angaben: dict,
                         ) -> dict[str, tuple[Einordnung, tuple[int, dict] | None]]:
        """Jede Entität einordnen (Art der Statistik oder Grund, warum nicht)."""
        metas = await inst.async_add_executor_job(_rec_meta, self.hass, eids)
        neu_anlegen = bool(angaben.get("neu_anlegen", True))
        art_unbekannt = angaben.get("art_unbekannt", VORGABE_UEBERSPRINGEN)
        aus = {}
        for eid in eids:
            q = self._quelle(eid, angaben)
            reg = self.s._register.get(q)
            st = self.hass.states.get(eid)
            m = metas.get(eid)
            if reg is None:
                e = Einordnung(None, grund="nicht (mehr) im lzs-Register")
            else:
                e = einordnen(
                    meta=_meta_kurz(m[1]) if m is not None else None,
                    state_class=st.attributes.get("state_class") if st is not None else None,
                    einheit_zustand=merkmal_text(st.attributes.get("unit_of_measurement")) if st is not None else None,
                    entitaet_vorhanden=st is not None, lzs_art=reg[1], lzs_einheit=reg[2],
                    neu_anlegen=neu_anlegen, domain=eid.split(".", 1)[0], gemerkt=self._gemerkt(eid),
                    art_unbekannt=art_unbekannt,
                    zustand_unklar=st is not None and st.state in ("unavailable", "unknown"),
                    device_class=st.attributes.get("device_class") if st is not None else None,
                    last_reset=(st is not None and st.attributes.get("last_reset") is not None
                                and angaben.get("bei_abweichung") != ABWEICHUNG_SCHREIBEN))
                if q != eid:
                    e = self._einordnung_paar(e, q, angaben)
            aus[eid] = (e, m)
        return aus

    def _einordnung_paar(self, e: Einordnung, q: str, angaben: dict) -> Einordnung:
        """Wohin geschrieben wird, bestimmt die Ziel-Entität. Wie ein Zähler zurückspringt, weiß dagegen
        nur die Quelle: Ihre Stände werden gerechnet."""
        if e.art != ART_SUMME:
            return e
        st = self.hass.states.get(q)
        sc = st.attributes.get("state_class") if st is not None else None
        if sc is None:
            sc = (self._gemerkt(q) or {}).get("state_class")
        if (sc == "total" and st is not None and st.attributes.get("last_reset") is not None
                and angaben.get("bei_abweichung") != ABWEICHUNG_SCHREIBEN):
            return Einordnung(None, grund=GRUND_LAST_RESET)
        if sc in ("total", "total_increasing"):
            return replace(e, steigend=sc != "total")
        if sc is not None:
            return e
        ohne = f"Ob {q} auch rückwärts zählen darf, weiß weder Home Assistant noch das lzs-Logbuch – gerechnet wird wie beim Ziel"
        return replace(e, hinweis=f"{e.hinweis}. {ohne}" if e.hinweis else ohne)

    async def vorschau(self, p: dict) -> dict:
        plan = await self.planen(p)
        await self._logbuch_auffrischen()
        inst = await self._recorder()
        self._roh_grenze = self._luecken = None
        ordnung = await self._einordnen(inst, plan["entitaeten"], plan["angaben"])
        arten = {ART_MITTEL: 0, ART_SUMME: 0}
        uebersprungen, hinweise_e, neu = {}, {}, 0
        kein_ziel = aus_logbuch = nach_vorgabe = 0
        gruende: dict[str, int] = {}
        for eid, (e, _m) in ordnung.items():
            if e.art is None:
                if e.kein_ziel:
                    # Automationen, Schalter, Binärsensoren ...: dafür gibt es in HA nie eine Statistik.
                    # Nur zählen – die Liste zeigt, was wirklich fehlt.
                    kein_ziel += 1
                    continue
                uebersprungen[eid] = e.grund
                gruende[e.grund] = gruende.get(e.grund, 0) + 1
                continue
            arten[e.art] += 1
            neu += e.neu
            aus_logbuch += e.quelle == QUELLE_LOGBUCH
            nach_vorgabe += e.quelle == QUELLE_VORGABE
            if e.hinweis:
                hinweise_e[eid] = e.hinweis
        geeignet = [eid for eid, (e, _m) in ordnung.items() if e.art is not None]
        zaehler = dict.fromkeys(ZAEHLER, 0)
        abweichungen: list[dict] = []
        je_entitaet = {}
        unsicher_e: dict[str, str] = {}
        beginn_e: dict[str, float] = {}
        naehte: list[dict] = []
        hinweise = list(plan["hinweise"])
        gerechnet = 0
        schluss = asyncio.get_running_loop().time() + EXPORT_VORSCHAU_S
        for eid in geeignet[:EXPORT_VORSCHAU_MAX]:
            if gerechnet and asyncio.get_running_loop().time() >= schluss:
                break    # Mit Rohdaten dauern 25 Entitäten über 30 s – mancher Aufrufer wartet nicht so lange
            gerechnet += 1
            e, m = ordnung[eid]
            erg = await self._rechnen(inst, eid, e, m, _dt(plan["von"]), _dt(plan["bis"]), plan["angaben"])
            if erg is None:
                zaehler["entitaeten_ohne_daten"] += 1
                continue
            pl = erg[0]
            self._zaehlen(zaehler, pl, len(pl.zeilen) - pl.ueberschrieben)
            if pl.ohne_daten:
                zaehler["entitaeten_ohne_daten"] += 1
                continue
            abweichungen += [self._abweichung_json(eid, a) for a in pl.abweichungen]
            if pl.unsicher:
                unsicher_e[eid] = _unsicher_text(pl)
            naehte += [n.als_dict() for n in pl.naehte]
            if pl.unklar is not None:
                hinweise.append(self._naht_text(pl, self._quelle(eid, plan["angaben"]), eid, e.einheit))
            if pl.beginn_negativ is not None:
                beginn_e[eid] = round(pl.beginn_negativ, 6)
            je_entitaet[eid] = {"art": e.art, "schreiben": len(pl.zeilen), "schon_da": pl.schon_da,
                                "luecken": pl.luecken, "abweichungen": len(pl.abweichungen),
                                "ohne_anschluss": pl.ohne_anschluss, "unsicher": pl.unsicher,
                                "von": _iso(erg[2]), "bis": plan["bis"]}
            await asyncio.sleep(0)
        if len(geeignet) > gerechnet:
            hinweise.append(f"Durchgerechnet sind nur die ersten {gerechnet} von {len(geeignet)} "
                            "Entitäten – die Zahlen unter 'gerechnet' gelten für diese")
        if beginn_e:
            eid, summe = next(iter(beginn_e.items()))
            mehr = f" (und {len(beginn_e) - 1} weitere, siehe beginn_negativ)" if len(beginn_e) > 1 else ""
            hinweise.append(f"{eid}{mehr}: {_beginn_text(summe)}")
        return {
            "zeitraum": {"von": plan["von"], "bis": plan["bis"]},
            "modus": plan["angaben"]["modus"],
            **{k: plan["angaben"][k] for k in ("quelle_entitaet", "ziel_entitaet") if plan["angaben"].get(k)},
            **({"uebergang": naehte} if ist_paar(plan["angaben"]) else {}),
            "entitaeten": len(plan["entitaeten"]),
            "geeignet": len(geeignet),
            "mittel": arten[ART_MITTEL],
            "summe": arten[ART_SUMME],
            "statistik_neu": neu,
            "statistik_aus_logbuch": aus_logbuch,
            "statistik_nach_vorgabe": nach_vorgabe,
            "nicht_statistikfaehig": kein_ziel,
            "uebersprungen": len(uebersprungen),
            "uebersprungen_gruende": dict(sorted(gruende.items(), key=lambda g: -g[1])[:50]),
            "uebersprungen_liste": dict(list(uebersprungen.items())[:200]),
            "hinweise_entitaeten": dict(list(hinweise_e.items())[:100]),
            "gerechnet": {"entitaeten": gerechnet,
                          "stunden_schreiben": zaehler["stunden_geschrieben"] + zaehler["stunden_ueberschrieben"],
                          **{k: zaehler[k] for k in ("stunden_ueberschrieben", "schon_da", "gleich", "luecken",
                                                     "negativ", "mit_minmax", "ohne_minmax", "abweichungen",
                                                     "nicht_geschrieben", "ohne_anschluss",
                                                     "unveraendert_ausgelassen", "nachlauf",
                                                     "unsichere_zaehler", "entitaeten_ohne_daten")},
                          "je_entitaet": je_entitaet},
            "abweichungen_liste": abweichungen[:100],
            "unsicher_liste": dict(list(unsicher_e.items())[:100]),
            "beginn_negativ": dict(list(beginn_e.items())[:100]),
            "hinweise": hinweise,
            "laeuft_gerade": self.laeuft,
        }

    @staticmethod
    def _abweichung_json(eid: str, a: dict) -> dict:
        return {"entity_id": eid, "von": _iso(a["von"]), "bis": _iso(a["bis"]), "anschluss": _iso(a["anschluss"]),
                "stunden": a["stunden"], "differenz": round(a["differenz"], 6), "geschrieben": a["geschrieben"]}

    @staticmethod
    def _zaehlen(z: dict, pl: Plan, neu_geschrieben: int) -> None:
        z["stunden_geschrieben"] += neu_geschrieben
        z["stunden_ueberschrieben"] += pl.ueberschrieben
        for k in ("schon_da", "gleich", "luecken", "negativ", "mit_minmax", "ohne_minmax", "nicht_geschrieben",
                  "ohne_anschluss", "nachlauf"):
            z[k] += getattr(pl, k)
        z["abweichungen"] += len(pl.abweichungen)
        z["unsichere_zaehler"] += pl.unsicher
        z["unveraendert_ausgelassen"] += pl.unveraendert

    # ------------------------------------------------------------ Steuerung

    async def starten(self, p: dict) -> dict:
        # Wie beim Import (0.1.53, Befund F02) ist auch die Startphase belegt. Sie wartet auf den Recorder und auf
        # das Speichern – ein zweiter Aufruf in dieser Zeit ersetzte sonst den Plan des ersten, und zwei Läufe
        # schrieben über denselben Plan (der erste ließe sich nicht mehr abbrechen).
        if self.laeuft or self._startet:
            raise ValueError("Es läuft schon ein Export – erst abbrechen oder abwarten")
        self._startet = True
        try:
            plan = await self.planen(p)
            einzeln = await self._einzeln_pruefen(plan) if p.get("quelle_entitaet") else {}
            plan["stand"] = {"entitaet": 0}
            plan["zaehler"] = dict.fromkeys(ZAEHLER, 0)
            plan["protokoll"] = []
            plan["uebersprungen"] = {}
            plan["teil"] = None
            plan["zustand"] = ZUSTAND_LAEUFT
            plan["gestartet"] = _iso(dt_util.utcnow())
            if p["modus"] == MODUS_UEBERSCHREIBEN:
                plan["sicherung"] = self.hass.config.path(EXPORT_SICHERUNG_ORDNER, f"{DOMAIN}_{plan['id']}.jsonl")
            if self._gestoppt:
                raise ValueError("Die Integration wird gerade beendet – Export nicht gestartet")
            self.plan = plan
            await self._plan_speichern()
            if self._gestoppt:
                # beim Speichern beendet: Der Stand liegt als „läuft“ auf der Platte, der nächste Start setzt fort
                raise ValueError("Die Integration wird gerade beendet – der Export läuft nach dem Start an")
            if plan.get("zustand") != ZUSTAND_LAEUFT:
                raise ValueError("Export während des Starts abgebrochen")
            self._starten_task()
        finally:
            self._startet = False
        return {"id": plan["id"], "von": plan["von"], "bis": plan["bis"], "entitaeten": len(plan["entitaeten"]),
                "hinweise": plan["hinweise"], "sicherung": plan.get("sicherung"), **einzeln}

    def _starten_task(self) -> None:
        self._abbruch = False
        self._stand_setzen(ZUSTAND_LAEUFT)
        self._task = self.hass.async_create_background_task(self._lauf(), f"{DOMAIN}_export_{self.entry_id}")

    async def abbrechen(self) -> bool:
        if not self.laeuft:
            if self.plan is not None and self.plan.get("zustand") in (ZUSTAND_LAEUFT, ZUSTAND_FEHLER):
                self._teil_buchen()
                self.plan["zustand"] = ZUSTAND_ABGEBROCHEN
                await self._sofort_speichern()
                self._stand_setzen(ZUSTAND_ABGEBROCHEN)
                return True
            return False
        self._abbruch = True
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        return True

    async def fortsetzen(self) -> None:
        """Beim Start: Plan und Fortschritt laden; ein unterbrochener Lauf geht bei der unterbrochenen Entität
        weiter."""
        try:
            plan = await self._store.async_load()
            stand = await self._store_stand.async_load()
        except Exception as err:  # noqa: BLE001 – kaputte Datei: kein Export, kein Absturz
            _LOGGER.error("Export-Stand nicht lesbar, wird ignoriert: %s", err)
            return
        if not plan:
            return
        if not isinstance(plan, dict):
            plan = {}      # unten gemeldet
        if isinstance(stand, dict) and stand.get("id") == plan.get("id"):
            plan.update({k: v for k, v in stand.items() if k != "id"})
        plan.setdefault("uebersprungen", {})
        plan.setdefault("teil", None)
        try:
            plan_pruefen(plan, {"entitaet": int})
        except ValueError as err:
            _LOGGER.error("Gemerkter Export unbrauchbar, wird ignoriert (%s). Neu starten mit %s.export_starten", err, DOMAIN)
            return
        self.plan = plan
        if plan.get("zustand") == ZUSTAND_LAEUFT:
            _LOGGER.info("Export %s wird fortgesetzt", plan.get("id"))
            self._starten_task()
        else:
            self._stand_setzen(plan.get("zustand") or ZUSTAND_BEREIT)

    async def stoppen(self) -> None:
        """Entladen/Beenden: Lauf anhalten, Stand speichern (nach dem Neustart geht es weiter)."""
        self._gestoppt = True
        if self.laeuft:
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=LAUF_ENDE_S)     # 0.1.63: nicht länger, wenn der db-server schweigt
        if self.plan is not None:
            try:
                await self._sofort_speichern()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Export-Stand nicht gespeichert: %s", err)

    def _stand_setzen(self, zustand: str, **mehr) -> None:
        alt = self.stand.get("zustand")
        pl = self.plan or {}
        n = len(pl.get("entitaeten") or [])
        idx = (pl.get("stand") or {}).get("entitaet", 0)
        protokoll = pl.get("protokoll") or []
        fertig = zustand in (ZUSTAND_FERTIG, ZUSTAND_KONFLIKTE)
        self.stand = {
            "zustand": zustand,
            "id": pl.get("id"),
            "von": pl.get("von"),
            "bis": pl.get("bis"),
            "modus": (pl.get("angaben") or {}).get("modus"),
            **{k: v for k, v in (pl.get("angaben") or {}).items() if k in ("quelle_entitaet", "ziel_entitaet") and v},
            "entitaeten": n,
            "gestartet": pl.get("gestartet"),
            "beendet": pl.get("beendet"),
            "fortschritt": 100.0 if fertig else (round(100 * idx / n, 1) if n else 0),
            "entitaet_jetzt": pl.get("entitaet_jetzt"),
            "fehler": pl.get("fehler"),
            "sicherung": pl.get("sicherung"),
            "hinweise": pl.get("hinweise") or [],
            "protokoll": protokoll[-20:],
            "protokoll_eintraege": len(protokoll),
            "uebersprungen_gruende": {g: u["anzahl"] for g, u in (pl.get("uebersprungen") or {}).items()},
            "teil": pl.get("teil"),
            **(pl.get("zaehler") or {}),
            **mehr,
        }
        self._melden(sofort=zustand != alt)

    # Fortschritt: alles, was sich während des Laufs ändert (klein, wird nach jeder Entität gespeichert)
    _FORTSCHRITT = ("stand", "zaehler", "protokoll", "uebersprungen", "teil", "zustand", "beendet", "fehler",
                    "entitaet_jetzt", "hinweise")

    async def _plan_speichern(self) -> None:
        """Den ganzen Plan (einmal je Lauf) und den Fortschritt speichern."""
        await self._store.async_save(copy.deepcopy(self.plan))
        await self._sofort_speichern()

    async def _sofort_speichern(self) -> None:
        pl = self.plan
        await self._store_stand.async_save(
            {"id": pl.get("id"), **{k: copy.deepcopy(pl.get(k)) for k in self._FORTSCHRITT}})

    def _protokoll(self, eid: str, art: str, text: str, **mehr) -> None:
        pr = self.plan.setdefault("protokoll", [])
        if len(pr) < EXPORT_PROTOKOLL_MAX:
            pr.append({"entity_id": eid, "art": art, "text": text, **mehr})
        elif len(pr) == EXPORT_PROTOKOLL_MAX:
            pr.append({"entity_id": "", "art": "hinweis", "text": "weitere Einträge nicht aufgeführt"})

    def _uebersprungen(self, eid: str, grund: str) -> None:
        """Übersprungene je Grund zählen (mit ein paar Beispielen), nicht einzeln ins Protokoll – sonst
        verdrängen sie, was wirklich zu beachten ist (Konflikte, Abweichungen, unsichere Zähler)."""
        self.plan["zaehler"]["entitaeten_uebersprungen"] += 1
        u = self.plan.setdefault("uebersprungen", {}).setdefault(grund, {"anzahl": 0, "beispiele": []})
        u["anzahl"] += 1
        if len(u["beispiele"]) < EXPORT_UEBERSPRUNGEN_BEISPIELE:
            u["beispiele"].append(eid)

    def _konflikt(self, eid: str, text: str, **mehr) -> None:
        self.plan["zaehler"]["konflikte"] += 1
        self._protokoll(eid, "konflikt", text, **mehr)
        _LOGGER.warning("Export: Konflikt bei %s: %s", eid, text)

    def _teil_buchen(self, eid: str | None = None) -> None:
        """Was ein Versuch geschrieben hat, ohne es nachzulesen (Abbruch, Neustart, Fehler mittendrin), als
        „geschrieben, nicht nachgelesen“ zählen. Ein späterer Versuch sieht diese Stunden als vorhanden an.
        eid: nur, wenn der Rest von dieser Entität stammt (vor ihrem nächsten Versuch)."""
        pl = self.plan
        teil = pl.get("teil") if pl is not None else None
        if not teil or (eid is not None and teil.get("entitaet") != eid):
            return
        z = pl["zaehler"]
        z["stunden_ungeprueft"] = z.get("stunden_ungeprueft", 0) + teil["stunden"]
        if teil.get("neu"):
            z["statistik_neu"] += 1
        self._protokoll(teil["entitaet"], "ungeprueft",
                        f"{teil['stunden']} Stunden geschrieben, aber nicht nachgelesen (Lauf unterbrochen) – ein "
                        "erneuter Export sieht sie als vorhanden an", stunden=teil["stunden"])
        pl["teil"] = None

    # ------------------------------------------------------------ Lauf

    def _warten_auf(self) -> str | None:
        if not self.db.verbunden or self.s.offline or self.s.schema_sperre:
            return "db-server nicht erreichbar oder Schema gesperrt"
        return None

    async def _bereit(self) -> None:
        gemeldet = False
        while (grund := self._warten_auf()) is not None:
            if not gemeldet:
                self._stand_setzen(ZUSTAND_WARTET, grund=grund)
                gemeldet = True
            await asyncio.sleep(EXPORT_WARTEN_S)
        if gemeldet:
            self._stand_setzen(ZUSTAND_LAEUFT)

    async def _logbuch_abwarten(self, eid: str) -> None:
        """Ist das lzs-Logbuch eingeschaltet, aber noch nicht geladen (kurz nach dem HA-Start), begrenzt
        warten – sobald die erste Entität es braucht (HA kennt sie nicht oder sie ist nicht verfügbar), und nur
        einmal je Lauf. Sonst gälte für die ersten Entitäten „kein Logbuch“ und sie würden übersprungen, während
        spätere im selben Lauf angelegt werden."""
        if self._logbuch_gewartet or getattr(self.s, "logbuch", None) is None or self._logbuch_bereit():
            return
        if not self.plan["angaben"].get("neu_anlegen", True):
            return
        st = self.hass.states.get(eid)
        if st is not None and st.state not in ("unavailable", "unknown"):
            return
        self._logbuch_gewartet = True
        ende = asyncio.get_running_loop().time() + EXPORT_LOGBUCH_WARTEN_S
        self._stand_setzen(ZUSTAND_WARTET, grund="lzs-Logbuch lädt noch seinen Stand")
        while not self._logbuch_bereit() and asyncio.get_running_loop().time() < ende:
            await asyncio.sleep(EXPORT_LOGBUCH_TAKT_S)
        if not self._logbuch_bereit() and not ist_paar(self.plan["angaben"]):
            # Bei zwei Entitäten sagt es die Einordnung selbst: übersprungen mit Grund, oder „gerechnet wird wie beim Ziel“
            self.plan.setdefault("hinweise", []).append(
                f"lzs-Logbuch nach {EXPORT_LOGBUCH_WARTEN_S} s nicht geladen – Entitäten, die HA nicht kennt, "
                "wurden übersprungen. Später erneut exportieren")
        self._stand_setzen(ZUSTAND_LAEUFT)

    async def _lauf(self) -> None:
        pl = self.plan
        try:
            if self.hass.state is not CoreState.running:
                self._stand_setzen(ZUSTAND_WARTET, grund="Home Assistant startet noch")
                gestartet = asyncio.Event()

                @callback
                def _ha_laeuft(_hass: HomeAssistant) -> None:
                    gestartet.set()

                abmelden = async_at_started(self.hass, _ha_laeuft)
                try:
                    await gestartet.wait()
                finally:
                    abmelden()
                self._stand_setzen(ZUSTAND_LAEUFT)
            self._logbuch_gewartet = False
            self._fehler_folge, self._letzter_fehler = 0, None
            self._roh_grenze = self._luecken = None     # je Lauf frisch
            await self._logbuch_auffrischen()
            inst = await self._recorder()
            st = pl["stand"]
            for k in ZAEHLER:
                pl.setdefault("zaehler", {}).setdefault(k, 0)
            pl.setdefault("uebersprungen", {})
            eids = pl["entitaeten"]
            speichern_ab = asyncio.get_running_loop().time() + EXPORT_SPEICHERN_S
            while st["entitaet"] < len(eids):
                eid = eids[st["entitaet"]]
                pl["entitaet_jetzt"] = eid
                gelesen = await self._mit_wiederholung(inst, eid)
                st["entitaet"] += 1
                # Pause und Speichern nur nach Entitäten, für die lzs gelesen wurde. Schalter, Automationen usw.
                # werden nur eingeordnet – mit beidem dauerten 1.577 davon rund zwei Minuten.
                jetzt = asyncio.get_running_loop().time()
                if gelesen or jetzt >= speichern_ab:
                    await self._sofort_speichern()
                    speichern_ab = jetzt + EXPORT_SPEICHERN_S
                self._stand_setzen(ZUSTAND_LAEUFT)
                await asyncio.sleep(EXPORT_PAUSE_S if gelesen else 0)
            pl["entitaet_jetzt"] = None
            gescheitert = pl["zaehler"].get("entitaeten_fehler", 0)
            if self._letzter_fehler is not None and not self._bearbeitet(pl["zaehler"]):
                raise self._letzter_fehler      # keine einzige ging durch: Der Lauf ist gescheitert
            if gescheitert:
                pl["fehler"] = f"{gescheitert} Entität(en) wegen eines Fehlers ausgelassen, siehe Protokoll"
            pl["zustand"] = ZUSTAND_KONFLIKTE if gescheitert or pl["zaehler"].get("konflikte") else ZUSTAND_FERTIG
            pl["beendet"] = _iso(dt_util.utcnow())
            await self._sofort_speichern()
            self._stand_setzen(pl["zustand"])
            _LOGGER.info("Export %s %s: %s", pl["id"], pl["zustand"], pl["zaehler"])
        except asyncio.CancelledError:
            if self._abbruch:
                self._teil_buchen()
                pl["zustand"] = ZUSTAND_ABGEBROCHEN
                pl["beendet"] = _iso(dt_util.utcnow())
                await self._sofort_speichern()
                self._stand_setzen(ZUSTAND_ABGEBROCHEN)
                _LOGGER.info("Export %s abgebrochen: %s", pl["id"], pl["zaehler"])
            elif not self._gestoppt:     # sonst sichert stoppen()
                fortschritt = {"id": pl.get("id"), **{k: copy.deepcopy(pl.get(k)) for k in self._FORTSCHRITT}}
                self._store_stand.async_delay_save(lambda: fortschritt, 0)
            raise
        except Exception as err:  # noqa: BLE001 – Export scheitert, lzs läuft weiter
            self._teil_buchen()     # wie beim Abbruch – was schon geschrieben ist, steht im Stand
            pl["zustand"] = ZUSTAND_FEHLER
            pl["fehler"] = f"{type(err).__name__}: {err}"
            pl["beendet"] = _iso(dt_util.utcnow())
            await self._sofort_speichern()
            self._stand_setzen(ZUSTAND_FEHLER)
            _LOGGER.exception("Export %s abgebrochen wegen Fehler", pl["id"])

    async def _mit_wiederholung(self, inst, eid: str) -> bool:
        """Eine Entität bearbeiten; bei Verbindungsproblemen warten und dieselbe Entität wiederholen.

        Zähler und Protokoll eines gescheiterten Versuchs zählen nicht. Was ein gescheiterter Versuch
        schon geschrieben hat, findet der nächste als vorhandene Zeilen vor (Anker) und zählt es als
        „geschrieben, nicht nachgelesen“ (stunden_ungeprueft).

        Ein Konflikt (in HA steht etwas anderes als geschrieben oder gelesen) wird nie wiederholt –
        die Entität wird ausgelassen und gemeldet. Ändert sich die HA-Statistik zwischen Lesen und Schreiben
        (NeuPlanen), wird bis zu EXPORT_NEUPLANEN_MAX-mal neu geplant, dann gilt das als Konflikt.

        Ein anderer Fehler (Daten oder Programm) lässt nach EXPORT_VERSUCHE Versuchen nur diese Entität aus: Ein
        einzelner Sensor soll nicht den Export aller nach ihm verhindern.
        Rückgabe: Wurde lzs für diese Entität gelesen (nicht nur eingeordnet und übersprungen)?
        """
        versuche = neu_geplant = 0
        while True:
            await self._bereit()
            zaehler, protokoll = self.plan["zaehler"], self.plan["protokoll"]
            uebersprungen = self.plan.get("uebersprungen") or {}
            self.plan["zaehler"], self.plan["protokoll"] = dict(zaehler), list(protokoll)
            self.plan["uebersprungen"] = copy.deepcopy(uebersprungen)

            def zurueck() -> None:
                self.plan["zaehler"], self.plan["protokoll"] = zaehler, protokoll
                self.plan["uebersprungen"] = uebersprungen

            try:
                gelesen = await self._entitaet(inst, eid)
                if gelesen:
                    self._fehler_folge = 0      # Übersprungene sagen nichts darüber, ob es wieder geht
                return gelesen
            except asyncio.CancelledError:
                zurueck()
                raise
            except Konflikt as err:
                zurueck()
                self._teil_buchen(eid)
                self._konflikt(eid, str(err), **err.mehr)
                return True
            except NeuPlanen as err:
                zurueck()
                neu_geplant += 1
                if neu_geplant >= EXPORT_NEUPLANEN_MAX:
                    self._teil_buchen(eid)
                    self._konflikt(eid, f"Die HA-Statistik ändert sich während des Exports ({err}) – schreibt "
                                        "noch jemand anderes hinein? Entität ausgelassen")
                    return True
                _LOGGER.info("Export: %s wird neu geplant (%s)", eid, err)
                await asyncio.sleep(EXPORT_PAUSE_S)
            except Exception as err:  # noqa: BLE001
                zurueck()
                versuche += 1
                if ist_datenfehler(err) or (not _voruebergehend(err) and versuche >= EXPORT_VERSUCHE):
                    self._gescheitert(eid, err)
                    return True
                self._stand_setzen(ZUSTAND_WARTET, grund=f"{type(err).__name__}: {err}")
                _LOGGER.warning("Export: %s wird wiederholt (%d): %s", eid, versuche, err)
                await asyncio.sleep(EXPORT_WARTEN_S)
                self._stand_setzen(ZUSTAND_LAEUFT)     # sonst stünde bis zum Ende der Entität „wartet“

    @staticmethod
    def _bearbeitet(z: dict) -> int:
        """Entitäten, für die lzs gelesen wurde (fertig oder ohne Daten) – ohne die übersprungenen."""
        return z.get("entitaeten_fertig", 0) + z.get("entitaeten_ohne_daten", 0)

    def _gescheitert(self, eid: str, err: Exception) -> None:
        """Entität auslassen und melden. Scheitern EXPORT_FEHLER_FOLGE nacheinander, liegt es nicht an
        ihnen – dann endet der Lauf mit Fehler."""
        self._fehler_folge += 1
        self._letzter_fehler = err
        if self._fehler_folge >= EXPORT_FEHLER_FOLGE:
            raise err
        self._teil_buchen(eid)
        self.plan["zaehler"]["entitaeten_fehler"] = self.plan["zaehler"].get("entitaeten_fehler", 0) + 1
        self._protokoll(eid, "fehler", f"Entität ausgelassen: {type(err).__name__}: {err}")
        _LOGGER.error("Export: %s ausgelassen wegen Fehler", eid, exc_info=err)

    # ------------------------------------------------------------ lzs lesen

    async def _erster(self, eid: str, bis: datetime) -> datetime | None:
        """Beginn der Daten einer Entität in lzs (volle Stunde): Tageswerte jahresweise rückwärts,
        bis EXPORT_SUCHE_JAHRE_LEER Jahre in Folge leer sind."""
        erster = None
        leer = 0
        b = bis
        for _ in range(EXPORT_SUCHE_JAHRE_MAX):
            a = b - timedelta(days=366)
            tage = [z for z, w, t, status in await self.db.werte(eid, a, b, "tag")
                    if w is not None or t is not None]
            if tage:
                erster = min(tage)
                leer = 0
            else:
                leer += 1
                if leer >= EXPORT_SUCHE_JAHRE_LEER:
                    break
            b = a
            await asyncio.sleep(EXPORT_PAUSE_S)
        if erster is None:
            return None
        return stunde_ab(dt_util.as_utc(erster))

    async def _stunden(self, eid: str, von: datetime, bis: datetime) -> list[Stunde]:
        aus: list[Stunde] = []
        for a, b in fenster(von, bis, timedelta(days=EXPORT_FENSTER_TAGE)):
            for zeit, wert, _text, status in await self.db.werte(eid, a, b, "60"):
                zeit = dt_util.as_utc(zeit)
                if a <= zeit < b:
                    aus.append(Stunde(zeit, wert, status))
            await asyncio.sleep(EXPORT_PAUSE_S)
        return aus

    async def _roh_ab(self) -> datetime:
        """Ab wann die Rohdaten in lzs sicher noch vollständig sind (volle Stunde).

        Für alle Entitäten dieselbe Grenze – höchstens alle paar Minuten gelesen."""
        jetzt = dt_util.utcnow()
        if self._roh_grenze is not None and timedelta(0) <= jetzt - self._roh_grenze[0] <= timedelta(minutes=EXPORT_LUECKEN_ALTER_MIN):
            return self._roh_grenze[1]
        start_neu = geloescht = None
        try:
            start_neu, geloescht = await self.db.import_grenzen()
        except AttributeError:
            pass
        if geloescht is None:
            # ohne SQL 016 unbekannt: Rohdaten werden frühestens nach ROHDATEN_MIN_TAGE ganzen UTC-Tagen gelöscht
            geloescht = (jetzt - timedelta(days=ROHDATEN_MIN_TAGE)).replace(hour=0, minute=0, second=0, microsecond=0)
            geloescht += timedelta(days=1)
        ab = dt_util.as_utc(geloescht)
        if start_neu is not None:
            ab = max(ab, dt_util.as_utc(start_neu))
        self._roh_grenze = (jetzt, stunde_auf(ab))
        return self._roh_grenze[1]

    async def _datenluecken(self, roh_ab: datetime) -> list[tuple[datetime, datetime]]:
        """Datenlücken seit roh_ab, für alle Entitäten dieselben – höchstens alle paar Minuten gelesen."""
        jetzt = dt_util.utcnow()
        if self._luecken is None or self._luecken[0] != roh_ab or jetzt - self._luecken[1] > timedelta(minutes=EXPORT_LUECKEN_ALTER_MIN):
            liste = [(dt_util.as_utc(a), dt_util.as_utc(b)) for a, b in await self.db.datenluecken(roh_ab, jetzt)]
            self._luecken = (roh_ab, jetzt, liste)
        return self._luecken[2]

    async def _rohzeilen(self, eid: str, a: datetime, b: datetime) -> list[tuple]:
        punkte = [(dt_util.as_utc(z), w, t, st) for z, w, t, st in await self.db.werte(eid, a, b, "roh")]
        punkte.sort(key=lambda p: p[0])
        return punkte

    async def _naechste_rohzeile(self, eid: str, ab: datetime, luecke_bis: datetime) -> tuple | None:
        """Erste Rohzeile ab diesem Zeitpunkt nach einer Datenlücke (oder None, wenn seither keine kam).
        Reicht die Lücke über "ab" hinaus, stellt werte() ihr an den Anfang jeder Abfrage eine eigene Zeile – die
        zählt nicht."""
        for a, b in fenster(ab, dt_util.utcnow(), timedelta(hours=EXPORT_ROH_FENSTER_H)):
            for p in await self._rohzeilen(eid, a, b):
                if p[0] >= ab and not (p[3] == STATUS_KEINE_DATEN and p[0] < luecke_bis):
                    return p
            await asyncio.sleep(EXPORT_PAUSE_S)
        return None

    async def _messwert_roh(self, eid: str, stunden: list[datetime], mit_wert: list[datetime],
                            ) -> tuple[dict[datetime, tuple[float, float]], dict[datetime, float]]:
        """(Minimum/Maximum, Mittel) dieser Stunden aus den Rohdaten, soweit die noch vollständig da sind.

        mit_wert: alle Stunden, in denen ein Wert kam. War der Sensor vor der ersten Stunde länger still, liegt
        der Wert, der zu ihrem Beginn galt, vor dem Vorlauf von einer Stunde – ohne ihn gäbe es für sie nichts.
        """
        if not stunden:
            return {}, {}
        roh_ab = await self._roh_ab()
        noetig = sorted(h for h in stunden if h - STUNDE >= roh_ab)
        if not noetig:
            return {}, {}
        luecken = await self._datenluecken(roh_ab)
        aus: dict[datetime, tuple[float, float]] = {}
        mittel: dict[datetime, float] = {}
        for von, bis in rohstrecken(noetig, mit_wert, roh_ab, timedelta(hours=EXPORT_ROH_FENSTER_H)):
            lauf = RohLauf(luecken)
            for a, b in fenster(von, bis, timedelta(hours=EXPORT_ROH_FENSTER_H)):
                punkte = await self._rohzeilen(eid, a, b)
                luecke_bis = lauf.offene_luecke(punkte)
                naechste = await self._naechste_rohzeile(eid, b, luecke_bis) if luecke_bis is not None else None
                aus.update(lauf.stunden(punkte, a, b, naechste))
                await asyncio.sleep(EXPORT_PAUSE_S)
            mittel.update(lauf.mittel)
        gesucht = set(noetig)
        return ({h: mm for h, mm in aus.items() if h in gesucht},
                {h: w for h, w in mittel.items() if h in gesucht})

    async def _zuwachs(self, eid: str, stunden: list[datetime], steigend: bool, vorher: datetime | None = None,
                       ) -> tuple[dict[datetime, tuple[float, float, float]], int]:
        """Zähler – genauer Zuwachs je Stunde aus den Rohdaten, soweit die noch vollständig da sind
        (siehe RohZuwachs). Die Rohdaten werden ab EXPORT_ROH_VORLAUF_H Stunden vor der ersten Stunde gelesen,
        damit der Stand zu deren Beginn bekannt ist.
        Dazu die Zahl der Sprünge auf nahe 0 in diesen Stunden (Rücksetzungen eines total-Zählers).
        Alle Stunden dazwischen kommen mit zurück – über Stunden ohne neuen Wert hinweg braucht plan_summe
        die ganze Kette. vorher: Stunde des Stands davor – nach langer Ruhe liegt sie vor dem festen Vorlauf."""
        if not stunden:
            return {}, 0
        roh_ab = await self._roh_ab()
        noetig = sorted(h for h in stunden if h >= roh_ab)
        if not noetig:
            return {}, 0
        von = noetig[0] - EXPORT_ROH_VORLAUF_H * STUNDE
        if vorher is not None and vorher >= roh_ab:
            von = min(von, vorher)
        von = max(roh_ab, von)
        bis = noetig[-1] + STUNDE
        lauf = RohZuwachs(steigend)
        aus: dict[datetime, tuple[float, float, float]] = {}
        for a, b in fenster(von, bis, timedelta(hours=EXPORT_ROH_FENSTER_H)):
            punkte = await self._rohzeilen(eid, a, b)
            aus.update(lauf.stunden(punkte, a, b))
            await asyncio.sleep(EXPORT_PAUSE_S)
        return aus, sum(n for h, n in lauf.auf_null.items() if h >= noetig[0])

    # ------------------------------------------------------------ Rechnen und Schreiben

    async def _rechnen(self, inst, eid: str, e: Einordnung, m: tuple[int, dict] | None, von: datetime | None,
                       bis: datetime, angaben: dict):
        """Plan für eine Entität: (Plan, vorhandene Zeilen, Beginn) – oder None, wenn lzs gar nichts hat.

        Gibt es Stunden, aber keine brauchbare (nur Lücken oder nur Stunden ohne neuen Wert), kommt ein
        leerer Plan mit ohne_daten und seinen Zählern zurück – sonst gingen die Zähler verloren.
        """
        q = self._quelle(eid, angaben)
        paar = q != eid
        if von is None:
            von = await self._erster(q, bis)
        if von is None or von >= bis:
            return None
        stunden = alle = await self._stunden(q, von, bis)
        nachlauf = unveraendert = 0
        if not angaben.get("unveraendert", False):
            stunden, unveraendert = ohne_unveraenderte(stunden)
        elif paar or self.hass.states.get(eid) is None:
            # Entität gibt es in HA nicht mehr: nicht den zuletzt bekannten Wert bis heute fortschreiben. Ebenso, wenn
            # eine andere sie ablöst: Danach zählt nur noch die neue.
            stunden, nachlauf = ohne_nachlauf(stunden)
        if not any(brauchbar(s) for s in stunden):
            leer = Plan(luecken=len(stunden), unveraendert=unveraendert, nachlauf=nachlauf, ohne_daten=True)
            return leer, {}, von
        if m is not None:
            vorhanden, vor, nach = await inst.async_add_executor_job(_rec_zeilen, self.hass, m[0], von, bis)
        else:
            vorhanden, vor, nach = {}, None, None
        modus = angaben["modus"]
        if e.art == ART_SUMME:
            # Führt HA diese Statistik selbst weiter (Entität mit Zähler-state_class)? Dann nur mit
            # Anschluss an eine HA-Zeile danach schreiben (siehe plan_summe, offenes_ende).
            # Eine gerade nicht verfügbare Entität trägt keine Attribute: vorsichtshalber wie fortgeführt.
            zustand = self.hass.states.get(eid)
            fortgefuehrt = zustand is not None and (
                zustand.attributes.get("state_class") in ("total", "total_increasing")
                or (zustand.attributes.get("state_class") is None and zustand.state in ("unavailable", "unknown")))
            erzwungen = angaben["bei_abweichung"] == ABWEICHUNG_SCHREIBEN
            noetig, vorher = rohstunden([s.zeit for s in stunden if brauchbar(s)], vorhanden, modus, vor, nach)
            zuwachs, roh_auf_null = await self._zuwachs(q, noetig, e.steigend, vorher)
            staende = await self._staende(q, e.steigend, alle, stunden, vorhanden, vor, nach, von, bis, zuwachs,
                                          angaben) if paar else None
            pl = plan_summe(stunden, vorhanden, modus, steigend=e.steigend, vor=vor, nach=nach,
                            bei_abweichung=angaben["bei_abweichung"],
                            offenes_ende=not fortgefuehrt or erzwungen, unsicher_erlaubt=erzwungen,
                            zuwachs=zuwachs, roh_auf_null=roh_auf_null, staende=staende)
        else:
            minmax, mittel = {}, {}
            if angaben.get("minmax", True):
                mit_wert = [s.zeit for s in stunden if brauchbar(s) and s.status == STATUS_WERT]
                noetig = [h for h in mit_wert if modus == MODUS_UEBERSCHREIBEN or h not in vorhanden]
                minmax, mittel = await self._messwert_roh(q, noetig, mit_wert)
            pl = plan_mittel(stunden, vorhanden, modus, minmax, mittel, fremd=paar)
        pl.nachlauf = nachlauf
        pl.unveraendert = unveraendert
        return pl, vorhanden, von

    async def _staende(self, q: str, steigend: bool, alle: list[Stunde], stunden: list[Stunde],
                       vorhanden: dict[datetime, Vorhanden], vor: Vorhanden | None,
                       nach: tuple[datetime, Vorhanden] | None, von: datetime, bis: datetime, zuwachs: dict,
                       angaben: dict) -> Staende:
        """Stände der Quelle an den HA-Zeilen des Ziels (siehe paar_logik.staende_rechnen).

        Dazu wird die Quelle bis zur HA-Zeile davor und bis zu der danach gelesen. Läuft sie dort noch, verbindet ihr
        eigener Zuwachs beide Zähler genau."""
        modus = angaben["modus"]

        def gut(s: Stunde) -> bool:
            return brauchbar(s) and not (steigend and s.wert < 0)

        lz = {s.zeit for s in stunden if gut(s)}
        schreiben = {t for t in lz if modus == MODUS_UEBERSCHREIBEN or t not in vorhanden}
        anker = [(t, float(v.state), float(v.sum)) for t, v in sorted(vorhanden.items())
                 if v.anker and not (modus == MODUS_UEBERSCHREIBEN and t in lz)]
        reihe = list(alle)
        if vor is not None and vor.anker and vor.zeit is not None and schreiben:
            anker.insert(0, (vor.zeit, float(vor.state), float(vor.sum)))
            reihe = await self._stunden(q, vor.zeit, von) + reihe
        zusatz: dict[datetime, float] = {}
        if nach is not None and nach[1].anker and schreiben:
            t_n = nach[0]
            anker.append((t_n, float(nach[1].state), float(nach[1].sum)))
            jetzt = dt_util.utcnow()
            for a, b in fenster(bis, stunde_auf(jetzt), timedelta(days=EXPORT_FENSTER_TAGE)):
                teil = await self._stunden(q, a, b)
                reihe += teil
                if any(s.zeit >= t_n and s.status == STATUS_WERT and gut(s) for s in teil):
                    break       # Die Quelle lebte dort noch – mehr braucht es nicht
            if nach[1].kurz:
                # Kurzzeit-Zeile (5 Minuten): Stand der Quelle an ihrem Ende, wenn sie danach noch einen Wert hatte
                h, ende = stunde_ab(t_n), t_n + timedelta(minutes=5)
                roh = [p for p in await self._rohzeilen(q, h, jetzt) if p[3] == STATUS_WERT and _zahl(p[1])]
                if any(p[0] >= ende for p in roh):
                    davor = [float(p[1]) for p in roh if p[0] < ende] or [
                        float(s.wert) for s in reihe if s.zeit < h and gut(s)]
                    if davor:
                        zusatz[t_n] = davor[-1]
        # Bis zum letzten echten Wert ist der Stand der Quelle bekannt, danach führt lzs ihn nur noch weiter
        letzte = max((s.zeit for s in reihe if s.status == STATUS_WERT and gut(s)), default=None)
        bekannt = {s.zeit: float(s.wert) for s in reihe if gut(s) and letzte is not None and s.zeit <= letzte}
        for t, w in zusatz.items():
            # Stand am Ende der Kurzzeit-Zeile; der am Ende dieser Stunde liegt schon dahinter
            bekannt = {h: x for h, x in bekannt.items() if h + STUNDE <= t} | {t: w}
            letzte = t + STUNDE
        return staende_rechnen(bekannt, letzte, schreiben, anker, steigend=steigend, uebergang=angaben["uebergang"],
                               delta=delta, zuwachs=zuwachs,
                               kurz=nach[0] if nach is not None and nach[1].kurz else None)

    async def _entitaet(self, inst, eid: str) -> bool:
        """Eine Entität exportieren. Rückgabe: Wurde lzs gelesen (False: nur eingeordnet und übersprungen)?"""
        pl_ = self.plan
        z = pl_["zaehler"]
        self._teil_buchen(eid)    # Rest eines unterbrochenen Versuchs dieser Entität
        q = self._quelle(eid, pl_["angaben"])
        if eid.split(".", 1)[0] in STATISTIK_DOMAINS:
            await self._logbuch_abwarten(eid)
        e, m = (await self._einordnen(inst, [eid], pl_["angaben"]))[eid]
        if q != eid and e.art == ART_SUMME and not self._logbuch_bereit():
            # Nur bei Zählern: Wie die Quelle zurückspringen darf, weiß vielleicht nur noch das Logbuch
            await self._logbuch_abwarten(q)
            e, m = (await self._einordnen(inst, [eid], pl_["angaben"]))[eid]
        if e.art is None:
            if e.kein_ziel:
                z["nicht_statistikfaehig"] += 1
                return False
            self._uebersprungen(eid, e.grund)
            return False
        erg = await self._rechnen(inst, eid, e, m, _dt(pl_["von"]), _dt(pl_["bis"]), pl_["angaben"])
        if erg is None:
            z["entitaeten_ohne_daten"] += 1
            return True
        pl, vorhanden, _von = erg
        if pl.ohne_daten:
            self._zaehlen(z, pl, 0)
            z["entitaeten_ohne_daten"] += 1
            return True
        for a in pl.abweichungen:
            self._protokoll(eid, "abweichung", _abweichung_text(a), **self._abweichung_json(eid, a))
        if pl.unsicher:
            self._protokoll(eid, "unsicher", _unsicher_text(pl), grund=pl.unsicher_grund,
                            ruecksprunge=pl.ruecksprunge)
        elif pl.unklar is not None:
            self._protokoll(eid, "uebergang", self._naht_text(pl, q, eid, e.einheit), **pl.unklar.als_dict())
        if pl.ohne_anschluss:
            self._protokoll(eid, "ohne_anschluss", _ohne_anschluss_text(pl.ohne_anschluss), stunden=pl.ohne_anschluss)
        if pl.zeilen:
            meta = dict(m[1]) if m is not None else _meta_neu(eid, e.art, e.einheit, e.device_class)
            await self._schreiben(inst, eid, meta, m, pl.zeilen, vorhanden)
            await self._nachpruefen(inst, eid, pl.zeilen)
            pl_["teil"] = None
            if m is None:
                z["statistik_neu"] += 1
                z["statistik_aus_logbuch"] += e.quelle == QUELLE_LOGBUCH
                z["statistik_nach_vorgabe"] += e.quelle == QUELLE_VORGABE
            if e.hinweis:
                # erst nach dem bestätigten Schreiben – sonst stünde „angelegt“ auch ohne eine Stunde
                self._protokoll(eid, "hinweis", e.hinweis)
            if q != eid:
                self._protokoll(eid, "herkunft", f"{len(pl.zeilen)} Stunden aus {q} (lzs) übernommen, "
                                f"{dt_util.as_local(pl.zeilen[0]['start']):%d.%m.%Y %H:%M} bis "
                                f"{dt_util.as_local(pl.zeilen[-1]['start'] + STUNDE):%d.%m.%Y %H:%M}", quelle=q,
                                stunden=len(pl.zeilen), uebergang=[n.als_dict() for n in pl.naehte])
            if pl.beginn_negativ is not None:
                self._protokoll(eid, "beginn", _beginn_text(pl.beginn_negativ), summe=pl.beginn_negativ)
        self._zaehlen(z, pl, len(pl.zeilen) - pl.ueberschrieben)
        z["entitaeten_fertig"] += 1
        return True

    async def _vorab_pruefen(self, inst, eid: str, m: tuple[int, dict] | None, teil: list[dict],
                             vorhanden: dict[datetime, Vorhanden], erster: bool) -> None:
        """Vor jedem Schreibblock nachsehen, ob die HA-Statistik noch so aussieht wie beim
        Planen. Sonst könnte ein anderer Schreiber (HA beim Nachholen nach einem Neustart, ein zweiter Import)
        zwischen Lesen und Schreiben eine Stunde anlegen – im Modus „fehlende“ würde sie dann überschrieben,
        ohne Sicherung. Das verkleinert das Zeitfenster auf die Dauer eines Blocks; ganz schließen lässt es sich
        nur im Recorder selbst. Abweichung -> NeuPlanen."""
        jetzt_m = (await inst.async_add_executor_job(_rec_meta, self.hass, [eid])).get(eid)
        if m is not None:
            if jetzt_m is None or jetzt_m[0] != m[0] or _meta_kurz(jetzt_m[1]) != _meta_kurz(m[1]):
                raise NeuPlanen("Metadaten der Statistik geändert")
        elif erster:
            if jetzt_m is not None:
                raise NeuPlanen("Statistik inzwischen von anderer Seite angelegt")
            return
        elif jetzt_m is None:
            raise NeuPlanen("eben angelegte Statistik nicht mehr vorhanden")
        von, bis = teil[0]["start"], teil[-1]["start"] + STUNDE
        jetzt, _vor, _nach = await inst.async_add_executor_job(_rec_zeilen, self.hass, jetzt_m[0], von, bis)
        for r in teil:
            a, b = vorhanden.get(r["start"]), jetzt.get(r["start"])
            if (a is None) != (b is None) or (a is not None and not _gleiche_zeile(a, b)):
                raise NeuPlanen(f"Stunde {r['start']:%d.%m.%Y %H:%M} UTC hat sich in HA geändert")

    async def _schreiben(self, inst, eid: str, meta: dict, m: tuple[int, dict] | None, zeilen: list[dict],
                         vorhanden: dict[datetime, Vorhanden]) -> None:
        """Zeilen über den Recorder schreiben, in Blöcken. Beim Überschreiben bleiben Felder, die der Export
        nicht setzt (z. B. das Mittel bei einem Zähler, last_reset), wie sie waren.

        Vor jedem Block prüfen, ob HA noch so aussieht wie geplant (_vorab_pruefen), und erst dann die
        alten Werte dieses Blocks sichern. Nach jedem vom Recorder abgearbeiteten Block den Teilfortschritt
        festhalten (teil) – bei einem Abbruch steht dann da, was schon geschrieben ist."""
        from homeassistant.components.recorder.statistics import async_import_statistics  # noqa: PLC0415

        pl_ = self.plan
        for i, teil in enumerate(_gruppen(zeilen, EXPORT_SCHREIB_MAX)):
            await self._vorab_pruefen(inst, eid, m, teil, vorhanden, erster=i == 0)
            alt = {r["start"]: vorhanden[r["start"]] for r in teil if r["start"] in vorhanden}
            if alt and pl_.get("sicherung"):
                await self.hass.async_add_executor_job(_sichern, pl_["sicherung"], [
                    {"statistic_id": eid, "start": t.isoformat(),
                     **{f: getattr(v, f) for f in _FELDER}, "last_reset": _iso(v.last_reset)}
                    for t, v in sorted(alt.items())])
            fertig = []
            for r in teil:
                v = alt.get(r["start"])
                zeile = {}
                if v is not None:
                    zeile = {f: getattr(v, f) for f in _FELDER if getattr(v, f) is not None}
                    if v.last_reset is not None:
                        zeile["last_reset"] = v.last_reset
                zeile.update(r)
                fertig.append(zeile)
            async_import_statistics(self.hass, dict(meta), fertig)
            # Ab hier steht der Block in der Warteschlange des Recorders und wird geschrieben, auch wenn der
            # Lauf jetzt abbricht – deshalb schon vor dem Abwarten als Teilfortschritt festhalten
            t = pl_.get("teil")
            if not t or t.get("entitaet") != eid:
                t = pl_["teil"] = {"entitaet": eid, "stunden": 0, "neu": m is None}
            t["stunden"] += len(teil)
            await self._sofort_speichern()
            await self._recorder_abwarten(inst)
            await asyncio.sleep(EXPORT_PAUSE_S)

    async def _recorder_abwarten(self, inst) -> None:
        """Warten, bis der Recorder alles bis hierher Eingereihte abgearbeitet hat.

        Der Recorder arbeitet seine Aufträge der Reihe nach in einem eigenen Thread ab. Ein Auftrag mit
        Rückmeldung, hinter den Schreibauftrag gestellt, meldet sich also erst, wenn der geschrieben ist.
        Recorder.async_block_till_done() reicht dafür nicht: Es kehrt sofort zurück, sobald die
        Warteschlange leer ist – auch wenn der Recorder den letzten Auftrag gerade erst herausgenommen
        hat und noch daran schreibt. Gelingt das Einreihen nicht (anderer Aufbau in einer künftigen
        HA-Fassung), fängt das Nachlesen mit seinen Wiederholungen die Wartezeit auf.
        """
        try:
            from homeassistant.components.recorder.tasks import SynchronizeTask  # noqa: PLC0415

            fertig: asyncio.Future = self.hass.loop.create_future()
            inst.queue_task(SynchronizeTask(fertig))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Export: Rückmeldung des Recorders nicht verfügbar (%s) – es wird nachgelesen", err)
            await inst.async_block_till_done()
            return
        try:
            await asyncio.wait_for(fertig, EXPORT_SCHREIB_WARTEN_S)
        except TimeoutError as err:
            raise TimeoutError(f"Recorder hat den Schreibauftrag nach {EXPORT_SCHREIB_WARTEN_S} s nicht "
                               "abgearbeitet") from err

    async def _nachpruefen(self, inst, eid: str, zeilen: list[dict]) -> None:
        """Nachlesen: Steht jede geschriebene Stunde mit ihren Werten in der HA-Statistik?

        Fehlt etwas (Statistik oder Stunde), ist das Pruefungsfehler – der Versuch wird wiederholt.
        Steht ein anderer Wert da, ist das ein Konflikt und wird nicht wiederholt (ein
        neuer Versuch hielte den fremden Wert für vorhanden und meldete „fertig“). Ein ausdrücklich leer
        geschriebenes Feld (Minimum/Maximum ohne Rohdaten) muss auch leer sein.
        """
        m = None
        for versuch in range(EXPORT_NACHLESEN_VERSUCHE):
            m = (await inst.async_add_executor_job(_rec_meta, self.hass, [eid])).get(eid)
            if m is not None:
                break
            await asyncio.sleep(EXPORT_NACHLESEN_S)
        if m is None:
            raise Pruefungsfehler(f"{eid}: Statistik nach dem Schreiben nicht vorhanden")
        von, bis = zeilen[0]["start"], zeilen[-1]["start"] + STUNDE
        da: dict = {}
        for versuch in range(EXPORT_NACHLESEN_VERSUCHE):
            da, _vor, _nach = await inst.async_add_executor_job(_rec_zeilen, self.hass, m[0], von, bis)
            if all(r["start"] in da for r in zeilen):
                break
            # noch nicht alles da: Der Recorder schreibt in seinem eigenen Thread – kurz warten
            await asyncio.sleep(EXPORT_NACHLESEN_S)
        for r in zeilen:
            if r["start"] not in da:
                raise Pruefungsfehler(f"{eid}: Stunde {r['start']:%d.%m.%Y %H:%M} UTC fehlt nach dem Schreiben")
        anders = []
        for r in zeilen:
            v = da[r["start"]]
            for f in _FELDER:
                if f not in r:
                    continue
                soll, ist = r[f], getattr(v, f)
                ok = ist is None if soll is None else (ist is not None and nah(ist, soll))
                if not ok:
                    anders.append((r["start"], f, ist, soll))
        if anders:
            t, f, ist, soll = anders[0]
            raise Konflikt(f"Nach dem Schreiben steht in HA etwas anderes: Stunde {t:%d.%m.%Y %H:%M} UTC, {f} "
                           f"{ist} statt {soll} ({len({a[0] for a in anders})} Stunden betroffen). Nicht erneut "
                           "geschrieben – schreibt noch jemand anderes in diese Statistik?",
                           stunden=len({a[0] for a in anders}), erste=t.isoformat())


def angaben_pruefen(daten: dict) -> dict:
    """Dienst-Angaben vereinheitlichen (Listen, Zeiten in UTC, Vorgaben)."""
    def liste(x) -> list[str]:
        if not x:
            return []
        if isinstance(x, str):
            x = [x]
        return [str(e).strip().lower() for e in x if str(e).strip()]

    modus = daten.get("modus", MODUS_FEHLENDE)
    if modus not in SCHREIBMODI:
        raise ValueError(f"Unbekannter Schreibmodus {modus!r}, erlaubt: {', '.join(SCHREIBMODI)}")
    abw = daten.get("bei_abweichung", ABWEICHUNG_UEBERSPRINGEN)
    if abw not in ABWEICHUNGEN:
        raise ValueError(f"Unbekannte Angabe bei_abweichung {abw!r}, erlaubt: {', '.join(ABWEICHUNGEN)}")
    vorgabe = daten.get("art_unbekannt", VORGABE_UEBERSPRINGEN)
    if vorgabe not in VORGABEN:
        raise ValueError(f"Unbekannte Angabe art_unbekannt {vorgabe!r}, erlaubt: {', '.join(VORGABEN)}")
    einzeln = paar_angaben(daten, daten.get("filter", FILTER_REGELN), liste(daten.get("auswahl")),
                           liste(daten.get("ausschluss")))
    if vorgabe != VORGABE_UEBERSPRINGEN and not einzeln and (
            daten.get("filter", FILTER_REGELN) != FILTER_NUR_AUSWAHL or not liste(daten.get("auswahl"))):
        # Eine Art von Hand vorgeben heißt: für genau diese Entitäten – nie pauschal für alles im Register
        raise ValueError("art_unbekannt gilt nur für eine ausdrückliche Auswahl: filter nur_auswahl und die "
                         "Entitäten unter auswahl angeben")
    if vorgabe != VORGABE_UEBERSPRINGEN and any("*" in e for e in liste(daten.get("auswahl"))):
        raise ValueError("art_unbekannt gilt nur für einzeln genannte Entitäten – keine Muster mit * in auswahl")
    return {
        "zeitraum": daten.get("zeitraum", "alles"),
        "von": zeitpunkt(daten.get("von")),
        "bis": zeitpunkt(daten.get("bis")),
        "filter": daten.get("filter", FILTER_REGELN),
        "auswahl": liste(daten.get("auswahl")),
        "ausschluss": liste(daten.get("ausschluss")),
        "modus": modus,
        "bei_abweichung": abw,
        "minmax": bool(daten.get("minmax", True)),
        "unveraendert": bool(daten.get("unveraendert", False)),
        "neu_anlegen": bool(daten.get("neu_anlegen", True)),
        "art_unbekannt": vorgabe,
        **einzeln,
    }
