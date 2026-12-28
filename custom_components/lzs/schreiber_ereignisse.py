"""Schreiber, Ereignisse: aus einer Zustandsänderung wird eine Zeile im Puffer.

_ereignis läuft bei jeder Zustandsänderung in HA und muss darum schnell sein.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

from homeassistant.core import Event, EventStateChangedData, State, callback
from homeassistant.util import dt as dt_util

from .const import ART_LETZTER, ART_MITTEL, BOOL_DOMAINS, LUECKE_ABSTAND_S, OPT_BUFFER_MAX, OPT_IGNORE_ATTR_ONLY
from .logik import (
    FEHLER_OK,
    Fakten,
    art_ermitteln,
    attribute_json,
    einheit_gleich,
    ist_zaehler,
    merkmal_text,
    ohne_spannen,
    puffer_kuerzen,
    spanne_aufnehmen,
    wert_aufteilen,
)
from .schreiber_zeile import Zeile

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")


class EreignisTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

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
                                                    or eid in self._fehler_unterdrueckt or eid in self._verpasst_ab)):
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
            if self._in_startsperre() or self.hass.is_stopping:
                # Ausfälle der Startsperre zählen nicht (jeder Neustart wäre sonst einer),
                # auch nicht als Fehler-Entität. Der Fehler-Stand bleibt unverändert.
                # 0.1.64: ebenso, während HA herunterfährt – da trennen sich die Integrationen von ihren Geräten.
                self.verfolger.vergessen(eid)
                self.stats["verworfen_start"] += 1
                _LOGGER.debug("Start oder Ende von HA: %s = %r verworfen", eid, neu.state)
                return
            if self._ausfall_erfassen(neu):
                _LOGGER.debug("Ausfall markiert: %s = %r", eid, neu.state)
            else:
                self.stats["verworfen_ungueltig"] += 1
                _LOGGER.debug("Ungültig verworfen: %s = %r", eid, neu.state)
            return
        self._fehler_melden(neu, FEHLER_OK)
        self.verfolger.gueltig_merken(eid)      # 0.1.63: der Modus für ungültige Werte wird hier nicht gebraucht
        wert_num, wert_text = wert_aufteilen(f.domain, neu.state, BOOL_DOMAINS)
        self._zeile_anhaengen(neu, f, wert_num, wert_text)
        if self._werte_gesperrt:
            self._werte_gesperrt.pop(eid, None)     # 0.1.64: Der jetzige Wert steht damit da, _profil_minute muss ihn nicht nachholen

    def _neuer_attributsatz(self, st: State, f: Fakten) -> bool:
        """Trägt der Zustand einen Attributsatz, der gespeichert würde und neu ist?

        Nur für gültige Werte: Eine reine Attributänderung an einem ungültigen
        Zustand bleibt ignoriert (sonst entstünden wiederholte Ausfall-Meldungen).
        """
        if st.state in self.ungueltig or not st.attributes or not self._attribute_erlaubt(f):
            return False
        try:
            _json, h = attribute_json(st.attributes)
        except Exception:  # noqa: BLE001 – 0.1.63: auch RecursionError und Fehler fremder Objekte (siehe _zeile_anhaengen)
            return False
        return self._letzter_attr.get(st.entity_id, (None,))[0] != h

    def _zeile_anhaengen(self, st: State, f: Fakten, wert_num: float | None, wert_text: str | None,
                         zeit: datetime | None = None) -> None:
        """zeit: abweichender Zeitstempel (nur Startbestand), sonst last_updated."""
        eid = st.entity_id
        zeit = zeit or st.last_updated
        attr_hash = attr_json = attr_ab = None
        if (wert_num is not None or wert_text is not None) and st.attributes \
                and self._attribute_erlaubt(f):
            try:
                attr_json, attr_hash = attribute_json(st.attributes)
            except Exception as err:  # noqa: BLE001
                # 0.1.63: Der Wert kommt immer an, auch wenn sich ein Attribut nicht umwandeln lässt (zu tief verschachtelt,
                # fremdes Objekt mit eigenem Fehler). Vorher ging dabei auch der Wert verloren.
                self._fehler(f"Attribute von {eid} nicht serialisierbar: {type(err).__name__}: {err}")
            else:
                tag = dt_util.as_utc(zeit).date()
                if (letzter := self._letzter_attr.get(eid)) is not None and letzter[:2] == (attr_hash, tag):
                    attr_hash, attr_json, attr_ab = None, None, letzter[2]
                else:
                    self._letzter_attr[eid] = (attr_hash, tag, zeit)
                    attr_ab = zeit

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
            attr_ab=attr_ab,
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

    def _einheit_pruefen(self, eid: str, einheit: str | None) -> None:
        """Einheitenwechsel (z. B. W -> kW) verfälscht Mittelwerte: melden, nicht umrechnen."""
        reg = self._register.get(eid)
        if reg is None or reg[2] is None or einheit is None or einheit_gleich(einheit, reg[2]):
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
        verloren = self._verwerfen(verworfen)
        self.stats["verworfen_puffer"] += verloren
        # Bei vollem Puffer kommt das bei jeder Meldung vor: höchstens einmal pro
        # Minute ins Log, mit der Zahl seit der letzten Meldung (nichts wird verschwiegen)
        self._puffer_verworfen_offen += verloren
        jetzt = dt_util.utcnow()
        if self._puffer_verworfen_offen and (
                self._puffer_voll_gemeldet is None or (jetzt - self._puffer_voll_gemeldet).total_seconds() >= 60):
            self._fehler(f"Puffer voll, {self._puffer_verworfen_offen} Zeilen verworfen (Momentanwerte "
                         f"zuerst; seit Start {self.stats['verworfen_puffer']})")
            self._puffer_voll_gemeldet = jetzt
            self._puffer_verworfen_offen = 0

    def _verwerfen(self, weg: list[Zeile]) -> int:
        """Zeilen weglassen, weil Puffer oder Warteschlange voll sind. Rückgabe: wie viele davon verloren sind.

        0.1.61: Zwei Dinge bleiben übrig.
        - Die Zeitspanne: Das nächste Lebenszeichen lässt sie aus. Vorher galt sie als „lückenlos da“, und werte()
          zeigte den letzten Wert von davor als gerade Linie statt einer Lücke.
        - Je Entität die letzte Zeile: Sie wird nach dem Rückstand mitgeliefert. Vorher galt nach der Lücke der
          Stand von davor weiter, bis sich der Sensor wieder änderte (z. B. ein Thermostat-Sollwert für Tage).
        Beides steht nur im Speicher: Nach einem Absturz fehlt das Lebenszeichen für den ganzen Ausfall, dann ist
        ohnehin alles Lücke, was nicht geliefert wurde.
        """
        if not weg:
            return 0
        verloren = 0
        for z in weg:
            alt = self._verworfen_stand.get(z.entity_id)
            if alt is not None:
                verloren += 1
                aelter, neuer = (z, alt) if z.zeit < alt.zeit else (alt, z)
                if neuer.attr_hash is None and not neuer.ist_null and self._satz_gilt_weiter(aelter, neuer, neuer is z):
                    neuer.attr_hash, neuer.attr_json = aelter.attr_hash, aelter.attr_json
                if neuer is alt:
                    continue
            self._verworfen_stand[z.entity_id] = z
        self._luecke_merken(min(z.zeit for z in weg), max(z.zeit for z in weg))
        return verloren

    def _satz_gilt_weiter(self, aelter: Zeile, neuer: Zeile, sonst: bool) -> bool:
        """0.1.64: Steht der Attributsatz, der für neuer gilt, an der verworfenen Zeile aelter?

        Dazwischen kann eine Zeile mit einem anderen Satz liegen, die schon unterwegs ist. Vorher bekam neuer trotzdem den
        älteren. sonst: auch ohne sicheres Wissen (Zeilen aus einer Datei) nach dem zuletzt gesendeten Satz entscheiden.
        """
        if neuer.attr_ab is not None:
            return neuer.attr_ab == (aelter.attr_ab or aelter.zeit)
        merker = self._letzter_attr.get(neuer.entity_id)
        return sonst and (merker is None or merker[0] == aelter.attr_hash or merker[2] > neuer.zeit)

    def _luecke_merken(self, von: datetime, bis: datetime) -> bool:
        """0.1.61: Aus dieser Zeit fehlen Werte in der DB – das Lebenszeichen darf sie nicht abdecken.

        0.1.63: ebenso aus der Zeit vor dem Start streichen. Rückgabe: Ist das geschehen und gehört auf die Platte?"""
        self._verworfen_zeiten = spanne_aufnehmen(self._verworfen_zeiten, von, bis, timedelta(seconds=LUECKE_ABSTAND_S))
        if not any(a < bis and b > von for a, b in self._lebend_frueher):
            return False
        self._lebend_frueher = [rest for a, b in self._lebend_frueher for rest in ohne_spannen(a, b, [(von, bis)])]
        self._sicherung_offen = True
        return True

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

    def _attr_merker_vergessen(self, verworfen: list[Zeile]) -> None:
        """Ging ein Attributsatz mit verworfenen Zeilen verloren, beim nächsten Event neu senden."""
        for v in verworfen:
            if v.attr_hash is not None and self._letzter_attr.get(v.entity_id, (None,))[0] == v.attr_hash:
                del self._letzter_attr[v.entity_id]
