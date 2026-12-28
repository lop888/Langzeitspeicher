"""Import aus einer HA-Entität in eine andere Entität von lzs (seit 0.1.62). Regeln siehe paar_logik.py.

Gelesen wird wie beim gewöhnlichen Import (einlesen.py), auch die Zonen sind dieselben. Anders ist nur:

  - Beim Planen steht fest, wo das Ziel keinen eigenen Wert hat (frei_roh, archiv_frei). Der Plan liegt auf der Platte:
    Nach einem Neustart gilt derselbe Stand, der Lauf hält seine eigenen Zeilen nicht für fremde.
  - Ausfälle der Quelle werden zu Lücken im Ziel, nicht zu Einträgen in dessen Ausfall-Liste.
  - Einheit, Art, Attribute, Profile und „Nie senden“ richten sich nach dem Ziel.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .ausgeben_logik import delta
from .const import (
    ART_LETZTER,
    BOOL_DOMAINS,
    IMPORT_ARCHIV_FENSTER_H,
    IMPORT_QUELLE,
    IMPORT_WERTE_FENSTER_TAGE,
)
from .einlesen_logik import (
    ABGLEICH_TOLERANZ_US,
    QUELLE_STATISTIK,
    QUELLE_ZUSTAENDE,
    STUNDE,
    ZONE_ARCHIV,
    ZONE_ROH,
    Strom,
    fenster,
    statistik_stunde,
    stunde_ab,
    stunde_auf,
    stunden,
)
from .logik import (
    art_ermitteln,
    einheit_gleich,
    fehler_entitaet,
    ist_fehler_entitaet,
    ist_zaehler,
    merkmal_text,
    wert_aufteilen,
    ziel_trifft,
)
from .paar_logik import (
    KEIN_WERT,
    UNKLAR,
    Frei,
    Gilt,
    Naht,
    Verbrauch,
    archiv_planen,
    bereiche,
    freie_zeiten,
    gleich,
    in_bereichen,
    ist_paar,
    meinten_sie,
    naehte_import,
    naht_text,
    was_gilt,
    zuschneiden,
)

_TAG = timedelta(days=1)
_ROH_SICHER = timedelta(days=8)     # so weit zurück sind die Rohdaten sicher noch da (gelöscht wird nach zehn Tagen)
_GLEICH = timedelta(microseconds=ABGLEICH_TOLERANZ_US)      # so nah gelten zwei Zeitpunkte als derselbe (wie schon_da)
_ART_NAME = {ART_LETZTER: "Zähler- oder Endwert (letzter Wert je Stunde)", "mittel": "Messwert (Mittel je Stunde)"}
# Zustand einer Entität, die aus HA entfernt wurde (Recorder): leer – gilt immer als „kein Wert“
_ENTFERNT = frozenset({"", None})


def _iso(t: datetime) -> str:
    return t.isoformat()


def _dt(s: str) -> datetime:
    return dt_util.as_utc(datetime.fromisoformat(s))


# ------------------------------------------------------------------ Recorder (Executor)

def _rec_punkte(hass: HomeAssistant, eid: str, a: datetime, b: datetime) -> list[tuple[datetime, str | None]]:
    """Alle Zustände einer Entität in [a, b), dazu der letzte davor – ohne Attribute."""
    from homeassistant.components.recorder.db_schema import States, StatesMeta  # noqa: PLC0415
    from homeassistant.components.recorder.util import session_scope  # noqa: PLC0415
    from sqlalchemy import select  # noqa: PLC0415

    def zeit(ts: float) -> datetime:
        return dt_util.utc_from_timestamp(ts)

    with session_scope(hass=hass, read_only=True) as s:
        nr = s.execute(select(StatesMeta.metadata_id).where(StatesMeta.entity_id == eid)).scalar()
        if nr is None:
            return []
        basis = select(States.last_updated_ts, States.state).where(States.metadata_id == nr)
        davor = s.execute(basis.where(States.last_updated_ts < a.timestamp())
                          .order_by(States.last_updated_ts.desc()).limit(1)).first()
        rows = s.execute(basis.where(States.last_updated_ts >= a.timestamp(), States.last_updated_ts < b.timestamp())
                         .order_by(States.last_updated_ts)).all()
        return [(zeit(r[0]), r[1]) for r in ([davor] if davor is not None else []) + list(rows)]


def _rec_letzte_attribute(hass: HomeAssistant, eid: str) -> dict:
    """Attribute des jüngsten Zustands im Recorder, der eine Einheit oder state_class trägt (sonst leer)."""
    from homeassistant.components.recorder import history  # noqa: PLC0415

    for st in reversed(history.get_last_state_changes(hass, 50, eid).get(eid, [])):
        if st.attributes.get("unit_of_measurement") is not None or st.attributes.get("state_class") is not None:
            return dict(st.attributes)
    return {}


# ------------------------------------------------------------------ Rechnen (Executor)

@dataclass
class RohPlan:
    """Was die Rohzone hergibt (siehe _roh_auswerten)."""

    frei: list[Frei] = field(default_factory=list)                      # Zeiten für die Werte der Quelle
    eigen: list[Gilt] = field(default_factory=list)                     # Zeiten, in denen in lzs ein eigener Wert des Ziels galt
    eigene: list[tuple[datetime, float]] = field(default_factory=list)  # eigene Zahlwerte des Ziels
    quelle: list[tuple[datetime, float]] = field(default_factory=list)  # Zahlwerte der Quelle
    punkte: list[tuple[datetime, float]] = field(default_factory=list)  # ... davon die, die übernommen werden
    zustaende: int = 0                                                  # Werte, die übernommen werden (auch Text)
    hat_werte: bool = False                                             # Hat die Quelle überhaupt einen?
    werte_q: list[tuple] = field(default_factory=list)                  # (Zeit, Zahl, Text) der Quelle, auch die davor

    def gilt_bei(self, t: datetime) -> tuple:
        """Wert der Quelle zu einem Zeitpunkt."""
        i = bisect_right(self.werte_q, t, key=lambda w: w[0]) - 1
        return self.werte_q[i][1:] if i >= 0 else KEIN_WERT


def _roh_auswerten(zustaende: list[tuple], domain: str, ungueltig: frozenset, zeilen: list[tuple], ausfaelle: list[tuple],
                   luecken: list[tuple], wartend: set[datetime], gehalten: list[tuple], von: datetime,
                   bis: datetime) -> RohPlan:
    """Rohzone: Wo hat das Ziel nichts Eigenes, und was hat die Quelle dort?

    Läuft in einem Thread. Ein Leistungssensor mit einem Wert je Sekunde hat in sieben Tagen 600.000 Werte, das
    Ziel oft genauso viele – in der Ereignisschleife stünde Home Assistant dafür zwei bis drei Sekunden still. Hier darf darum
    nichts stehen, das hass oder den Schreiber anfasst.
    """
    p = RohPlan(werte_q=[(t, *(KEIN_WERT if st in ungueltig else wert_aufteilen(domain, st, BOOL_DOMAINS)))
                         for t, st in zustaende])
    werte_q, gilt_bei = p.werte_q, p.gilt_bei
    zeiten_q = [t for t, *_w in werte_q]

    def ist_kopie(t: datetime, zahl: float | None, text: str | None) -> bool:
        # Zum selben Zeitpunkt derselbe Wert wie bei der Quelle – oder zur vollen Minute der, den sie gerade hatte (siehe
        # zuschneiden). Der Zeitpunkt allein genügt nicht: Ein Template-Sensor folgt seiner Quelle in Bruchteilen einer
        # Millisekunde, und seine Werte sind eigene.
        nah = range(bisect_left(zeiten_q, t - _GLEICH), bisect_right(zeiten_q, t + _GLEICH))
        return any(gleich(werte_q[i][1:], (zahl, text)) for i in nah) or (
            not t.second and not t.microsecond and (zahl, text) != KEIN_WERT and gilt_bei(t) == (zahl, text))

    alle = sorted([(dt_util.as_utc(x[0]), x[1], x[2], x[3]) for x in (*zeilen, *ausfaelle)], key=lambda x: x[0])
    bestand = was_gilt(alle, ist_kopie, luecken, wartend, gehalten, bis)
    # nur Zeiten, in denen die Quelle auch etwas hat
    p.frei = [f for f in freie_zeiten(bestand, von, bis) if gilt_bei(f.von) != KEIN_WERT or any(
        x[1:] != KEIN_WERT for x in werte_q[bisect_left(zeiten_q, f.von):bisect_left(zeiten_q, f.bis)])]
    p.eigen = bestand.eigene
    p.eigene = [(t, zahl) for t, zahl, text, status in alle
                if status == "wert" and zahl is not None and not ist_kopie(t, zahl, text)]
    # Wert der Quelle am Anfang einer freien Zeit: steht dort auch, wenn er älter ist
    anfaenge = [(f.von, *gilt_bei(f.von)) for f in p.frei if gilt_bei(f.von) != KEIN_WERT]
    beginn = [f.von for f in p.frei]
    for t, zahl, text in sorted([x for x in werte_q if x[0] >= von] + anfaenge, key=lambda x: x[0]):
        if (zahl, text) == KEIN_WERT:
            continue
        p.hat_werte = True
        i = bisect_right(beginn, t) - 1
        frei = i >= 0 and t < p.frei[i].bis
        p.zustaende += frei
        if zahl is not None:
            p.quelle.append((t, zahl))
            if frei:
                p.punkte.append((t, zahl))
    return p


def _uebergaenge(quelle: list[tuple[datetime, float]], eigene: list[tuple[datetime, float]],
                 alle_q: list[tuple[datetime, float]], steigend: bool, uebergang: str) -> list[Naht]:
    """Übergänge zwischen übernommenen und eigenen Ständen eines Zählers (ebenfalls im Thread)."""
    return naehte_import(sorted(quelle), sorted(set(eigene)), Verbrauch(sorted(alle_q), steigend, delta),
                         steigend=steigend, uebergang=uebergang, delta=delta)


# ------------------------------------------------------------------ Teil des Einlesers

class PaarTeil:
    """Teil des Einlesers (siehe einlesen.py). Kein eigener Zustand außer dem Zwischenspeicher der freien Zeiten."""

    _frei_fuer: str | None = None
    _frei_roh: list[Frei]
    _frei_archiv: list[tuple[datetime, datetime]]
    _da_archiv: list[tuple[datetime, datetime]]
    _marken: set[datetime]

    @property
    def _ziel(self) -> str | None:
        """Ziel des laufenden Imports, wenn es eine andere Entität ist als die Quelle."""
        ang = (self.plan or {}).get("angaben") or {}
        return ang["ziel_entitaet"] if ist_paar(ang) else None

    # ------------------------------------------------------------ Planen

    def _einzeln_vorhanden(self, p: dict, im_recorder: set[str]) -> None:
        """Kennt der Recorder die Quelle, und gibt es das Ziel? Ein Tippfehler legte sonst in lzs eine Entität an, die
        niemand kennt."""
        q, z = p["quelle_entitaet"], p["ziel_entitaet"]
        for eid in {q, z}:
            if self.s.eigene_entitaet(eid):
                raise ValueError(f"{eid} gehört zu lzs selbst und wird nie gespeichert")
        if q not in im_recorder:
            raise ValueError(f"{q} kennt der HA-Recorder nicht – weder Zustände noch Langzeitstatistik."
                             f"{meinten_sie(q, im_recorder)}")
        reg = er.async_get(self.hass)
        if z != q and z not in self.s._register and self.hass.states.get(z) is None and reg.async_get(z) is None:
            bekannt = {e for e in self.s._register if not ist_fehler_entitaet(e)} | set(
                self.hass.states.async_entity_ids()) | set(reg.entities)
            raise ValueError(f"{z} gibt es weder in lzs noch in Home Assistant.{meinten_sie(z, bekannt)}")
        if z != q and p.get("nie_beachten", True) and any(ziel_trifft(x, z) for x in self.s._nie):
            raise ValueError(f"{z} steht in „Nie senden“ (trotzdem importieren: nie_beachten false)")

    async def _paar_merkmale(self, inst, q: str, z: str, statistik: dict) -> dict:
        """Art, Einheit und Zähler des Ziels – und ob die Quelle dazu passt."""
        info = statistik.get(q)
        attr_q: dict = {}
        if info:
            attr_q = {"unit_of_measurement": info[0], "state_class": "total_increasing" if info[1] else "measurement"}
        attr_q |= await inst.async_add_executor_job(_rec_letzte_attribute, self.hass, q)
        st_q = self.hass.states.get(q)
        if st_q is not None and st_q.attributes.get("unit_of_measurement") is not None:
            attr_q = dict(st_q.attributes)
        st_z = self.hass.states.get(z)
        attr_z = dict(st_z.attributes) if st_z is not None else {}
        dom_q, dom_z = q.split(".", 1)[0], z.split(".", 1)[0]
        if (dom_q in BOOL_DOMAINS) != (dom_z in BOOL_DOMAINS):
            raise ValueError(f"{q} → {z}: Ein/Aus-Zustände und Zahlenwerte lassen sich nicht mischen")

        def merkmal(attr: dict, feld: str) -> str | None:
            return merkmal_text(attr.get(feld))

        e_q = merkmal(attr_q, "unit_of_measurement")
        sc_q = merkmal(attr_q, "state_class")
        reg_q, reg_z = self.s._register.get(q), self.s._register.get(z)
        art_q = reg_q[1] if reg_q else art_ermitteln(dom_q, sc_q, BOOL_DOMAINS, e_q, merkmal(attr_q, "device_class"), q)
        if reg_z:
            art_z, e_z = reg_z[1], reg_z[2] or merkmal(attr_z, "unit_of_measurement")
        else:
            art_z, e_z, _z = self.s.import_art(z, attr_z or attr_q)
        if not einheit_gleich(e_q, e_z):
            raise ValueError(f"Einheit passt nicht: {q} hat {e_q or 'keine'}, {z} hat {e_z or 'keine'} – umgerechnet "
                             "wird nichts")
        if art_q != art_z:
            raise ValueError(f"Art passt nicht: {q} ist ein {_ART_NAME[art_q]}, {z} ein {_ART_NAME[art_z]}")
        sc_z = merkmal(attr_z, "state_class") or sc_q
        return {"art": art_z, "einheit": e_z, "zaehler": ist_zaehler(sc_z),
                "steigend": (sc_q if ist_zaehler(sc_q) else sc_z) != "total"}

    async def _ziel_stunden(self, z: str, von: datetime, bis: datetime) -> dict[datetime, tuple]:
        """Stunde -> (wert, text, status) des Ziels, wie werte() sie zeigt."""
        aus: dict[datetime, tuple] = {}
        for a, b in fenster(von, bis, timedelta(days=IMPORT_WERTE_FENSTER_TAGE)):
            for zeit, wert, text, status in await self.db.werte(z, a, b, "60"):
                aus[dt_util.as_utc(zeit)] = (wert, text, status)
        return aus

    async def _ziel_roh(self, z: str, von: datetime, bis: datetime, ab: datetime) -> list[tuple]:
        """Rohzeilen des Ziels in [von, bis), dazu rückwärts bis zur letzten davor (höchstens bis ab), aufsteigend."""
        zeilen: list[tuple] = []
        offen: set[str] = set()         # Lücken seit dem letzten Wert
        for a, b in fenster(von, bis, _TAG):
            for x in await self.db.werte(z, a, b, "roh"):
                if x[3] == "wert":
                    offen.clear()
                elif x[3] in offen and dt_util.as_utc(x[0]) == a:
                    continue        # Sie dauert nur an: werte() nennt sie am Beginn jeder Abfrage noch einmal
                else:
                    offen.add(x[3])
                zeilen.append(x)
        b = von
        while b > ab:
            a = max(ab, b - _TAG)
            teil = await self.db.werte(z, a, b, "roh")
            zeilen = list(teil) + zeilen
            if any(x[3] in ("wert", "ausfall") for x in teil):
                break
            b = a
        return zeilen

    async def _quelle_archiv(self, inst, plan: dict, von: datetime, bis: datetime, aus: str,
                             art: str) -> dict[datetime, tuple]:
        """Stunde -> (Zahl, Text), wie sie das Archiv aus der Quelle bekäme – gerechnet wie später im Lauf."""
        from .einlesen import _rec_statistik, _rec_zustaende, _zeit  # noqa: PLC0415 – Kreisimport vermeiden

        q = plan["angaben"]["quelle_entitaet"]
        werte: dict[datetime, tuple] = {}
        if aus == QUELLE_STATISTIK:
            for a, b in fenster(von, bis, timedelta(days=366)):
                for r in (await inst.async_add_executor_job(_rec_statistik, self.hass, [q], a, b)).get(q, []):
                    w = statistik_stunde(r, art == ART_LETZTER)
                    h = _zeit(r["start"])
                    if w is not None and a <= h < b:
                        werte[h] = (w[2], None)
            return werte
        strom = Strom()
        erstes = True
        for a, b in fenster(von, bis, timedelta(hours=IMPORT_ARCHIV_FENSTER_H)):
            roh = await inst.async_add_executor_job(_rec_zustaende, self.hass, [q], a, b, erstes, False)
            ergebnis, _p = self._umsetzen(q, roh.get(q) or [], a, b, strom, False, plan)
            erstes = False
            for h, (summe, anzahl, letzter, text, *_r) in stunden(ergebnis.werte).items():
                zahl = (letzter if art == ART_LETZTER else summe / anzahl) if anzahl else None
                werte[h] = (zahl, text)
        return werte

    async def _paar_planen(self, inst, plan: dict, statistik: dict, start_neu: datetime | None,
                           geloescht: datetime | None, jetzt: datetime) -> None:
        """Plan ergänzen: Wohin dürfen die Werte der Quelle, was fehlt, passt der Übergang?"""
        ang = plan["angaben"]
        q, z = ang["quelle_entitaet"], ang["ziel_entitaet"]
        if not getattr(self.db, "mit_werte", False):
            raise ValueError("Import in eine andere Entität braucht auf dem db-server mindestens 014_werte_luecken.sql")
        merkmale = await self._paar_merkmale(inst, q, z, statistik)
        art = merkmale["art"]
        info: dict = {"belegt": 0, "schon_da": 0, "stunden": 0, "zustaende": 0}
        punkte_q: list[tuple[datetime, float]] = []        # Zahlwerte der Quelle, die übernommen werden
        alle_q: list[tuple[datetime, float]] = []          # ... und überhaupt (für den üblichen Verbrauch)
        eigene_z: list[tuple[datetime, float]] = []        # eigene Zahlwerte des Ziels
        zonen = [x for x in plan["zonen"] if "grund" not in x]
        roh = next((x for x in zonen if x["art"] == ZONE_ROH), None)
        arch = next((x for x in zonen if x["art"] == ZONE_ARCHIV), None)
        rp = RohPlan()
        # Ist lzs jünger als sieben Tage, überlappen sich beide Zonen: Dann zählt in jeder auch, was das Ziel in der
        # anderen Eigenes hat
        werte: dict[datetime, tuple] = {}
        if arch is not None:
            von, bis = _dt(arch["von"]), _dt(arch["bis"])
            aus = (QUELLE_STATISTIK if q in statistik and ang["quelle"] != QUELLE_ZUSTAENDE
                   else None if ang["quelle"] == QUELLE_STATISTIK else QUELLE_ZUSTAENDE)
            werte = await self._quelle_archiv(inst, plan, von, bis, aus, art) if aus else {}
        if roh is not None:
            rp = await self._paar_roh_planen(inst, q, z, _dt(roh["von"]), _dt(roh["bis"]), start_neu, geloescht, jetzt, werte)
            info["zustaende"] = rp.zustaende
            punkte_q, alle_q, eigene_z = rp.punkte, rp.quelle, rp.eigene
        plan["frei_roh"] = [f.als_liste() for f in rp.frei]
        if arch is not None:
            ziel = await self._ziel_stunden(z, von, bis + STUNDE) if werte else {}
            for g in rp.eigen:
                h = stunde_ab(g.von)
                while h < min(g.bis, bis):
                    if h >= von and ziel.get(h, ("", "", ""))[2] != "wert":
                        ziel[h] = (None, None, "wert")
                    h += STUNDE
            weiter = rp.gilt_bei(bis) != KEIN_WERT and any(f.von <= bis < f.bis for f in rp.frei)
            ap = archiv_planen(ziel, werte, von, bis, stunde_ab(start_neu), weiter)
            plan["archiv_aus"] = aus or QUELLE_STATISTIK
            for name, liste in (("archiv_frei", ap.stunden), ("archiv_da", ap.da)):
                plan[name] = [[_iso(x), _iso(y)] for x, y in bereiche(liste)]
            plan["archiv_marken"] = [_iso(h) for h in ap.marken]
            info["stunden"], info["schon_da"], info["belegt"] = len(ap.stunden), len(ap.da), ap.belegt
            punkte_q += [(h + STUNDE, werte[h][0]) for h in ap.stunden if werte[h][0] is not None]
            alle_q += [(h + STUNDE, w) for h, (w, _t) in sorted(werte.items()) if w is not None]
            eigene_z += [(h + STUNDE, w) for h, w in ap.eigene]
            if not werte:
                was = "keine Langzeitstatistik in Home Assistant" if aus != QUELLE_ZUSTAENDE else "keine Zustände im Recorder"
                plan["hinweise"].append(f"{q} hat vor dem {dt_util.as_local(bis):%d.%m.%Y %H:%M} {was}")
        plan["ziel"] = merkmale
        plan["paar"] = info
        if merkmale["zaehler"] and punkte_q:
            eigene_z += await self._naechste_eigene(z, punkte_q, eigene_z, jetzt)
            naehte = await self.hass.async_add_executor_job(_uebergaenge, punkte_q, eigene_z, alle_q, merkmale["steigend"],
                                                            ang["uebergang"])
            info["uebergang"] = [n.als_dict() for n in naehte]
            unklar = next((n for n in naehte if n.art == UNKLAR), None)
            if unklar is not None:
                info["unklar"] = naht_text(
                    unklar, q, z, merkmale["einheit"], lambda t: f"{dt_util.as_local(t):%d.%m.%Y %H:%M}",
                    " (in lzs springt der Stand dann an dieser Stelle, wie bei einem Zählertausch)")
                plan["hinweise"].append(info["unklar"])
        if not info["stunden"] and not info["zustaende"]:
            grund = (f"{z} hat in diesem Zeitraum überall eigene Werte oder die Werte von {q} sind schon da"
                     if rp.hat_werte or werte else f"{q} hat in diesem Zeitraum keine Werte, die lzs noch annimmt")
            info["nichts"] = f"{q} → {z}: nichts zu übernehmen – {grund}"
            plan["hinweise"].append(info["nichts"])

    async def _paar_roh_planen(self, inst, q: str, z: str, von: datetime, bis: datetime, start_neu: datetime | None,
                               geloescht: datetime | None, jetzt: datetime, archiv_q: dict[datetime, tuple]) -> RohPlan:
        """Rohzone: alles Nötige lesen, gerechnet wird in einem Thread (_roh_auswerten)."""
        zustaende = await inst.async_add_executor_job(_rec_punkte, self.hass, q, von, bis)
        # So weit zurück kann eine Rohzeile stehen, deren Wert zu Beginn noch gilt – bei frisch eingerichtetem lzs auch vor
        # start_neu (aus einer früheren Übernahme). Sonst begänne ein zweiter Lauf noch einmal mit einem Anfangswert.
        ab = min(von, max(filter(None, (geloescht, jetzt - timedelta(days=10)))))
        # erst das noch Ausstehende, dann die DB (wie in _ohne_vorhandene): Sonst fiele durch, was dazwischen ankommt
        wartend = self.s.ausstehend({z}, ab, jetzt + STUNDE).get(z, set())
        zeilen = await self._ziel_roh(z, von, bis, ab)
        fz = fehler_entitaet(z)
        ausfaelle: list[tuple] = []
        if fz in self.s._register:
            # Ausfälle stehen sonst nur mit ihrem Beginn da. Jede weitere Meldung (unknown → unavailable) bräche den
            # übernommenen Wert aber wieder ab
            ausfaelle = [(t, None, None, "ausfall") for t, code, _t, status in await self._ziel_roh(fz, von, bis, von)
                         if status == "wert" and code]
        zeilen_ab = min((dt_util.as_utc(x[0]) for x in (*zeilen[:1], *ausfaelle[:1])), default=von)
        luecken = [(dt_util.as_utc(a), dt_util.as_utc(b)) for a, b in await self.db.datenluecken(zeilen_ab, jetzt)]
        gehalten = []
        grenze = stunde_ab(start_neu) if start_neu is not None else von
        for h, (w, t, status) in sorted((await self._ziel_stunden(z, stunde_auf(von), bis)).items()):
            if status == "unveraendert":
                gehalten.append((h, w, t))
            elif status == "wert" and h < grenze and not (h in archiv_q and gleich(archiv_q[h], (w, t))):
                gehalten.append((h, *KEIN_WERT))        # eigene Stunde, die nur das Archiv kennt
        return await self.hass.async_add_executor_job(
            _roh_auswerten, zustaende, q.split(".", 1)[0], frozenset(self.s.ungueltig | _ENTFERNT), zeilen, ausfaelle, luecken,
            set(wartend), gehalten, von, bis)

    async def _naechste_eigene(self, z: str, punkte: list[tuple[datetime, float]], eigene: list[tuple[datetime, float]],
                               jetzt: datetime) -> list[tuple[datetime, float]]:
        """Zähler: der letzte eigene Stand des Ziels vor den übernommenen und der erste danach, falls noch unbekannt."""
        erste, letzte = min(punkte)[0], max(punkte)[0]
        zeiten = [t for t, _w in eigene]
        aus: list[tuple[datetime, float]] = []

        def gut(w) -> bool:
            return isinstance(w, (int, float)) and math.isfinite(w)

        if not any(t <= erste for t in zeiten):
            h = stunde_ab(erste) - STUNDE
            w, _t, status = (await self._ziel_stunden(z, h, h + STUNDE)).get(h, (None, None, ""))
            if status in ("wert", "unveraendert") and gut(w):
                aus.append((h + STUNDE, float(w)))
        if any(t >= letzte for t in zeiten):
            return aus
        # Danach: erst die Stundenwerte, für die letzten Tage aber die Rohzeilen. Der db-server verdichtet sie nur stündlich,
        # und ein eben erst eingerichteter Zähler hat noch gar keinen Stundenwert
        roh_ab = max(letzte, stunde_ab(jetzt) - _ROH_SICHER)
        for a, b in fenster(stunde_auf(letzte), roh_ab, timedelta(days=IMPORT_WERTE_FENSTER_TAGE)):
            for h, (w, _t, status) in sorted((await self._ziel_stunden(z, a, b)).items()):
                if status == "wert" and gut(w):
                    return [*aus, (h + STUNDE, float(w))]
        for a, b in fenster(roh_ab, jetzt + STUNDE, _TAG):
            for zeit, w, _t, status in await self.db.werte(z, a, b, "roh"):
                if status == "wert" and gut(w):
                    return [*aus, (dt_util.as_utc(zeit), float(w))]
        return aus

    @staticmethod
    def _paar_vorschau(plan: dict) -> dict:
        """Was bei einem Import in eine andere Entität käme (Antwort von Vorschau und Start)."""
        info = plan.get("paar")
        if info is None:
            return {}
        frei = [("archiv", *x) for x in plan.get("archiv_frei") or []] + [
            ("roh", *x[:2]) for x in plan.get("frei_roh") or []]
        return {
            "uebernehmen": {"archiv_stunden": info["stunden"], "archiv_luecken": len(plan.get("archiv_marken") or []),
                            "archiv_schon_da": info["schon_da"], "archiv_ziel_belegt": info["belegt"],
                            "zustaende": info["zustaende"]},
            "ziel_frei": [{"zone": zone, "von": von, "bis": bis} for zone, von, bis in frei[:50]],
            "uebergang": info.get("uebergang", []),
        }

    # ------------------------------------------------------------ Lauf

    def _frei_laden(self) -> None:
        pl = self.plan
        if self._frei_fuer != pl.get("id"):
            self._frei_roh = [Frei.aus_liste(d) for d in pl.get("frei_roh") or []]
            self._frei_archiv = [(_dt(a), _dt(b)) for a, b in pl.get("archiv_frei") or []]
            self._da_archiv = [(_dt(a), _dt(b)) for a, b in pl.get("archiv_da") or []]
            self._marken = {_dt(h) for h in pl.get("archiv_marken") or []}
            self._frei_fuer = pl.get("id")

    async def _paar_roh_fenster(self, inst, q: str, a: datetime, b: datetime, strom: dict) -> None:
        from .einlesen import _rec_zustaende  # noqa: PLC0415 – Kreisimport vermeiden
        from .schreiber import Zeile  # noqa: PLC0415

        self._frei_laden()
        if not any(f.von < b and f.bis >= a for f in self._frei_roh):
            strom.clear()       # Vorgeschichte im nächsten Fenster mit Platz neu holen
            return
        pl, z = self.plan, self._ziel
        neu = q not in strom
        roh = (await inst.async_add_executor_job(_rec_zustaende, self.hass, [q], a, b, neu,
                                                 self._attribute_noetig([q]))).get(q) or []
        s_q = strom.setdefault(q, Strom())
        stand = s_q.zustand
        if neu:
            davor = [st for st in roh if dt_util.as_utc(st.last_updated) < a]
            stand = davor[-1].state if davor else None
        domain = q.split(".", 1)[0]
        letzter = (None if stand is None or stand in self.s.ungueltig | _ENTFERNT
                   else wert_aufteilen(domain, stand, BOOL_DOMAINS))
        aus, _punkte = self._umsetzen(q, roh, a, b, s_q, False)
        self._zaehlen(aus)
        nie = bool(pl["angaben"].get("nie_beachten", True))
        zeilen, belegt = zuschneiden(aus.werte, letzter, self._frei_roh, a, b,
                                     lambda t: self.s.import_werte_erlaubt(z, t, True, nie))
        pl["zaehler"]["ziel_belegt"] += belegt
        m = pl["ziel"]
        fertig = [Zeile(zeit=t, entity_id=z, wert_num=zahl, wert_text=text, attr_hash=ah, attr_json=aj, art=m["art"],
                        einheit=m["einheit"], zaehler=m["zaehler"]) for t, zahl, text, aj, ah in zeilen]
        if fertig:
            fertig = await self._ohne_vorhandene(fertig, a, b)
        if fertig:
            await self._roh_liefern(fertig, [z], a)

    async def _paar_archiv(self, werte: list[tuple], a: datetime, b: datetime) -> None:
        """Archivstunden der Quelle ins Ziel schreiben: nur in freie Stunden, dazu die Lücken."""
        self._frei_laden()
        z, m, zaehler = self._ziel, self.plan["ziel"], self.plan["zaehler"]
        frei = []
        for _q, h, su, an, le, lt in werte:
            if in_bereichen(h, self._frei_archiv):
                frei.append((z, h, su, an, le, lt))
            elif in_bereichen(h, self._da_archiv):
                zaehler["archiv_schon_da"] += 1
            elif h not in self._marken:
                zaehler["ziel_belegt"] += 1
        eintrag = {z: (m["einheit"], m["art"])}
        await self._archiv_senden(eintrag, frei)
        # Eine Stunde ohne Messwert (Anzahl 0) zeigt werte() als Ausfall, und danach gilt kein Wert mehr
        marken = [(z, h, 0.0, 0, None, None) for h in sorted(self._marken)
                  if a <= h < b or (h == b and self._letztes_archiv(b))]
        await self._archiv_senden(eintrag, marken, "luecken")

    def _letztes_archiv(self, b: datetime) -> bool:
        """Endet die Archivzone hier? Dann gehört die Lücke in der Stunde danach noch dazu."""
        arch = next((x for x in self.plan["zonen"] if x["art"] == ZONE_ARCHIV), None)
        return arch is not None and _dt(arch["bis"]) == b

    def _archiv_herkunft(self) -> str:
        """Woher eine Archivstunde stammt (Spalte quelle in archiv_stunde, höchstens 40 Zeichen)."""
        return IMPORT_QUELLE if self._ziel is None else f"{IMPORT_QUELLE} {self.plan['angaben']['quelle_entitaet']}"[:40]
