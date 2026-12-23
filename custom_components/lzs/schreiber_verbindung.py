"""Schreiber, Verbindung: db-server später erreichbar, Schema-Wächter, Notfall-API, Zustand."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.util import dt as dt_util

from .const import NOTFALL_WIEDERHOLEN_S, OPT_NOTFALL_FREI
from .db import SchemaFehler

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")


class VerbindungsTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    async def _verbinden_nachholen(self) -> bool:
        """Offline gestartet (0.1.33): verbinden, Schema prüfen, Register laden.

        Erst wenn alles klappt, wird geliefert. Passt das Schema nicht, bleibt die
        Lieferung gesperrt wie im Betrieb (Meldung kommt mit dem 10-Minuten-Takt).
        """
        try:
            if not getattr(self.db, "verbunden", False):
                await self.db.verbinden()
            await self.db.schema_pruefen()
        except SchemaFehler as err:
            self.schema_sperren(err)
            self._fehlschlag(f"Schema passt nicht, Lieferung bleibt angehalten: {err}")
            return False
        except Exception as err:  # noqa: BLE001 – weiter puffern
            self._fehlschlag(f"db-server weiterhin nicht erreichbar: {err}", err)
            return False
        try:
            register = await self.db.register_laden()
            art_fest = await self.db.art_fest_laden()
            alias = await self.db.alias_laden()
        except Exception as err:  # noqa: BLE001
            self._fehlschlag(f"Register nicht ladbar: {err}", err)
            return False
        self._register, self._art_fest, self._alias = register, art_fest, alias
        self.offline = False
        # 0.1.41: Verbindung steht – Fehlerfolge zurücksetzen, auch wenn nichts zu liefern ist (vorher blieben
        # Startbestand und Lebenszeichen gesperrt, bis die erste Lieferung kam)
        self._erfolg()
        self.schema_freigeben()
        if not self.passiv:
            await self._art_uebernehmen()
        _LOGGER.warning("db-server wieder erreichbar, Register geladen (%d Entitäten) – "
                        "Gepuffertes wird nachgeliefert", len(self._register))
        return True

    async def schema_nachpruefen(self) -> SchemaFehler | None:
        """Schema im laufenden Betrieb erneut prüfen (Takt alle 10 min).

        Rückgabe: der Fehler, wenn das Schema nicht passt (Lieferung angehalten), sonst
        None. Ist der db-server nicht erreichbar, bleibt der bisherige Stand – das ist
        ein Ausfall, kein Schemafehler (dafür gibt es Wartezeit und Puffer).
        """
        async with self._lock:   # keine Lieferung gleichzeitig mit der Prüfung
            try:
                await self.db.schema_pruefen()
            except SchemaFehler as err:
                self.schema_sperren(err)
                return err
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Schema-Prüfung nicht möglich (db-server nicht erreichbar?): %s", err)
                return None if self.schema_sperre is None else SchemaFehler(
                    self.schema_sperre, self.schema_stand["status"], self.schema_stand["fehlt"])
            self.schema_freigeben()
            self._fehler_nachpruefen()   # 0.1.48: SQL 013 inzwischen eingespielt
            return None

    def schema_sperren(self, err: SchemaFehler) -> None:
        """Lieferung anhalten, weil Schema und Integration nicht zusammenpassen."""
        neu = self.schema_sperre != str(err)
        self.schema_sperre = str(err)
        self.schema_stand = {"status": err.art, "fehlt": err.fehlt, "meldung": str(err),
                             "geprueft": dt_util.utcnow()}
        if neu:
            self.stats["letzter_fehler"] = f"Schema passt nicht, Lieferung angehalten: {err}"
            self.fehler_log.append(f"{dt_util.now().isoformat(timespec='seconds')} "
                                   f"{self.stats['letzter_fehler']}")
            _LOGGER.error("Schema passt nicht zur Integration, es wird nichts mehr geschrieben "
                          "(Werte bleiben im Puffer): %s", err)
        self._melden()

    def schema_freigeben(self) -> None:
        """Schema passt (wieder): Lieferung freigeben."""
        if self.schema_sperre is not None:
            _LOGGER.warning("Schema passt wieder (Version %s), Lieferung läuft weiter", self.db.version)
        self.schema_sperre = None
        self.schema_stand = {"status": "ok", "fehlt": [], "meldung": None, "geprueft": dt_util.utcnow()}
        if self.offline:
            # Schema passt, aber Register noch nicht geladen: weiter "offline"
            self.schema_stand.update(status="offline",
                                     meldung="Register noch nicht geladen – Werte werden gepuffert")
        if getattr(self.db, "mit_ausnahmen", None) is False:
            self.schema_stand["hinweis"] = "SQL 843 fehlt: Ausfall-Ausnahmen werden nicht in die DB übernommen"
        # 0.1.54: SQL 880 neu eingespielt – die Sperre der Notfall-API jetzt setzen
        mit_notfall = getattr(self.db, "mit_notfall", None) is True
        if mit_notfall and not self._notfall_mit_vorher:
            self._notfall_offen = True
            self._notfall_naechster = None
        self._notfall_mit_vorher = mit_notfall
        self._melden()

    async def _notfall_abgleichen(self) -> None:
        """Notfall-API (0.1.54): die Option „freigeben“ in die DB spiegeln (SQL 880), HA ist führend.

        Standard und jeder Zweifel: gesperrt. Fehlt SQL 880, ist die API ohnehin gesperrt – das ist kein
        Fehler (die API ist ein Zusatz); gemeldet wird nur, wenn sie freigegeben werden soll und es nicht
        geht. Beim Beenden von HA bleibt der Wert stehen: Die API ist gerade für die Zeit ohne HA da.
        """
        if self.passiv and not self._notfall_gewollt:
            self._notfall_offen = False
            self.stats["notfall_api"] = "nicht gesetzt (dieser Eintrag zeichnet nicht auf)"
            return
        frei = bool(self.opt.get(OPT_NOTFALL_FREI, False))
        mit = getattr(self.db, "mit_notfall", None)
        if mit is None:
            return  # Schema noch nicht geprüft – beim nächsten Takt
        if mit is False:
            self._notfall_offen = False   # kommt wieder, sobald die Schema-Prüfung SQL 880 findet
            self._notfall_mit_vorher = False
            self.stats["notfall_api"] = "SQL 880 fehlt – gesperrt"
            if frei and not self._notfall_gemeldet:
                self._fehler("Notfall-API freigegeben, aber SQL 880 ist nicht eingespielt – sie bleibt gesperrt")
                self._notfall_gemeldet = True
            return
        self._notfall_mit_vorher = True   # SQL 880 ist da – ein Fehler beim Setzen ist etwas anderes
        try:
            await self.db.notfall_setzen(frei)
        except Exception as err:  # noqa: BLE001 – Betrieb geht vor, später erneut
            self._notfall_naechster = dt_util.utcnow() + timedelta(seconds=NOTFALL_WIEDERHOLEN_S)
            self.stats["notfall_api"] = f"Fehler: {err}"
            self._fehler(f"Sperre der Notfall-API nicht gesetzt: {err}", laut=not self._notfall_gemeldet)
            self._notfall_gemeldet = True
            return
        self._notfall_offen = self._notfall_gewollt = False
        self._notfall_gemeldet = False
        self._notfall_mit_vorher = True
        self.stats["notfall_api"] = "freigegeben" if frei else "gesperrt"

    async def zustand_abfragen(self) -> None:
        try:
            self.stats["db_zustand"] = await self.db.zustand()
        except Exception as err:  # noqa: BLE001
            # Keine veralteten Werte stehen lassen: Sensoren zeigen dann "unbekannt"
            self.stats["db_zustand"] = {"fehler": str(err)}
            self._fehler(f"Zustand nicht abrufbar: {err}")
        # TLS-Ampel (0.1.38): darf den Betrieb nie stören – alles im Schutzblock
        try:
            if getattr(self.db, "verbunden", False) and not self.offline:
                self.tls_stand = await self.db.tls_abfragen()
            else:
                self.tls_stand = {}
        except Exception as err:  # noqa: BLE001
            self.tls_stand = {"fehler": str(err), "modus": getattr(self.db, "ssl_modus", None)}
        self._melden()
