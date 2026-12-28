"""Diagnose-Sensoren fürs Server-Board."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    BETA, DOMAIN, SCHEMA_VERSION_MAX, SCHEMA_VERSION_MIN, VERSION, VERSION_ERSTELLT,
)
from .db import tls_ampel
from .const import LISTEN_EDITIERBAR, OPT_BETA_LABEL, OPT_BETA_MODE, WERTE_SETZBAR
from .entity import LzsEntitaet
from .schreiber import Schreiber


@dataclass(frozen=True, kw_only=True)
class LzsSensorBeschreibung(SensorEntityDescription):
    wert: Callable[[Schreiber], Any]
    attribute: Callable[[Schreiber], dict] | None = None


LISTE_MAX = 50      # Namen je Attribut, das im Recorder landet

SENSOREN: tuple[LzsSensorBeschreibung, ...] = (
    LzsSensorBeschreibung(
        key="version", name="Version",
        entity_category=EntityCategory.DIAGNOSTIC,
        wert=lambda s: VERSION,
        attribute=lambda s: {
            "erstellt": VERSION_ERSTELLT,
            "kanal": "beta" if BETA else "stabil",
            "schema_version": s.db.schema_info.get("version"),
            "schema_skript": s.db.schema_info.get("skript"),
            "schema_erstellt": s.db.schema_info.get("erstellt"),
            "schema_eingespielt": s.db.schema_info.get("eingespielt"),
            "schema_unterstuetzt": f"{SCHEMA_VERSION_MIN}-{SCHEMA_VERSION_MAX}",
        },
    ),
    LzsSensorBeschreibung(
        # 0.1.30: ok | zu_alt | zu_neu | unvollstaendig | fehlt | leer – alles außer ok
        # (0.1.33 dazu: offline – beim Start kein db-server, es wird gepuffert)
        # heißt: Lieferung angehalten, Werte bleiben im Puffer
        key="schema_status", name="Schema-Status",
        entity_category=EntityCategory.DIAGNOSTIC,
        wert=lambda s: s.schema_stand["status"],
        attribute=lambda s: {
            "liefern_angehalten": s.schema_sperre is not None or s.offline,
            "schema_version": s.db.version,
            "schema_version_server": getattr(s.db, "version_server", None),
            "schema_unterstuetzt": f"{SCHEMA_VERSION_MIN}-{SCHEMA_VERSION_MAX}",
            "fehlt": s.schema_stand.get("fehlt") or [],
            "meldung": s.schema_stand.get("meldung"),
            "hinweis": s.schema_stand.get("hinweis"),
            "sql_843": getattr(s.db, "mit_ausnahmen", None),
            "geprueft": s.schema_stand["geprueft"].isoformat() if s.schema_stand.get("geprueft") else None,
        },
    ),
    LzsSensorBeschreibung(
        # 0.1.38: TLS-Ampel der DB-Verbindung (alle 10 min mit dem DB-Zustand geprüft)
        key="tls", name="TLS-Ampel", icon="mdi:shield-lock-outline",
        device_class=SensorDeviceClass.ENUM, options=["gruen", "gelb", "rot"],
        wert=lambda s: tls_ampel(s.tls_stand, bool(getattr(s.db, "verbunden", False)) and not s.offline)[0],
        attribute=lambda s: {
            "grund": tls_ampel(s.tls_stand, bool(getattr(s.db, "verbunden", False)) and not s.offline)[1],
            **{k: s.tls_stand.get(k) for k in (
                "modus", "tls_version", "cipher", "zertifikat_nr", "zertifikat_cn", "aussteller",
                "gueltig_bis", "tage_rest", "fingerprint", "geprueft")},
        },
    ),
    LzsSensorBeschreibung(
        key="letzte_lieferung", name="Letzte Lieferung",
        device_class=SensorDeviceClass.TIMESTAMP,
        wert=lambda s: s.stats["letzte_lieferung"],
    ),
    LzsSensorBeschreibung(
        key="puffer", name="Puffer", native_unit_of_measurement="Zeilen",
        state_class=SensorStateClass.MEASUREMENT,
        wert=lambda s: s.puffer_laenge,
        attribute=lambda s: {"offene_lieferung": str(s.offen.id) if s.offen else None,
                             "versuche": s.offen.versuche if s.offen else 0},
    ),
    LzsSensorBeschreibung(
        # 0.1.31: alles noch nicht Gelieferte (Speicher + Platte); Attribute zur Platte
        key="warteschlange", name="Werte in Warteschlange", native_unit_of_measurement="Zeilen",
        state_class=SensorStateClass.MEASUREMENT,
        wert=lambda s: s.puffer_laenge,
        attribute=lambda s: {
            "davon_zaehler": s.warteschlange.zaehler + sum(1 for z in s.puffer if z.wichtig),
            "auf_platte_zeilen": s.warteschlange.zeilen,
            "auf_platte_mb": round(s.warteschlange.groesse / 1048576, 2),
            "pakete": len(s.warteschlange.pakete),
            "grenze_mb": s.opt.get("warteschlange_mb"),
            "aeltester_wert": (lambda a: a.isoformat() if a else None)(s.warteschlange.aeltester),
            "verworfen_momentanwerte": s.stats["verworfen_warteschlange"],
            "unlesbare_dateien": s.warteschlange.unlesbar,
            # 0.1.66: Pakete, die nicht sicher auf der Platte stehen (geliefert werden sie normal), und woran es liegt
            "nicht_festgeschrieben": len(s.warteschlange.ungesichert),
            "platte_fehler": s.warteschlange.festschreiben_fehler if s.warteschlange.ungesichert else None,
        },
    ),
    LzsSensorBeschreibung(
        key="schreibfehler", name="Schreibfehler",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        wert=lambda s: s.stats["schreibfehler"],
        attribute=lambda s: {"letzter_fehler": s.stats["letzter_fehler"],
                             # 0.1.67: höchstens 50 Namen. Ab gut 340 wurden die Attribute größer als 16 KB, und HA zeichnete keines mehr auf
                             "einheit_abweichend": s.stats["einheit_abweichend"][:LISTE_MAX],
                             "einheit_abweichend_anzahl": len(s.stats["einheit_abweichend"]),
                             # 0.1.57: Entitäten, die der db-server nicht registriert (Werte zurückgestellt)
                             "nicht_registrierbar": s.stats["nicht_registrierbar"][:LISTE_MAX],
                             "nicht_registrierbar_anzahl": len(s.stats["nicht_registrierbar"]),
                             "zurueckgestellt": s.stats["zurueckgestellt"]},
    ),
    LzsSensorBeschreibung(
        key="zeilen_gesamt", name="Geschriebene Zeilen", native_unit_of_measurement="Zeilen",
        state_class=SensorStateClass.TOTAL_INCREASING,
        wert=lambda s: s.stats["zeilen_gesamt"],
        attribute=lambda s: {
            "lieferungen": s.stats["lieferungen"],
            "verworfen_ungueltig": s.stats["verworfen_ungueltig"],
            "verworfen_start": s.stats["verworfen_start"],
            "null_markiert": s.stats["null_markiert"],
            "verworfen_puffer": s.stats["verworfen_puffer"],
            "startbestand": s.stats["startbestand"],
            "startbestand_beobachtet": s.stats["startbestand_beobachtet"],
            "zu_alt_abgetrennt": s.stats["zu_alt_abgetrennt"],
            "fehler_entitaeten_aktiv": s.fehler_aktiv,
            "fehler_geschrieben": s.stats["fehler_geschrieben"],
            "fehler_geschlossen_start": s.stats["fehler_geschlossen_start"],
            "ausfall_nach_startsperre": s.stats["ausfall_nach_startsperre"],
            "fehler_nachgetragen": s.stats["fehler_nachgetragen"],
            "fehler_ausnahmen_db": s.stats["fehler_ausnahmen_db"],
            "notfall_api": s.stats.get("notfall_api"),
        },
    ),
    LzsSensorBeschreibung(
        key="gespeicherte_entitaeten", name="Gespeicherte Entitäten", native_unit_of_measurement="Entitäten",
        wert=lambda s: s.stats["gespeicherte_entitaeten"],
        attribute=lambda s: {"gesamt": s.stats["entitaeten_gesamt"],
                             "nach_filterregeln": s.stats["nach_regeln"]},
    ),
    LzsSensorBeschreibung(
        key="quarantaene", name="Quarantäne", native_unit_of_measurement="Zeilen",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        wert=lambda s: s.quarantaene_zeilen,
        attribute=lambda s: {
            "lieferungen": len(s.quarantaene),
            "fehler": [l.letzter_fehler for l in s.quarantaene][:5],
        },
    ),
    LzsSensorBeschreibung(
        key="db_jobfehler", name="DB-Jobs mit Fehler",
        entity_category=EntityCategory.DIAGNOSTIC,
        wert=lambda s: s.stats["db_zustand"].get("jobs_fehler"),
        attribute=lambda s: {
            "jobs": s.stats["db_zustand"].get("jobs"),
            "verdichtung_rueckstand_h": s.stats["db_zustand"].get("verdichtung_rueckstand_h"),
            "uhr_abweichung_s": s.stats["db_zustand"].get("uhr_abweichung_s"),
            "fehlerhaft": [f"{j.get('proc_name')} ({j.get('hypertable_name')}): {j.get('last_run_status')}"
                           for j in s.stats["db_zustand"].get("jobs_fehler_liste", [])],
        },
    ),
    LzsSensorBeschreibung(
        key="zeilen_24h", name="Zeilen 24 h (DB)", native_unit_of_measurement="Zeilen",
        state_class=SensorStateClass.MEASUREMENT,
        wert=lambda s: s.stats["db_zustand"].get("zeilen_24h"),
        attribute=lambda s: {
            "lieferungen_24h": s.stats["db_zustand"].get("lieferungen_24h"),
            "abweichungen_24h": s.stats["db_zustand"].get("abweichungen_24h"),
        },
    ),
)


# Regeln fürs Board (Modul-Paket energie-atlas-lzs). Die Listen werden nicht im Recorder
# gespeichert: Sie ändern sich selten, wären aber bei jeder Änderung komplett drin.
REGEL_ATTRIBUTE = (*LISTEN_EDITIERBAR, *WERTE_SETZBAR, "entry_id", "dienst_domain", "beta",
                   "entitaeten_gesamt", "gespeichert", "nach_filterregeln", "beta_modus", "beta_label",
                   "profile", "profil_listen", "profil_konflikte", "profil_stand", "version")


def _regel_attribute(s: Schreiber) -> dict:
    o = s.opt
    a = {k: list(o.get(k) or []) for k in LISTEN_EDITIERBAR}
    a.update({k: o.get(k) for k in WERTE_SETZBAR})
    a.update({
        "entry_id": s.entry_id, "dienst_domain": DOMAIN, "beta": BETA,
        "entitaeten_gesamt": s.stats["entitaeten_gesamt"],
        "gespeichert": s.stats["gespeicherte_entitaeten"],
        "nach_filterregeln": s.stats["nach_regeln"],
        # Profile (0.1.29)
        "version": VERSION,
        "profile": s.profile_anzeige(),
        "profil_listen": s.profil_info.get("listen", {}),
        "profil_konflikte": s.profil_info.get("konflikte", [])[:20],
        "profil_stand": {k: s.stats[k] for k in ("fehler_verzoegert", "fehler_kurz_verworfen",
                                                 "fehler_im_fenster", "werte_im_fenster")},
    })
    if BETA:
        a["beta_modus"] = o.get(OPT_BETA_MODE)
        a["beta_label"] = o.get(OPT_BETA_LABEL)
    return a


REGEL_SENSOR = LzsSensorBeschreibung(
    key="regeln", name="Regeln", native_unit_of_measurement="Entitäten",
    entity_category=EntityCategory.DIAGNOSTIC,
    wert=lambda s: s.stats["nach_regeln"],
    attribute=_regel_attribute,
)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([*(LzsSensor(entry, b) for b in SENSOREN), LzsRegelSensor(entry, REGEL_SENSOR),
                        LzsLogbuchSensor(entry), LzsImportSensor(entry), LzsExportSensor(entry)])


class LzsExportSensor(LzsEntitaet, SensorEntity):
    """0.1.62: Stand des Exports in die HA-Langzeitstatistik
    (bereit/laeuft/wartet/fertig/konflikte/abgebrochen/fehler)."""

    _attr_icon = "mdi:database-export-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Ändert sich je Entität – nicht im Recorder ablegen (nur der Zustand ist von Dauer)
    _unrecorded_attributes = frozenset({
        "fortschritt", "entitaet_jetzt", "grund", "hinweise", "protokoll", "protokoll_eintraege",
        "entitaeten_fertig", "entitaeten_uebersprungen", "entitaeten_ohne_daten", "entitaeten_fehler", "stunden_geschrieben",
        "stunden_ueberschrieben", "schon_da", "gleich", "luecken", "negativ", "mit_minmax", "ohne_minmax",
        "abweichungen", "nicht_geschrieben", "ohne_anschluss", "unveraendert_ausgelassen", "nachlauf", "unsichere_zaehler", "statistik_neu",
        "nicht_statistikfaehig", "statistik_aus_logbuch", "statistik_nach_vorgabe",
        "konflikte", "stunden_ungeprueft", "uebersprungen_gruende", "teil",
    })

    def __init__(self, entry) -> None:
        super().__init__(entry, "export", "Export")

    @property
    def _stand(self) -> dict:
        aus = getattr(self.entry.runtime_data, "ausgeber", None)
        return aus.stand if aus is not None else {"zustand": "bereit"}

    @property
    def native_value(self):
        return self._stand.get("zustand")

    @property
    def extra_state_attributes(self) -> dict:
        return {k: v for k, v in self._stand.items() if k != "zustand"}


class LzsImportSensor(LzsEntitaet, SensorEntity):
    """0.1.45: Stand des Imports aus dem HA-Recorder (bereit/laeuft/wartet/fertig/abgebrochen/fehler)."""

    _attr_icon = "mdi:database-import-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Ändert sich je Fenster – nicht im Recorder ablegen (nur der Zustand ist von Dauer)
    _unrecorded_attributes = frozenset({
        "fortschritt", "bearbeitet_bis", "zone", "grund", "hinweise", "roh_zeilen", "fehler_zeilen",
        "archiv_stunden", "schon_da", "archiv_schon_da", "verworfen_datenfehler", "verworfen_ungueltig",
        "gesperrt", "nur_attribute", "zu_alt_uebersprungen", "fenster", "verworfen_start", "nachgeholt",
        "ziel_belegt", "luecken",
    })

    def __init__(self, entry) -> None:
        super().__init__(entry, "import", "Import")

    @property
    def _stand(self) -> dict:
        ein = getattr(self.entry.runtime_data, "einleser", None)
        return ein.stand if ein is not None else {"zustand": "bereit"}

    @property
    def native_value(self):
        return self._stand.get("zustand")

    @property
    def extra_state_attributes(self) -> dict:
        return {k: v for k, v in self._stand.items() if k != "zustand"}


class LzsLogbuchSensor(LzsEntitaet, SensorEntity):
    """Index-Gedächtnis (0.1.23): Zeitpunkt der letzten Index-Änderung, letzte Einträge als Attribut."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:book-clock-outline"
    # Die Liste ändert sich mit jedem Eintrag – nicht im Recorder ablegen
    _unrecorded_attributes = frozenset({"eintraege"})

    def __init__(self, entry) -> None:
        super().__init__(entry, "index_aenderung", "Letzte Index-Änderung")

    @property
    def _lb(self):
        return getattr(self.entry.runtime_data, "logbuch", None)

    @property
    def native_value(self):
        lb = self._lb
        return lb.letzte_aenderung if lb is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        lb = self._lb
        if lb is None:
            return {"status": "aus"}
        return {
            "status": lb.status,
            "datenbank": lb.datenbank_name,
            "eintraege_gesamt": lb.gesamt,
            "gesamt_veraltet": lb.gesamt_veraltet,
            "offen": lb.offen,
            "verworfen": lb.verworfen,
            "eintraege": lb.letzte,
        }


class LzsSensor(LzsEntitaet, SensorEntity):
    entity_description: LzsSensorBeschreibung

    def __init__(self, entry, beschreibung: LzsSensorBeschreibung) -> None:
        super().__init__(entry, beschreibung.key, beschreibung.name)
        self.entity_description = beschreibung

    @property
    def native_value(self):
        return self.entity_description.wert(self.schreiber)

    @property
    def extra_state_attributes(self) -> dict | None:
        if self.entity_description.attribute is None:
            return None
        return self.entity_description.attribute(self.schreiber)


class LzsRegelSensor(LzsSensor):
    """Alle Regeln als Attribute; nicht im Recorder."""

    _unrecorded_attributes = frozenset(REGEL_ATTRIBUTE)
