"""Schreiber, Liefern: Puffer -> Lieferung mit fester ID -> db-server.

leeren ist der eine Lieferlauf (alle paar Sekunden, unter _lock). Reihenfolge: offene Lieferung, Nachlieferungen,
Warteschlange, Puffer. Scheitert eine Lieferung, bleibt sie offen und wird mit wachsender Wartezeit wiederholt.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import time
import uuid

from homeassistant.util import dt as dt_util

from .const import (
    ATTR_CACHE_MAX,
    ATTR_CACHE_TAGE,
    AUFRAEUMEN_S,
    DATENFEHLER_VERSUCHE,
    LEBENSZEICHEN_S,
    LIEFERUNG_MAX_ALTER_TAGE,
    LUECKE_ABSTAND_S,
    NACHSENDEN_MAX_LIEFERUNGEN,
    NACHSENDEN_MAX_S,
    OPT_INTERVAL,
    UHR_SPRUNG_S,
    VERSIEGELN_S,
    WARTEZEIT_VERBINDUNG_S,
)
from .db import Lieferung, Zurueckgespielt, ist_eingabefehler, ist_unbekannte_nummer, ist_verbindungsfehler
from .logik import ohne_spannen, spanne_aufnehmen, wartezeit

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")

# Alles im Schreiber, was sich nach der Uhr richtet (Zeitpunkte von Werten gehören nicht dazu)
_TERMINE = ("_naechster_versuch", "_art_naechster", "_ausnahmen_naechster", "_notfall_naechster", "_zurueck_versuch",
            "_versiegeln_pause_bis", "_zuletzt_versiegelt", "_zuletzt_gemeldet", "_lebenszeichen_zuletzt", "_aufgeraeumt",
            "_puffer_voll_gemeldet", "_warteschlange_verworfen_gemeldet", "_start_bis", "_sperre_vorbei")

# Eine Lücke, die mit einem Wert beginnt, beginnt eine Spur danach: Beim selben Zeitpunkt stünde sie im Verlauf vor ihm
NACH_DEM_WERT = timedelta(milliseconds=1)


class LieferTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    async def _takt(self, _now: datetime) -> None:
        self._uhr_pruefen()
        self._fehler_faellig()
        if self._lock.locked():
            # 0.1.44: läuft noch ein Lieferlauf (z. B. DB hängt bis zum Zeitlimit), nicht alle 5 s
            # einen weiteren dahinter einreihen – der nächste freie Takt erledigt es
            return
        await self.leeren()

    def _uhr_pruefen(self) -> None:
        """0.1.63: Stand HA still, oder wurde die Uhr verstellt? Das zeigt der Abstand zum vorigen Takt.

        Sprung nach vorn (virtuelle Maschine fürs Backup angehalten, Rechner im Ruhezustand, Uhr gestellt): Aus dieser
        Zeit kann es keine Werte geben. Vorher deckte das nächste Lebenszeichen sie mit ab, und werte() zeigte den letzten
        Wert davor als gerade Linie statt einer Lücke.
        Sprung zurück (Uhr ging beim Start vor und wurde berichtigt): Alle Termine stammen von der alten Uhrzeit. Vorher
        wartete lzs, bis die Uhr dort wieder ankam. Bei zwei Stunden kam zwei Stunden lang nichts an, und bei einem Ausfall
        des db-servers ging auch nichts auf die Platte. Jetzt wandern sie mit.
        0.1.65: Auch „bis hierhin lückenlos aufgezeichnet“ lag in der Zukunft. Bis die Uhr dort ankam, sendete lzs kein
        Lebenszeichen, und die ganze Zeit stand als Lücke da, obwohl jeder Wert ankam. Jetzt zählt es ab der Berichtigung. Die
        Minuten mit der falschen Uhr bleiben eine Lücke: Was da kam, trägt eine andere Uhrzeit.
        """
        jetzt = dt_util.utcnow()
        vor, self._takt_zuletzt = self._takt_zuletzt, jetzt
        if vor is None:
            return
        sprung = jetzt - vor

        def raender() -> tuple[datetime, datetime]:
            """0.1.65: Was seit dem Takt davor kam, liegt schon im Puffer – oder der Takt nahm es noch mit. Die Lücke beginnt nach
            dem letzten Wert vor dem Sprung und endet mit dem ersten danach. Bis dahin galten die Takte: Dann lag der letzte Wert
            hinter dem Beginn der Lücke, und der feine Verlauf zog von ihm eine gerade Linie über die ganze Zeit."""
            takt = timedelta(seconds=int(self.opt.get(OPT_INTERVAL, 5)) + 5)
            zeiten = [z.zeit for z in (*self._in_arbeit, *self.puffer)]
            davor = [*zeiten, *(t for t in (self._geliefert_bis, self.offen and self.offen.bis) if t)]
            return (max([vor, *(t + NACH_DEM_WERT for t in davor if vor <= t < vor + takt)]),
                    min([jetzt, *(t for t in zeiten if jetzt - takt < t)]))

        if sprung < -timedelta(seconds=UHR_SPRUNG_S):
            ende, weiter = raender()
            for name in _TERMINE:
                wann = getattr(self, name)
                if wann is not None:
                    setattr(self, name, wann + sprung)
            for w in self._fehler_wartet.values():
                w[2] += sprung
            if self._lebend_bis is not None:
                if not self.passiv:
                    # Was bis dahin noch nicht gemeldet ist: sonst eine Minute, während eines Ausfalls alles
                    rest = ohne_spannen(self._lebend_bis, ende, sorted(self._verworfen_zeiten + self._stillstand))
                    self._lebend_frueher = sorted([*self._lebend_frueher, *rest])
                # in der Startsperre ab ihrem Ende, sonst ab dem ersten Wert nach dem Sprung
                self._lebend_bis = max(self._lebend_bis + sprung, weiter) if self._lebend_bis > vor else weiter
            self._stillstand = [(a, min(b, weiter)) for a, b in self._stillstand if a < weiter]
            self._verworfen_zeiten = [(a, min(b, weiter)) for a, b in self._verworfen_zeiten if a < weiter]
            _LOGGER.warning("Die Uhr wurde um %d s zurückgestellt, alle Wartezeiten laufen von jetzt an weiter",
                            -sprung.total_seconds())
        elif (sprung > timedelta(seconds=LUECKE_ABSTAND_S + int(self.opt.get(OPT_INTERVAL, 5)))
              and self._lebend_bis is not None and self._lebend_bis < jetzt and not self.passiv):
            self._stillstand = spanne_aufnehmen(self._stillstand, *raender(), timedelta(0))
            self._fehler(f"Home Assistant stand von {dt_util.as_local(vor):%d.%m. %H:%M} bis "
                         f"{dt_util.as_local(jetzt):%d.%m. %H:%M} still (Rechner angehalten oder Uhr verstellt). "
                         "Aus dieser Zeit gibt es keine Werte, sie erscheint als Lücke")

    async def leeren(self, letzter: bool = False) -> None:
        """Offene Lieferung wiederholen, dann den Puffer als neue Lieferung senden.

        letzter=True nur für den letzten Versuch beim Beenden.
        """
        async with self._lock:
            jetzt = dt_util.utcnow()
            # 0.1.33: offline gestartet – Verbindung nach der Wartezeit erneut versuchen
            if (self.offline and not self._beendet
                    and (self._naechster_versuch is None or jetzt >= self._naechster_versuch)):
                await self._verbinden_nachholen()
            # Schema passt nicht (0.1.30): nichts an den db-server, auch nicht beim
            # Beenden – der Puffer wird dann gesichert und beim nächsten Start nachgeliefert
            if not self.offline and self.schema_sperre is None and (
                    self._naechster_versuch is None or jetzt >= self._naechster_versuch):
                try:
                    await self._lieferlauf(jetzt, letzter)
                except Exception as err:  # noqa: BLE001
                    # 0.1.61: Was hier ankommt, ist nirgends vorgesehen. Vorher brach der Takt alle 5 s damit ab:
                    # keine Wartezeit, nichts im Sensor „Schreibfehler“ und kein Versiegeln auf die Platte.
                    if not self._fehler_in_folge:
                        _LOGGER.exception("Unerwarteter Fehler beim Liefern")
                    self._fehlschlag(f"Unerwarteter Fehler beim Liefern ({type(err).__name__}: {err})")
            if self._pakete_in_datei and not self.warteschlange.fuer_sicherung:
                self._sicherung_offen = True      # 0.1.66: Sie haben inzwischen ihre Datei oder sind geliefert: aus der Sicherung streichen
            # DB nicht erreichbar oder Schema gesperrt: Puffer auf die Platte (0.1.31)
            if (self._fehler_in_folge > 0 or self.schema_sperre is not None) and not self._beendet:
                await self._versiegeln(jetzt)
            elif self._sicherung_offen and not self._beendet and self._store.darf_wieder:
                # 0.1.39: eine gescheiterte Sicherung (z. B. Quarantäne) im nächsten Takt nachholen
                try:
                    await self._sichern(mit_puffer=False)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Sicherung weiter nicht möglich: %s", err)
            if (self.warteschlange.zu_loeschen and not self._nur_in_datei and not self._beendet
                    and (self._aufgeraeumt is None or (jetzt - self._aufgeraeumt).total_seconds() >= AUFRAEUMEN_S)):
                self._aufgeraeumt = jetzt
                await self.warteschlange.aufraeumen()
            if self.warteschlange.darf_nachholen and not self._beendet:
                await self._platte_nachholen()      # 0.1.66
            # Sensoren höchstens einmal pro Minute aktualisieren, damit sie
            # nicht selbst alle paar Sekunden neue Zeilen erzeugen
            if self._zuletzt_gemeldet is None or (jetzt - self._zuletzt_gemeldet).total_seconds() >= 60:
                self._melden()

    async def _lieferlauf(self, jetzt: datetime, letzter: bool) -> None:
        """Alles, was in diesem Lauf an den db-server geht (nur aus leeren, unter _lock)."""
        beginn = time.monotonic()
        for runde in range(NACHSENDEN_MAX_LIEFERUNGEN):
            # Normal: alte Lieferung + eine neue. Mit Rückstand (Nachlieferungen,
            # Warteschlange) mehr je Takt, aber zeitlich begrenzt (0.1.31)
            if runde >= 2 and (not (self.nachliefern or self.warteschlange.pakete)
                               or time.monotonic() - beginn > NACHSENDEN_MAX_S):
                break
            if self._beendet and not letzter:
                break  # Beenden lief an, während dieser Takt schon lieferte
            if self.offen is None:
                if self.nachliefern:
                    self.offen = self.nachliefern[0]
                elif self.warteschlange.pakete:
                    if not await self._paket_bilden(self.warteschlange.pakete[0]):
                        break
                elif not self.puffer and not self._verworfen_stand:
                    break
                elif not await self._lieferung_bilden():
                    break
                if self.offen is None:
                    continue  # nur zu alte Zeilen: liegen in der Quarantäne
                if self._beendet and not letzter:
                    # 0.1.48: Das Beenden begann, während diese Lieferung gebildet wurde. Ihre Zeilen
                    # stehen dann schon als Puffer in der Sicherung – hier nicht mehr senden, sonst
                    # kämen sie nach dem Neustart unter anderer ID ein zweites Mal.
                    break
            if (letzter and self._lose_in_datei and self._offen_paket is None and not self._ist_nachlieferung(self.offen)
                    and not await self._mit_id_sichern()):
                break
            if not await self._senden():
                break
        if self.offline:
            return      # 0.1.65: eben gemerkt, dass die Datenbank zurückgespielt wurde – erst die Nummern neu laden
        if (self._fehler_in_folge == 0 and not self.passiv and self.offen is None and not self.nachliefern
                and not self.warteschlange.pakete and not self._sicherung_offen and not self.warteschlange.zu_loeschen):
            # Die beiden letzten wie in _senden: Solange die Platte noch die ganze Lieferung hat, nichts daraus einzeln senden
            await self._angefangene_teilen()
        if (self._art_offen and self._fehler_in_folge == 0
                and (self._art_naechster is None or jetzt >= self._art_naechster)):
            await self._art_uebernehmen()
        if self._art_hoch and self._fehler_in_folge == 0 and not self.passiv:
            await self._art_hoch_senden()
        if (self._ausnahmen_offen and self._fehler_in_folge == 0 and self.fehler_aktiv
                and (self._ausnahmen_naechster is None or jetzt >= self._ausnahmen_naechster)):
            await self._ausnahmen_abgleichen()
        if (self._notfall_offen and self._fehler_in_folge == 0
                and (self._notfall_naechster is None or jetzt >= self._notfall_naechster)):
            await self._notfall_abgleichen()
        if (self._startbestand_offen and self._gestartet and self._fehler_in_folge == 0
                and not self.nachliefern and not self.warteschlange.pakete):
            await self._startbestand_versuchen()
        await self._fruehere_zeiten_melden()
        await self._lebenszeichen_senden(jetzt, letzter)

    async def _mit_id_sichern(self) -> bool:
        """0.1.65: Beim Beenden, vor der letzten Lieferung aus dem Puffer.

        Kam dabei noch der Rückstand eines Ausfalls an, hat jede Sicherung danach auch den Puffer mitgenommen, aber ohne die ID, unter
        der er jetzt hinausgeht. Brach HA vor der letzten Sicherung ab, oder war da die Platte voll, kam er beim nächsten Start
        unter anderer ID ein zweites Mal. Darum steht er zuerst mit seiner ID auf der Platte. Geht das nicht, bleibt er liegen:
        Die Sicherung von eben hat ihn ja, und der nächste Start liefert ihn.
        """
        try:
            await self._sichern(mit_puffer=True)
        except Exception as err:  # noqa: BLE001
            self._fehler(f"Beim Beenden nicht gesichert ({err}), der Rest kommt mit dem nächsten Start")
            return False
        return True

    def _fruehere_zeiten(self, gesichert: list[tuple[datetime, datetime]], ziel_vorher: str | None) -> list[tuple[datetime, datetime]]:
        """0.1.63: Wann lief HA vor diesem Start nachweislich, während der db-server weg war?

        Vorher ging dieses Wissen mit dem Neustart verloren: werte() zeigte für die ganze Zeit vom Beginn des Ausfalls bis zum
        Neustart eine Lücke, obwohl jeder Wert ankam. gesichert: vom letzten Beenden (_sichern). Nach einem Absturz fehlt
        das, dann zeigen es die Pakete auf der Platte: Sie entstehen im Ausfall jede Minute. Liegen Pakete mehr als
        LUECKE_ABSTAND_S auseinander, stand HA dazwischen still; das bleibt eine Lücke. Ebenso die Zeit von Paketen, in
        denen nur noch Zählerstände und Ausfälle stehen: Sie können gekürzt sein (volle Warteschlange).
        """
        if ziel_vorher and self._ziel and ziel_vorher != self._ziel:
            return []            # eine andere Datenbank: Was sie aus dieser Zeit hat, weiß niemand
        abstand = timedelta(seconds=LUECKE_ABSTAND_S)
        spannen: list[tuple[datetime, datetime]] = []
        gekuerzt: list[tuple[datetime, datetime]] = []
        vorher: datetime | None = None
        for p in self.warteschlange.pakete:
            if not p.zeilen:
                continue
            # Ende: Zeilen, die erst ein späterer Start versiegelt hat (Rest beim Beenden), sagen nichts über die Zeit danach
            bis = min(p.erstellt, p.juengster + timedelta(seconds=VERSIEGELN_S))
            von = bis - timedelta(seconds=VERSIEGELN_S)
            if bis == p.juengster:
                bis += NACH_DEM_WERT
            if p.zaehler == len(p.zeilen):
                gekuerzt.append((min(vorher or von, von), bis))      # alles seit dem Paket davor
            else:
                von = max(p.aeltester, von)
                anschluss = vorher is not None and p.aeltester - vorher <= abstand
                weiter, schritt = (vorher, abstand) if anschluss else (p.aeltester, timedelta(seconds=VERSIEGELN_S))
                if von - weiter > schritt:
                    # 0.1.65: Stand HA still, nachdem das Paket davor zu war, sind die Werte bis dahin erst in diesem. Oder es
                    # ließ sich länger keines schreiben (Platte voll). Ohne das lagen sie hinter dem Beginn der Lücke
                    beginn, zeiten = weiter, sorted(z.zeit for z in p.zeilen)
                    von = next(t for t in zeiten if t >= von)
                    for t in zeiten:
                        if t - weiter > schritt:
                            break
                        weiter = max(weiter, t)
                    if weiter > beginn or not anschluss:
                        spannen = spanne_aufnehmen(spannen, beginn, weiter + NACH_DEM_WERT, abstand)
                else:
                    von = min(von, weiter)
                if von < bis:          # nicht, wenn alles darin von einer Uhr stammt, die inzwischen zurückgestellt wurde
                    spannen = spanne_aufnehmen(spannen, von, bis, abstand)
            vorher = max(vorher or bis, bis)
        gekuerzt.sort()
        spannen = [rest for von, bis in spannen for rest in ohne_spannen(von, bis, gekuerzt)]
        for von, bis in gesichert:
            spannen = spanne_aufnehmen(spannen, von, bis, timedelta(0))
        # 0.1.65: auch, was in der Zukunft liegt. Bis dahin fiel es weg – ging aber die Uhr nach diesem Start nach und wurde erst
        # später berichtigt, fehlte damit die ganze Zeit des Ausfalls davor. Ein Zeichen in der Zukunft schadet nicht
        return spannen

    async def _abgebrochenes_ende(self) -> None:
        """0.1.65: Brach HA beim letzten Mal ab (Absturz, Stromausfall)? Dann bis zum letzten Wert, der noch ankam, ein Lebenszeichen.

        Das letzte ist bis zu einer Minute älter als dieser Wert. Ohne das begann die Lücke davor, und was in dieser Minute noch
        kam, lag dahinter: Der feine Verlauf zog von dort eine gerade Linie über die ganze Zeit ohne HA.
        """
        if self.passiv:
            return
        try:
            spanne = await self.db.nach_dem_lebenszeichen()
        except Exception as err:  # noqa: BLE001 – dann beginnt die Lücke wie bisher eine Minute früher
            _LOGGER.debug("Ende der letzten Aufzeichnung nicht ermittelt: %s", err)
            return
        if spanne is not None and not any(a <= spanne[0] and spanne[1] < b for a, b in self._lebend_frueher):
            self._lebend_frueher = sorted([*self._lebend_frueher, (spanne[0], spanne[1] + NACH_DEM_WERT)])

    async def _fruehere_zeiten_melden(self) -> None:
        """Lebenszeichen für die Zeiten aus _fruehere_zeiten, sobald alles aus dieser Zeit angekommen ist."""
        if (not self._lebend_frueher or self.passiv or self._fehler_in_folge or self.offen is not None or self.nachliefern
                or self.warteschlange.pakete):
            return
        ende = max(b for _a, b in self._lebend_frueher)       # 0.1.65: ging die Uhr zurück, endet nicht die letzte am spätesten
        if any(z.zeit <= ende for z in self.puffer) or self._teilen_abwarten():
            return
        try:
            while self._lebend_frueher:
                await self.db.lebenszeichen(*self._lebend_frueher[0])
                self._lebend_frueher.pop(0)
                self._sicherung_offen = True      # auch auf der Platte streichen
        except Zurueckgespielt as err:
            self._datenbank_zurueckgespielt(err)
        except Exception as err:  # noqa: BLE001 – im nächsten Takt noch einmal
            _LOGGER.debug("Lebenszeichen für die Zeit vor dem Start nicht geschrieben: %s", err)
            if ist_eingabefehler(err):
                self._lebend_frueher.pop(0)       # nimmt der db-server nie: dann bleibt es eine Lücke

    def _teilen_abwarten(self) -> bool:
        """0.1.65: Stehen aus der Quarantäne noch brauchbare Zeilen aus (_angefangene_teilen)? Dann wartet das Lebenszeichen.

        Ist die Platte voll, geht das vorerst nicht, vielleicht tagelang. Dann ist nur ihre Zeit eine Lücke und nicht alles danach."""
        offen = [q for q in self.quarantaene if q.teilen]
        if offen and (self._store.gestoert or self.warteschlange.zu_loeschen):
            for q in offen:
                self._luecke_merken(q.von, q.bis)
            return False
        return bool(offen)

    async def _lebenszeichen_senden(self, jetzt: datetime, letzter: bool = False) -> None:
        """Höchstens alle LEBENSZEICHEN_S (beim Beenden immer) ein Lebenszeichen senden.

        Nur wenn HA nachweislich erfasst (nach der Startsperre) und nichts aus der Vergangenheit
        mehr aussteht (Nachlieferungen, Warteschlange): Das Lebenszeichen sagt "bis hier ist
        alles da". Ein Fehler zählt nicht als Lieferfehler – fehlt es, zeigt werte() die Zeit
        als Lücke, und das nächste deckt sie ab, solange HA nicht neu gestartet wurde.
        0.1.61: Zeiten, aus denen Werte verworfen wurden (_verwerfen) oder als zu alt in der Quarantäne liegen,
        lässt es aus – nach einem Ausfall über die Größe der Warteschlange hinaus sind es dann mehrere Stücke.
        0.1.63: ebenso Zeiten, in denen HA stillstand (_uhr_pruefen).
        """
        if (self._lebend_bis is None or self._fehler_in_folge or self.offline or self.offen is not None or self._verworfen_stand
                or self.nachliefern or self.warteschlange.pakete or jetzt <= self._lebend_bis
                or self._teilen_abwarten()):
            return
        if self.passiv:
            # 0.1.58: Er zeichnet nichts auf, also ist auch nichts „lückenlos da“
            self._lebend_bis = jetzt
            return
        if self._lebend_frueher:
            # 0.1.63: erst die Zeit vor dem Start, dann das hier. Andersherum stünde dazwischen eine Lücke, und der
            # nächtliche Job auf dem db-server hält Lücken für immer fest.
            return
        if (not letzter and self._lebenszeichen_zuletzt is not None
                and (jetzt - self._lebenszeichen_zuletzt).total_seconds() < LEBENSZEICHEN_S):
            return
        if any(z.zeit <= jetzt for z in self.puffer):
            # 0.1.44: Zeilen bis "jetzt" liegen noch im Puffer (z. B. nach einem Ausfall: die Schleife
            # in leeren endet nach dem letzten Paket, der Puffer geht erst im nächsten Takt raus).
            # Sonst sagte das Lebenszeichen "bis hier ist alles da", und ein Absturz in diesen
            # Sekunden verlöre Daten ohne sichtbare Lücke. 0.1.65: auch beim Beenden. Dort sichert _sichern den Puffer samt
            # dieser Zeit, und nach dem Start kommt das Lebenszeichen, sobald alles angekommen ist.
            return
        fehlt = [s for s in self._verworfen_zeiten if s[1] > self._lebend_bis and s[0] < jetzt]
        try:
            for von, bis in ohne_spannen(self._lebend_bis, jetzt, sorted(self._verworfen_zeiten + self._stillstand)):
                await self.db.lebenszeichen(von, bis)
                self._lebend_bis = bis   # bricht es zwischen zwei Stücken ab, geht es beim nächsten Mal hier weiter
        except Zurueckgespielt as err:
            self._datenbank_zurueckgespielt(err)
            return
        except Exception as err:  # noqa: BLE001 – die nächste Lieferung zeigt einen echten DB-Fehler
            _LOGGER.debug("Lebenszeichen nicht geschrieben: %s", err)
            return
        self._lebend_bis = jetzt
        self._lebenszeichen_zuletzt = jetzt
        self._verworfen_zeiten = [s for s in self._verworfen_zeiten if s[1] > jetzt]
        self._stillstand = [s for s in self._stillstand if s[1] > jetzt]
        if fehlt:
            self._warteschlange_verworfen_offen = 0
            zeiten = ", ".join(f"{dt_util.as_local(a):%d.%m. %H:%M} bis {dt_util.as_local(b):%d.%m. %H:%M}"
                               for a, b in fehlt[-10:])
            self._fehler(f"Nach dem Ausfall wieder vollständig. Lücken (Puffer oder Warteschlange war voll, oder "
                         f"Werte liegen in der Quarantäne): {zeiten}")

    async def _lieferung_bilden(self) -> bool:
        if (len(self._attr_ids) > ATTR_CACHE_MAX
                or dt_util.utcnow() - self._attr_ids_seit > timedelta(days=ATTR_CACHE_TAGE)):
            # Obergrenze und Alter: Der db-server kennt jeden Satz an seinem Hash, ein
            # geleerter Merker kostet nur ein erneutes Nachschlagen, nie einen doppelten
            # Satz. Das Nachschlagen hält den Satz auf dem Server frisch (010).
            self._attr_ids.clear()
            self._attr_ids_seit = dt_util.utcnow()
        self._zurueck_einreihen()
        stand: dict = {}
        rid = None
        rz = self._rest_vorn()
        if rz is not None:
            # 0.1.41: geretteter Rest als eigene Lieferung mit seiner festen ID
            rid = self._rest[0]
            zeilen, self.puffer = self.puffer[:len(rz)], self.puffer[len(rz):]
        else:
            # 0.1.61: Warteschlange und Nachlieferungen sind durch – der letzte Stand verworfener Zeilen geht mit
            stand, self._verworfen_stand = self._verworfen_stand, {}
            zeilen, self.puffer = [*stand.values(), *self.puffer], []

        def zuruecklegen() -> None:
            # Der Stand gehört nicht in den Puffer: Dort verdrängte er bei jedem Versuch neuere Zeilen
            eigene = {id(z) for z in stand.values()}
            for z in zeilen if eigene else ():
                if id(z) in eigene:
                    if z.entity_id in self._verworfen_stand:   # inzwischen ist ein neuerer Stand verdrängt worden
                        self.stats["verworfen_puffer"] += 1
                    else:
                        self._verworfen_stand[z.entity_id] = z
            self.puffer = [z for z in zeilen if id(z) not in eigene] + self.puffer

        def rest_anpassen() -> None:
            # 0.1.57: Ist der gerettete Rest um zurückgestellte Zeilen kleiner geworden, gilt der kleinere als
            # der Rest – er bleibt so vorn im Puffer erkennbar und behält seine feste ID (kein zweites Mal
            # nach einem Absturz). Ein leerer Rest ist erledigt.
            if rid is not None and self._rest is not None and len(self._rest[1]) != len(zeilen):
                self._rest = (rid, zeilen) if zeilen else None

        zeilen = self._bekannte_zurueckstellen(zeilen)
        rest_anpassen()
        self._in_arbeit = zeilen   # 0.1.48: für eine Sicherung beim Beenden sichtbar, solange gewartet wird
        try:
            try:
                datensaetze = await self._datensaetze(zeilen)
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                # 0.1.57: liegt es an einzelnen Entitäten oder Attributsätzen, nur diese herausnehmen
                zeilen, weg = await self._aussondern(zeilen)
                self._zurueckstellen(weg)
                rest_anpassen()
                self._in_arbeit = zeilen
                datensaetze = await self._datensaetze(zeilen)
            self._zurueck_erholt()
            # Zu alte Zeilen (wie _zu_alt) getrennt halten: Sonst ginge die ganze Lieferung
            # samt aller frischen Zeilen in die Quarantäne.
            grenze = self._alter_grenze()
            alt = [d for d in datensaetze if d[0] < grenze]
        except Exception as err:  # noqa: BLE001 – DB nicht erreichbar: Zeilen zurück in den Puffer
            self._in_arbeit = []
            zuruecklegen()
            self._fehlschlag(f"Register nicht erreichbar: {err}", err)
            return False
        except BaseException:
            # Abbruch (z. B. Zeitlimit beim Beenden): Zeilen nicht verlieren
            self._in_arbeit = []
            zuruecklegen()
            raise
        self._in_arbeit = []       # ab hier stehen sie in self.offen bzw. in der Quarantäne
        if alt:
            alt_ids = {id(d) for d in alt}
            datensaetze = [d for d in datensaetze if id(d) not in alt_ids]
        # 0.1.39: frische Zeilen zuerst übernehmen – scheiterte vorher die Quarantäne-Sicherung,
        # waren sie weder im Puffer noch in der offenen Lieferung
        namen, attr = self._meta
        self.offen = (Lieferung(datensaetze=datensaetze, id=rid, namen=namen, attr=attr) if rid
                      else Lieferung(datensaetze=datensaetze, namen=namen, attr=attr)) if datensaetze else None
        if alt:
            lief_alt = (Lieferung(datensaetze=alt, id=uuid.uuid5(rid, "zu_alt"), namen=namen, attr=attr) if rid
                        else Lieferung(datensaetze=alt, namen=namen, attr=attr))
            await self._alt_in_quarantaene(lief_alt)
        return True

    async def _senden(self) -> bool:
        lief = self.offen
        assert lief is not None
        if self._zu_alt(lief):
            # Nicht blind senden: Die Verdichtung würde so alte Daten nicht mehr erfassen,
            # und nach 30 Tagen schützt das Lieferprotokoll nicht mehr vor Doppelschreiben.
            lief.letzter_fehler = (f"zu alt (Daten ab {lief.von:%d.%m.%Y %H:%M} UTC), nicht automatisch "
                                   "gesendet – siehe README, Abschnitt Quarantäne")
            self._aus_nachliefern(lief)
            self.offen = None
            await self._in_quarantaene(lief)
            self._datei_noetig()
            self._alt_vermerken(lief)
            await self._paket_erledigt(lief)
            return True
        lief.versuche += 1
        nummern_stimmen = False
        try:
            await self._ziel_pruefen(lief)
            nummern_stimmen = True
            ergebnis = await self.db.liefern(lief)
        except Exception as err:  # noqa: BLE001
            lief.letzter_fehler = f"{type(err).__name__}: {err}"
            if ist_unbekannte_nummer(err) and not lief.datenfehler:
                # 0.1.65: Jemand hat eine Entität in der Datenbank gelöscht, während HA lief. Vorher ging jeder weitere Wert von ihr
                # in die Quarantäne, bis HA neu startete. Hilft das Neuladen nicht, zählt es ab jetzt wie jeder andere Datenfehler
                lief.datenfehler += 1
                self._nummern_neu_laden(f"Eine Entität gibt es in der Datenbank nicht mehr, lzs lädt die Entitäten neu und legt sie wieder an ({err})")
                return False
            # 0.1.63: auch, was schon vor dem Senden an der Lieferung scheitert (unbrauchbare Angaben zu den Nummern).
            # Vorher galt das als Verbindungsproblem: Diese eine Lieferung hielt alle anderen für immer auf.
            if ist_eingabefehler(err):
                lief.datenfehler += 1
                if lief.datenfehler >= DATENFEHLER_VERSUCHE:
                    # Erst ganz sichern, dann halbieren: Bricht das Halbieren ab, holt der
                    # Dienst später per Einzelabgleich nur das Fehlende nach (kein Doppel).
                    # 0.1.63: vorher aus den Nachlieferungen nehmen. Sonst stand sie in der Sicherung an beiden Stellen, und
                    # stürzte HA beim Halbieren ab, ging sie nach dem Start noch einmal raus.
                    self._aus_nachliefern(lief)
                    self.offen = None
                    lief.teilen = nummern_stimmen and lief.zeilen > 1     # 0.1.65: ist HA gleich weg, geht es nach dem Start weiter
                    await self._in_quarantaene(lief)
                    self._datei_noetig()
                    await self._paket_erledigt(lief)
                    # nummern_stimmen: sonst ist offen, zu welcher Entität die Werte gehören – nicht stückweise senden.
                    # 0.1.63: und nicht, solange die Platte noch die ganze Lieferung hat (als Paket oder in einer alten Sicherung):
                    # Beim nächsten Start käme sie von dort noch einmal, und der schon gesendete Teil stünde doppelt in der DB.
                    if nummern_stimmen and not self._sicherung_offen and not self.warteschlange.zu_loeschen:
                        return await self._isolieren(lief)
                    self._alt_vermerken(lief)      # auch das Brauchbare daraus fehlt in der DB: als Lücke zeigen
                    # weitermachen: die nächste Lieferung darf nicht blockiert werden
                    return True
            self._fehlschlag(f"Lieferung {lief.id} (Versuch {lief.versuche}) fehlgeschlagen: {lief.letzter_fehler}", err)
            return False
        if ergebnis == "schon_erhalten":
            _LOGGER.info("Lieferung %s war bereits angekommen, wird nicht doppelt geschrieben", lief.id)
        else:
            self.stats["zeilen_gesamt"] += lief.zeilen
        self.stats["lieferungen"] += 1
        self.stats["letzte_lieferung"] = dt_util.utcnow()
        self._geliefert_bis = lief.bis
        self.offen = None
        if self._rest is not None and lief.id == self._rest[0]:
            self._rest = None
        await self._paket_erledigt(lief)
        if self._aus_nachliefern(lief):
            try:
                await self._sichern(mit_puffer=False)
            except Exception as err:  # noqa: BLE001 – geliefert ist geliefert; alte Sicherung ist doppelsicher
                self._fehler(f"Sicherung nach Lieferung fehlgeschlagen ({err}), wird nachgeholt")
        self._erfolg()
        return True

    def _datei_noetig(self) -> None:
        """Die offene Lieferung liegt in der Quarantäne, aber noch nicht auf der Platte: Die Datei ihres Pakets muss bleiben."""
        if self._sicherung_offen and self._offen_paket is not None:
            self._nur_in_datei.add(self._offen_paket.id)

    def _fehlschlag(self, text: str, err: BaseException | None = None) -> None:
        """Fehler zählen, Wartezeit verlängern, Log nicht fluten. err: Liegt es nur an der Verbindung?"""
        if isinstance(err, Zurueckgespielt):
            self._datenbank_zurueckgespielt(err)      # 0.1.65: kein Fehler, gleich weiter mit neuen Nummern
            return
        self.stats["schreibfehler"] += 1
        self._fehler_in_folge += 1
        nur_weg = err is not None and ist_verbindungsfehler(err)
        warte = wartezeit(self._fehler_in_folge, basis=float(self.opt.get(OPT_INTERVAL, 5)),
                          **({"maximum": WARTEZEIT_VERBINDUNG_S} if nur_weg else {}))
        self._naechster_versuch = dt_util.utcnow() + timedelta(seconds=warte)
        n = self._fehler_in_folge
        # 1., 2., 3., dann 10., 20., ... Fehler in Folge ins Log (bei kurzer Wartezeit jeder 50.: gleich oft)
        laut = n <= 3 or n % (50 if nur_weg else 10) == 0
        self._fehler(f"{text} – nächster Versuch in {warte:.0f} s ({n}. Fehler in Folge)", laut=laut)

    def _erfolg(self) -> None:
        if self._fehler_in_folge:
            _LOGGER.warning("Lieferung wieder erfolgreich nach %d Fehlern in Folge", self._fehler_in_folge)
            if self.warteschlange.pakete:
                self._sicherung_offen = True      # 0.1.65: samt der Zeit, in der HA lief – siehe _sichern
        self._fehler_in_folge = 0
        self._naechster_versuch = None
        self._zuletzt_versiegelt = None
        self._versiegeln_pause_bis = None

    def _aus_nachliefern(self, lief: Lieferung) -> bool:
        for i, l in enumerate(self.nachliefern):
            if l is lief:
                del self.nachliefern[i]
                return True
        return False

    def _ist_nachlieferung(self, lief: Lieferung | None) -> bool:
        return lief is not None and any(l is lief for l in self.nachliefern)

    def _rest_vorn(self) -> list | None:
        """Zeilen des geretteten Rests, wenn sie noch vorn im Puffer stehen (sonst None)."""
        if self._rest is None:
            return None
        rz = self._rest[1]
        if len(self.puffer) >= len(rz) and all(a is b for a, b in zip(self.puffer, rz)):
            return rz
        return None

    def _rest_ausstehend(self) -> list | None:
        """0.1.41: Rest, der nur im Speicher existiert (Puffer oder offene Lieferung, noch nicht als
        Nachlieferung gesichert) – gehört in jede Sicherung, damit er einen Neustart übersteht."""
        if self._rest is None:
            return None
        if self._rest_vorn() is not None:
            return self._rest[1]
        if self.offen is not None and self.offen.id == self._rest[0] and not self._ist_nachlieferung(self.offen):
            return self._rest[1]
        return None

    @staticmethod
    def _alter_grenze() -> datetime:
        return dt_util.utcnow() - timedelta(days=LIEFERUNG_MAX_ALTER_TAGE)

    def _zu_alt(self, lief: Lieferung) -> bool:
        return lief.von is not None and lief.von < self._alter_grenze()

    def ausstehend(self, eids: set[str], von: datetime, bis: datetime) -> dict[str, set[datetime]]:
        """Zeitpunkte in [von, bis) noch nicht in der DB angekommener Zeilen dieser Entitäten (Puffer,
        offene Lieferung, Nachlieferungen, Quarantäne, Warteschlange) – der Import darf sie nicht doppeln."""
        aus: dict[str, set[datetime]] = {}

        def zeilen(liste) -> None:
            for z in liste:
                if z.entity_id in eids and von <= z.zeit < bis:
                    aus.setdefault(z.entity_id, set()).add(z.zeit)

        zeilen(self.puffer)
        zeilen(self._in_arbeit)   # 0.1.58: aus dem Puffer genommen, die Lieferung wird gerade gebildet
        zeilen(self._zurueck)
        zeilen(self._verworfen_stand.values())
        for p in self.warteschlange.pakete:
            if p.aeltester is not None and p.aeltester < bis:
                zeilen(p.zeilen)
        nr_eid: dict | None = None
        for lf in (self.offen, *self.nachliefern, *self.quarantaene):
            if lf is None or not lf.datensaetze or lf.von >= bis or lf.bis < von:
                continue
            namen = lf.namen
            if not namen and nr_eid is None:
                nr_eid = {v[0]: k for k, v in self._register.items()}
            for d in lf.datensaetze:
                if not von <= d[0] < bis:
                    continue
                eid = (namen.get(d[1]) or [None])[0] if namen else nr_eid.get(d[1])
                if eid in eids:
                    aus.setdefault(eid, set()).add(d[0])
        return aus
