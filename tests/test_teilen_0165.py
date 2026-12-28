"""0.1.65: Eine Lieferung mit unbrauchbaren Zeilen wird geteilt, bis nur diese übrig sind – auch wenn dabei etwas dazwischenkommt."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import HALBIEREN_MAX_AUFRUFE, HALBIEREN_REST_AUFRUFE
from custom_components.lzs.db import Lieferung

from test_integration import FalscheDB, _einrichten, _liefern


@pytest.fixture
def db():
    db = FalscheDB()
    db.register.update({"sensor.z": (7, "letzter", None), "sensor.neu": (8, "letzter", None)})
    db.lz = []

    async def lebenszeichen(von, bis):
        db._pruefen()
        db.lz.append((von, bis))

    db.lebenszeichen = lebenszeichen
    return db


def _zeilen(nr, werte, ab=None):
    t = ab or dt_util.utcnow() - timedelta(hours=1)
    return [(t + timedelta(seconds=i), nr, float(w), None, None) for i, w in enumerate(werte)]


def _werte(db) -> list[float]:
    return sorted(w for w, _ in db.werte("sensor.z"))


async def test_wenige_unbrauchbare_unter_vielen(hass: HomeAssistant, db) -> None:
    """Vorher reichten die Aufrufe bei 600 Zeilen nur für eine unbrauchbare; der Rest blieb liegen und galt als lückenlos."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    schlecht = {17.0, 18.0, 300.0, 451.0, 599.0}
    db.fehler_werte = schlecht
    s.offen = Lieferung(_zeilen(7, range(600)))
    for _ in range(3):
        await _liefern(hass, entry)
    assert sorted(r[2] for l in s.quarantaene for r in l.datensaetze) == sorted(schlecht)
    assert _werte(db) == [float(i) for i in range(600) if i not in schlecht]
    assert s._verworfen_zeiten == []


async def test_dienst_kreist_alle_ein(hass: HomeAssistant, db) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.fehler_werte = {17.0, 300.0, 451.0}
    s.quarantaene = [Lieferung(_zeilen(7, range(600)))]
    erg = await s.quarantaene_wiederholen()
    assert erg["zeilen_mit_datenfehler"] == 3 and len(_werte(db)) == 597


async def test_zu_viele_unbrauchbare(hass: HomeAssistant, db) -> None:
    """Mehr, als sich mit vertretbar vielen Aufrufen finden lassen: Der Rest bleibt liegen, und seine Zeit ist eine Lücke."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.fehler_werte = {float(i) for i in range(0, 2000, 2)}
    s.offen = Lieferung(_zeilen(7, range(1999)))
    vorher = db.liefer_aufrufe
    for _ in range(3):
        await _liefern(hass, entry)
    assert db.liefer_aufrufe - vorher <= 3 + HALBIEREN_MAX_AUFRUFE + HALBIEREN_REST_AUFRUFE + 3
    da, quarantaene = set(_werte(db)), {r[2]: r[0] for l in s.quarantaene for r in l.datensaetze}
    assert da | set(quarantaene) == {float(i) for i in range(1999)} and not da & set(quarantaene)
    for w, zeit in quarantaene.items():
        if w not in db.fehler_werte:
            assert any(a <= zeit <= b for a, b in s._verworfen_zeiten), "fehlt in der DB, gilt aber als lückenlos"


@pytest.mark.parametrize("ursache_bleibt", [True, False])
@pytest.mark.parametrize("nach", range(0, 9))
async def test_ha_weg_mittendrin(hass: HomeAssistant, db, nach: int, ursache_bleibt: bool) -> None:
    """HA stürzt nach jedem denkbaren Schritt des Teilens ab. Nach dem Start geht es von selbst weiter, und nichts kommt doppelt –
    auch nicht, wenn der db-server die unbrauchbare Zeile inzwischen annimmt."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.fehler_werte = {8.0}
    s.offen = Lieferung(_zeilen(7, range(1, 13)))
    for _ in range(2):
        await _liefern(hass, entry)
    original, n = db.liefern, {"n": 0}

    class Weg(BaseException):
        pass

    async def liefern(lief):
        n["n"] += 1
        if n["n"] > nach + 1:       # der erste ist der dritte Versuch mit der ganzen Lieferung
            raise Weg
        return await original(lief)

    with patch.object(db, "liefern", side_effect=liefern):
        try:
            await _liefern(hass, entry)
        except Weg:
            pass
    gesichert = await s._store.async_load()
    mittendrin = n["n"] > nach + 1
    assert any(l.get("teilen") for l in gesichert["lieferungen"]) == mittendrin
    s.abmelden()
    db.lz.clear()
    if not ursache_bleibt:
        db.fehler_werte = set()
    # neuer Start mit dem, was auf der Platte stand
    async def nichts():
        return None
    with patch.object(s, "stoppen", side_effect=nichts):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await s._store.async_save(gesichert)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    s._lebend_frueher = [(dt_util.utcnow() - timedelta(hours=2), dt_util.utcnow() - timedelta(minutes=30))]
    s.offen = Lieferung(_zeilen(8, [1]))
    await _liefern(hass, entry)
    erwartet = [float(i) for i in range(1, 13) if i != 8 or (mittendrin and not ursache_bleibt)]
    assert _werte(db) == erwartet
    assert [r[2] for l in s.quarantaene for r in l.datensaetze] == ([8.0] if 8.0 not in erwartet else [])
    assert not any(q.teilen for q in s.quarantaene)
    assert any(b - a > timedelta(hours=1) for a, b in db.lz), "die Zeit davor ist jetzt vollständig und wird gemeldet"


async def test_lebenszeichen_wartet(hass: HomeAssistant, db) -> None:
    """Solange brauchbare Zeilen in der Quarantäne liegen, behauptet kein Lebenszeichen „alles da“."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief = Lieferung(_zeilen(7, range(4)))
    lief.teilen = True
    s.quarantaene = [lief]
    original = db.fehlende_datensaetze
    async def weg(_l):
        raise ConnectionError("db-server weg")
    db.fehlende_datensaetze = weg
    db.lz.clear()
    s._lebend_frueher = [(dt_util.utcnow() - timedelta(hours=2), dt_util.utcnow() - timedelta(minutes=30))]
    s._lebenszeichen_zuletzt = None
    s.offen = Lieferung(_zeilen(8, [1]))
    await _liefern(hass, entry)
    assert db.lz == [] and s.quarantaene == [lief] and lief.teilen and s._fehler_in_folge == 1
    db.fehlende_datensaetze = original
    s.offen = Lieferung(_zeilen(8, [2], dt_util.utcnow() - timedelta(minutes=5)))
    await _liefern(hass, entry)
    assert s.quarantaene == [] and _werte(db) == [0.0, 1.0, 2.0, 3.0] and len(db.lz) >= 1


async def test_zu_alt_bleibt_liegen(hass: HomeAssistant, db) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief = Lieferung(_zeilen(7, range(4), dt_util.utcnow() - timedelta(days=20)))
    lief.teilen = True
    s.quarantaene = [lief]
    s.offen = Lieferung(_zeilen(8, [1]))
    await _liefern(hass, entry)
    assert s.quarantaene == [lief] and not lief.teilen and s._verworfen_zeiten


async def test_andere_stoerung_haelt_nichts_auf(hass: HomeAssistant, db) -> None:
    """Weder Verbindung noch Daten: Der Eintrag bleibt ganz liegen, seine Zeit ist eine Lücke, und alles andere läuft weiter."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief = Lieferung(_zeilen(7, range(4)))
    lief.teilen = True
    s.quarantaene = [lief]
    async def kaputt(_l):
        raise RuntimeError("unerwartet")
    db.fehlende_datensaetze = kaputt
    s.offen = Lieferung(_zeilen(8, [1]))
    await _liefern(hass, entry)
    assert s.quarantaene == [lief] and not lief.teilen and s._verworfen_zeiten and s._fehler_in_folge == 0


def test_vormerkung_uebersteht_die_platte() -> None:
    lief = Lieferung(_zeilen(7, range(2)))
    assert "teilen" not in lief.als_json()
    lief.teilen = True
    assert Lieferung.aus_json_geprueft(lief.als_json()).teilen is True
    assert Lieferung.aus_json_geprueft({**lief.als_json(), "teilen": "ja"}).teilen is False


async def test_volle_platte_nur_diese_zeit_ist_eine_luecke(hass: HomeAssistant, db, freezer) -> None:
    """Solange die Platte voll ist, darf nicht geteilt werden (0.1.63). Das Lebenszeichen für alles danach geht trotzdem raus, und
    ist wieder Platz, kommen die brauchbaren Zeilen von selbst."""
    from test_ablage_0163 import platte_voll

    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.fehler_werte = {2.0}
    freezer.tick(60)
    von = dt_util.utcnow()
    freezer.tick(30)
    s.offen = Lieferung(_zeilen(7, range(5), von))
    with platte_voll():
        for _ in range(3):
            await _liefern(hass, entry)
        assert s.offen is None and [(q.zeilen, q.teilen) for q in s.quarantaene] == [(5, True)] and _werte(db) == []
        for w in range(50, 54):
            freezer.tick(61)
            hass.states.async_set("sensor.neu", str(w))          # es geht normal weiter
            await hass.async_block_till_done()
            await _liefern(hass, entry)
        assert db.lz[-1][1] == dt_util.utcnow(), "danach ist alles da"
        assert not any(a < von + timedelta(seconds=k) < b for a, b in db.lz for k in range(1, 4)), "nur diese Zeit nicht"
    freezer.tick(3700)                          # so lange kann es bis zum nächsten Versuch auf der Platte dauern
    for _ in range(3):
        freezer.tick(61)
        await _liefern(hass, entry)
    assert _werte(db) == [0.0, 1.0, 3.0, 4.0] and [[r[2] for r in q.datensaetze] for q in s.quarantaene] == [[2.0]]


async def test_db_server_weg_beim_teilen_dann_platte_voll(hass: HomeAssistant, db, freezer) -> None:
    """Beides nacheinander: Auch dann wartet das Lebenszeichen nicht auf die Platte."""
    from test_ablage_0163 import platte_voll

    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    freezer.tick(60)
    von = dt_util.utcnow()
    freezer.tick(30)
    lief = Lieferung(_zeilen(7, range(5), von))
    lief.teilen = True
    s.quarantaene = [lief]
    assert s._teilen_abwarten() is True and s._verworfen_zeiten == []
    with platte_voll():
        s._sicherung_offen = True
        freezer.tick(5)
        await _liefern(hass, entry)
        assert s._store.gestoert and s._teilen_abwarten() is False and len(s._verworfen_zeiten) == 1
        freezer.tick(61)
        await _liefern(hass, entry)
        assert db.lz[-1][1] == dt_util.utcnow()
    lief.teilen = False
    assert s._teilen_abwarten() is False


# ------------------------------------------------------------------ Einzelschritte als Wahrheitstafel (Lücken aus tests_extern/mutation)

def _mit_vormerkung(werte, nr=7, **mehr) -> Lieferung:
    lief = Lieferung(_zeilen(nr, werte), **mehr)
    lief.teilen = True
    return lief


@pytest.mark.parametrize("weg", [False, True])
async def test_nach_dem_teilen_geht_es_im_selben_lauf_weiter(hass: HomeAssistant, db, weg: bool) -> None:
    """Klappt das Teilen, kommt gleich die nächste Lieferung dran. Ist der db-server mittendrin weg, ist für diesen Lauf Schluss."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.fehler_werte = {2.0}
    lief = s.offen = Lieferung(_zeilen(7, range(5)))
    for _ in range(2):
        await _liefern(hass, entry)
    hass.states.async_set("sensor.neu", "99")
    await hass.async_block_till_done()
    echt, gesendet = db.liefern, []

    async def liefern(l):
        gesendet.append([d[2] for d in l.datensaetze])
        if weg and l.zeilen < 5:
            raise ConnectionError("weg")
        return await echt(l)

    db.liefern = liefern
    await _liefern(hass, entry)
    assert gesendet[0] == [0.0, 1.0, 2.0, 3.0, 4.0] and gesendet.count(gesendet[0]) == 1, "nicht noch einmal ganz"
    if weg:
        assert gesendet[1:] == [[0.0, 1.0]] and [z.wert_num for z in s.puffer] == [99.0] and s._fehler_in_folge > 0
        assert s.quarantaene == [lief] and lief.teilen and s._verworfen_zeiten == []
    else:
        assert gesendet[-1] == [99.0] and s.puffer == [] and _werte(db) == [0.0, 1.0, 3.0, 4.0]


async def test_eine_einzelne_zeile_haelt_nichts_auf(hass: HomeAssistant, db) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.fehler_werte = {2.0}
    s.offen = Lieferung(_zeilen(7, [2]))
    for _ in range(2):
        await _liefern(hass, entry)
    hass.states.async_set("sensor.neu", "99")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [(q.zeilen, q.teilen) for q in s.quarantaene] == [(1, False)] and s.puffer == [] and s._verworfen_zeiten == []


async def test_vorgemerktes_schon_ganz_da(hass: HomeAssistant, db) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief = _mit_vormerkung(range(4))
    db.messung += [tuple(d) for d in lief.datensaetze]
    s.quarantaene = [lief]
    vorher = db.liefer_aufrufe
    await s._angefangene_teilen()
    assert s.quarantaene == [] and db.liefer_aufrufe == vorher and s._verworfen_zeiten == [] and _werte(db) == [0.0, 1.0, 2.0, 3.0]


@pytest.mark.parametrize(("fehler", "zweite_kommt"), [(RuntimeError("Funktion fehlt"), True), (ConnectionError("weg"), False)])
async def test_zwei_vorgemerkte(hass: HomeAssistant, db, fehler: Exception, zweite_kommt: bool) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    erste, zweite = _mit_vormerkung(range(3)), _mit_vormerkung(range(10, 13))
    s.quarantaene = [erste, zweite]
    echt, gefragt = db.fehlende_datensaetze, []

    async def fehlende(l):
        gefragt.append(l)
        if l is erste:
            raise fehler
        return await echt(l)

    db.fehlende_datensaetze = fehlende
    await s._angefangene_teilen()
    if zweite_kommt:
        assert s.quarantaene == [erste] and not erste.teilen and len(s._verworfen_zeiten) == 1, "bleibt ganz, ihre Zeit ist eine Lücke"
        assert _werte(db) == [10.0, 11.0, 12.0] and s._fehler_in_folge == 0
    else:
        assert s.quarantaene == [erste, zweite] and erste.teilen and zweite.teilen and gefragt == [erste]
        assert _werte(db) == [] and s._verworfen_zeiten == [] and s._fehler_in_folge == 1
    s.quarantaene = []


async def test_vorgemerktes_nach_einem_wechsel_der_datenbank(hass: HomeAssistant, db) -> None:
    """In der neuen Datenbank hat die Entität eine andere Nummer. Es zählt der Name."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    s.quarantaene = [_mit_vormerkung(range(3), nr=55, namen={55: ["sensor.z", None, "letzter"]})]
    await s._angefangene_teilen()
    assert s.quarantaene == [] and _werte(db) == [0.0, 1.0, 2.0] and {r[1] for r in db.messung} == {7}


async def test_in_quarantaene_ersetzt_dieselbe(hass: HomeAssistant, db) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    andere, lief = Lieferung(_zeilen(7, [1])), Lieferung(_zeilen(7, range(3)))
    s.quarantaene = [Lieferung(_zeilen(7, range(3)), id=lief.id), andere]
    await s._in_quarantaene(lief)
    assert s.quarantaene == [andere, lief] and s.quarantaene[1] is lief and s.stats["schreibfehler"] == 1
    s.quarantaene = []


@pytest.mark.parametrize(("liegt_schon", "sicherung_offen", "darf", "speichert"), [
    (False, False, True, True), (False, True, False, True), (True, False, True, False), (True, True, True, True), (True, True, False, False)])
async def test_zu_altes_beiseite(hass: HomeAssistant, db, liegt_schon, sicherung_offen, darf, speichert) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief, fremd = Lieferung(_zeilen(7, range(3))), Lieferung(_zeilen(7, [9]))
    s.quarantaene = [fremd, *([Lieferung(lief.datensaetze, id=lief.id)] if liegt_schon else [])]
    s._sicherung_offen, vorher = sicherung_offen, s.stats["zu_alt_abgetrennt"]
    with (patch.object(s, "_quarantaene_speichern") as speichern, patch.object(type(s._store), "darf_wieder", property(lambda _s: darf))):
        await s._alt_in_quarantaene(lief)
    assert [q.id for q in s.quarantaene] == [fremd.id, lief.id], "nur einmal"
    assert speichern.call_count == (1 if speichert else 0)
    assert s.stats["zu_alt_abgetrennt"] - vorher == (0 if liegt_schon else 3) and len(s._verworfen_zeiten) == 1
    assert liegt_schon or s.quarantaene[-1].letzter_fehler.startswith("zu alt")
    s.quarantaene, s._sicherung_offen = [], False


async def test_dienst_sendet_zuerst_ganz_und_zaehlt_richtig(hass: HomeAssistant, db) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    s.quarantaene = [Lieferung(_zeilen(7, range(8)))]
    vorher = db.liefer_aufrufe
    erg = await s.quarantaene_wiederholen()
    assert db.liefer_aufrufe - vorher == 1 and (erg["geliefert"], erg["verbleibend"], erg["zeilen_mit_datenfehler"]) == (1, 0, 0)
    db.fehler_werte = {50.0, 61.0}
    s.quarantaene = [Lieferung(_zeilen(7, [50])), Lieferung(_zeilen(7, [60, 61]))]
    erg = await s.quarantaene_wiederholen()
    assert (erg["geliefert"], erg["verbleibend"], erg["zeilen_mit_datenfehler"]) == (1, 2, 2), "die erste brachte nichts"
    assert [[d[2] for d in q.datensaetze] for q in s.quarantaene] == [[50.0], [61.0]]
    s.quarantaene = []


@pytest.mark.parametrize(("fall", "fehler", "ergebnis", "teilen", "in_folge"), [
    ("klappt", None, True, False, 0), ("db-server weg", ConnectionError("weg"), False, True, 1), ("etwas anderes", RuntimeError("Funktion fehlt"), True, False, 0)])
async def test_isolieren(hass: HomeAssistant, db, fall, fehler, ergebnis: bool, teilen: bool, in_folge: int) -> None:
    """Ist nur der db-server weg, bleibt die Lieferung vorgemerkt. Scheitert es an etwas anderem, bleibt sie ganz und ist eine Lücke."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief = _mit_vormerkung(range(4))
    s.quarantaene, db.fehler_werte, echt = [lief], {2.0}, db.liefern

    async def liefern(l):
        if fehler:
            raise fehler
        return await echt(l)

    db.liefern = liefern
    assert await s._isolieren(lief) is ergebnis, fall
    assert s._fehler_in_folge == in_folge and [(q.zeilen, q.teilen) for q in s.quarantaene] == ([(4, teilen)] if fehler else [(1, False)])
    assert len(s._verworfen_zeiten) == (fehler is not None and not teilen)
    s.quarantaene, s._fehler_in_folge = [], 0


@pytest.mark.parametrize(("fall", "schon_da", "schlecht", "gesendet"), [
    ("nichts da, jetzt nimmt der db-server alles", 0, set(), [4]), ("die Hälfte ist schon da", 2, set(), [2]),
    ("nichts da, eine unbrauchbar", 0, {3.0}, [4, 2, 2, 1, 1]),
])
async def test_vorgemerktes_mit_moeglichst_wenigen_aufrufen(hass: HomeAssistant, db, fall, schon_da: int, schlecht: set, gesendet: list) -> None:
    """Erst ganz, dann geteilt, eine einzelne unbrauchbare Zeile nicht noch einmal. Fehlt noch alles, unter derselben Kennung."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    lief = _mit_vormerkung(range(4))
    db.messung += [tuple(d) for d in lief.datensaetze[:schon_da]]
    s.quarantaene, db.fehler_werte, echt, rufe = [lief], schlecht, db.liefern, []

    async def liefern(l):
        rufe.append(l)
        return await echt(l)

    db.liefern = liefern
    await s._angefangene_teilen()
    assert [l.zeilen for l in rufe] == gesendet and (rufe[0].id == lief.id) is (schon_da == 0), fall
    assert _werte(db) == [float(i) for i in range(4) if i not in schlecht] and [q.zeilen for q in s.quarantaene] == [1] * len(schlecht)
    s.quarantaene = []


async def test_dienst_laesst_liegen_was_nicht_hingehoert(hass: HomeAssistant, db) -> None:
    """Vor der Rohdatengrenze, zu alt oder schon da: nichts davon geht raus, und die Antwort zählt es richtig."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    jetzt = dt_util.utcnow()
    gesperrt, zu_alt, da = (Lieferung(_zeilen(7, range(2), jetzt - timedelta(days=d))) for d in (12, 8, 1))
    db.messung += [tuple(d) for d in da.datensaetze]
    s.quarantaene, vorher = [gesperrt, zu_alt, da], db.liefer_aufrufe
    assert await s.quarantaene_wiederholen() == {"geliefert": 0, "davon_teilweise": 0, "schon_vorhanden": 1, "verbleibend": 2, "gesperrt": 1, "zeilen_mit_datenfehler": 0}
    assert s.quarantaene == [gesperrt, zu_alt] and db.liefer_aufrufe == vorher and "Rohdatengrenze" in gesperrt.letzter_fehler
    assert await s.quarantaene_wiederholen(auch_alte=True) == {"geliefert": 1, "davon_teilweise": 0, "schon_vorhanden": 0, "verbleibend": 1, "gesperrt": 1, "zeilen_mit_datenfehler": 0}
    assert s.quarantaene == [gesperrt] and db.liefer_aufrufe == vorher + 1
    s.quarantaene = []
