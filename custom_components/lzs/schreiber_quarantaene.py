"""Schreiber, Quarantäne: Lieferungen, die der db-server nicht annimmt oder die zu alt sind.

Sie werden beiseitegelegt, damit alles andere weiterläuft; verworfen wird nichts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import logging
import uuid

from homeassistant.util import dt as dt_util

from .const import DOMAIN, HALBIEREN_MAX_AUFRUFE, HALBIEREN_REST_AUFRUFE, ROHDATEN_MIN_TAGE
from .db import Lieferung, ist_eingabefehler, ist_verbindungsfehler

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")


class QuarantaeneTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    async def _in_quarantaene(self, lief: Lieferung) -> None:
        """Nicht schreibbare Lieferung beiseitelegen statt alles zu blockieren. Nichts geht verloren."""
        # 0.1.41: bei Wiederholung nicht mehrfach. 0.1.65: dann gilt die jetzige – sie wird gleich geteilt (_isolieren)
        self.quarantaene = [*(q for q in self.quarantaene if q.id != lief.id), lief]
        await self._quarantaene_speichern()
        self.stats["schreibfehler"] += 1
        self._fehler(
            f"Lieferung {lief.id} ({lief.zeilen} Zeilen) nach {lief.datenfehler} Datenfehlern in "
            f"Quarantäne: {lief.letzter_fehler}"
        )
        _LOGGER.error("Lieferung %s in Quarantäne. Nach Behebung: Dienst %s.quarantaene_wiederholen",
                      lief.id, DOMAIN)

    def _alt_vermerken(self, lief: Lieferung) -> None:
        """0.1.61: Zu alte Werte liegen nur in der Quarantäne. In der DB fehlen sie: Das Lebenszeichen lässt ihre
        Zeit aus, und der heutige Stand wird nach dem Rückstand mit der DB abgeglichen (wie beim Start).
        0.1.63: ebenso eine Lieferung, die wegen eines einzigen unbrauchbaren Werts ganz dort liegt (_senden)."""
        self._luecke_merken(lief.von, lief.bis)
        self._startbestand_offen = True

    async def _alt_in_quarantaene(self, lief_alt: Lieferung) -> None:
        self._alt_vermerken(lief_alt)
        if any(q.id == lief_alt.id for q in self.quarantaene):
            von, bis = lief_alt.von, lief_alt.bis
            schon = {d[:4] for q in self.quarantaene if q.datensaetze and q.von <= bis and von <= q.bis for d in q.datensaetze}
            mehr = [d for d in lief_alt.datensaetze if d[:4] not in schon]
            if not mehr:
                # Paket nach Absturz erneut gebildet: Teil liegt schon in der Quarantäne. 0.1.41: aber
                # erst dann wirklich sicher, wenn die Quarantäne auch auf der Platte steht
                if self._sicherung_offen and self._store.darf_wieder:
                    await self._quarantaene_speichern()
                return
            # 0.1.65: Seit dem letzten Mal (HA startete neu) ist mehr aus diesem Paket zu alt geworden. Vorher galt es als erledigt,
            # und was dazugekommen war, ging mit der Datei verloren. Als eigener Eintrag: Die Nummern im anderen können inzwischen
            # zu einer anderen Datenbank gehören
            lief_alt = Lieferung(datensaetze=mehr, namen=lief_alt.namen, attr=lief_alt.attr)
        lief_alt.letzter_fehler = (f"zu alt (Daten ab {lief_alt.von:%d.%m.%Y %H:%M} UTC), getrennt von "
                                   "den frischen Zeilen und nicht automatisch gesendet – siehe README, "
                                   "Abschnitt Quarantäne")
        self.stats["zu_alt_abgetrennt"] += lief_alt.zeilen
        await self._in_quarantaene(lief_alt)

    async def _isolieren(self, lief: Lieferung) -> bool:
        """Quarantäne-Eintrag halbieren: gute Datensätze liefern, nur fehlerhafte behalten.

        Rückgabe: False, wenn der db-server mittendrin weg war. Der Eintrag bleibt dann vorgemerkt (teilen), ebenso, wenn HA
        mittendrin beendet wird (0.1.65, _angefangene_teilen). Vorher blieben alle brauchbaren Zeilen in der Quarantäne,
        bis jemand den Dienst aufrief, und ihre Zeit galt als lückenlos.
        """
        if lief.zeilen <= 1:
            return True
        try:
            teile = await self._einkreisen(lief, erst_ganz=False)
        except Exception as err:  # noqa: BLE001
            return await self._teilen_gescheitert(lief, err)
        await self._geteilt(lief, teile)
        return True

    async def _angefangene_teilen(self) -> None:
        """0.1.65: HA oder der db-server war weg, während die unbrauchbaren Zeilen einer Lieferung gesucht wurden: fortsetzen.

        Was schon ankam, wird Zeile für Zeile erkannt (wie beim Dienst). Die ID allein reicht hier nicht: Nimmt der db-server
        inzwischen alles an, käme ein Teil sonst doppelt.
        """
        for lief in [q for q in self.quarantaene if q.teilen]:
            teile = [lief]
            if not self._zu_alt(lief):
                try:
                    await self._ziel_pruefen(lief)
                    fehlend = await self.db.fehlende_datensaetze(lief)
                    offen = lief if len(fehlend) == lief.zeilen else Lieferung(
                        datensaetze=fehlend, datenfehler=lief.datenfehler, letzter_fehler=lief.letzter_fehler).mit_meta(lief)
                    teile = await self._einkreisen(offen, erst_ganz=True) if fehlend else []
                except Exception as err:  # noqa: BLE001
                    if await self._teilen_gescheitert(lief, err):
                        continue
                    return
            await self._geteilt(lief, teile)

    async def _teilen_gescheitert(self, lief: Lieferung, err: Exception) -> bool:
        """Rückgabe: False, wenn nur der db-server weg ist – dann geht es später weiter."""
        if ist_verbindungsfehler(err):
            self._fehlschlag(f"db-server weg, während die unbrauchbaren Zeilen von {lief.id} gesucht wurden: {err}", err)
            return False
        self._fehler(f"Halbieren von {lief.id} abgebrochen, bleibt ganz in der Quarantäne: {err}")
        await self._geteilt(lief, [lief])     # Dienst holt den Rest nach
        return True

    async def _geteilt(self, lief: Lieferung, teile: list[Lieferung]) -> None:
        """Den Quarantäne-Eintrag durch das ersetzen, was der db-server nicht annimmt."""
        for t in teile:
            t.teilen = False
            if t.zeilen > 1:
                self._alt_vermerken(t)     # 0.1.65: darunter können brauchbare sein, die in der DB fehlen: als Lücke zeigen
        self.quarantaene = [x for q in self.quarantaene for x in (teile if q is lief else [q])]
        await self._quarantaene_speichern()
        rest = sum(t.zeilen for t in teile)
        if rest < lief.zeilen:
            _LOGGER.warning("Quarantäne %s: %d Datensätze geliefert, %d mit Datenfehler bleiben", lief.id, lief.zeilen - rest, rest)

    async def _einkreisen(self, lief: Lieferung, erst_ganz: bool) -> list[Lieferung]:
        """0.1.65: Halbierend liefern, bis nur unbrauchbare Zeilen übrig sind. Geht etwas durch, liegt es nur an einzelnen Zeilen:
        Dann noch einmal mehr Aufrufe für den Rest. Vorher konnten zwei unbrauchbare Zeilen Hunderte brauchbare mitnehmen."""
        teile = await self._halbierend_liefern(lief, [HALBIEREN_MAX_AUFRUFE], erst_ganz)
        if sum(t.zeilen for t in teile) == lief.zeilen:
            return teile
        budget, aus = [HALBIEREN_REST_AUFRUFE], []
        for t in teile:
            aus += await self._halbierend_liefern(t, budget) if t.zeilen > 1 else [t]
        return aus

    async def _halbierend_liefern(self, lief: Lieferung, budget: list[int],
                                  erst_ganz: bool = True) -> list[Lieferung]:
        """Liefern; bei Datenfehler in Hälften. Rückgabe: Teile, die weiter scheitern.

        Andere Fehler (Verbindung, Zeitlimit) gehen an den Aufrufer: Was bis dahin
        geliefert ist, steht in der DB, der Rest wird per Einzelabgleich nachgeholt.
        budget[0] = verbleibende DB-Aufrufe; ist es aufgebraucht, bleibt ein Teil ganz.
        Scheitern alle Datensätze, kommt die Lieferung unverändert zurück.
        """
        if erst_ganz:
            if budget[0] <= 0:
                return [lief]
            budget[0] -= 1
            try:
                await self.db.liefern(lief)
                return []
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                lief.letzter_fehler = f"{type(err).__name__}: {err}"
                if lief.zeilen <= 1:
                    return [lief]
        mitte = lief.zeilen // 2
        teile: list[Lieferung] = []
        for haelfte in (lief.datensaetze[:mitte], lief.datensaetze[mitte:]):
            teil = Lieferung(datensaetze=haelfte, id=self._teil_id(lief, haelfte), datenfehler=lief.datenfehler,
                             letzter_fehler=lief.letzter_fehler).mit_meta(lief)
            teile += await self._halbierend_liefern(teil, budget)
        if sum(t.zeilen for t in teile) == lief.zeilen:
            return [lief]  # nichts ging durch: zusammenlassen
        return teile

    @staticmethod
    def _teil_id(lief: Lieferung, datensaetze: list) -> uuid.UUID:
        """0.1.63: Feste ID eines Teils, aus der Lieferung und seinem Inhalt. Kommt dieselbe Lieferung nach einem Absturz noch
        einmal, erkennt der db-server die Teile, die schon da sind. Vorher bekam jeder Teil eine neue ID und stand dann doppelt da."""
        h = hashlib.sha256()
        for zeit, *rest in datensaetze:
            h.update(repr((zeit.astimezone(UTC).isoformat(), *rest)).encode("utf-8", "surrogatepass"))
        return uuid.uuid5(lief.id, h.hexdigest())

    async def _quarantaene_speichern(self) -> None:
        """0.1.63: Wirft nicht. Geht es nicht (Platte voll), steht die Quarantäne vorerst nur im Speicher, wird nachgeholt
        (_sicherung_offen), und bis dahin bleibt die Datei des Pakets, aus dem die Zeilen kommen. Früher hielt eine einzige
        solche Lieferung alles dahinter auf – fiel nur nicht auf, weil HA den Fehler verschwieg (siehe ablage.py)."""
        try:
            await self._sichern(mit_puffer=False)
        except Exception as err:  # noqa: BLE001
            self._fehler(f"Quarantäne nicht auf die Platte gesichert ({err}), wird nachgeholt")

    async def quarantaene_wiederholen(self, auch_alte: bool = False) -> dict:
        """Lieferungen aus der Quarantäne erneut senden.

        Schon angekommene Datensätze werden einzeln erkannt (Lieferprotokoll oder
        Abgleich jedes Datensatzes) und nicht doppelt geschrieben; fehlt nur ein Teil,
        wird nur dieser Teil geliefert. Zu alte Lieferungen nur mit auch_alte; danach müssen die
        Stufen für diesen Zeitraum auf dem db-server nachgerechnet werden.

        Daten vor der Rohdatengrenze werden auch mit auch_alte NICHT gesendet: Die
        Rohdaten dieser Tage sind schon gelöscht, und ein Nachrechnen der Stufen aus
        den dann unvollständigen Rohdaten würde Stufenwerte aller Entitäten löschen.
        Solche Lieferungen bleiben in der Quarantäne (Ergebnis "gesperrt").
        """
        ok, schon, teil, gesperrt, fehlerhaft, rest = 0, 0, 0, 0, 0, []
        if self.schema_sperre is not None:
            # 0.1.30: nicht in ein unpassendes Schema schreiben, Quarantäne bleibt unverändert
            return {"geliefert": 0, "schema_passt_nicht": self.schema_sperre,
                    "verbleibend": len(self.quarantaene)}
        async with self._lock:
            grenze = self._rohdatengrenze()
            for lief in self.quarantaene:
                # Je Datensatz nach der Rohdatengrenze trennen: Nur was davor liegt, bleibt
                # gesperrt. Eine Lieferung über mehrere Tage (z. B. nach einem DB-Ausfall oder
                # aus einer älteren Version) blockiert so nicht ihre jüngeren Datensätze.
                vor = [d for d in lief.datensaetze if d[0] < grenze]
                arbeit = lief
                if vor:
                    gesperrt_lief = lief if len(vor) == lief.zeilen else Lieferung(
                        datensaetze=vor, versuche=lief.versuche, datenfehler=lief.datenfehler).mit_meta(lief)
                    gesperrt_lief.letzter_fehler = (
                        f"vor der Rohdatengrenze (Daten ab {gesperrt_lief.von:%d.%m.%Y %H:%M} UTC, Grenze "
                        f"{grenze:%d.%m.%Y} 00:00 UTC): Rohdaten dieses Zeitraums sind auf dem db-server "
                        "schon gelöscht; Nachliefern ist gesperrt, Daten bleiben in der Quarantäne")
                    _LOGGER.warning("Quarantäne-Lieferung %s: %d Datensätze nicht gesendet: %s",
                                    lief.id, len(vor), gesperrt_lief.letzter_fehler)
                    gesperrt += 1
                    rest.append(gesperrt_lief)
                    if gesperrt_lief is lief:
                        continue
                    # Der jüngere Teil behält die ID: War die Lieferung schon angekommen,
                    # erkennt das Lieferprotokoll sie weiterhin (kein Doppelschreiben)
                    arbeit = Lieferung(datensaetze=[d for d in lief.datensaetze if d[0] >= grenze],
                                       id=lief.id, versuche=lief.versuche, datenfehler=lief.datenfehler,
                                       letzter_fehler=lief.letzter_fehler).mit_meta(lief)
                if self._zu_alt(arbeit) and not auch_alte:
                    rest.append(arbeit)
                    continue
                try:
                    await self._ziel_pruefen(arbeit)
                    fehlend = await self.db.fehlende_datensaetze(arbeit)
                    if not fehlend:
                        schon += 1
                        continue
                    kandidat = arbeit if len(fehlend) == arbeit.zeilen else Lieferung(
                        datensaetze=fehlend, datenfehler=lief.datenfehler).mit_meta(arbeit)
                    # Bei Datenfehler halbieren: Gutes geht in die DB, nur Fehlerhaftes bleibt
                    uebrig = await self._einkreisen(kandidat, erst_ganz=True)
                    if uebrig:
                        rest.extend(uebrig)
                        fehlerhaft += sum(t.zeilen for t in uebrig)
                        if sum(t.zeilen for t in uebrig) == kandidat.zeilen:
                            continue  # nichts geliefert
                    if kandidat is not lief:
                        teil += 1
                    ok += 1
                except Exception as err:  # noqa: BLE001
                    # nur den nicht gesperrten Teil zurücklegen (der gesperrte liegt schon in rest)
                    arbeit.letzter_fehler = f"{type(err).__name__}: {err}"
                    rest.append(arbeit)
            self.quarantaene = rest
            await self._quarantaene_speichern()
        self._melden()
        return {"geliefert": ok, "davon_teilweise": teil, "schon_vorhanden": schon, "verbleibend": len(rest),
                "gesperrt": gesperrt, "zeilen_mit_datenfehler": fehlerhaft}

    @staticmethod
    def _rohdatengrenze() -> datetime:
        """Ab hier sind die Rohdaten auf dem db-server sicher noch vollständig.

        lzs_aufraeumen löscht nur ganze UTC-Tage vor date_trunc('day', now() - 10 Tage).
        Diese Grenze rückt nur vor; ein Tag ab hier wurde also nie gelöscht.
        """
        return (dt_util.utcnow() - timedelta(days=ROHDATEN_MIN_TAGE)).replace(
            hour=0, minute=0, second=0, microsecond=0)
