"""Schreiber, Platte: Warteschlange bei DB-Ausfall und Sicherung beim Beenden.

_versiegeln legt den Puffer als Paket ab (warteschlange.py), _paket_bilden macht daraus wieder eine Lieferung.
_sichern schreibt Quarantäne, Nachlieferungen und beim Beenden auch den Puffer nach .storage.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import uuid

from homeassistant.util import dt as dt_util

from .const import OPT_WARTESCHLANGE_MB, VERSIEGELN_S, VERSIEGELN_ZEILEN, VERWORFEN_MELDEN_S
from .db import Lieferung, ist_eingabefehler
from .logik import ausduennen
from .warteschlange import Paket


class SicherungsTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    async def _versiegeln(self, jetzt: datetime) -> None:
        """Bei DB-Ausfall: Puffer als Paket auf die HA-Platte legen (0.1.31).

        Erst nach VERSIEGELN_S seit Beginn des Ausfalls (kurze Ausfälle nie auf die Platte),
        dann höchstens so oft, außer der Puffer wird groß. Eine schon gebildete Lieferung
        (mit DB-Nummern) wird als Nachlieferung gesichert und behält ihre ID.
        """
        if self._zuletzt_versiegelt is None:
            # Uhr startet mit dem Ausfall. 0.1.61: War der db-server mittendrin kurz wieder da, liegen noch Werte von
            # vorher im Speicher – dann zählt deren Alter. Vorher begann die Minute neu, und ein Absturz von HA
            # verlor bis zu zwei Minuten statt einer.
            alt = [z.zeit for z in self.puffer[:1]]
            if self.offen is not None and self._offen_paket is None and not self._ist_nachlieferung(self.offen):
                alt.append(self.offen.von)
            self._zuletzt_versiegelt = max(min([jetzt, *alt]), jetzt - timedelta(seconds=VERSIEGELN_S))
        if self._versiegeln_pause_bis is not None and jetzt < self._versiegeln_pause_bis:
            return   # 0.1.34: nach Schreibfehler (Platte voll) nicht bei jedem Takt erneut
        if (len(self.puffer) < VERSIEGELN_ZEILEN
                and (jetzt - self._zuletzt_versiegelt).total_seconds() < VERSIEGELN_S):
            return
        if (self.offen is not None and self._offen_paket is None
                and not self._ist_nachlieferung(self.offen)):
            self.nachliefern.insert(0, self.offen)
            self._sicherung_offen = True   # 0.1.39: vorgemerkt ist noch nicht gesichert
        if self._sicherung_offen:
            try:
                await self._sichern(mit_puffer=False)
            except Exception as err:  # noqa: BLE001
                self._fehler(f"Offene Lieferung nicht auf die Platte gesichert: {err}")
        self._zuletzt_versiegelt = jetzt
        if not self.puffer:
            return
        zeilen, self.puffer = self.puffer, []
        try:
            await self.warteschlange.ablegen(zeilen)
        except Exception as err:  # noqa: BLE001 – Platte voll/defekt: im Speicher behalten
            self.puffer = zeilen + self.puffer
            # 0.1.34: Pause wie beim normalen Versiegeln, sonst bei großem Puffer jeder Takt
            # (alle 5 s) ein neuer Schreibversuch samt Log-Warnung
            self._versiegeln_pause_bis = jetzt + timedelta(seconds=VERSIEGELN_S)
            self._fehler(f"Warteschlange: Paket nicht auf die Platte geschrieben ({err}), Werte bleiben im Speicher")
            return
        self._versiegeln_pause_bis = None
        self.stats["versiegelt"] += len(zeilen)
        try:
            await self._warteschlange_begrenzen()
        except Exception as err:  # noqa: BLE001
            # 0.1.61: Platte – das Paket bleibt, wie es ist; der nächste Versuch kommt mit dem nächsten Versiegeln.
            # Vorher brach der Takt damit ab, und das bis dahin Verworfene blieb ungezählt.
            self._fehler(f"Warteschlange nicht auf die Grenze gekürzt ({err}), wird erneut versucht")

    async def _warteschlange_begrenzen(self) -> None:
        """Warteschlange auf die MB-Grenze bringen. Zählerstände und Ausfälle bleiben immer.

        1. Momentanwerte der ältesten Pakete ausdünnen (je Entität und Minute der letzte Wert).
        2. Reicht das nicht: Momentanwerte der ältesten Pakete ganz verwerfen.
        Jedes Verwerfen wird gezählt und gemeldet (Sensor "Werte in Warteschlange"). 0.1.61: Die Zeit aus 2. zeigt
        werte() danach als Lücke, und der letzte Stand je Entität geht noch mit (_verwerfen).
        """
        grenze = int(self.opt.get(OPT_WARTESCHLANGE_MB, 100) or 100) * 1024 * 1024
        ws = self.warteschlange
        # 0.1.56: einmal zusammenzählen und nach jedem Kürzen um den Unterschied fortschreiben. Vorher wurde
        # je Paket über alle Pakete summiert (zweimal quadratisch: 5.000 Pakete = über 1 s in der Hauptschleife).
        belegt = ws.groesse
        if belegt <= grenze:
            self._warteschlange_voll_gemeldet = False
            return
        stufen = (
            (1, lambda zs: ausduennen(zs, lambda z: z.wichtig,
                                      lambda z: (z.entity_id, z.zeit.replace(second=0, microsecond=0)))),
            (2, lambda zs: ([z for z in zs if z.wichtig], [z for z in zs if not z.wichtig])),
        )
        try:
            for nr, stufe in stufen:
                for p in list(ws.pakete):
                    if belegt <= grenze:
                        break
                    if p is self._offen_paket or p.stufe >= nr:
                        continue
                    behalten, weg = stufe(p.zeilen)
                    if not weg:
                        p.stufe = nr
                        await asyncio.sleep(0)   # nach einem Neustart alle Pakete einmal: HA dazwischen drankommen lassen
                        continue
                    vorher = p.groesse
                    await ws.ersetzen(p, behalten)       # scheitert das Schreiben, geht der Fehler an den Aufrufer
                    p.stufe = nr
                    belegt += (p.groesse if behalten else 0) - vorher
                    self._attr_merker_vergessen(weg)
                    verloren = self._verwerfen(weg) if nr == 2 else len(weg)
                    self.stats["verworfen_warteschlange"] += verloren
                    self._warteschlange_verworfen_offen += verloren
                if belegt <= grenze:
                    break
        finally:
            # Bei voller Warteschlange kommt das jede Minute vor: höchstens alle 15 min ins Log, mit der Zahl
            # seit der letzten Meldung (nichts wird verschwiegen; der Sensor zählt laufend mit)
            jetzt = dt_util.utcnow()
            if self._warteschlange_verworfen_offen and (
                    self._warteschlange_verworfen_gemeldet is None
                    or (jetzt - self._warteschlange_verworfen_gemeldet).total_seconds() >= VERWORFEN_MELDEN_S):
                self._fehler(f"Warteschlange über {grenze // 1048576} MB: {self._warteschlange_verworfen_offen} "
                             f"Momentanwerte verworfen (älteste zuerst; Zählerstände und Ausfälle bleiben; seit Start "
                             f"{self.stats['verworfen_warteschlange']})")
                self._warteschlange_verworfen_gemeldet = jetzt
                self._warteschlange_verworfen_offen = 0
        if ws.groesse > grenze and not self._warteschlange_voll_gemeldet:
            self._warteschlange_voll_gemeldet = True
            unl = (f"; davon {ws.unlesbar_groesse // 1048576} MB in unlesbaren Dateien ({len(ws.unlesbar)}), "
                   f"die liegen bleiben" if ws.unlesbar_groesse else "")
            self._fehler(f"Warteschlange enthält nur noch Zählerstände/Ausfälle und ist trotzdem über "
                         f"{grenze // 1048576} MB – es wird nichts davon verworfen{unl}")

    async def _paket_bilden(self, p: Paket) -> bool:
        """Paket aus der Warteschlange zur Lieferung machen – mit der UUID des Pakets.

        Das Paket bleibt auf der Platte, bis die Lieferung bestätigt (oder in der
        Quarantäne gesichert) ist. Ein zu alter Teil geht unter einer aus der Paket-ID
        abgeleiteten, festen ID in die Quarantäne (auch nach Absturz nur einmal).
        """
        try:
            zeilen = p.zeilen
            if self._zurueck_grund and any(z.entity_id in self._zurueck_grund for z in zeilen):
                # 0.1.57: Zeilen schon bekannter, nicht registrierbarer Entitäten ohne neuen Versuch herausnehmen.
                # Erst die Platte, dann der Speicher: Scheitert das Schreiben, bleibt das Paket ganz (nichts doppelt).
                weg = [z for z in zeilen if z.entity_id in self._zurueck_grund]
                zeilen = [z for z in zeilen if z.entity_id not in self._zurueck_grund]
                await self.warteschlange.ersetzen(p, zeilen)
                self._zurueckstellen(weg)
                if not zeilen:
                    return True   # das ganze Paket bestand aus zurückgestellten Zeilen: Datei ist weg
            try:
                datensaetze = await self._datensaetze(zeilen)
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                zeilen, weg = await self._aussondern(zeilen)
                if weg:
                    await self.warteschlange.ersetzen(p, zeilen)
                    self._zurueckstellen(weg)
                    if not zeilen:
                        return True
                datensaetze = await self._datensaetze(zeilen)
            self._zurueck_erholt()
        except Exception as err:  # noqa: BLE001 – DB weg: Paket bleibt einfach liegen
            self._fehlschlag(f"Register nicht erreichbar: {err}", err)
            return False
        grenze = self._alter_grenze()
        alt = [d for d in datensaetze if d[0] < grenze]
        if alt:
            datensaetze = [d for d in datensaetze if d[0] >= grenze]
            try:
                await self._alt_in_quarantaene(Lieferung(datensaetze=alt, id=uuid.uuid5(p.id, "zu_alt"),
                                                         namen=self._meta[0], attr=self._meta[1]))
            except Exception as err:  # noqa: BLE001
                # 0.1.41: Quarantäne nicht auf der Platte – Paket bleibt liegen, nächster Takt versucht es
                # erneut (vorher galt der Teil beim nächsten Takt als gesichert, die Datei wurde gelöscht)
                self._fehler(f"Quarantäne nicht gesichert ({err}), Paket bleibt auf der Platte")
                return False
        if not datensaetze:
            await self.warteschlange.erledigen(p)   # alles zu alt: steht sicher in der Quarantäne
            return True
        self.offen = Lieferung(datensaetze=datensaetze, id=p.id, namen=self._meta[0], attr=self._meta[1])
        self._offen_paket = p
        return True

    async def _paket_erledigt(self, lief: Lieferung) -> None:
        """Lieferung aus einem Paket ist angekommen oder sicher in der Quarantäne: Datei weg."""
        p, self._offen_paket = self._offen_paket, None
        if p is not None and p.id == lief.id:
            if self._sicherung_offen:
                # 0.1.41: Datei erst löschen, wenn alles andere (z. B. abgetrennte Quarantäne) auf der Platte steht
                try:
                    await self._sichern(mit_puffer=False)
                except Exception as err:  # noqa: BLE001
                    # 0.1.61: Die Datei bleibt, das Paket ist trotzdem erledigt. Vorher ging es wieder und wieder raus,
                    # bis die Sicherung klappte, und alles dahinter wartete (Platte voll = Lieferung steht).
                    self._fehler(f"Sicherung vor dem Löschen des Pakets fehlgeschlagen ({err}), Datei bleibt vorerst")
            await self.warteschlange.erledigen(p, loeschen=not self._sicherung_offen)

    async def _sichern(self, mit_puffer: bool) -> None:
        """Quarantäne und Nachlieferungen immer, offene Lieferung und Puffer nur beim Beenden.

        Im laufenden Betrieb wird der Puffer bewusst nicht gespeichert: nach einem
        Absturz würde ein veralteter Stand sonst doppelt geliefert.
        """
        if self._beendet:
            # Nach dem Beenden ist jede Sicherung die letzte: immer mit Puffer und
            # offener Lieferung (sonst überschreibt ein laufender Takt die Sicherung)
            mit_puffer = True
        daten: dict = {
            "lieferungen": [l.als_json() for l in self.quarantaene],
            "nachliefern": [l.als_json() for l in self.nachliefern],
        }
        if self._ziel:
            daten["ziel"] = self._ziel   # 0.1.43: erkennt beim nächsten Start einen DB-Wechsel
        rz = self._rest_ausstehend()
        if mit_puffer:
            offen = self.offen if not self._ist_nachlieferung(self.offen) else None
            if self._offen_paket is not None:
                offen = None   # liegt schon als Paket auf der Platte
            daten["offen"] = offen.als_json() if offen is not None else None
            # 0.1.48: samt der Zeilen, aus denen ein noch laufender Takt gerade eine Lieferung bildet
            # 0.1.57: und der zurückgestellten (kommen nach dem Start mit dem Puffer wieder)
            # 0.1.61: und des letzten Stands verworfener Werte
            daten["puffer"] = [z.als_json() for z in (*self._in_arbeit, *self.puffer, *self._zurueck,
                                                      *self._verworfen_stand.values())]
            if offen is not None and self._rest is not None and offen.id == self._rest[0]:
                rz = None   # steckt als "offen" mit seiner ID in der Sicherung
        elif rz is not None:
            # 0.1.41: geretteter Rest nur im Speicher – mit in die Sicherung (feste ID, doppelsicher).
            # Vorher ersetzte z. B. die Quarantäne-Sicherung beim Start den einzigen vollständigen Stand.
            daten["puffer"] = [z.als_json() for z in rz]
        self._sicherung_offen = True   # 0.1.41: erst nach gelungenem Schreiben gilt es als gesichert
        await self._store.async_save(daten)
        self._sicherung_offen = False
        if rz is None and self._rest is not None and not mit_puffer:
            self._rest = None   # Rest ist geliefert oder als Nachlieferung/Quarantäne gesichert
