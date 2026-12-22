"""Langzeitspeicher – speichert HA-Zustände effizient in TimescaleDB."""

from __future__ import annotations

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
    SERVICE_PROFIL_LOESCHEN,
    SERVICE_PROFIL_PRUEFEN,
    SERVICE_PROFIL_SETZEN,
    SERVICE_PROFIL_ZIEL,
    SERVICE_IMPORT_ABBRECHEN,
    SERVICE_IMPORT_STARTEN,
    SERVICE_IMPORT_VORSCHAU,
    SERVICE_QUARANTAENE,
    SERVICE_REGEL_AENDERN,
    SERVICE_REGEL_ERKLAEREN,
    SERVICE_REGEL_SETZEN,
    WERTE_SETZBAR,
)
from .db import SSL_BEVORZUGT, Datenbank, SchemaFehler, Verbindungsdaten
from .einlesen import Einleser, angaben_pruefen
from .einlesen_logik import FILTER, MODI, QUELLEN
from .logbuch import Logbuch
from .logik import (
    PRIO_MAX,
    PRIO_MIN,
    ausnahme_gueltig,
    profil_id_aus_name,
    profil_pruefen,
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
    logbuch: Logbuch | None = None
    einleser: Einleser | None = None   # 0.1.45: Import aus dem HA-Recorder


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
    try:
        db = Datenbank(verbindungsdaten(dict(entry.data)), quelle=f"ha_{DOMAIN}")
    except SchemaFehler as err:
        schema_meldung(hass, entry, err, laeuft=False)
        raise ConfigEntryError(str(err)) from err

    schreiber: Schreiber | None = None
    try:
        await db.verbinden()
        await db.schema_pruefen()
        schreiber = Schreiber(hass, db, optionen(entry), entry.entry_id)
        await schreiber.starten()
    except SchemaFehler as err:
        await _aufraeumen(db, schreiber)
        # Nicht losschreiben, wenn Integration und Schema nicht zusammenpassen –
        # und das deutlich melden (Reparaturen), nicht nur auf der Integrationsseite
        schema_meldung(hass, entry, err, laeuft=False)
        raise ConfigEntryError(str(err)) from err
    except Exception as err:  # noqa: BLE001 – db-server nicht erreichbar
        await _aufraeumen(db, schreiber)
        # 0.1.33: trotzdem starten und puffern (Warteschlange auf der Platte), statt bis
        # zur Rückkehr des db-servers gar nichts aufzuzeichnen
        schreiber = Schreiber(hass, db, optionen(entry), entry.entry_id)
        try:
            await schreiber.starten(offline_grund=str(err) or type(err).__name__)
        except Exception as err2:  # noqa: BLE001 – z. B. Speicher nicht lesbar
            await _aufraeumen(db, schreiber)
            raise ConfigEntryNotReady(f"db-server nicht bereit: {err}; offline nicht startbar: {err2}") from err2
        _LOGGER.warning("db-server beim Start nicht erreichbar (%s) – starte offline und puffere", err)

    entry.runtime_data = Laufzeit(db=db, schreiber=schreiber, optionen_stand=dict(entry.options),
                                  einleser=Einleser(hass, schreiber, entry.entry_id))
    if not schreiber.offline:
        schreiber.schema_freigeben()
        schema_meldung_weg(hass, entry)
    try:
        await _logbuch_starten(hass, entry)
        await schreiber.zustand_abfragen()
        entry.async_on_unload(
            async_track_time_interval(hass, _zustand_takt(hass, entry), timedelta(minutes=10))
        )
        entry.async_on_unload(entry.add_update_listener(_optionen_geaendert))
        _dienste_registrieren(hass)

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        # 0.1.45: unterbrochenen Import fortsetzen (wartet selbst auf Recorder und db-server)
        await entry.runtime_data.einleser.fortsetzen()
    except Exception:
        # 0.1.23: Scheitert der Rest des Einrichtens, Schreiber und DB-Pool wieder schliessen –
        # sonst hoerte beim Neuversuch ein zweiter Schreiber auf denselben Event-Bus.
        # 0.1.34: starten() war erfolgreich, der Schreiber hat also schon Werte gepuffert –
        # wie beim Entladen stoppen (letzter Lieferversuch + Sicherung), nicht nur abmelden.
        # 0.1.40: erst der Schreiber (sein letzter Lauf kann noch Logbuch-Einträge erzeugen), dann das Logbuch
        try:
            await entry.runtime_data.einleser.stoppen()
            await schreiber.stoppen()
        except Exception as err:  # noqa: BLE001 – Fehler des Einrichtens hat Vorrang
            _LOGGER.warning("Schreiber nach gescheitertem Einrichten nicht sauber beendet: %s", err)
            schreiber.abmelden()
        await _logbuch_stoppen(entry)
        await db.schliessen()
        raise
    return True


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
        opt = {**DEFAULT_OPTIONS, **e.options}
        if liste == OPT_FEHLER_AUSNAHMEN:
            falsch = [w for w in werte if not ausnahme_gueltig(w)]
            if aktion == "hinzufuegen" and falsch:
                raise ServiceValidationError(
                    f"Ungültiges Muster: {', '.join(falsch)} (Form domain.objekt, Platzhalter nur *)")
            if opt.get(liste) is None:
                # Noch nie in HA gesetzt: erst den DB-Stand übernehmen, sonst würde er beim
                # nächsten Abgleich durch diese eine Änderung ersetzt
                try:
                    opt[liste] = await e.runtime_data.schreiber.db.fehler_ausnahmen_lesen()
                except Exception as err:  # noqa: BLE001
                    raise ServiceValidationError(
                        f"Ausnahmen aus der DB noch nicht übernommen (SQL 843 eingespielt?): {err}") from err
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

    def _profile(e) -> list[dict]:
        return [dict(p) for p in ({**DEFAULT_OPTIONS, **e.options}.get(OPT_PROFILE) or []) if isinstance(p, dict)]

    def _profile_speichern(e, liste: list[dict]) -> None:
        liste.sort(key=lambda p: int(p.get("prio", 999)))
        hass.config_entries.async_update_entry(e, options={**DEFAULT_OPTIONS, **e.options, OPT_PROFILE: liste})

    async def _profil_setzen(call: ServiceCall) -> ServiceResponse:
        e = _eintrag_fuer(hass, call)
        liste = _profile(e)
        neu = dict(call.data["profil"])
        pid = str(neu.get("id") or "").strip()
        alt = next((p for p in liste if p.get("id") == pid), None) if pid else None
        if pid and alt is None:
            raise ServiceValidationError(f"Kein Profil mit id {pid}")
        if alt is None:
            pid = profil_id_aus_name(str(neu.get("name") or ""), {p.get("id") for p in liste})
        profil = {"name": "", "prio": None, "art": "sperre", "was": "fehler",
                  "wann": {"typ": "immer"}, "mindestdauer": 0, "ziele": [], **(alt or {}), **neu, "id": pid}
        profil["name"] = str(profil.get("name") or "").strip()
        try:
            profil["prio"] = int(profil["prio"])
            profil["mindestdauer"] = int(profil.get("mindestdauer") or 0)
        except (TypeError, ValueError) as err:
            raise ServiceValidationError("Prio und Mindestdauer sind ganze Zahlen") from err
        if profil["art"] != "sperre" or profil["was"] != "fehler":
            profil["mindestdauer"] = 0
        profil["ziele"] = list(dict.fromkeys(str(z).strip() for z in profil.get("ziele") or [] if str(z).strip()))
        andere = [p for p in liste if p.get("id") != pid]
        fehler = profil_pruefen(profil, andere)
        if fehler:
            raise ServiceValidationError("Profil nicht gespeichert: " + "; ".join(fehler))
        _profile_speichern(e, [*andere, profil])
        return {"id": pid}

    async def _profil_loeschen(call: ServiceCall) -> None:
        e = _eintrag_fuer(hass, call)
        liste = _profile(e)
        rest = [p for p in liste if p.get("id") != call.data["id"]]
        if len(rest) == len(liste):
            raise ServiceValidationError(f"Kein Profil mit id {call.data['id']}")
        _profile_speichern(e, rest)

    async def _profil_ziel(call: ServiceCall) -> None:
        e = _eintrag_fuer(hass, call)
        liste = _profile(e)
        p = next((x for x in liste if x.get("id") == call.data["id"]), None)
        if p is None:
            raise ServiceValidationError(f"Kein Profil mit id {call.data['id']}")
        werte = [str(w).strip() for w in call.data["werte"] if str(w).strip()]
        ziele = list(p.get("ziele") or [])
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
        prio_belegt = sorted(int(p.prio) for p in s.profile)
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
})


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


async def _optionen_geaendert(hass: HomeAssistant, entry: LzsConfigEntry) -> None:
    """Optionen geändert: Regeln neu aufbauen, ohne Verbindung oder Puffer anzufassen."""
    lz = entry.runtime_data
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
            await entry.runtime_data.schreiber.stoppen()
        finally:
            await _logbuch_stoppen(entry)
        await entry.runtime_data.db.schliessen()
    return ok
