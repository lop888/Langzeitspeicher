"""0.1.65: Während der db-server weg ist, Schritt für Schritt (Lücken gefunden mit tests_extern/mutation): wann etwas auf die
Platte geht, was bei voller Warteschlange zuerst wegfällt und was in der Sicherung beim Beenden steht.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import uuid

import asyncpg
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import OPT_WARTESCHLANGE_MB, UNLESBAR_MAX, VERSIEGELN_S, VERSIEGELN_ZEILEN, VERWORFEN_MELDEN_S
from custom_components.lzs.db import Lieferung
from custom_components.lzs.schreiber_zeile import Zeile
from custom_components.lzs.warteschlange import SICHER, Paket

from test_integration import _einrichten
from test_integration import db  # noqa: F401  (Fixture)

SEK = timedelta(seconds=1)
MB = 1024 * 1024


@pytest.fixture(autouse=True)
def _uhr_steht(freezer):
    """Alles in einem Augenblick, sonst fehlen an der Grenze Mikrosekunden."""


async def _s(hass, db, **optionen):
    entry = await _einrichten(hass, db, **optionen)
    s = entry.runtime_data.schreiber
    s.abmelden()            # kein Takt nebenher, der die Pakete gleich ausliefert
    s._sicherung_offen, s._nur_in_datei = False, set()
    return s


def _z(vor: float = 1, wert: float = 1.0, eid: str = "sensor.a", zaehler: bool = False, zeit=None) -> Zeile:
    return Zeile(zeit or dt_util.utcnow() - vor * SEK, eid, wert, None, None, None, "letzter" if zaehler else "mittel", None, zaehler)


def _lief(vor: float = 60) -> Lieferung:
    return Lieferung([(dt_util.utcnow() - vor * SEK, 1, 1.0, None, None)])


# ------------------------------------------------------------------ Versiegeln

@pytest.mark.parametrize(("fall", "alter", "stand", "geht_raus"), [
    ("der Ausfall beginnt gerade", 5, {}, False),
    ("ältester Wert fast eine Minute alt", VERSIEGELN_S - 1, {}, False),
    ("ältester Wert eine Minute alt", VERSIEGELN_S, {}, True),
    ("ältester Wert Stunden alt", 7200, {}, True),
    ("eben erst versiegelt", 5, {"_zuletzt_versiegelt": -VERSIEGELN_S + 1}, False),
    ("vor einer Minute versiegelt", 5, {"_zuletzt_versiegelt": -VERSIEGELN_S}, True),
    ("Platte war voll, Pause", 7200, {"_versiegeln_pause_bis": 1}, False),
    ("Platte war voll, Pause vorbei", 7200, {"_versiegeln_pause_bis": 0}, True),
    ("sehr viele Werte: sofort", 5, {"viele": True, "_zuletzt_versiegelt": 0}, True),
])
async def test_wann_versiegelt_wird(hass: HomeAssistant, db, fall: str, alter: float, stand: dict, geht_raus: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    s.puffer = [_z(alter)] * (VERSIEGELN_ZEILEN if stand.pop("viele", False) else 1) if "viele" in stand else [_z(alter)]
    n, vorher = len(s.puffer), s.stats["versiegelt"]
    s._zuletzt_versiegelt = s._versiegeln_pause_bis = None
    for k, v in stand.items():
        setattr(s, k, jetzt + v * SEK)
    with patch.object(s.warteschlange, "ablegen", AsyncMock()) as ablegen:
        await s._versiegeln(jetzt)
    assert ablegen.await_count == geht_raus and len(s.puffer) == (0 if geht_raus else n), fall
    assert s.stats["versiegelt"] - vorher == (n if geht_raus else 0)
    if geht_raus:
        assert s._zuletzt_versiegelt == jetzt and s._versiegeln_pause_bis is None
    s.puffer = []


@pytest.mark.parametrize(("fall", "art", "darf_wieder", "wird_nachlieferung", "sichert"), [
    ("eben gebildet", "neu", True, True, True), ("eben gebildet, Platte war gerade voll", "neu", False, True, False),
    ("aus einem Paket", "paket", True, False, False), ("schon eine Nachlieferung", "nachlieferung", True, False, False)])
async def test_offene_lieferung_beim_versiegeln(hass: HomeAssistant, db, fall, art, darf_wieder, wird_nachlieferung, sichert) -> None:  # noqa: F811
    """Sie behält ihre Kennung und wird nur gesichert, wenn sie sonst nirgends steht."""
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    andere, lief = _lief(100), _lief(90)
    s.offen, s.nachliefern, s.puffer, s._zuletzt_versiegelt = lief, [andere], [], jetzt - VERSIEGELN_S * SEK
    if art == "paket":
        s._offen_paket = object()
    if art == "nachlieferung":
        s.nachliefern.append(lief)
    vorher = list(s.nachliefern)
    with patch.object(s, "_sichern", AsyncMock()) as sichern, patch.object(type(s._store), "darf_wieder", property(lambda _s: darf_wieder)):
        await s._versiegeln(jetzt)
        assert s._zuletzt_versiegelt == jetzt
    assert s.nachliefern == ([lief, andere] if wird_nachlieferung else vorher), fall
    assert sichern.await_count == sichert and s._sicherung_offen is wird_nachlieferung
    s.offen, s.nachliefern, s._offen_paket, s._sicherung_offen = None, [], None, False


async def test_alter_der_offenen_lieferung_zaehlt(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Nur, wenn sie noch nicht auf der Platte steht."""
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    for art, seit in (("neu", 40), ("paket", 5), ("nachlieferung", 5)):
        s.offen, s.puffer, s._zuletzt_versiegelt, s.nachliefern, s._offen_paket = _lief(40), [_z(5)], None, [], None
        if art == "paket":
            s._offen_paket = object()
        elif art == "nachlieferung":
            s.nachliefern = [s.offen]
        await s._versiegeln(jetzt)
        assert round((jetzt - s._zuletzt_versiegelt).total_seconds()) == seit, art
    s.offen, s.puffer, s.nachliefern, s._offen_paket = None, [], [], None


async def test_platte_voll_beim_versiegeln(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    a, b = _z(100, 1.0), _z(90, 2.0)
    s.puffer, s._zuletzt_versiegelt, vorher = [a], None, s.stats["versiegelt"]

    async def ablegen(_zeilen):
        s.puffer.append(b)              # inzwischen kam etwas Neues
        raise OSError("voll")

    with patch.object(s.warteschlange, "ablegen", ablegen):
        await s._versiegeln(jetzt)
    assert s.puffer == [a, b] and s._versiegeln_pause_bis == jetzt + VERSIEGELN_S * SEK and s.stats["versiegelt"] == vorher
    assert "nicht auf die Platte geschrieben" in s.stats["letzter_fehler"]
    with patch.object(s, "_warteschlange_begrenzen", AsyncMock(side_effect=OSError("voll"))):
        s._versiegeln_pause_bis = None
        await s._versiegeln(jetzt + 61 * SEK)
    assert s.puffer == [] and len(s.warteschlange.pakete) == 1 and "nicht auf die Grenze gekürzt" in s.stats["letzter_fehler"]


# ------------------------------------------------------------------ Volle Warteschlange

async def _pakete(s, anzahl: int, je_minute: int, groesse: int = 600_000) -> None:
    """Je Paket zwei Minuten: ein Zähler (wichtig) und ein Messwert, der sich je_minute oft ändert."""
    anfang = (dt_util.utcnow() - 3 * 3600 * SEK).replace(second=0, microsecond=0)
    for p in range(anzahl):
        zeilen = []
        for m in range(2):
            ab = anfang + (p * 2 + m) * 60 * SEK
            zeilen.append(_z(eid="sensor.zaehler", wert=100.0 + p * 2 + m, zaehler=True, zeit=ab + 30 * SEK))
            zeilen += [_z(wert=float(i), zeit=ab + (5 + 50 * i / je_minute) * SEK) for i in range(je_minute)]
        (await s.warteschlange.ablegen(sorted(zeilen, key=lambda z: z.zeit))).groesse = groesse


def _bestand(s) -> list[tuple[int, int, int]]:
    """Je Paket: Zähler, Messwerte, Stufe."""
    return [(sum(z.zaehler for z in p.zeilen), sum(not z.zaehler for z in p.zeilen), p.stufe) for p in s.warteschlange.pakete]


async def test_warteschlange_erst_ausduennen_dann_verwerfen(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    await _pakete(s, 4, 5)
    p = s.warteschlange.pakete
    p[3].groesse = 100_000                                       # 1,9 MB: zwei ausdünnen reicht
    s._warteschlange_voll_gemeldet = True
    await s._warteschlange_begrenzen()
    assert _bestand(s) == [(2, 2, 1), (2, 2, 1), (2, 10, 0), (2, 10, 0)] and s.stats["verworfen_warteschlange"] == 16
    assert s._verworfen_zeiten == [] and s._verworfen_stand == {}, "je Minute bleibt der letzte Wert: keine Lücke"
    assert [z.wert_num for z in p[0].zeilen if not z.zaehler] == [4.0, 4.0]
    assert "16 Momentanwerte verworfen" in s.stats["letzter_fehler"] and s._warteschlange_verworfen_offen == 0
    await s._warteschlange_begrenzen()
    assert s._warteschlange_voll_gemeldet is False and len(_bestand(s)) == 4, "passt wieder"
    # Der Platz reicht wieder nicht: Die ersten sind schon ausgedünnt, der dritte und vierte kommen dran, dann fällt vorn alles weg
    for q in p:
        q.groesse = 600_000
    folge = []
    with patch.object(s.warteschlange, "ersetzen", _ersetzen(550_000, folge)):
        await s._warteschlange_begrenzen()
    assert [q for _w, q in folge] == [p[2], p[3], *p] and [q.stufe for q in p] == [2, 2, 2, 2]
    assert all(z.zaehler for q in p for z in q.zeilen), "Zählerstände bleiben immer"
    assert s._warteschlange_voll_gemeldet is True and len(s._verworfen_zeiten) >= 1 and list(s._verworfen_stand) == ["sensor.a"]


def _ersetzen(groesse: int, folge: list | None = None):
    """Statt der Platte: kürzt das Paket auf eine feste Größe und merkt sich die Reihenfolge."""
    async def ersetzen(p, zeilen: list) -> None:
        if folge is not None:
            folge.append(("ersetzen", p))
        p.zeilen_setzen(zeilen)
        p.groesse = groesse
    return ersetzen


def _speichern(folge: list):
    async def speichern(daten) -> None:
        folge.append(daten)
    return speichern


async def test_warteschlange_schon_ausgeduenntes_nicht_noch_einmal(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    await _pakete(s, 3, 1)                                        # je Minute nur ein Wert: Ausdünnen bringt nichts
    p = s.warteschlange.pakete
    p[0].groesse = p[1].groesse = p[2].groesse = 450_000
    s._offen_paket = p[0]                                         # ist gerade unterwegs
    folge = []
    with patch.object(s.warteschlange, "ersetzen", _ersetzen(100_000, folge)):
        await s._warteschlange_begrenzen()
    assert [q for _w, q in folge] == [p[1]] and [q.stufe for q in p] == [0, 2, 1]
    assert _bestand(s) == [(2, 2, 0), (2, 0, 2), (2, 2, 1)] and s.stats["verworfen_warteschlange"] == 1, "einer davon geht als letzter Stand noch mit"
    for q in p:
        q.groesse = 500_000
    await s._warteschlange_begrenzen()
    assert _bestand(s) == [(2, 2, 0), (2, 0, 2), (2, 0, 2)], "der zweite hat nichts mehr herzugeben"
    s._offen_paket = None


async def test_warteschlange_ohne_zaehler(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Bleibt von einem Paket nichts übrig, ist sein ganzer Platz frei. Es fällt nur so viel weg, wie nötig."""
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    for i in range(3):
        q = await s.warteschlange.ablegen([_z(3600 - 60 * i, float(i))])
        q.groesse, q.stufe = 600_000, 1
    p = list(s.warteschlange.pakete)
    await s._warteschlange_begrenzen()
    assert s.warteschlange.pakete == p[2:] and s._verworfen_stand["sensor.a"].wert_num == 1.0 and s.stats["verworfen_warteschlange"] == 1


async def test_warteschlange_zusage_zuerst_zuruecknehmen(hass: HomeAssistant, db) -> None:  # noqa: F811
    """Galt die Zeit schon als lückenlos, muss das auf der Platte stehen, bevor die Werte weg sind – ohne den Puffer."""
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    await _pakete(s, 3, 1)
    p = s.warteschlange.pakete
    for q in p:
        q.stufe, q.groesse = 1, 500_000
    lang = (p[0].aeltester - 600 * SEK, p[2].juengster + 600 * SEK)
    s._lebend_frueher, folge = [lang], []
    messwerte = [z.zeit for z in p[0].zeilen if not z.zaehler]

    async def sichern(mit_puffer: bool) -> None:
        folge.append(("sichern", mit_puffer, list(s._lebend_frueher)))

    with patch.object(s, "_sichern", sichern), patch.object(s.warteschlange, "ersetzen", _ersetzen(1000, folge)):
        await s._warteschlange_begrenzen()
    assert [f[0] for f in folge] == ["sichern", "ersetzen"] and folge[0][1] is False
    assert folge[0][2] == [(lang[0], min(messwerte).replace(second=0)), (max(messwerte), lang[1])], "die angebrochene Minute von vorn"
    s._lebend_frueher = []


@pytest.mark.parametrize(("fall", "von", "bis", "sichert"), [
    ("deckt das Paket mit ab", -600, 600, True), ("endet davor", -600, -120, False), ("beginnt danach", 120, 600, False), ("nichts zugesagt", None, None, False)])
async def test_warteschlange_auch_die_zusage_dieses_laufs(hass: HomeAssistant, db, fall, von, bis, sichert) -> None:  # noqa: F811
    """0.1.65: Während der Rückstand ankommt, sichert lzs auch die Zeit dieses Laufs als lückenlos. Fällt der db-server wieder aus und
    läuft die Warteschlange voll, muss das weg, bevor Werte daraus weg sind. Ist die Platte voll, wird nichts gekürzt."""
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    await _pakete(s, 3, 1)
    p = s.warteschlange.pakete
    for q in p:
        q.stufe, q.groesse = 1, 500_000
    s._lebend_frueher, s._fehler_in_folge, folge = [], 1, []
    s._lebend_bis = p[0].aeltester - 600 * SEK
    s._lebend_gesichert = [(p[0].aeltester + von * SEK, p[0].juengster + bis * SEK)] if von is not None else []

    async def speichern(daten) -> None:
        folge.append(("sichern", daten.get("lebend")))

    with patch.object(s._store, "async_save", speichern), patch.object(s.warteschlange, "ersetzen", _ersetzen(1000, folge)):
        await s._warteschlange_begrenzen()
    assert [f[0] for f in folge] == (["sichern", "ersetzen"] if sichert else ["ersetzen"]), fall
    if sichert:
        ende = dt_util.parse_datetime(folge[0][1][-1][1])
        assert ende < p[0].aeltester and s._lebend_gesichert[-1][1] == ende, "jetzt nur noch bis davor"
        s._lebend_gesichert = [(p[1].aeltester - 9 * SEK, p[1].juengster + 9 * SEK)]
        p[1].groesse, folge = 5_000_000, []
        with patch.object(s._store, "async_save", side_effect=OSError("voll")), patch.object(s.warteschlange, "ersetzen", _ersetzen(1000, folge)), pytest.raises(OSError):
            await s._warteschlange_begrenzen()
        assert folge == [], "nichts gekürzt, solange die Platte das Alte behauptet"
    s._lebend_bis, s._lebend_gesichert, s._fehler_in_folge = None, [], 0


async def test_warteschlange_meldet_hoechstens_alle_viertelstunde(hass: HomeAssistant, db, freezer) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    texte: list[str] = []
    with patch.object(s, "_fehler", side_effect=lambda t, laut=True: texte.append(t)):
        for sekunden, soll in ((0, 1), (VERWORFEN_MELDEN_S - 1, 1), (1, 2)):
            freezer.tick(sekunden)
            s.warteschlange.pakete.clear()
            await _pakete(s, 2, 5)
            await s._warteschlange_begrenzen()
            assert sum("Momentanwerte verworfen" in t for t in texte) == soll, sekunden
        assert s.stats["verworfen_warteschlange"] == 24 and "16 Momentanwerte" in texte[-1], "nichts wird verschwiegen"
        freezer.tick(7200)
        s.warteschlange.pakete.clear()
        await s._warteschlange_begrenzen()
        await _pakete(s, 2, 0)
        await s._warteschlange_begrenzen()
        await s._warteschlange_begrenzen()
        assert sum("nur noch Zählerstände" in t for t in texte) == 1 and sum("Momentanwerte verworfen" in t for t in texte) == 2


@pytest.mark.parametrize(("angabe", "grenze"), [(None, 100), (0, 100), (1, 1), (5, 5)])
async def test_warteschlange_grenze(hass: HomeAssistant, db, angabe, grenze: int) -> None:  # noqa: F811
    s = await _s(hass, db)
    s.opt = {**s.opt, OPT_WARTESCHLANGE_MB: angabe}
    await _pakete(s, 1, 5)
    for groesse, kuerzt in ((grenze * MB, False), (grenze * MB + 1, True)):
        s.warteschlange.pakete[0].groesse = groesse
        folge = []
        with patch.object(s.warteschlange, "ersetzen", _ersetzen(1000, folge)):
            await s._warteschlange_begrenzen()
        assert bool(folge) is kuerzt


# ------------------------------------------------------------------ Was beim Beenden in der Sicherung steht

@pytest.mark.parametrize("mit_puffer", [True, False])
@pytest.mark.parametrize("beendet", [True, False])
async def test_was_in_der_sicherung_steht(hass: HomeAssistant, db, freezer, mit_puffer: bool, beendet: bool) -> None:  # noqa: F811
    s = await _s(hass, db)
    db.ziel = "server/db/schema"
    offen, nach, q = _lief(10), _lief(20), _lief(30)
    a, b, c, d = (_z(i, float(i)) for i in range(1, 5))
    s.offen, s.nachliefern, s.quarantaene, s.puffer, s._in_arbeit, s._zurueck, s._verworfen_stand = offen, [nach], [q], [a], [b], [c], {"x": d}
    jetzt = dt_util.utcnow()
    s._lebend_frueher, s._lebend_bis = [(jetzt - 9000 * SEK, jetzt - 8000 * SEK)], jetzt - 1000 * SEK
    s._verworfen_zeiten, s._stillstand = [(jetzt - 800 * SEK, jetzt - 700 * SEK)], [(jetzt - 690 * SEK, jetzt - 300 * SEK), (jetzt - 299 * SEK, jetzt - 290 * SEK)]
    s._beendet = beendet
    gespeichert = []
    with patch.object(s._store, "async_save", _speichern(gespeichert)):
        await s._sichern(mit_puffer=mit_puffer)
    aus, voll = gespeichert[0], mit_puffer or beendet
    assert aus["lieferungen"] == [q.als_json()] and aus["nachliefern"] == [nach.als_json()] and aus["ziel"] == "server/db/schema"
    assert aus.get("offen") == (offen.als_json() if voll else None) and aus.get("puffer") == ([z.als_json() for z in (b, a, c, d)] if voll else None)
    um = lambda paare: [[(jetzt - x * SEK).isoformat(), (jetzt - y * SEK).isoformat()] for x, y in paare]  # noqa: E731
    # 0.1.65: auch Kurzes. Sonst liegen die Werte daraus hinter dem Beginn der Lücke, und der Verlauf zieht eine gerade Linie darüber
    if voll:
        assert aus["lebend"] == um([(9000, 8000), (1000, 800), (700, 690), (290, 0)]), "bis zu einer Sekunde lohnt nicht"
    else:           # im Betrieb nur, was mehr als eine Minute ist, und nur bis zur ältesten Zeile, die nur im Speicher steht
        assert aus["lebend"] == [*um([(9000, 8000), (1000, 800), (700, 690)]), [(jetzt - 290 * SEK).isoformat(), (offen.von - timedelta(milliseconds=1)).isoformat()]]
    assert s._sicherung_offen is False
    s.offen, s.nachliefern, s.quarantaene, s.puffer, s._in_arbeit, s._zurueck, s._verworfen_stand, s._beendet, s._lebend_frueher = None, [], [], [], [], [], {}, False, []


@pytest.mark.parametrize(("fall", "stand", "ende"), [
    ("nichts im Speicher: bis jetzt", {}, 0),
    ("Puffer", {"puffer": [40, 20]}, 40),
    ("wird gerade geliefert", {"_in_arbeit": [50], "puffer": [20]}, 50),
    ("zurückgestellt", {"_zurueck": [90], "puffer": [20]}, 90),
    ("offene Lieferung", {"offen": 70, "puffer": [20]}, 70),
    ("offene Lieferung ohne Zeilen", {"offen": None, "puffer": [20]}, 20),
    ("offene Lieferung, die schon auf der Platte ist: ein Paket", {"offen": 70, "paket": True, "puffer": [20]}, 20),
    ("offene Lieferung, die schon auf der Platte ist: eine Nachlieferung", {"offen": 70, "nach": True, "puffer": [20]}, 20),
])
async def test_belegte_zeit_im_betrieb(hass: HomeAssistant, db, fall: str, stand: dict, ende: int) -> None:  # noqa: F811
    """0.1.65: Bricht HA ab, während der Rückstand ankommt, weiß nur die Sicherung, dass aus der Zeit der gelieferten Pakete nichts fehlt."""
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    z = lambda alter: SimpleNamespace(zeit=jetzt - alter * SEK, als_json=lambda: {})  # noqa: E731
    for name in ("puffer", "_in_arbeit", "_zurueck"):
        setattr(s, name, [z(x) for x in stand.get(name, [])])
    if "offen" in stand:
        s.offen = _lief(0)
        s.offen.datensaetze[:] = [(jetzt - stand["offen"] * SEK, *s.offen.datensaetze[0][1:])] if stand["offen"] is not None else []
        s._offen_paket = SimpleNamespace(id=1) if stand.get("paket") else None
        s.nachliefern = [s.offen] if stand.get("nach") else []
    kurz_davor = (jetzt - ende * SEK - timedelta(milliseconds=1 if ende else 0)).isoformat()
    for alter, dabei in ((61.5 + ende, True), (60 + ende, bool(stand.get("nach"))), (ende, False)):        # Nachlieferung: nicht erst ab einer Minute
        s._lebend_bis, gespeichert = jetzt - alter * SEK, []
        with patch.object(s._store, "async_save", _speichern(gespeichert)), patch("custom_components.lzs.schreiber_sicherung.dt_util.utcnow", return_value=jetzt):
            await s._sichern(mit_puffer=False)
        assert gespeichert[0].get("lebend") == ([[(jetzt - alter * SEK).isoformat(), kurz_davor]] if dabei else None), (fall, alter)
    s._lebend_bis, gespeichert = None, []            # Startsperre: Es ist noch nichts belegt
    with patch.object(s._store, "async_save", _speichern(gespeichert)):
        await s._sichern(mit_puffer=False)
        await s._sichern(mit_puffer=True)
    assert [g.get("lebend") for g in gespeichert] == [None, None]
    s.offen, s.nachliefern, s.puffer, s._in_arbeit, s._zurueck, s._offen_paket = None, [], [], [], [], None


@pytest.mark.parametrize(("fall", "pakete", "nach", "puffer", "still", "liefert", "im_ausfall"), [
    ("nichts steht aus", [], [], [], [], [(1000, 0)], [(1000, 0)]),
    ("ein Paket: im Ausfall belegt es seine Zeit selbst", [400], [], [], [], [(1000, 0)], [(1000, 400.001)]),
    ("mehrere: das älteste zählt, auch wenn es nicht vorn steht", [500, 700, 300], [], [], [], [(1000, 0)], [(1000, 700.001)]),
    ("eine Nachlieferung steht in derselben Datei", [], [600], [], [], [(1000, 0)], [(1000, 0)]),
    ("Nachlieferung und Paket", [400], [600], [], [], [(1000, 0)], [(1000, 400.001)]),
    ("Paket und Puffer", [400], [], [20], [], [(1000, 20.001)], [(1000, 400.001)]),
    ("ein Stillstand kurz nach dem Beginn: auch das kurze Stück davor zählt", [], [], [], [(950, 500)], [(1000, 950), (500, 0)], [(1000, 950), (500, 0)]),
    ("ein Stillstand gleich zu Beginn", [], [], [], [(999.5, 500)], [(500, 0)], [(500, 0)]),
    ("im Ausfall auch, was kürzer als eine Minute ist", [950], [], [], [], [(1000, 0)], [(1000, 950.001)]),
    ("im Ausfall unter einer Sekunde nicht", [999.5], [], [], [], [(1000, 0)], None),
])
async def test_belegte_zeit_im_ausfall(hass: HomeAssistant, db, fall, pakete, nach, puffer, still, liefert, im_ausfall) -> None:  # noqa: F811
    """0.1.65: Was noch aussteht, kann in einem Ausfall gekürzt werden. Ist die Platte dann voll, stimmte die Zusage nicht mehr."""
    s = await _s(hass, db)
    jetzt = dt_util.utcnow()
    vor = lambda alter: jetzt - alter * SEK  # noqa: E731
    s._lebend_bis, s._stillstand = vor(1000), [(vor(a), vor(b)) for a, b in still]
    s.puffer = [SimpleNamespace(zeit=vor(x), als_json=lambda: {}) for x in puffer]
    s.warteschlange.pakete = [SimpleNamespace(aeltester=vor(x), zeilen=[1], stand=SICHER) for x in pakete] + [SimpleNamespace(aeltester=None, zeilen=[], stand=SICHER)]
    s.nachliefern = [SimpleNamespace(von=vor(x), zeilen=1, als_json=lambda: {}) for x in nach] + [SimpleNamespace(von=None, zeilen=0, als_json=lambda: {})]
    for fehler, soll in ((0, liefert), (1, im_ausfall)):
        s._fehler_in_folge, gespeichert = fehler, []
        with patch.object(s._store, "async_save", _speichern(gespeichert)), patch("custom_components.lzs.schreiber_sicherung.dt_util.utcnow", return_value=jetzt):
            await s._sichern(mit_puffer=False)
        assert gespeichert[0].get("lebend") == (soll and [[vor(a).isoformat(), vor(b).isoformat()] for a, b in soll]), (fall, fehler)
    s._fehler_in_folge, s.warteschlange.pakete, s.nachliefern, s.puffer = 0, [], [], []


@pytest.mark.parametrize(("fall", "offen", "nachlieferung", "paket", "rest", "steht_drin", "rest_im_puffer"), [
    ("eine gewöhnliche", True, False, False, False, True, False), ("schon als Nachlieferung gesichert", True, True, False, False, False, False),
    ("aus einem Paket", True, False, True, False, False, False), ("der gerettete Rest, unterwegs", True, False, False, True, True, True),
    ("der gerettete Rest, noch im Puffer", False, False, False, True, False, True)])
async def test_offene_lieferung_und_rest_in_der_sicherung(hass: HomeAssistant, db, fall, offen, nachlieferung, paket, rest, steht_drin, rest_im_puffer) -> None:  # noqa: F811
    s = await _s(hass, db)
    lief, zeile = _lief(), _z(5, 7.0)
    if offen:
        s.offen = lief
    s.nachliefern = [lief] if nachlieferung else []
    s._offen_paket = object() if paket else None
    if rest:
        s._rest = (lief.id if offen else uuid.uuid4(), [zeile])
        s.puffer = [] if offen else [zeile]
    for beim_beenden in (True, False):
        gespeichert = []
        with patch.object(s._store, "async_save", _speichern(gespeichert)):
            await s._sichern(mit_puffer=beim_beenden)
        aus = gespeichert[0]
        if beim_beenden:
            assert (aus["offen"] is not None) is steht_drin, fall
            assert aus["puffer"] == ([zeile.als_json()] if rest and not offen else [])
        else:
            assert "offen" not in aus and aus.get("puffer") == ([zeile.als_json()] if rest_im_puffer else None), "der Rest steht sonst nirgends"
        assert (s._rest is not None) is rest
    s.offen, s.nachliefern, s._offen_paket, s._rest, s.puffer = None, [], None, None, []


async def test_ohne_aufzeichnung_nichts_behaupten(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._lebend_bis = dt_util.utcnow() - 3600 * SEK
    for passiv in (False, True):
        gespeichert = []
        with patch.object(s._store, "async_save", _speichern(gespeichert)), patch.object(type(s), "passiv", property(lambda _s, p=passiv: p)):
            await s._sichern(mit_puffer=True)
        assert ("lebend" in gespeichert[0]) is not passiv


async def test_sicherung_scheitert(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    s._nur_in_datei, s._rest = {"x"}, (uuid.uuid4(), [_z()])
    with patch.object(s._store, "async_save", AsyncMock(side_effect=OSError("voll"))), pytest.raises(OSError):
        await s._sichern(mit_puffer=False)
    assert s._sicherung_offen is True and s._nur_in_datei == {"x"} and s._rest is not None
    with patch.object(s._store, "async_save", AsyncMock()):
        await s._sichern(mit_puffer=False)
    assert s._sicherung_offen is False and s._nur_in_datei == set() and s._rest is None, "der Rest ist inzwischen geliefert"


async def test_unlesbares_steht_in_der_meldung(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    await _pakete(s, 1, 0, 2 * MB)
    await s._warteschlange_begrenzen()
    assert "unlesbar" not in s.stats["letzter_fehler"]
    s._warteschlange_voll_gemeldet, s.warteschlange.unlesbar, s.warteschlange.unlesbar_groesse = False, ["a", "b"], 3 * MB
    await s._warteschlange_begrenzen()
    assert "davon 3 MB in unlesbaren Dateien (2)" in s.stats["letzter_fehler"]
    s.warteschlange.unlesbar_groesse = 0


# ------------------------------------------------------------------ Aus einem Paket wird eine Lieferung

A, B, ALT = "sensor.a", "sensor.b", "sensor.alt"


@pytest.mark.parametrize(("fall", "zeilen", "stand", "ergebnis", "offen", "zurueck", "paket", "quarantaene"), [
    ("alles geht", [A, B], {}, True, [A, B], [], [A, B], []),
    ("eine Entität bekannt unbrauchbar", [A, B], {"bekannt": [B]}, True, [A], [B], [A], []),
    ("alle bekannt unbrauchbar", [B, B], {"bekannt": [B]}, True, None, [B, B], None, []),
    ("eine andere ist unbrauchbar", [A], {"bekannt": [B]}, True, [A], [], [A], []),
    ("eine lässt sich nicht registrieren", [A, B], {"abgelehnt": [B]}, True, [A], [B], [A], []),
    ("keine lässt sich registrieren", [B, B], {"abgelehnt": [B]}, True, None, [B, B], None, []),
    ("db-server weg", [A, B], {"weg": True}, False, None, [], [A, B], []),
    ("ein Teil ist zu alt", [ALT, A], {}, True, [A], [], [ALT, A], [ALT]),
    ("alles zu alt", [ALT, ALT], {}, True, None, [], None, [ALT, ALT]),
    ("alles zu alt, Quarantäne nicht auf der Platte", [ALT], {"voll": True}, True, None, [], None, [ALT]),
    ("ein Teil zu alt, Quarantäne nicht auf der Platte", [ALT, A], {"voll": True}, True, [A], [], [ALT, A], [ALT]),
])
async def test_paket_bilden(hass: HomeAssistant, db, fall, zeilen, stand, ergebnis, offen, zurueck, paket, quarantaene) -> None:  # noqa: F811
    s = await _s(hass, db)
    p = await s.warteschlange.ablegen([_z(9 * 86400 if e == ALT else 60 - i, float(i), e) for i, e in enumerate(zeilen)])
    s._zurueck_grund = {e: "zu lang" for e in stand.get("bekannt", [])}
    s._zurueck_versuch = dt_util.utcnow() + 600 * SEK if s._zurueck_grund else None
    echt = db.entitaeten_registrieren

    async def registrieren(neue):
        if stand.get("weg"):
            raise ConnectionError("weg")
        if any(e in stand.get("abgelehnt", []) for e, *_ in neue):
            raise asyncpg.exceptions.DataError("zu lang")
        return await echt(neue)

    db.entitaeten_registrieren = registrieren
    s._register = {}
    with (patch.object(s._store, "async_save", AsyncMock(side_effect=OSError("voll") if stand.get("voll") else None)),
          patch.object(s.warteschlange, "ersetzen", AsyncMock(side_effect=s.warteschlange.ersetzen)) as neu_geschrieben, patch.object(s, "_zurueck_erholt") as erholt):
        assert await s._paket_bilden(p) is ergebnis, fall
    assert neu_geschrieben.await_count == bool(zurueck), "die Datei nur neu schreiben, wenn etwas herausfällt"
    assert erholt.call_count == (ergebnis and (offen is not None or bool(quarantaene))), "vielleicht ging eine zurückgestellte Entität diesmal"
    name = {v[0]: k for k, v in db.register.items()}
    assert (None if s.offen is None else [name[d[1]] for d in s.offen.datensaetze]) == offen
    assert [z.entity_id for z in s._zurueck] == zurueck and [name[d[1]] for q in s.quarantaene for d in q.datensaetze] == quarantaene
    assert ([z.entity_id for z in p.zeilen] if p in s.warteschlange.pakete else None) == paket
    if offen:
        assert s.offen.id == p.id and s._offen_paket is p and s.offen.namen
    if quarantaene:
        assert [q.id for q in s.quarantaene] == [uuid.uuid5(p.id, "zu_alt")], "immer dieselbe, auch nach einem Absturz"
        assert (p.id in s._nur_in_datei) is bool(stand.get("voll"))
    assert bool(s.warteschlange.zu_loeschen) is (stand.get("voll") is True and offen is None), "die Datei bleibt, bis die Quarantäne auf der Platte steht"
    assert s._fehler_in_folge == (0 if ergebnis else 1)
    (s.offen, s._offen_paket, s.quarantaene, s._zurueck, s._zurueck_grund, s._sicherung_offen, s._nur_in_datei, s._fehler_in_folge,
     s.warteschlange.zu_loeschen) = None, None, [], [], {}, False, set(), 0, []


@pytest.mark.parametrize(("fall", "nur_in_datei", "darf", "sichern", "geloescht"), [
    ("nichts hängt daran", False, True, None, True), ("Sicherung klappt jetzt", True, True, None, True),
    ("Sicherung klappt wieder nicht", True, True, OSError("voll"), False), ("noch zu früh für einen Versuch", True, False, None, False)])
async def test_paket_erledigt(hass: HomeAssistant, db, fall, nur_in_datei, darf, sichern, geloescht) -> None:  # noqa: F811
    s = await _s(hass, db)
    p = await s.warteschlange.ablegen([_z()])
    lief = _lief()
    s._offen_paket = p
    await s._paket_erledigt(lief)
    assert s.warteschlange.pakete == [p] and s._offen_paket is None, "eine andere Lieferung"
    lief.id, s._offen_paket = p.id, p
    if nur_in_datei:
        s._nur_in_datei = {p.id}

    gespeichert = []

    async def async_save(d):
        gespeichert.append(d)
        if sichern:
            raise sichern

    s.puffer = [_z()]
    with patch.object(s._store, "async_save", async_save), patch.object(type(s._store), "darf_wieder", property(lambda _s: darf)):
        await s._paket_erledigt(lief)
    assert len(gespeichert) == (nur_in_datei and darf) and not any("puffer" in d for d in gespeichert), "der Puffer käme nach einem Absturz sonst doppelt"
    assert s.warteschlange.pakete == [] and s._offen_paket is None and bool(s.warteschlange.zu_loeschen) is not geloescht, fall
    s.warteschlange.zu_loeschen, s._nur_in_datei, s._sicherung_offen, s.puffer = [], set(), False, []


# ------------------------------------------------------------------ Beim Start wieder einlesen

async def test_gespeichertes_lesen_teil_fuer_teil(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db)
    lief, zeile = _lief(), _z()
    von, bis = dt_util.utcnow() - 600 * SEK, dt_util.utcnow()
    gut = {"lieferungen": [lief.als_json()], "nachliefern": [lief.als_json()], "offen": lief.als_json(), "puffer": [zeile.als_json()],
           "pakete": [Paket([zeile]).als_json()], "lebend": [[von.isoformat(), bis.isoformat()]], "ziel": "a/b"}
    abgelegt: list = []

    async def lesen(roh):
        abgelegt.clear()
        s._sicherung_offen = False
        with patch.object(s._store, "async_load", AsyncMock(return_value=roh)), patch.object(s, "_unlesbares_ablegen", _speichern(abgelegt)):
            aus = await s._gespeichertes_lesen()
        return {k: len(v) if isinstance(v, list) else v for k, v in aus.items()}, [x["teil"] for x in (abgelegt[0] if abgelegt else [])]

    voll = {"lebend": 1, "lieferungen": 1, "nachliefern": 1, "offen": 1, "puffer": 1, "pakete": 1, "ziel": "a/b"}
    leer = {**{k: 0 for k in voll}, "ziel": None}
    assert await lesen(gut) == (voll, []) and s._sicherung_offen is False
    assert await lesen(None) == (leer, []) and await lesen({}) == (leer, []) and await lesen({**gut, "offen": None}) == ({**voll, "offen": 0}, [])
    assert await lesen([1, 2]) == (leer, ["alles"]) and s._sicherung_offen is True, "im nächsten Takt ohne das Unlesbare neu schreiben"
    assert await lesen({**gut, "ziel": 5}) == ({**voll, "ziel": None}, [])
    assert await lesen({**gut, "puffer": "kaputt"}) == ({**voll, "puffer": 0}, ["puffer"])
    assert await lesen({**gut, "puffer": [zeile.als_json(), [1], zeile.als_json()]}) == ({**voll, "puffer": 2}, ["puffer"]), "der Rest gilt"
    ohne_zone = {**Paket([zeile]).als_json(), "erstellt": "2026-12-25T01:00:00"}
    assert await lesen({**gut, "pakete": [ohne_zone, Paket([zeile]).als_json(), {"id": "x"}]}) == (voll, ["pakete", "pakete"])
    for spanne in ([bis.isoformat(), von.isoformat()], [von.isoformat(), von.isoformat()], [von.isoformat()], ["2026-12-25T01:00:00", bis.isoformat()],
                   [von.isoformat(), "2026-12-26T01:00:00"], ["2026-12-25T01:00:00", "2026-12-26T01:00:00"], 5, ["x", "y"]):
        assert await lesen({**gut, "lebend": [spanne]}) == ({**voll, "lebend": 0}, ["lebend"]), spanne


async def test_unlesbares_wird_gesammelt(hass: HomeAssistant, db, hass_storage) -> None:  # noqa: F811
    s = await _s(hass, db)
    name = f"lzs_{s.entry_id}_unlesbar"
    a, b = {"teil": "puffer", "grund": "x", "inhalt": 1}, {"teil": "lebend", "grund": "y", "inhalt": 2}
    await s._unlesbares_ablegen([a])
    await s._unlesbares_ablegen([b])
    assert hass_storage[name]["data"] == [a, b]
    await s._unlesbares_ablegen([a, b])
    assert hass_storage[name]["data"] == [a, b], "jedes einmal, und das Alte bleibt"
    await s._unlesbares_ablegen([{"teil": "p", "grund": "z", "inhalt": i} for i in range(1000)])
    assert len(hass_storage[name]["data"]) == UNLESBAR_MAX and hass_storage[name]["data"][-1]["inhalt"] == 999, "höchstens so viele, die jüngsten"
    hass_storage[name]["data"] = "kaputt"
    await s._unlesbares_ablegen([a])
    assert hass_storage[name]["data"] == [a]
