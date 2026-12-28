"""Export: Füllstände, Zähler mit last_reset, negativer Beginn (Abgleich Test-HA ↔ produktive HA, 21.12.2026).

Gefunden in einem 30-Tage-Lauf: Der Akku-Inhalt eines B2500 kam auf +14.534 statt −761 Wh, die Stromkosten
auf 0,56 statt 81,59 €. Die Zahlenreihen hier sind den echten nachgebildet.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from homeassistant.components.recorder import get_instance, statistics
from homeassistant.core import HomeAssistant

from custom_components.lzs import ausgeben_logik as lg
from test_ausgeben_befunde import _einrichten, _kw, _zeilen
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    H,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_schreiben,
    _start,
    _vorschau,
    auto_enable_custom_integrations,
    db,
)

T = datetime(2026, 11, 21, tzinfo=UTC)
AKKU = [448.0, 900.0, 1478.0, 1344.0, 963.0, 448.0, 700.0, 1500.0, 2217.0, 1993.0, 1500.0, 900.0, 448.0]
KOSTEN = [0.4, 1.2, 2.0, 0.05, 0.9, 1.7, 0.02, 0.6]


def _st(werte, t=T):
    return [lg.Stunde(t + i * H, float(w), "wert") for i, w in enumerate(werte)]


# ------------------------------------------------------------------ Füllstand

def test_akku_inhalt_wird_nicht_summiert() -> None:
    p = lg.plan_summe(_st(AKKU), {}, "fehlende")
    assert p.unsicher and p.unsicher_grund == lg.UNSICHER_FUELLSTAND and p.zeilen == []
    # auch über 30 Tage, in denen es seltener als je 12 Stunden sinkt (so rutschte er zuerst durch)
    lang = []
    for tag in range(30):
        for h, w in ((8, 448.0), (12, 2240.0), (18, 1900.0), (22, 1200.0)):
            lang.append(lg.Stunde(T + timedelta(days=tag, hours=h), w, "wert"))
    p = lg.plan_summe(lang, {}, "fehlende")
    assert p.unsicher and p.unsicher_grund == lg.UNSICHER_FUELLSTAND


def test_ein_einzelner_flacher_rueckgang_im_kurzen_zeitraum() -> None:
    assert lg.plan_summe(_st([1000.0, 1344.0, 963.0]), {}, "fehlende").unsicher, "963 wäre als Neubeginn gezählt worden"
    # knapp unter dem vorigen Stand rechnet der Export wie HA (kein Neubeginn): das bleibt erlaubt
    p = lg.plan_summe(_st([38.0, 38.9, 38.8, 39.5]), {}, "fehlende")
    assert not p.unsicher and p.zeilen[-1]["sum"] == pytest.approx(1.5)


def test_kleine_wackler_eines_gesamtzaehlers_sind_erlaubt() -> None:
    """Der Wechselrichter meldet morgens ein paar Wh weniger als abends (Test-HA, 21.12.2026). HA zieht das ab."""
    werte = [1054353.0, 1054349.0, 1056962.0, 1056955.0, 1058679.0, 1058672.0, 1059373.0, 1059368.0, 1060143.0]
    p = lg.plan_summe([lg.Stunde(T + i * 24 * H, w, "wert") for i, w in enumerate(werte)], {}, "fehlende")
    assert not p.unsicher and p.ruecksprunge == 4 and len(p.zeilen) == 9
    assert p.zeilen[-1]["sum"] == pytest.approx(1060143.0 - 1054353.0)


def test_fuellstand_mit_rohdaten_wie_ha() -> None:
    """Mit Rohdaten ist jeder kleine Schritt bekannt: dann stimmt die Summe, und es wird geschrieben."""
    schritte = [1478.0 - 50 * i for i in range(20)]
    punkte = [(T + timedelta(minutes=15 * i), w, None, "wert") for i, w in enumerate(schritte)]
    lauf = lg.RohZuwachs(True)
    z = lauf.stunden(punkte, T, T + 5 * H)
    stunden = [lg.Stunde(T + h * H, schritte[4 * h + 3], "wert") for h in range(5)]
    p = lg.plan_summe(stunden, {}, "fehlende", zuwachs=z)
    assert not p.unsicher
    assert p.zeilen[-1]["sum"] - p.zeilen[0]["sum"] == pytest.approx(schritte[19] - schritte[3])


def test_echte_zaehler_bleiben_erlaubt() -> None:
    # Tageszähler, dazwischen zwei Tage mit kaum Verbrauch (flacher Rückgang um Mitternacht)
    werte = []
    for tag in range(30):
        ende = 0.3 if tag in (4, 11) else 9.0
        werte += [0.2, ende / 2, ende]
    stunden = [lg.Stunde(T + i * 8 * H, w, "wert") for i, w in enumerate(werte)]
    p = lg.plan_summe(stunden, {}, "fehlende")
    assert not p.unsicher and p.ruecksprunge >= 29 and len(p.zeilen) == 90
    assert lg.plan_summe(_st(AKKU), {}, "fehlende", unsicher_erlaubt=True).zeilen, "bewusst erzwungen geht"


# ------------------------------------------------------------------ last_reset

def test_kosten_mit_ruecksetzungen_unsicher() -> None:
    p = lg.plan_summe(_st(KOSTEN), {}, "fehlende", steigend=False)
    assert p.unsicher and p.unsicher_grund == lg.UNSICHER_LAST_RESET and not p.zeilen
    # Rücksetzung zwischen zwei Stundenständen, nur in den Rohdaten zu sehen
    roh = [(T, 1.0, None, "wert"), (T + timedelta(minutes=70), 2.0, None, "wert"),
           (T + timedelta(minutes=80), 0.0, None, "wert"), (T + timedelta(minutes=110), 2.4, None, "wert")]
    lauf = lg.RohZuwachs(False)
    lauf.stunden(roh, T, T + 2 * H)
    assert lauf.auf_null == {T + H: 1}
    assert not lg.plan_summe(_st([1.0, 2.4]), {}, "fehlende", steigend=False).unsicher
    assert lg.plan_summe(_st([1.0, 2.4]), {}, "fehlende", steigend=False, roh_auf_null=1).unsicher
    # HA hat zu seiner Statistik ein last_reset gespeichert
    vor = lg.Vorhanden(state=0.5, sum=3.0, last_reset=T - 9 * H)
    assert lg.plan_summe(_st([1.0, 2.4]), {}, "fehlende", steigend=False, vor=vor).unsicher


def test_bilanz_ohne_ruecksetzung_bleibt() -> None:
    werte = [5.8, 5.3, 4.4, 3.1, 1.9, 0.9, 0.2, 0.01, 0.8, 2.0, -0.5, -3.0, 1.0]
    p = lg.plan_summe(_st(werte), {}, "fehlende", steigend=False)
    assert not p.unsicher and p.zeilen[-1]["sum"] == pytest.approx(1.0 - 5.8)


def _ordnen(**mehr) -> lg.Einordnung:
    a = dict(meta=None, state_class="total", einheit_zustand="EUR", entitaet_vorhanden=True, lzs_art="letzter",
             lzs_einheit="EUR", neu_anlegen=True)
    return lg.einordnen(**{**a, **mehr})


def test_last_reset_der_entitaet() -> None:
    e = _ordnen(last_reset=True)
    assert e.art is None and e.grund == lg.GRUND_LAST_RESET
    assert _ordnen(last_reset=False).art == lg.ART_SUMME
    # Verbrauchszähler-Helfer: total_increasing mit last_reset – HA übergeht es dort
    assert _ordnen(last_reset=True, state_class="total_increasing").art == lg.ART_SUMME


async def test_last_reset_in_ha_wird_uebersprungen(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    eid = "sensor.kosten"
    t = _basis(100)
    db.register[eid] = (901, "letzter", "EUR")
    entry = await _start(hass, db)
    attr = {"state_class": "total", "unit_of_measurement": "EUR", "device_class": "monetary",
            "last_reset": t.isoformat()}
    hass.states.async_set(eid, "0.6", attr)
    db.stunden(eid, t, KOSTEN)
    v = await _vorschau(hass, **_kw(eid, t, len(KOSTEN)))
    assert v["geeignet"] == 0 and v["uebersprungen_liste"] == {eid: lg.GRUND_LAST_RESET}
    await _export(hass, entry, **_kw(eid, t, len(KOSTEN)))
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig" and stand["entitaeten_uebersprungen"] == 1
    assert not await _zeilen(hass, eid, t, len(KOSTEN))


@pytest.mark.parametrize(("sc", "einheit", "werte", "grund", "wort"), [
    ("total_increasing", "Wh", AKKU, "fuellstand", "Füllstand"),
    ("total", "EUR", KOSTEN, "last_reset", "Rücksetzungen"),
])
async def test_ohne_entitaet_nichts_geschrieben(recorder_mock, hass: HomeAssistant, db: ExportDB,
                                                sc, einheit, werte, grund, wort) -> None:
    """Der Fall der Test-HA: Entität unbekannt, Art aus dem Logbuch."""
    eid = "sensor.fremd"
    entry, aus, t = await _einrichten(hass, db, eid, werte, sc=sc, einheit=einheit)
    v = await _vorschau(hass, **_kw(eid, t, len(werte)))
    assert v["gerechnet"]["unsichere_zaehler"] == 1 and wort in v["unsicher_liste"][eid]
    assert v["gerechnet"]["stunden_schreiben"] == 0
    await _export(hass, entry, **_kw(eid, t, len(werte)))
    stand = aus.stand
    assert (stand["unsichere_zaehler"], stand["statistik_neu"], stand["stunden_geschrieben"]) == (1, 0, 0)
    p = [x for x in stand["protokoll"] if x["art"] == "unsicher"]
    assert len(p) == 1 and p[0]["grund"] == grund and wort in p[0]["text"]
    assert not await _zeilen(hass, eid, t, len(werte))


# ------------------------------------------------------------------ negativer Beginn

async def test_negativer_beginn_wird_gemeldet(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Erst ein Tag exportiert, dann die Zeit davor: HA zeigt im ersten Abschnitt die negative Summe."""
    eid = "sensor.bezug"
    werte = [100.0 + 2 * i for i in range(10)]
    entry, aus, t = await _einrichten(hass, db, eid, werte, sc="total_increasing", einheit="kWh")
    await _export(hass, entry, **_kw(eid, t + 6 * H, 4))
    assert not [p for p in aus.stand["protokoll"] if p["art"] == "beginn"], "neue Reihe beginnt bei 0"
    v = await _vorschau(hass, **_kw(eid, t, 10))
    assert v["beginn_negativ"] == {eid: -12.0} and any("negativen Wert" in h for h in v["hinweise"])
    await _export(hass, entry, **_kw(eid, t, 10))
    p = [x for x in aus.stand["protokoll"] if x["art"] == "beginn"]
    assert len(p) == 1 and p[0]["summe"] == pytest.approx(-12.0)
    # genau das zeigt HA – und nach „Summe anpassen“ ist es weg
    async def zuwachs():
        r = await get_instance(hass).async_add_executor_job(
            statistics.statistics_during_period, hass, t, t + 10 * H, {eid}, "hour", None, {"change"})
        return [x["change"] for x in r[eid]]
    assert await zuwachs() == pytest.approx([-12.0] + [2.0] * 9)
    get_instance(hass).async_adjust_statistics(eid, t, 12.0, "kWh")
    await get_instance(hass).async_add_executor_job(get_instance(hass).block_till_done)
    assert await zuwachs() == pytest.approx([0.0] + [2.0] * 9)
    # erneut: nichts Neues, kein Hinweis mehr
    v = await _vorschau(hass, **_kw(eid, t, 10))
    assert v["beginn_negativ"] == {} and v["gerechnet"]["stunden_schreiben"] == 0
