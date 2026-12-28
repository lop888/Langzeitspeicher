"""0.1.65: Warteschlange und Ablage auf der HA-Platte als Wahrheitstafel (Lücken gefunden mit tests_extern/mutation)."""

from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path
from unittest.mock import patch
import uuid

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.lzs import warteschlange as ws
from custom_components.lzs.ablage import Ablage
from custom_components.lzs.const import SICHERN_WIEDER_MAX_S, SICHERN_WIEDER_S
from custom_components.lzs.schreiber_zeile import Zeile

SEK = timedelta(seconds=1)


def _z(vor: float = 5, wert: float = 1.0, *, wichtig: bool = False) -> Zeile:
    return Zeile(dt_util.utcnow() - vor * SEK, "sensor.a", wert, None, None, None, "letzter" if wichtig else "mittel", None, wichtig)


def _w(hass, ordner) -> ws.Warteschlange:
    return ws.Warteschlange(hass, str(ordner), Zeile.aus_json_geprueft)


# ------------------------------------------------------------------ Paket

def test_kennzahlen_je_zeilenstand() -> None:
    a, b, c = _z(30, wichtig=True), _z(10), _z(20, wichtig=True)
    p = ws.Paket(zeilen=[b, a, c])
    assert (p.aeltester, p.zaehler, p.juengster) == (a.zeit, 2, b.zeit)
    p.zeilen_setzen([c])
    assert (p.aeltester, p.zaehler, p.juengster) == (c.zeit, 1, c.zeit), "neu gerechnet"
    p.zeilen_setzen([])
    assert (p.aeltester, p.zaehler, p.juengster) == (None, 0, None)


# ------------------------------------------------------------------ Schreiben: ganz oder gar nicht

@pytest.mark.parametrize("schritt", ["write", "fsync", "replace", "ordner"])
@pytest.mark.parametrize("vorher", ["alt", None])
def test_schreiben_bricht_ab(tmp_path: Path, schritt: str, vorher) -> None:
    """Scheitert ein Schritt, liegt nichts Halbes da, und das Alte gilt weiter."""
    pfad = tmp_path / "unter" / "p.json"
    pfad.parent.mkdir()
    if vorher:
        pfad.write_text(vorher, encoding="utf-8")
    kaputt = {"write": ("builtins.open", OSError("voll")), "fsync": ("custom_components.lzs.warteschlange.os.fsync", OSError("voll")),
              "replace": ("custom_components.lzs.warteschlange.os.replace", OSError("voll")),
              "ordner": ("custom_components.lzs.warteschlange._ordner_festschreiben", KeyboardInterrupt())}[schritt]
    with patch(kaputt[0], side_effect=kaputt[1]), pytest.raises(type(kaputt[1])):
        ws._schreiben(str(pfad), "neu")
    da = pfad.read_text(encoding="utf-8") if pfad.exists() else None
    assert da == ("neu" if schritt == "ordner" else vorher) and [x.name for x in pfad.parent.iterdir()] == (["p.json"] if da else [])


def test_schreiben_schreibt_fest(tmp_path: Path) -> None:
    """Die Reihenfolge entscheidet: Inhalt, Datei, Umbenennen, Ordner. Sonst fehlt nach einem Stromausfall, was gesichert schien."""
    pfad, folge, ordner = tmp_path / "p.json", [], {}
    echt_open, echt_fsync, echt_replace, echt_close = os.open, os.fsync, os.replace, os.close

    def oeffnen(ziel, *a) -> int:
        fd = echt_open(ziel, *a)
        ordner[fd] = str(ziel)
        return fd

    def fsync(fd: int) -> None:
        folge.append(("Ordner", fd) if ordner.get(fd) == str(tmp_path) else ("Datei", os.fstat(fd).st_size))
        echt_fsync(fd)

    with (patch("custom_components.lzs.warteschlange.os.open", oeffnen), patch("custom_components.lzs.warteschlange.os.fsync", fsync),
          patch("custom_components.lzs.warteschlange.os.replace", lambda a, b: (folge.append(("umbenannt", None)), echt_replace(a, b))),
          patch("custom_components.lzs.warteschlange.os.close", lambda fd: (folge.append(("zu", fd)), echt_close(fd)))):
        assert ws._schreiben(str(pfad), "x" * 5000).fehler is None
    assert folge[:2] == [("Datei", 5000), ("umbenannt", None)]
    if os.name == "nt":
        assert folge[2:] == [], "Windows öffnet keinen Ordner zum Festschreiben"        # 0.1.66: ohne /proc, läuft überall
    else:
        assert [f[0] for f in folge[2:]] == ["Ordner", "zu"] and folge[2][1] == folge[3][1]


def test_schreiben_legt_den_ordner_an(tmp_path: Path) -> None:
    pfad = tmp_path / "a" / "b" / "p.json"
    assert ws._schreiben(str(pfad), "äöü") == 6 == os.path.getsize(pfad) and pfad.read_text(encoding="utf-8") == "äöü", "Größe in Byte"
    assert ws._schreiben(str(pfad), "x") == 1
    ws._ordner_festschreiben(str(tmp_path / "gibt es nicht"))


def test_loeschen(tmp_path: Path) -> None:
    """Was schon weg ist, ist gelöscht. Was sich nicht löschen lässt, hält die anderen nicht auf."""
    a, b, ordner = tmp_path / "a", tmp_path / "b", tmp_path / "ordner"
    a.write_text("x")
    b.write_text("x")
    ordner.mkdir()
    offen, fehler = ws._alle_loeschen([str(a), str(tmp_path / "fehlt"), str(ordner), str(b)])
    assert offen == [str(ordner)] and isinstance(fehler, OSError) and not a.exists() and not b.exists()
    assert ws._alle_loeschen([]) == ([], None)


# ------------------------------------------------------------------ Lesen

def _paket_datei(ordner: Path, name=None, **aenderung) -> Path:
    p = ws.Paket(zeilen=[_z(9), _z(8)])
    pfad = ordner / (name or p.dateiname)
    pfad.write_text(json.dumps({**p.als_json(), **aenderung}), encoding="utf-8")
    return pfad


@pytest.mark.parametrize(("fall", "aenderung", "text"), [
    ("gut", {}, None),
    ("Erstellzeit ohne Zeitzone", {"erstellt": "2026-12-25T01:00:00"}, "Erstellzeit ohne Zeitzone"),
    ("Zeile ohne Zeitzone", {"zeilen": "naiv"}, "ohne Zeitzone"),
    ("genau einen Tag später", {"zeilen": 86400}, None),
    ("später als einen Tag", {"zeilen": 86401}, "Zeile mit Zeit nach dem Erstellen des Pakets"),
    ("andere Kennung", {"id": str(uuid.uuid4())}, "Dateiname passt nicht zum Inhalt"),
    ("keine Zeilen", {"zeilen": None}, "NoneType"),
])
async def test_paket_pruefen(hass: HomeAssistant, tmp_path: Path, caplog, fall, aenderung, text) -> None:
    p = ws.Paket(zeilen=[_z(9), _z(8)])
    d = p.als_json()
    if isinstance(aenderung.get("zeilen"), int):
        z = _z()
        z.zeit = p.erstellt + aenderung["zeilen"] * SEK
        aenderung = {"zeilen": [*d["zeilen"], z.als_json()]}
    elif aenderung.get("zeilen") == "naiv":
        z = _z()
        z.zeit = z.zeit.replace(tzinfo=None)
        aenderung = {"zeilen": [*d["zeilen"], z.als_json()]}
    pfad = tmp_path / p.dateiname
    pfad.write_text(json.dumps({**d, **aenderung}), encoding="utf-8")
    w = _w(hass, tmp_path)
    n = await w.laden()
    assert pfad.exists(), "nie löschen"
    if text is None:
        assert n == len(json.loads(pfad.read_text())["zeilen"]) and w.pakete[0].id == p.id and w.pakete[0].erstellt == p.erstellt and w.unlesbar == []
        assert w.pakete[0].groesse == os.path.getsize(pfad) and w.pakete[0]._kennzahlen is not None, "beim Laden gerechnet, nicht später im Betrieb"
    else:
        assert n == 0 and w.pakete == [] and w.unlesbar == [pfad.name] and w.unlesbar_groesse == w.groesse == os.path.getsize(pfad), fall
        assert text in [r.getMessage() for r in caplog.records if r.levelname == "ERROR"][-1]


async def test_was_im_ordner_liegt(hass: HomeAssistant, tmp_path: Path) -> None:
    """Nur Pakete zählen. Abgebrochenes Schreiben wird weggeräumt, Fremdes bleibt unbeachtet liegen."""
    gut = [_paket_datei(tmp_path) for _ in range(3)]
    (tmp_path / "x.json.tmp").write_text("halb")
    (tmp_path / "ordner.tmp").mkdir()
    (tmp_path / "notiz.txt").write_text("fremd")
    (tmp_path / "ordner.json").mkdir()
    (tmp_path / "kein-utf8.json").write_bytes(b"\xff\xfe\x00")
    w = _w(hass, tmp_path)
    for _ in range(2):    # ein zweites Laden zählt nicht doppelt
        assert await w.laden() == w.zeilen == 6
        assert sorted(p.dateiname for p in w.pakete) == sorted(x.name for x in gut) and sorted(w.unlesbar) == ["kein-utf8.json", "ordner.json"]
        assert w.unlesbar_groesse == 3 and w.groesse == 3 + sum(os.path.getsize(x) for x in gut)
    assert sorted(x.name for x in tmp_path.iterdir()) == sorted([*(x.name for x in gut), "ordner.tmp", "notiz.txt", "ordner.json", "kein-utf8.json"])
    assert await _w(hass, tmp_path / "gibt es nicht").laden() == 0
    with patch("custom_components.lzs.warteschlange.os.remove", side_effect=PermissionError("nein")):
        (tmp_path / "y.json.tmp").write_text("halb")
        assert await w.laden() == 6, "nicht wegzuräumen: egal"


# ------------------------------------------------------------------ Pakete im Betrieb

async def test_ablegen_ersetzen_entfernen(hass: HomeAssistant, tmp_path: Path) -> None:
    w, kennung = _w(hass, tmp_path), uuid.uuid4()
    a = await w.ablegen([_z(9, 1.0), _z(8, 2.0, wichtig=True)], pid=kennung)
    b = await w.ablegen([_z(7, 3.0)])
    assert a.id == kennung != b.id and w.pakete == [a, b] and w.zeilen == 3 and w.zaehler == 1 and w.aeltester == a.zeilen[0].zeit
    assert w.groesse == a.groesse + b.groesse == sum(os.path.getsize(x) for x in tmp_path.iterdir())
    vorher = a.groesse
    await w.ersetzen(a, a.zeilen[1:])
    assert a.id == kennung and a.groesse < vorher and a.groesse == os.path.getsize(w._pfad(a)) and w.zeilen == 2 and w.aeltester == a.zeilen[0].zeit
    zweite = _w(hass, tmp_path)
    assert await zweite.laden() == 2 and [p.id for p in zweite.pakete] == [a.id, b.id], "so steht es auch auf der Platte"
    await w.ersetzen(a, [])
    assert w.pakete == [b] and [x.name for x in tmp_path.iterdir()] == [b.dateiname]
    b.zeilen_setzen([])
    assert w.aeltester is None and w.zaehler == 0
    await w.entfernen(b)
    assert w.pakete == [] and list(tmp_path.iterdir()) == [] and w.groesse == 0


async def test_erledigt_auch_wenn_loeschen_nicht_geht(hass: HomeAssistant, tmp_path: Path, caplog) -> None:
    """Ein Paket, dessen Datei liegen bleibt, geht nicht noch einmal raus. Gemeldet wird einmal, bis es wieder geht."""
    w = _w(hass, tmp_path)
    a, b, c, d = [await w.ablegen([_z()]) for _ in range(4)]
    await w.erledigen(a)
    assert w.pakete == [b, c, d] and w.zu_loeschen == [] and not os.path.exists(w._pfad(a))
    await w.erledigen(b, loeschen=False)
    assert w.pakete == [c, d] and w.zu_loeschen == [w._pfad(b)] and os.path.exists(w._pfad(b)), "eine andere Sicherung hängt noch daran"

    def meldungen() -> int:
        return sum("nicht löschbar" in r.getMessage() for r in caplog.records)

    with patch("custom_components.lzs.warteschlange._loeschen", side_effect=PermissionError("nein")):
        await w.erledigen(c)
        assert w.pakete == [d] and w.zu_loeschen == [w._pfad(b), w._pfad(c)] and meldungen() == 1
        await w.aufraeumen()
        assert w.zu_loeschen == [w._pfad(b), w._pfad(c)] and meldungen() == 1
    await w.aufraeumen()
    assert w.zu_loeschen == [] and [x.name for x in tmp_path.iterdir()] == [d.dateiname]
    with patch("custom_components.lzs.warteschlange._loeschen", side_effect=PermissionError("nein")):
        await w.erledigen(d)
    assert meldungen() == 2 and w.pakete == [], "ein neuer Fall"


# ------------------------------------------------------------------ Ablage

async def test_ablage_wartet_laenger_und_laenger(hass: HomeAssistant, hass_storage) -> None:
    ab = Ablage(hass, 1, "lzs_probe")
    jetzt = 1000.0
    with patch("custom_components.lzs.ablage.time.monotonic", side_effect=lambda: jetzt):
        assert ab.darf_wieder and not ab.gestoert
        with patch.object(Store, "_async_write_data", side_effect=WriteError(OSError("voll"))):
            for versuch, warte in enumerate([0, *(min(SICHERN_WIEDER_S * 2 ** i, SICHERN_WIEDER_MAX_S) for i in range(14))]):
                with pytest.raises(OSError, match="lzs_probe: voll"):
                    await ab.async_save({"x": versuch})
                assert ab.gestoert and ab.darf_wieder is (warte == 0), versuch
                if warte:
                    jetzt += warte - 0.5
                    assert not ab.darf_wieder, versuch
                    jetzt += 0.5
                assert ab.darf_wieder
        await ab.async_save({"x": "gut"})
        assert not ab.gestoert and ab.darf_wieder and hass_storage["lzs_probe"]["data"] == {"x": "gut"}
        with patch.object(Store, "_async_write_data", side_effect=WriteError(OSError("voll"))), pytest.raises(OSError):
            await ab.async_save({"x": 1})
        assert ab.gestoert and ab.darf_wieder, "danach beginnt es von vorn"
        with patch.object(Store, "_async_write_data", side_effect=WriteError(OSError("voll"))), pytest.raises(OSError):
            await ab.async_save({"x": 1})
        assert not ab.darf_wieder
        await ab.async_save({"x": "gut"})
        assert ab.darf_wieder, "gelungen (beim Beenden wird nicht gewartet): die Wartezeit ist hinfällig"


async def test_frische_warteschlange(hass: HomeAssistant, tmp_path: Path, caplog) -> None:
    """Die Sensoren fragen schon, bevor etwas geladen ist. Und scheitert gleich das erste Löschen, wird auch das gemeldet."""
    w = _w(hass, tmp_path)
    assert (w.pakete, w.unlesbar, w.unlesbar_groesse, w.zu_loeschen, w.zeilen, w.groesse, w.zaehler, w.aeltester) == ([], [], 0, [], 0, 0, 0, None)
    p = await w.ablegen([_z()])
    with patch("custom_components.lzs.warteschlange._loeschen", side_effect=PermissionError("nein")):
        await w.erledigen(p)
    assert sum("nicht löschbar" in r.getMessage() for r in caplog.records) == 1 and w.zu_loeschen == [w._pfad(p)]


# ------------------------------------------------------------------ Arbeitsspeicher

async def test_geladene_zeilen_teilen_sich_die_namen(hass: HomeAssistant, tmp_path: Path) -> None:
    """Nach einem langen Ausfall und einem Neustart brachte jede Zeile ihre eigene Kopie von Name, Art und Einheit mit.

    Bei voller Warteschlange (100 MB, rund 830.000 Zeilen) waren das über 100 MB Arbeitsspeicher zusätzlich.
    """
    w = _w(hass, tmp_path)
    jetzt = dt_util.utcnow()
    for i in range(3):
        await w.ablegen([Zeile(jetzt + i * SEK, "sensor.leistung_wohnzimmer", 1.0 + i, None, None, None, "mittel", "kWh/Tag"),
                         Zeile(jetzt + i * SEK, "sensor.modus_wohnzimmer", None, f"an {i}", None, None, "letzter", None)])
    neu = _w(hass, tmp_path)
    assert await neu.laden() == 6
    zeilen = [z for p in neu.pakete for z in p.zeilen]
    assert [(z.entity_id, z.wert_num, z.wert_text, z.art, z.einheit) for z in zeilen] == [
        x for i in range(3) for x in (("sensor.leistung_wohnzimmer", 1.0 + i, None, "mittel", "kWh/Tag"),
                                      ("sensor.modus_wohnzimmer", None, f"an {i}", "letzter", None))]
    for feld in ("entity_id", "art", "einheit"):
        werte = [getattr(z, feld) for z in zeilen if getattr(z, feld) is not None]
        assert len({id(x) for x in werte}) == len(set(werte)), f"{feld} liegt mehrfach im Speicher"
