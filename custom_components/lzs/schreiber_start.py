"""Schreiber, nach dem HA-Start: Startsperre und Startbestand.

In der Startsperre zählen ungültige Zustände nicht als Ausfall. An ihrem Ende wird geprüft, wer noch
ungültig ist, und der Startbestand trägt nach, was sich ohne diese Integration geändert hat.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import BOOL_DOMAINS, OPT_STARTSPERRE, STARTBESTAND_MAX_ALTER_TAGE
from .logik import AKTION_NULL, FEHLER_OK, fehler_code, fehler_entitaet, ist_fehler_entitaet, wert_aufteilen

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")


class StartTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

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

    def _in_startsperre(self) -> bool:
        if not self._gestartet:
            return True
        return self._start_bis is not None and dt_util.utcnow() < self._start_bis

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
        for z in (*self.puffer, *self._zurueck, *self._verworfen_stand.values()):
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
