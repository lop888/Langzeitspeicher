"""0.1.66: Ein Paket behält seine UUID, was die Platte auch meldet (Prüfbericht zu 0.1.65, W01 und W02).

Der db-server erkennt eine Lieferung an ihrer UUID. Liegen dieselben Zeilen unter zwei UUIDs auf der Platte, stehen sie danach
doppelt in der Datenbank. Darum scheitert hier jeder Schritt beim Schreiben eines Pakets, vor, bei und nach dem Umbenennen, und
danach geht es weiter wie im Leben: Wiederholung, Absturz mit Neustart, Beenden, Nachlieferung.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import errno
import json
import os
from pathlib import Path
import threading
from unittest.mock import patch
import uuid

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs import warteschlange as ws
from custom_components.lzs.const import FESTSCHREIBEN_VERSUCHE, VERSIEGELN_S
from custom_components.lzs.schreiber_zeile import Zeile, _rest_id

from platte_fehler import DABEI, DANACH, GROESSE_DANACH, VORHER, platte
from test_queue_nachtest_0141 import boot, factory, nums, row, seed, tick  # noqa: F401  (Fixture)

SEK = timedelta(seconds=1)
ALLE = [*VORHER, *DABEI, *DANACH]


def _z(vor: float = 5, wert: float = 1.0) -> Zeile:
    return Zeile(dt_util.utcnow() - vor * SEK, "sensor.a", wert, None, None, None, "mittel", None)


def _w(hass, ordner) -> ws.Warteschlange:
    return ws.Warteschlange(hass, str(ordner), Zeile.aus_json_geprueft)


def _dateien(ordner) -> dict[str, list[float]]:
    """UUID -> Werte aller Paketdateien. Halbe Dateien darf es nicht geben."""
    aus: dict[str, list[float]] = {}
    for f in sorted(Path(ordner).iterdir()) if Path(ordner).is_dir() else ():
        assert f.suffix == ".json", f"liegen geblieben: {f.name}"
        d = json.loads(f.read_text(encoding="utf-8"))
        assert d["id"] not in aus
        aus[d["id"]] = [z[2] for z in d["zeilen"]]
    return aus


# ------------------------------------------------------------------ Eine Datei schreiben

@pytest.mark.parametrize("vorher", ["alt", None])
@pytest.mark.parametrize("schritt", ALLE)
def test_schreiben_drei_ausgaenge(tmp_path: Path, caplog, schritt: str, vorher) -> None:
    pfad = tmp_path / "p.json"
    if vorher:
        pfad.write_text(vorher, encoding="utf-8")
    with platte(schritt) as zahl:
        if schritt in VORHER:
            with pytest.raises(OSError) as e:
                ws._schreiben(str(pfad), "neuer Inhalt")
            assert not isinstance(e.value, ws.NichtUmbenannt), "sicher nicht geschrieben"
        elif schritt in DABEI:
            with pytest.raises(ws.NichtUmbenannt) as e:
                ws._schreiben(str(pfad), "neuer Inhalt")
            assert e.value.groesse == 12 and e.value.errno == errno.EIO
        else:
            erg = ws._schreiben(str(pfad), "neuer Inhalt")
            assert erg == 12 and erg.fehler.errno == errno.EIO, "die Datei gibt es, und der Fehler ist nicht verschwunden"
    assert zahl == [1]
    da = pfad.read_text(encoding="utf-8") if pfad.exists() else None
    assert da == (vorher if schritt in (*VORHER, "umbenennen") else "neuer Inhalt")
    assert [x.name for x in tmp_path.iterdir()] == (["p.json"] if da else []), "nichts Halbes bleibt liegen"
    laut = [r for r in caplog.records if r.name == ws.__name__ and r.levelname == "WARNING"]
    assert len(laut) == (schritt in DANACH) and (not laut or "Input/output error" in laut[0].getMessage())


@pytest.mark.parametrize("schritt", DANACH)
@pytest.mark.parametrize("nr", sorted(ws.ORDNER_GEHT_NICHT))
def test_ordner_geht_nicht_ist_kein_fehler(tmp_path: Path, caplog, schritt: str, nr: int) -> None:
    """Manche Netzlaufwerke können einen Ordner nicht festschreiben: wie bisher, ohne Meldung."""
    with platte(schritt, fehler=lambda: OSError(nr, "geht nicht")):
        erg = ws._schreiben(str(tmp_path / "p.json"), "x")
    assert erg == 1 and erg.fehler is None and not [r for r in caplog.records if r.name == ws.__name__]


@pytest.mark.parametrize("fehler", [errno.EIO, errno.ENOSPC, errno.EROFS, errno.EDQUOT, errno.EPERM, errno.ESTALE, errno.ENOENT])
def test_echte_fehler_des_ordners(tmp_path: Path, caplog, fehler: int) -> None:
    with platte("ordner_fsync", fehler=lambda: OSError(fehler, "kaputt")):
        assert ws._schreiben(str(tmp_path / "p.json"), "x").fehler.errno == fehler
        assert len(caplog.records) == 1
        caplog.clear()
        assert ws._schreiben(str(tmp_path / "p.json"), "x", leise=True).fehler.errno == fehler and not caplog.records, "schon gemeldet"


@pytest.mark.parametrize("fehler", [MemoryError, RuntimeError, ValueError])
@pytest.mark.parametrize("auch_das_log", [False, True])
def test_nach_dem_umbenennen_kommt_nichts_mehr_hoch(tmp_path: Path, fehler, auch_das_log: bool) -> None:
    """Auch nichts, was gar kein Fehler der Platte ist – und nicht einmal, wenn sich der Fehler nicht melden lässt."""
    with platte("ordner_fsync", fehler=fehler), patch.object(ws._LOGGER, "warning", side_effect=OSError("Log voll") if auch_das_log else None):
        erg = ws._schreiben(str(tmp_path / "p.json"), "x")
    assert erg == 1 and isinstance(erg.fehler, OSError) and (tmp_path / "p.json").exists()


# ------------------------------------------------------------------ Warteschlange

@pytest.mark.parametrize("schritt", ALLE)
async def test_ablegen_und_nachholen(hass: HomeAssistant, tmp_path: Path, schritt: str) -> None:
    w = _w(hass, tmp_path)
    zeilen = [_z(9, 1.0), _z(8, 2.0)]
    with platte(schritt, mal=1):
        if schritt in VORHER:
            with pytest.raises(OSError):
                await w.ablegen(zeilen)
            assert w.pakete == [] and _dateien(tmp_path) == {} and not w.darf_nachholen, "sicher nicht da: Die Zeilen sind wieder frei"
            return
        p = await w.ablegen(zeilen)
        assert w.pakete == [p] and p.stand == (ws.OFFEN if schritt in DABEI else ws.GESCHRIEBEN) and p.groesse > 100
        assert w.ohne_datei == ([p] if schritt in DABEI else []) and w.fuer_sicherung == w.ohne_datei and w.ungesichert == [p]
        assert _dateien(tmp_path) == ({} if schritt == "umbenennen" else {str(p.id): [1.0, 2.0]})
        assert w.darf_nachholen, "der erste neue Versuch kommt gleich"
        assert await w.nachholen() is True
    assert _dateien(tmp_path) == {str(p.id): [1.0, 2.0]} and p.stand == ws.SICHER and w.ungesichert == [] and w.festschreiben_fehler is None
    assert p.groesse == os.path.getsize(tmp_path / p.dateiname) == w.groesse
    neu = _w(hass, tmp_path)
    assert await neu.laden() == 2 and [(q.id, q.groesse) for q in neu.pakete] == [(p.id, p.groesse)]


@pytest.mark.parametrize("schritt", ["umbenennen", "ordner_fsync"])
async def test_begrenzte_wiederholungen_mit_derselben_uuid(hass: HomeAssistant, tmp_path: Path, caplog, schritt: str) -> None:
    """Bleibt der Fehler: gleich, dann nach 1, 2, 4 und 8 Minuten noch einmal, danach nur noch mit dem nächsten Paket. Nie eine zweite UUID."""
    w, uhr = _w(hass, tmp_path), [1000.0]
    with patch.object(ws.time, "monotonic", lambda: uhr[0]), platte(schritt) as zahl:
        p = await w.ablegen([_z()])
        versuche = []
        for _ in range(24 * 60):
            if w.darf_nachholen:
                versuche.append((uhr[0] - 1000) / 60)
                assert await w.nachholen() is False
            uhr[0] += 60
        assert versuche == [0, 1, 3, 7, 15] and len(versuche) == FESTSCHREIBEN_VERSUCHE - 1 and w.festschreiben_versuche == FESTSCHREIBEN_VERSUCHE
        assert zahl[0] == FESTSCHREIBEN_VERSUCHE and [q.id for q in w.pakete] == [p.id] and set(_dateien(tmp_path)) <= {str(p.id)}
        gemeldet = [r.getMessage() for r in caplog.records if r.name == ws.__name__]
        assert len(gemeldet) == 2 and "nach 6 Versuchen" in gemeldet[1], "einmal am Anfang, einmal am Ende"
        q = await w.ablegen([_z(4, 2.0)])
        assert not w.darf_nachholen and w.ungesichert == [p, q], "die Platte streikt noch: nur das neue Paket versucht"
    r = await w.ablegen([_z(3, 3.0)])                       # die Platte geht wieder
    assert r.stand == ws.SICHER and w.darf_nachholen and await w.nachholen() is True
    assert _dateien(tmp_path) == {str(p.id): [1.0], str(q.id): [2.0], str(r.id): [3.0]} and w.ungesichert == [] and not w.darf_nachholen
    assert w.festschreiben_versuche == 0 and "stehen jetzt sicher" in caplog.records[-1].getMessage()


async def test_nachholen_schreibt_nur_was_fehlt(hass: HomeAssistant, tmp_path: Path) -> None:
    w = _w(hass, tmp_path)
    with platte("ordner_fsync"):
        a, b, c = [await w.ablegen([_z(9 - i, float(i))]) for i in range(3)]
    pfad = {p.id: tmp_path / p.dateiname for p in (a, b, c)}
    alt = pfad[a.id].stat().st_ino
    pfad[b.id].unlink()                                      # nach dem Fehler ist der Name wirklich weg
    pfad[c.id].write_text("{}", encoding="utf-8")            # oder der Inhalt
    assert await w.nachholen() is True and _dateien(tmp_path) == {str(p.id): [float(i)] for i, p in enumerate((a, b, c))}
    assert pfad[a.id].stat().st_ino == alt, "was da ist, wird nur festgeschrieben"
    # Mittendrin voll: Was schon da ist, gilt als geschrieben, der Rest bleibt offen
    with platte("umbenennen", mal=1):
        d = await w.ablegen([_z(1, 4.0)])
    a.stand = ws.GESCHRIEBEN
    with platte("schreiben"):
        assert await w.nachholen() is False
    assert (a.stand, d.stand) == (ws.GESCHRIEBEN, ws.OFFEN)
    assert await w.nachholen() is True and len(_dateien(tmp_path)) == 4


async def test_nach_der_lieferung_beginnt_ein_neuer_fall(hass: HomeAssistant, tmp_path: Path, caplog) -> None:
    """Die Versuche für ein Paket sind aufgebraucht, es wird trotzdem geliefert. Das nächste bekommt wieder alle, und wieder eine Meldung."""
    w = _w(hass, tmp_path)
    for i in range(2):
        caplog.clear()
        with platte("ordner_fsync"):
            p = await w.ablegen([_z(9 - i, float(i))])
            assert w.festschreiben_versuche == 1 and w.darf_nachholen and w.festschreiben_fehler
            assert [r.getMessage()[:36] for r in caplog.records if r.name == ws.__name__] == ["Warteschlange: Paket geschrieben, ab"]
            while w.festschreiben_versuche < FESTSCHREIBEN_VERSUCHE:
                (tmp_path / p.dateiname).unlink()              # auch neu geschrieben wird still
                assert await w.nachholen() is False
            assert not w.darf_nachholen and len([r for r in caplog.records if r.name == ws.__name__]) == 2
        await w.erledigen(p)
        assert w.pakete == [] and _dateien(tmp_path) == {}
    assert await w.nachholen() is True and w.festschreiben_fehler is None and w.festschreiben_versuche == 0, "nichts mehr offen"


async def test_leere_datei_unter_dem_namen_des_pakets(hass: HomeAssistant, tmp_path: Path) -> None:
    """Nach einem Stromausfall kann eine Datei da sein, aber leer. Sie zählt nicht als geschrieben, das Paket aus der Sicherung ersetzt sie."""
    p = ws.Paket([_z(9, 5.0)])
    (tmp_path / p.dateiname).write_text("", encoding="utf-8")
    w = _w(hass, tmp_path)
    assert await w.laden() == 0 and w.unlesbar == [p.dateiname]
    assert w.uebernehmen(p) == 1 and await w.nachholen() is True and p.stand == ws.SICHER
    assert _dateien(tmp_path) == {str(p.id): [5.0]}
    neu = _w(hass, tmp_path)
    assert await neu.laden() == 1 and neu.unlesbar == [] and [q.id for q in neu.pakete] == [p.id]


async def test_laden_wenn_nur_die_groesse_fehlt(hass: HomeAssistant, tmp_path: Path) -> None:
    """Das Paket ließ sich lesen, nur seine Größe nicht abfragen: Vorher galt es als unlesbar und blieb bis zum nächsten Start liegen."""
    p = await _w(hass, tmp_path).ablegen([_z(9, 5.0)])
    neu = _w(hass, tmp_path)
    with patch.object(ws.os.path, "getsize", side_effect=OSError(errno.EIO, "Input/output error")):
        assert await neu.laden() == 1
    assert neu.unlesbar == [] and [(q.id, q.groesse, q.stand) for q in neu.pakete] == [(p.id, p.groesse, ws.SICHER)]


@pytest.mark.parametrize("schritt", ALLE)
async def test_ersetzen(hass: HomeAssistant, tmp_path: Path, schritt: str) -> None:
    """Gekürzt wird unter derselben UUID. Platte und Speicher sagen danach dasselbe, spätestens nach dem Nachholen."""
    w = _w(hass, tmp_path)
    alles, weniger = [_z(9, 1.0), _z(8, 2.0), _z(7, 3.0)], None
    p = await w.ablegen(alles)
    weniger = alles[:1]
    vorher = p.groesse
    with platte(schritt, mal=1):
        if schritt in DANACH:
            await w.ersetzen(p, weniger)
            assert p.stand == ws.GESCHRIEBEN and p.groesse < vorher
        else:
            with pytest.raises(OSError):
                await w.ersetzen(p, weniger)
            assert p.stand == (ws.SICHER if schritt in VORHER else ws.OFFEN) and p.groesse == vorher
        await w.nachholen()
    soll = weniger if schritt in DANACH else alles
    assert p.zeilen == soll and p.stand == ws.SICHER and _dateien(tmp_path) == {str(p.id): [z.wert_num for z in soll]}


async def test_was_in_die_sicherung_gehoert(hass: HomeAssistant, tmp_path: Path) -> None:
    w = _w(hass, tmp_path)
    w.pakete = pakete = [ws.Paket([_z()], stand=stand, in_sicherung=drin) for stand in (ws.SICHER, ws.GESCHRIEBEN, ws.OFFEN) for drin in (False, True)]
    assert w.ungesichert == pakete[2:] and w.ohne_datei == pakete[4:] and w.fuer_sicherung == pakete[3:]


async def test_uebernehmen(hass: HomeAssistant, tmp_path: Path) -> None:
    """Ein Paket aus der Sicherung: Gibt es seine Datei, gilt sie. Sonst reiht es sich nach dem Alter ein."""
    w = _w(hass, tmp_path)
    a, b, c = [ws.Paket([_z(9 - i, float(i))], erstellt=dt_util.utcnow() + i * SEK) for i in range(3)]
    w.pakete = [a, c]
    assert w.uebernehmen(ws.paket_aus_json(a.als_json(), Zeile.aus_json_geprueft)) == 0 and w.pakete == [a, c]
    d = ws.paket_aus_json(json.loads(json.dumps(b.als_json())), Zeile.aus_json_geprueft)
    assert w.uebernehmen(d) == 1 and [q.id for q in w.pakete] == [a.id, b.id, c.id]
    assert (d.stand, d.groesse, d.in_sicherung) == (ws.OFFEN, 0, True)
    assert await w.nachholen() is True and _dateien(tmp_path) == {str(b.id): [1.0]}


# ------------------------------------------------------------------ Der ganze Weg bis in die Datenbank

async def _alles_liefern(factory, s, wie: str):  # noqa: F811
    """weiter: der Lauf geht weiter. absturz: HA ist weg, ohne etwas zu sichern. beenden: HA wird normal beendet."""
    if wie == "weiter":
        await tick(s, 6)
        return s
    if wie == "beenden":
        s.db.ausfall = True
        s.abmelden()
        await s._letzter_versuch()
        s.db.ausfall = False
    neu = factory()
    assert neu.db is s.db
    await boot(neu)
    await tick(neu, 6)
    return neu


@pytest.mark.parametrize("danach", ["weiter", "absturz", "beenden"])
@pytest.mark.parametrize("mal", [1, 2, 4])
@pytest.mark.parametrize("schritt", [*ALLE, GROESSE_DANACH])
async def test_jede_messung_genau_einmal(factory, schritt: str, mal: int, danach: str) -> None:  # noqa: F811
    """Der Fall aus dem Prüfbericht, an jeder Stelle: db-server weg, ein Paket scheitert ein- oder mehrmals, dann geht alles wieder."""
    s = await boot(factory(), offline=True)
    s.db.ausfall = True
    jetzt = dt_util.utcnow()
    ordner = s.warteschlange.ordner
    uuids: set[str] = set()
    with platte(schritt, mal=mal) as zahl:
        for i in range(4):
            s.puffer.append(row(float(i), at=jetzt + i * SEK))
            s._zuletzt_versiegelt = jetzt - timedelta(seconds=2 * VERSIEGELN_S)
            s._versiegeln_pause_bis = None
            await s.leeren()
            uuids |= set(_dateien(ordner))
            werte = [w for d in _dateien(ordner).values() for w in d]
            assert len(werte) == len(set(werte)), "dieselbe Zeile in zwei Dateien"
            im_speicher = [z.wert_num for z in s.puffer] + [z.wert_num for p in s.warteschlange.pakete for z in p.zeilen]
            assert sorted(im_speicher) == [float(k) for k in range(i + 1)], "und nirgends doppelt oder verschwunden"
    assert zahl == [mal] or schritt == GROESSE_DANACH, "danach fragt seit 0.1.66 niemand mehr"
    s.db.ausfall = False
    # Bei einem Absturz ist weg, was nie auf der Platte stand. Das ist nur dann etwas, wenn jeder Versuch vor dem Umbenennen scheiterte
    soll = [0.0, 1.0, 2.0, 3.0] if danach != "absturz" else sorted(w for d in _dateien(ordner).values() for w in d)
    assert len(soll) == 4 or (mal == 4 and schritt in VORHER and soll == [])
    n = await _alles_liefern(factory, s, danach)
    assert sorted(nums(n.db)) == soll and n.puffer_laenge == 0
    assert uuids <= {str(x) for x in n.db.lieferungen}, "jede Datei kam unter ihrer eigenen UUID an"
    assert _dateien(ordner) == {} and not n.warteschlange.ungesichert


@pytest.mark.parametrize("schritt", [*DABEI, *DANACH])
async def test_absturz_gleich_nach_dem_umbenennen(factory, schritt: str) -> None:  # noqa: F811
    """Der Fehler kommt nach dem Umbenennen, und HA ist weg, bevor irgendetwas wiederholt wird."""
    s = await boot(factory(), offline=True)
    jetzt = dt_util.utcnow()
    s.puffer = [row(7.0)]
    s._zuletzt_versiegelt = jetzt - timedelta(seconds=2 * VERSIEGELN_S)
    with platte(schritt):
        await s._versiegeln(jetzt)
    n = await boot(factory())
    await tick(n, 3)
    assert nums(n.db) == ([] if schritt == "umbenennen" else [7.0]), "nie auf der Platte gewesen: wie jeder Wert der letzten Minute"


# ------------------------------------------------------------------ Gerettete Zeilen vom letzten Beenden (feste UUID)

async def _faellig(s, jetzt) -> None:
    s._zuletzt_versiegelt, s._versiegeln_pause_bis = jetzt - timedelta(seconds=2 * VERSIEGELN_S), None
    await s._versiegeln(jetzt)


@pytest.mark.parametrize("danach", ["weiter", "absturz", "beenden"])
@pytest.mark.parametrize("versiegeln", [0, 1, 2])
@pytest.mark.parametrize("schritt", [*ALLE, "ablegen"])
async def test_geretteter_rest(factory, schritt: str, versiegeln: int, danach: str) -> None:  # noqa: F811
    """Start ohne db-server, und das Versiegeln der geretteten Zeilen scheitert. Neue Zeilen kommen dazu.

    Scheiterte es, bevor es die Datei gab, gingen sie bis 0.1.65 eine Minute später mit den neuen in ein Paket mit neuer UUID, und in der
    Sicherung standen sie noch. Brach HA danach ab, kamen sie von beiden Stellen."""
    await seed(factory(), [row(51.0), row(52.0)])
    s = factory()
    s.db.ausfall = True
    if schritt == "ablegen":
        with patch.object(s.warteschlange, "ablegen", side_effect=OSError(errno.ENOSPC, "voll")):
            await boot(s, offline=True)
    else:
        with platte(schritt):
            await boot(s, offline=True)
    assert s.puffer_laenge == 2
    jetzt = dt_util.utcnow()
    for i in range(versiegeln):
        s.puffer.append(row(53.0 + i))
        s._zuletzt_versiegelt, s._versiegeln_pause_bis = jetzt - timedelta(seconds=2 * VERSIEGELN_S), None
        await s._versiegeln(jetzt)
    werte = [w for d in _dateien(s.warteschlange.ordner).values() for w in d]
    assert len(werte) == len(set(werte))
    s.db.ausfall = False
    n = await _alles_liefern(factory, s, danach)
    assert sorted(nums(n.db)) == [51.0, 52.0, 53.0, 54.0][:2 + versiegeln]


async def test_rest_bleibt_in_der_sicherung_bis_die_datei_sicher_ist(factory) -> None:  # noqa: F811
    """Der Name der Datei ist nicht festgeschrieben, und der Strom fällt aus: Dann hat noch die Sicherung den Rest, mit seiner UUID."""
    await seed(factory(), [row(51.0)])
    s = factory()
    with platte("ordner_fsync"):
        await boot(s, offline=True)
        s.puffer = [row(52.0)]
        for _ in range(3):                                   # jede weitere Sicherung behält ihn
            await s._sichern(mit_puffer=False)
        ablage = await s._store.async_load()
        p = s.warteschlange.pakete[0]
        assert [d["id"] for d in ablage["pakete"]] == [str(p.id)] and "puffer" not in ablage
        kennung = p.id
    ordner = Path(s.warteschlange.ordner)
    for f in ordner.iterdir():
        f.unlink()                                           # der Strom war weg, der Name stand nie auf der Platte
    n = await boot(factory())
    await tick(n, 2)
    assert nums(n.db) == [51.0] and kennung in n.db.lieferungen
    assert "pakete" not in await n._store.async_load(), "geliefert: aus der Sicherung gestrichen"


async def test_paket_bleibt_in_der_sicherung_bis_es_sicher_ist(factory) -> None:  # noqa: F811
    """Ohne Datei steht ein Paket in der Sicherung. Dort bleibt es, bis auch der Name seiner Datei festgeschrieben ist, dann verschwindet es."""
    async def gesichert() -> list[str]:
        return [d["id"] for d in (await s._store.async_load() or {}).get("pakete", [])]

    s, jetzt = await boot(factory(), offline=True), dt_util.utcnow()
    s.db.ausfall = True
    s.puffer = [row(1.0)]
    with platte("umbenennen"):
        await _faellig(s, jetzt)
        await s._sichern(mit_puffer=False)
    p = s.warteschlange.pakete[0]
    assert p.stand == ws.OFFEN and await gesichert() == [str(p.id)]
    with platte("ordner_fsync"):
        await s._platte_nachholen()
        await s._sichern(mit_puffer=False)
        assert p.stand == ws.GESCHRIEBEN and await gesichert() == [str(p.id)], "nicht gegen etwas Unsicheres tauschen"
    await s._platte_nachholen()
    assert p.stand == ws.SICHER and not s._sicherung_offen
    s._zuletzt_versiegelt = jetzt - 2 * VERSIEGELN_S * SEK
    await s.leeren()
    assert await gesichert() == [] and not s._sicherung_offen and set(_dateien(s.warteschlange.ordner)) == {str(p.id)}


async def test_ein_takt_versucht_es_nicht_staendig(factory) -> None:  # noqa: F811
    """Der erste neue Versuch kommt mit dem nächsten Takt, der zweite erst nach einer Minute. Auch die Sicherung wird nicht jedes Mal neu geschrieben."""
    s, jetzt = await boot(factory(), offline=True), dt_util.utcnow()
    s.db.ausfall = True
    s.puffer = [row(1.0)]
    uhr = [1000.0]
    with patch.object(ws.time, "monotonic", lambda: uhr[0]), platte("umbenennen") as zahl:
        await _faellig(s, jetzt)
        await s._sichern(mit_puffer=False)
        with patch.object(s._store, "async_save", side_effect=AssertionError("unnötig gesichert")):
            folge = []
            for sekunden in (5, 5, 30, 25, 5, 5):
                uhr[0] += sekunden
                await s.leeren()
                folge.append(zahl[0])
        assert folge == [2, 2, 2, 3, 3, 3] and s._pakete_in_datei and not s._sicherung_offen
    s.warteschlange._festschreiben_gut()
    uhr[0] += 5
    await s.leeren()
    assert s.warteschlange.ungesichert == [] and zahl == [3]


async def test_rest_gleiche_uuid_bei_jedem_versuch(factory) -> None:  # noqa: F811
    rest = [row(51.0), row(52.0)]
    await seed(factory(), rest)
    s = factory()
    with platte("schreiben"):
        await boot(s, offline=True)
    s.puffer.append(row(53.0))
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=2 * VERSIEGELN_S)
    await s._versiegeln(dt_util.utcnow())
    soll = _rest_id(rest, s.entry_id)
    assert [(p.id == soll, [z.wert_num for z in p.zeilen]) for p in s.warteschlange.pakete] == [(True, [51.0, 52.0]), (False, [53.0])]


@pytest.mark.parametrize("schritt", VORHER)
async def test_rest_scheitert_dann_geht_auch_nichts_anderes(factory, schritt: str) -> None:  # noqa: F811
    """Der Rest kommt nicht auf die Platte, einen Augenblick später ginge es wieder: Dann darf er nicht mit den neuen Zeilen zusammen gehen."""
    rest = [row(51.0), row(52.0)]
    await seed(factory(), rest)
    s, jetzt = factory(), dt_util.utcnow()
    with platte(schritt, mal=2) as zahl:                     # einmal beim Start, einmal hier
        await boot(s, offline=True)
        s.puffer.append(row(53.0))
        await _faellig(s, jetzt)
        assert zahl == [2] and s.warteschlange.pakete == [] and [z.wert_num for z in s.puffer] == [51.0, 52.0, 53.0]
        assert s._versiegeln_pause_bis == jetzt + VERSIEGELN_S * SEK
        await _faellig(s, jetzt)
    soll = _rest_id(rest, s.entry_id)
    assert [(p.id == soll, [z.wert_num for z in p.zeilen]) for p in s.warteschlange.pakete] == [(True, [51.0, 52.0]), (False, [53.0])]


@pytest.mark.parametrize("schritt", [*VORHER, "ablegen"])
async def test_scheitert_neben_anderen_paketen(factory, schritt: str) -> None:  # noqa: F811
    """In der Warteschlange liegt schon etwas, das nächste Paket lässt sich nicht schreiben: Seine Zeilen sind wieder im Puffer, vollzählig."""
    s, jetzt = await boot(factory(), offline=True), dt_util.utcnow()
    s.puffer = [row(1.0)]
    await _faellig(s, jetzt)
    erstes = list(s.warteschlange.pakete)
    s.puffer = [row(2.0), row(3.0)]
    with platte(schritt) if schritt != "ablegen" else patch.object(s.warteschlange, "ablegen", side_effect=OSError(errno.ENOSPC, "voll")):
        await _faellig(s, jetzt)
    assert len(erstes) == 1 and s.warteschlange.pakete == erstes and [z.wert_num for z in s.puffer] == [2.0, 3.0] and s.puffer_laenge == 3
    s.db.ausfall = False
    await tick(s, 4)
    assert sorted(nums(s.db)) == [1.0, 2.0, 3.0]


async def test_ohne_datei_wartet_eine_minute(factory) -> None:  # noqa: F811
    """Bleibt ein Paket ohne Datei, versucht es lzs nicht mit jedem Takt. Neue Zeilen warten so lange im Puffer."""
    s, jetzt = await boot(factory(), offline=True), dt_util.utcnow()
    with platte("umbenennen") as zahl:
        s.puffer = [row(1.0)]
        await _faellig(s, jetzt)
        s.puffer = [row(2.0)]
        await _faellig(s, jetzt)
        assert zahl == [2] and s._versiegeln_pause_bis == jetzt + VERSIEGELN_S * SEK
        s._zuletzt_versiegelt = jetzt - 2 * VERSIEGELN_S * SEK
        await s._versiegeln(jetzt + 30 * SEK)
        assert zahl == [2] and len(s.warteschlange.ohne_datei) == 1 and [z.wert_num for z in s.puffer] == [2.0]
    await s._versiegeln(jetzt + (VERSIEGELN_S + 1) * SEK)
    assert [p.stand for p in s.warteschlange.pakete] == [ws.SICHER, ws.SICHER] and s.puffer == [] and s._versiegeln_pause_bis is None


async def test_gemeldet_wird_nur_was_nicht_sicher_steht(factory) -> None:  # noqa: F811
    s, jetzt = await boot(factory(), offline=True), dt_util.utcnow()
    s.puffer = [row(1.0)]
    with platte("ordner_fsync"):
        await _faellig(s, jetzt)
    assert "nicht sicher auf der Platte" in s.stats["letzter_fehler"]
    s.stats["letzter_fehler"], s.puffer = None, [row(2.0)]
    await _faellig(s, jetzt)
    assert [p.stand for p in s.warteschlange.pakete] == [ws.GESCHRIEBEN, ws.SICHER] and s.stats["letzter_fehler"] is None


# ------------------------------------------------------------------ HA bricht das Schreiben ab

@pytest.mark.parametrize("fertig", ["vorher", "nachher", "nie"])
async def test_ha_beendet_waehrend_ein_paket_geschrieben_wird(factory, fertig: str) -> None:  # noqa: F811
    """HA bricht beim Beenden laufende Takte ab. Das Schreiben selbst läuft im Hintergrund weiter – oder es hängt."""
    s = await boot(factory(), offline=True)
    s.db.ausfall = True
    s.puffer = [row(7.0), row(8.0)]
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=2 * VERSIEGELN_S)
    begonnen, weiter, echt = threading.Event(), threading.Event(), ws._schreiben
    haengt = [True]

    def langsam(*a, **k):
        if haengt[0]:
            haengt[0] = False
            begonnen.set()
            weiter.wait(20)
            if fertig == "nie":
                raise OSError(errno.EIO, "HA ist längst weg")
        return echt(*a, **k)

    with patch.object(ws, "_schreiben", langsam):
        takt = asyncio.ensure_future(s.leeren())
        while not begonnen.is_set():
            await asyncio.sleep(0.01)
        assert s.puffer_laenge == 2 and s.puffer == [] and s.warteschlange.ohne_datei, "auch währenddessen zählt der Sensor richtig"
        takt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await takt
        kennung = s.warteschlange.pakete[0].id
        if fertig == "vorher":
            weiter.set()
            await asyncio.sleep(0.2)
        s.abmelden()
        if fertig == "nachher":
            # Die Platte klemmt ganz: Auch das Nachholen kommt nicht durch, dann steht das Paket in der Sicherung
            with patch.object(s.warteschlange, "nachholen", side_effect=OSError(errno.EIO, "klemmt")):
                await s._letzter_versuch()
            assert [d["id"] for d in (await s._store.async_load())["pakete"]] == [str(kennung)]
        else:
            await s._letzter_versuch()
        weiter.set()
        await asyncio.sleep(0.2)
    assert set(_dateien(s.warteschlange.ordner)) == {str(kennung)}
    s.db.ausfall = False
    n = await boot(factory())
    await tick(n, 3)
    assert sorted(nums(n.db)) == [7.0, 8.0] and n.db.lieferungen == {kennung} and "pakete" not in (await n._store.async_load() or {})


async def test_platte_antwortet_beim_beenden_nicht(factory, caplog) -> None:  # noqa: F811
    """Die Platte antwortet gar nicht mehr: HA wartet begrenzt darauf und sichert dann. Wird das Schreiben danach doch noch fertig, ist es
    dieselbe Lieferung."""
    s = await boot(factory(), offline=True)
    s.db.ausfall = True
    s.puffer = [row(7.0), row(8.0)]
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=2 * VERSIEGELN_S)
    with platte("umbenennen"):
        await s._versiegeln(dt_util.utcnow())
    kennung = s.warteschlange.pakete[0].id
    begonnen, weiter, fertig, echt = threading.Event(), threading.Event(), threading.Event(), ws._nachschreiben

    def haengt(*a):
        begonnen.set()
        weiter.wait(20)
        try:
            return echt(*a)
        finally:
            fertig.set()

    s.abmelden()
    with patch.object(ws, "_nachschreiben", haengt), patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        await asyncio.wait_for(s._letzter_versuch(), 10)
        assert begonnen.is_set() and not fertig.is_set() and "Platte antwortet seit" in caplog.text
        assert [d["id"] for d in (await s._store.async_load())["pakete"]] == [str(kennung)] and _dateien(s.warteschlange.ordner) == {}
        weiter.set()
        while not fertig.is_set():
            await asyncio.sleep(0.01)
    assert set(_dateien(s.warteschlange.ordner)) == {str(kennung)}
    s.db.ausfall = False
    n = await boot(factory())
    await tick(n, 3)
    assert sorted(nums(n.db)) == [7.0, 8.0] and n.db.lieferungen == {kennung}


async def test_ohne_datei_und_ohne_absturz_in_die_sicherung(factory) -> None:  # noqa: F811
    """Das Paket ließ sich bis zuletzt nicht umbenennen: Beim Beenden kommt es mit seiner UUID in die Sicherung, nicht lose in den Puffer."""
    s = await boot(factory(), offline=True)
    s.db.ausfall = True
    s.puffer = [row(7.0)]
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=2 * VERSIEGELN_S)
    with platte("umbenennen"):
        await s._versiegeln(dt_util.utcnow())
        kennung = s.warteschlange.pakete[0].id
        s.puffer.append(row(8.0))
        await s._versiegeln(dt_util.utcnow() + timedelta(seconds=2 * VERSIEGELN_S))
        assert len(s.warteschlange.pakete) == 1 and [z.wert_num for z in s.puffer] == [8.0], "erst das eine Paket, das Neue wartet im Puffer"
        s.abmelden()
        await s._letzter_versuch()
    ablage = await s._store.async_load()
    assert [d["id"] for d in ablage["pakete"]] == [str(kennung)] and [z[2] for z in ablage["puffer"]] == [8.0]
    assert _dateien(s.warteschlange.ordner) == {}
    s.db.ausfall = False
    n = await boot(factory())
    await tick(n, 3)
    assert sorted(nums(n.db)) == [7.0, 8.0] and kennung in n.db.lieferungen


# ------------------------------------------------------------------ Anzeige

async def test_sensor_und_diagnose(factory) -> None:  # noqa: F811
    from custom_components.lzs.sensor import SENSOREN

    s = await boot(factory(), offline=True)
    attribute = next(b for b in SENSOREN if b.key == "warteschlange").attribute
    assert attribute(s)["nicht_festgeschrieben"] == 0 and attribute(s)["platte_fehler"] is None
    s.puffer = [row(7.0)]
    s._zuletzt_versiegelt = dt_util.utcnow() - timedelta(seconds=2 * VERSIEGELN_S)
    with platte("ordner_fsync"):
        await s._versiegeln(dt_util.utcnow())
    assert attribute(s)["nicht_festgeschrieben"] == 1 and "Input/output error" in attribute(s)["platte_fehler"]
    assert "nicht sicher auf der Platte" in s.stats["letzter_fehler"] and s.stats["versiegelt"] == 1
    await s._platte_nachholen()
    assert attribute(s)["nicht_festgeschrieben"] == 0 and attribute(s)["platte_fehler"] is None
    assert isinstance(s.warteschlange.pakete[0].id, uuid.UUID)
