"""Import aus dem HA-Recorder (0.1.45): Zustände und Langzeitstatistik nachträglich nach lzs.

Ablauf (Logik und Zonen siehe einlesen_logik.py):
  vorschau  plant den Import und zählt, ohne etwas zu schreiben
  starten   plant, speichert den Plan und arbeitet ihn im Hintergrund in Häppchen ab
            (Entitäten in Gruppen, Zeit in Fenstern, kurze Pause dazwischen)
  abbrechen beendet den Lauf; was geschrieben ist, bleibt

Sicherheit:
  - Rohzone: nur über das normale Lieferprotokoll (Kontrollsummen, feste Lieferungs-ID je
    Fenster), vorher Abgleich mit dem, was lzs schon hat oder noch liefern wird
    (Puffer, Warteschlange, Quarantäne) – nichts doppelt.
  - Archivzone: nur ganze Stunden vor start_neu, nur neue Stunden (SQL 016).
  - Gesperrte Zone: nie (die Stufen dort sind aus gelöschten Rohdaten gebildet).
  - Nach einem HA-Neustart läuft ein unterbrochener Import an seinem Stand weiter; Rohfenster,
    die inzwischen zu alt geworden sind, werden übersprungen (nie in die gesperrte Zone).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
from datetime import UTC, datetime, timedelta
import logging
import uuid

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ART_LETZTER,
    BOOL_DOMAINS,
    DOMAIN,
    IMPORT_HALBIEREN_MAX_AUFRUFE,
    IMPORT_ARCHIV_FENSTER_H,
    IMPORT_GRUPPE,
    IMPORT_LIEFERUNG_MAX,
    IMPORT_PAUSE_S,
    IMPORT_ROH_FENSTER_H,
    IMPORT_ROH_MAX_TAGE,
    IMPORT_ROH_TAGE,
    IMPORT_SPEICHERN_S,
    IMPORT_STATISTIK_FENSTER_TAGE,
    IMPORT_WARTEN_S,
    LAUF_ENDE_S,
    MODE_NULL,
    OPT_IGNORE_ATTR_ONLY,
    OPT_STARTSPERRE,
    SIGNAL_STATS,
)
from .db import Lieferung, Zurueckgespielt, ist_datenfehler
from .einlesen_logik import (
    FILTER_REGELN,
    QUELLE_AUTO,
    QUELLE_STATISTIK,
    QUELLE_ZUSTAENDE,
    ZONE_ARCHIV,
    ZONE_GESPERRT,
    ZONE_ROH,
    Punkt,
    Strom,
    auswaehlen,
    fehler_abschliessen,
    fenster,
    passt,
    merken,
    schon_da,
    statistik_stunde,
    stunde_auf,
    stunden,
    verarbeiten,
    zeitraum,
    zonen,
)
from .einlesen_paar import PaarTeil
from .logik import attribute_json, fehler_code, fehler_entitaet, ist_fehler_entitaet, plan_pruefen, wert_aufteilen
from .paar_logik import ist_paar, paar_angaben

_LOGGER = logging.getLogger(__name__)

_NS = uuid.UUID("2b7e64d1-4c0a-4f53-8e21-9d6a0c5f1e45")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_US = timedelta(microseconds=1)
# Abgleich-Toleranz an den Fenstergrenzen (siehe ABGLEICH_TOLERANZ_US)
_RAND = timedelta(milliseconds=2)

ZAEHLER = ("roh_zeilen", "fehler_zeilen", "archiv_stunden", "schon_da", "archiv_schon_da", "verworfen_datenfehler",
           "verworfen_ungueltig", "verworfen_start", "gesperrt", "nachgeholt", "nur_attribute",
           "zu_alt_uebersprungen", "fenster",
           # 0.1.62, in eine andere Entität: kein Platz, weil das Ziel dort eigene Werte hat; Lücken im Archiv
           "ziel_belegt", "luecken")

ZUSTAND_BEREIT = "bereit"
ZUSTAND_LAEUFT = "laeuft"
ZUSTAND_WARTET = "wartet"
ZUSTAND_FERTIG = "fertig"
ZUSTAND_ABGEBROCHEN = "abgebrochen"
ZUSTAND_FEHLER = "fehler"


IMPORT_VERSUCHE = 5   # andere als Verbindungsfehler: so oft je Fenster, dann Abbruch mit Fehler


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


def _ohne_recorder_text(eids: list[str], belegt: bool = True) -> str:
    """belegt: alle stehen im Ausschluss-Filter des Recorders. Sonst (0.1.52) nur, was sich zeigt: kein Zustand."""
    bsp = ", ".join(eids[:3]) + (" …" if len(eids) > 3 else "")
    if belegt:
        return (f"{len(eids)} Entität(en) zeichnet der Recorder nicht auf ({bsp}): Für sie kann der Import nichts "
                "nachholen – lzs ist dort die einzige Quelle")
    return (f"{len(eids)} Entität(en) ohne Zustand im Recorder ({bsp}; dort ausgeschlossen oder nie "
            "aufgezeichnet): Für sie kann der Import nichts nachholen – lzs ist dort die einzige Quelle")


def _us(t: datetime) -> int:
    return (t - _EPOCH) // _US


def _zeit(x) -> datetime:
    """Zeitpunkt aus dem Recorder (datetime oder Sekunden als Zahl) als UTC-datetime."""
    if isinstance(x, datetime):
        return dt_util.as_utc(x)
    return datetime.fromtimestamp(float(x), UTC)


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t is not None else None


def _dt(s: str | None) -> datetime | None:
    return dt_util.as_utc(datetime.fromisoformat(s)) if s else None


def _gruppen(liste: list, n: int) -> list[list]:
    return [liste[i:i + n] for i in range(0, len(liste), n)]


def _strom_json(s: Strom) -> list:
    w = s.fehler_wartet
    return [s.zustand, s.gueltig, s.attr_hash.hex() if s.attr_hash else None, s.fehler_code,
            [w[0], w[1].isoformat(), w[2]] if w else None, s.sperre_offen, _iso(s.werte_gesperrt_ab),
            _iso(s.fehler_unterdrueckt_ab), _iso(s.fehler_zeit)]


def _strom_aus(d: list) -> Strom:
    w = d[4]
    d = list(d) + [False, None, None, None][max(0, len(d) - 5):]
    return Strom(zustand=d[0], gueltig=d[1], attr_hash=bytes.fromhex(d[2]) if d[2] else None,
                 fehler_code=d[3], fehler_wartet=(w[0], _dt(w[1]), w[2]) if w else None,
                 sperre_offen=bool(d[5]), werte_gesperrt_ab=_dt(d[6]), fehler_unterdrueckt_ab=_dt(d[7]),
                 fehler_zeit=_dt(d[8]))


# ------------------------------------------------------------------ Recorder (Executor)

def _rec_uebersicht(hass: HomeAssistant, mit_statistik: bool) -> dict:
    """Was der Recorder kennt: Entitäten, ältester Zustand, Statistik-IDs mit Einheit/Summe."""
    from homeassistant.components.recorder.db_schema import (  # noqa: PLC0415
        States,
        StatesMeta,
        Statistics,
        StatisticsMeta,
    )
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415
    from sqlalchemy import func, select  # noqa: PLC0415

    aus: dict = {"entitaeten": [], "aeltester_zustand": None, "statistik": {}, "aeltester_statistik": None}
    with session_scope(hass=hass, read_only=True) as s:
        ts = s.execute(select(func.min(States.last_updated_ts))).scalar()
        aus["aeltester_zustand"] = _zeit(ts) if ts is not None else None
        aus["entitaeten"] = [r[0] for r in s.execute(select(StatesMeta.entity_id)) if r[0]]
        if mit_statistik:
            for sid, einheit, summe in s.execute(select(StatisticsMeta.statistic_id,
                                                        StatisticsMeta.unit_of_measurement,
                                                        StatisticsMeta.has_sum)
                                                 .where(StatisticsMeta.source == "recorder")):
                aus["statistik"][sid] = (einheit, bool(summe))
            ts = s.execute(select(func.min(Statistics.start_ts))).scalar()
            aus["aeltester_statistik"] = _zeit(ts) if ts is not None else None
    return aus


def _rec_zaehlen(hass: HomeAssistant, eids: list[str], von: datetime, bis: datetime,
                 stat_von: datetime | None, stat_bis: datetime | None) -> tuple[int, int]:
    """(Zustände in [von, bis), Statistik-Stunden in [stat_von, stat_bis)) dieser Entitäten."""
    from homeassistant.components.recorder.db_schema import (  # noqa: PLC0415
        States,
        StatesMeta,
        Statistics,
        StatisticsMeta,
    )
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415
    from sqlalchemy import func, select  # noqa: PLC0415

    zust = stat = 0
    with session_scope(hass=hass, read_only=True) as s:
        for g in _gruppen(eids, 500):
            ids = [r[0] for r in s.execute(select(StatesMeta.metadata_id).where(StatesMeta.entity_id.in_(g)))]
            if ids and von < bis:
                zust += s.execute(select(func.count()).select_from(States).where(
                    States.metadata_id.in_(ids), States.last_updated_ts >= von.timestamp(),
                    States.last_updated_ts < bis.timestamp())).scalar() or 0
            if stat_von is not None and stat_bis is not None and stat_von < stat_bis:
                sids = [r[0] for r in s.execute(select(StatisticsMeta.id).where(StatisticsMeta.statistic_id.in_(g)))]
                if sids:
                    stat += s.execute(select(func.count()).select_from(Statistics).where(
                        Statistics.metadata_id.in_(sids), Statistics.start_ts >= stat_von.timestamp(),
                        Statistics.start_ts < stat_bis.timestamp())).scalar() or 0
    return int(zust), int(stat)


def _rec_mit_zustaenden(hass: HomeAssistant, eids: list[str], bis: datetime) -> set[str]:
    """Entitäten, für die der Recorder vor bis mindestens einen Zustand hat.

    0.1.52: nicht nur im Zeitraum selbst. Der Recorder schreibt nur Änderungen – ein Sensor, der seit vor dem
    Zeitraum unverändert steht, hat darin keine Zeile, sein letzter Zustand von davor gilt aber weiter (der
    Import übernimmt ihn als Startzustand). Vorher galt so ein Sensor als „nicht aufgezeichnet“.
    """
    from homeassistant.components.recorder.db_schema import States, StatesMeta  # noqa: PLC0415
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415
    from sqlalchemy import select  # noqa: PLC0415

    aus: set[str] = set()
    with session_scope(hass=hass, read_only=True) as s:
        for g in _gruppen(eids, 500):
            meta = {r[1]: r[0] for r in s.execute(
                select(StatesMeta.entity_id, StatesMeta.metadata_id).where(StatesMeta.entity_id.in_(g)))}
            if not meta:
                continue
            for (mid,) in s.execute(select(States.metadata_id).where(
                    States.metadata_id.in_(list(meta)),
                    States.last_updated_ts < bis.timestamp()).group_by(States.metadata_id)):
                aus.add(meta[mid])
    return aus


def _rec_laeufe(hass: HomeAssistant, von: datetime, bis: datetime, sperre_s: float) -> list[tuple[str, str]]:
    """Neustarts von HA in [von, bis): Herunterfahren bis "HA gestartet" + Startsperre.

    Wie im Betrieb: lzs verwirft Ungültiges, solange HA herunterfährt (0.1.64), und vom Laden bis Startsperre-Sekunden
    nach dem Start. Steht im Recorder kein Herunterfahren (HA abgestürzt), beginnt die Sperre mit dem Lauf; ohne
    Start-Ereignis wird mit 5 Minuten Hochlaufzeit gerechnet. Zwei Neustarts kurz nacheinander gelten als einer: Am
    Ende der ersten Sperre lief HA da nicht mehr, vorher entstand dort ein Ausfall, den es nicht gab.
    """
    from homeassistant.components.recorder.db_schema import Events, EventTypes, RecorderRuns  # noqa: PLC0415
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415
    from sqlalchemy import func, select  # noqa: PLC0415

    def utc(x: datetime) -> datetime:
        return x.replace(tzinfo=UTC) if x.tzinfo is None else x.astimezone(UTC)

    aus: list[list[datetime]] = []
    ab = von - timedelta(days=1)
    with session_scope(hass=hass, read_only=True) as s:
        # auch der erste Start nach "bis": HA kann davor schon heruntergefahren sein
        starts = sorted(utc(r[0]) for r in s.execute(select(RecorderRuns.start).where(
            RecorderRuns.start >= ab, RecorderRuns.start < bis + timedelta(days=1))))
        davor = s.execute(select(func.max(RecorderRuns.start)).where(RecorderRuns.start < ab)).scalar()
        typen = {n: i for i, n in s.execute(select(EventTypes.event_type_id, EventTypes.event_type).where(
            EventTypes.event_type.in_(("homeassistant_started", "homeassistant_stop"))))}

        def ereignis(name: str, a: datetime, b: datetime, welches) -> datetime | None:
            """Zeitpunkt des ersten (func.min) oder letzten (func.max) solchen Ereignisses in [a, b)."""
            ts = None if name not in typen else s.execute(select(welches(Events.time_fired_ts)).where(
                Events.event_type_id == typen[name], Events.time_fired_ts >= a.timestamp(),
                Events.time_fired_ts < b.timestamp())).scalar()
            return _zeit(ts) if ts is not None else None

        vorher = utc(davor) if davor is not None else None
        for st in starts:
            beendet = ereignis("homeassistant_stop", vorher, st, func.max) if vorher is not None else None
            gestartet = ereignis("homeassistant_started", st, st + timedelta(hours=1), func.min)
            ende = (gestartet or st + timedelta(minutes=5)) + timedelta(seconds=sperre_s)
            if aus and (beendet or st) <= aus[-1][1]:
                aus[-1][1] = max(aus[-1][1], ende)
            else:
                aus.append([beendet or st, ende])
            vorher = st
    return [(a.isoformat(), b.isoformat()) for a, b in aus]


def _rec_zustaende(hass: HomeAssistant, eids: list[str], a: datetime, b: datetime, mit_start: bool,
                   mit_attributen: bool = True) -> dict:
    """Alle Zustände mit a <= Zeit < b (Recorder: > Beginn, < Ende, darum Beginn - 1 µs);
    mit_start: dazu der Zustand zu Beginn (Zeitpunkt vor a). Ohne Attribute ist die Abfrage deutlich
    leichter (kein Join auf state_attributes, kein JSON)."""
    from homeassistant.components.recorder import history  # noqa: PLC0415

    return history.get_significant_states(
        hass, a - _US, b, eids, None, include_start_time_state=mit_start,
        significant_changes_only=False, minimal_response=False, no_attributes=not mit_attributen)


def _rec_statistik(hass: HomeAssistant, ids: list[str], a: datetime, b: datetime) -> dict:
    from homeassistant.components.recorder import statistics  # noqa: PLC0415

    return statistics.statistics_during_period(hass, a, b, set(ids), "hour", None, {"mean", "state"})


# ------------------------------------------------------------------ Einleser

class Einleser(PaarTeil):
    """Ein Import je Eintrag; Stand fürs Board im Sensor „Import"."""

    def __init__(self, hass: HomeAssistant, schreiber, entry_id: str) -> None:
        self.hass = hass
        self.s = schreiber
        self.entry_id = entry_id
        self._store: Store = Store(hass, 1, f"{DOMAIN}_{entry_id}_import")
        self.plan: dict | None = None
        self.stand: dict = {"zustand": ZUSTAND_BEREIT}
        self._task: asyncio.Task | None = None
        self._abbruch = False
        self._startet = False    # 0.1.53: ein Start-Aufruf plant oder speichert gerade (siehe starten)
        self._gestoppt = False   # 0.1.53: stoppen() lief – kein neuer Lauf mehr in diesem Eintrag
        self._explizit_menge: set = set()
        self._explizit_fuer: str | None = None
        self._gemeldet: datetime | None = None
        self._sperren_liste: list = []
        self._sperren_fuer: str | None = None
        self._strom: dict[str, Strom] = {}
        self._gr: list[list[str]] = []
        # 0.1.47: bestätigte Zähler, solange ein Versuch läuft (siehe _mit_wiederholung)
        self._zaehler_stand: dict | None = None

    @property
    def db(self):
        return self.s.db

    @property
    def laeuft(self) -> bool:
        return self._task is not None and not self._task.done()

    def _melden(self, sofort: bool = True) -> None:
        """Sensoren aktualisieren; während des Laufs höchstens alle 2 s (jedes Melden schreibt alle Sensoren)."""
        jetzt = dt_util.utcnow()
        if not sofort and self._gemeldet is not None and jetzt - self._gemeldet < timedelta(seconds=2):
            return
        self._gemeldet = jetzt
        async_dispatcher_send(self.hass, SIGNAL_STATS.format(self.entry_id))

    # ------------------------------------------------------------ Planen

    async def _recorder(self):
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415

        if "recorder" not in self.hass.config.components:
            raise ValueError("Der HA-Recorder ist nicht geladen – ohne ihn gibt es nichts zu importieren")
        inst = get_instance(self.hass)
        await inst.async_db_ready
        return inst

    async def planen(self, p: dict) -> dict:
        """Plan aus den Dienst-Angaben (geprüft in __init__). Schreibt nichts."""
        inst = await self._recorder()
        if not self.db.verbunden or self.s.offline:
            raise ValueError("db-server nicht erreichbar – Import erst, wenn die Verbindung steht")
        quelle = p["quelle"]
        ueb = await inst.async_add_executor_job(
            _rec_uebersicht, self.hass, quelle != QUELLE_ZUSTAENDE or bool(p.get("quelle_entitaet")))
        jetzt = dt_util.utcnow()
        if p.get("quelle_entitaet"):
            self._einzeln_vorhanden(p, set(ueb["entitaeten"]) | set(ueb["statistik"]))
        aeltester = ueb["aeltester_zustand"]
        if quelle != QUELLE_ZUSTAENDE and ueb["aeltester_statistik"] is not None:
            aeltester = min(filter(None, (aeltester, ueb["aeltester_statistik"])))
        von, bis = zeitraum(p["modus"], p.get("von"), p.get("bis"), jetzt, aeltester)
        start_neu, roh_geloescht = await self.db.import_grenzen()
        zl = zonen(von, bis, jetzt, start_neu, IMPORT_ROH_TAGE, roh_geloescht)
        kandidaten = set(self.hass.states.async_entity_ids()) | set(ueb["entitaeten"])
        if quelle != QUELLE_ZUSTAENDE:
            kandidaten |= {sid for sid in ueb["statistik"] if "." in sid and ":" not in sid}
        kandidaten = {e for e in kandidaten if not ist_fehler_entitaet(e)}
        eids = auswaehlen(kandidaten, p["filter"], self.s.import_nach_regeln, p["auswahl"], p["ausschluss"],
                          self.s.eigene_entitaet)
        explizit = [e for e in eids if p["filter"] != FILTER_REGELN or passt(e, p["auswahl"])]
        sperren = await inst.async_add_executor_job(
            _rec_laeufe, self.hass, von, bis, float(self.s.opt.get(OPT_STARTSPERRE, 60) or 0))
        hinweise = []
        zonen_plan = []
        for z in zl:
            eintrag = {"art": z.art, "von": _iso(z.von), "bis": _iso(z.bis)}
            if z.art == ZONE_GESPERRT:
                eintrag["grund"] = (f"älter als {IMPORT_ROH_TAGE} Tage und nicht vor start_neu: Rohdaten lassen sich "
                                    "nur für die letzten Tage sicher nachtragen (danach sind die Stufen fertig "
                                    "und die Rohdaten werden gelöscht), ins Archiv geht nur die Zeit vor start_neu")
                hinweise.append(f"{z.von:%d.%m.%Y %H:%M} bis {z.bis:%d.%m.%Y %H:%M} UTC wird nicht importiert "
                                "(gesperrte Zone)")
            elif z.art == ZONE_ARCHIV and not self.db.mit_import:
                eintrag["grund"] = "SQL 016 fehlt auf dem db-server"
                hinweise.append("Archivzone übersprungen: zuerst 016_import.sql einspielen")
            zonen_plan.append(eintrag)
        if not eids:
            hinweise.append("Keine Entität passt zu Filter und Auswahl")
        # Was der Recorder gar nicht aufzeichnet (dort ausgeschlossen), kann der Import nicht nachholen
        rec_filter = getattr(inst, "entity_filter", None)
        nicht_aufgezeichnet = [] if rec_filter is None or quelle == QUELLE_STATISTIK else [
            e for e in eids if not rec_filter(e)]
        if nicht_aufgezeichnet:
            hinweise.append(_ohne_recorder_text(nicht_aufgezeichnet))
        plan = {
            "id": str(uuid.uuid4()),
            "angaben": {**p, "von": _iso(p.get("von")), "bis": _iso(p.get("bis"))},
            "von": _iso(von), "bis": _iso(bis), "erstellt": _iso(jetzt),
            "start_neu": _iso(start_neu),
            "horizont": _iso(ueb["aeltester_zustand"]),
            "statistik": {e: list(ueb["statistik"][e]) for e in eids if e in ueb["statistik"]},
            "zonen": zonen_plan,
            "entitaeten": eids,
            "explizit": explizit,
            "sperren": sperren,
            "nicht_aufgezeichnet": nicht_aufgezeichnet,
            "hinweise": hinweise,
        }
        if ist_paar(p):
            hinweise.insert(0, f"Aus {p['quelle_entitaet']} (Home Assistant) nach {p['ziel_entitaet']} (lzs)")
            await self._paar_planen(inst, plan, ueb["statistik"], start_neu, roh_geloescht, jetzt)
        return plan

    async def vorschau(self, p: dict) -> dict:
        plan = await self.planen(p)
        inst = await self._recorder()
        von, bis = _dt(plan["von"]), _dt(plan["bis"])
        horizont = _dt(plan["horizont"])
        zust_von, stat_von, stat_bis = von, None, None
        roh = next((z for z in plan["zonen"] if z["art"] == ZONE_ROH), None)
        arch = next((z for z in plan["zonen"] if z["art"] == ZONE_ARCHIV and "grund" not in z), None)
        if arch is not None and p["quelle"] != QUELLE_ZUSTAENDE:
            stat_von = _dt(arch["von"])
            stat_bis = _dt(arch["bis"]) if p["quelle"] == QUELLE_STATISTIK or horizont is None \
                else min(_dt(arch["bis"]), stunde_auf(horizont))
        zust, stat = await inst.async_add_executor_job(
            _rec_zaehlen, self.hass, plan["entitaeten"], zust_von, bis, stat_von, stat_bis)
        roh_zust = 0
        if roh is not None:
            roh_zust, _x = await inst.async_add_executor_job(
                _rec_zaehlen, self.hass, plan["entitaeten"], _dt(roh["von"]), _dt(roh["bis"]), None, None)
        paar = ist_paar(p)
        ziele = [p["ziel_entitaet"]] if paar else plan["entitaeten"]
        nummern = [self.s._register[e][0] for e in ziele if e in self.s._register]
        roh_n, arch_n = await self.db.import_bestand(nummern, von, bis)
        # Rohzone: lzs hat Werte, der Recorder bis zu ihrem Ende keinen einzigen Zustand -> dort nichts zu holen
        ohne = set(plan["nicht_aufgezeichnet"])
        hinweise = list(plan["hinweise"])
        if roh is not None and p["quelle"] != QUELLE_STATISTIK and nummern and not paar:
            r_von, r_bis = _dt(roh["von"]), _dt(roh["bis"])
            nr_eid = {self.s._register[e][0]: e for e in plan["entitaeten"] if e in self.s._register}
            in_lzs = {nr_eid[n] for n in await self.db.roh_entitaeten(list(nr_eid), r_von, r_bis)}
            im_rec = await inst.async_add_executor_job(_rec_mit_zustaenden, self.hass, sorted(in_lzs), r_bis)
            neu = (in_lzs - im_rec) - ohne
            if neu:
                if ohne:
                    hinweise = [h for h in hinweise if h != _ohne_recorder_text(plan["nicht_aufgezeichnet"])]
                ohne |= neu
                hinweise.append(_ohne_recorder_text(sorted(ohne), belegt=False))
        return {
            "zeitraum": {"von": plan["von"], "bis": plan["bis"]},
            "zonen": plan["zonen"],
            "entitaeten": len(plan["entitaeten"]),
            "entitaeten_liste": plan["entitaeten"][:200],
            **{k: p[k] for k in ("quelle_entitaet", "ziel_entitaet") if p.get(k)},
            **self._paar_vorschau(plan),
            "recorder_zustaende": zust,
            "recorder_statistik_stunden": stat,
            "recorder_aeltester_zustand": plan["horizont"],
            "lzs_rohzeilen": roh_n,
            "lzs_archivstunden": arch_n,
            "rohzone_zustaende": roh_zust,
            "ohne_recorder": len(ohne),
            "ohne_recorder_liste": sorted(ohne)[:100],
            "hinweise": hinweise + ([] if roh is None else [
                "Schon vorhandene Werte werden beim Import übersprungen (Abgleich je Zeitpunkt)"]),
            "laeuft_gerade": self.laeuft,
        }

    # ------------------------------------------------------------ Steuerung

    async def starten(self, p: dict) -> dict:
        # 0.1.53: „läuft“ galt erst ab dem angelegten Lauf. Davor wartet der Start auf das Planen (Recorder,
        # db-server) und auf das Speichern – ein zweiter Aufruf in dieser Zeit kam durch, ersetzte den Plan
        # des ersten, und es liefen zwei Läufe über denselben Plan. Jetzt ist die Startphase selbst belegt.
        if self.laeuft or self._startet:
            raise ValueError("Es läuft schon ein Import – erst abbrechen oder abwarten")
        self._startet = True
        try:
            plan = await self.planen(p)
            for grund in ("unklar", "nichts"):
                if (plan.get("paar") or {}).get(grund):
                    raise ValueError(plan["paar"][grund])
            if p.get("quelle_entitaet") and plan["zonen"] and all("grund" in z for z in plan["zonen"]):
                # Sonst liefe der Import an und wäre ohne eine Zeile „fertig“
                raise ValueError(f"{p['quelle_entitaet']}: In diesem Zeitraum nimmt lzs nichts an – {plan['zonen'][0]['grund']}")
            plan["stand"] = {"zone": 0, "teil": 0, "ab": None, "gruppe": 0}
            plan["zaehler"] = dict.fromkeys(ZAEHLER, 0)
            plan["zustand"] = ZUSTAND_LAEUFT
            plan["gestartet"] = _iso(dt_util.utcnow())
            if self._gestoppt:
                raise ValueError("Die Integration wird gerade beendet – Import nicht gestartet")
            self.plan = plan
            self._strom = {}
            await self._sofort_speichern()
            if self._gestoppt:
                # beim Speichern beendet: Der Stand liegt als „läuft“ auf der Platte, der nächste Start setzt fort
                raise ValueError("Die Integration wird gerade beendet – der Import läuft nach dem Start an")
            if plan.get("zustand") != ZUSTAND_LAEUFT:
                raise ValueError("Import während des Starts abgebrochen")
            self._starten_task()
        finally:
            self._startet = False
        return {"id": plan["id"], "von": plan["von"], "bis": plan["bis"], "entitaeten": len(plan["entitaeten"]),
                "zonen": plan["zonen"], "hinweise": plan["hinweise"], **self._paar_vorschau(plan)}

    def _starten_task(self) -> None:
        self._abbruch = False
        self._stand_setzen(ZUSTAND_LAEUFT)
        self._task = self.hass.async_create_background_task(self._lauf(), f"{DOMAIN}_import_{self.entry_id}")

    async def abbrechen(self) -> bool:
        if not self.laeuft:
            if self.plan is not None and self.plan.get("zustand") in (ZUSTAND_LAEUFT, ZUSTAND_FEHLER):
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
        """Beim Start: Plan laden; ein unterbrochener Lauf geht weiter."""
        try:
            plan = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 – kaputte Datei: kein Import, kein Absturz
            _LOGGER.error("Import-Stand nicht lesbar, wird ignoriert: %s", err)
            return
        if not plan:
            return
        try:
            plan_pruefen(plan, {"zone": int})
        except ValueError as err:
            _LOGGER.error("Gemerkter Import unbrauchbar, wird ignoriert (%s). Neu starten mit %s.import_starten", err, DOMAIN)
            return
        self.plan = plan
        self._strom = {}
        if plan.get("zustand") == ZUSTAND_LAEUFT:
            _LOGGER.info("Import %s wird fortgesetzt", plan.get("id"))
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
                _LOGGER.warning("Import-Stand nicht gespeichert: %s", err)

    def _stand_setzen(self, zustand: str, **mehr) -> None:
        alt = self.stand.get("zustand")
        pl = self.plan or {}
        z = pl.get("zaehler") or {}
        self.stand = {
            "zustand": zustand,
            "id": pl.get("id"),
            "von": pl.get("von"),
            "bis": pl.get("bis"),
            **{k: v for k, v in (pl.get("angaben") or {}).items() if k in ("quelle_entitaet", "ziel_entitaet") and v},
            "entitaeten": len(pl.get("entitaeten") or []),
            "gestartet": pl.get("gestartet"),
            "beendet": pl.get("beendet"),
            "fortschritt": pl.get("fortschritt", 0),
            "zone": pl.get("zone_jetzt"),
            "bearbeitet_bis": pl.get("bearbeitet_bis"),
            "fehler": pl.get("fehler"),
            "hinweise": pl.get("hinweise") or [],
            **z,
            **mehr,
        }
        self._melden(sofort=zustand != alt)

    # ------------------------------------------------------------ Lauf

    def _teile(self, z: dict) -> list[tuple[str, datetime, datetime, timedelta]]:
        """Arbeitsabschnitte einer Zone: (Art, von, bis, Fensterlänge).

        Rohzone: Zustände als Rohdaten. Archivzone (quelle auto): Langzeitstatistik bis zum ältesten
        Zustand des Recorders, danach die Zustände selbst als Stundenwerte.
        """
        z_von, z_bis = _dt(z["von"]), _dt(z["bis"])
        if z["art"] == ZONE_ROH:
            return [("roh", z_von, z_bis, timedelta(hours=IMPORT_ROH_FENSTER_H))]
        # In eine andere Entität steht beim Planen fest, woher das Archiv kommt (Statistik, wo es sie gibt)
        quelle = self.plan.get("archiv_aus") or self.plan["angaben"]["quelle"]
        horizont = _dt(self.plan.get("horizont"))
        grenze = z_von if quelle == QUELLE_ZUSTAENDE else (
            z_bis if quelle == QUELLE_STATISTIK or horizont is None else min(z_bis, max(z_von, stunde_auf(horizont))))
        teile = []
        if grenze > z_von:
            teile.append(("statistik", z_von, grenze, timedelta(days=IMPORT_STATISTIK_FENSTER_TAGE)))
        if z_bis > grenze:
            teile.append(("zustaende", grenze, z_bis, timedelta(hours=IMPORT_ARCHIV_FENSTER_H)))
        return teile

    def _fortschritt(self) -> None:
        """Anteil der bearbeiteten Zeit über alle Zonen; im laufenden Fenster anteilig nach Gruppen."""
        pl = self.plan
        st = pl["stand"]
        gesamt = fertig = 0.0
        for zi, z in enumerate(pl["zonen"]):
            if z["art"] == ZONE_GESPERRT or "grund" in z:
                continue
            for ti, (_art, von, bis, schritt) in enumerate(self._teile(z)):
                dauer = (bis - von).total_seconds()
                gesamt += dauer
                if (zi, ti) < (st["zone"], st["teil"]):
                    fertig += dauer
                elif (zi, ti) == (st["zone"], st["teil"]):
                    ab = _dt(st.get("ab")) or von
                    teil = (ab - von).total_seconds()
                    teil += (min(ab + schritt, bis) - ab).total_seconds() * st.get("gruppe", 0) / max(1, len(self._gr))
                    fertig += min(dauer, teil)
        pl["fortschritt"] = round(100 * fertig / gesamt, 1) if gesamt else 100.0

    def _schnappschuss(self) -> dict:
        """Plan als eigenständige Kopie (die Datei wird im Hintergrund geschrieben, der Lauf geht weiter)."""
        d = copy.deepcopy({k: v for k, v in self.plan.items() if k != "stand"})
        if self._zaehler_stand is not None:
            # 0.1.47: Während eines Versuchs zählt plan["zaehler"] nur diesen Versuch. Die Datei wird
            # zeitversetzt geschrieben (meist mitten in einem Versuch): Vorher standen darin dessen
            # Teilzahlen statt der Summen – nach einem Absturz begann die Zählung fast bei null.
            d["zaehler"] = dict(self._zaehler_stand)
        st = dict(self.plan.get("stand") or {})
        if "strom" in st:
            # 0.1.53: geladener Plan, dessen Vorgeschichte der Lauf noch nicht übernommen hat (er wartet davor
            # auf HA und den Recorder und nimmt sie dann aus dem Plan). Vorher schrieb ein Beenden in dieser
            # Zeit den noch leeren Arbeitsstand darüber – letzter Zustand, wartende Ausfälle, Sperren weg.
            st["strom"] = copy.deepcopy(st["strom"])
        else:
            st["strom"] = {e: _strom_json(s) for e, s in self._strom.items()}
        d["stand"] = st
        return d

    def _speichern(self) -> None:
        self._store.async_delay_save(self._schnappschuss, IMPORT_SPEICHERN_S)

    async def _sofort_speichern(self) -> None:
        await self._store.async_save(self._schnappschuss())

    def _warten_auf(self) -> str | None:
        if not self.db.verbunden or self.s.offline or self.s.schema_sperre:
            return "db-server nicht erreichbar oder Schema gesperrt"
        if not self.s._gestartet or self.s._startbestand_offen:
            # Der Startbestand schreibt aktuelle Werte mit ihrem alten Zeitpunkt – erst danach abgleichen
            return "Startbestand von lzs läuft noch"
        return None

    async def _bereit(self) -> None:
        """Warten, solange der db-server weg ist, das Schema gesperrt oder der Startbestand offen."""
        gemeldet = False
        while (grund := self._warten_auf()) is not None:
            if not gemeldet:
                self._stand_setzen(ZUSTAND_WARTET, grund=grund)
                gemeldet = True
            await asyncio.sleep(IMPORT_WARTEN_S)
        if gemeldet:
            self._stand_setzen(ZUSTAND_LAEUFT)

    async def _lauf(self) -> None:
        """Zone für Zone, darin Zeitfenster für Zeitfenster (älteste zuerst), darin Gruppe für Gruppe.

        Die Zeit läuft außen: So rücken die Lieferungen zeitlich vor, und der Zeitmittel-Job auf dem
        Server rechnet nicht bei jedem Lauf wieder ab dem ältesten Fenster nach.
        """
        pl = self.plan
        try:
            if self.hass.state is not CoreState.running:   # is_running gilt schon beim Hochlauf
                # Fortsetzen nach einem Neustart: erst, wenn HA fertig gestartet ist (nicht im Hochlauf)
                self._stand_setzen(ZUSTAND_WARTET, grund="Home Assistant startet noch")
                gestartet = asyncio.Event()

                @callback
                def _ha_laeuft(_hass: HomeAssistant) -> None:
                    # 0.1.48: als @callback, also in der Ereignisschleife. Vorher stand hier ein Lambda:
                    # Das führt HA in einem Arbeits-Thread aus, und asyncio.Event.set() darf nur in der
                    # Schleife laufen. Es ging meist gut; im asyncio-Debugmodus brach es mit "Non-thread-
                    # safe operation" ab und der Import wartete für immer auf den Start von HA.
                    gestartet.set()

                abmelden = async_at_started(self.hass, _ha_laeuft)
                try:
                    await gestartet.wait()
                finally:
                    abmelden()   # Abbruch während des Wartens: nicht bis zum Start von HA angemeldet bleiben
                self._stand_setzen(ZUSTAND_LAEUFT)
            inst = await self._recorder()
            self._gr = _gruppen(pl["entitaeten"], IMPORT_GRUPPE)
            st = pl["stand"]
            st.setdefault("teil", 0)
            st.setdefault("gruppe", 0)
            for k in ZAEHLER:
                pl.setdefault("zaehler", {}).setdefault(k, 0)
            self._strom = {e: _strom_aus(v) for e, v in (st.pop("strom", None) or {}).items()}
            # In eine andere Entität: Ausfälle der Quelle werden dort zu Lücken, nicht zu Ausfällen des Ziels
            mit_fehler = bool(pl["angaben"].get("fehler", True)) and self.s.fehler_aktiv and self._ziel is None
            for zi in range(st["zone"], len(pl["zonen"])):
                z = pl["zonen"][zi]
                if zi != st["zone"]:
                    st.update(zone=zi, teil=0, ab=None, gruppe=0)
                    self._strom = {}
                if z["art"] == ZONE_GESPERRT or "grund" in z:
                    continue
                if z["art"] == ZONE_ARCHIV and not self.db.mit_import:
                    z["grund"] = "SQL 016 fehlt auf dem db-server"
                    continue
                pl["zone_jetzt"] = z["art"]
                teile = self._teile(z)
                for ti in range(st["teil"], len(teile)):
                    if ti != st["teil"]:
                        st.update(teil=ti, ab=None, gruppe=0)
                        self._strom = {}
                    art, t_von, t_bis, schritt = teile[ti]
                    for a, b in fenster(t_von, t_bis, schritt, _dt(st.get("ab"))):
                        if st.get("ab") != _iso(a):
                            st.update(ab=_iso(a), gruppe=0)
                        await self._fenster(inst, art, a, b, t_bis, mit_fehler)
                        st.update(ab=_iso(b), gruppe=0)
                        pl["zaehler"]["fenster"] += 1
                        pl["bearbeitet_bis"] = _iso(b)
                        self._fortschritt()
                        self._speichern()
                        self._stand_setzen(ZUSTAND_LAEUFT)
            st.update(zone=len(pl["zonen"]), teil=0, ab=None, gruppe=0)
            self._strom = {}
            pl["zustand"] = ZUSTAND_FERTIG
            pl["fortschritt"] = 100.0
            pl["beendet"] = _iso(dt_util.utcnow())
            await self._sofort_speichern()
            self._stand_setzen(ZUSTAND_FERTIG)
            _LOGGER.info("Import %s fertig: %s", pl["id"], pl["zaehler"])
        except asyncio.CancelledError:
            if self._abbruch:
                pl["zustand"] = ZUSTAND_ABGEBROCHEN
                pl["beendet"] = _iso(dt_util.utcnow())
                await self._sofort_speichern()
                self._stand_setzen(ZUSTAND_ABGEBROCHEN)
                _LOGGER.info("Import %s abgebrochen: %s", pl["id"], pl["zaehler"])
            elif not self._gestoppt:     # sonst sichert stoppen()
                # Beenden: Stand für die Fortsetzung beim nächsten Start (wird beim
                # Beenden von HA noch geschrieben, auch wenn hier nicht mehr gewartet werden kann)
                self._store.async_delay_save(self._schnappschuss, 0)
            raise
        except Exception as err:  # noqa: BLE001 – Import scheitert, lzs läuft weiter
            pl["zustand"] = ZUSTAND_FEHLER
            pl["fehler"] = f"{type(err).__name__}: {err}"
            pl["beendet"] = _iso(dt_util.utcnow())
            await self._sofort_speichern()
            self._stand_setzen(ZUSTAND_FEHLER)
            _LOGGER.exception("Import %s abgebrochen wegen Fehler", pl["id"])

    async def _fenster(self, inst, art: str, a: datetime, b: datetime, t_bis: datetime, mit_fehler: bool) -> None:
        """Ein Zeitfenster für alle Gruppen (ab der Gruppe, bei der ein Neustart unterbrach)."""
        pl = self.plan
        st = pl["stand"]
        if art == "roh":
            zu_alt = []

            async def pruefen(_s: dict) -> None:
                # Schutz beim Fortsetzen nach langer Pause: nie älter als die Lieferungsgrenze,
                # nie vor den bereits gelöschten Rohdaten (dort liegt die gesperrte Zone)
                _sn, geloescht = await self.db.import_grenzen()
                grenze = dt_util.utcnow() - timedelta(days=IMPORT_ROH_MAX_TAGE)
                if geloescht is not None:
                    grenze = max(grenze, geloescht)
                zu_alt[:] = [a < grenze]

            await self._mit_wiederholung(pruefen, {}, a)
            if zu_alt[0]:
                pl["zaehler"]["zu_alt_uebersprungen"] += 1
                self._strom = {}   # Vorgeschichte im nächsten Fenster neu (Zustand zu Beginn)
                return
        for gi in range(st.get("gruppe", 0), len(self._gr)):
            eids = self._gr[gi]

            async def arbeit(strom_: dict, eids=eids) -> None:
                if art == "roh":
                    await self._roh_fenster(inst, eids, a, b, t_bis, strom_, mit_fehler)
                elif art == "zustaende":
                    await self._zustand_archiv_fenster(inst, eids, a, b, strom_)
                else:
                    await self._statistik_fenster(inst, eids, a, b)

            neu = await self._mit_wiederholung(arbeit, {e: self._strom[e] for e in eids if e in self._strom}, a)
            for e in eids:
                self._strom.pop(e, None)    # was der Durchlauf vergessen hat, holt der nächste neu
            self._strom.update(neu)
            st["gruppe"] = gi + 1
            self._fortschritt()
            self._speichern()
            self._stand_setzen(ZUSTAND_LAEUFT)
            await asyncio.sleep(IMPORT_PAUSE_S)

    async def _mit_wiederholung(self, arbeit, strom: dict, a: datetime) -> dict:
        """Ein Fenster bearbeiten; bei Verbindungsproblemen mit dem Stand von vorher wiederholen.

        Der Abgleich mit dem Vorhandenen macht die Wiederholung sicher (nichts doppelt). Andere
        Fehler (Programmfehler, Datenfehler außerhalb einer Lieferung) brechen nach einigen
        Versuchen ab, statt endlos zu warten. Rückgabe: Strom nach dem erfolgreichen Durchlauf.
        """
        versuche = 0
        while True:
            await self._bereit()
            arbeitskopie = copy.deepcopy(strom)
            zaehler = self.plan["zaehler"]
            self._zaehler_stand = zaehler
            self.plan["zaehler"] = dict.fromkeys(zaehler, 0)   # Zählung dieses Versuchs
            try:
                await arbeit(arbeitskopie)
            except asyncio.CancelledError:
                self.plan["zaehler"], self._zaehler_stand = zaehler, None
                raise
            except Exception as err:  # noqa: BLE001
                self.plan["zaehler"], self._zaehler_stand = zaehler, None   # gescheiterter Versuch zählt nicht
                if ist_datenfehler(err):
                    raise
                if isinstance(err, Zurueckgespielt):
                    self.s._datenbank_zurueckgespielt(err)      # 0.1.65: Ein Eintrag, der nicht aufzeichnet, merkt es sonst nicht
                versuche += 1
                if not _voruebergehend(err) and versuche >= IMPORT_VERSUCHE:
                    raise
                self._stand_setzen(ZUSTAND_WARTET, grund=f"{type(err).__name__}: {err}")
                _LOGGER.warning("Import: Fenster ab %s wird wiederholt (%d): %s", a, versuche, err)
                await asyncio.sleep(IMPORT_WARTEN_S)
            else:
                versuch, self.plan["zaehler"], self._zaehler_stand = self.plan["zaehler"], zaehler, None
                for k, v in versuch.items():
                    zaehler[k] = zaehler.get(k, 0) + v
                return arbeitskopie

    # ------------------------------------------------------------ Zustände -> Zeilen

    def _attribute_noetig(self, eids: list[str]) -> bool:
        """Attribute aus dem Recorder lesen? Nur für Attributauswahl oder Entitäten ohne aktuellen Zustand
        (Einheit/Art aus der Historie)."""
        if self._ziel is None and any(self.hass.states.get(e) is None for e in eids):
            return True
        return bool(self.plan["angaben"].get("attribute", True)) and any(
            self.s.import_attribute_moeglich(self._ziel or e) for e in eids)

    def _attribute_von(self, eid: str, punkte: list) -> dict:
        st = self.hass.states.get(eid)
        if st is not None:
            return dict(st.attributes)
        for p in reversed(punkte):
            if p.attribute:
                return dict(p.attribute)
        info = (self.plan or {}).get("statistik", {}).get(eid)
        if info:
            return {"unit_of_measurement": info[0], "state_class": "total_increasing" if info[1] else "measurement"}
        return {}

    def _sperren(self, a: datetime, b: datetime, pl: dict) -> list[tuple[datetime, datetime]]:
        """Neustarts (siehe _rec_laeufe), die das Fenster [a, b] berühren (Ende in [a, b] oder darüber hinaus)."""
        if self._sperren_fuer != pl.get("id"):
            self._sperren_liste = [(_dt(s), _dt(e)) for s, e in pl.get("sperren") or []]
            self._sperren_fuer = pl.get("id")
        return [(s, e) for s, e in self._sperren_liste if s < b and e >= a]

    def _umsetzen(self, eid: str, roh: list, a: datetime, b: datetime, strom: Strom, mit_fehler: bool,
                  plan: dict | None = None):
        """Recorder-Zustände des Fensters [a, b) einer Entität -> Ausgabe von verarbeiten.

        In eine andere Entität: Was erlaubt ist, richtet sich nach dem Ziel; jede ungültige Meldung wird zur Lücke.
        """
        pl = plan or self.plan
        ang = pl["angaben"]
        paar = ist_paar(ang)
        ziel = ang["ziel_entitaet"] if paar else eid
        punkte, start = [], None
        for st in roh:
            z = dt_util.as_utc(st.last_updated)
            if z < a:
                start = st   # Zustand zu Beginn: nur Vorgeschichte, kein Wert
                continue
            punkte.append(Punkt(z, st.state, st.attributes if st.attributes else None))
        s = self.s
        ungueltig = s.ungueltig | {""} if paar else s.ungueltig     # leer: die Quelle wurde aus HA entfernt
        if start is not None and strom.zustand is None:
            strom.zustand = start.state
            strom.gueltig = start.state not in ungueltig
        f = s.fakten(ziel)
        explizit = paar or eid in self._explizit
        nie = bool(ang.get("nie_beachten", True))
        domain = eid.split(".", 1)[0]

        def attribute(zeit: datetime, attrs: dict):
            if not s.import_attribute_erlaubt(ziel, zeit):
                return None
            try:
                return attribute_json(attrs)
            except (TypeError, ValueError):
                return None

        aus = verarbeiten(
            punkte, strom, ungueltig=ungueltig, modus=MODE_NULL if paar else s.modus.modus(f),
            wert_aufteilen=lambda state: wert_aufteilen(domain, state, BOOL_DOMAINS),
            nur_attribute_ignorieren=bool(s.opt.get(OPT_IGNORE_ATTR_ONLY, True)),
            attribute=attribute if ang.get("attribute", True) else None,
            werte_erlaubt=lambda zeit: s.import_werte_erlaubt(ziel, zeit, explizit, nie),
            fehler=(lambda zeit: s.import_fehler(eid, zeit)) if mit_fehler else None,
            fehler_code=fehler_code, sperren=self._sperren(a, b, pl), bis=b)
        return aus, punkte

    @property
    def _explizit(self) -> set:
        """Vom Nutzer gewählte Entitäten (Menge, nur im Speicher – der Plan bleibt JSON)."""
        pl = self.plan
        if self._explizit_fuer != pl.get("id"):
            self._explizit_menge = set(pl.get("explizit") or [])
            self._explizit_fuer = pl.get("id")
        return self._explizit_menge

    def _zaehlen(self, aus) -> None:
        z = self.plan["zaehler"]
        z["verworfen_ungueltig"] += aus.verworfen_ungueltig
        z["gesperrt"] += aus.gesperrt
        z["nur_attribute"] += aus.nur_attribute
        z["verworfen_start"] += aus.verworfen_start
        z["nachgeholt"] += aus.nachgeholt

    # ------------------------------------------------------------ Rohzone

    async def _roh_fenster(self, inst, eids: list[str], a: datetime, b: datetime, z_bis: datetime,
                           strom: dict, mit_fehler: bool) -> None:
        from .schreiber import Zeile  # noqa: PLC0415 – Kreisimport vermeiden

        if self._ziel is not None:
            await self._paar_roh_fenster(inst, eids[0], a, b, strom)
            return
        # Zustand zu Beginn nur, wo die Vorgeschichte fehlt (erstes Fenster, nach dem Fortsetzen)
        mit_start = any(e not in strom for e in eids)
        roh = await inst.async_add_executor_job(_rec_zustaende, self.hass, eids, a, b, mit_start,
                                                self._attribute_noetig(eids))
        zeilen: list = []
        for eid in eids:
            await asyncio.sleep(0)   # Hauptschleife nicht lange blockieren (je Entität bis ~1500 Zustände)
            s_e = strom.setdefault(eid, Strom())
            aus, punkte = self._umsetzen(eid, roh.get(eid) or [], a, b, s_e, mit_fehler)
            if b >= z_bis and mit_fehler:
                fehler_abschliessen(s_e, z_bis, aus)
            self._zaehlen(aus)
            if aus.werte:
                art, einheit, zaehler_art = self.s.import_art(eid, self._attribute_von(eid, punkte))
                for zeit, num, text, aj, ah in aus.werte:
                    zeilen.append(Zeile(zeit=zeit, entity_id=eid, wert_num=num, wert_text=text, attr_hash=ah,
                                        attr_json=aj, art=art, einheit=einheit, zaehler=zaehler_art))
            for zeit, code in aus.fehler:
                zeilen.append(Zeile(zeit=zeit, entity_id=fehler_entitaet(eid), wert_num=float(code),
                                    wert_text=None, attr_hash=None, attr_json=None, art=ART_LETZTER,
                                    einheit=None, zaehler=True))
        if zeilen:
            zeilen = await self._ohne_vorhandene(zeilen, a, b)
        if zeilen:
            await self._roh_liefern(zeilen, eids, a)
        if b >= z_bis and mit_fehler:
            await self._ausfaelle_abschliessen(inst, eids, strom, z_bis, Zeile)

    async def _ausfaelle_abschliessen(self, inst, eids: list[str], strom: dict, z_bis: datetime, Zeile) -> None:  # noqa: N803
        """Am Ende des Imports noch offene Ausfälle: Der Betrieb kennt sie nicht (sein Fehler-Stand stammt
        vom Start) und schriebe beim Wiederkehren keine 0 – die Fehler-Entität bliebe offen.

        Ist der Sensor danach wieder gültig geworden, ohne dass lzs seitdem etwas geschrieben hat, wird
        die 0 zum Zeitpunkt der Rückkehr nachgetragen; ist er noch ungültig, übernimmt der Betrieb den Stand
        und schließt den Ausfall selbst.
        """
        offen = {e: s for e, s in strom.items() if e in eids and s.fehler_code not in (None, 0)}
        if not offen:
            return
        jetzt = dt_util.utcnow()
        danach = await inst.async_add_executor_job(_rec_zustaende, self.hass, list(offen), z_bis, jetzt, False)
        reg = self.s._register
        zeilen = []
        for eid, s_e in offen.items():
            ungueltig = self.s.ungueltig
            rueckkehr = next((dt_util.as_utc(x.last_updated) for x in danach.get(eid) or []
                              if x.state not in ungueltig), None)
            fe = fehler_entitaet(eid)
            if rueckkehr is None:
                aktuell = self.hass.states.get(eid)
                if aktuell is not None and aktuell.state in ungueltig:
                    self.s.fehler.laden(eid, s_e.fehler_code)
                continue
            # hat lzs seit dem letzten Code schon etwas in die Fehler-Entität geschrieben? dann nicht anfassen
            if fe in reg:
                seit = s_e.fehler_zeit or z_bis
                # 0.1.58: erst Ausstehendes, dann die DB (siehe _ohne_vorhandene)
                if self.s.ausstehend({fe}, seit + _US, jetzt + _RAND) or await self.db.roh_zeiten(
                        [reg[fe][0]], seit + _US, jetzt + _RAND):
                    continue
            zeilen.append(Zeile(zeit=rueckkehr, entity_id=fe, wert_num=0.0, wert_text=None, attr_hash=None,
                                attr_json=None, art=ART_LETZTER, einheit=None, zaehler=True))
            s_e.fehler_code, s_e.fehler_zeit = 0, rueckkehr
        if zeilen:
            await self._roh_liefern(zeilen, [zeilen[0].entity_id], z_bis)

    async def _roh_liefern(self, zeilen: list, eids: list[str], a: datetime) -> None:
        pl = self.plan
        zaehler = pl["zaehler"]
        zeilen.sort(key=lambda z: z.zeit)
        for teil in _gruppen(zeilen, IMPORT_LIEFERUNG_MAX):
            async with self.s._lock:   # Register/Attribut-Merker teilt sich der Import mit dem Betrieb
                datensaetze = await self.s._datensaetze(teil)
                namen, attr = self.s._meta
            # ID aus dem Inhalt: Nach einer Wiederholung (Teile schon da, vom Abgleich herausgenommen) hat
            # ein Teil anderen Inhalt – mit einer ID nur aus Fenster und Teilnummer hielte die DB ihn für
            # "schon erhalten" und verwürfe ihn still
            lid = uuid.uuid5(_NS, pl["id"] + "|" + hashlib.sha1(
                repr([(d[0].isoformat(), d[1], d[2], d[3], d[4]) for d in datensaetze]).encode()).hexdigest())
            lief = Lieferung(datensaetze=datensaetze, id=lid, namen=namen, attr=attr)
            schlecht, ungeprueft, grund = await self._einkreisend_liefern(lief)
            weg = schlecht + ungeprueft
            if weg:
                zaehler["verworfen_datenfehler"] += len(weg)
                _LOGGER.warning("Import: %d Zeilen mit Datenfehler nicht übernommen (%s)", len(weg), grund)
            if ungeprueft:
                text = ("Datenfehler: Teile einer Lieferung blieben ungeprüft (Aufruflimit erreicht) und zählen bei "
                        "„verworfen (Datenfehler)“ mit – ein erneuter Import holt die gültigen Zeilen davon nach")
                if text not in pl.setdefault("hinweise", []):
                    pl["hinweise"].append(text)
                _LOGGER.warning("Import: davon %d Zeilen ungeprüft (nach %d DB-Aufrufen abgebrochen)",
                                len(ungeprueft), IMPORT_HALBIEREN_MAX_AUFRUFE)
            # 0.1.53: nach dem zählen, was wirklich nicht ankam. Vorher wurden die abgelehnten Zeilen pauschal
            # von den Messwerten abgezogen – scheiterten Zeilen einer Fehler-Entität, stimmte nur die Summe.
            reg = self.s._register
            fehler_nr = {reg[z.entity_id][0] for z in teil if ist_fehler_entitaet(z.entity_id) and z.entity_id in reg}
            fehler_n = sum(1 for d in datensaetze if d[1] in fehler_nr)
            fehler_weg = sum(1 for d in weg if d[1] in fehler_nr)
            zaehler["fehler_zeilen"] += fehler_n - fehler_weg
            zaehler["roh_zeilen"] += (len(datensaetze) - fehler_n) - (len(weg) - fehler_weg)

    async def _einkreisend_liefern(self, lief: Lieferung) -> tuple[list, list, str | None]:
        """Liefern; bei Datenfehler halbieren, bis die fehlerhaften Datensätze einzeln feststehen.

        Rückgabe: (einzeln abgelehnte Datensätze, ungeprüfte Datensätze, letzter Fehlertext). Ungeprüft bleibt
        nur etwas, wenn IMPORT_HALBIEREN_MAX_AUFRUFE erreicht ist. Andere Fehler (Verbindung, Zeitlimit) gehen
        an den Aufrufer: Das Fenster wird wiederholt, schon Geliefertes erkennt der Abgleich.

        0.1.53: Vorher lief das über die Halbierung des Betriebs mit 32 Aufrufen. Dort wandert der Rest in die
        Quarantäne und wird später weiter zerlegt; der Import verwarf ihn. Bei 5.000 Zeilen und zwei
        fehlerhaften (Position 0 und 2500) fehlten so 2.499 gültige Zeilen.
        """
        schlecht: list = []
        grund: str | None = None
        offen = [lief]
        aufrufe = 0
        while offen and aufrufe < IMPORT_HALBIEREN_MAX_AUFRUFE:
            teil = offen.pop()
            aufrufe += 1
            try:
                await self.db.liefern(teil)
                continue
            except Exception as err:  # noqa: BLE001
                if not ist_datenfehler(err):
                    raise
                grund = f"{type(err).__name__}: {err}"
            if teil.zeilen <= 1:
                schlecht += teil.datensaetze
                continue
            mitte = teil.zeilen // 2
            # die vordere Hälfte zuerst (Stapel: zuletzt abgelegt, zuerst geholt)
            for haelfte in (teil.datensaetze[mitte:], teil.datensaetze[:mitte]):
                offen.append(Lieferung(datensaetze=haelfte, letzter_fehler=grund).mit_meta(teil))
        return schlecht, [d for t in offen for d in t.datensaetze], grund

    async def _ohne_vorhandene(self, zeilen: list, a: datetime, b: datetime) -> list:
        """Zeilen weglassen, die lzs zu diesem Zeitpunkt schon hat oder noch liefern wird."""
        eids = {z.entity_id for z in zeilen}
        reg = self.s._register
        nummern = {reg[e][0]: e for e in eids if e in reg}
        # 0.1.53: Grenzen aus den Zeilen selbst. Der Beginn eines Ausfalls mit Mindestdauer steht erst fest,
        # wenn der Sensor zurück ist – liegt dazwischen eine Fenstergrenze, wird er im nächsten Fenster mit
        # seinem früheren Zeitpunkt nachgetragen. Der Abgleich sah nur ins aktuelle Fenster: Ein zweiter
        # Import (oder der Beginn aus dem Betrieb) stand dann doppelt in der DB.
        # 0.1.56: Nachträge außerhalb des Fensters nur für ihre eigene Entität nachsehen. Vorher weitete ein
        # einziger Nachtrag (bis zu 7 Tage zurück) die Abfrage für alle Entitäten der Gruppe auf seine Spanne aus.
        bereiche: list[tuple[set[str], datetime, datetime]] = [(eids, a, b)]
        aussen: dict[str, list[datetime]] = {}
        for z in zeilen:
            if z.zeit < a or z.zeit >= b:
                aussen.setdefault(z.entity_id, []).append(z.zeit)
        bereiche += [({e}, min(zt), max(zt) + _US) for e, zt in aussen.items()]
        vorhanden: dict[str, dict[int, list[int]]] = {}
        # 0.1.58: erst das noch Ausstehende, dann die DB. Umgekehrt fiel eine Zeile durch, deren Lieferung genau
        # zwischen den beiden Abfragen bestätigt wurde (noch nicht in der DB, nicht mehr ausstehend) – sie stand
        # nach dem Import doppelt in der DB.
        for wer, von, bis in bereiche:
            for e, zeiten in self.s.ausstehend(wer, von - _RAND, bis + _RAND).items():
                for t in zeiten:
                    merken(vorhanden.setdefault(e, {}), _us(t))
        for wer, von, bis in bereiche:
            nr_wer = [nr for nr, e in nummern.items() if e in wer]
            if nr_wer:
                for nr, zeit in await self.db.roh_zeiten(nr_wer, von - _RAND, bis + _RAND):
                    merken(vorhanden.setdefault(nummern[nr], {}), _us(zeit))
        aus = [z for z in zeilen if not schon_da(_us(z.zeit), vorhanden.get(z.entity_id, {}))]
        self.plan["zaehler"]["schon_da"] += len(zeilen) - len(aus)
        return aus

    # ------------------------------------------------------------ Archivzone

    async def _archiv_senden(self, eintraege: dict[str, tuple], stundenwerte: list[tuple],
                             zaehler: str = "archiv_stunden") -> None:
        """stundenwerte: (entity_id, Stunde, summe, anzahl, letzter, letzter_text)."""
        if not stundenwerte:
            return
        async with self.s._lock:
            nr = await self.s.nummern(eintraege)
        zeilen = [(nr[e], h, su, an, le, lt) for e, h, su, an, le, lt in stundenwerte]
        neu = 0
        for teil in _gruppen(zeilen, IMPORT_LIEFERUNG_MAX):
            neu += int(await self.db.archiv_importieren(teil, self._archiv_herkunft()) or 0)
        self.plan["zaehler"][zaehler] += neu
        self.plan["zaehler"]["archiv_schon_da"] += len(zeilen) - neu

    def _art_eintrag(self, eid: str, punkte: list) -> tuple[str | None, str]:
        art, einheit, _z = self.s.import_art(eid, self._attribute_von(eid, punkte))
        return einheit, art

    async def _zustand_archiv_fenster(self, inst, eids: list[str], a: datetime, b: datetime,
                                      strom: dict) -> None:
        mit_start = any(e not in strom for e in eids)
        roh = await inst.async_add_executor_job(_rec_zustaende, self.hass, eids, a, b, mit_start,
                                                any(self.hass.states.get(e) is None for e in eids))
        eintraege, werte = {}, []
        for eid in eids:
            await asyncio.sleep(0)
            s_e = strom.setdefault(eid, Strom())
            aus, punkte = self._umsetzen(eid, roh.get(eid) or [], a, b, s_e, False)
            self._zaehlen(aus)
            if not aus.werte:
                continue
            eintraege[eid] = self._art_eintrag(eid, punkte)
            for h, (su, an, le, lt, *_r) in stunden(aus.werte).items():
                werte.append((eid, h, su, an, le, lt))
        if self._ziel is not None:
            await self._paar_archiv(werte, a, b)
            return
        await self._archiv_senden(eintraege, werte)

    async def _statistik_fenster(self, inst, eids: list[str], a: datetime, b: datetime) -> None:
        mit = [e for e in eids if e in (self.plan.get("statistik") or {})]
        if not mit:
            return
        daten = await inst.async_add_executor_job(_rec_statistik, self.hass, mit, a, b)
        nie = bool(self.plan["angaben"].get("nie_beachten", True))
        eintraege, werte = {}, []
        for eid, zeilen in daten.items():
            if not zeilen:
                continue
            ziel = self._ziel
            einheit, art = self._art_eintrag(eid, []) if ziel is None else (None, self.plan["ziel"]["art"])
            explizit = ziel is not None or eid in self._explizit
            for z in zeilen:
                h = _zeit(z["start"])
                if not (a <= h < b) or not self.s.import_werte_erlaubt(ziel or eid, h, explizit, nie):
                    continue
                w = statistik_stunde(z, art == ART_LETZTER)
                if w is None:
                    continue
                eintraege[eid] = (einheit, art)
                werte.append((eid, h, w[0], w[1], w[2], None))
        if self._ziel is not None:
            await self._paar_archiv(werte, a, b)
            return
        await self._archiv_senden(eintraege, werte)


def zeitpunkt(x) -> datetime | None:
    """Zeitangabe eines Dienstes als UTC; ohne Zeitzone gilt die Ortszeit von HA.

    0.1.58 (vorher nur im Export): Eine Ortszeit, die es an der Zeitumstellung zweimal oder gar nicht gibt, wird
    abgelehnt statt still die erste zu nehmen.
    """
    if x is None or x == "":
        return None
    if isinstance(x, datetime):
        t = x
    else:
        t = dt_util.parse_datetime(str(x))
        if t is None:
            raise ValueError(f"Zeitpunkt nicht lesbar: {x!r}")
    if t.tzinfo is None:
        tz = dt_util.get_default_time_zone()
        a, b = t.replace(tzinfo=tz, fold=0), t.replace(tzinfo=tz, fold=1)
        if a.utcoffset() != b.utcoffset():
            gibt_es = dt_util.as_utc(a).astimezone(tz).replace(tzinfo=None) == t
            raise ValueError(f"Zeitpunkt {t:%d.%m.%Y %H:%M} gibt es in {tz} "
                             f"{'zweimal (Ende der Sommerzeit)' if gibt_es else 'nicht (Beginn der Sommerzeit)'} – "
                             "bitte mit Zeitzone angeben, z. B. 2026-10-25T02:00:00+01:00")
        t = a
    return dt_util.as_utc(t)


def angaben_pruefen(daten: dict) -> dict:
    """Dienst-Angaben vereinheitlichen (Listen, Zeiten in UTC, Vorgaben)."""
    def liste(x) -> list[str]:
        if not x:
            return []
        if isinstance(x, str):
            x = [x]
        return [str(e).strip().lower() for e in x if str(e).strip()]

    filter_, auswahl, ausschluss = daten.get("filter", FILTER_REGELN), liste(daten.get("auswahl")), liste(
        daten.get("ausschluss"))
    return {
        "modus": daten.get("zeitraum", "alles"),
        "von": zeitpunkt(daten.get("von")),
        "bis": zeitpunkt(daten.get("bis")),
        "filter": filter_,
        "auswahl": auswahl,
        "ausschluss": ausschluss,
        "quelle": daten.get("quelle", QUELLE_AUTO),
        "attribute": bool(daten.get("attribute", True)),
        "fehler": bool(daten.get("fehler", True)),
        "nie_beachten": bool(daten.get("nie_beachten", True)),
        **paar_angaben(daten, filter_, auswahl, ausschluss),
    }
