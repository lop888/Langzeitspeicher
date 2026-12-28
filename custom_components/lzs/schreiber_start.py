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

from .const import BOOL_DOMAINS, OPT_STARTSPERRE, STARTBESTAND_MAX_ALTER_TAGE, VERSCHWUNDEN_S
from .logik import FEHLER_OK, fehler_code, fehler_entitaet, ist_fehler_entitaet, wert_aufteilen

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")


class StartTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    async def _ha_gestartet(self, _hass: HomeAssistant) -> None:
        """HA ist vollständig gestartet: Startsperre setzen und Startbestand erfassen."""
        self._uhr_pruefen()     # 0.1.65: Wurde die Uhr eben berichtigt? Sonst wanderte im nächsten Takt auch, was hier entsteht
        sperre = int(self.opt.get(OPT_STARTSPERRE, 0) or 0)
        self._start_bis = dt_util.utcnow() + timedelta(seconds=sperre) if sperre > 0 else None
        self._gestartet = True
        # Erst ab Ende der Startsperre werden Änderungen erfasst: ab dann reicht das Lebenszeichen
        self._lebend_bis = self._start_bis or dt_util.utcnow()
        self._startbestand_ansetzen()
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

    def _startbestand_ansetzen(self) -> None:
        """Startbestand vormerken und den Stand von jetzt festhalten (nur Verweise, HA ändert Zustände nie nachträglich)."""
        self._startbestand_offen = True
        self._start_staende = {st.entity_id: st for st in self.hass.states.async_all() if self.wird_geschrieben(st.entity_id)}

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
        if self._beendet or self.hass.is_stopping:
            return
        zeit = self._start_bis or dt_util.utcnow()
        n = 0
        for st in self.hass.states.async_all():
            if st.state not in self.ungueltig:
                continue
            eid = st.entity_id
            if not self.wird_geschrieben(eid):
                self._werte_im_fenster(eid)    # 0.1.64: zum Fensterende prüfen
                continue
            n += 1
            self._ausfall_erfassen(st, zeit)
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
        0.1.64: Und nicht, bevor er zählte (_verpasst_ab). War die Entität da noch gesperrt, begann ihr Ausfall
        sonst mitten in der Sperre.
        Ausfälle, die in der Zeit ohne db-server begannen UND endeten, fehlen weiterhin (wie dokumentiert).
        """
        if (not self._fehler_verpasst or self._sperre_vorbei is None or self._startbestand_offen
                or self._beendet or self.hass.is_stopping or not self.fehler_aktiv):
            return
        self._fehler_verpasst = False
        ab, self._verpasst_ab = self._verpasst_ab, {}
        jetzt = dt_util.utcnow()
        grenze = jetzt - timedelta(days=STARTBESTAND_MAX_ALTER_TAGE)
        n = 0
        for st in self.hass.states.async_all():
            if (st.state not in self.ungueltig or not self.wird_geschrieben(st.entity_id)
                    or st.entity_id in self._fehler_unterdrueckt):    # 0.1.64: Sperre eben entfernt, siehe _profil_minute
                continue
            zeit = max(st.last_changed, self._sperre_vorbei, ab.get(st.entity_id, jetzt))
            if zeit < grenze:
                # wie beim Startbestand: älter als 7 Tage läge in der Quarantäne
                zeit = jetzt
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
        self._start_staende = {}
        self._ausfaelle_ohne_aufzeichnung_schliessen()   # 0.1.64: was inzwischen gesperrt ist
        self._verschwunden_ab = self.hass.loop.time() + VERSCHWUNDEN_S
        self._fehler_nachpruefen()   # 0.1.48: der Stand aus der DB ist jetzt bekannt

    def _verschwundene_schliessen(self) -> None:
        """0.1.64: Offene Ausfälle von Entitäten beenden, die es in HA nicht mehr gibt.

        Wird eine Entität im laufenden Betrieb entfernt, endet ihr Ausfall sofort (aufraeumen). Fiel sie weg, während HA aus
        war (z. B. aus einer YAML-Datei gelöscht) oder bevor der db-server erreichbar war, lief er in der Liste für immer
        weiter. Darum einmal nach jedem Start, mit Abstand: Manche Entität erscheint erst, wenn ihr Gerät antwortet.
        """
        if self._verschwunden_ab is None or self.hass.loop.time() < self._verschwunden_ab:
            return
        self._verschwunden_ab = None
        for eid in self.fehler.offene():
            if self.hass.states.get(eid) is None:
                self.aufraeumen(eid)

    async def startbestand(self) -> None:
        """Werte, die sich während einer HA-Pause geändert haben, nachtragen.

        Beim Start setzen Integrationen ihre Zustände oft, bevor diese Integration
        zuhört. Ein Sensor, der sich danach lange nicht ändert (Gas, Wasser),
        würde sonst erst bei der nächsten Änderung erfasst. Verglichen wird mit
        dem letzten gültigen Wert in der DB, geschrieben wird nur bei echter
        Abweichung, immer mit dem echten Zeitstempel last_updated.
        """
        letzte = await self.db.letzte_werte_laden()
        frueher = await self._startwerte_nachtragen(letzte)
        # Fehler-Entitäten: offenen Stand aus der DB übernehmen (bekannte Stände gehen vor)
        fehler_zeit: dict[str, datetime] = {}
        # 0.1.58: nicht, solange dieser Eintrag nicht aufzeichnet (passiv) – die offenen Ausfälle gehören dem, der
        # aufzeichnet. Vorher schloss sie der passive Eintrag mit 0: alle bei jeder Änderung seiner Einstellungen,
        # einzelne, sobald eine gleichnamige Entität auf seiner HA einen gültigen Wert meldete oder verschwand.
        # 0.1.64: auch bei abgeschalteter Erfassung – was dann noch offen ist, wird unten geschlossen
        if getattr(self.db, "mit_fehler", False) and not self.passiv:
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
        neu, jetzt_geschrieben = frueher, 0
        jetzt = dt_util.utcnow()
        # 0.1.64: War der db-server über eine Woche weg, liegen die ältesten Zeilen nur in der Quarantäne (_alt_vermerken).
        # Begann oder endete dort ein Ausfall, stand die Ausfall-Liste für immer falsch: Ein beendeter lief weiter, ein
        # laufender fehlte. Hier ist der Stand bekannt, also gilt er ab jetzt.
        for eid, code in self.fehler.alle() if self.fehler_aktiv and not self.passiv else ():
            name = fehler_entitaet(eid)
            if name not in im_puffer and int((letzte[name][1] if name in letzte else None) or FEHLER_OK) != code:
                self._fehler_zeile(eid, code, jetzt)
        grenze = jetzt - timedelta(days=STARTBESTAND_MAX_ALTER_TAGE)
        for st in self.hass.states.async_all():
            eid = st.entity_id
            if st.state in self.ungueltig:
                continue
            # 0.1.64: vor der Frage, ob sie gerade gespeichert wird. Kam ein Sensor während des Neustarts wieder und war
            # gerade durch ein Zeitfenster gesperrt, blieb sein Ausfall bis zur nächsten Änderung offen.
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
            if not self.wird_geschrieben(eid):
                # 0.1.64: Durch ein Zeitfenster gesperrt: vormerken. Wer schon vor lzs gestartet war und sich seither nicht
                # änderte, fehlte sonst auch nach dem Fensterende
                self._werte_im_fenster(eid)
                continue
            self.verfolger.gueltig_merken(eid)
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
            if zu_alt := st.last_updated < grenze:
                # Wert seit über 7 Tagen unverändert, aber nicht in der DB (z. B. Integration
                # bei laufendem HA neu geladen): mit dem Zeitpunkt der Beobachtung schreiben.
                # Der Wert ist jetzt nachweislich gültig; der alte Zeitstempel läge in einem
                # Zeitraum, dessen Rohdaten nicht mehr nachgeliefert werden dürfen.
                jetzt_geschrieben += 1
            # 0.1.65: ebenso, wenn die Entität damals noch gesperrt war – das Zeitfenster endete, während lzs neu lud
            damals = not zu_alt and self.wird_geschrieben(eid, zeit=st.last_updated)
            self._zeile_anhaengen(st, f, wert_num, wert_text, zeit=None if damals else jetzt)
            neu += 1
        self.stats["startbestand"] = neu
        self.stats["fehler_geschlossen_start"] = geschlossen
        self.stats["startbestand_beobachtet"] = jetzt_geschrieben
        if neu:
            _LOGGER.info("Startbestand: %d geänderte Werte nachgetragen", neu)
        if jetzt_geschrieben:
            _LOGGER.warning("Startbestand: %d Werte waren älter als %d Tage und wurden mit dem "
                            "Zeitpunkt des Starts geschrieben", jetzt_geschrieben, STARTBESTAND_MAX_ALTER_TAGE)

    async def _startwerte_nachtragen(self, letzte: dict[str, tuple]) -> int:
        """0.1.63: Werte vom Start, die sich schon wieder geändert haben, bevor hier nachgesehen werden konnte.

        Der Startbestand kommt erst dran, wenn der db-server erreichbar und alles Gepufferte geliefert ist. Kommt HA nach
        einem Stromausfall vor dem db-server hoch, vergehen bis dahin Minuten oder Stunden. Nachgesehen wurde nur, wie
        der Sensor dann stand: Hatte er sich seit dem Start weitergedreht, fehlte sein erster Wert, und bis zur ersten
        Änderung galt der von vor dem Stromausfall. Jetzt zählt auch der Stand beim Start.
        Verglichen wird mit der letzten Zeile bis zu diesem Zeitpunkt (Datenbank und Puffer), geschrieben nur bei einer
        Abweichung. letzte: wie von letzte_werte_laden, wird um das Nachgetragene ergänzt. Rückgabe: Zahl der Werte.
        """
        grenze = dt_util.utcnow() - timedelta(days=STARTBESTAND_MAX_ALTER_TAGE)
        frueher = {eid: st for eid, st in self._start_staende.items()
                   if st.state not in self.ungueltig and st.last_updated >= grenze
                   and self.hass.states.get(eid) is not st and self.wird_geschrieben(eid)}
        if not frueher:
            return 0
        bekannt = [eid for eid in frueher if eid in self._register]
        vorher: dict[str, tuple] = {eid: z for eid, z in zip(bekannt, await self.db.zeilen_bis(
            [(self._register[eid][0], frueher[eid].last_updated) for eid in bekannt])) if z is not None}
        nr_zu_eid = {self._register[eid][0]: eid for eid in bekannt}
        im_speicher = [(z.entity_id, (z.zeit, z.wert_num, z.wert_text))
                       for z in (*self.puffer, *self._zurueck, *self._verworfen_stand.values())]
        if self.offen is not None:
            im_speicher += [(nr_zu_eid.get(d[1]), (d[0], d[2], d[3])) for d in self.offen.datensaetze]
        for eid, z in im_speicher:
            if eid in frueher and z[0] <= frueher[eid].last_updated and (eid not in vorher or z[0] >= vorher[eid][0]):
                vorher[eid] = z
        n = 0
        for eid, st in frueher.items():
            f = self.fakten(eid)
            wert = wert_aufteilen(f.domain, st.state, BOOL_DOMAINS)
            davor = vorher.get(eid)
            if davor is not None and (davor[0] == st.last_updated or tuple(davor[1:]) == tuple(wert)):
                continue
            # In der Datenbank steht sie vor allem, was seither kam: Ihr Attributsatz geht eigens mit
            merker = self._letzter_attr.pop(eid, None)
            self._zeile_anhaengen(st, f, *wert)
            if merker is not None:
                self._letzter_attr[eid] = merker
            n += 1
            if eid not in letzte or letzte[eid][0] < st.last_updated:
                letzte[eid] = (st.last_updated, *wert, None)
        return n
