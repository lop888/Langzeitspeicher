"""0.1.56: Befunde aus der Fremdprüfung von 0.1.55b (21.12.2026), jeder mit Nachweis.

F1  Zeitfenster eines Profils: Beginn mit Versatz auf dem Vortag oder Folgetag
F2  Versatz 1,9 Minuten wurde angenommen und auf 1 gekürzt
F3  ``wann: immer`` (Text statt Angabe mit typ) brach mit einem internen Fehler ab
F4  kopierte/umbenannte Paketdatei der Warteschlange kam nach der Lieferung bei jedem Start wieder
F5  Paket mit Zeit ohne Zeitzone galt als lesbar und brach später beim Vergleichen ab
O1  Warteschlange begrenzen: je Paket über alle Pakete summiert (quadratisch)
O2  Abgleich beim Roh-Import: ein Nachtrag weitete die Abfrage für alle Entitäten der Gruppe aus

Gegenprobe: Mit dem Code von 0.1.55 scheitert zu jedem Befund mindestens ein Test dieser Datei.
(T1 – Kodierung in tests/test_notfall_seite.py – betrifft nur den Test selbst, siehe Prüfbericht.)
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import json
import math
import random
import shutil
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.lzs.const import DOMAIN, OPT_WARTESCHLANGE_MB
from custom_components.lzs.einlesen import _RAND, Einleser
from custom_components.lzs.logik import ausduennen, fenster_aktiv, profil_pruefen
from custom_components.lzs.schreiber import Schreiber, Zeile
from custom_components.lzs.warteschlange import Warteschlange

from test_profile_0129 import _db, _einrichten  # noqa: F401
from test_warteschlange_0131 import _z

TZ = ZoneInfo("Europe/Berlin")


# ------------------------------------------------------------------ F1: Zeitfenster

def _sonne_fest(ereignis, tag: date):
    """Aufgang 06:00, Untergang 18:00 UTC (wie im Befund)."""
    return datetime.combine(tag, datetime.min.time(), UTC) + timedelta(hours=6 if ereignis == "sunrise" else 18)


def _sonne_jahr(ereignis, tag: date):
    """Übers Jahr wandernd wie in Norddeutschland: Aufgang 04:50–08:40, Untergang 16:05–21:55 Ortszeit."""
    w = math.cos((tag.timetuple().tm_yday - 172) / 365 * 2 * math.pi)       # 1 = Sommersonnenwende
    minuten = (525 - 115 * w) if ereignis == "sunrise" else (1140 + 175 * w)
    return datetime.combine(tag, datetime.min.time(), tzinfo=TZ) + timedelta(minutes=round(minuten))


def _fenster(b: dict, e: dict) -> dict:
    return {"typ": "fenster", "beginn": b, "ende": e}


def _alt_0155(wann, jetzt, sonne) -> bool:
    """fenster_aktiv aus 0.1.55 (nur Beginne von gestern und heute, Ende des Tages oder des nächsten)."""
    from custom_components.lzs.logik import _zeitpunkt
    tz, heute = jetzt.tzinfo, jetzt.date()
    for tag in (heute - timedelta(days=1), heute):
        start = _zeitpunkt(wann["beginn"], tag, tz, sonne)
        if start is None:
            continue
        ende = _zeitpunkt(wann["ende"], tag, tz, sonne)
        if ende is None:
            continue
        if ende <= start:
            ende = _zeitpunkt(wann["ende"], tag + timedelta(days=1), tz, sonne)
            if ende is None:
                continue
        if start <= jetzt < ende:
            return True
    return False


def _soll(wann, jetzt, sonne) -> bool:
    """Zweite Rechnung, bewusst anders gebaut: alle Beginne und Enden von ±6 Tagen als Listen,
    zu jedem Beginn das erste Ende danach. Seit 0.1.58 in UTC (sonst zählt die Uhr an der Wand, und in der
    doppelten Stunde am Ende der Sommerzeit gilt ein Fenster zweimal)."""
    from custom_components.lzs.logik import _zeitpunkt
    tz = jetzt.tzinfo
    tage = [jetzt.date() + timedelta(days=d) for d in range(-6, 7)]
    jetzt = jetzt.astimezone(UTC)
    starts = sorted(x.astimezone(UTC) for x in (_zeitpunkt(wann["beginn"], t, tz, sonne) for t in tage) if x is not None)
    enden = sorted(x.astimezone(UTC) for x in (_zeitpunkt(wann["ende"], t, tz, sonne) for t in tage) if x is not None)
    for s in starts:
        nach = [e for e in enden if e > s]
        if nach and s <= jetzt < nach[0]:
            return True
    return False


def test_f1_fenster_beginn_faellt_auf_den_vortag() -> None:
    """Der Fall aus dem Befund: Aufgang 06:00 − 8 h = 22:00 am Abend davor, Ende 01:00."""
    w = _fenster({"bezug": "aufgang", "versatz": -480}, {"bezug": "uhr", "zeit": "01:00"})
    assert profil_pruefen({"id": "p", "name": "P", "prio": 1, "art": "sperre", "was": "fehler", "wann": w,
                           "ziele": ["sensor.x"]}, []) == []
    basis = datetime(2026, 1, 1, 23, tzinfo=UTC)
    ist = [fenster_aktiv(w, basis + timedelta(hours=h), _sonne_fest) for h in range(-2, 3)]
    assert ist == [False, True, True, True, False], "21, 22, 23, 00, 01 Uhr"
    # die Fassung aus 0.1.55 war von 22 Uhr bis Mitternacht nicht aktiv
    assert [_alt_0155(w, basis + timedelta(hours=h), _sonne_fest) for h in range(-2, 3)] == [False, False, False, True, False]


def test_f1_ende_ist_das_erste_nach_dem_beginn() -> None:
    """Beginn am Vortag 22:00, Ende 23:30: anderthalb Stunden – nicht bis 23:30 des Folgetags."""
    w = _fenster({"bezug": "aufgang", "versatz": -480}, {"bezug": "uhr", "zeit": "23:30"})
    tag = datetime(2026, 1, 2, tzinfo=UTC)
    assert fenster_aktiv(w, tag - timedelta(hours=1), _sonne_fest)            # 1.1. 23:00
    assert not fenster_aktiv(w, tag - timedelta(minutes=30), _sonne_fest)     # 1.1. 23:30
    assert not fenster_aktiv(w, tag + timedelta(hours=10), _sonne_fest)       # 2.1. 10:00
    assert _alt_0155(w, tag + timedelta(hours=10), _sonne_fest), "0.1.55 hielt das Fenster 25,5 h offen"


def test_f1_beginn_faellt_auf_den_folgetag() -> None:
    """Untergang 18:00 + 12 h = 06:00 am Morgen danach, Ende 05:00: fast ein ganzer Tag."""
    w = _fenster({"bezug": "untergang", "versatz": 720}, {"bezug": "uhr", "zeit": "05:00"})
    t = datetime(2026, 6, 10, 4, tzinfo=UTC)          # Beginn war am 9.6. 06:00 (Untergang vom 8.6.)
    assert fenster_aktiv(w, t, _sonne_fest)
    assert not fenster_aktiv(w, t + timedelta(hours=1, minutes=30), _sonne_fest)   # 05:30: zwischen Ende und Beginn
    assert fenster_aktiv(w, t + timedelta(hours=2), _sonne_fest)                   # 06:00: neuer Beginn
    assert not _alt_0155(w, t, _sonne_fest)


def test_f1_gegen_zweite_rechnung_zufall() -> None:
    """4.000 zufällige Fenster und Zeitpunkte über zwei Jahre, auch an den Tagen der Zeitumstellung."""
    rnd = random.Random(56)

    def punkt() -> dict:
        if rnd.random() < 0.4:
            return {"bezug": "uhr", "zeit": f"{rnd.randrange(24):02d}:{rnd.choice((0, 15, 30, 59)):02d}"}
        return {"bezug": rnd.choice(("aufgang", "untergang")), "versatz": rnd.randint(-720, 720)}

    umstellung = [datetime(2026, 3, 29, tzinfo=TZ), datetime(2026, 10, 25, tzinfo=TZ), datetime(2027, 3, 28, tzinfo=TZ)]
    abweichung = alt_falsch = 0
    for i in range(4000):
        w = _fenster(punkt(), punkt())
        if i % 10 == 0:
            jetzt = rnd.choice(umstellung) + timedelta(minutes=rnd.randrange(-1440, 2880))
        else:
            jetzt = datetime(2026, 1, 1, tzinfo=TZ) + timedelta(minutes=rnd.randrange(730 * 1440))
        jetzt = jetzt.astimezone(UTC).astimezone(TZ)   # nur Zeiten, die es gibt (Beginn der Sommerzeit)
        soll = _soll(w, jetzt, _sonne_jahr)
        abweichung += fenster_aktiv(w, jetzt, _sonne_jahr) != soll
        alt_falsch += _alt_0155(w, jetzt, _sonne_jahr) != soll
    assert abweichung == 0
    assert alt_falsch > 50, "die Zufallsfälle müssen den Fehler aus 0.1.55 treffen"


def test_f1_uebliche_fenster_unveraendert() -> None:
    """Die Profile vom db-server-Betrieb (Untergang −30 bis Aufgang +60, 00:00–03:00, tagsüber):
    ein Jahr lang alle 10 Minuten dasselbe Ergebnis wie 0.1.55."""
    fenster = [
        _fenster({"bezug": "untergang", "versatz": -30}, {"bezug": "aufgang", "versatz": 60}),
        _fenster({"bezug": "uhr", "zeit": "00:00"}, {"bezug": "uhr", "zeit": "03:00"}),
        _fenster({"bezug": "uhr", "zeit": "07:00"}, {"bezug": "uhr", "zeit": "19:00"}),
        _fenster({"bezug": "uhr", "zeit": "22:00"}, {"bezug": "aufgang", "versatz": 0}),
    ]
    start = datetime(2026, 1, 1, tzinfo=TZ).astimezone(UTC)
    for i in range(365 * 144):
        t = (start + timedelta(minutes=10 * i)).astimezone(TZ)
        for w in fenster:
            assert fenster_aktiv(w, t, _sonne_jahr) == _alt_0155(w, t, _sonne_jahr), (w, t)


def test_f1_ohne_sonnenzeiten_kein_fenster() -> None:
    w = _fenster({"bezug": "untergang", "versatz": -30}, {"bezug": "aufgang", "versatz": 60})
    assert not fenster_aktiv(w, datetime(2026, 6, 21, 23, tzinfo=TZ), lambda e, d: None)
    assert fenster_aktiv({"typ": "immer"}, datetime(2026, 6, 21, 23, tzinfo=TZ), lambda e, d: None)


# ------------------------------------------------------------------ F2, F3: Profilprüfung

def _profil(**k) -> dict:
    return {"id": "p", "name": "P", "prio": 1, "art": "sperre", "was": "fehler", "wann": {"typ": "immer"},
            "ziele": ["sensor.x"], **k}


@pytest.mark.parametrize(("versatz", "gut"), [
    (1.9, False), (-1.9, False), ("1.9", False), (True, False), (None, False), ("x", False),
    (0, True), (30, True), (30.0, True), ("30", True), (-720, True), (720, True), (-721, False), (721, False),
])
def test_f2_versatz_nur_in_ganzen_minuten(versatz, gut) -> None:
    w = _fenster({"bezug": "aufgang", "versatz": versatz}, {"bezug": "uhr", "zeit": "01:00"})
    fehler = profil_pruefen(_profil(wann=w), [])
    assert (fehler == []) is gut, fehler
    if not gut:
        assert len(fehler) == 1 and fehler[0].startswith("Beginn: Versatz")


@pytest.mark.parametrize("wann", ["immer", "fenster", ["immer"], 5, True])
def test_f3_wann_in_falscher_form_ist_ein_eingabefehler(wann) -> None:
    fehler = profil_pruefen(_profil(wann=wann), [])        # 0.1.55: AttributeError
    assert len(fehler) == 1 and fehler[0].startswith("Wann:"), fehler


def test_f3_wann_fehlt_oder_unbekannt() -> None:
    assert profil_pruefen(_profil(wann=None), []) == ["Wann: immer oder fenster"]
    assert profil_pruefen(_profil(wann={"typ": "nachts"}), []) == ["Wann: immer oder fenster"]
    assert profil_pruefen(_profil(wann={"typ": "immer"}), []) == []


async def test_f3_dienst_meldet_eingabefehler(hass: HomeAssistant) -> None:
    """Über den Dienst: verständliche Meldung statt „unbekannter Fehler“, nichts gespeichert."""
    entry = await _einrichten(hass, _db())
    with pytest.raises(ServiceValidationError, match="Wann: als Angabe mit typ"):
        await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {
            "name": "Falsch", "prio": 33, "wann": "immer", "ziele": ["sensor.x"]}}, blocking=True)
    with pytest.raises(ServiceValidationError, match="Versatz in ganzen Minuten"):
        await hass.services.async_call(DOMAIN, "profil_setzen", {"profil": {
            "name": "Falsch", "prio": 33, "ziele": ["sensor.x"],
            "wann": _fenster({"bezug": "aufgang", "versatz": 1.9}, {"bezug": "uhr", "zeit": "01:00"})}}, blocking=True)
    assert not any(p.name == "Falsch" for p in entry.runtime_data.schreiber.profile)


# ------------------------------------------------------------------ F4, F5: Warteschlange

async def test_f4_kopierte_paketdatei_wird_nicht_geliefert_und_bleibt_liegen(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    p = await ws.ablegen([_z("sensor.a", 0), _z("sensor.a", 5)])
    kopie = tmp_path / (p.dateiname[:-5] + " - Kopie.json")
    shutil.copy(tmp_path / p.dateiname, kopie)
    ws2 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    assert await ws2.laden() == 2, "nur das Original zählt"
    assert [q.id for q in ws2.pakete] == [p.id]
    assert ws2.unlesbar == [kopie.name] and ws2.unlesbar_groesse == kopie.stat().st_size
    await ws2.entfernen(ws2.pakete[0])                     # geliefert
    ws3 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    assert await ws3.laden() == 0, "0.1.55: die Kopie kam als Paket zurück (1 Paket, bei jedem Start erneut)"
    assert ws3.unlesbar == [kopie.name] and kopie.exists(), "gemeldet, nichts gelöscht"


async def test_f4_umbenannte_paketdatei_zurueckbenannt_wird_geliefert(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    p = await ws.ablegen([_z("sensor.a", 0)])
    (tmp_path / p.dateiname).rename(tmp_path / "kopie.json")
    ws2 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    assert await ws2.laden() == 0 and ws2.unlesbar == ["kopie.json"]
    (tmp_path / "kopie.json").rename(tmp_path / p.dateiname)
    assert await ws2.laden() == 1 and ws2.unlesbar == []
    await ws2.entfernen(ws2.pakete[0])
    assert list(tmp_path.iterdir()) == []


async def test_f5_zeit_ohne_zeitzone_bleibt_liegen_nachbar_wird_geladen(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    gut = await ws.ablegen([_z("sensor.a", 0)])
    for feld in ("zeile", "erstellt"):
        p = await ws.ablegen([_z("sensor.b", 0), _z("sensor.b", 9)])
        datei = tmp_path / p.dateiname
        d = json.loads(datei.read_text(encoding="utf-8"))
        if feld == "zeile":
            d["zeilen"][1][0] = d["zeilen"][1][0][:19]          # 2026-…T…:…:… ohne +00:00
        else:
            d["erstellt"] = d["erstellt"].split("+")[0]
        datei.write_text(json.dumps(d), encoding="utf-8")
    ws2 = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    assert await ws2.laden() == 1, "0.1.55: die Pakete ohne Zeitzone galten als lesbar"
    assert [q.id for q in ws2.pakete] == [gut.id]
    assert len(ws2.unlesbar) == 2 and all((tmp_path / n).exists() for n in ws2.unlesbar)
    # alles, was geladen ist, lässt sich mit Zeiten mit Zeitzone vergleichen (daran brach der Import ab)
    jetzt = datetime.now(UTC)
    assert all(z.zeit < jetzt for q in ws2.pakete for z in q.zeilen)


# ------------------------------------------------------------------ O1: Warteschlange begrenzen

class _Zaehlpaket:
    """Paket, das mitzählt, wie oft seine Größe gelesen wird (2 MiB, nur wichtige Zeilen: nichts zu kürzen)."""

    gelesen = 0
    stufe = 0
    zeilen = [Zeile(datetime(2026, 1, 1, tzinfo=UTC), "sensor.x", 1.0, None, None, None, "letzter", None, True)]

    @property
    def groesse(self) -> int:
        _Zaehlpaket.gelesen += 1
        return 2 ** 21


def _selbst(ws, mb: int = 100) -> SimpleNamespace:
    s = SimpleNamespace(warteschlange=ws, opt={OPT_WARTESCHLANGE_MB: mb}, _offen_paket=None, _lebend_gesichert=[],
                        _warteschlange_voll_gemeldet=True, stats={"verworfen_warteschlange": 0}, meldungen=[],
                        vergessen=[])
    s._fehler = s.meldungen.append
    s._attr_merker_vergessen = s.vergessen.extend
    s._verwerfen = len     # 0.1.61: hier zählt nur, was aus den Paketen fliegt (siehe test_ausfall_lang_0161)
    s._luecke_merken = lambda *_a: None
    s._warteschlange_verworfen_offen, s._warteschlange_verworfen_gemeldet = 0, None
    return s


async def _begrenzen_0155(self) -> None:
    """_warteschlange_begrenzen aus 0.1.55 (Summe über alle Pakete bei jedem Paket)."""
    grenze = int(self.opt.get(OPT_WARTESCHLANGE_MB, 100) or 100) * 1024 * 1024
    ws = self.warteschlange
    if ws.groesse <= grenze:
        self._warteschlange_voll_gemeldet = False
        return
    weg_gesamt = 0
    stufen = (
        lambda zs: ausduennen(zs, lambda z: z.wichtig, lambda z: (z.entity_id, z.zeit.replace(second=0, microsecond=0))),
        lambda zs: ([z for z in zs if z.wichtig], [z for z in zs if not z.wichtig]),
    )
    for stufe in stufen:
        for p in list(ws.pakete):
            if ws.groesse <= grenze:
                break
            if p is self._offen_paket:
                continue
            behalten, weg = stufe(p.zeilen)
            if not weg:
                continue
            await ws.ersetzen(p, behalten)
            weg_gesamt += len(weg)
            self._attr_merker_vergessen(weg)
        if ws.groesse <= grenze:
            break
    if weg_gesamt:
        self.stats["verworfen_warteschlange"] += weg_gesamt
        self._fehler("verworfen")
    if ws.groesse > grenze and not self._warteschlange_voll_gemeldet:
        self._warteschlange_voll_gemeldet = True
        self._fehler("voll")


async def test_o1_groessen_werden_nicht_mehr_je_paket_summiert(hass: HomeAssistant, tmp_path) -> None:
    ws = Warteschlange(hass, str(tmp_path), Zeile.aus_json)
    lesungen = {}
    for n in (100, 200, 400, 800):
        ws.pakete = [_Zaehlpaket() for _ in range(n)]
        _Zaehlpaket.gelesen = 0
        await Schreiber._warteschlange_begrenzen(_selbst(ws))
        lesungen[n] = _Zaehlpaket.gelesen
    assert all(k <= 4 * n for n, k in lesungen.items()), f"0.1.55: 2n² + 4n = 20.400 bis 1.283.200 – jetzt {lesungen}"
    _Zaehlpaket.gelesen = 0
    await _begrenzen_0155(_selbst(ws))
    assert _Zaehlpaket.gelesen == 2 * 800 * 800 + 4 * 800, "Gegenprobe: so viel las die alte Fassung"


@pytest.mark.parametrize("fall", range(6))
async def test_o1_gleiches_ergebnis_wie_vorher(hass: HomeAssistant, tmp_path, fall) -> None:
    """Echte Dateien, Grenze 1 MB: neue und alte Fassung kürzen dieselben Pakete auf dieselben Zeilen."""
    rnd = random.Random(100 + fall)
    basis = datetime(2026, 12, 1, tzinfo=UTC)

    def pakete() -> list[list[Zeile]]:
        aus = []
        for _ in range(rnd.randint(8, 12)):
            zs = []
            for _ in range(rnd.randint(2000, 4000)):
                wichtig = rnd.random() < (0.05, 0.5, 0.9)[fall % 3]
                zs.append(Zeile(basis + timedelta(seconds=rnd.randrange(7200)), f"sensor.e{rnd.randrange(12)}",
                                None if wichtig and rnd.random() < 0.5 else rnd.random(), None, None, None,
                                "mittel", "W", wichtig))
            zs.sort(key=lambda z: z.zeit)       # 0.1.66: wie im Betrieb. Für den Rest siehe test_reihenfolge_0166
            aus.append(zs)
        return aus

    daten = pakete()
    ergebnis = []
    for name, methode in (("neu", Schreiber._warteschlange_begrenzen), ("alt", _begrenzen_0155)):
        ordner = tmp_path / name
        ws = Warteschlange(hass, str(ordner), Zeile.aus_json)
        for zs in daten:
            await ws.ablegen(list(zs))
        s = _selbst(ws, mb=1)
        s._offen_paket = ws.pakete[-1] if fall % 2 else None
        vorher = ws.groesse
        assert vorher > 1024 * 1024, "die Testdaten müssen über der Grenze liegen"
        await methode(s)
        ergebnis.append(([[z.als_json() for z in p.zeilen] for p in ws.pakete], s.stats["verworfen_warteschlange"],
                         len(s.vergessen), s._warteschlange_voll_gemeldet, len(s.meldungen)))
        # was im Speicher steht, steht auch auf der Platte
        nach = Warteschlange(hass, str(ordner), Zeile.aus_json)
        await nach.laden()
        assert [[z.als_json() for z in p.zeilen] for p in nach.pakete] == ergebnis[-1][0]
        assert nach.groesse == ws.groesse <= vorher
    assert ergebnis[0] == ergebnis[1]
    if fall % 3 == 0:
        assert ergebnis[0][1] > 0, "bei 95 % Momentanwerten muss etwas verworfen worden sein"


# ------------------------------------------------------------------ O2: Abgleich beim Roh-Import

class _DB:
    """Kennt Rohzeilen je Nummer und protokolliert, was abgefragt wird."""

    def __init__(self, zeilen: dict[int, list[datetime]]) -> None:
        self.zeilen = zeilen
        self.abfragen: list[tuple[list[int], datetime, datetime]] = []

    async def roh_zeiten(self, nummern, von, bis):
        self.abfragen.append((sorted(nummern), von, bis))
        return [(nr, t) for nr in nummern for t in self.zeilen.get(nr, []) if von <= t < bis]


class _Schreiber:
    def __init__(self, register: dict, wartend: dict[str, list[datetime]]) -> None:
        self._register = register
        self.wartend = wartend
        self.abfragen: list[tuple[list[str], datetime, datetime]] = []

    def ausstehend(self, eids, von, bis):
        self.abfragen.append((sorted(eids), von, bis))
        return {e: {t for t in self.wartend.get(e, []) if von <= t < bis} for e in eids if e in self.wartend}


def _einleser(db: _DB, s: _Schreiber) -> SimpleNamespace:
    return SimpleNamespace(db=db, s=s, plan={"zaehler": {"schon_da": 0}})


async def _ohne_vorhandene_0155(self, zeilen: list, a: datetime, b: datetime) -> list:
    """_ohne_vorhandene aus 0.1.55 (eine Abfrage über die ganze Spanne für alle Entitäten)."""
    from custom_components.lzs.einlesen import _US, _us
    from custom_components.lzs.einlesen_logik import merken, schon_da
    eids = {z.entity_id for z in zeilen}
    reg = self.s._register
    nummern = {reg[e][0]: e for e in eids if e in reg}
    a = min(a, min(z.zeit for z in zeilen))
    b = max(b, max(z.zeit for z in zeilen) + _US)
    vorhanden: dict = {}
    if nummern:
        for nr, zeit in await self.db.roh_zeiten(list(nummern), a - _RAND, b + _RAND):
            merken(vorhanden.setdefault(nummern[nr], {}), _us(zeit))
    for e, zeiten in self.s.ausstehend(eids, a - _RAND, b + _RAND).items():
        for t in zeiten:
            merken(vorhanden.setdefault(e, {}), _us(t))
    aus = [z for z in zeilen if not schon_da(_us(z.zeit), vorhanden.get(z.entity_id, {}))]
    self.plan["zaehler"]["schon_da"] += len(zeilen) - len(aus)
    return aus


def _zl(eid: str, t: datetime) -> SimpleNamespace:
    return SimpleNamespace(entity_id=eid, zeit=t)


async def test_o2_nachtrag_weitet_die_abfrage_nur_fuer_seine_entitaet_aus() -> None:
    a = datetime(2026, 1, 1, 22, tzinfo=UTC)
    b = a + timedelta(hours=2)
    nachtrag = a - timedelta(days=5)
    register = {"sensor.a#f1g": (1,), "sensor.b": (2,), "sensor.c": (3,)}
    zeilen = [_zl("sensor.a#f1g", nachtrag), _zl("sensor.b", a + timedelta(minutes=5)), _zl("sensor.c", a + timedelta(hours=1))]
    db = _DB({1: [nachtrag], 3: [a + timedelta(hours=1, microseconds=300)]})
    s = _Schreiber(register, {})
    e = _einleser(db, s)
    rest = await Einleser._ohne_vorhandene(e, zeilen, a, b)
    assert [z.entity_id for z in rest] == ["sensor.b"], "Nachtrag und sensor.c sind schon da"
    assert e.plan["zaehler"]["schon_da"] == 2
    # alle drei nur im Fenster, der Nachtrag nur für seine eigene Nummer
    assert db.abfragen == [([1, 2, 3], a - _RAND, b + _RAND),
                           ([1], nachtrag - _RAND, nachtrag + timedelta(microseconds=1) + _RAND)]
    assert [x[0] for x in s.abfragen] == [["sensor.a#f1g", "sensor.b", "sensor.c"], ["sensor.a#f1g"]]
    # Gegenprobe: 0.1.55 fragte für alle drei über fünf Tage
    db2 = _DB(db.zeilen)
    await _ohne_vorhandene_0155(_einleser(db2, _Schreiber(register, {})), zeilen, a, b)
    assert len(db2.abfragen) == 1 and db2.abfragen[0][0] == [1, 2, 3]
    assert db2.abfragen[0][2] - db2.abfragen[0][1] > timedelta(days=5)


async def test_o2_ohne_nachtrag_eine_abfrage_wie_bisher() -> None:
    a = datetime(2026, 1, 1, 22, tzinfo=UTC)
    b = a + timedelta(hours=2)
    db = _DB({})
    s = _Schreiber({"sensor.a": (1,), "sensor.b": (2,)}, {})
    zeilen = [_zl("sensor.a", a), _zl("sensor.b", b - timedelta(microseconds=1)), _zl("sensor.neu", a + timedelta(minutes=1))]
    assert await Einleser._ohne_vorhandene(_einleser(db, s), zeilen, a, b) == zeilen
    assert db.abfragen == [([1, 2], a - _RAND, b + _RAND)] and len(s.abfragen) == 1


@pytest.mark.parametrize("seed", range(40))
async def test_o2_gleiches_ergebnis_wie_vorher(seed) -> None:
    """Zufall: vorhandene und wartende Zeilen im Fenster und weit davor/danach, Treffer innerhalb der
    Toleranz und knapp daneben – neue und alte Fassung lassen dieselben Zeilen übrig."""
    rnd = random.Random(seed)
    a = datetime(2026, 1, 1, 22, tzinfo=UTC)
    b = a + timedelta(hours=2)
    namen = [f"sensor.e{i}" for i in range(8)] + ["sensor.e1#f1g", "sensor.e2#f1g"]
    register = {n: (i + 1,) for i, n in enumerate(namen) if rnd.random() < 0.9}

    def zeit() -> datetime:
        if rnd.random() < 0.2:                                   # Nachtrag: bis 7 Tage davor, selten kurz danach
            return a - timedelta(seconds=rnd.randrange(1, 7 * 86400)) if rnd.random() < 0.85 else b + timedelta(seconds=rnd.randrange(600))
        return a + timedelta(microseconds=rnd.randrange(7_200_000_000))

    zeilen = [_zl(rnd.choice(namen), zeit()) for _ in range(rnd.randint(1, 120))]
    in_db: dict[int, list[datetime]] = {}
    wartend: dict[str, list[datetime]] = {}
    for z in zeilen:
        r = rnd.random()
        versatz = timedelta(microseconds=rnd.choice((0, 0, 300, -700, 999, 1500, -2500, 40_000)))
        if r < 0.3 and z.entity_id in register:
            in_db.setdefault(register[z.entity_id][0], []).append(z.zeit + versatz)
        elif r < 0.45:
            wartend.setdefault(z.entity_id, []).append(z.zeit + versatz)
    # dazu Fremdes, das nichts treffen darf
    for n in namen[:4]:
        if n in register:
            in_db.setdefault(register[n][0], []).append(a - timedelta(days=3, seconds=rnd.randrange(1000)))
    neu = _einleser(_DB(in_db), _Schreiber(register, wartend))
    alt = _einleser(_DB(in_db), _Schreiber(register, wartend))
    r_neu = await Einleser._ohne_vorhandene(neu, list(zeilen), a, b)
    r_alt = await _ohne_vorhandene_0155(alt, list(zeilen), a, b)
    assert [(z.entity_id, z.zeit) for z in r_neu] == [(z.entity_id, z.zeit) for z in r_alt]
    assert neu.plan == alt.plan
    # die Abfrage für alle Nummern bleibt im Fenster
    assert neu.db.abfragen == [] or neu.db.abfragen[0][1:] == (a - _RAND, b + _RAND) or not register
    assert all(len(nr) == 1 for nr, _v, _b in neu.db.abfragen[1:])


# ------------------------------------------------------------------ T1: Kodierung im Test der Notfall-Seite

@pytest.mark.skipif(shutil.which("node") is None, reason="node fehlt")
def test_t1_ausgabe_von_node_wird_als_utf8_gelesen() -> None:
    """Unter Windows (cp1252) las tests/test_notfall_seite.py die Ausgabe von node in der Kodierung des
    Systems: aus „–“ wurde „â€““, ein Test scheiterte. Hier nachgestellt mit denselben Bytes."""
    import pathlib
    import re
    import subprocess

    import test_notfall_seite as t
    assert t._js("[zahl(null)]") == ["–"]
    roh = subprocess.run(["node", "-e", "console.log(JSON.stringify(['\\u2013']))"], capture_output=True, timeout=30).stdout
    assert json.loads(roh.decode("utf-8")) == ["–"]
    assert json.loads(roh.decode("cp1252")) == ["â€“"], "so kam es unter Windows an"
    quelle = pathlib.Path(t.__file__).read_text(encoding="utf-8")
    aufrufe = re.findall(r"subprocess\.run\(.*?timeout=\d+\)", quelle, re.S)
    assert len(aufrufe) == 4 and all('encoding="utf-8"' in a for a in aufrufe)
