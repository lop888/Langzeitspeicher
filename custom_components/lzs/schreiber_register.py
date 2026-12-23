"""Schreiber, Register: Nummern der Entitäten und Attributsätze auf dem db-server.

Hier werden Zeilen zu DB-Datensätzen. Dazu gehören die Art (Mittel/Endwert), der Wechsel der Datenbank (Nummern
bedeuten dann etwas anderes) und Entitäten, die der db-server nicht registriert (0.1.57: zurückgestellt).
"""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.util import dt as dt_util

from .const import (
    ART_LETZTER,
    ART_MITTEL,
    ART_WIEDERHOLEN_S,
    LIEFERUNG_MAX_ALTER_TAGE,
    OPT_ART_LETZTER,
    OPT_ART_MITTEL,
    ZURUECK_MAX_ZEILEN,
    ZURUECK_VERSUCH_S,
)
from .db import Lieferung, ist_eingabefehler
from .logik import ist_fehler_entitaet, puffer_kuerzen
from .schreiber_zeile import Zeile

# derselbe Name wie bisher: Meldungen und Log-Einstellungen zu „schreiber“ gelten für alle Teile
_LOGGER = logging.getLogger(f"{__package__}.schreiber")


class RegisterTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    async def _datensaetze(self, zeilen: list[Zeile]) -> list[tuple]:
        """Zeilen in DB-Datensätze umsetzen (Entitäten/Attributsätze bei Bedarf registrieren)."""
        neue_ent: dict[str, tuple[str, str | None, str]] = {}
        neue_attr: dict[bytes, tuple[bytes, str]] = {}
        for z in zeilen:
            if z.entity_id not in self._register and z.entity_id not in neue_ent:
                neue_ent[z.entity_id] = (z.entity_id, z.einheit, z.art)
            if z.attr_hash is not None and z.attr_hash not in self._attr_ids:
                neue_attr[z.attr_hash] = (z.attr_hash, z.attr_json)
        await self._registrieren(neue_ent)
        if neue_attr:
            self._attr_ids.update(await self.db.attribute_registrieren(list(neue_attr.values())))
        # 0.1.41: Bedeutung der Nummern für _ziel_pruefen (gilt für die nächste gebildete Lieferung)
        namen: dict = {}
        attr: dict = {}
        for z in zeilen:
            nr, art, einheit = self._register[z.entity_id][:3]
            namen.setdefault(nr, [z.entity_id, einheit, art])
            if z.attr_hash is not None:
                attr.setdefault(self._attr_ids[z.attr_hash], [z.attr_hash.hex(), z.attr_json])
        self._meta = (namen or None, attr or None)
        return [
            (z.zeit, self._register[z.entity_id][0], z.wert_num, z.wert_text,
             self._attr_ids[z.attr_hash] if z.attr_hash is not None else None)
            for z in zeilen
        ]

    async def _registrieren(self, neue_ent: dict[str, tuple[str, str | None, str]]) -> None:
        if not neue_ent:
            return
        self._register.update(await self.db.entitaeten_registrieren(list(neue_ent.values())))
        if self.logbuch is not None:
            sensoren = [e for e in neue_ent if not ist_fehler_entitaet(e)]
            if sensoren:
                self.logbuch.neu(sensoren)
        await self._art_uebernehmen(nur=set(neue_ent))

    async def nummern(self, eintraege: dict[str, tuple[str | None, str]]) -> dict[str, int]:
        """Nummern der Entitäten (entity_id -> (Einheit, Art)); fehlende werden registriert."""
        await self._registrieren({e: (e, v[0], v[1]) for e, v in eintraege.items() if e not in self._register})
        return {e: self._register[e][0] for e in eintraege}

    async def _art_uebernehmen(self, nur: set[str] | None = None) -> None:
        """In der UI festgelegte Arten an die DB geben und lokal übernehmen.

        0.1.61: Klappt das nicht (z. B. db-server gerade weg), holt es ein späterer Takt nach. Vorher blieb eine in
        dieser Zeit geänderte Art bis zum nächsten HA-Neustart liegen.
        """
        if nur is None:
            self._art_offen = False
        for art, key in ((ART_LETZTER, OPT_ART_LETZTER), (ART_MITTEL, OPT_ART_MITTEL)):
            liste = [e for e in (self.opt.get(key) or []) if nur is None or e in nur]
            if not liste:
                continue
            try:
                await self.db.art_setzen(list(dict.fromkeys(self._alias.get(e, e) for e in liste)), art)
            except Exception as err:  # noqa: BLE001 – Diagnose, kein Abbruch
                self._fehler(f"Art setzen fehlgeschlagen, wird wiederholt: {err}")
                self._art_offen = True
                self._art_naechster = dt_util.utcnow() + timedelta(seconds=ART_WIEDERHOLEN_S)
                continue
            for eid in liste:
                self._art_fest.add(eid)
                self._art_hoch.discard(eid)
                if eid in self._register:
                    nr, alt, einheit = self._register[eid]
                    self._register[eid] = (nr, art, einheit)
                    # Nur echte Wechsel ins Logbuch (beim Start steht die Art schon so in der DB)
                    if alt != art and self.logbuch is not None and not ist_fehler_entitaet(eid):
                        self.logbuch.art(eid, alt, art)

    async def _art_hoch_senden(self) -> None:
        """Gesammelte Hochstufungen in einem Aufruf an die DB (wirkt auch rückwirkend
        auf die Abfragen, denn die Stufen führen Mittel und Endwert nebeneinander)."""
        if not self._art_hoch:
            return
        liste = sorted(self._art_hoch)
        try:
            await self.db.art_setzen(sorted({self._alias.get(e, e) for e in liste}), ART_LETZTER)
        except Exception as err:  # noqa: BLE001 – nächster Takt versucht es wieder
            self._fehler(f"Art hochstufen fehlgeschlagen: {err}")
            return
        self._art_hoch.difference_update(liste)
        for eid in liste:
            self._art_fest.add(eid)  # setze_art legt die Art fest
            if eid in self._register:
                nr, _alt, einheit = self._register[eid]
                self._register[eid] = (nr, ART_LETZTER, einheit)
            if self.logbuch is not None:
                self.logbuch.art(eid, ART_MITTEL, ART_LETZTER)
        _LOGGER.info("Art auf 'letzter' (Endwert) umgestellt: %d Entitäten, z. B. %s",
                     len(liste), ", ".join(liste[:5]))

    @property
    def _ziel(self) -> str | None:
        return getattr(self.db, "ziel", None)

    def _zielwechsel_sperren(self, ziel_vorher: str | None) -> None:
        """0.1.43: DB seit der letzten Sicherung gewechselt? Lieferungen ohne Namen (vor 0.1.42 gesichert)
        lassen sich dann nicht prüfen – sie kommen gesperrt in die Quarantäne statt blind gesendet zu werden.
        Vorher landete so ein alter Wert unter der Entität, die im neuen Ziel dieselbe Nummer hat."""
        ziel = self._ziel
        if not ziel_vorher or not ziel or ziel_vorher == ziel:
            return
        gesperrt = 0
        for lief in [l for l in self.nachliefern if not l.namen]:
            self.nachliefern.remove(lief)
            if not any(q.id == lief.id for q in self.quarantaene):
                self.quarantaene.append(lief)
            lief.ziel_alt = ziel_vorher
            gesperrt += lief.zeilen
        for q in self.quarantaene:
            if not q.namen and not q.ziel_alt:
                q.ziel_alt = ziel_vorher
        for q in self.quarantaene:
            if q.ziel_alt and "DB gewechselt" not in (q.letzter_fehler or ""):
                q.letzter_fehler = (f"DB gewechselt ({q.ziel_alt} → {ziel}), Lieferung ohne Entitätsnamen gesichert: "
                                    "Nummern nicht prüfbar, wird nicht gesendet")
        if gesperrt:
            self._sicherung_offen = True
            self._fehler(f"DB gewechselt ({ziel_vorher} → {ziel}): {gesperrt} Zeilen aus älteren Lieferungen ohne "
                         "Entitätsnamen gesperrt (Quarantäne) – sie würden sonst unter fremden Entitäten landen")

    async def _ziel_pruefen(self, lief: Lieferung) -> None:
        """0.1.41: Bedeuten die Nummern der Lieferung im aktuellen Ziel noch dasselbe?

        Nach einem Wechsel der DB (Reconfigure, Restore) kann dieselbe Nummer eine andere Entität sein –
        vorher landete ein offener Gaswert unter Wasser. Jetzt werden die Nummern über die mitgesicherten
        Namen (und Attribut-Hashes) im aktuellen Register nachgeschlagen, fehlende dort angelegt, und nur
        bei Abweichung umgeschrieben. Lieferungen ohne diese Angaben (vor 0.1.41 gesichert) bleiben wie sie sind.
        """
        if not lief.namen:
            if lief.ziel_alt and lief.ziel_alt != self._ziel:
                raise ValueError(f"DB gewechselt ({lief.ziel_alt} → {self._ziel}), Lieferung ohne Entitätsnamen: "
                                 "Nummern nicht prüfbar, wird nicht gesendet")
            return
        fehlt = [m for m in lief.namen.values() if m[0] not in self._register]
        if fehlt:
            self._register.update(await self.db.entitaeten_registrieren([(n, e, a) for n, e, a in fehlt]))
        ekarte = {int(nr): self._register[m[0]][0] for nr, m in lief.namen.items()}
        akarte: dict = {}
        if lief.attr:
            neu = [(bytes.fromhex(h), j) for h, j in lief.attr.values() if bytes.fromhex(h) not in self._attr_ids]
            if neu:
                self._attr_ids.update(await self.db.attribute_registrieren(neu))
            akarte = {int(a): self._attr_ids[bytes.fromhex(h)] for a, (h, _j) in lief.attr.items()}
        if all(k == v for k, v in ekarte.items()) and all(k == v for k, v in akarte.items()):
            return
        lief.datensaetze = [(d[0], ekarte.get(d[1], d[1]), d[2], d[3],
                             akarte.get(d[4], d[4]) if d[4] is not None else None) for d in lief.datensaetze]
        lief.namen = {ekarte[int(nr)]: m for nr, m in lief.namen.items()}
        if lief.attr:
            lief.attr = {akarte[int(a)]: v for a, v in lief.attr.items()}
        self.stats["zielwechsel_umgeschrieben"] = self.stats.get("zielwechsel_umgeschrieben", 0) + lief.zeilen
        _LOGGER.warning("Lieferung %s: Nummern bedeuten im aktuellen Ziel etwas anderes (DB gewechselt?) – "
                        "über die Entitätsnamen neu zugeordnet (%d Datensätze)", lief.id, lief.zeilen)

    async def _aussondern(self, zeilen: list[Zeile]) -> tuple[list[Zeile], list[Zeile]]:
        """Nach einem Datenfehler beim Registrieren: jede neue Entität und jeden neuen Attributsatz einzeln
        versuchen. Rückgabe (Zeilen, die weiterlaufen; Zeilen nicht registrierbarer Entitäten).

        Ein Attributsatz, den der db-server nicht annimmt, wird weggelassen – der Messwert selbst wird
        geliefert. Fällt dabei die Verbindung aus, geht der Fehler an den Aufrufer (alles bleibt, wie es war).
        Ließ sich einzeln alles registrieren, kommt alles zurück und der Aufrufer versucht es noch einmal.
        """
        neue_ent: dict[str, tuple[str, str | None, str]] = {}
        for z in zeilen:
            if z.entity_id not in self._register and z.entity_id not in neue_ent:
                neue_ent[z.entity_id] = (z.entity_id, z.einheit, z.art)
        schlecht: dict[str, str] = {}
        for eid, eintrag in neue_ent.items():
            try:
                await self._registrieren({eid: eintrag})
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                schlecht[eid] = " ".join(str(err).split())[:200]
        neue_attr: dict[bytes, tuple[bytes, str]] = {}
        for z in zeilen:
            if z.attr_hash is not None and z.attr_hash not in self._attr_ids and z.entity_id not in schlecht:
                neue_attr[z.attr_hash] = (z.attr_hash, z.attr_json)
        attr_schlecht: dict[bytes, str] = {}
        for h, eintrag in neue_attr.items():
            try:
                self._attr_ids.update(await self.db.attribute_registrieren([eintrag]))
            except Exception as err:  # noqa: BLE001
                if not ist_eingabefehler(err):
                    raise
                attr_schlecht[h] = " ".join(str(err).split())[:200]
        if attr_schlecht:
            betroffen = set()
            for z in zeilen:
                if z.attr_hash in attr_schlecht:
                    z.attr_hash = z.attr_json = None
                    betroffen.add(z.entity_id)
            self._fehler(f"Attribute von {', '.join(sorted(betroffen)[:5])} nimmt der db-server nicht an "
                         f"({next(iter(attr_schlecht.values()))}) – die Werte werden ohne Attribute geliefert")
        if not schlecht:
            return zeilen, []
        for eid, grund in schlecht.items():
            if self._zurueck_gemeldet.get(eid) != grund:
                self._zurueck_gemeldet[eid] = grund
                self._fehler(f"{eid} lässt sich am db-server nicht registrieren ({grund}) – die Werte dieser Entität "
                             f"werden zurückgestellt, alle anderen laufen weiter. Neuer Versuch alle "
                             f"{ZURUECK_VERSUCH_S // 60} min")
        self._zurueck_grund.update(schlecht)
        if self._zurueck_versuch is None:
            self._zurueck_versuch = dt_util.utcnow() + timedelta(seconds=ZURUECK_VERSUCH_S)
        self.stats["nicht_registrierbar"] = sorted(self._zurueck_grund)
        return ([z for z in zeilen if z.entity_id not in schlecht], [z for z in zeilen if z.entity_id in schlecht])

    def _zurueckstellen(self, zeilen: list[Zeile]) -> None:
        """Zeilen beiseitelegen, deren Entität der db-server nicht registriert. Sie bleiben im Speicher
        (und in jeder Sicherung beim Beenden), bis das Registrieren gelingt oder sie zu alt sind."""
        if not zeilen:
            return
        self._zurueck.extend(zeilen)
        self._zurueck, weg = puffer_kuerzen(self._zurueck, ZURUECK_MAX_ZEILEN, lambda z: z.wichtig)
        if weg:
            self.stats["verworfen_zurueck"] += len(weg)
            self._fehler(f"Mehr als {ZURUECK_MAX_ZEILEN} zurückgestellte Zeilen: {len(weg)} älteste verworfen "
                         f"(Momentanwerte zuerst; seit Start {self.stats['verworfen_zurueck']})")
        self.stats["zurueckgestellt"] = len(self._zurueck)

    def _bekannte_zurueckstellen(self, zeilen: list[Zeile]) -> list[Zeile]:
        """Zeilen schon bekannter, nicht registrierbarer Entitäten gleich beiseitelegen – ohne bei jedem
        Takt erneut am db-server zu scheitern."""
        if not self._zurueck_grund:
            return zeilen
        gut = [z for z in zeilen if z.entity_id not in self._zurueck_grund]
        if len(gut) != len(zeilen):
            self._zurueckstellen([z for z in zeilen if z.entity_id in self._zurueck_grund])
        return gut

    def _zurueck_einreihen(self) -> None:
        """Alle ZURUECK_VERSUCH_S: zurückgestellte Zeilen wieder in den Puffer, das Registrieren wird neu
        versucht. Was inzwischen älter ist als die Liefergrenze, wird verworfen und gemeldet."""
        if (not self._zurueck_grund or self._beendet or self._zurueck_versuch is None
                or dt_util.utcnow() < self._zurueck_versuch):
            return
        grenze = self._alter_grenze()
        alt = [z for z in self._zurueck if z.zeit < grenze]
        if alt:
            self.stats["verworfen_zurueck"] += len(alt)
            self._fehler(f"{len(alt)} zurückgestellte Zeilen sind älter als {LIEFERUNG_MAX_ALTER_TAGE} Tage und wurden "
                         f"verworfen ({', '.join(sorted({z.entity_id for z in alt})[:5])})")
        self.puffer.extend(z for z in self._zurueck if z.zeit >= grenze)
        self._zurueck = []
        self._zurueck_probe = set(self._zurueck_grund)
        self._zurueck_grund = {}
        self._zurueck_versuch = None
        self.stats["zurueckgestellt"] = 0

    def _zurueck_erholt(self) -> None:
        """Nach gelungenem Registrieren: Was eben noch zurückgestellt war und jetzt im Register steht, melden."""
        if not self._zurueck_probe and len(self.stats["nicht_registrierbar"]) == len(self._zurueck_grund):
            return
        wieder = sorted(e for e in self._zurueck_probe if e in self._register)
        if wieder:
            for e in wieder:
                self._zurueck_gemeldet.pop(e, None)
            _LOGGER.warning("Wieder registrierbar: %s – zurückgestellte Werte werden geliefert", ", ".join(wieder[:10]))
        self._zurueck_probe = set()
        self.stats["nicht_registrierbar"] = sorted(self._zurueck_grund)
