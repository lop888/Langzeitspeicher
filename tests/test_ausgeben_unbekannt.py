"""Export für Entitäten, die HA nicht kennt (frisches oder wiederhergestelltes HA).

Befund aus dem ersten Lauf auf einer leeren Test-HA (21.12.2026): 2431 Entitäten im lzs-Register,
0 geeignet – überall „keine Statistik in HA und die Entität gibt es nicht mehr – Art unbekannt“.
Der Export muss die Statistik in dem Fall selbst anlegen. Die Art dafür stammt aus dem lzs-Logbuch
(index_stand: letzte bekannte state_class und Einheit), sonst aus einer Vorgabe von Hand – geraten wird nie.
Dazu: Was nie eine Statistik bekommt (Automationen, Schalter ...), wird nur gezählt und nicht als
„Art unbekannt“ aufgeführt.

Logik-Tests ohne Home Assistant, darunter Tests mit echtem Recorder (SQLite) und nachgebildetem db-server.
"""

from __future__ import annotations

import pytest

from homeassistant.components.recorder import get_instance, statistics
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.lzs.ausgeben_logik import (
    ART_MITTEL,
    ART_SUMME,
    QUELLE_ENTITAET,
    QUELLE_LOGBUCH,
    QUELLE_STATISTIK,
    QUELLE_VORGABE,
    VORGABEN,
    einordnen,
)
from custom_components.lzs.logbuch import Logbuch
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    H,
    KWH,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_lesen,
    _ha_schreiben,
    _start,
    _vorschau,
    auto_enable_custom_integrations,
    db,
)
from test_einlesen_ha import _setze
from test_pruefung_0124 import DATEN_LB


# ------------------------------------------------------------------ Logik

def _unbekannt(**k):
    """Entität, die HA nicht kennt: keine Statistik, kein Zustand."""
    basis = dict(meta=None, state_class=None, einheit_zustand=None, entitaet_vorhanden=False,
                 lzs_art="letzter", lzs_einheit="kWh", neu_anlegen=True, domain="sensor")
    return einordnen(**{**basis, **k})


def test_art_aus_dem_logbuch_zaehler() -> None:
    e = _unbekannt(gemerkt={"state_class": "total_increasing", "einheit": "kWh"})
    assert (e.art, e.neu, e.steigend, e.einheit, e.quelle) == (ART_SUMME, True, True, "kWh", QUELLE_LOGBUCH)
    assert "lzs-Logbuch" in e.hinweis and "ueberschreiben" in e.hinweis


def test_art_aus_dem_logbuch_total_darf_fallen() -> None:
    e = _unbekannt(gemerkt={"state_class": "total", "einheit": "kWh"})
    assert e.art == ART_SUMME and e.steigend is False and "last_reset" in e.hinweis and "lzs-Logbuch" in e.hinweis


def test_art_aus_dem_logbuch_messwert() -> None:
    e = _unbekannt(gemerkt={"state_class": "measurement", "einheit": "W"}, lzs_art="mittel", lzs_einheit="W")
    assert (e.art, e.neu, e.einheit, e.quelle) == (ART_MITTEL, True, "W", QUELLE_LOGBUCH)
    assert e.hinweis is None, "bei Messwerten gibt es keine Summe, die springen könnte – kein Hinweis"


def test_ohne_logbuch_wird_nicht_geraten() -> None:
    """Einheit kWh und in lzs als letzter Wert geführt sieht nach Zähler aus – trotzdem keine Annahme."""
    e = _unbekannt()
    assert e.art is None and not e.kein_ziel and "Logbuch kennt sie nicht" in e.grund and "art_unbekannt" in e.grund


def test_logbuch_kennt_entitaet_ohne_state_class() -> None:
    e = _unbekannt(gemerkt={"state_class": None, "einheit": "kWh"})
    assert e.art is None and "laut lzs-Logbuch" in e.grund and "keine" in e.grund


def test_kreismittel_aus_dem_logbuch_wird_nicht_angelegt() -> None:
    e = _unbekannt(gemerkt={"state_class": "measurement_angle", "einheit": "°"}, lzs_einheit="°")
    assert e.art is None and "Kreismittel" in e.grund


def test_vorgabe_von_hand() -> None:
    e = _unbekannt(art_unbekannt="zaehler")
    assert (e.art, e.steigend, e.einheit, e.quelle) == (ART_SUMME, True, "kWh", QUELLE_VORGABE)
    assert "Vorgabe" in e.hinweis
    e = _unbekannt(art_unbekannt="messwert", lzs_art="mittel", lzs_einheit="W")
    assert (e.art, e.einheit, e.quelle) == (ART_MITTEL, "W", QUELLE_VORGABE)
    # die Vorgabe schützt die lzs-Art nicht aus: ein Zähler braucht den Stand je Stunde, ein Messwert das Mittel
    assert "Zählerstand" in _unbekannt(art_unbekannt="zaehler", lzs_art="mittel").grund
    assert "Stundenmittel" in _unbekannt(art_unbekannt="messwert", lzs_art="letzter").grund
    # kennt das Logbuch die state_class, gilt die – nicht die Vorgabe
    e = _unbekannt(art_unbekannt="messwert", gemerkt={"state_class": "total_increasing", "einheit": "kWh"})
    assert (e.art, e.quelle) == (ART_SUMME, QUELLE_LOGBUCH)
    with pytest.raises(ValueError):
        _unbekannt(art_unbekannt="raten")
    assert VORGABEN[0] == "ueberspringen"


def test_einheit_aus_dem_logbuch_muss_zu_lzs_passen() -> None:
    e = _unbekannt(gemerkt={"state_class": "total_increasing", "einheit": "Wh"})
    assert e.art is None and "Einheit" in e.grund


def test_nicht_statistikfaehig_ist_kein_mangel() -> None:
    for domain in ("automation", "binary_sensor", "switch", "person", "number"):
        e = _unbekannt(domain=domain, lzs_einheit=None, gemerkt={"state_class": None, "einheit": None})
        assert e.art is None and e.kein_ziel and domain in e.grund
        # auch eine Vorgabe von Hand macht daraus keine Statistik
        assert _unbekannt(domain=domain, lzs_einheit=None, art_unbekannt="messwert", lzs_art="mittel").kein_ziel
    # gibt es die Entität und HA hat nur keine state_class, bleibt es beim bisherigen Grund
    e = einordnen(meta=None, state_class=None, einheit_zustand="W", entitaet_vorhanden=True, lzs_art="mittel",
                  lzs_einheit="W", neu_anlegen=True, domain="sensor")
    assert e.art is None and not e.kein_ziel and "state_class fehlt" in e.grund
    # eine vorhandene HA-Statistik gilt immer, welche Domäne auch
    e = einordnen(meta={"summe": False, "mittel": True, "kreis": False, "einheit": "W"}, state_class=None,
                  einheit_zustand=None, entitaet_vorhanden=False, lzs_art="mittel", lzs_einheit="W",
                  neu_anlegen=True, domain="number")
    assert (e.art, e.quelle) == (ART_MITTEL, QUELLE_STATISTIK)


def test_vorhandene_entitaet_geht_vor_dem_logbuch() -> None:
    e = einordnen(meta=None, state_class="measurement", einheit_zustand="W", entitaet_vorhanden=True,
                  lzs_art="mittel", lzs_einheit="W", neu_anlegen=True,
                  gemerkt={"state_class": "total_increasing", "einheit": "kWh"}, art_unbekannt="zaehler")
    assert (e.art, e.quelle, e.hinweis) == (ART_MITTEL, QUELLE_ENTITAET, None)


def test_nicht_verfuegbare_entitaet_nimmt_das_logbuch() -> None:
    """Entität angelegt, Gerät aber offline: HA zeigt „unavailable“ ohne state_class."""
    k = dict(meta=None, state_class=None, einheit_zustand=None, entitaet_vorhanden=True, lzs_art="letzter",
             lzs_einheit="kWh", neu_anlegen=True, zustand_unklar=True)
    e = einordnen(**k, gemerkt={"state_class": "total_increasing", "einheit": "kWh"})
    assert (e.art, e.quelle, e.hinweis) == (ART_SUMME, QUELLE_LOGBUCH, None)
    assert "nicht verfügbar" in einordnen(**k).grund
    # ohne den Hinweis „unklar“ bleibt eine vorhandene Entität ohne state_class abgelehnt
    assert einordnen(**{**k, "zustand_unklar": False},
                     gemerkt={"state_class": "total_increasing", "einheit": "kWh"}).art is None


def test_vorhandene_statistik_ohne_entitaet_nimmt_total_aus_dem_logbuch() -> None:
    m = {"summe": True, "mittel": False, "kreis": False, "einheit": "kWh"}
    k = dict(meta=m, state_class=None, einheit_zustand=None, entitaet_vorhanden=False, lzs_art="letzter",
             lzs_einheit="kWh", neu_anlegen=True)
    assert einordnen(**k).steigend is True and "Zählerart unbekannt" in einordnen(**k).hinweis
    e = einordnen(**k, gemerkt={"state_class": "total", "einheit": "kWh"})
    assert e.steigend is False and "Zählerart unbekannt" not in e.hinweis
    # eine gemerkte Messwert-Klasse ändert an einer vorhandenen Summen-Statistik nichts
    assert einordnen(**k, gemerkt={"state_class": "measurement", "einheit": "kWh"}).steigend is True


# ------------------------------------------------------------------ mit Recorder

class Gedaechtnis:
    """Steht für das Logbuch: letzter bekannter Stand je Entität (wie index_stand)."""

    def __init__(self, stand: dict[str, dict], geladen: bool = True) -> None:
        self.stand = stand
        self.stand_geladen = geladen
        self.gefragt: list[str] = []

    def merkmale(self, eid: str):
        self.gefragt.append(eid)
        m = self.stand.get(eid)
        return dict(m) if m is not None else None

    # vom Schreiber aufgerufen, hier ohne Belang
    def neu(self, entity_ids) -> None: ...
    def art(self, eid, alt, neu) -> None: ...
    async def stoppen(self) -> None: ...


def _leeres_ha(db: ExportDB) -> Gedaechtnis:
    """lzs-Register eines produktiven HA; das HA hier kennt keine dieser Entitäten."""
    db.register.update({
        "sensor.gas": (801, "letzter", "m³"),
        "sensor.leistung": (802, "mittel", "W"),
        "sensor.raetsel": (803, "mittel", "W"),          # nicht im Logbuch
        "sensor.ohne_klasse": (804, "mittel", "W"),      # im Logbuch, hatte keine state_class
        "sensor.wind": (805, "letzter", "°"),
        "automation.licht": (806, "letzter", None),
        "binary_sensor.tuer": (807, "letzter", None),
        "switch.pumpe": (808, "letzter", None),
    })
    return Gedaechtnis({
        "sensor.gas": {"state_class": "total_increasing", "einheit": "m³", "device_class": "gas"},
        "sensor.leistung": {"state_class": "measurement", "einheit": "W", "device_class": "power"},
        "sensor.ohne_klasse": {"state_class": None, "einheit": "W", "device_class": None},
        "sensor.wind": {"state_class": "measurement_angle", "einheit": "°", "device_class": "wind_direction"},
        "binary_sensor.tuer": {"state_class": None, "einheit": None, "device_class": "door"},
    })


async def _meta(hass: HomeAssistant, *ids: str) -> dict:
    return await get_instance(hass).async_add_executor_job(
        lambda: statistics.get_metadata(hass, statistic_ids=set(ids)))


async def test_frisches_ha_statistik_wird_aus_dem_logbuch_angelegt(recorder_mock, hass: HomeAssistant,
                                                                 db: ExportDB) -> None:
    """Der Fall vom 21.12.2026: HA kennt keine einzige Entität aus lzs."""
    t0 = _basis()
    ged = _leeres_ha(db)
    entry = await _start(hass, db)
    entry.runtime_data.schreiber.logbuch = ged
    for eid in ("sensor.gas", "sensor.leistung", "sensor.raetsel", "sensor.ohne_klasse", "sensor.wind",
                "automation.licht", "binary_sensor.tuer", "switch.pumpe"):
        assert hass.states.get(eid) is None
    db.stunden("sensor.gas", t0, [100.0, 103.0, 104.0])
    db.stunden("sensor.leistung", t0, [10.0, 20.0, 30.0])
    for eid in ("sensor.raetsel", "sensor.ohne_klasse", "sensor.wind", "automation.licht", "binary_sensor.tuer"):
        db.stunden(eid, t0, [1.0, 2.0, 3.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="alle")

    v = await _vorschau(hass, **kw)
    assert (v["geeignet"], v["mittel"], v["summe"]) == (2, 1, 1)
    assert (v["statistik_neu"], v["statistik_aus_logbuch"], v["statistik_nach_vorgabe"]) == (2, 2, 0)
    # was nie eine Statistik bekommt, wird gezählt und steht nicht in der Liste
    assert v["nicht_statistikfaehig"] >= 3
    liste = v["uebersprungen_liste"]
    assert set(liste) == {"sensor.raetsel", "sensor.ohne_klasse", "sensor.wind"}
    assert "Logbuch kennt sie nicht" in liste["sensor.raetsel"]
    assert "laut lzs-Logbuch" in liste["sensor.ohne_klasse"]
    assert "Kreismittel" in liste["sensor.wind"]
    assert v["uebersprungen"] == 3 and sum(v["uebersprungen_gruende"].values()) == 3
    assert "lzs-Logbuch" in v["hinweise_entitaeten"]["sensor.gas"]
    assert "sensor.leistung" not in v["hinweise_entitaeten"]
    assert v["gerechnet"]["stunden_schreiben"] == 6
    assert not await _meta(hass, "sensor.gas", "sensor.leistung"), "Vorschau legt nichts an"

    await _export(hass, entry, **kw)
    meta = await _meta(hass, "sensor.gas", "sensor.leistung", "sensor.raetsel", "sensor.ohne_klasse",
                       "sensor.wind", "automation.licht", "binary_sensor.tuer", "switch.pumpe")
    assert set(meta) == {"sensor.gas", "sensor.leistung"}
    mg, ml = meta["sensor.gas"][1], meta["sensor.leistung"][1]
    assert (mg["source"], mg["unit_of_measurement"], mg["has_sum"], mg["mean_type"], mg["unit_class"]) == (
        "recorder", "m³", True, StatisticMeanType.NONE, "volume")
    assert (ml["source"], ml["unit_of_measurement"], ml["has_sum"], ml["mean_type"], ml["unit_class"]) == (
        "recorder", "W", False, StatisticMeanType.ARITHMETIC, "power")
    g = await _ha_lesen(hass, "sensor.gas", t0, t0 + 3 * H)
    # niemand führt die Reihe weiter: beginnt bei 0, die Differenzen sind die aus lzs
    assert [(g[t0 + i * H]["state"], g[t0 + i * H]["sum"]) for i in range(3)] == [(100.0, 0.0), (103.0, 3.0),
                                                                                 (104.0, 4.0)]
    le = await _ha_lesen(hass, "sensor.leistung", t0, t0 + 3 * H)
    assert [le[t0 + i * H]["mean"] for i in range(3)] == [10.0, 20.0, 30.0]
    stand = entry.runtime_data.ausgeber.stand
    assert stand["zustand"] == "fertig"
    assert (stand["entitaeten_fertig"], stand["entitaeten_uebersprungen"]) == (2, 3)
    assert (stand["statistik_neu"], stand["statistik_aus_logbuch"], stand["statistik_nach_vorgabe"]) == (2, 2, 0)
    assert stand["nicht_statistikfaehig"] == v["nicht_statistikfaehig"]
    assert stand["stunden_geschrieben"] == 6 and stand["ohne_anschluss"] == 0
    protokoll = {p["entity_id"]: p for p in stand["protokoll"]}
    assert not {e for e in protokoll if not e.startswith("sensor.")}, "Automation & Co. füllen das Protokoll nicht"
    assert protokoll["sensor.gas"]["art"] == "hinweis" and "lzs-Logbuch" in protokoll["sensor.gas"]["text"]
    # im Protokoll nur, was zu beachten ist; Übersprungene je Grund gezählt
    assert set(protokoll) == {"sensor.gas"}
    beispiele = {e for u in entry.runtime_data.ausgeber.plan["uebersprungen"].values() for e in u["beispiele"]}
    assert beispiele == {"sensor.raetsel", "sensor.ohne_klasse", "sensor.wind"}

    # zweiter Lauf: alles steht schon, nichts wird doppelt angelegt oder geschrieben
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["stunden_geschrieben"], stand["schon_da"], stand["statistik_neu"]) == (0, 6, 0)


async def test_vorgabe_von_hand_nur_fuer_ausdrueckliche_auswahl(recorder_mock, hass: HomeAssistant,
                                                              db: ExportDB) -> None:
    import voluptuous as vol

    t0 = _basis()
    ged = _leeres_ha(db)
    db.register["sensor.alt_zaehler"] = (811, "letzter", "kWh")
    entry = await _start(hass, db)
    entry.runtime_data.schreiber.logbuch = ged
    db.stunden("sensor.raetsel", t0, [5.0, 7.0])
    db.stunden("sensor.alt_zaehler", t0, [50.0, 52.0])
    db.stunden("sensor.gas", t0, [100.0, 103.0])
    zeit = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H)
    # pauschal ist die Vorgabe nicht erlaubt
    for falsch in (dict(filter="alle"), dict(filter="regeln", auswahl=["sensor.raetsel"]), dict(filter="nur_auswahl")):
        with pytest.raises(ServiceValidationError):
            await _vorschau(hass, art_unbekannt="messwert", **zeit, **falsch)
    with pytest.raises(vol.Invalid):
        await _vorschau(hass, art_unbekannt="raten", filter="nur_auswahl", auswahl=["sensor.raetsel"], **zeit)

    kw = dict(filter="nur_auswahl", auswahl=["sensor.raetsel", "sensor.alt_zaehler", "sensor.gas"], **zeit)
    v = await _vorschau(hass, **kw)
    assert (v["geeignet"], v["statistik_aus_logbuch"]) == (1, 1)          # ohne Vorgabe nur, was das Logbuch kennt
    v = await _vorschau(hass, art_unbekannt="messwert", **kw)
    assert (v["geeignet"], v["mittel"], v["summe"]) == (2, 1, 1)
    assert (v["statistik_aus_logbuch"], v["statistik_nach_vorgabe"]) == (1, 1)
    assert "Stundenmittel" in v["uebersprungen_liste"]["sensor.alt_zaehler"]     # als Messwert nicht möglich
    assert any("art_unbekannt = messwert" in h for h in v["hinweise"])

    await _export(hass, entry, art_unbekannt="messwert", **kw)
    r = await _ha_lesen(hass, "sensor.raetsel", t0, t0 + 2 * H)
    assert [r[t0 + i * H]["mean"] for i in range(2)] == [5.0, 7.0]
    assert not await _ha_lesen(hass, "sensor.alt_zaehler", t0, t0 + 2 * H)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["statistik_neu"], stand["statistik_aus_logbuch"], stand["statistik_nach_vorgabe"]) == (2, 1, 1)

    await _export(hass, entry, art_unbekannt="zaehler", filter="nur_auswahl", auswahl=["sensor.alt_zaehler"], **zeit)
    z = await _ha_lesen(hass, "sensor.alt_zaehler", t0, t0 + 2 * H)
    assert [(z[t0 + i * H]["state"], z[t0 + i * H]["sum"]) for i in range(2)] == [(50.0, 0.0), (52.0, 2.0)]
    m = (await _meta(hass, "sensor.alt_zaehler"))["sensor.alt_zaehler"][1]
    assert (m["unit_of_measurement"], m["has_sum"], m["unit_class"]) == ("kWh", True, "energy")


async def test_ohne_logbuch_bleibt_es_beim_ueberspringen(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis()
    _leeres_ha(db)
    entry = await _start(hass, db)
    entry.runtime_data.schreiber.logbuch = None      # Logbuch abgeschaltet
    db.stunden("sensor.gas", t0, [100.0, 103.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl", auswahl=["sensor.gas"])
    v = await _vorschau(hass, **kw)
    assert v["geeignet"] == 0 and "Logbuch kennt sie nicht" in v["uebersprungen_liste"]["sensor.gas"]
    assert any("lzs-Logbuch nicht geladen" in h for h in v["hinweise"])
    # geladenes Logbuch: der Hinweis entfällt
    entry.runtime_data.schreiber.logbuch = Gedaechtnis({})
    assert not any("lzs-Logbuch nicht geladen" in h for h in (await _vorschau(hass, **kw))["hinweise"])
    # Logbuch da, Stand aber noch nicht geladen (DB nicht verbunden): Hinweis bleibt
    entry.runtime_data.schreiber.logbuch = Gedaechtnis({}, geladen=False)
    assert any("lzs-Logbuch nicht geladen" in h for h in (await _vorschau(hass, **kw))["hinweise"])
    # ein Logbuch, das beim Lesen scheitert, stört den Export nicht
    kaputt = Gedaechtnis({})
    kaputt.merkmale = lambda eid: (_ for _ in ()).throw(RuntimeError("kaputt"))
    entry.runtime_data.schreiber.logbuch = kaputt
    assert (await _vorschau(hass, **kw))["geeignet"] == 0


async def test_entitaet_kommt_spaeter_wieder_ueberschreiben_schliesst_an(recorder_mock, hass: HomeAssistant,
                                                                       db: ExportDB) -> None:
    """Zähler ohne Entität angelegt (Summe ab 0). Später legt HA die Entität wieder an und zählt selbst ab 0:
    Ein zweiter Export mit „ueberschreiben“ hängt die Historie an HAs eigene Zeile – ohne Sprung."""
    t0 = _basis()
    ged = _leeres_ha(db)
    entry = await _start(hass, db)
    entry.runtime_data.schreiber.logbuch = ged
    db.stunden("sensor.gas", t0, [100.0, 103.0, 104.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 3 * H, filter="nur_auswahl", auswahl=["sensor.gas"])
    await _export(hass, entry, **kw)
    g = await _ha_lesen(hass, "sensor.gas", t0, t0 + 3 * H)
    assert [g[t0 + i * H]["sum"] for i in range(3)] == [0.0, 3.0, 4.0]

    # die Entität ist wieder da; HA hat danach eine eigene Zeile geschrieben und zählt ab 0
    _setze(hass, "sensor.gas", "110", t0 + 5 * H, {"unit_of_measurement": "m³", "state_class": "total_increasing"})
    await _ha_schreiben(hass, "sensor.gas", "m³", True, [{"start": t0 + 5 * H, "state": 110.0, "sum": 0.0}])
    # Sprung an der Naht, solange nichts geschieht: Summe fällt von 4 auf 0, obwohl der Zähler um 6 stieg
    alle = await _ha_lesen(hass, "sensor.gas", t0, t0 + 6 * H)
    assert alle[t0 + 5 * H]["sum"] - alle[t0 + 2 * H]["sum"] == -4.0

    # nur fehlende: die schon geschriebenen Stunden bleiben, der Sprung also auch
    await _export(hass, entry, **kw)
    assert entry.runtime_data.ausgeber.stand["stunden_geschrieben"] == 0
    antwort = await _export(hass, entry, modus="ueberschreiben", **kw)
    assert antwort["sicherung"]
    alle = await _ha_lesen(hass, "sensor.gas", t0, t0 + 6 * H)
    assert [(alle[t0 + i * H]["state"], alle[t0 + i * H]["sum"]) for i in range(3)] == [
        (100.0, -10.0), (103.0, -7.0), (104.0, -6.0)]
    assert (alle[t0 + 5 * H]["state"], alle[t0 + 5 * H]["sum"]) == (110.0, 0.0), "HAs eigene Zeile bleibt"
    # jetzt entspricht jeder Schritt der Summe dem Zuwachs des Zählers
    zeiten = [t0, t0 + H, t0 + 2 * H, t0 + 5 * H]
    for a, b in zip(zeiten, zeiten[1:]):
        assert alle[b]["sum"] - alle[a]["sum"] == alle[b]["state"] - alle[a]["state"]


async def test_nicht_verfuegbare_entitaet_ohne_statistik(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Integration eingerichtet, Gerät offline: Die Art kommt aus dem Logbuch. HA führt den Zähler später
    selbst weiter – die Stunden bleiben deshalb zurückgestellt, bis HA eine eigene Zeile hat."""
    t0 = _basis()
    ged = _leeres_ha(db)
    hass.states.async_set("sensor.gas", "unavailable")
    hass.states.async_set("sensor.leistung", "unavailable")
    entry = await _start(hass, db)
    entry.runtime_data.schreiber.logbuch = ged
    db.stunden("sensor.gas", t0, [100.0, 103.0])
    db.stunden("sensor.leistung", t0, [10.0, 20.0])
    kw = dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl",
              auswahl=["sensor.gas", "sensor.leistung"])
    v = await _vorschau(hass, **kw)
    assert (v["geeignet"], v["statistik_aus_logbuch"]) == (2, 2) and not v["hinweise_entitaeten"]
    await _export(hass, entry, **kw)
    stand = entry.runtime_data.ausgeber.stand
    assert (stand["ohne_anschluss"], stand["stunden_geschrieben"], stand["statistik_neu"]) == (2, 2, 1)
    assert not await _ha_lesen(hass, "sensor.gas", t0, t0 + 2 * H)
    le = await _ha_lesen(hass, "sensor.leistung", t0, t0 + 2 * H)
    assert [le[t0 + i * H]["mean"] for i in range(2)] == [10.0, 20.0]


async def test_plan_aus_aelterer_fassung_laeuft_weiter(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    """Ein vor dem Update gespeicherter Plan kennt art_unbekannt und die neuen Zähler nicht."""
    t0 = _basis()
    ged = _leeres_ha(db)
    entry = await _start(hass, db)
    entry.runtime_data.schreiber.logbuch = ged
    db.stunden("sensor.gas", t0, [100.0, 103.0])
    aus = entry.runtime_data.ausgeber
    from custom_components.lzs.ausgeben import angaben_pruefen

    angaben = angaben_pruefen(dict(zeitraum="von_bis", von=t0, bis=t0 + 2 * H, filter="nur_auswahl",
                                   auswahl=["sensor.gas"]))
    plan = await aus.planen(angaben)
    del plan["angaben"]["art_unbekannt"]
    alt = ("entitaeten_fertig", "entitaeten_uebersprungen", "entitaeten_ohne_daten", "stunden_geschrieben",
           "stunden_ueberschrieben", "schon_da", "gleich", "luecken", "negativ", "mit_minmax", "ohne_minmax",
           "abweichungen", "nicht_geschrieben", "ohne_anschluss", "unveraendert_ausgelassen", "nachlauf",
           "unsichere_zaehler", "statistik_neu")
    plan.update(stand={"entitaet": 0, "gesichert": -1}, zaehler=dict.fromkeys(alt, 0), protokoll=[], zustand="laeuft")
    aus.plan = plan
    aus._starten_task()
    await aus._task
    assert aus.stand["zustand"] == "fertig" and aus.stand["statistik_aus_logbuch"] == 1
    assert len(await _ha_lesen(hass, "sensor.gas", t0, t0 + 2 * H)) == 2


# ------------------------------------------------------------------ Logbuch

async def test_logbuch_gibt_den_stand_nur_als_kopie(hass: HomeAssistant) -> None:
    lb = Logbuch(hass, DATEN_LB, "lzs_logbuch", "eintrag", lambda: {})
    assert lb.stand_geladen is False and lb.merkmale("sensor.gas") is None
    lb._stand = {"sensor.gas": {"einheit": "m³", "device_class": "gas", "state_class": "total_increasing"}}
    lb._db = object()
    assert lb.stand_geladen is True
    m = lb.merkmale("sensor.gas")
    assert m == {"einheit": "m³", "device_class": "gas", "state_class": "total_increasing"}
    m["state_class"] = "measurement"
    assert lb._stand["sensor.gas"]["state_class"] == "total_increasing", "der Export kann den Stand nicht verändern"
    assert lb.merkmale("sensor.nie_gesehen") is None

