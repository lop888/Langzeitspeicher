"""0.1.66: Prio und Mindestdauer eines Profils werden nie gerundet oder umgedeutet, und Unbrauchbares im Bestand hält nichts auf
(Prüfbericht zu 0.1.65, P01 und P02).

Aus „mindestdauer: 0.9“ wurde 0, und 0 heißt: Dieses Profil lässt gar keinen Fehler durch. Aus „kurze Ausfälle weglassen“ wurde so
„alle Ausfälle weglassen“, ohne ein Wort.
"""

from __future__ import annotations

import copy
import logging

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.lzs import logik as L
from custom_components.lzs.const import DOMAIN

from test_profile_0129 import P, _db, _einrichten

ZAHLEN = [(10, 10), (0, 0), (-3, -3), (10.0, 10), (-0.0, 0), ("10", 10), (" 7 ", 7), ("+5", 5), ("-5", -5)]
KEINE = [True, False, 10.9, 0.9, -0.5, 1e-9, float("inf"), float("-inf"), float("nan"), "", " ", "x", "10.0", "10.9", "1e2", "true", "²", "9" * 5000,
         None, [], [5], {}, {"a": 1}, (1,), b"5", 1 + 0j]


async def _dienst(hass: HomeAssistant, name: str, daten: dict, **k):
    return await hass.services.async_call(DOMAIN, name, daten, blocking=True, **k)


def _karte(hass: HomeAssistant) -> dict[str, dict]:
    st = next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_regeln"))
    return {p["id"]: p for p in st.attributes["profile"]}


# ------------------------------------------------------------------ Eine Regel für alles

@pytest.mark.parametrize(("wert", "soll"), [*ZAHLEN, *((w, None) for w in KEINE)])
def test_ganzzahl(wert, soll) -> None:
    ist = L.ganzzahl(wert)
    assert ist == soll and type(ist) in (int, type(None))


@pytest.mark.parametrize("wert", KEINE)
def test_dieselbe_regel_beim_pruefen_und_beim_einlesen(wert) -> None:
    gut = P(id="a", prio=5, mindestdauer=60)
    assert [p.id for p in L.profile_laden([gut])] == ["a"]
    for feld, text in (("prio", "Prio 1–99"), ("mindestdauer", "Mindestdauer 0–3600 s")):
        schlecht = {**gut, feld: wert}
        if feld == "mindestdauer" and wert is None:
            assert L.profil_pruefen(schlecht, []) == [] and L.profile_laden([schlecht])[0].mindestdauer == 0, "nicht angegeben"
            continue
        assert L.profil_pruefen(schlecht, []) == [text] and L.profile_laden([schlecht]) == []
        with pytest.raises(ValueError):
            L.Profil.aus_dict(schlecht)
    # und als Bestand neben einem neuen Profil: Er belegt keine Prio und bricht nichts ab
    assert L.profil_pruefen(gut, [{**gut, "id": "b", "prio": wert}]) == []


def test_ein_bruchteil_sperrt_keine_fehler_mehr() -> None:
    """Die Folge aus dem Prüfbericht: Mit 0.9 → 0 meldete das Profil „Fehler nie weitergeben“."""
    def entscheid(dauer):
        return L.profil_entscheiden("sensor.x", "fehler", [], [], L.profile_laden([P(mindestdauer=dauer, ziele=["sensor.x"])]), lambda _p: True)
    assert (entscheid(60).erlaubt, entscheid(60).mindestdauer) == (True, 60) and entscheid(0).erlaubt is False
    assert entscheid(0.9) is entscheid(-0.5) is entscheid(True) is L.KEIN_PROFIL


def test_reihenfolge() -> None:
    liste = [{"prio": x} for x in ("kaputt", 7, None, "3", 200, True, 1, "²", 0, -4)] + [{}]
    assert [d.get("prio") for d in sorted(liste, key=L.profil_rang)] == [1, "3", 7, "kaputt", None, 200, True, "²", 0, -4, None], "Unbrauchbares hinten, sonst wie es war"


# ------------------------------------------------------------------ Dienst

@pytest.mark.parametrize("feld", ["prio", "mindestdauer"])
@pytest.mark.parametrize("wert", [10.9, 0.9, -0.5, True, False, "", "10.9", "x", [5], {"a": 1}, float("inf"), float("nan")])
@pytest.mark.parametrize("vorhanden", [False, True])
async def test_abgelehnt_und_nichts_geaendert(hass: HomeAssistant, feld, wert, vorhanden) -> None:
    entry = await _einrichten(hass, _db(), profile=[P(id="a", prio=5, mindestdauer=60, ziele=["sensor.x"])])
    vorher = copy.deepcopy(dict(entry.options))
    profil = {"id": "a", feld: wert} if vorhanden else {"name": "Neu", "prio": 20, "ziele": ["sensor.y"], feld: wert}
    with pytest.raises(ServiceValidationError, match="ganze Zahlen") as e:
        await _dienst(hass, "profil_setzen", {"profil": profil})
    assert f"{feld} {str(wert)[:40]}" in str(e.value), "sagt, was nicht passt"
    await hass.async_block_till_done()
    assert dict(entry.options) == vorher and [(p.id, p.mindestdauer) for p in entry.runtime_data.schreiber.profile] == [("a", 60)]


@pytest.mark.parametrize(("feld", "wert"), [("prio", 0), ("prio", 100), ("prio", -1), ("mindestdauer", -1), ("mindestdauer", 3601)])
async def test_grenzen(hass: HomeAssistant, feld, wert) -> None:
    entry = await _einrichten(hass, _db())
    with pytest.raises(ServiceValidationError, match="nicht gespeichert: (Prio 1–99|Mindestdauer 0–3600 s)"):
        await _dienst(hass, "profil_setzen", {"profil": {"name": "Neu", "prio": 20, feld: wert}})
    assert entry.options["profile"] == []


@pytest.mark.parametrize(("prio", "dauer", "soll"), [(20, 60, (20, 60)), ("20", "60", (20, 60)), (20.0, 60.0, (20, 60)), (1, 0, (1, 0)), (99, 3600, (99, 3600)), (20, None, (20, 0))])
async def test_angenommen_bleibt_angenommen(hass: HomeAssistant, prio, dauer, soll) -> None:
    entry = await _einrichten(hass, _db())
    await _dienst(hass, "profil_setzen", {"profil": {"name": "Neu", "prio": prio, "mindestdauer": dauer}})
    p, = entry.options["profile"]
    assert (p["prio"], p["mindestdauer"]) == soll and type(p["prio"]) is type(p["mindestdauer"]) is int


async def test_leere_mindestdauer_aendert_nichts(hass: HomeAssistant) -> None:
    """„mindestdauer:“ ohne Wert in einem Skript. Vorher wurde aus 60 s stillschweigend 0, also eine dauerhafte Sperre."""
    entry = await _einrichten(hass, _db(), profile=[P(id="a", prio=5, mindestdauer=60)])
    await _dienst(hass, "profil_setzen", {"profil": {"id": "a", "name": "Anders", "mindestdauer": None}})
    assert [(p["name"], p["mindestdauer"]) for p in entry.options["profile"]] == [("Anders", 60)]


# ------------------------------------------------------------------ Unbrauchbares im Bestand

GUT = P(id="gut", name="Gut", prio=10, ziele=["sensor.gut"])
SCHLECHTE = {
    "Prio als Text": (P(id="alt", name="Alt", prio="kaputt"), "Prio 1–99"),
    "Prio fehlt": ({k: v for k, v in P(id="alt", name="Alt").items() if k != "prio"}, "Prio 1–99"),
    "Prio hochgestellt": (P(id="alt", name="Alt", prio="²"), "Prio 1–99"),
    "Prio als Liste": (P(id="alt", name="Alt", prio=[1]), "Prio 1–99"),
    "Prio mit Bruchteil": (P(id="alt", name="Alt", prio=20.5), "Prio 1–99"),
    "Prio true": (P(id="alt", name="Alt", prio=True), "Prio 1–99"),
    "Mindestdauer mit Bruchteil": (P(id="alt", name="Alt", prio=30, mindestdauer=0.9), "Mindestdauer 0–3600 s"),
    "ohne Namen": (P(id="alt", name="", prio=30), "Name fehlt"),
    "Ziele als Text": (P(id="alt", name="Alt", prio=30, ziele="sensor.x"), "Ungültige Ziele"),
    "Ziele als Zahl": (P(id="alt", name="Alt", prio=30, ziele=5), "unlesbar"),
    "Wann als Text": (P(id="alt", name="Alt", prio=30, wann="immer"), "Wann"),
    "Fenster ohne Ende": (P(id="alt", name="Alt", prio=30, wann={"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "22:00"}}), "Ende: fehlt"),
    "Prio doppelt": (P(id="alt", name="Alt", prio=10), "Prio 10 gibt es schon"),
}


@pytest.mark.parametrize("fall", SCHLECHTE)
async def test_altbestand_bleibt_und_stoert_nicht(hass: HomeAssistant, caplog, fall: str) -> None:
    alt, grund = SCHLECHTE[fall]
    entry = await _einrichten(hass, _db(), profile=[copy.deepcopy(alt), copy.deepcopy(GUT)] if fall != "Prio doppelt" else [copy.deepcopy(GUT), copy.deepcopy(alt)])
    s = entry.runtime_data.schreiber
    assert [p.id for p in s.profile] == ["gut"]
    warnung = [r for r in caplog.records if r.levelno == logging.WARNING and "nicht angewendet" in r.getMessage()]
    assert len(warnung) == 1 and grund in warnung[0].getMessage(), "einmal im Log, mit dem Grund"
    karte = _karte(hass)
    assert karte["alt"]["gueltig"] is False and grund in karte["alt"]["kurz"] and karte["alt"]["aktiv"] is False and karte["gut"]["gueltig"] is True
    assert isinstance(karte["alt"]["ziele"], list) and karte["alt"]["wann"]["typ"] in ("immer", "fenster"), "damit die Karte es zeichnen und bearbeiten kann"
    assert karte["alt"]["wann"]["typ"] == "immer" or all(isinstance(karte["alt"]["wann"][k], dict) for k in ("beginn", "ende"))

    # Neues anlegen, Ziel ergänzen, prüfen: geht, und der Altbestand steht danach unverändert da
    await _dienst(hass, "profil_setzen", {"profil": {"name": "Neu", "prio": 20, "ziele": ["sensor.y"]}})
    await _dienst(hass, "profil_ziel", {"id": "gut", "aktion": "hinzufuegen", "werte": ["sensor.z"]})
    await hass.async_block_till_done()
    assert next(p for p in entry.options["profile"] if p.get("id") == "alt") == alt and len(entry.options["profile"]) == 3
    assert [p.id for p in s.profile] == ["gut", "neu"] and s.profile[0].ziele == ("sensor.gut", "sensor.z")
    frei = (await _dienst(hass, "profil_pruefen", {}, return_response=True))["frei"]
    belegt = {10, 20} | ({30} if alt.get("prio") == 30 else set())
    assert set(range(1, 100)) - set(frei) == belegt, "frei ist, was sich auch speichern lässt"
    for n in belegt:
        with pytest.raises(ServiceValidationError, match="schon vergeben"):
            await _dienst(hass, "profil_setzen", {"profil": {"name": "Noch eins", "prio": n}})
    assert len([r for r in caplog.records if "nicht angewendet" in r.getMessage()]) == 1, "nicht bei jeder Änderung wieder"


@pytest.mark.parametrize("fall", SCHLECHTE)
async def test_altbestand_richten_oder_loeschen(hass: HomeAssistant, caplog, fall: str) -> None:
    alt, _grund = SCHLECHTE[fall]
    entry = await _einrichten(hass, _db(), profile=[copy.deepcopy(GUT), copy.deepcopy(alt)])
    ganz = {"name": "Alt", "prio": 40, "art": "sperre", "was": "fehler", "wann": {"typ": "immer"}, "mindestdauer": 30, "ziele": ["sensor.x"]}
    assert await _dienst(hass, "profil_setzen", {"profil": {"id": "alt", **ganz}}, return_response=True) == {"id": "alt"}
    await hass.async_block_till_done()
    assert [p.id for p in entry.runtime_data.schreiber.profile] == ["gut", "alt"] and _karte(hass)["alt"]["gueltig"] is True
    assert len([r for r in caplog.records if "nicht angewendet" in r.getMessage()]) == 1, "jetzt ist nichts mehr zu melden"
    hass.config_entries.async_update_entry(entry, options={**entry.options, "profile": [copy.deepcopy(alt), copy.deepcopy(GUT)]})
    await _dienst(hass, "profil_loeschen", {"id": "alt"})
    assert entry.options["profile"] == [GUT]


async def test_nur_das_fehlerhafte_feld_richten(hass: HomeAssistant) -> None:
    entry = await _einrichten(hass, _db(), profile=[P(id="alt", name="Alt", prio="kaputt", mindestdauer=0.9, ziele=["sensor.x"])])
    with pytest.raises(ServiceValidationError, match="nicht gespeichert: prio kaputt, mindestdauer 0.9"):
        await _dienst(hass, "profil_setzen", {"profil": {"id": "alt", "name": "Umbenannt"}})
    await _dienst(hass, "profil_setzen", {"profil": {"id": "alt", "prio": 5, "mindestdauer": 1}})
    assert entry.options["profile"] == [P(id="alt", name="Alt", prio=5, mindestdauer=1, ziele=["sensor.x"])]


async def test_kein_eintrag_geht_verloren(hass: HomeAssistant) -> None:
    """Auch, was gar kein Profil ist, und Einträge ohne oder mit derselben ID."""
    bestand = ["Unsinn", None, P(id=5, name="Zahl", prio=30), P(id=["x"], name="Liste", prio=31), {"prio": 32}, P(id="gut", prio=10), P(id="gut", name="Zwilling", prio=11), [1]]
    entry = await _einrichten(hass, _db(), profile=copy.deepcopy(bestand))
    assert [(p.id, p.prio) for p in entry.runtime_data.schreiber.profile] == [("gut", 10), ("gut", 11), ("5", 30)]
    await _dienst(hass, "profil_setzen", {"profil": {"name": "Neu", "prio": 20}})
    jetzt = entry.options["profile"]
    assert len(jetzt) == 9 and all(b in jetzt for b in bestand)
    # Ändern und Löschen treffen genau einen
    await _dienst(hass, "profil_setzen", {"profil": {"id": "gut", "name": "Geändert"}})
    assert [(p["name"], p["prio"]) for p in entry.options["profile"] if isinstance(p, dict) and p.get("id") == "gut"] == [("Geändert", 10), ("Zwilling", 11)]
    # Unbrauchbare IDs: löschbar unter dem, was die Karte zeigt, und beim Bearbeiten gibt es eine neue
    await hass.async_block_till_done()
    assert {"5", "['x']", "None"} <= set(_karte(hass))
    await _dienst(hass, "profil_loeschen", {"id": "5"})
    assert (await _dienst(hass, "profil_setzen", {"profil": {"id": "['x']", "name": "Wieder gut"}}, return_response=True)) == {"id": "wieder_gut"}
    assert (await _dienst(hass, "profil_setzen", {"profil": {"id": "None", "name": "Ohne ID"}}, return_response=True)) == {"id": "ohne_id"}
    ids = [p.get("id") for p in entry.options["profile"] if isinstance(p, dict)]
    assert sorted(ids) == ["gut", "gut", "neu", "ohne_id", "wieder_gut"] and sum(1 for p in entry.options["profile"] if not isinstance(p, dict)) == 3


async def test_karte_behaelt_vom_zeitfenster_was_brauchbar_ist(hass: HomeAssistant) -> None:
    abends, morgens = {"bezug": "uhr", "zeit": "22:00"}, {"bezug": "aufgang", "versatz": 10}
    await _einrichten(hass, _db(), profile=[
        P(id="ohne_ende", prio=1, wann={"typ": "fenster", "beginn": abends}),
        P(id="beginn_als_text", prio=2, wann={"typ": "fenster", "beginn": "22 Uhr", "ende": morgens}),
        P(id="anderer_typ", prio=3, wann={"typ": "nachts", "beginn": abends, "ende": morgens}),
        P(id="nur_die_prio", prio="kaputt", wann={"typ": "fenster", "beginn": abends, "ende": morgens})])
    karte = _karte(hass)
    assert not any(p["gueltig"] for p in karte.values())
    assert karte["ohne_ende"]["wann"] == {"typ": "fenster", "beginn": abends, "ende": {"bezug": "aufgang", "versatz": 0}}
    assert karte["beginn_als_text"]["wann"] == {"typ": "fenster", "beginn": {"bezug": "untergang", "versatz": 0}, "ende": morgens}
    assert karte["anderer_typ"]["wann"] == {"typ": "immer"}
    assert karte["nur_die_prio"]["wann"] == {"typ": "fenster", "beginn": abends, "ende": morgens}


async def test_karte_bei_derselben_id(hass: HomeAssistant) -> None:
    """Ein gültiges und ein kaputtes Profil mit derselben ID: Treffer und Zähler gehören nur dem gültigen."""
    hass.states.async_set("sensor.gut", "1")
    entry = await _einrichten(hass, _db(), profile=[P(id="gut", name="Zwilling", prio="kaputt", ziele=["sensor.gut"]), copy.deepcopy(GUT)])
    s = entry.runtime_data.schreiber
    s.profil_hinweise_berechnen()
    s.profil_zaehler = {"gut": {"unterdrueckt": 3}}
    assert [(p["name"], p["gueltig"], p["aktiv"], p["treffer"], p["zaehler"]) for p in s.profile_anzeige()] == [
        ("Gut", True, True, 1, {"unterdrueckt": 3}), ("Zwilling", False, False, 0, {})]


@pytest.mark.parametrize("murks", [5, "text", {"a": 1}, True])
async def test_profile_sind_keine_liste(hass: HomeAssistant, murks) -> None:
    """HA startet damit, und kein Dienst wirft weg, was da steht."""
    entry = await _einrichten(hass, _db(), profile=murks)
    assert entry.runtime_data.schreiber.profile == [] and _karte(hass) == {}
    for dienst, daten in (("profil_setzen", {"profil": {"name": "Neu", "prio": 20}}), ("profil_loeschen", {"id": "x"}),
                          ("profil_ziel", {"id": "x", "aktion": "entfernen", "werte": ["sensor.x"]})):
        with pytest.raises(ServiceValidationError, match="keine Liste"):
            await _dienst(hass, dienst, daten)
    assert entry.options["profile"] == murks


async def test_ziele_eines_kaputten_profils(hass: HomeAssistant) -> None:
    """Steht statt der Liste ein einzelnes Ziel da, zerfiel es beim Ergänzen in Buchstaben."""
    entry = await _einrichten(hass, _db(), profile=[P(id="alt", ziele="sensor.x")])
    await _dienst(hass, "profil_ziel", {"id": "alt", "aktion": "hinzufuegen", "werte": ["sensor.y"]})
    assert entry.options["profile"][0]["ziele"] == ["sensor.x", "sensor.y"]
    await hass.async_block_till_done()
    assert [p.id for p in entry.runtime_data.schreiber.profile] == ["alt"], "damit ist es auch wieder gültig"
