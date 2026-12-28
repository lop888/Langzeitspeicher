"""Zusatztests aus der unabhängigen Nachprüfung von 0.1.65 (Anhang A des Prüfberichts), ab hier wörtlich übernommen.

Gegen 0.1.65: 8 von 11 scheitern (W01, W02, P01, P02), test_gueltig (3) besteht. Dieselben Fälle an jeder Stelle, mit Wiederholung,
Neustart und Nachlieferung prüfen test_paket_identitaet_0166.py und test_profil_zahlen_0166.py.
"""

import errno
from unittest.mock import patch
import pytest
from homeassistant.exceptions import ServiceValidationError
from custom_components.lzs import warteschlange as ws
from custom_components.lzs.logik import profil_entscheiden
from test_profile_0129 import _einrichten, _db, P


@pytest.mark.parametrize(
    ("feld", "wert"),
    [
        ("prio", 10.9),
        ("prio", True),
        ("mindestdauer", 0.9),
        ("mindestdauer", -0.5),
        ("mindestdauer", True),
    ],
)
async def test_ganzzahl(hass, feld, wert):
    e = await _einrichten(hass, _db())
    profil = {"name": "Test", "prio": 10, "ziele": ["sensor.x"], feld: wert}
    try:
        await hass.services.async_call(
            "lzs", "profil_setzen", {"profil": profil}, blocking=True
        )
    except ServiceValidationError:
        return
    await hass.async_block_till_done()
    p = e.runtime_data.schreiber.profile
    print(
        "WERT",
        feld,
        wert,
        p,
        profil_entscheiden("sensor.x", "fehler", [], [], p, lambda _: True),
    )
    pytest.fail("Ungueltige Eingabe akzeptiert")


async def test_altprofil(hass):
    e = await _einrichten(hass, _db(), profile=[P(prio="kaputt")])
    assert not e.runtime_data.schreiber.profile
    try:
        await hass.services.async_call(
            "lzs",
            "profil_setzen",
            {"profil": {"name": "Neu", "prio": 20}},
            blocking=True,
        )
    except ServiceValidationError:
        return
    await hass.async_block_till_done()
    assert any(p.prio == 20 for p in e.runtime_data.schreiber.profile)


def test_verzeichnis_eio(tmp_path, caplog):
    pfad = tmp_path / "probe.json"
    with (
        patch.object(ws.os, "open", return_value=987654),
        patch.object(ws.os, "close"),
        patch.object(
            ws.os, "fsync", side_effect=[None, OSError(errno.EIO, "Test-EIO")]
        ) as sync,
    ):
        try:
            ws._schreiben(str(pfad), "ok")
        except OSError:
            return
        assert sync.call_count == 2
    assert any(r.levelno >= 30 and r.name == ws.__name__ for r in caplog.records)


async def test_nach_replace(hass, tmp_path):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from test_warteschlange_tabelle_0165 import _z, _w

    db = _db()
    e = await _einrichten(hass, db)
    s = e.runtime_data.schreiber
    s.warteschlange = _w(hass, tmp_path)
    s.puffer = [_z(120)]
    jetzt = dt_util.utcnow()
    s._zuletzt_versiegelt = jetzt - timedelta(seconds=125)
    echt = ws.os.path.getsize

    def fehler(p):
        if str(p).endswith(".json") and str(p).startswith(str(tmp_path)):
            raise OSError(errno.EIO, "Test-EIO nach replace")
        return echt(p)

    with patch.object(ws.os.path, "getsize", fehler):
        await s._versiegeln(jetzt)
    await s._versiegeln(jetzt + timedelta(seconds=125))
    neu = _w(hass, tmp_path)
    n = await neu.laden()
    print("PAKETE", n, [(str(p.id), p.zeilen[0].zeit.isoformat()) for p in neu.pakete])
    s.warteschlange = neu
    await s.leeren()
    print("EMPFANG", db.werte("sensor.a"))
    assert len(db.werte("sensor.a")) == 1
    assert n == 1


@pytest.mark.parametrize("wert", [0, 1, 3600])
async def test_gueltig(hass, wert):
    e = await _einrichten(hass, _db())
    await hass.services.async_call(
        "lzs",
        "profil_setzen",
        {"profil": {"name": "Test", "prio": 10, "mindestdauer": wert}},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert e.runtime_data.schreiber.profile[0].mindestdauer == wert
