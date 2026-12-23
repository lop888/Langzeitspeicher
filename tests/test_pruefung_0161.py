"""0.1.61: übrige Befunde der Prüfung vom 23.12.2026 (lange Ausfälle: test_ausfall_lang_0161.py).

Dialoge       Vorschau mit „Immer/Nie senden“ und Profilen; „Neu konfigurieren“ behält nach einem Fehler die Eingaben
Texte         spitze Klammern gelten der HA-Oberfläche als HTML: statt der Erklärung stand „Translation error“ da
Verbindung    asyncpg 0.32 hielt min_size selbst offen und schrieb bei einem Ausfall laufend Warnungen
Entladen      Platte voll: Verbindungen schließen, und der Eintrag lässt sich danach wieder laden
Profile       Übersicht alle 5 Minuten: gleiches Ergebnis, ein Bruchteil der Zeit
"""

from __future__ import annotations

import json
import pathlib
import random
import time
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.lzs import db as db_modul
from custom_components.lzs.const import DOMAIN, OPT_IMMER, OPT_NIE, OPT_PROFILE
from custom_components.lzs.logik import Profil, _doppelte, profil_hinweise, ziel_deckt, ziel_trifft

from test_dialoge_0159 import DATEN, _gezeigt
from test_integration import FalscheDB, _einrichten
from test_integration import db  # noqa: F401  (Fixture)

D = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "lzs"


# --------------------------------------------------------------------- Dialoge

async def test_vorschau_zaehlt_wie_gespeichert_wird(hass: HomeAssistant, db: FalscheDB) -> None:
    sperre = {"id": "p", "name": "P", "prio": 1, "art": "sperre", "was": "entitaet", "wann": {"typ": "immer"},
              "mindestdauer": 0, "ziele": ["sensor.gesperrt"]}
    entry = await _einrichten(hass, db, exc_entities=["sensor.ausgeschlossen", "sensor.trotzdem"],
                              **{OPT_IMMER: ["sensor.trotzdem"], OPT_NIE: ["sensor.nie"], OPT_PROFILE: [sperre]})
    for eid in ("normal", "ausgeschlossen", "trotzdem", "nie", "gesperrt"):
        hass.states.async_set(f"sensor.{eid}", "1")
    await hass.async_block_till_done()
    s = entry.runtime_data.schreiber
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "vorschau"})
    ph = r["description_placeholders"]
    nicht = {z[2:] for z in ph["nicht_liste"].split("\n")}
    assert {"sensor.ausgeschlossen", "sensor.nie", "sensor.gesperrt"} <= nicht
    assert not {"sensor.normal", "sensor.trotzdem"} & nicht
    alle = hass.states.async_entity_ids()
    assert ph["gespeichert"] == str(sum(1 for e in alle if s.wird_geschrieben(e, zeitfenster_pruefen=False)))


async def test_neu_konfigurieren_behaelt_die_eingaben(hass: HomeAssistant, enable_custom_integrations) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.config_flow._pruefen", return_value="keine_verbindung"):
        r = await entry.start_reconfigure_flow(hass)
        assert _gezeigt(r)["host"] == "db"
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {
            "host": "neuer-server", "port": 5433, "username": "anderer", "password": "falsch", "ssl": "erzwungen"})
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "keine_verbindung"}
    gezeigt = _gezeigt(r)
    assert {k: gezeigt[k] for k in ("host", "port", "username", "ssl")} == {
        "host": "neuer-server", "port": 5433, "username": "anderer", "ssl": "erzwungen"}
    assert not gezeigt["ssl_ca"] and gezeigt["password"] is None
    assert entry.data == DATEN, "gespeichert wird erst, wenn die Verbindung klappt"


async def test_zahl_der_gespeicherten_bleibt_aktuell(hass: HomeAssistant, db: FalscheDB) -> None:
    """Entitäten ohne Registry-Eintrag lösen kein Registry-Ereignis aus: Sie fehlten in der Zahl."""
    from datetime import datetime
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    vorher = s.stats["gespeicherte_entitaeten"]
    for i in range(5):
        hass.states.async_set(f"sensor.ohne_registry_{i}", "1")
    await hass.async_block_till_done()
    s._profil_minute(datetime(2026, 12, 23, 12, 1))
    assert s.stats["gespeicherte_entitaeten"] == vorher
    s._profil_minute(datetime(2026, 12, 23, 12, 5))
    assert s.stats["gespeicherte_entitaeten"] == vorher + 5 == s.stats["nach_regeln"]


# --------------------------------------------------------------------- Texte und Manifest

def _flach(o, p: str = ""):
    for k, v in o.items():
        yield from _flach(v, f"{p}.{k}") if isinstance(v, dict) else [(f"{p}.{k}", v)]


@pytest.mark.parametrize("datei", ["strings.json", *sorted(f"translations/{p.name}" for p in (D / "translations").glob("*.json"))])
def test_keine_spitzen_klammern_in_texten(datei: str) -> None:
    """HA zeigt solche Texte sonst nicht: „Translation error: UNCLOSED_TAG“ (bzw. INVALID_TAG)."""
    for k, text in _flach(json.loads((D / datei).read_text(encoding="utf-8"))):
        assert "<" not in text and ">" not in text, (datei, k)
        assert text.count("{") == text.count("}"), (datei, k)


def test_manifest_nennt_den_recorder() -> None:
    """Der Import liest aus dem Recorder: HA soll ihn vorher einrichten (Prüfung hassfest)."""
    m = json.loads((D / "manifest.json").read_text(encoding="utf-8"))
    assert m["after_dependencies"] == ["recorder"]
    rest = [k for k in m if k not in ("domain", "name")]
    assert list(m)[:2] == ["domain", "name"] and rest == sorted(rest)


# --------------------------------------------------------------------- Verbindung

@pytest.mark.parametrize("mit_init_size", [True, False])
async def test_pool_haelt_nichts_von_selbst_offen(mit_init_size: bool, monkeypatch) -> None:
    gesehen: dict = {}

    async def neu(*, min_size=10, init_size=None, max_size=10, server_settings, **_k):
        gesehen.update(min_size=min_size, init_size=init_size, max_size=max_size)
        assert server_settings["synchronous_commit"] == "on", "bestätigt heißt gesichert"
        return "pool"

    async def alt(*, min_size=10, max_size=10, **_k):
        gesehen.update(min_size=min_size, max_size=max_size)
        return "pool"

    monkeypatch.setattr(db_modul.asyncpg, "create_pool", neu if mit_init_size else alt)
    d = db_modul.Datenbank(db_modul.Verbindungsdaten(host="h", port=1, database="d", user="u", password="p",
                                                     schema="lzs", ssl="aus"), quelle="test")
    await d.verbinden()
    assert gesehen == ({"min_size": 0, "init_size": 1, "max_size": 2} if mit_init_size
                       else {"min_size": 1, "max_size": 2})


async def test_platte_voll_beim_neu_laden(hass: HomeAssistant, db: FalscheDB, caplog) -> None:
    """Scheitert das Sichern, ging es bis zum HA-Neustart nicht weiter: Das Entladen galt als gescheitert."""
    entry = await _einrichten(hass, db)
    db.ausfall = True
    hass.states.async_set("sensor.a", "1")
    await hass.async_block_till_done()
    zu = []

    async def schliessen():
        zu.append(1)

    async def platte_voll(_daten):
        raise OSError("No space left on device")

    db.schliessen = schliessen
    with patch.object(entry.runtime_data.schreiber._store, "async_save", platte_voll):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert zu == [1] and entry.state is ConfigEntryState.NOT_LOADED
    assert "bis zu 1 noch nicht gelieferte Zeilen" in caplog.text
    db.ausfall = False
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED, "es wird weiter aufgezeichnet"


# --------------------------------------------------------------------- Übersicht der Profile

def _hinweise_0160(profile, immer, nie, entitaeten) -> dict:
    """Die Fassung bis 0.1.60 als Referenz (jede Entität gegen jedes Ziel)."""
    aus: dict = {"profile": {}, "listen": {}, "konflikte": []}
    doppelt = _doppelte_0160
    for name, liste in (("immer_senden", immer), ("nie_senden", nie)):
        aus["listen"][name] = {"treffer": sum(1 for e in entitaeten if any(ziel_trifft(z, e) for z in liste)),
                               "doppelt": doppelt(liste)}
    for e in entitaeten:
        a = [z for z in immer if ziel_trifft(z, e)]
        b = [z for z in nie if ziel_trifft(z, e)]
        if a and b:
            aus["konflikte"].append({"entity_id": e, "immer": a[0], "nie": b[0]})
    for p in profile:
        treffer, ueberdeckt, fest = [], {}, []
        for e in entitaeten:
            if not p.trifft(e):
                continue
            treffer.append(e)
            if any(ziel_trifft(z, e) for z in immer + nie):
                fest.append(e)
                continue
            for q in profile:
                if q.prio >= p.prio:
                    break
                if q.was == p.was and q.trifft(e):
                    ueberdeckt.setdefault(q.id, []).append(e)
                    break
        aus["profile"][p.id] = {
            "treffer": len(treffer), "treffer_liste": treffer[:200],
            "ueberdeckt": {k: v[:50] for k, v in ueberdeckt.items()},
            "ueberdeckt_anzahl": sum(len(v) for v in ueberdeckt.values()), "feste_liste": fest[:50],
            "doppelt": doppelt(list(p.ziele)),
            "leer": [z for z in p.ziele if not any(ziel_trifft(z, e) for e in entitaeten)]}
    return aus


def _doppelte_0160(ziele: list[str]) -> list[str]:
    aus = []
    for i, z in enumerate(ziele):
        for j, w in enumerate(ziele):
            if i != j and ziel_deckt(w, z) and (z != w or j < i):
                aus.append(f"{z} (schon durch {w})")
                break
    return aus


def _zufall(r: random.Random, viele: int, je_liste: int, profile: int):
    worte = ["bad", "keller", "pv", "akku", "temp", "power", "rssi", "energie", "a", "b"]

    def entitaet() -> str:
        name = "_".join(r.choice(worte) for _ in range(r.randint(1, 3)))
        return f"{r.choice(['sensor', 'switch', 'binary_sensor'])}.{name}{r.randint(0, 99) if r.random() < 0.5 else ''}"

    alle = sorted({entitaet() for _ in range(viele)}) or ["sensor.x"]

    def ziel() -> str:
        if r.random() < 0.55:
            return r.choice(alle) if r.random() < 0.9 else entitaet()
        z = r.choice(alle)
        i = r.randint(z.index(".") + 1, len(z))
        return z[:i] + "*" + (z[i + r.randint(0, 3):] if r.random() < 0.5 else "")

    def liste(n: int) -> list[str]:
        return [ziel() for _ in range(r.randint(0, n))]

    ps = [Profil(id=f"p{i}", name=f"P{i}", prio=i + 1, art=r.choice(["sperre", "freigabe"]),
                 was=r.choice(["entitaet", "attribute", "fehler"]), wann={"typ": "immer"}, mindestdauer=0,
                 ziele=tuple(liste(je_liste))) for i in range(profile)]
    return ps, liste(je_liste), liste(je_liste), alle


@pytest.mark.parametrize("saat", range(60))
def test_profil_uebersicht_gleich_wie_vorher(saat: int) -> None:
    r = random.Random(saat)
    ps, immer, nie, alle = _zufall(r, r.randint(0, 60), 8, r.randint(0, 5))
    assert profil_hinweise(ps, immer, nie, alle) == _hinweise_0160(ps, immer, nie, alle)
    assert _doppelte(immer + nie) == _doppelte_0160(immer + nie)


def test_profil_uebersicht_schneller() -> None:
    ps, immer, nie, alle = _zufall(random.Random(1), 6000, 60, 5)

    def dauer(f) -> float:
        beste = 9.0
        for _ in range(3):
            t = time.perf_counter()
            f(ps, immer, nie, alle)
            beste = min(beste, time.perf_counter() - t)
        return beste

    assert dauer(profil_hinweise) < dauer(_hinweise_0160) / 2
