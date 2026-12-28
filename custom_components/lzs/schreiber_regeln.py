"""Schreiber, Entscheidung: Wird eine Entität gespeichert – und warum (nicht)?

wird_geschrieben ist die eine Entscheidung für Schreiben UND Anzeige. Die import_*-Fragen stellt der Import aus
dem Recorder (einlesen.py): dieselben Regeln, aber zu einem Zeitpunkt in der Vergangenheit.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from homeassistant.core import Event, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import (
    BETA,
    OPT_BETA_ACTIVE,
    OPT_BETA_LABEL,
    OPT_BETA_MODE,
    OPT_BETA_WINDOW_LEN,
    OPT_BETA_WINDOW_START,
    OPT_FEHLER_AUSNAHMEN,
    VORSCHAU_RUHE_S,
    VORSCHAU_SPAETESTENS_S,
)
from .logik import (
    ART_FREIGABE,
    FEHLER_OK,
    WAS_ATTRIBUTE,
    WAS_ENTITAET,
    WAS_FEHLER,
    Fakten,
    ausgeblendet,
    beta_erlaubt,
    entscheide,
    entscheide_grund,
    fehler_entitaet,
    ist_fehler_entitaet,
    ist_zaehler,
    merkmal_text,
    ziel_trifft,
)
from .schreiber_zeile import _IndexSicht


class RegelTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    def wird_geschrieben(self, entity_id: str, zeitfenster_pruefen: bool = True, zeit: datetime | None = None) -> bool:
        """Die eine Entscheidung für Schreiben UND Anzeige.

        Eigene Entitäten sind immer ausgeschlossen, egal welcher Beta-Modus gilt.
        zeit (0.1.64): Profile zu diesem Zeitpunkt statt jetzt prüfen.
        """
        if self.eigene_entitaet(entity_id):
            return False
        p = self.profil(entity_id, WAS_ENTITAET, zeit)
        if p.erlaubt is False:
            return False   # Nie senden / Sperre: auch im Beta-Betrieb
        if not BETA:
            return True if p.erlaubt else self.soll_speichern(entity_id)
        return self._beta_erlaubt(entity_id, (lambda: True) if p.erlaubt else (lambda: self.soll_speichern(entity_id)),
                                  dt_util.now().minute if zeitfenster_pruefen else None)

    def _beta_erlaubt(self, entity_id: str, nach_regeln: Callable[[], bool], minute: int | None = None) -> bool:
        return beta_erlaubt(
            aktiv=bool(self.opt.get(OPT_BETA_ACTIVE)),
            modus=self.opt.get(OPT_BETA_MODE),
            test_label=self.opt.get(OPT_BETA_LABEL),
            labels=self.fakten(entity_id).labels,
            minute=minute,
            fenster_start=int(self.opt.get(OPT_BETA_WINDOW_START, 0)),
            fenster_laenge=int(self.opt.get(OPT_BETA_WINDOW_LEN, 5)),
            nach_regeln=nach_regeln,
        )

    def _beta_laesst_zu(self, entity_id: str) -> bool:
        """Beta-Betrieb: Ist die Entität überhaupt dabei (Test-Label)? Das geht auch „Immer senden“ und Freigaben vor."""
        return not BETA or self._beta_erlaubt(entity_id, lambda: True)

    def nach_einstellungen(self, entity_id: str) -> bool:
        """Würde die Entität nach Regeln, Immer/Nie senden und Profilen gerade gespeichert? (ohne Beta-Betrieb)"""
        if self.eigene_entitaet(entity_id):
            return False
        erlaubt = self.profil(entity_id, WAS_ENTITAET).erlaubt
        return self.soll_speichern(entity_id) if erlaubt is None else erlaubt

    def soll_speichern(self, entity_id: str) -> bool:
        """Entscheidung nach den Filterregeln (ohne Beta), eigene Entitäten nie."""
        e = self._entscheidung.get(entity_id)
        if e is None:
            e = (not self.eigene_entitaet(entity_id)) and entscheide(self.regeln, self.fakten(entity_id))
            self._entscheidung[entity_id] = e
        return e

    def eigene_entitaet(self, entity_id: str) -> bool:
        e = self._eigen.get(entity_id)
        if e is None:
            eintrag = er.async_get(self.hass).async_get(entity_id)
            e = eintrag is not None and eintrag.config_entry_id == self.entry_id
            if len(self._eigen) > 20_000:
                self._eigen.clear()
            self._eigen[entity_id] = e
        return e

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

    def _attribute_erlaubt(self, f: Fakten, zeit: datetime | None = None) -> bool:
        e = self.profil(f.entity_id, WAS_ATTRIBUTE, zeit)
        return self.attr_regeln.erlaubt(f) if e.erlaubt is None else e.erlaubt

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

    @callback
    def _vorschau_verzoegert(self, _now: datetime) -> None:
        self._vorschau_spaeter = None
        vorher, self._vor_registry = self._vor_registry, (set(), set())
        self._nach_aenderung(*vorher)
        self.vorschau_aktualisieren()

    def index_entitaeten(self):
        """entity_ids im Index der Messdaten-DB (Register samt Aliasen), fürs Logbuch.

        Ohne Fehler-Entitäten: Sie sind Buchführung der Integration, kein Sensor.
        """
        return _IndexSicht(self._register)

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
        self._karenz.pop(entity_id, None)
        self._verpasst_ab.pop(entity_id, None)
        self._werte_gesperrt.pop(entity_id, None)

    @callback
    def _entity_registry_geaendert(self, event: Event) -> None:
        data = event.data
        if data.get("action") == "remove":
            self.aufraeumen(data.get("entity_id", ""))
        elif data.get("old_entity_id"):
            self.aufraeumen(data["old_entity_id"])
        self._fakten_geaendert([data.get("entity_id", "")])

    @callback
    def _device_registry_geaendert(self, event: Event) -> None:
        """Labels und Bereich eines Geräts gelten für alle seine Entitäten."""
        self._fakten_geaendert([e.entity_id for e in er.async_entries_for_device(
            er.async_get(self.hass), event.data["device_id"], include_disabled_entities=True)])

    @callback
    def _fakten_geaendert(self, entitaeten: list[str]) -> None:
        """Labels, Gerät oder Bereich dieser Entitäten haben sich geändert.

        0.1.64: Nur sie neu beurteilen. Vorher verlor jede Änderung an irgendeinem Gerät die Merkmale aller Entitäten.
        """
        if not self.passiv:
            # Den Stand davor kennt noch der Zwischenspeicher. Was dazugekommen ist, holt _nach_aenderung nach
            for bisher, neu in zip(self._vor_registry, self._nicht_erfasst(entitaeten)):
                bisher.update(neu)
        for eid in entitaeten:
            for merker in (self._fakten, self._entscheidung, self._eigen):
                merker.pop(eid, None)
        # Entprellt neu zählen (beim Start kommen Registry-Events in Massen) – aber nicht endlos: Manche Integration
        # meldet alle paar Sekunden etwas an ihrem Gerät
        jetzt = self.hass.loop.time()
        if self._vorschau_spaeter is None:
            self._vorschau_frist = jetzt + VORSCHAU_SPAETESTENS_S
        else:
            self._vorschau_spaeter()
        self._vorschau_spaeter = async_call_later(
            self.hass, max(0.0, min(VORSCHAU_RUHE_S, self._vorschau_frist - jetzt)), self._vorschau_verzoegert)

    def import_nach_regeln(self, entity_id: str) -> bool:
        """Würde lzs diese Entität nach Regeln und Profilen (überhaupt, zu irgendeiner Zeit) speichern?

        Anders als wird_geschrieben ohne Zeitbezug: Zeitabhängige Profile entscheiden beim Import je
        Zeile (werte_erlaubt). Nie senden schließt aus, Immer senden und Freigabe-Profile schließen ein.
        """
        if self.eigene_entitaet(entity_id) or ist_fehler_entitaet(entity_id):
            return False
        if any(ziel_trifft(z, entity_id) for z in self._nie) or not self._beta_laesst_zu(entity_id):
            return False        # 0.1.64: Beta-Betrieb mit Test-Label: auch bei „Immer senden“ nur, was das Label trägt
        if any(ziel_trifft(z, entity_id) for z in self._immer) or any(
                p.was == WAS_ENTITAET and p.art == ART_FREIGABE and p.trifft(entity_id) for p in self.profile):
            return True
        return self._nach_regeln_ohne_zeit(entity_id)

    def _nach_regeln_ohne_zeit(self, entity_id: str) -> bool:
        if not BETA:
            return self.soll_speichern(entity_id)
        return self._beta_erlaubt(entity_id, lambda: self.soll_speichern(entity_id))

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
