"""0.1.61: lange Ausfälle, volle Platte und unerwartete Fehler (Prüfung 23.12.2026).

Lücke      Wurden Momentanwerte verworfen (Puffer oder Warteschlange voll), galt ihre Zeit danach trotzdem als
           „lückenlos da“: werte() zeigte eine gerade Linie statt einer Lücke, und ein selten wechselnder Sensor
           stand bis zu seiner nächsten Änderung auf dem Stand von vor der Lücke.
Platte     Ließ sich die Datei eines gelieferten Pakets nicht löschen (oder eine ausstehende Sicherung nicht
           schreiben), ging dasselbe Paket endlos raus, und neue Werte kamen nie an.
Takt       Eine nirgends vorgesehene Ausnahme brach den Takt alle 5 s ab, ohne Wartezeit, Zähler und Versiegeln.
Dass werte() die Lücke dann auch zeigt, prüft tests_extern/e2e/test_e2e_lange_ausfaelle.py mit echter Datenbank.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import errno
import logging
import random
from unittest.mock import patch

import asyncpg
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs import warteschlange as ws_modul
from custom_components.lzs.const import LUECKE_ABSTAND_S
from custom_components.lzs.logik import ohne_spannen, spanne_aufnehmen
from custom_components.lzs.schreiber import Zeile

from test_integration import ALLE_ATTRIBUTE, FalscheDB, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_lebenszeichen_0135 import _mit_lebenszeichen
from test_warteschlange_0131 import _ausfall_lang, _dateien

T0 = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)


def _t(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def _zeile(eid: str, s: float, wert: float | None = 1.0, wichtig: bool = False, attr: bytes | None = None) -> Zeile:
    return Zeile(_t(s), eid, wert, None, attr, '{"a":1}' if attr else None, "mittel", "W", wichtig)


# --------------------------------------------------------------------- Zeitspannen

def test_spannen_nachbarn_werden_eine() -> None:
    fuenf = timedelta(seconds=LUECKE_ABSTAND_S)
    sp = spanne_aufnehmen([], _t(0), _t(55), fuenf)
    sp = spanne_aufnehmen(sp, _t(60), _t(118), fuenf)        # nächstes Paket: eine Lücke, nicht zwei kurze
    assert sp == [(_t(0), _t(118))]
    sp = spanne_aufnehmen(sp, _t(5000), _t(5010), fuenf)
    assert sp == [(_t(0), _t(118)), (_t(5000), _t(5010))]
    sp = spanne_aufnehmen(sp, _t(300), _t(4800), fuenf)      # schließt beide zusammen
    assert sp == [(_t(0), _t(5010))]


def test_spannen_herausnehmen() -> None:
    assert ohne_spannen(_t(0), _t(100), []) == [(_t(0), _t(100))]
    assert ohne_spannen(_t(0), _t(100), [(_t(20), _t(30)), (_t(50), _t(60))]) == [
        (_t(0), _t(20)), (_t(30), _t(50)), (_t(60), _t(100))]
    assert ohne_spannen(_t(0), _t(100), [(_t(-50), _t(30))]) == [(_t(30), _t(100))]   # ragt links hinaus
    assert ohne_spannen(_t(0), _t(100), [(_t(90), _t(200))]) == [(_t(0), _t(90))]     # ragt rechts hinaus
    assert ohne_spannen(_t(0), _t(100), [(_t(-1), _t(101))]) == []
    assert ohne_spannen(_t(0), _t(100), [(_t(-9), _t(-1)), (_t(200), _t(300))]) == [(_t(0), _t(100))]


@pytest.mark.parametrize("saat", range(40))
def test_spannen_zufall(saat: int) -> None:
    """Jeder Augenblick ist entweder in einer Spanne oder im Rest, nie beides; Aufgenommenes geht nie verloren."""
    r = random.Random(saat)
    abstand = r.choice([0, 3, 10])
    sp, roh = [], []
    for _ in range(r.randint(0, 8)):
        a = r.randint(0, 200)
        b = a + r.randint(0, 30)
        sp = spanne_aufnehmen(sp, _t(a), _t(b), timedelta(seconds=abstand))
        roh.append((_t(a), _t(b)))
        assert all((y[0] - x[1]).total_seconds() > abstand for x, y in zip(sp, sp[1:]))
        assert all(any(x <= a_ and b_ <= y for x, y in sp) for a_, b_ in roh)
    von, bis = sorted((r.randint(0, 230), r.randint(0, 230)))
    rest = ohne_spannen(_t(von), _t(bis), sp)
    for halb in range(von * 2, bis * 2):
        p = _t(halb / 2 + 0.25)
        assert any(x < p < y for x, y in rest) != any(x < p < y for x, y in sp)


# --------------------------------------------------------------------- Lücke statt gerader Linie

async def _langer_ausfall(hass, entry, db, freezer, minuten: int, je_minute: int = 6000,
                          sensoren: int = 3000) -> None:
    """Jede Minute ein Paket; die Zeilen gehen direkt in den Puffer (schneller als über Zustände)."""
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.start", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    for m in range(minuten):
        freezer.tick(timedelta(seconds=60))
        jetzt = dt_util.utcnow()
        for i in range(je_minute):
            s.puffer.append(Zeile(jetzt - timedelta(seconds=60 - i * 60 / je_minute), f"sensor.m{i % sensoren}", float(m),
                                  None, None, None, "mittel", "W", False))
        s.puffer.append(Zeile(jetzt, "sensor.zaehler", float(m), None, None, None, "letzter", "kWh", True))
        if m == 1:
            # wechselt nur einmal, und zwar in dem Teil, der später verworfen wird
            s.puffer.append(Zeile(jetzt, "sensor.selten", 77.0, None, None, None, "mittel", None, False))
        await _liefern(hass, entry)


async def test_verworfene_zeit_bleibt_luecke_und_stand_kommt_an(hass: HomeAssistant, db: FalscheDB, freezer,
                                                                 caplog) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, warteschlange_mb=2)
    s = entry.runtime_data.schreiber
    freezer.tick(timedelta(seconds=5))
    await _liefern(hass, entry)
    ende_vorher = lz[-1][1]
    s.puffer.append(Zeile(dt_util.utcnow(), "sensor.selten", 55.0, None, None, None, "mittel", None, False))
    await _liefern(hass, entry)
    beginn = dt_util.utcnow()
    caplog.clear()
    await _langer_ausfall(hass, entry, db, freezer, 14)
    assert s.stats["verworfen_warteschlange"] > 10_000 and s.warteschlange.groesse <= 2 * 1024 * 1024
    voll = [r for r in caplog.records if "Momentanwerte verworfen" in r.getMessage()]
    assert len(voll) == 1, "vorher einmal je Minute"
    spannen = list(s._verworfen_zeiten)
    assert len(spannen) == 1, "die Pakete grenzen aneinander: eine Lücke"
    von, bis = spannen[0]
    assert (bis - von) > timedelta(minutes=5)
    n_lz = len(lz)
    db.ausfall = False
    for _ in range(4):
        await _liefern(hass, entry)
    assert s.puffer_laenge == 0 and not s._verworfen_stand
    # das Lebenszeichen deckt alles ab, nur nicht die verworfene Zeit
    neu = lz[n_lz:]
    assert neu == ohne_spannen(ende_vorher, dt_util.utcnow(), spannen) and neu[-1][0] == bis
    assert not any(a < bis and b > von for a, b in neu)
    # der Zählerstand jeder Minute ist da, ebenso der letzte Stand der selten wechselnden Entität
    assert [w[0] for w in db.werte("sensor.zaehler")] == [float(m) for m in range(14)]
    assert [w[0] for w in db.werte("sensor.selten")] == [55.0, 77.0]
    # je Momentanwert-Sensor genau ein Wert aus der Lücke: der letzte
    nr = db.nr("sensor.m7")
    in_luecke = [r for r in db.messung if r[1] == nr and von <= r[0] <= bis]
    assert len(in_luecke) == 1 and in_luecke[0][0] > bis - timedelta(seconds=61)
    assert len({(r[0], r[1]) for r in db.messung}) == len(db.messung), "nichts doppelt"
    # Bilanz: geschrieben + verloren = erfasst
    erfasst = 1 + 1 + 14 * 6000 + 14 + 1
    assert len(db.messung) + s.stats["verworfen_warteschlange"] == erfasst
    ende = [r.getMessage() for r in caplog.records if "Nach dem Ausfall wieder vollständig" in r.getMessage()]
    assert len(ende) == 1 and f"{dt_util.as_local(von):%H:%M}" in ende[0]
    assert beginn.replace(second=0, microsecond=0) <= von, "die ältesten Werte des Ausfalls zuerst"   # 0.1.63: ab Minutenbeginn
    # danach läuft es normal weiter: keine alte Lücke, keine zweite Meldung
    assert s._verworfen_zeiten == []
    freezer.tick(timedelta(seconds=61))
    await _liefern(hass, entry)
    assert lz[-1][0] == neu[-1][1] and len(lz) == n_lz + len(neu) + 1


async def test_puffer_voll_ohne_platte(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Platte und db-server weg: Der Puffer läuft über – dieselben Regeln wie bei der Warteschlange."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, puffer_max=100)
    s = entry.runtime_data.schreiber
    freezer.tick(timedelta(seconds=5))
    await _liefern(hass, entry)
    ende_vorher = lz[-1][1]
    db.ausfall = True
    hass.states.async_set("sensor.selten", "77")
    await hass.async_block_till_done()
    erster = dt_util.utcnow()

    async def platte_weg(*_a, **_k):
        raise OSError(errno.EROFS, "Read-only file system")

    with patch.object(s.warteschlange, "ablegen", platte_weg):
        for i in range(400):
            freezer.tick(timedelta(seconds=5))
            hass.states.async_set("sensor.oft", str(i))
            await hass.async_block_till_done()
    # 401 Zeilen erfasst: 100 im Puffer, je Sensor höchstens eine als letzter Stand, der Rest ist verloren
    assert len(s.puffer) == 100 and 1 <= len(s._verworfen_stand) <= 2
    assert s.stats["verworfen_puffer"] == 401 - s.puffer_laenge
    assert "sensor.selten" in {*s._verworfen_stand, *(z.entity_id for z in s.puffer)}
    (von, bis), = s._verworfen_zeiten
    assert von == erster and timedelta(seconds=5 * 295) <= (bis - von) <= timedelta(seconds=5 * 305)
    db.ausfall = False
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.werte("sensor.selten") == [(77.0, None)]
    oft = sorted(w[0] for w in db.werte("sensor.oft"))
    assert oft == [float(i) for i in range(400 - len(oft), 400)] and 99 <= len(oft) <= 101   # die jüngsten, lückenlos
    assert lz[1:] == ohne_spannen(ende_vorher, dt_util.utcnow(), [(von, bis)]) and lz[-1][0] == bis
    assert len({(r[0], r[1]) for r in db.messung}) == len(db.messung)


async def test_kurze_luecke_nur_ausgeduennt_bleibt_ohne_loch(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Stufe 1 (ein Wert je Minute bleibt) ist keine Lücke."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, warteschlange_mb=2)
    s = entry.runtime_data.schreiber
    freezer.tick(timedelta(seconds=5))
    await _liefern(hass, entry)
    ende_vorher = lz[-1][1]
    await _langer_ausfall(hass, entry, db, freezer, 4, sensoren=50)
    assert s.stats["verworfen_warteschlange"] > 0 and s._verworfen_zeiten == [] and not s._verworfen_stand
    db.ausfall = False
    for _ in range(3):
        await _liefern(hass, entry)
    assert lz[-1][0] == ende_vorher


async def test_lebenszeichen_bricht_zwischen_zwei_stuecken_ab(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    freezer.tick(timedelta(seconds=5))
    await _liefern(hass, entry)
    start = s._lebend_bis
    freezer.tick(timedelta(minutes=60))
    s._luecke_merken(start + timedelta(minutes=10), start + timedelta(minutes=20))
    s._luecke_merken(start + timedelta(minutes=30), start + timedelta(minutes=40))
    gut, n = db.lebenszeichen, 0

    async def zweites_scheitert(von, bis):
        nonlocal n
        n += 1
        if n == 2:
            raise ConnectionError("weg")
        await gut(von, bis)

    db.lebenszeichen = zweites_scheitert
    await _liefern(hass, entry)
    assert s._lebend_bis == start + timedelta(minutes=10) and len(s._verworfen_zeiten) == 2
    await _liefern(hass, entry)
    m = [((a - start).total_seconds() / 60, (b - start).total_seconds() / 60) for a, b in lz[1:]]
    assert m == [(0, 10), (20, 30), (40, 60)] and s._verworfen_zeiten == []


async def test_stand_verworfener_werte_uebersteht_den_neustart(hass: HomeAssistant, db: FalscheDB) -> None:
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db, puffer_max=2, attribute_muster=ALLE_ATTRIBUTE)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    for eid, wert in (("sensor.a", "1"), ("sensor.b", "2"), ("sensor.c", "3"), ("sensor.d", "4")):
        hass.states.async_set(eid, wert, {"farbe": "rot"})
    await hass.async_block_till_done()
    assert set(s._verworfen_stand) == {"sensor.a", "sensor.b"} and s.puffer_laenge == 4
    with patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    db.ausfall = False
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    for _ in range(2):
        await _liefern(hass, entry)
    for eid, wert in (("sensor.a", 1.0), ("sensor.b", 2.0), ("sensor.c", 3.0), ("sensor.d", 4.0)):
        assert db.werte(eid) == [(wert, None)], eid


def test_attributsatz_wandert_auf_den_letzten_stand() -> None:
    from custom_components.lzs.schreiber_ereignisse import EreignisTeil

    class Teil(EreignisTeil):
        def __init__(self) -> None:
            self._verworfen_stand, self._letzter_attr = {}, {}

        def _luecke_merken(self, von, bis) -> bool:
            return False

    s = Teil()
    assert s._verwerfen([]) == 0
    assert s._verwerfen([_zeile("sensor.x", 0, attr=b"alt"), _zeile("sensor.x", 5, 2.0, attr=b"neu"), _zeile("sensor.x", 9, 3.0)]) == 2
    z = s._verworfen_stand["sensor.x"]
    assert (z.wert_num, z.attr_hash) == (3.0, b"neu")
    assert s._verwerfen([_zeile("sensor.x", 7, 9.0)]) == 1                    # älter als der gemerkte Stand
    assert s._verworfen_stand["sensor.x"] is z

    # 0.1.64: Zwischen der verworfenen und der nächsten verworfenen Zeile liegt eine mit eigenem Satz, die schon unterwegs ist
    # (Zufallstest, Saat 1147). Jede Zeile weiß, wo ihr Satz steht.
    for ab, soll in ((_t(0), b"alt"), (_t(5), None)):
        s = Teil()
        s._letzter_attr["sensor.x"] = (b"ganz neu", _t(20).date(), _t(20))    # der neueste Satz sagt darüber nichts
        s._verwerfen([_zeile("sensor.x", 0, attr=b"alt")])
        spaeter = _zeile("sensor.x", 9, 3.0)
        spaeter.attr_ab = ab
        s._verwerfen([spaeter])
        assert s._verworfen_stand["sensor.x"] is spaeter and spaeter.attr_hash == soll
        naechste = _zeile("sensor.x", 10, 4.0)       # hängt am selben Satz, der inzwischen eine Zeile weiter steht
        naechste.attr_ab = ab
        s._verwerfen([naechste])
        assert s._verworfen_stand["sensor.x"] is naechste and naechste.attr_hash == soll
    # Fällt die Zeile mit dem Satz später doch noch weg (Warteschlange voll), wandert er auf den gemerkten Stand
    s._verwerfen([_zeile("sensor.x", 4, 1.0, attr=b"fremd"), _zeile("sensor.x", 5, 2.0, attr=b"unterwegs")])
    assert s._verworfen_stand["sensor.x"] is naechste and naechste.attr_hash == b"unterwegs"
    # Aus einer Datei gelesene Zeilen wissen es nicht: Dort hilft nur der zuletzt gesendete Satz
    s = Teil()
    s._letzter_attr["sensor.x"] = (b"unterwegs", _t(5).date(), _t(5))
    s._verwerfen([_zeile("sensor.x", 0, attr=b"alt"), _zeile("sensor.x", 9, 3.0)])
    assert s._verworfen_stand["sensor.x"].attr_hash is None


async def test_zu_alte_werte_sind_auch_eine_luecke(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Ausfall über 8 Tage: Der älteste Teil liegt nur in der Quarantäne – Lücke statt gerader Linie, und der
    heutige Stand wird mit der DB abgeglichen."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.sollwert", "55")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.ausfall = True
    freezer.tick(timedelta(hours=1))
    hass.states.async_set("sensor.sollwert", "77")
    await hass.async_block_till_done()
    aenderung = hass.states.get("sensor.sollwert").last_updated
    await _liefern(hass, entry)
    freezer.tick(timedelta(days=9))
    hass.states.async_set("sensor.anders", "1")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.ausfall = False
    for _ in range(4):
        await _liefern(hass, entry)
    assert s.quarantaene_zeilen == 1
    assert not any(a < aenderung < b for a, b in lz), "die Zeit der Quarantäne ist nicht „lückenlos da“"
    assert [w[0] for w in db.werte("sensor.sollwert")] == [55.0, 77.0], "Stand von heute, mit dem Zeitpunkt von heute"


# --------------------------------------------------------------------- Platte

@pytest.mark.parametrize("rest", ["fehlt noch", "liegt schon dort"])
async def test_nach_einem_neustart_ist_mehr_zu_alt(hass: HomeAssistant, db: FalscheDB, freezer, rest: str) -> None:
    """0.1.65: Die Grenze von acht Tagen läuft mitten durch ein Paket, der alte Teil kommt in die Quarantäne. Dann startet HA neu, und inzwischen
    ist das ganze Paket zu alt. Vorher fehlte der zweite Teil danach überall: Das Paket galt als schon einsortiert."""
    freezer.move_to(T0)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.zaehler", "99", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
    hass.states.async_set("sensor.m", "499", {"unit_of_measurement": "W", "state_class": "measurement"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    db.ausfall = True
    for i in range(6):                                    # ein Paket mit sechs Werten in einer Minute
        freezer.tick(12)
        hass.states.async_set("sensor.zaehler", str(100 + i), {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
        hass.states.async_set("sensor.m", str(500 + i), {"unit_of_measurement": "W", "state_class": "measurement"})
    await hass.async_block_till_done()
    paket, s.puffer = s.puffer, []
    await s.warteschlange.ablegen(paket)
    p = s.warteschlange.pakete[0]
    zeilen = [(z.zeit, z.wert_num) for z in p.zeilen]
    assert len(zeilen) == 12

    def quarantaene(s) -> list:
        return sorted((d[0], d[2]) for q in s.quarantaene for d in q.datensaetze)

    freezer.move_to(T0 + timedelta(days=8, seconds=40))
    assert await s._paket_bilden(p)
    erst = quarantaene(s)
    assert 0 < len(erst) < len(zeilen) and len(erst) + s.offen.zeilen == len(zeilen)
    assert await s._paket_bilden(p) and quarantaene(s) == erst, "zur selben Zeit noch einmal: nichts doppelt"
    if rest == "liegt schon dort":                        # der Rest wurde im selben Lauf zu alt, HA brach ab, bevor die Datei des Pakets weg war
        offen, s.offen, s._offen_paket = s.offen, None, None
        await s._in_quarantaene(offen)
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(600)
    db.ausfall = False
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    s = entry.runtime_data.schreiber
    assert quarantaene(s) == sorted(zeilen), "jeder Wert liegt genau einmal in der Quarantäne"
    assert len(s.quarantaene) == 2 and not s.warteschlange.pakete
    assert all({d[1] for d in q.datensaetze} <= set(q.namen) for q in s.quarantaene)


def _nur_lesbar(_pfad: str) -> None:
    raise OSError(errno.EROFS, "Read-only file system")


async def test_datei_nicht_loeschbar_haelt_nichts_auf(hass: HomeAssistant, db: FalscheDB, freezer, caplog) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _ausfall_lang(hass, entry, db)
    s._zuletzt_versiegelt -= timedelta(seconds=61)
    hass.states.async_set("sensor.b", "5")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert len(_dateien(s)) == 2
    db.ausfall = False
    vorher = db.liefer_aufrufe
    with patch.object(ws_modul, "_loeschen", _nur_lesbar):
        for i in range(5):
            hass.states.async_set("sensor.live", str(i))
            await hass.async_block_till_done()
            await _liefern(hass, entry)
        assert [w[0] for w in db.werte("sensor.a")] == [1.0, 2.0] and db.werte("sensor.b") == [(5.0, None)]
        assert [w[0] for w in db.werte("sensor.live")] == [0.0, 1.0, 2.0, 3.0, 4.0], "neue Werte kommen an"
        # 2 Pakete im ersten Takt, danach 4 Lieferungen mit den neuen Werten (0 und 1 zusammen)
        assert db.liefer_aufrufe - vorher == 2 + 4, "jedes Paket genau einmal"
        assert s.warteschlange.pakete == [] and s.puffer_laenge == 0
        assert len(s.warteschlange.zu_loeschen) == 2 == len(_dateien(s))
    assert sum("nicht löschbar" in r.getMessage() for r in caplog.records) == 1
    await _liefern(hass, entry)
    assert len(_dateien(s)) == 2                       # nicht in jedem Takt
    freezer.tick(timedelta(seconds=61))
    await _liefern(hass, entry)                        # Platte wieder in Ordnung
    assert _dateien(s) == [] and s.warteschlange.zu_loeschen == []


async def test_sicherung_scheitert_pakete_laufen_trotzdem(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Steht eine Sicherung noch aus, bleibt die Datei liegen – geliefert wird das Paket trotzdem nur einmal."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _ausfall_lang(hass, entry, db)
    db.ausfall = False
    s._sicherung_offen = True
    s._nur_in_datei = {p.id for p in s.warteschlange.pakete}     # 0.1.63: ein Teil davon liegt ungesichert in der Quarantäne
    vorher = db.liefer_aufrufe

    async def voll(_daten):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(s._store, "async_save", voll):
        for i in range(4):
            freezer.tick(timedelta(seconds=61))
            hass.states.async_set("sensor.live", str(i))
            await hass.async_block_till_done()
            await _liefern(hass, entry)
        assert [w[0] for w in db.werte("sensor.live")] == [0.0, 1.0, 2.0, 3.0]
        assert db.liefer_aufrufe - vorher == 1 + 4 and s.warteschlange.pakete == []
        assert len(_dateien(s)) == 1, "erst löschen, wenn die Sicherung steht"
    n = len(db.messung)
    # Absturz jetzt: Das Paket kommt wieder, der db-server erkennt es an der ID
    pakete = await s.warteschlange.laden()
    assert pakete == 3
    freezer.tick(timedelta(seconds=61))
    for _ in range(2):
        await _liefern(hass, entry)
        freezer.tick(timedelta(seconds=61))
    assert len(db.messung) == n and _dateien(s) == []


async def test_kuerzen_scheitert_und_wird_wiederholt(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    entry = await _einrichten(hass, db, warteschlange_mb=2)
    s = entry.runtime_data.schreiber

    async def voll(*_a):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(s.warteschlange, "ersetzen", voll):
        await _langer_ausfall(hass, entry, db, freezer, 5)          # wirft nicht mehr aus dem Takt heraus
    assert "nicht auf die Grenze gekürzt" in " ".join(s.fehler_log) and s.stats["verworfen_warteschlange"] == 0
    assert s.warteschlange.zeilen == 5 * 6001 + 2                   # nichts verloren, nur zu groß
    freezer.tick(timedelta(seconds=61))
    s.puffer.append(Zeile(dt_util.utcnow(), "sensor.x", 1.0, None, None, None, "mittel", None, False))
    await _liefern(hass, entry)
    assert s.warteschlange.groesse <= 2 * 1024 * 1024


async def test_gekuerzte_pakete_werden_uebersprungen(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Bei voller Warteschlange ging jede Minute wieder jede Zeile aller Pakete durch die Hauptschleife."""
    entry = await _einrichten(hass, db, warteschlange_mb=2)
    s = entry.runtime_data.schreiber
    await _langer_ausfall(hass, entry, db, freezer, 12)
    stufen = [p.stufe for p in s.warteschlange.pakete]
    assert stufen == sorted(stufen, reverse=True) and stufen[0] == 2, stufen     # älteste am weitesten gekürzt
    gelesen = []
    from custom_components.lzs import schreiber_sicherung
    echt = schreiber_sicherung.ausduennen
    with patch.object(schreiber_sicherung, "ausduennen", lambda zs, *a: gelesen.append(len(zs)) or echt(zs, *a)):
        await _langer_ausfall(hass, entry, db, freezer, 1)
    assert len(gelesen) <= 2, "nur noch, was neu dazugekommen ist"
    # nach einem Neustart ist die Stufe unbekannt: einmal neu festgestellt, am Inhalt ändert sich nichts
    zeilen = s.warteschlange.zeilen
    assert await s.warteschlange.laden() == zeilen and {p.stufe for p in s.warteschlange.pakete} == {0}


# --------------------------------------------------------------------- Takt

async def test_unerwarteter_fehler_zaehlt_und_wird_versiegelt(hass: HomeAssistant, db: FalscheDB, caplog) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    caplog.set_level(logging.WARNING)
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()

    async def kaputt(*_a, **_k):
        raise RuntimeError("damit rechnet niemand")

    with patch.object(s, "_lieferung_bilden", kaputt):
        await _liefern(hass, entry)
        assert s.stats["schreibfehler"] == 1 and "damit rechnet niemand" in s.stats["letzter_fehler"]
        assert s._naechster_versuch > dt_util.utcnow()              # Wartezeit wie bei jedem Fehler
        s._zuletzt_versiegelt -= timedelta(seconds=61)
        await _liefern(hass, entry)
        assert len(s.warteschlange.pakete) == 1 and s.puffer == []  # auf der Platte statt nur im Speicher
    assert sum(r.exc_info is not None for r in caplog.records) == 1, "Traceback einmal, nicht alle 5 s"
    await _liefern(hass, entry)
    assert db.werte("sensor.a") == [(1.0, None)] and s._fehler_in_folge == 0


# --------------------------------------------------------------------- Art während eines Ausfalls geändert

async def test_art_wird_nachgeholt(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    from custom_components.lzs.const import OPT_ART_LETZTER
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.wind", "350", {"unit_of_measurement": "km/h"})
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert db.register["sensor.wind"][1] == "mittel"
    db.art_ausfall = True
    await s.optionen_anwenden({**s.opt, OPT_ART_LETZTER: ["sensor.wind"]})
    assert db.register["sensor.wind"][1] == "mittel" and s._art_offen
    db.art_ausfall = False
    await _liefern(hass, entry)
    assert db.register["sensor.wind"][1] == "mittel", "erst nach der Wartezeit"
    freezer.tick(timedelta(minutes=11))
    await _liefern(hass, entry)
    assert db.register["sensor.wind"][1] == "letzter" and not s._art_offen
    n = len(db.art_gesetzt)
    freezer.tick(timedelta(minutes=11))
    await _liefern(hass, entry)
    assert len(db.art_gesetzt) == n


# --------------------------------------------------------------------- Rückkehr des db-servers

async def test_kurze_rueckkehr_verlaengert_die_zeit_im_speicher_nicht(hass: HomeAssistant, db: FalscheDB, freezer) -> None:
    """Kommt der db-server mitten im Ausfall kurz wieder und nimmt nur eine Lieferung an, begann die Minute bis zum
    Versiegeln neu: Werte lagen bis zu zwei Minuten nur im Speicher, ein Absturz von HA verlor sie (gefunden mit
    SIGKILL-Versuchen, bis 124 s statt rund 65 s)."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set("sensor.a", "0")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    echt = db.liefern

    async def nur_eine(lief):
        r = await echt(lief)
        db.ausfall = True
        return r

    db.ausfall = True
    aeltester = []
    for n in range(80):
        freezer.tick(timedelta(seconds=5))
        hass.states.async_set("sensor.a", str(n + 1))
        await hass.async_block_till_done()
        if n in (11, 30, 41):
            db.ausfall, db.liefern = False, nur_eine
        await _liefern(hass, entry)
        im_speicher = [z.zeit for z in s.puffer]
        if s.offen is not None and s._offen_paket is None and not s._ist_nachlieferung(s.offen):
            im_speicher += [d[0] for d in s.offen.datensaetze]
        aeltester.append(max(((dt_util.utcnow() - z).total_seconds() for z in im_speicher), default=0))
    assert 50 <= max(aeltester) <= 65, aeltester
    db.ausfall, db.liefern = False, echt
    for _ in range(4):
        await _liefern(hass, entry)
    assert sorted(w[0] for w in db.werte("sensor.a")) == [float(n) for n in range(81)], "nichts fehlt, nichts doppelt"


async def test_nach_langem_ausfall_geht_es_innerhalb_einer_minute_weiter(hass: HomeAssistant, db: FalscheDB) -> None:
    """Vorher wuchs die Wartezeit auch bei „nicht erreichbar“ auf 5 Minuten."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    wartezeiten = []
    for _ in range(12):
        await _liefern(hass, entry)
        wartezeiten.append(round((s._naechster_versuch - dt_util.utcnow()).total_seconds()))
    assert wartezeiten[:4] == [5, 10, 20, 40] and set(wartezeiten[4:]) == {60}


@pytest.mark.parametrize(("fehler", "nur_weg"), [
    (ConnectionRefusedError("weg"), True), (TimeoutError("antwortet nicht"), True), (OSError(113, "No route"), True),
    (asyncpg.exceptions.CannotConnectNowError("startet"), True), (asyncpg.exceptions.AdminShutdownError("Neustart"), True),
    (asyncpg.exceptions.InterfaceError("connection is closed"), True),
    (asyncpg.exceptions.ConnectionDoesNotExistError("abgerissen"), True),
    (asyncpg.exceptions.DataError("ungültig"), False), (asyncpg.exceptions.InsufficientPrivilegeError("Rechte"), False),
    (asyncpg.exceptions.DiskFullError("voll"), False), (RuntimeError("?"), False)])
def test_nur_die_verbindung(fehler, nur_weg) -> None:
    from custom_components.lzs.db import ist_verbindungsfehler
    assert ist_verbindungsfehler(fehler) is nur_weg
