"""Einrichtung und Optionen (Filter, ungültige Werte, Allgemein, Art, Vorschau)."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    BETA,
    BETA_MODES,
    CONF_DATABASE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SCHEMA,
    CONF_SSL,
    CONF_SSL_CA,
    CONF_USERNAME,
    DEFAULT_DATABASE,
    DEFAULT_OPTIONS,
    DEFAULT_PORT,
    DEFAULT_SCHEMA,
    DOMAIN,
    INVALID_MODES,
    NAME,
    OPT_ART_LETZTER,
    OPT_ART_MITTEL,
    OPT_BETA_ACTIVE,
    OPT_BETA_LABEL,
    OPT_BETA_MODE,
    OPT_BETA_WINDOW_LEN,
    OPT_BETA_WINDOW_START,
    OPT_BUFFER_MAX,
    OPT_WARTESCHLANGE_MB,
    OPT_DEFAULT,
    OPT_DROP_ENTITIES,
    OPT_DROP_LABELS,
    OPT_IGNORE_ATTR_ONLY,
    OPT_INTERVAL,
    OPT_INVALID_MODE,
    OPT_FEHLER_AUSNAHMEN,
    OPT_FEHLER_ENTITAETEN,
    OPT_LOGBUCH,
    OPT_LOGBUCH_DB,
    OPT_NOTFALL_FREI,
    OPT_INVALID_STATES,
    OPT_MARK_ENTITIES,
    OPT_MARK_LABELS,
    OPT_NULL_ENTITIES,
    OPT_NULL_LABELS,
    OPT_STARTSPERRE,
    OPT_STORE_ATTRIBUTES,
    OPT_ATTR_ENTITIES,
    OPT_ATTR_GLOBS,
    OPT_ATTR_LABELS,
)
from .db import (
    SSL_BEVORZUGT,
    SSL_GEPRUEFT,
    SSL_MODI,
    Datenbank,
    SchemaFehler,
    Verbindungsdaten,
    ist_zertifikatsfehler,
    ssl_kontext,
)
from .logik import Fakten, Regeln, ausnahme_gueltig, entscheide, host_normalisieren, schema_gueltig


def _eindeutige_id(daten: dict) -> str:
    return (f"{host_normalisieren(daten[CONF_HOST])}:{int(daten[CONF_PORT])}/"
            f"{daten[CONF_DATABASE].strip()}/{daten[CONF_SCHEMA].strip()}")


def _bereinigen(daten: dict) -> dict:
    d = dict(daten)
    if CONF_HOST in d:
        d[CONF_HOST] = host_normalisieren(d[CONF_HOST])
    for k in (CONF_DATABASE, CONF_SCHEMA, CONF_USERNAME, CONF_SSL_CA):
        if k in d and isinstance(d[k], str):
            d[k] = d[k].strip()
    if not d.get(CONF_SSL_CA):
        d.pop(CONF_SSL_CA, None)   # leer: nicht speichern (bestehende Einträge bleiben gleich)
    return d


def _ca_absolut(hass, daten: dict) -> dict:
    """CA-Datei relativ zum HA-Konfigurationsordner angeben dürfen, absolut speichern."""
    ca = daten.get(CONF_SSL_CA)
    if ca and not os.path.isabs(ca):
        daten = {**daten, CONF_SSL_CA: hass.config.path(ca)}
    return daten


def _mehrfach_entitaet() -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(multiple=True))


def _mehrfach_label() -> selector.LabelSelector:
    return selector.LabelSelector(selector.LabelSelectorConfig(multiple=True))


def _freitext_liste() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[], multiple=True, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN
        )
    )


def _listenfeld(key: str, wert) -> vol.Optional:
    """Mehrfachfeld mit dem bisherigen Stand als Vorschlag, nicht als Vorgabe.

    0.1.59: Eine geleerte Label-Liste schickt HA nicht mit (Oberfläche: ha-selector-label). Mit einer Vorgabe setzte
    das Formular dafür still die alte Liste wieder ein – das letzte Label ließ sich nicht entfernen und nicht in
    eine andere Liste verschieben („steht in zwei Listen“).
    """
    return vol.Optional(key, description={"suggested_value": list(wert or [])})


def _auswahl(optionen: tuple[str, ...], key: str) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(optionen), translation_key=key, mode=selector.SelectSelectorMode.LIST
        )
    )


async def _pruefen(daten: dict) -> str | None:
    if not schema_gueltig(daten[CONF_SCHEMA]):
        return "schema_name"
    if not 1 <= int(daten[CONF_PORT]) <= 65535:
        return "port"
    db = Datenbank(
        Verbindungsdaten(
            host=daten[CONF_HOST], port=int(daten[CONF_PORT]), database=daten[CONF_DATABASE],
            user=daten[CONF_USERNAME], password=daten[CONF_PASSWORD], schema=daten[CONF_SCHEMA],
            ssl=daten.get(CONF_SSL, SSL_BEVORZUGT), ssl_ca=daten.get(CONF_SSL_CA) or "",
        ),
        quelle=f"ha_{DOMAIN}_einrichtung",
    )
    modus, ca = daten.get(CONF_SSL, SSL_BEVORZUGT), daten.get(CONF_SSL_CA) or ""
    if modus in SSL_GEPRUEFT and ca:
        try:   # CA-Datei vorab laden: eigener Fehler statt "keine Verbindung"
            await asyncio.get_running_loop().run_in_executor(None, ssl_kontext, modus, ca)
        except (OSError, ValueError):
            return "ssl_ca"
    try:
        await db.verbinden()
    except Exception as err:  # noqa: BLE001
        return "ssl_zertifikat" if ist_zertifikatsfehler(err) else "keine_verbindung"
    try:
        await db.schema_pruefen()
    except SchemaFehler:
        return "schema"
    except Exception:  # noqa: BLE001
        return "keine_verbindung"
    finally:
        await db.schliessen()
    return None


class LzsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Einrichtung: Verbindung zum db-server."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        fehler: dict[str, str] = {}
        if user_input is not None:
            user_input = _ca_absolut(self.hass, _bereinigen(user_input))
            await self.async_set_unique_id(_eindeutige_id(user_input))
            self._abort_if_unique_id_configured()
            if (f := await _pruefen(user_input)) is None:
                return self.async_create_entry(
                    title=f"{NAME} ({user_input[CONF_SCHEMA]})",
                    data=user_input,
                    options=dict(DEFAULT_OPTIONS),
                )
            fehler["base"] = f

        vorgabe = user_input or {}
        schema = vol.Schema({
            vol.Required(CONF_HOST, description={"suggested_value": vorgabe.get(CONF_HOST)}): str,
            vol.Required(CONF_PORT, default=vorgabe.get(CONF_PORT, DEFAULT_PORT)): int,
            vol.Required(CONF_DATABASE, default=vorgabe.get(CONF_DATABASE, DEFAULT_DATABASE)): str,
            vol.Required(CONF_SCHEMA, default=vorgabe.get(CONF_SCHEMA, DEFAULT_SCHEMA)): str,
            vol.Required(CONF_USERNAME, default=vorgabe.get(CONF_USERNAME, f"{DEFAULT_SCHEMA}_writer")): str,
            vol.Required(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_SSL, default=vorgabe.get(CONF_SSL, SSL_BEVORZUGT)): _auswahl(SSL_MODI, "ssl"),
            vol.Optional(CONF_SSL_CA, description={"suggested_value": vorgabe.get(CONF_SSL_CA, "")}): str,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=fehler)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Verbindung ändern (z. B. neues Passwort, anderer Server)."""
        entry = self._get_reconfigure_entry()
        fehler: dict[str, str] = {}
        if user_input is not None:
            # 0.1.59: Ein geleertes Textfeld schickt HA gar nicht mit – fehlt die CA-Datei, ist sie entfernt
            daten = _ca_absolut(self.hass, _bereinigen({**entry.data, CONF_SSL_CA: "", **user_input}))
            neue_id = _eindeutige_id(daten)
            # Gleiche Verbindung schon als anderer Eintrag vorhanden? Dann nicht doppeln.
            andere = [e for e in self._async_current_entries(include_ignore=False)
                      if e.entry_id != entry.entry_id and e.unique_id == neue_id]
            if andere:
                return self.async_abort(reason="already_configured")
            if (f := await _pruefen(daten)) is None:
                # 0.1.62: Neu geladen wird im Zuhörer (_eintrag_geaendert), wie HA es verlangt – async_update_reload_and_abort
                # daneben meldet es als Fehler der Integration. Ohne Zuhörer (Eintrag nicht geladen) oder ohne Änderung von hier.
                # Vorher festhalten: Der Zuhörer läuft schon in async_update_entry los und kann danach entladen sein.
                laedt_selbst = bool(entry.update_listeners) and dict(entry.data) != daten
                self.hass.config_entries.async_update_entry(entry, unique_id=neue_id, data=daten)
                if not laedt_selbst:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")
            fehler["base"] = f
        # 0.1.61: Nach einem Fehler stehen die eigenen Eingaben wieder da (vorher die alten Werte des Eintrags)
        d = entry.data if user_input is None else daten
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=d[CONF_HOST]): str,
            vol.Required(CONF_PORT, default=d[CONF_PORT]): int,
            vol.Required(CONF_USERNAME, default=d[CONF_USERNAME]): str,
            vol.Required(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_SSL, default=d.get(CONF_SSL, SSL_BEVORZUGT)): _auswahl(SSL_MODI, "ssl"),
            # Vorschlag statt Vorgabe: Eine Vorgabe setzte HA beim Leeren still wieder ein
            vol.Optional(CONF_SSL_CA, description={"suggested_value": d.get(CONF_SSL_CA, "")}): str,
        })
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=fehler)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LzsOptionsFlow()


class LzsOptionsFlow(OptionsFlow):
    """Regelwerk in der HA-Oberfläche. Wirkt sofort, ohne Neustart."""

    def _opt(self) -> dict:
        return {**DEFAULT_OPTIONS, **self.config_entry.options}

    def _mit_eingabe(self, user_input: dict | None, felder: tuple[str, ...]) -> dict:
        """Optionen mit den Eingaben eines Formulars. Geleerte Mehrfachfelder kommen teils gar nicht mit – dann leer."""
        neu = self._opt()
        if user_input is not None:
            for k in felder:
                neu[k] = user_input.get(k, [] if isinstance(DEFAULT_OPTIONS.get(k), list) else DEFAULT_OPTIONS.get(k))
        return neu

    def _speichern(self, user_input: dict, felder: tuple[str, ...]) -> ConfigFlowResult:
        return self.async_create_entry(data=self._mit_eingabe(user_input, felder))

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menue = ["einschliessen", "ausschliessen", "ungueltig", "art", "allgemein", "notfall", "vorschau"]
        if BETA:
            menue.append("beta")
        return self.async_show_menu(step_id="init", menu_options=menue)

    def _filter_schema(self, prefix: str) -> vol.Schema:
        o = self._opt()
        felder = {
            f"{prefix}_entities": _mehrfach_entitaet(),
            f"{prefix}_labels": _mehrfach_label(),
            f"{prefix}_devices": selector.DeviceSelector(selector.DeviceSelectorConfig(multiple=True)),
            f"{prefix}_areas": selector.AreaSelector(selector.AreaSelectorConfig(multiple=True)),
            f"{prefix}_domains": _freitext_liste(),
            f"{prefix}_globs": _freitext_liste(),
        }
        return vol.Schema({
            _listenfeld(k, o.get(k)): sel for k, sel in felder.items()
        })

    async def async_step_einschliessen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        felder = ("inc_entities", "inc_labels", "inc_devices", "inc_areas", "inc_domains", "inc_globs")
        if user_input is not None:
            return self._speichern(user_input, (*felder, OPT_DEFAULT))
        schema = self._filter_schema("inc").extend({
            vol.Required(OPT_DEFAULT, default=self._opt()[OPT_DEFAULT]): _auswahl(("alles", "nichts"), "standard"),
        })
        return self.async_show_form(step_id="einschliessen", data_schema=schema)

    async def async_step_ausschliessen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        felder = ("exc_entities", "exc_labels", "exc_devices", "exc_areas", "exc_domains", "exc_globs")
        if user_input is not None:
            return self._speichern(user_input, felder)
        return self.async_show_form(step_id="ausschliessen", data_schema=self._filter_schema("exc"))

    async def async_step_ungueltig(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        felder = (OPT_INVALID_STATES, OPT_INVALID_MODE, OPT_MARK_ENTITIES, OPT_MARK_LABELS,
                  OPT_NULL_ENTITIES, OPT_NULL_LABELS, OPT_DROP_ENTITIES, OPT_DROP_LABELS, OPT_FEHLER_AUSNAHMEN)
        fehler: dict[str, str] = {}
        if user_input is not None:
            aus = [str(m).strip() for m in user_input.get(OPT_FEHLER_AUSNAHMEN) or [] if str(m).strip()]
            if self._opt().get(OPT_FEHLER_AUSNAHMEN) is None and not aus:
                # Noch nie gesetzt und leer gelassen: weiter aus der DB übernehmen, nicht leeren
                user_input[OPT_FEHLER_AUSNAHMEN] = None
            else:
                user_input[OPT_FEHLER_AUSNAHMEN] = aus
                if any(not ausnahme_gueltig(m) for m in aus):
                    fehler[OPT_FEHLER_AUSNAHMEN] = "ausnahme_ungueltig"
            # Eine Entität / ein Label hat genau einen Modus. Sonst gewänne still der
            # vorsichtigste (logik.ModusRegeln), während die UI alle Häkchen zeigt.
            doppelt = set()
            for gruppe in ((OPT_MARK_ENTITIES, OPT_NULL_ENTITIES, OPT_DROP_ENTITIES),
                           (OPT_MARK_LABELS, OPT_NULL_LABELS, OPT_DROP_LABELS)):
                gesehen: set[str] = set()
                for k in gruppe:
                    werte = set(user_input.get(k) or [])
                    doppelt |= gesehen & werte
                    gesehen |= werte
            if not doppelt and not fehler:
                return self._speichern(user_input, felder)
            if doppelt:
                fehler["base"] = "ungueltig_doppelt"
        o = self._mit_eingabe(user_input, felder)
        schema = vol.Schema({
            _listenfeld(OPT_INVALID_STATES, o.get(OPT_INVALID_STATES)): _freitext_liste(),
            vol.Required(OPT_INVALID_MODE, default=o[OPT_INVALID_MODE]): _auswahl(INVALID_MODES, "modus"),
            _listenfeld(OPT_MARK_ENTITIES, o.get(OPT_MARK_ENTITIES)): _mehrfach_entitaet(),
            _listenfeld(OPT_MARK_LABELS, o.get(OPT_MARK_LABELS)): _mehrfach_label(),
            _listenfeld(OPT_NULL_ENTITIES, o.get(OPT_NULL_ENTITIES)): _mehrfach_entitaet(),
            _listenfeld(OPT_NULL_LABELS, o.get(OPT_NULL_LABELS)): _mehrfach_label(),
            _listenfeld(OPT_DROP_ENTITIES, o.get(OPT_DROP_ENTITIES)): _mehrfach_entitaet(),
            _listenfeld(OPT_DROP_LABELS, o.get(OPT_DROP_LABELS)): _mehrfach_label(),
            _listenfeld(OPT_FEHLER_AUSNAHMEN, o.get(OPT_FEHLER_AUSNAHMEN)): _freitext_liste(),
        })
        return self.async_show_form(step_id="ungueltig", data_schema=schema, errors=fehler)

    async def async_step_art(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        felder = (OPT_ART_LETZTER, OPT_ART_MITTEL)
        fehler: dict[str, str] = {}
        if user_input is not None:
            doppelt = set(user_input.get(OPT_ART_LETZTER) or []) & set(user_input.get(OPT_ART_MITTEL) or [])
            if not doppelt:
                return self._speichern(user_input, felder)
            fehler["base"] = "art_doppelt"
        o = self._mit_eingabe(user_input, felder)
        schema = vol.Schema({
            _listenfeld(OPT_ART_LETZTER, o.get(OPT_ART_LETZTER)): _mehrfach_entitaet(),
            _listenfeld(OPT_ART_MITTEL, o.get(OPT_ART_MITTEL)): _mehrfach_entitaet(),
        })
        return self.async_show_form(step_id="art", data_schema=schema, errors=fehler)

    async def async_step_allgemein(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        felder = (OPT_IGNORE_ATTR_ONLY, OPT_STORE_ATTRIBUTES, OPT_ATTR_ENTITIES, OPT_ATTR_LABELS,
                  OPT_ATTR_GLOBS, OPT_INTERVAL, OPT_BUFFER_MAX, OPT_WARTESCHLANGE_MB, OPT_STARTSPERRE, OPT_FEHLER_ENTITAETEN, OPT_LOGBUCH, OPT_LOGBUCH_DB)
        if user_input is not None:
            db = str(user_input.get(OPT_LOGBUCH_DB) or "").strip()
            if not schema_gueltig(db):
                return self.async_show_form(step_id="allgemein", data_schema=self._allgemein_schema(self._mit_eingabe(user_input, felder)),
                                            errors={OPT_LOGBUCH_DB: "logbuch_db_ungueltig"})
            user_input[OPT_LOGBUCH_DB] = db
            user_input[OPT_INTERVAL] = int(user_input[OPT_INTERVAL])
            user_input[OPT_BUFFER_MAX] = int(user_input[OPT_BUFFER_MAX])
            user_input[OPT_WARTESCHLANGE_MB] = int(user_input[OPT_WARTESCHLANGE_MB])
            user_input[OPT_STARTSPERRE] = int(user_input[OPT_STARTSPERRE])
            return self._speichern(user_input, felder)
        return self.async_show_form(step_id="allgemein", data_schema=self._allgemein_schema(self._opt()))

    def _allgemein_schema(self, o: dict) -> vol.Schema:
        return vol.Schema({
            vol.Required(OPT_IGNORE_ATTR_ONLY, default=o[OPT_IGNORE_ATTR_ONLY]): selector.BooleanSelector(),
            vol.Required(OPT_STORE_ATTRIBUTES, default=o[OPT_STORE_ATTRIBUTES]): selector.BooleanSelector(),
            _listenfeld(OPT_ATTR_ENTITIES, o.get(OPT_ATTR_ENTITIES)): _mehrfach_entitaet(),
            _listenfeld(OPT_ATTR_LABELS, o.get(OPT_ATTR_LABELS)): _mehrfach_label(),
            _listenfeld(OPT_ATTR_GLOBS, o.get(OPT_ATTR_GLOBS)): _freitext_liste(),
            vol.Required(OPT_INTERVAL, default=o[OPT_INTERVAL]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=30, step=1, unit_of_measurement="s",
                                              mode=selector.NumberSelectorMode.SLIDER)
            ),
            vol.Required(OPT_BUFFER_MAX, default=o[OPT_BUFFER_MAX]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=10_000, max=2_000_000, step=10_000,
                                              mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(OPT_WARTESCHLANGE_MB, default=o.get(OPT_WARTESCHLANGE_MB, 100)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=10, max=2000, step=10, unit_of_measurement="MB",
                                              mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(OPT_STARTSPERRE, default=o[OPT_STARTSPERRE]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=600, step=10, unit_of_measurement="s",
                                              mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(OPT_FEHLER_ENTITAETEN, default=bool(o.get(OPT_FEHLER_ENTITAETEN))): selector.BooleanSelector(),
            vol.Required(OPT_LOGBUCH, default=bool(o.get(OPT_LOGBUCH))): selector.BooleanSelector(),
            vol.Required(OPT_LOGBUCH_DB, default=o.get(OPT_LOGBUCH_DB) or "lzs_logbuch"): selector.TextSelector(),
        })

    async def async_step_notfall(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """0.1.54: Notfall-API am db-server freigeben oder sperren (Standard: gesperrt)."""
        if user_input is not None:
            user_input[OPT_NOTFALL_FREI] = bool(user_input.get(OPT_NOTFALL_FREI))
            return self._speichern(user_input, (OPT_NOTFALL_FREI,))
        rt = getattr(self.config_entry, "runtime_data", None)
        schreiber = getattr(rt, "schreiber", None)
        stand = (schreiber.stats.get("notfall_api") if schreiber is not None else None) or "noch nicht abgeglichen"
        schema = self.config_entry.data.get(CONF_SCHEMA, "")
        return self.async_show_form(
            step_id="notfall",
            data_schema=vol.Schema({
                vol.Required(OPT_NOTFALL_FREI, default=bool(self._opt().get(OPT_NOTFALL_FREI))): selector.BooleanSelector(),
            }),
            description_placeholders={"stand": stand, "schema": f"{schema}_notfall"},
        )

    async def async_step_vorschau(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_init()
        regeln = Regeln.aus_optionen(self._opt())
        lz = getattr(self.config_entry, "runtime_data", None)
        alle = sorted(self.hass.states.async_entity_ids())
        if lz is not None:
            s = lz.schreiber
            # 0.1.61: mit „Immer senden“, „Nie senden“ und Profilen – vorher nur die Filterregeln, die Zahl
            # stimmte dann nicht mit dem überein, was wirklich gespeichert wird
            gespeichert = [e for e in alle if s.nach_einstellungen(e)]
            beta_jetzt = sum(1 for e in alle if s.wird_geschrieben(e, zeitfenster_pruefen=False))
        else:
            gespeichert = [e for e in alle if entscheide(regeln, Fakten(entity_id=e))]
            beta_jetzt = 0
        gespeichert_set = set(gespeichert)
        nicht = [e for e in alle if e not in gespeichert_set]
        beispiel = "\n".join(f"- {e}" for e in nicht[:30]) or "- (keine)"
        if len(nicht) > 30:
            beispiel += f"\n- … und {len(nicht) - 30} weitere"
        return self.async_show_form(
            step_id="vorschau",
            data_schema=vol.Schema({}),
            description_placeholders={
                "gespeichert": str(len(gespeichert)),
                "gesamt": str(len(alle)),
                "nicht_liste": beispiel,
                "beta": (f"Beta schreibt gerade: **{beta_jetzt}** Entitäten "
                         "(Beta-Modus und Test-Label berücksichtigt).\n\n") if BETA else "",
            },
        )

    async def async_step_beta(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        felder = (OPT_BETA_ACTIVE, OPT_BETA_MODE, OPT_BETA_LABEL, OPT_BETA_WINDOW_START, OPT_BETA_WINDOW_LEN)
        if user_input is not None:
            user_input[OPT_BETA_WINDOW_START] = int(user_input[OPT_BETA_WINDOW_START])
            user_input[OPT_BETA_WINDOW_LEN] = int(user_input[OPT_BETA_WINDOW_LEN])
            return self._speichern(user_input, felder)
        o = self._opt()
        schema = vol.Schema({
            vol.Required(OPT_BETA_ACTIVE, default=o[OPT_BETA_ACTIVE]): selector.BooleanSelector(),
            vol.Required(OPT_BETA_MODE, default=o[OPT_BETA_MODE]): _auswahl(BETA_MODES, "beta_modus"),
            vol.Required(OPT_BETA_LABEL, default=o[OPT_BETA_LABEL]): selector.LabelSelector(),
            vol.Required(OPT_BETA_WINDOW_START, default=o[OPT_BETA_WINDOW_START]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=59, step=1, unit_of_measurement="min")
            ),
            vol.Required(OPT_BETA_WINDOW_LEN, default=o[OPT_BETA_WINDOW_LEN]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=1, max=60, step=1, unit_of_measurement="min")
            ),
        })
        return self.async_show_form(step_id="beta", data_schema=schema)
