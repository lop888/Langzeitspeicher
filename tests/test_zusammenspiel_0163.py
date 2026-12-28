"""0.1.63: Vier Fehler, die erst auftraten, wenn zwei Störungen zusammenkamen (gefunden mit test_zufall_alles_0163.py)."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import DATENFEHLER_VERSUCHE
from custom_components.lzs.db import Lieferung
from custom_components.lzs.schreiber import Zeile
from custom_components.lzs.warteschlange import Paket

from test_ablage_0163 import _absturz, _starten, platte_voll
from test_integration import FalscheDB, _einrichten, _liefern
from test_integration import db  # noqa: F401  (Fixture)
from test_lebenszeichen_0135 import _mit_lebenszeichen

MIN = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def _uhr(freezer):
    freezer.move_to(datetime(2026, 12, 25, 3, 0, tzinfo=dt_util.UTC))


def _z(zeit: datetime, wert: float, eid: str = "sensor.a", wichtig: bool = False) -> Zeile:
    return Zeile(zeit, eid, wert, None, None, None, "letzter" if wichtig else "mittel", "W", wichtig)


async def _laufen(hass, entry, freezer, takte: int, s: int = 5) -> None:
    for _ in range(takte):
        freezer.tick(s)
        await _liefern(hass, entry)


@pytest.mark.parametrize("wo", ["nachlieferung", "paket"])
async def test_absturz_beim_stueckweisen_senden_nichts_doppelt(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer, wo) -> None:
    """Eine Lieferung mit einem unbrauchbaren Wert geht in Hälften raus. HA stürzt ab, nachdem die ersten angekommen sind."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall, db.fehler_werte = True, {3.0}
    if wo == "paket":
        s.puffer.append(_z(dt_util.utcnow(), 100.0))
        await _liefern(hass, entry)
    s.puffer += [_z(dt_util.utcnow() + timedelta(seconds=k), float(k)) for k in range(8)]
    await _liefern(hass, entry)
    freezer.tick(65)
    await _liefern(hass, entry)
    db.ausfall = False
    echt, teile = db.liefern, 0

    async def liefern(lief):
        nonlocal teile
        if teile >= 2 and lief.zeilen < 8:
            raise ConnectionError("HA ist weg")
        erg = await echt(lief)
        teile += lief.zeilen < 8 and lief.datensaetze[0][2] != 100.0
        return erg

    db.liefern = liefern
    await _laufen(hass, entry, freezer, DATENFEHLER_VERSUCHE + 2)
    assert teile == 2, "sonst prüft der Test nichts"
    await _absturz(hass, entry)
    db.liefern = echt
    await _starten(hass, entry, db)
    await _laufen(hass, entry, freezer, DATENFEHLER_VERSUCHE + 3, 61)
    s = entry.runtime_data.schreiber
    await s.quarantaene_wiederholen()
    werte = sorted(w[0] for w in db.werte("sensor.a") if w[0] != 100.0)
    assert werte == [0.0, 1.0, 2.0, 4.0, 5.0, 6.0, 7.0], werte
    assert [r[2] for q in s.quarantaene for r in q.datensaetze] == [3.0]


async def test_teile_haben_feste_kennungen(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    t = dt_util.utcnow()
    lief = Lieferung(datensaetze=[(t + timedelta(seconds=k), 1, 0.1 * k, None if k else "fünf", None) for k in range(4)])
    wieder = Lieferung.aus_json_geprueft(json.loads(json.dumps(lief.als_json())))
    a, b = lief.datensaetze[:2], wieder.datensaetze[:2]
    assert s._teil_id(lief, a) == s._teil_id(wieder, b) != s._teil_id(lief, lief.datensaetze[2:])
    assert s._teil_id(lief, a) != s._teil_id(Lieferung(datensaetze=lief.datensaetze), a), "gehört zu dieser Lieferung"
    assert s._teil_id(lief, a) != s._teil_id(lief, a[:1]), "anderer Inhalt, andere Kennung"


async def test_zweimal_stueckweise_gesendet_steht_einmal_da(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.register["sensor.a"], db.fehler_werte = (1, "mittel", "W"), {3.0}
    lief = Lieferung(datensaetze=[(dt_util.utcnow() + timedelta(seconds=k), 1, float(k), None, None) for k in range(8)])
    for _ in range(2):
        rest = await s._halbierend_liefern(lief, [100], erst_ganz=False)
        assert [r[2] for q in rest for r in q.datensaetze] == [3.0]
    assert sorted(r[2] for r in db.messung) == [0.0, 1.0, 2.0, 4.0, 5.0, 6.0, 7.0]


async def test_ganz_in_der_quarantaene_ist_eine_luecke(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    """Volle Platte: Eine Lieferung bleibt wegen eines Werts ganz in der Quarantäne. Dann ist dort nicht „alles da“."""
    lz = _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    await _laufen(hass, entry, freezer, 2)
    db.fehler_werte = {3.0}
    von = dt_util.utcnow()
    s.puffer += [_z(von + timedelta(seconds=k), float(k)) for k in range(5)]
    with platte_voll():
        await _laufen(hass, entry, freezer, DATENFEHLER_VERSUCHE + 2)
        assert [q.zeilen for q in s.quarantaene] == [5]
        for k in range(4):                                   # danach geht es normal weiter
            s.puffer.append(_z(dt_util.utcnow(), 50.0 + k))
            await _laufen(hass, entry, freezer, 1, 31)
    assert lz[-1][1] > von + MIN and not any(a < von + timedelta(seconds=k) < b for a, b in lz for k in range(1, 4))


async def test_zusage_erst_zuruecknehmen_dann_kuerzen(hass: HomeAssistant, db: FalscheDB, hass_storage, freezer) -> None:
    """Ausfall, Neustart, Warteschlange läuft über, Absturz: Auf der Platte darf nicht mehr stehen, dort sei alles da."""
    _mit_lebenszeichen(db)
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    db.ausfall = True
    for k in range(13 * 8):
        freezer.tick(5)
        s.puffer += [_z(dt_util.utcnow(), float(k)), _z(dt_util.utcnow(), float(k), "sensor.zaehler", True)]
        await _liefern(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _starten(hass, entry, db)
    s = entry.runtime_data.schreiber
    ablage = f"lzs_{entry.entry_id}_quarantaene"
    vorher = hass_storage[ablage]["data"]["lebend"]
    assert len(vorher) == 1
    p = s.warteschlange.pakete[2]
    echt, gesehen = s.warteschlange.ersetzen, []

    async def ersetzen(q, zeilen):
        gesehen.append([(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in hass_storage[ablage]["data"].get("lebend", [])])
        await echt(q, zeilen)

    mitte = p.aeltester + (p.juengster - p.aeltester) / 2
    with patch.object(s.warteschlange, "ersetzen", ersetzen), patch.object(type(s.warteschlange), "groesse", 10 ** 9):
        for q in s.warteschlange.pakete:
            q.groesse = 10 ** 7 if q is p else 10
            q.stufe = 0 if q is p else 9
        await s._warteschlange_begrenzen()
    assert gesehen and all(not any(a < mitte < b for a, b in stand) for stand in gesehen[-1:]), "vor dem Kürzen zurückgenommen"
    assert not any(a < mitte < b for a, b in s._lebend_frueher) and len(s._lebend_frueher) == 2


async def test_gekuerztes_paket_dazwischen_wird_nicht_ueberbrueckt(hass: HomeAssistant, db: FalscheDB) -> None:
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    t = dt_util.utcnow() - timedelta(hours=1)

    def paket(m: int, wichtig: bool) -> Paket:
        p = Paket(zeilen=[_z(t + m * MIN + timedelta(seconds=k), 1.0, wichtig=wichtig) for k in range(1, 60)])
        p.erstellt = t + (m + 1) * MIN
        return p

    s.warteschlange.pakete = [paket(0, False), paket(1, False), paket(2, True), paket(3, False), paket(4, False)]
    a, b = s._fruehere_zeiten([], None)
    assert a[1] <= t + 2 * MIN and b[0] >= t + 3 * MIN and b[1] == t + 5 * MIN
    s.warteschlange.pakete[2] = paket(2, False)
    assert len(s._fruehere_zeiten([], None)) == 1
    # was beim Beenden gesichert wurde, weiß es genauer
    s.warteschlange.pakete[2] = paket(2, True)
    assert s._fruehere_zeiten([(t, t + 5 * MIN)], None) == [(t, t + 5 * MIN)]
