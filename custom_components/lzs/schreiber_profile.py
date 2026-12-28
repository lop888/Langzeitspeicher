"""Schreiber, Profile (0.1.29): Sperren und Freigaben, auch nach Uhrzeit oder Sonnenstand.

Was ein Zeitfenster gesperrt hat, holt _profil_minute zum Fensterende nach.
"""

from __future__ import annotations

from datetime import date, datetime
import logging

from homeassistant.core import callback
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import BOOL_DOMAINS, OPT_PROFILE
from .logik import (
    ART_FREIGABE,
    BEZUG_AUFGANG,
    BEZUG_UNTERGANG,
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
    profil_pruefen,
    profil_rang,
    profil_ziele,
    wert_aufteilen,
    ziel_pruefen,
    ziel_trifft,
)


_LOGGER = logging.getLogger(f"{__package__}.schreiber")


def _wann_vorschlag(wann) -> dict:
    """0.1.66: Zeitangabe eines ungültigen Profils so, dass sie sich auf der Karte bearbeiten lässt."""
    if not isinstance(wann, dict) or wann.get("typ") != "fenster":
        return {"typ": "immer"}
    return {"typ": "fenster", **{k: wann[k] if isinstance(wann.get(k), dict) else {"bezug": bezug, "versatz": 0}
                                 for k, bezug in (("beginn", BEZUG_UNTERGANG), ("ende", BEZUG_AUFGANG))}}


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
        immer, nie, prof = self._treffer(entity_id)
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

    def _treffer(self, entity_id: str) -> tuple[list[str], list[str], list[Profil]]:
        """Welche Listen und Profile (nach Prio) eine Entität treffen, zwischengespeichert."""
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
        return tr

    def _nie_erlaubt(self, entity_id: str, was: str) -> bool:
        """0.1.64: Lassen die Einstellungen diesen Bereich zu keiner Uhrzeit zu (WAS_ENTITAET oder WAS_FEHLER)?

        Entscheidend sind die Regeln ohne Zeitfenster. Sperren sie, zählt noch, ob ein Profil mit kleinerer Prio den
        Bereich in seinem Zeitfenster doch zulässt.
        """
        immer, nie, prof = self._treffer(entity_id)
        if nie or was == WAS_ENTITAET and not self._beta_laesst_zu(entity_id):
            return True
        fest = profil_entscheiden(entity_id, was, immer, nie, prof, lambda p: not p.zeitabhaengig)
        if fest.erlaubt or (fest.erlaubt is None and (
                not self._ausgenommen(entity_id) if was == WAS_FEHLER else self._nach_regeln_ohne_zeit(entity_id))):
            return False
        for p in prof:
            if not p.zeitabhaengig:
                if p.id == fest.profil:
                    break
            elif p.was == was and (p.art == ART_FREIGABE or was == WAS_FEHLER and p.mindestdauer > 0):
                return False
        return True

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
        """Werte gerade nicht aufgezeichnet, zu einer anderen Uhrzeit aber doch: dann nachholen.

        0.1.64: auch, wenn eine sonst ausgeschlossene oder gesperrte Entität ein Freigabe-Profil mit Zeitfenster hat. Vorher
        fehlten zu dessen Beginn der aktuelle Wert (bis zu seiner nächsten Änderung) und ein laufender Ausfall.
        """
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
                return
        if (eid not in self._werte_gesperrt and any(p.zeitabhaengig and p.was == WAS_ENTITAET for p in self._treffer(eid)[2])
                and not self.wird_geschrieben(eid, zeitfenster_pruefen=False) and not self._nie_erlaubt(eid, WAS_ENTITAET)):
            self._werte_gesperrt[eid] = None

    @callback
    def _profil_minute(self, _now: datetime) -> None:
        """Jede Minute: Fensterwechsel erkennen, Gesperrtes zum Fensterende nachholen."""
        if self.hass.is_stopping:
            return
        self._verschwundene_schliessen()
        aktiv = self._aktive_profile()
        gewechselt = aktiv != self._profil_aktiv
        self._profil_aktiv = aktiv
        jetzt = dt_util.utcnow()
        # 0.1.64: In der Startsperre zählt nichts als Ausfall, auch nicht, wenn gerade ein Fenster endet. Danach prüft
        # _startsperre_ende ohnehin alle, der nächste Takt räumt hier auf.
        start = self._in_startsperre()
        for eid in [] if start or not self.fehler_aktiv else list(self._fehler_unterdrueckt):
            if not self._ausfall_erlaubt(eid) or self._in_karenz(eid):
                continue
            del self._fehler_unterdrueckt[eid]
            self._karenz.pop(eid, None)
            st = self.hass.states.get(eid)
            if st is not None and st.state in self.ungueltig:
                # noch ungültig: Ausfall ab Fensterende (Mindestdauer gilt dann auch hier)
                self._fehler_melden(st, fehler_code(st.state), zeit=jetzt)
        for eid in list(self._werte_gesperrt):
            st = self.hass.states.get(eid)
            if start and st is not None and st.state in self.ungueltig:
                continue
            erlaubt = self.wird_geschrieben(eid, zeitfenster_pruefen=False)
            if not erlaubt and not self._nie_erlaubt(eid, WAS_ENTITAET):
                continue
            del self._werte_gesperrt[eid]
            if st is None or not erlaubt:
                continue
            if st.state in self.ungueltig:
                self._ausfall_erfassen(st, jetzt)
                continue
            f = self.fakten(eid)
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
        """Profile mit Kurztext, Zustand, Treffern und Zählern fürs Board.

        0.1.66: Auch jedes ungültige steht da, mit dem Grund und in einer Form, mit der das Board umgehen kann (Ziele als Liste, Wann als
        Angabe mit typ). So lässt es sich dort richtigstellen oder löschen. Vorher konnte eine unbrauchbare Prio die ganze Liste
        verhindern.
        """
        aus = []
        jetzt = dt_util.now()
        for d in sorted(self._gespeicherte_profile(), key=profil_rang):
            pid, grund = str(d.get("id")), self._ungueltig(d)
            p = next((x for x in self.profile if x.id == pid), None) if not grund else None
            info = self.profil_info.get("profile", {}).get(pid, {}) if p is not None else {}
            aus.append({
                **{k: d.get(k) for k in ("name", "prio", "art", "was", "mindestdauer")}, "id": pid,
                "wann": d["wann"] if p is not None else _wann_vorschlag(d.get("wann")), "ziele": profil_ziele(d),
                "gueltig": p is not None,
                "kurz": profil_kurztext(d) if p is not None else f"ungültig – wird nicht angewendet ({grund})",
                "aktiv": self.profil_aktiv(p, jetzt) if p is not None else False,
                "treffer": info.get("treffer", 0),
                "treffer_liste": info.get("treffer_liste", [])[:100],
                "ueberdeckt": info.get("ueberdeckt", {}),
                "ueberdeckt_anzahl": info.get("ueberdeckt_anzahl", 0),
                "feste_liste": info.get("feste_liste", []),
                "doppelt": info.get("doppelt", []),
                "leer": info.get("leer", []),
                "zaehler": dict(self.profil_zaehler.get(pid, {})) if p is not None else {},
            })
        return aus

    def _gespeicherte_profile(self) -> list[dict]:
        alle = self.opt.get(OPT_PROFILE)
        return [d for d in alle if isinstance(d, dict)] if isinstance(alle, (list, tuple)) else []

    def _ungueltige_profile_melden(self) -> None:
        """0.1.66: Was so nicht angewendet wird, einmal ins Log. Bis dahin merkte man es nur an der Karte."""
        schlecht = [f"„{d.get('name') or d.get('id')}“: {grund}" for d in self._gespeicherte_profile() if (grund := self._ungueltig(d))]
        if schlecht and schlecht != self._ungueltige_profile:
            _LOGGER.warning("Profile, die nicht angewendet werden (auf der Karte „Profile“ richtigstellen oder löschen): %s", " | ".join(schlecht))
        self._ungueltige_profile = schlecht

    def _ungueltig(self, d: dict) -> str:
        """0.1.66: Warum wird dieses gespeicherte Profil nicht angewendet? Leer: Es wird."""
        try:
            fehler = profil_pruefen(d, [])
            if not fehler and Profil.aus_dict(d) not in self.profile:
                fehler = [f"Prio {d['prio']} gibt es schon"]
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            fehler = [f"unlesbar: {err}"]
        return "; ".join(fehler)

    def ziel_pruefen(self, ziel: str, profil_id: str | None, liste: str | None) -> dict:
        alle = [e for e in self.hass.states.async_entity_ids() if not self.eigene_entitaet(e)]
        return ziel_pruefen(ziel, profil_id, self.profile, self._immer, self._nie, sorted(alle), liste)
