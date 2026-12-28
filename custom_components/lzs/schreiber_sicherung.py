"""Schreiber, Platte: Warteschlange bei DB-Ausfall und Sicherung beim Beenden.

_versiegeln legt den Puffer als Paket ab (warteschlange.py), _paket_bilden macht daraus wieder eine Lieferung.
_sichern schreibt Quarantäne, Nachlieferungen und beim Beenden auch den Puffer nach .storage.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import uuid

from homeassistant.util import dt as dt_util

from .ablage import Ablage
from .const import DOMAIN, LEBENSZEICHEN_S, OPT_WARTESCHLANGE_MB, UNLESBAR_MAX, VERSIEGELN_S, VERSIEGELN_ZEILEN, VERWORFEN_MELDEN_S
from .db import Lieferung, ist_eingabefehler
from .logik import ausduennen, ohne_spannen
from .schreiber_zeile import Zeile
from .warteschlange import SICHER, Paket, paket_aus_json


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
        if self._sicherung_offen and self._store.darf_wieder:
            try:
                await self._sichern(mit_puffer=False)
            except Exception as err:  # noqa: BLE001
                self._fehler(f"Offene Lieferung nicht auf die Platte gesichert: {err}")
        self._zuletzt_versiegelt = jetzt
        if self.warteschlange.ohne_datei:
            # 0.1.66: Ein Paket hat noch keine Datei. Zuerst das: Sonst sammelten sich immer mehr davon im Speicher. Geht es nicht, bleibt
            # das Neue so lange im Puffer, der ist begrenzt
            await self._platte_nachholen()
            if self.warteschlange.ohne_datei:
                self._versiegeln_pause_bis = jetzt + timedelta(seconds=VERSIEGELN_S)
                return
        if not self.puffer:
            return
        # 0.1.66: Gerettete Zeilen vom letzten Beenden haben ihre feste ID schon (_rest) und kommen für sich in ein Paket. Vorher gingen
        # sie, wenn die Platte beim Start voll war, eine Minute später mit neuen Zeilen unter einer neuen ID hinein. In der Sicherung
        # standen sie da noch: Brach HA danach ab, kamen sie von beiden Stellen, also doppelt.
        rest = self._rest_vorn()
        if rest and not await self._paket_ablegen(len(rest), jetzt, self._rest[0]):
            return
        if self.puffer and not await self._paket_ablegen(len(self.puffer), jetzt):
            return
        self._versiegeln_pause_bis = None
        try:
            await self._warteschlange_begrenzen()
        except Exception as err:  # noqa: BLE001
            # 0.1.61: Platte – das Paket bleibt, wie es ist; der nächste Versuch kommt mit dem nächsten Versiegeln.
            # Vorher brach der Takt damit ab, und das bis dahin Verworfene blieb ungezählt.
            self._fehler(f"Warteschlange nicht auf die Grenze gekürzt ({err}), wird erneut versucht")

    async def _paket_ablegen(self, n: int, jetzt: datetime, pid: uuid.UUID | None = None) -> bool:
        """Die ersten n Zeilen des Puffers als Paket auf die Platte, pid: mit dieser ID. False: ging nicht, sie sind wieder im Puffer.

        0.1.66: Zurück in den Puffer kommen sie nur, wenn es die Datei sicher nicht gibt (Warteschlange.ablegen). Bricht HA hier ab,
        stehen sie schon als Paket in der Warteschlange, und das letzte Sichern bringt sie auf die Platte.
        """
        ws = self.warteschlange
        zeilen, self.puffer = self.puffer[:n], self.puffer[n:]
        try:
            await (ws.ablegen(zeilen) if pid is None else ws.ablegen(zeilen, pid=pid))
        except Exception as err:  # noqa: BLE001 – Platte voll/defekt: im Speicher behalten
            if not any(p.zeilen is zeilen for p in ws.pakete):       # nie beides: im Paket und im Puffer
                self.puffer = zeilen + self.puffer
                # 0.1.34: Pause wie beim normalen Versiegeln, sonst bei großem Puffer jeder Takt
                # (alle 5 s) ein neuer Schreibversuch samt Log-Warnung
                self._versiegeln_pause_bis = jetzt + timedelta(seconds=VERSIEGELN_S)
                self._fehler(f"Warteschlange: Paket nicht auf die Platte geschrieben ({err}), Werte bleiben im Speicher")
                return False
            self._fehler(f"Warteschlange: Unerwarteter Fehler nach dem Schreiben eines Pakets ({type(err).__name__}: {err}), es gilt trotzdem")
        self.stats["versiegelt"] += len(zeilen)
        if ws.festschreiben_versuche == 1 and ws.pakete[-1].stand != SICHER:
            # 0.1.66: beim ersten Mal auch in die Diagnose. Ins Log schreibt es schon warteschlange.py
            self._fehler(f"Warteschlange: Paket nicht sicher auf der Platte ({ws.festschreiben_fehler}), wird nachgeholt. "
                         "Geliefert wird es normal", laut=False)
        return True

    async def _platte_nachholen(self) -> None:
        """0.1.66: Pakete, die nicht sicher auf der Platte stehen, noch einmal festschreiben, mit ihrer ID (Warteschlange.nachholen)."""
        try:
            await self.warteschlange.nachholen()
        except Exception as err:  # noqa: BLE001 – die Pakete stehen im Speicher und werden geliefert
            self._fehler(f"Warteschlange: Nachholen auf der Platte nicht möglich ({err})")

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
                                      lambda z: (z.entity_id, z.zeit.replace(second=0, microsecond=0)), lambda z: z.zeit)),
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
                    # 0.1.63: Die erste Stufe hat je Minute nur den letzten Wert gelassen. Fällt auch der weg, fehlt die Minute
                    # von vorn. Galt diese Zeit schon als lückenlos (_lebend_frueher), das zuerst zurücknehmen, auch auf der
                    # Platte: Sonst behauptete es HA nach einem Absturz weiter.
                    # 0.1.65: ebenso die Zeit dieses Laufs, die _sichern mit auf die Platte schreibt
                    if nr == 2:
                        von, bis = min(z.zeit for z in weg).replace(second=0, microsecond=0), max(z.zeit for z in weg)
                        if self._luecke_merken(von, bis) or any(a <= bis and von <= b for a, b in self._lebend_gesichert):
                            await self._sichern(mit_puffer=False)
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
            # 0.1.63: Steht die Quarantäne nicht auf der Platte, geht der frische Teil trotzdem raus, und die Datei des
            # Pakets bleibt, bis es nachgeholt ist. Vorher (0.1.41) wartete alles dahinter auf eine freie Platte.
            # 0.1.65: Der Rest kann auch schon unter der ID des Pakets dort liegen (HA brach ab, bevor die Datei weg war): nicht doppelt
            schon = {d[:4] for q in self.quarantaene if q.id == p.id for d in q.datensaetze}
            alt = [d for d in alt if d[:4] not in schon]
            if alt:
                await self._alt_in_quarantaene(Lieferung(datensaetze=alt, id=uuid.uuid5(p.id, "zu_alt"),
                                                         namen=self._meta[0], attr=self._meta[1]))
            if self._sicherung_offen:
                self._nur_in_datei.add(p.id)
        if not datensaetze:
            await self.warteschlange.erledigen(p, loeschen=p.id not in self._nur_in_datei)   # alles zu alt
            return True
        self.offen = Lieferung(datensaetze=datensaetze, id=p.id, namen=self._meta[0], attr=self._meta[1])
        self._offen_paket = p
        return True

    async def _paket_erledigt(self, lief: Lieferung) -> None:
        """Lieferung aus einem Paket ist angekommen oder sicher in der Quarantäne: Datei weg."""
        p, self._offen_paket = self._offen_paket, None
        if p is not None and p.id == lief.id:
            if p.id in self._nur_in_datei and self._store.darf_wieder:
                # 0.1.41: Datei erst löschen, wenn alles andere (z. B. abgetrennte Quarantäne) auf der Platte steht
                try:
                    await self._sichern(mit_puffer=False)
                except Exception as err:  # noqa: BLE001
                    # 0.1.61: Die Datei bleibt, das Paket ist trotzdem erledigt. Vorher ging es wieder und wieder raus,
                    # bis die Sicherung klappte, und alles dahinter wartete (Platte voll = Lieferung steht).
                    self._fehler(f"Sicherung vor dem Löschen des Pakets fehlgeschlagen ({err}), Datei bleibt vorerst")
            await self.warteschlange.erledigen(p, loeschen=p.id not in self._nur_in_datei)

    async def _gespeichertes_lesen(self) -> dict:
        """Was beim letzten Beenden gesichert wurde: lieferungen (Quarantäne), nachliefern, offen, puffer, pakete, lebend, ziel.

        0.1.63: Jeder Teil wird einzeln geprüft. Was nicht stimmt (Datei von Hand geändert, aus zwei Ständen gemischt, von einer
        anderen Version), kommt beiseite, der Rest gilt. Vorher scheiterte daran jeder Start der Integration: Es wurde
        gar nichts mehr aufgezeichnet, bis jemand die Datei fand und löschte.
        """
        roh = await self._store.async_load()
        unlesbar: list[dict] = []

        def weg(teil: str, grund: object, inhalt: object) -> None:
            unlesbar.append({"teil": teil, "grund": str(grund), "inhalt": inhalt})

        if roh and not isinstance(roh, dict):
            weg("alles", "unbekannte Form", roh)
        roh = roh if isinstance(roh, dict) else {}

        def liste(teil: str, lesen, einzeln: bool = False) -> list:
            daten = roh.get(teil)
            if daten and einzeln:
                daten = [daten]
            if daten and not isinstance(daten, list):
                weg(teil, "keine Liste", daten)
            aus = []
            for d in daten if isinstance(daten, list) else ():
                try:
                    aus.append(lesen(d))
                except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError) as err:
                    weg(teil, err, d)
            return aus

        def spanne(d: list) -> tuple[datetime, datetime]:
            von, bis = (datetime.fromisoformat(x) for x in d)
            if von.utcoffset() is None or bis.utcoffset() is None or von >= bis:
                raise ValueError("Zeitspanne unbrauchbar")
            return von, bis

        lief = Lieferung.aus_json_geprueft
        aus = {"lebend": liste("lebend", spanne),
               "lieferungen": liste("lieferungen", lief), "nachliefern": liste("nachliefern", lief),
               "offen": liste("offen", lief, einzeln=True), "puffer": liste("puffer", Zeile.aus_json_geprueft),
               "pakete": liste("pakete", lambda d: paket_aus_json(d, Zeile.aus_json_geprueft)),
               "ziel": roh.get("ziel") if isinstance(roh.get("ziel"), str) else None}
        if unlesbar:
            self._sicherung_offen = True      # im nächsten Takt ohne das Unlesbare neu schreiben
            await self._unlesbares_ablegen(unlesbar)
        return aus

    async def _unlesbares_ablegen(self, teile: list[dict]) -> None:
        """0.1.63: Unlesbares nicht wegwerfen, sondern in einer eigenen Datei sammeln. Wirft nie."""
        ablage = Ablage(self.hass, 1, f"{DOMAIN}_{self.entry_id}_unlesbar")
        self._fehler(f"Sicherung vom letzten Beenden: {len(teile)} Teile unlesbar (z. B. {teile[0]['teil']}: "
                     f"{teile[0]['grund'][:120]}), beiseitegelegt in .storage/{ablage.key}. Alles andere läuft weiter")
        try:
            alt = await ablage.async_load()
            alt = alt if isinstance(alt, list) else []
            await ablage.async_save([*alt, *(t for t in teile if t not in alt)][-UNLESBAR_MAX:])
        except Exception as err:  # noqa: BLE001 – die Aufzeichnung geht vor
            self._fehler(f"Unlesbares nicht beiseitegelegt: {err}")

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
        # 0.1.66: Pakete, deren Datei nicht sicher entstand (die Platte streikte, oder HA brach das Schreiben ab), mit ihrer ID. Entstand sie
        # doch, erkennt sie der nächste Start daran
        pakete = self.warteschlange.fuer_sicherung
        if pakete:
            daten["pakete"] = [p.als_json() for p in pakete]
        # 0.1.63: Zeiten, in denen HA lief und deren Lebenszeichen noch aussteht (der db-server war weg)
        # 0.1.65: auch kurze. Bis dahin fiel weg, was höchstens eine Minute lang war. Die Werte daraus lagen dann hinter dem Beginn
        # der Lücke, und der feine Verlauf zog von ihnen eine gerade Linie über die Zeit ohne HA. Unter einer Sekunde ist es nur
        # die Zeit seit dem letzten Lebenszeichen von eben
        # Und auch, während der Rückstand eines Ausfalls ankommt: Bricht HA dabei ab, sind die gelieferten Pakete weg, und niemand
        # weiß mehr, dass aus ihrer Zeit nichts fehlt. Bis zur ältesten Zeile, die nur im Speicher steht – die ginge dabei
        # verloren. Im Ausfall nur bis zum ältesten Paket: Ab da belegen sie es selbst, und sie können noch gekürzt werden. Was beim
        # Beginn des Ausfalls unterwegs war (nachliefern), steht in dieser Datei
        lebend = list(self._lebend_frueher)
        if self._lebend_bis is not None and not self.passiv:
            ende, mehr_als = dt_util.utcnow(), 1
            if not mit_puffer:
                eigen = self.offen if self._offen_paket is None and not self._ist_nachlieferung(self.offen) else None
                aus = [*(z.zeit for z in (*self._in_arbeit, *self.puffer, *self._zurueck)), *([eigen.von] if eigen and eigen.zeilen else [])]
                if self._fehler_in_folge:
                    aus += [p.aeltester for p in self.warteschlange.pakete if p.zeilen]
                elif not self.nachliefern:
                    mehr_als = LEBENSZEICHEN_S           # im Alltag kommt gleich das nächste Lebenszeichen
                ende = min([ende, *(t - timedelta(milliseconds=1) for t in aus)])
            if ende - self._lebend_bis > timedelta(seconds=mehr_als):
                lebend += [s for s in ohne_spannen(self._lebend_bis, ende, sorted(self._verworfen_zeiten + self._stillstand))
                           if s[1] - s[0] > timedelta(seconds=1)]
        if lebend:
            daten["lebend"] = [[a.isoformat(), b.isoformat()] for a, b in lebend]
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
        self._lebend_gesichert = lebend
        self._pakete_in_datei = bool(pakete)
        for p in pakete:
            p.in_sicherung = True
        self._lose_in_datei = mit_puffer and bool(daten["puffer"])     # 0.1.65: siehe _mit_id_sichern
        self._nur_in_datei.clear()
        if rz is None and self._rest is not None and not mit_puffer:
            self._rest = None   # Rest ist geliefert oder als Nachlieferung/Quarantäne gesichert
