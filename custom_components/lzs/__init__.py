"""Langzeitspeicher – speichert HA-Zustände effizient in TimescaleDB."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
import voluptuous as vol

from .const import (
    BETA,
    CONF_DATABASE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SCHEMA,
    CONF_SSL,
    CONF_SSL_CA,
    CONF_USERNAME,
    DEFAULT_OPTIONS,
    DEFAULT_LOGBUCH_DB,
    DOMAIN,
    LISTEN_EDITIERBAR,
    LISTEN_GEGENSTUECKE,
    OPT_FEHLER_AUSNAHMEN,
    OPT_IMMER,
    OPT_NIE,
    OPT_PROFILE,
    OPT_INVALID_STATES,
    OPT_LOGBUCH,
    OPT_LOGBUCH_DB,
    SCHEMA_VERSION_MAX,
    SCHEMA_VERSION_MIN,
    START_ZEITLIMIT_S,
    START_ZUSTAND_S,
    SERVICE_PROFIL_LOESCHEN,
    SERVICE_PROFIL_PRUEFEN,
    SERVICE_PROFIL_SETZEN,
    SERVICE_PROFIL_ZIEL,
    SERVICE_IMPORT_ABBRECHEN,
    SERVICE_IMPORT_STARTEN,
    SERVICE_IMPORT_VORSCHAU,
    SERVICE_EXPORT_ABBRECHEN,
    SERVICE_EXPORT_STARTEN,
    SERVICE_EXPORT_VORSCHAU,
    SERVICE_QUARANTAENE,
    SERVICE_REGEL_AENDERN,
    SERVICE_REGEL_ERKLAEREN,
    SERVICE_REGEL_SETZEN,
    WERTE_SETZBAR,
)
from .ausgeben import Ausgeber, angaben_pruefen as export_angaben_pruefen
from .ausgeben_logik import ABWEICHUNGEN, SCHREIBMODI, VORGABEN
from .db import SSL_BEVORZUGT, Datenbank, SchemaFehler, Verbindungsdaten, hoechstens
from .einlesen import Einleser, angaben_pruefen
from .einlesen_logik import FILTER, MODI, QUELLEN
from .paar_logik import UEBERGAENGE
from . import hinterlassen
from .logbuch import Logbuch
from .logik import (
    PRIO_MAX,
    PRIO_MIN,
    ausnahme_gueltig,
    ganzzahl,
    profil_id_aus_name,
    profil_id_gueltig,
    profil_mindestdauer,
    profil_pruefen,
    profil_rang,
    profil_ziele,
    ziel_gueltig,
    ziel_trifft,
)
from .schreiber import Schreiber

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]
if BETA:
    PLATFORMS += [Platform.SWITCH, Platform.SELECT, Platform.NUMBER]


@dataclass
class Laufzeit:
    db: Datenbank
    schreiber: Schreiber
    optionen_stand: dict
    daten_stand: dict                  # 0.1.62: Verbindung, mit der dieser Eintrag geladen wurde
    logbuch: Logbuch | None = None
    einleser: Einleser | None = None   # 0.1.45: Import aus dem HA-Recorder
    ausgeber: Ausgeber | None = None   # 0.1.62: Export in die HA-Langzeitstatistik


type LzsConfigEntry = ConfigEntry[Laufzeit]


def optionen(entry: ConfigEntry) -> dict:
    return {**DEFAULT_OPTIONS, **entry.options}


def verbindungsdaten(daten: dict) -> Verbindungsdaten:
    return Verbindungsdaten(
        host=daten[CONF_HOST],
        port=int(daten[CONF_PORT]),
        database=daten[CONF_DATABASE],
        user=daten[CONF_USERNAME],
        password=daten[CONF_PASSWORD],
        schema=daten[CONF_SCHEMA],
        ssl=daten.get(CONF_SSL, SSL_BEVORZUGT),
        ssl_ca=daten.get(CONF_SSL_CA) or "",
    )


async def async_setup_entry(hass: HomeAssistant, entry: LzsConfigEntry) -> bool:
    # 0.1.67: Damit startet der Schreiber. Ändert der Nutzer etwas, während der Eintrag noch lädt (ein db-server, der nicht antwortet,
    # kostet bis zu START_ZEITLIMIT_S), fällt es am Ende im Vergleich auf. Vorher galt es als schon angewendet, wirkte aber nicht
    optionen_stand, daten_stand = dict(entry.options), dict(entry.data)
    start_opt = {**DEFAULT_OPTIONS, **optionen_stand}
    await hinterlassen.uebernehmen(hass, entry)
    try:
        db = Datenbank(verbindungsdaten(daten_stand), quelle=f"ha_{DOMAIN}")
    except SchemaFehler as err:
        schema_meldung(hass, entry, err, laeuft=False)
        raise ConfigEntryError(str(err)) from err

    try:
        schreiber = await _online_starten(hass, entry, db, start_opt)
    except SchemaFehler as err:
        # Nicht losschreiben, wenn Integration und Schema nicht zusammenpassen –
        # und das deutlich melden (Reparaturen), nicht nur auf der Integrationsseite
        schema_meldung(hass, entry, err, laeuft=False)
        raise ConfigEntryError(str(err)) from err
    except Exception as err:  # noqa: BLE001 – db-server nicht erreichbar
        # 0.1.33: trotzdem starten und puffern (Warteschlange auf der Platte), statt bis
        # zur Rückkehr des db-servers gar nichts aufzuzeichnen
        # 0.1.63: mit neuer Verbindung – die des aufgegebenen Versuchs räumt sich im Hintergrund noch auf
        db = Datenbank(verbindungsdaten(daten_stand), quelle=f"ha_{DOMAIN}")
        schreiber = Schreiber(hass, db, dict(start_opt), entry.entry_id)
        try:
            await schreiber.starten(offline_grund=str(err) or type(err).__name__)
        except BaseException as err2:  # z. B. Speicher nicht lesbar; auch Abbruch durch HA
            await _aufraeumen(db, schreiber)
            if not isinstance(err2, Exception):
                raise
            raise ConfigEntryNotReady(f"db-server nicht bereit: {err}; offline nicht startbar: {err2}") from err2
        _LOGGER.warning("db-server beim Start nicht erreichbar (%s) – starte offline und puffere", err)

    entry.runtime_data = Laufzeit(db=db, schreiber=schreiber, optionen_stand=optionen_stand, daten_stand=daten_stand,
                                  einleser=Einleser(hass, schreiber, entry.entry_id),
                                  ausgeber=Ausgeber(hass, schreiber, entry.entry_id))
    if not schreiber.offline:
        schreiber.schema_freigeben()
        schema_meldung_weg(hass, entry)
    try:
        await _logbuch_starten(hass, entry)
        # 0.1.63: Der Zustand der Datenbank ist nur Anzeige. Antwortet sie nicht, geht es ohne ihn weiter.
        zustand = entry.async_create_background_task(hass, schreiber.zustand_abfragen(), f"{DOMAIN}_zustand")
        await asyncio.wait({zustand}, timeout=START_ZUSTAND_S)
        entry.async_on_unload(
            async_track_time_interval(hass, _zustand_takt(hass, entry), timedelta(minutes=10))
        )
        entry.async_on_unload(entry.add_update_listener(_eintrag_geaendert))
        _dienste_registrieren(hass)

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        # 0.1.45: unterbrochenen Import fortsetzen (wartet selbst auf Recorder und db-server)
        # 0.1.62: ebenso einen unterbrochenen Export
        for lauf, name in ((entry.runtime_data.einleser, "Import"), (entry.runtime_data.ausgeber, "Export")):
            try:
                await lauf.fortsetzen()
            except Exception:  # noqa: BLE001 – 0.1.63: Im- und Export dürfen das Aufzeichnen nie verhindern
                _LOGGER.exception("Unterbrochener %s wird nicht fortgesetzt", name)
        await _eintrag_geaendert(hass, entry)      # 0.1.67: was sich während des Ladens geändert hat
    except BaseException:
        # 0.1.23: Scheitert der Rest des Einrichtens, Schreiber und DB-Pool wieder schliessen –
        # sonst hoerte beim Neuversuch ein zweiter Schreiber auf denselben Event-Bus.
        # 0.1.63: auch, wenn Home Assistant das Einrichten abbricht (CancelledError nach 300 s)
        # 0.1.34: starten() war erfolgreich, der Schreiber hat also schon Werte gepuffert –
        # wie beim Entladen stoppen (letzter Lieferversuch + Sicherung), nicht nur abmelden.
        # 0.1.40: erst der Schreiber (sein letzter Lauf kann noch Logbuch-Einträge erzeugen), dann das Logbuch
        try:
            await entry.runtime_data.einleser.stoppen()
            await entry.runtime_data.ausgeber.stoppen()
            await schreiber.stoppen()
        except Exception as err:  # noqa: BLE001 – Fehler des Einrichtens hat Vorrang
            _LOGGER.warning("Schreiber nach gescheitertem Einrichten nicht sauber beendet: %s", err)
            schreiber.abmelden()
        await _logbuch_stoppen(entry)
        await db.schliessen()
        raise
    return True


async def _online_starten(hass: HomeAssistant, entry: LzsConfigEntry, db: Datenbank, opt: dict) -> Schreiber:
    """Verbinden, Schema prüfen, Register laden, mithören – oder nach START_ZEITLIMIT_S aufgeben (TimeoutError).

    0.1.63: Der Versuch läuft in einem eigenen Task und räumt, wenn er aufgegeben wird, im Hintergrund für sich auf
    (siehe db.hoechstens). Was auch passiert (Fehler, Zeitlimit, Abbruch durch Home Assistant): Von einem
    gescheiterten Versuch hört danach nichts mehr mit.
    """
    schreiber: Schreiber | None = None

    async def versuch() -> Schreiber:
        nonlocal schreiber
        try:
            await db.verbinden()
            await db.schema_pruefen()
            schreiber = Schreiber(hass, db, dict(opt), entry.entry_id)
            await schreiber.starten()
        except BaseException:
            await _aufraeumen(db, schreiber)
            raise
        return schreiber

    task = hass.async_create_background_task(versuch(), f"{DOMAIN}_start")
    try:
        return await hoechstens(task, START_ZEITLIMIT_S)
    except BaseException as err:
        if schreiber is not None:
            schreiber.abmelden()
        if not task.done():
            if isinstance(err, TimeoutError):
                raise TimeoutError(f"db-server antwortet nicht (nach {START_ZEITLIMIT_S} s aufgegeben)") from err
        elif not task.cancelled() and task.exception() is None:
            await db.schliessen()                 # gerade fertig geworden, aber Home Assistant bricht ab
        raise


async def _logbuch_starten(hass: HomeAssistant, entry: LzsConfigEntry) -> None:
    """Index-Gedächtnis (eigene DB) nach den Optionen starten. Wirft nie."""
    lz = entry.runtime_data
    opt = optionen(entry)
    if not opt.get(OPT_LOGBUCH):
        return
    lb = Logbuch(hass, verbindungsdaten(dict(entry.data)), str(opt.get(OPT_LOGBUCH_DB) or DEFAULT_LOGBUCH_DB),
                 entry.entry_id, lambda: lz.schreiber.index_entitaeten(), lambda: lz.schreiber.passiv)
    lz.logbuch = lb
    lz.schreiber.logbuch = lb
    await lb.starten()


async def _logbuch_stoppen(entry: LzsConfigEntry) -> None:
    lz = getattr(entry, "runtime_data", None)
    if lz is None or lz.logbuch is None:
        return
    lb, lz.logbuch = lz.logbuch, None
    lz.schreiber.logbuch = None
    try:
        await lb.stoppen()
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Logbuch beenden fehlgeschlagen: %s", err)


async def _aufraeumen(db: Datenbank, schreiber: Schreiber | None) -> None:
    if schreiber is not None:
        schreiber.abmelden()
    await db.schliessen()


def _schema_meldung_id(entry: ConfigEntry) -> str:
    return f"schema_{entry.entry_id}"


def schema_meldung(hass: HomeAssistant, entry: ConfigEntry, err: SchemaFehler, laeuft: bool) -> None:
    """Reparatur-Meldung: Schema und Integration passen nicht zusammen (0.1.30).

    laeuft=False: beim Start, die Integration ist nicht geladen. laeuft=True: im Betrieb
    festgestellt, die Lieferung ist angehalten und die Werte bleiben im Puffer.
    """
    ir.async_create_issue(
        hass, DOMAIN, _schema_meldung_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="schema_angehalten" if laeuft else "schema_start",
        translation_placeholders={
            "titel": entry.title,
            "schema": str(entry.data.get(CONF_SCHEMA)),
            "meldung": str(err),
            "unterstuetzt": f"{SCHEMA_VERSION_MIN} bis {SCHEMA_VERSION_MAX}",
        },
    )


def schema_meldung_weg(hass: HomeAssistant, entry: ConfigEntry) -> None:
    ir.async_delete_issue(hass, DOMAIN, _schema_meldung_id(entry))


def _zustand_takt(hass: HomeAssistant, entry: LzsConfigEntry):
    async def _takt(_now) -> None:
        schreiber = entry.runtime_data.schreiber
        # 0.1.30: Schema auch im Betrieb prüfen (z. B. neues SQL eingespielt)
        fehler = await schreiber.schema_nachpruefen()
        if fehler is not None:
            schema_meldung(hass, entry, fehler, laeuft=True)
        else:
            schema_meldung_weg(hass, entry)
        await schreiber.zustand_abfragen()

    return _takt


def _eintrag_fuer(hass: HomeAssistant, call: ServiceCall) -> LzsConfigEntry:
    """Ziel-Eintrag eines Dienstaufrufs: entry_id, oder der einzige geladene."""
    geladen = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
    wunsch = call.data.get("entry_id")
    if wunsch:
        for e in geladen:
            if e.entry_id == wunsch:
                return e
        raise ServiceValidationError(f"Kein geladener Eintrag mit entry_id {wunsch}")
    if len(geladen) == 1:
        return geladen[0]
    raise ServiceValidationError(f"{len(geladen)} Einträge geladen – entry_id angeben")


def _regeldienste_registrieren(hass: HomeAssistant) -> None:
    """Regeln vom Board aus ändern (nur Administratoren) und erklären (alle)."""

    async def _aendern(call: ServiceCall) -> None:
        e = _eintrag_fuer(hass, call)
        liste, aktion = call.data["liste"], call.data["aktion"]
        if liste == OPT_INVALID_STATES:
            # Ungültige Werte genau so, wie HA sie meldet: auch "" (leerer Zustand)
            werte = [str(w) for w in call.data["werte"]]
        else:
            werte = [str(w).strip() for w in call.data["werte"] if str(w).strip()]
        db_stand = None
        if liste == OPT_FEHLER_AUSNAHMEN:
            falsch = [w for w in werte if not ausnahme_gueltig(w)]
            if aktion == "hinzufuegen" and falsch:
                raise ServiceValidationError(
                    f"Ungültiges Muster: {', '.join(falsch)} (Form domain.objekt, Platzhalter nur *)")
            if optionen(e).get(liste) is None:
                # Noch nie in HA gesetzt: erst den DB-Stand übernehmen, sonst würde er beim
                # nächsten Abgleich durch diese eine Änderung ersetzt
                try:
                    db_stand = await e.runtime_data.schreiber.db.fehler_ausnahmen_lesen()
                except Exception as err:  # noqa: BLE001
                    raise ServiceValidationError(
                        f"Ausnahmen aus der DB noch nicht übernommen (SQL 843 eingespielt?): {err}") from err
        # 0.1.67: Einstellungen erst jetzt lesen. Vorher ging verloren, was gespeichert wurde, während die Datenbank noch antwortete
        opt = optionen(e)
        if db_stand is not None and opt.get(liste) is None:
            opt[liste] = db_stand
        if liste in (OPT_IMMER, OPT_NIE) and aktion == "hinzufuegen":
            falsch = [w for w in werte if not ziel_gueltig(w)]
            if falsch:
                raise ServiceValidationError(
                    f"Ungültig: {', '.join(falsch)} (entity_id oder Muster domain.objekt, Platzhalter nur *)")
            # Immer und Nie dürfen sich nie überschneiden (über Muster: nicht speichern). Derselbe
            # Eintrag wandert wie bei den anderen Gegenstücken einfach in die andere Liste.
            gegen = [z for z in opt.get(OPT_NIE if liste == OPT_IMMER else OPT_IMMER) or [] if z not in werte]
            hart = sorted({e for e in hass.states.async_entity_ids()
                           if any(ziel_trifft(w, e) for w in werte) and any(ziel_trifft(z, e) for z in gegen)})
            if hart:
                andere = "„Nie senden“" if liste == OPT_IMMER else "„Immer senden“"
                raise ServiceValidationError(
                    f"Nicht gespeichert: steht schon in {andere}: {', '.join(hart[:5])}"
                    f"{' …' if len(hart) > 5 else ''}")
        aktuell = list(opt.get(liste) or [])
        if aktion == "hinzufuegen":
            aktuell += [w for w in werte if w not in aktuell]
            for gruppe in LISTEN_GEGENSTUECKE:
                if liste in gruppe:
                    for andere in gruppe:
                        if andere != liste:
                            opt[andere] = [x for x in opt.get(andere) or [] if x not in werte]
        else:
            aktuell = [x for x in aktuell if x not in werte]
        opt[liste] = aktuell
        hass.config_entries.async_update_entry(e, options=opt)

    async def _setzen(call: ServiceCall) -> None:
        e = _eintrag_fuer(hass, call)
        feld, wert = call.data["feld"], call.data["wert"]
        erlaubt = WERTE_SETZBAR[feld]
        if erlaubt == (True, False):
            try:
                wert = cv.boolean(wert)
            except vol.Invalid as err:
                raise ServiceValidationError(f"{feld}: erlaubt sind true oder false, nicht {wert!r}") from err
        elif wert not in erlaubt:
            raise ServiceValidationError(f"{feld}: erlaubt sind {', '.join(erlaubt)}")
        hass.config_entries.async_update_entry(e, options={**DEFAULT_OPTIONS, **e.options, feld: wert})

    async def _erklaeren(call: ServiceCall) -> ServiceResponse:
        e = _eintrag_fuer(hass, call)
        return {eid: e.runtime_data.schreiber.erklaeren(eid) for eid in call.data["entity_id"]}

    # 0.1.66: Gespeichert kann auch Unbrauchbares sein (beschädigt, von Hand geändert). Der Schreiber wendet es nicht an, hier bleibt es
    # liegen, wie es ist, bis der Nutzer es ändert oder löscht. Vorher brach daran jede Änderung an den übrigen Profilen ab.
    def _profile_roh(e) -> list:
        liste = {**DEFAULT_OPTIONS, **e.options}.get(OPT_PROFILE) or []
        if not isinstance(liste, (list, tuple)):
            raise ServiceValidationError(f"Die gespeicherten Profile sind keine Liste, es wird nichts geändert: {str(liste)[:80]}")
        return list(liste)

    def _profile(e) -> list[dict]:
        return [dict(p) for p in _profile_roh(e) if isinstance(p, dict)]

    def _profil_mit_id(liste: list[dict], pid: str) -> dict | None:
        return next((p for p in liste if str(p.get("id")) == pid), None)

    def _profile_speichern(e, liste: list[dict]) -> None:
        liste.sort(key=profil_rang)
        fremd = [p for p in _profile_roh(e) if not isinstance(p, dict)]
        hass.config_entries.async_update_entry(e, options={**DEFAULT_OPTIONS, **e.options, OPT_PROFILE: [*liste, *fremd]})

    async def _profil_setzen(call: ServiceCall) -> ServiceResponse:
        e = _eintrag_fuer(hass, call)
        liste = _profile(e)
        neu = dict(call.data["profil"])
        pid = str(neu.get("id") or "").strip()
        alt = _profil_mit_id(liste, pid) if pid else None
        if pid and alt is None:
            raise ServiceValidationError(f"Kein Profil mit id {pid}")
        if alt is None or not profil_id_gueltig(pid):       # 0.1.66: auch eine unbrauchbare ID aus dem Altbestand bekommt eine neue
            pid = profil_id_aus_name(str(neu.get("name") or (alt or {}).get("name") or ""), {str(p.get("id")) for p in liste})
        if neu.get("mindestdauer") is None:
            neu.pop("mindestdauer", None)       # 0.1.66: leer heißt nicht angegeben. Vorher wurde daraus 0, also „gar keinen Fehler weitergeben“
        profil = {"name": "", "prio": None, "art": "sperre", "was": "fehler",
                  "wann": {"typ": "immer"}, "mindestdauer": 0, "ziele": [], **(alt or {}), **neu, "id": pid}
        profil["name"] = str(profil.get("name") or "").strip()
        # 0.1.66: Nur ganze Zahlen, nie gerundet oder umgedeutet. Vorher wurde aus einer Mindestdauer von 0.9 eine 0 und aus true eine 1
        zahlen = {"prio": ganzzahl(profil["prio"]), "mindestdauer": profil_mindestdauer(profil)}
        if falsch := [f"{feld} {str(profil[feld])[:40]}" for feld, zahl in zahlen.items() if zahl is None]:
            raise ServiceValidationError(f"Prio und Mindestdauer sind ganze Zahlen (nicht gespeichert: {', '.join(falsch)})")
        profil.update(zahlen)
        if profil["art"] != "sperre" or profil["was"] != "fehler":
            profil["mindestdauer"] = 0
        ziele = profil.get("ziele") or []
        if isinstance(ziele, str):
            ziele = [ziele]              # 0.1.63: ein einzelnes Ziel ohne Liste ist eindeutig
        elif not isinstance(ziele, (list, tuple)):
            raise ServiceValidationError("Profil nicht gespeichert: Ziele als Liste angeben")
        profil["ziele"] = list(dict.fromkeys(str(z).strip() for z in ziele if str(z).strip()))
        andere = [p for p in liste if p is not alt]
        fehler = profil_pruefen(profil, andere)
        if fehler:
            raise ServiceValidationError("Profil nicht gespeichert: " + "; ".join(fehler))
        _profile_speichern(e, [*andere, profil])
        return {"id": pid}

    async def _profil_loeschen(call: ServiceCall) -> None:
        e = _eintrag_fuer(hass, call)
        liste = _profile(e)
        weg = _profil_mit_id(liste, call.data["id"])
        if weg is None:
            raise ServiceValidationError(f"Kein Profil mit id {call.data['id']}")
        _profile_speichern(e, [p for p in liste if p is not weg])

    async def _profil_ziel(call: ServiceCall) -> None:
        e = _eintrag_fuer(hass, call)
        liste = _profile(e)
        p = _profil_mit_id(liste, call.data["id"])
        if p is None:
            raise ServiceValidationError(f"Kein Profil mit id {call.data['id']}")
        werte = [str(w).strip() for w in call.data["werte"] if str(w).strip()]
        ziele = profil_ziele(p)
        if call.data["aktion"] == "hinzufuegen":
            falsch = [w for w in werte if not ziel_gueltig(w)]
            if falsch:
                raise ServiceValidationError(
                    f"Ungültig: {', '.join(falsch)} (entity_id oder Muster domain.objekt, Platzhalter nur *)")
            ziele += [w for w in werte if w not in ziele]
        else:
            ziele = [z for z in ziele if z not in werte]
        p["ziele"] = ziele
        _profile_speichern(e, liste)

    async def _profil_pruefen(call: ServiceCall) -> ServiceResponse:
        e = _eintrag_fuer(hass, call)
        s = e.runtime_data.schreiber
        prio_belegt = {profil_rang(p) for p in _profile(e)}      # 0.1.66: wie beim Speichern, also auch die ungültiger Profile
        aus = {"frei": [n for n in range(PRIO_MIN, PRIO_MAX + 1) if n not in prio_belegt]}
        if call.data.get("ziel"):
            aus.update(s.ziel_pruefen(str(call.data["ziel"]).strip(), call.data.get("profil_id"), call.data.get("liste")))
        return aus

    async_register_admin_service(
        hass, DOMAIN, SERVICE_PROFIL_SETZEN, _profil_setzen,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("profil"): dict}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_PROFIL_LOESCHEN, _profil_loeschen,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("id"): cv.string}),
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_PROFIL_ZIEL, _profil_ziel,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("id"): cv.string,
            vol.Required("aktion"): vol.In(("hinzufuegen", "entfernen")),
            vol.Required("werte"): vol.All(cv.ensure_list, [cv.string]),
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_PROFIL_PRUEFEN, _profil_pruefen,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Optional("ziel"): cv.string,
            vol.Optional("profil_id"): cv.string,
            vol.Optional("liste"): vol.In((OPT_IMMER, OPT_NIE)),
        }),
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_REGEL_AENDERN, _aendern,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("liste"): vol.In(LISTEN_EDITIERBAR),
            vol.Required("aktion"): vol.In(("hinzufuegen", "entfernen")),
            vol.Required("werte"): vol.All(cv.ensure_list, [cv.string]),
        }),
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_REGEL_SETZEN, _setzen,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("feld"): vol.In(tuple(WERTE_SETZBAR)),
            vol.Required("wert"): vol.Any(cv.string, cv.boolean),
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_REGEL_ERKLAEREN, _erklaeren,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("entity_id"): cv.entity_ids,
        }),
        supports_response=SupportsResponse.ONLY,
    )


def _dienste_registrieren(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_QUARANTAENE):
        return
    _regeldienste_registrieren(hass)

    async def _quarantaene(call: ServiceCall) -> ServiceResponse:
        ergebnis = {}
        for e in hass.config_entries.async_entries(DOMAIN):
            if e.state is ConfigEntryState.LOADED:
                # Titel plus Nummer: zwei Einträge mit gleichem Titel überschreiben sich nicht
                ergebnis[f"{e.title} ({e.entry_id})"] = await e.runtime_data.schreiber.quarantaene_wiederholen(
                    auch_alte=bool(call.data.get("auch_alte", False))
                )
        return ergebnis

    # Nur Administratoren: schreibt in die DB (mit auch_alte auch alte Zeiträume)
    async_register_admin_service(
        hass, DOMAIN, SERVICE_QUARANTAENE, _quarantaene,
        schema=vol.Schema({vol.Optional("auch_alte", default=False): cv.boolean}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    _importdienste_registrieren(hass)
    _exportdienste_registrieren(hass)


# 0.1.62: eine einzelne Entität im- oder exportieren, auch unter anderem Namen (siehe paar_logik.py)
_EINZELN = {
    vol.Optional("quelle_entitaet"): vol.Any(None, cv.string),
    vol.Optional("ziel_entitaet"): vol.Any(None, cv.string),
    vol.Optional("uebergang", default="pruefen"): vol.In(UEBERGAENGE),
}

_IMPORT_SCHEMA = vol.Schema({
    vol.Optional("entry_id"): cv.string,
    vol.Optional("zeitraum", default="alles"): vol.In(MODI),
    vol.Optional("von"): vol.Any(None, cv.datetime),
    vol.Optional("bis"): vol.Any(None, cv.datetime),
    vol.Optional("filter", default="regeln"): vol.In(FILTER),
    vol.Optional("auswahl", default=[]): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("ausschluss", default=[]): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("quelle", default="auto"): vol.In(QUELLEN),
    vol.Optional("attribute", default=True): cv.boolean,
    vol.Optional("fehler", default=True): cv.boolean,
    vol.Optional("nie_beachten", default=True): cv.boolean,
}).extend(_EINZELN)


def _importdienste_registrieren(hass: HomeAssistant) -> None:
    """0.1.45: Import aus dem HA-Recorder – Vorschau (alle), Starten/Abbrechen (Administratoren)."""

    def _einleser(call: ServiceCall) -> Einleser:
        e = _eintrag_fuer(hass, call)
        if e.runtime_data.einleser is None:
            raise ServiceValidationError("Import für diesen Eintrag nicht verfügbar")
        return e.runtime_data.einleser

    async def _ausfuehren(call: ServiceCall, was: str) -> ServiceResponse:
        ein = _einleser(call)
        try:
            angaben = angaben_pruefen(dict(call.data))
            return await (ein.vorschau(angaben) if was == "vorschau" else ein.starten(angaben))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001 – z. B. db-server oder Recorder nicht erreichbar
            raise HomeAssistantError(f"Import ({was}) nicht möglich: {type(err).__name__}: {err}") from err

    async def _vorschau(call: ServiceCall) -> ServiceResponse:
        return await _ausfuehren(call, "vorschau")

    async def _starten(call: ServiceCall) -> ServiceResponse:
        return await _ausfuehren(call, "starten")

    async def _abbrechen(call: ServiceCall) -> ServiceResponse:
        return {"abgebrochen": await _einleser(call).abbrechen()}

    hass.services.async_register(DOMAIN, SERVICE_IMPORT_VORSCHAU, _vorschau, schema=_IMPORT_SCHEMA,
                                 supports_response=SupportsResponse.ONLY)
    async_register_admin_service(hass, DOMAIN, SERVICE_IMPORT_STARTEN, _starten, schema=_IMPORT_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    async_register_admin_service(hass, DOMAIN, SERVICE_IMPORT_ABBRECHEN, _abbrechen,
                                 schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
                                 supports_response=SupportsResponse.OPTIONAL)


_EXPORT_SCHEMA = vol.Schema({
    vol.Optional("entry_id"): cv.string,
    vol.Optional("zeitraum", default="alles"): vol.In(MODI),
    vol.Optional("von"): vol.Any(None, cv.datetime),
    vol.Optional("bis"): vol.Any(None, cv.datetime),
    vol.Optional("filter", default="regeln"): vol.In(FILTER),
    vol.Optional("auswahl", default=[]): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("ausschluss", default=[]): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("modus", default="fehlende"): vol.In(SCHREIBMODI),
    vol.Optional("bei_abweichung", default="ueberspringen"): vol.In(ABWEICHUNGEN),
    vol.Optional("minmax", default=True): cv.boolean,
    vol.Optional("unveraendert", default=False): cv.boolean,
    vol.Optional("neu_anlegen", default=True): cv.boolean,
    vol.Optional("art_unbekannt", default="ueberspringen"): vol.In(VORGABEN),
}).extend(_EINZELN)


def _exportdienste_registrieren(hass: HomeAssistant) -> None:
    """0.1.62: Export in die HA-Langzeitstatistik – Vorschau (alle), Starten/Abbrechen (Administratoren)."""

    def _ausgeber(call: ServiceCall) -> Ausgeber:
        e = _eintrag_fuer(hass, call)
        if e.runtime_data.ausgeber is None:
            raise ServiceValidationError("Export für diesen Eintrag nicht verfügbar")
        return e.runtime_data.ausgeber

    async def _ausfuehren(call: ServiceCall, was: str) -> ServiceResponse:
        aus = _ausgeber(call)
        try:
            angaben = export_angaben_pruefen(dict(call.data))
            return await (aus.vorschau(angaben) if was == "vorschau" else aus.starten(angaben))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001 – z. B. db-server oder Recorder nicht erreichbar
            raise HomeAssistantError(f"Export ({was}) nicht möglich: {type(err).__name__}: {err}") from err

    async def _vorschau(call: ServiceCall) -> ServiceResponse:
        return await _ausfuehren(call, "vorschau")

    async def _starten(call: ServiceCall) -> ServiceResponse:
        return await _ausfuehren(call, "starten")

    async def _abbrechen(call: ServiceCall) -> ServiceResponse:
        return {"abgebrochen": await _ausgeber(call).abbrechen()}

    hass.services.async_register(DOMAIN, SERVICE_EXPORT_VORSCHAU, _vorschau, schema=_EXPORT_SCHEMA,
                                 supports_response=SupportsResponse.ONLY)
    async_register_admin_service(hass, DOMAIN, SERVICE_EXPORT_STARTEN, _starten, schema=_EXPORT_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    async_register_admin_service(hass, DOMAIN, SERVICE_EXPORT_ABBRECHEN, _abbrechen,
                                 schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
                                 supports_response=SupportsResponse.OPTIONAL)


async def _eintrag_geaendert(hass: HomeAssistant, entry: LzsConfigEntry) -> None:
    """Optionen geändert: Regeln neu aufbauen, ohne Verbindung oder Puffer anzufassen. Verbindung geändert: neu laden."""
    lz = entry.runtime_data
    if lz.daten_stand != dict(entry.data):
        lz.daten_stand = dict(entry.data)
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    if lz.optionen_stand == dict(entry.options):
        return
    # Mit Vorgaben vergleichen: Ältere Einträge haben die Logbuch-Schlüssel noch nicht
    # gespeichert; die erste Optionsänderung schreibt die Vorgaben dazu, das ist kein Wechsel.
    alt = {**DEFAULT_OPTIONS, **lz.optionen_stand}
    neu = optionen(entry)
    alt_lb = (alt.get(OPT_LOGBUCH), alt.get(OPT_LOGBUCH_DB))
    lz.optionen_stand = dict(entry.options)
    await lz.schreiber.optionen_anwenden(neu)
    if alt_lb != (neu.get(OPT_LOGBUCH), neu.get(OPT_LOGBUCH_DB)):
        await _logbuch_stoppen(entry)
        await _logbuch_starten(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: LzsConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        # 0.1.40: Reihenfolge wie beim HA-Stopp – erst letzter Lieferlauf, dann Logbuch abschließen
        try:
            if entry.runtime_data.einleser is not None:
                await entry.runtime_data.einleser.stoppen()
            if entry.runtime_data.ausgeber is not None:
                await entry.runtime_data.ausgeber.stoppen()
            await entry.runtime_data.schreiber.stoppen()
        finally:
            await _logbuch_stoppen(entry)
        await entry.runtime_data.db.schliessen()
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: LzsConfigEntry) -> None:
    """Eintrag gelöscht (0.1.67): Reparatur-Meldung und Dateien mitnehmen. Vorher blieb beides liegen."""
    schema_meldung_weg(hass, entry)
    await hinterlassen.entfernt(hass, entry)
