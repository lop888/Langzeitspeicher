"""Export: Anschluss an vorhandene Werte – Befunde der eigenen gründlichen Prüfung (Nacht 21./22.12.2026)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from homeassistant.core import HomeAssistant

from custom_components.lzs import ausgeben as a
from custom_components.lzs import ausgeben_logik as lg
from test_ausgeben_befunde import _einrichten, _kw, _zeilen
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    H,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_schreiben,
    auto_enable_custom_integrations,
    db,
)

T = datetime(2026, 12, 1, tzinfo=UTC)
M = timedelta(minutes=1)


def _st(paare):
    return [lg.Stunde(T + h * H, float(w), "wert") for h, w in paare]


def _roh(punkte, von, bis):
    return lg.RohZuwachs(True).stunden([(t, float(w), None, "wert") for t, w in punkte], von, bis)


# ------------------------------------------------------------------ Rohdaten über Ruhezeiten hinweg

def test_rohdaten_gelten_auch_nach_stunden_ohne_neuen_wert() -> None:
    """Akku: abends 1478 Wh, 15 Stunden Ruhe, dann in einer Stunde in kleinen Schritten auf 963 Wh. HA zieht 515 ab."""
    punkte = [(T + 10 * M, 1478)] + [(T + 15 * H + i * M, 1478 - 51.5 * (i + 1)) for i in range(10)]
    z = _roh(punkte, T, T + 17 * H)
    stunden = _st([(0, 1478), (15, 963)])      # die 14 Stunden dazwischen lässt der Export weg
    p = lg.plan_summe(stunden, {}, "fehlende", zuwachs=z)
    assert not p.unsicher and p.ruecksprunge == 0
    assert [r["sum"] for r in p.zeilen] == pytest.approx([0.0, -515.0])


def test_rohdaten_mit_luecke_dazwischen_gelten_nicht() -> None:
    lauf = lg.RohZuwachs(True)
    z = lauf.stunden([(T + M, 100.0, None, "wert"), (T + 2 * H, None, None, "ausfall"),
                      (T + 4 * H + M, 40.0, None, "wert")], T, T + 5 * H)
    p = lg.plan_summe(_st([(0, 100), (4, 40)]), {}, "fehlende", zuwachs=z)
    assert [r["sum"] for r in p.zeilen] == [0.0, 40.0], "nach dem Ausfall wie bisher aus den Stundenständen"


def test_zeile_vor_dem_zeitraum_schliesst_ueber_rohdaten_an() -> None:
    """Letzte HA-Zeile eine Stunde vor dem Zeitraum: verdeckter Rücksprung in der ersten Stunde (100 → 0 → 105)."""
    z = _roh([(T - 30 * M, 100), (T + 10 * M, 0), (T + 20 * M, 30), (T + 50 * M, 105)], T - H, T + H)
    vor = lg.Vorhanden(state=100.0, sum=50.0, zeit=T - H)
    p = lg.plan_summe(_st([(0, 105)]), {}, "fehlende", vor=vor, zuwachs=z)
    assert p.zeilen[0]["sum"] == pytest.approx(155.0)


# ------------------------------------------------------------------ Sperre nur, wo sie nötig ist

def test_vergangenheit_sperrt_keine_genau_bekannten_stunden() -> None:
    alt = [(h, w) for h, w in enumerate([2000, 1500, 1000, 2000, 1500, 1000])]
    vorhanden = {T + h * H: lg.Vorhanden(state=float(w), sum=float(w)) for h, w in alt}
    z = _roh([(T + 5 * H + 5 * M, 1000), (T + 6 * H + 5 * M, 960), (T + 6 * H + 9 * M, 910)], T + 5 * H, T + 7 * H)
    p = lg.plan_summe(_st([*alt, (6, 910)]), vorhanden, "fehlende", zuwachs=z)
    assert not p.unsicher and len(p.zeilen) == 1 and p.schon_da == 6
    assert p.zeilen[0]["sum"] == pytest.approx(910.0)
    # ohne Rohdaten für die neue Stunde bleibt sie gesperrt
    p = lg.plan_summe(_st([*alt, (6, 910)]), vorhanden, "fehlende")
    assert p.unsicher and not p.zeilen


def test_nichts_zu_schreiben_ist_nicht_unsicher() -> None:
    werte = [(h, w) for h, w in enumerate([2000, 1500, 1000, 2000, 1500, 1000])]
    vorhanden = {T + h * H: lg.Vorhanden(state=float(w), sum=float(w)) for h, w in werte}
    p = lg.plan_summe(_st(werte), vorhanden, "fehlende")
    assert not p.unsicher and p.schon_da == 6 and not p.zeilen


@pytest.mark.parametrize("seite", ["vor", "nach"])
def test_uebergang_zur_ha_zeile_wird_mitgeprueft(seite) -> None:
    """Füllstand, nur eine Stunde fehlt: 1344 → 963 zwischen HA-Zeile und der neuen Stunde."""
    if seite == "vor":
        kw = {"vor": lg.Vorhanden(state=1344.0, sum=10.0, zeit=T - H)}
        stunden = _st([(0, 963)])
    else:
        kw = {"nach": (T + H, lg.Vorhanden(state=963.0, sum=10.0))}
        stunden = _st([(0, 1344)])
    p = lg.plan_summe(stunden, {}, "fehlende", **kw)
    assert p.unsicher and p.unsicher_grund == lg.UNSICHER_FUELLSTAND and not p.zeilen


# ------------------------------------------------------------------ nur nötige Rohdaten

def test_rohstunden_nur_fehlende_und_ihre_nachbarn() -> None:
    v = {T + h * H: lg.Vorhanden(state=1.0, sum=1.0) for h in (0, 1, 3, 4)}
    alle = [T + h * H for h in range(6)]
    assert lg.rohstunden(alle, v, "fehlende") == ([T + h * H for h in (2, 3, 5)], T + H)
    assert lg.rohstunden(alle, v, "ueberschreiben") == (alle, None)
    assert lg.rohstunden(alle[:2], v, "fehlende") == ([], None)
    vor, nach = lg.Vorhanden(state=1.0, sum=1.0, zeit=T - 90 * H), (T + 30 * H, lg.Vorhanden(state=1.0, sum=1.0))
    assert lg.rohstunden([T], {}, "fehlende", vor, nach) == ([T, T + 30 * H], T - 90 * H)


async def test_rohdaten_reichen_ueber_eine_lange_ruhe_zurueck(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Drei Tage kein neuer Wert, danach springt der Zähler mitten in der Stunde zurück und steigt wieder
    (100 → 0 → 30 → 105). Der feste Vorlauf von 24 Stunden reichte nicht bis zum letzten Stand."""
    eid = "sensor.zaehler"
    t = _basis(90)
    werte = [99.0, 100.0] + [(100.0, "unveraendert")] * 72 + [105.0, 106.0]
    entry, aus, t = await _einrichten(hass, db, eid, werte, sc="total_increasing", einheit="kWh", t=t)
    db.roh[eid] = [(t + 5 * M, 99.0, None, "wert"), (t + H + 5 * M, 100.0, None, "wert"),
                   (t + 74 * H + 5 * M, 0.0, None, "wert"), (t + 74 * H + 9 * M, 30.0, None, "wert"),
                   (t + 74 * H + 50 * M, 105.0, None, "wert"), (t + 75 * H + 5 * M, 106.0, None, "wert")]
    await _export(hass, entry, **_kw(eid, t, 2))
    assert aus.stand["stunden_geschrieben"] == 2
    await _export(hass, entry, **_kw(eid, t, 76))
    zeilen = await _zeilen(hass, eid, t, 76)
    assert sorted(z.sum for z in zeilen.values()) == pytest.approx([0.0, 1.0, 106.0, 107.0])


async def test_zweiter_lauf_liest_keine_rohdaten(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    eid = "sensor.zaehler"
    t = _basis(30)
    werte = [100.0 + i for i in range(10)]
    entry, aus, t = await _einrichten(hass, db, eid, werte, sc="total_increasing", einheit="kWh", t=t)
    db.roh[eid] = [(t + i * H + 5 * M, w, None, "wert") for i, w in enumerate(werte)]
    await _export(hass, entry, **_kw(eid, t, 10))
    assert aus.stand["stunden_geschrieben"] == 10 and [x for x in db.aufrufe if x[3] == "roh"]
    db.aufrufe.clear()
    await _export(hass, entry, **_kw(eid, t, 10))
    assert (aus.stand["stunden_geschrieben"], aus.stand["schon_da"]) == (0, 10)
    assert not [x for x in db.aufrufe if x[3] == "roh"], "nichts zu schreiben – keine Rohdaten nötig"


async def test_fehler_mittendrin_zeigt_schon_geschriebenes(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                          monkeypatch) -> None:
    eid = "sensor.fehler"
    monkeypatch.setattr(a, "EXPORT_VERSUCHE", 1)
    entry, aus, t = await _einrichten(hass, db, eid, [1.0, 2.0, 3.0])

    async def kaputt(*args):
        raise ValueError("Nachlesen kaputt")

    monkeypatch.setattr(aus, "_nachpruefen", kaputt)
    await _export(hass, entry, **_kw(eid, t, 3))
    stand = aus.stand
    assert stand["zustand"] == "fehler" and "Nachlesen kaputt" in stand["fehler"]
    assert stand["stunden_ungeprueft"] == 3 and stand["teil"] is None
    assert len(await _zeilen(hass, eid, t, 3)) == 3
