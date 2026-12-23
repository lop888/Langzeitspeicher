"""Schreiber, Ausfälle: Fehler-Entitäten, Mindestdauer und Ausnahmen der Ausfall-Liste."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import State, callback
from homeassistant.util import dt as dt_util

from .const import (
    ART_LETZTER,
    DEFAULT_OPTIONS,
    FEHLER_AUSNAHMEN_WIEDERHOLEN_S,
    OPT_FEHLER_AUSNAHMEN,
    OPT_FEHLER_ENTITAETEN,
)
from .logik import FEHLER_OK, WAS_ENTITAET, WAS_FEHLER, ausgeblendet, ausnahme_gueltig, fehler_entitaet
from .schreiber_zeile import Zeile


class AusfallTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    @property
    def fehler_aktiv(self) -> bool:
        """Fehler-Entitäten schreiben: Option an UND der db-server behält sie (SQL 013)."""
        return bool(self.opt.get(OPT_FEHLER_ENTITAETEN)) and bool(getattr(self.db, "mit_fehler", False))

    def _fehler_melden(self, st: State, code: int, zeit: datetime | None = None, pause: bool = False) -> bool:
        """Fehlercode in die Fehler-Entität, nur bei einem Wechsel (siehe FehlerVerfolger).

        Profile (0.1.29) für den Bereich Fehler:
          Sperre (gerade aktiv)       -> kein neuer Ausfall; zum Fensterende nachgeholt, wenn
                                         der Sensor dann noch ungültig ist
          Sperre mit Mindestdauer     -> erst nach so vielen Sekunden am Stück, dann mit dem
                                         ursprünglichen Zeitpunkt; kürzere fallen weg
          Freigabe / Immer senden     -> normal (auch wenn die alte Ausnahme-Liste greift)
        Eine 0 (wieder gültig) geht immer durch: ein offener Ausfall wird nie festgehalten.
        """
        if not self.fehler_aktiv:
            if self.opt.get(OPT_FEHLER_ENTITAETEN):
                # 0.1.48: nur verworfen, weil der db-server (noch) keine Fehler-Entitäten kennt
                self._fehler_verpasst = True
            return False
        eid = st.entity_id
        e = self.profil(eid, WAS_FEHLER)
        if e.erlaubt is None and self._ausgenommen(eid):
            # Ausgenommen (0.1.27): nichts mehr schreiben. Ein beim Ausnehmen noch offener
            # Ausfall wird einmal mit 0 geschlossen, danach ist die Entität vergessen
            # (wird die Ausnahme entfernt, beginnt die Zählung frisch).
            vorher = self.fehler.code(eid)
            self.fehler.vergessen(eid)
            self._fehler_wartet.pop(eid, None)
            if vorher in (None, FEHLER_OK):
                return False
            return self._fehler_zeile(eid, FEHLER_OK, zeit or st.last_updated)
        if code == FEHLER_OK:
            wartend = self._fehler_wartet.pop(eid, None)
            if wartend is not None and not pause and (zeit or st.last_updated) >= wartend[2]:
                # 0.1.53: Mindestdauer erreicht, nur der Takt (Standard: alle 5 s) hatte den Ausfall noch
                # nicht geschrieben. Vorher fiel er hier als „zu kurz“ weg. Jetzt wie im Takt: mit dem
                # ursprünglichen Beginn schreiben, die 0 schließt ihn gleich danach (wie beim Import).
                c = self.fehler.uebergang(eid, wartend[0])
                if c is not None and self._fehler_zeile(eid, c, wartend[1]):
                    self.stats["fehler_verzoegert"] += 1
                    self._zaehlen(wartend[3], "fehler_lang")
            elif wartend is not None:
                # kürzer als die Mindestdauer: fällt weg, es war nie etwas geschrieben
                # (pause: endet er, während die Entität nicht geschrieben wird, fällt er immer weg)
                self.stats["fehler_kurz_verworfen"] += 1
                self._zaehlen(wartend[3], "fehler_kurz")
            self._fehler_unterdrueckt.pop(eid, None)
        elif e.erlaubt is False:
            if self.fehler.code(eid) in (None, FEHLER_OK) and eid not in self._fehler_unterdrueckt:
                self.stats["fehler_im_fenster"] += 1
                self._zaehlen(e.profil, "fehler_gesperrt")
                self._fehler_unterdrueckt[eid] = e.profil
            return False
        elif e.mindestdauer > 0 and self.fehler.code(eid) in (None, FEHLER_OK):
            w = self._fehler_wartet.get(eid)
            if w is None:
                faellig = dt_util.utcnow() + timedelta(seconds=e.mindestdauer)
                self._fehler_wartet[eid] = [code, zeit or st.last_updated, faellig, e.profil]
            else:
                w[0] = code   # unknown -> unavailable: Beginn bleibt, Code ist der letzte
            return False
        c = self.fehler.uebergang(eid, code)
        if c is None:
            return False
        return self._fehler_zeile(eid, c, zeit or st.last_updated)

    def _fehler_zeile(self, eid: str, c: int, zeit: datetime) -> bool:
        self.puffer.append(Zeile(
            zeit=zeit,
            entity_id=fehler_entitaet(eid),
            wert_num=float(c),
            wert_text=None,
            attr_hash=None,
            attr_json=None,
            art=ART_LETZTER,
            einheit=None,
            zaehler=True,   # bei vollem Puffer zuletzt verwerfen (wenige, wichtige Zeilen)
        ))
        self.stats["fehler_geschrieben"] += 1
        self._puffer_begrenzen()
        return True

    @callback
    def _fehler_faellig(self, alle: bool = False) -> None:
        """Fehler, deren Mindestdauer abgelaufen ist, mit dem ursprünglichen Zeitpunkt schreiben."""
        if not self._fehler_wartet:
            return
        jetzt = dt_util.utcnow()
        for eid, (code, beginn, faellig, pid) in list(self._fehler_wartet.items()):
            if not alle and jetzt < faellig:
                continue
            del self._fehler_wartet[eid]
            c = self.fehler.uebergang(eid, code)
            if c is not None and self._fehler_zeile(eid, c, beginn):
                self.stats["fehler_verzoegert"] += 1
                self._zaehlen(pid, "fehler_lang")

    def _ausgenommen(self, entity_id: str) -> bool:
        a = self._ausgenommen_cache.get(entity_id)
        if a is None:
            a = ausgeblendet(entity_id, self.opt.get(OPT_FEHLER_AUSNAHMEN))
            if len(self._ausgenommen_cache) > 10_000:
                self._ausgenommen_cache.clear()
            self._ausgenommen_cache[entity_id] = a
        return a

    def _ausfaelle_ohne_aufzeichnung_schliessen(self) -> None:
        """0.1.47: Wird eine Entität nach einer Regeländerung nicht mehr gespeichert (Ausschluss,
        „Nie senden“, dauerhaftes Sperr-Profil, Beta-Modus), endet ihr offener Ausfall jetzt.

        Wie 0.1.27 bei den Ausnahmen: einmal mit 0 schließen, danach ist die Entität vergessen.
        Vorher blieb der Ausfall offen, solange der Sensor ungültig war – bei einem toten Sensor
        (der übliche Grund für den Ausschluss) für immer, auch über Neustarts. Nur gerade durch
        ein Zeitfenster gesperrte Entitäten bleiben: Dort läuft die Aufzeichnung weiter.
        """
        if not self.fehler_aktiv:
            return
        jetzt = dt_util.utcnow()
        # auch Ausfälle in der Mindestdauer bzw. im Sperrfenster: Sie würden sonst später noch
        # geschrieben (Takt, Fensterende), ohne dass sie je jemand schließt
        for eid in {*self.fehler.offene(), *self._fehler_wartet, *self._fehler_unterdrueckt}:
            if self.wird_geschrieben(eid, zeitfenster_pruefen=False):
                continue
            e = self.profil(eid, WAS_ENTITAET)
            if e.erlaubt is False and e.profil is not None and any(
                    p.id == e.profil and p.zeitabhaengig for p in self.profile):
                continue
            offen = self.fehler.offen(eid)
            self.fehler.vergessen(eid)
            self._fehler_wartet.pop(eid, None)
            self._fehler_unterdrueckt.pop(eid, None)
            if offen:
                self._fehler_zeile(eid, FEHLER_OK, jetzt)

    async def _ausnahmen_abgleichen(self) -> None:
        """Ausnahmen der Ausfall-Liste: HA ist führend, die DB-Tabelle wird gespiegelt.

        Noch nie in HA gesetzt (None): einmalig aus der DB übernehmen (z. B. die Vorgaben aus
        SQL 842), danach gilt nur noch HA. Fehlt die DB-Funktion (SQL 843), alle 10 Minuten
        neu versuchen, gemeldet wird das nur einmal.
        """
        liste = self.opt.get(OPT_FEHLER_AUSNAHMEN)
        if self.passiv and liste is not None and not self._ausnahmen_gewollt:
            self._ausnahmen_offen = False
            self.stats["fehler_ausnahmen_db"] = "nicht gesetzt (dieser Eintrag zeichnet nicht auf)"
            return
        if getattr(self.db, "mit_ausnahmen", None) is False:
            # 0.1.30: Die Schema-Prüfung weiß, dass SQL 843 fehlt – nicht alle 10 min
            # gegen eine fehlende Funktion laufen; nach dem Einspielen erkennt das der
            # nächste Prüftakt, dann wird abgeglichen.
            self.stats["fehler_ausnahmen_db"] = "SQL 843 fehlt"
            if not self._ausnahmen_gemeldet:
                self._fehler("Fehler-Ausnahmen nicht in die DB übernommen: SQL 843 ist nicht eingespielt")
                self._ausnahmen_gemeldet = True
            self._ausnahmen_naechster = dt_util.utcnow() + timedelta(seconds=FEHLER_AUSNAHMEN_WIEDERHOLEN_S)
            return
        try:
            if liste is None:
                aus_db = await self.db.fehler_ausnahmen_lesen()
                self._ausnahmen_offen = False
                self._ausnahmen_aus_db = aus_db
                self.stats["fehler_ausnahmen_db"] = f"aus DB übernommen ({len(aus_db)})"
                eintrag = self.hass.config_entries.async_get_entry(self.entry_id)
                if eintrag is not None:
                    self.hass.config_entries.async_update_entry(
                        eintrag, options={**DEFAULT_OPTIONS, **eintrag.options, OPT_FEHLER_AUSNAHMEN: aus_db})
                return
            gueltig = [m for m in liste if ausnahme_gueltig(m)]
            falsch = [m for m in liste if not ausnahme_gueltig(m)]
            if falsch:
                self._fehler(f"Fehler-Ausnahmen ungültig und nicht übernommen: {', '.join(falsch)} "
                             "(Form domain.objekt, Platzhalter nur *)")
            await self.db.fehler_ausnahmen_setzen(gueltig)
        except Exception as err:  # noqa: BLE001 – Betrieb geht vor, später erneut
            self._ausnahmen_naechster = dt_util.utcnow() + timedelta(seconds=FEHLER_AUSNAHMEN_WIEDERHOLEN_S)
            self.stats["fehler_ausnahmen_db"] = f"Fehler: {err}"
            self._fehler(f"Fehler-Ausnahmen nicht in die DB übernommen (SQL 843 eingespielt?): {err}",
                         laut=not self._ausnahmen_gemeldet)
            self._ausnahmen_gemeldet = True
            return
        self._ausnahmen_offen = self._ausnahmen_gewollt = False
        self._ausnahmen_gemeldet = False
        self.stats["fehler_ausnahmen_db"] = f"ok ({len(gueltig)})"
