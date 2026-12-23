"""Schreiber, Profile (0.1.29): Sperren und Freigaben, auch nach Uhrzeit oder Sonnenstand.

Was ein Zeitfenster gesperrt hat, holt _profil_minute zum Fensterende nach.
"""

from __future__ import annotations

from datetime import date, datetime

from homeassistant.core import callback
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import BOOL_DOMAINS, OPT_PROFILE
from .logik import (
    KEIN_PROFIL,
    WAS_ENTITAET,
    WAS_FEHLER,
    Entscheid,
    Profil,
    fehler_code,
    fenster_aktiv,
    profil_entscheiden,
    profil_hinweise,
    profil_kurztext,
    wert_aufteilen,
    ziel_pruefen,
    ziel_trifft,
)


class ProfilTeil:
    """Teil des Schreibers (siehe schreiber.py). Kein eigener Zustand: Alle Felder legt Schreiber.__init__ an."""

    def profil(self, entity_id: str, was: str, zeit: datetime | None = None) -> Entscheid:
        """Profil-Entscheidung für eine Entität und einen Bereich (Werte/Attribute/Fehler).

        Die Treffer (welche Listen/Profile passen) sind zwischengespeichert, ob ein
        Zeitfenster gerade offen ist, wird bei jedem Aufruf frisch ausgewertet.
        zeit (0.1.45, Import): Zeitfenster zu diesem Zeitpunkt statt jetzt prüfen.
        """
        if not (self.profile or self._immer or self._nie):
            return KEIN_PROFIL
        tr = self._profil_treffer.get(entity_id)
        if tr is None:
            tr = (
                [z for z in self._immer if ziel_trifft(z, entity_id)],
                [z for z in self._nie if ziel_trifft(z, entity_id)],
                [p for p in self.profile if p.trifft(entity_id)],
            )
            if len(self._profil_treffer) > 20_000:
                self._profil_treffer.clear()
            self._profil_treffer[entity_id] = tr
        immer, nie, prof = tr
        if not (immer or nie or prof):
            return KEIN_PROFIL
        jetzt: list = [dt_util.as_local(zeit)] if zeit is not None else []

        def aktiv(p: Profil) -> bool:
            if not p.zeitabhaengig:
                return True
            if not jetzt:
                jetzt.append(dt_util.now())
            return self.profil_aktiv(p, jetzt[0])

        return profil_entscheiden(entity_id, was, immer, nie, prof, aktiv)

    def profil_aktiv(self, p: Profil, jetzt: datetime | None = None) -> bool:
        if not p.zeitabhaengig:
            return True
        return fenster_aktiv(p.wann, jetzt or dt_util.now(), self._sonnenzeit)

    def _aktive_profile(self) -> frozenset[str]:
        jetzt = dt_util.now()
        return frozenset(p.id for p in self.profile if self.profil_aktiv(p, jetzt))

    def _sonnenzeit(self, ereignis: str, tag: date) -> datetime | None:
        k = (ereignis, tag)
        if k not in self._sonne:
            if len(self._sonne) > 60:
                self._sonne.clear()
            t = get_astral_event_date(self.hass, ereignis, tag)
            self._sonne[k] = dt_util.as_local(t) if t is not None else None
        return self._sonne[k]

    def _zaehlen(self, pid: str | None, was: str) -> None:
        if pid:
            z = self.profil_zaehler.setdefault(pid, {})
            z[was] = z.get(was, 0) + 1

    def _werte_im_fenster(self, eid: str) -> None:
        """Werte gerade durch ein zeitabhängiges Profil gesperrt: zum Fensterende nachholen."""
        if not self.profile:
            return
        e = self.profil(eid, WAS_ENTITAET)
        if e.erlaubt is False and e.profil is not None:
            p = next((x for x in self.profile if x.id == e.profil), None)
            if p is not None and p.zeitabhaengig:
                if eid not in self._werte_gesperrt:
                    self.stats["werte_im_fenster"] += 1
                self._werte_gesperrt[eid] = e.profil
                self._zaehlen(e.profil, "werte_gesperrt")

    @callback
    def _profil_minute(self, _now: datetime) -> None:
        """Jede Minute: Fensterwechsel erkennen, Gesperrtes zum Fensterende nachholen."""
        aktiv = self._aktive_profile()
        gewechselt = aktiv != self._profil_aktiv
        self._profil_aktiv = aktiv
        jetzt = dt_util.utcnow()
        for eid in list(self._fehler_unterdrueckt):
            if self.profil(eid, WAS_FEHLER).erlaubt is False:
                continue
            del self._fehler_unterdrueckt[eid]
            st = self.hass.states.get(eid)
            if st is not None and st.state in self.ungueltig and self.wird_geschrieben(eid, zeitfenster_pruefen=False):
                # noch ungültig: Ausfall ab Fensterende (Mindestdauer gilt dann auch hier)
                self._fehler_melden(st, fehler_code(st.state), zeit=jetzt)
        for eid in list(self._werte_gesperrt):
            if self.profil(eid, WAS_ENTITAET).erlaubt is False:
                continue
            del self._werte_gesperrt[eid]
            st = self.hass.states.get(eid)
            if st is None or not self.wird_geschrieben(eid, zeitfenster_pruefen=False):
                continue
            f = self.fakten(eid)
            if st.state in self.ungueltig:
                self._fehler_melden(st, fehler_code(st.state), zeit=jetzt)
                continue
            # aktuellen Wert mit dem Zeitpunkt des Fensterendes, sonst fehlte er bis zur
            # nächsten Änderung (Zähler ändern sich nachts oft gar nicht)
            self.verfolger.gueltig_merken(eid)
            wert_num, wert_text = wert_aufteilen(f.domain, st.state, BOOL_DOMAINS)
            self._zeile_anhaengen(st, f, wert_num, wert_text, zeit=jetzt)
        if gewechselt:
            self.vorschau_aktualisieren()
        elif _now.minute % 5 == 0:
            # Treffer der Profile und Zahl der gespeicherten Entitäten auch ohne Registry-Ereignis frisch halten
            # (Entitäten ohne Registry-Eintrag tauchen nur als Zustand auf). 0.1.61: vorher nur die Treffer –
            # „Gespeicherte Entitäten“ blieb nach einem HA-Neustart ohne die später gestarteten stehen.
            self.vorschau_aktualisieren()

    def profil_hinweise_berechnen(self) -> None:
        alle = sorted(e for e in self.hass.states.async_entity_ids() if not self.eigene_entitaet(e))
        try:
            self.profil_info = profil_hinweise(self.profile, self._immer, self._nie, alle)
        except Exception as err:  # noqa: BLE001 – nur Anzeige
            self._fehler(f"Profil-Übersicht nicht berechnet: {err}")

    def profile_anzeige(self) -> list[dict]:
        """Profile mit Kurztext, Zustand, Treffern und Zählern fürs Board."""
        aus = []
        roh = {str(d.get("id")): d for d in self.opt.get(OPT_PROFILE) or [] if isinstance(d, dict)}
        gueltig = {p.id for p in self.profile}
        jetzt = dt_util.now()
        for pid, d in sorted(roh.items(), key=lambda kv: (int(kv[1].get("prio", 999)) if str(kv[1].get("prio", "")).isdigit() else 999)):
            p = next((x for x in self.profile if x.id == pid), None)
            info = self.profil_info.get("profile", {}).get(pid, {})
            aus.append({
                **{k: d.get(k) for k in ("id", "name", "prio", "art", "was", "wann", "mindestdauer", "ziele")},
                "gueltig": pid in gueltig,
                "kurz": profil_kurztext(d) if pid in gueltig else "ungültig – wird nicht angewendet",
                "aktiv": self.profil_aktiv(p, jetzt) if p is not None else False,
                "treffer": info.get("treffer", 0),
                "treffer_liste": info.get("treffer_liste", [])[:100],
                "ueberdeckt": info.get("ueberdeckt", {}),
                "ueberdeckt_anzahl": info.get("ueberdeckt_anzahl", 0),
                "feste_liste": info.get("feste_liste", []),
                "doppelt": info.get("doppelt", []),
                "leer": info.get("leer", []),
                "zaehler": dict(self.profil_zaehler.get(pid, {})),
            })
        return aus

    def ziel_pruefen(self, ziel: str, profil_id: str | None, liste: str | None) -> dict:
        alle = [e for e in self.hass.states.async_entity_ids() if not self.eigene_entitaet(e)]
        return ziel_pruefen(ziel, profil_id, self.profile, self._immer, self._nie, sorted(alle), liste)
