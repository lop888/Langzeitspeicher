"""Export: Datenlücken von lzs beim Mittel aus den Rohdaten.

Befund aus einem Lauf auf der Test-HA (22.12.2026): Nach einer Datenlücke (lzs lief nicht) schreibt lzs nur
Werte, die sich geändert haben. Der Export hielt einen Sensor danach bis zu seiner nächsten Änderung für unbekannt – bei der
Backup-Größe acht Stunden später fehlte im Mittel der alte Wert.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

import pytest

from homeassistant.core import HomeAssistant

from custom_components.lzs import ausgeben_logik as lg
from test_ausgeben_ha import (  # noqa: F401 – Fixtures
    W,
    ExportDB,
    _basis,
    _export,
    _export_an,
    _ha_lesen,
    _start,
    auto_enable_custom_integrations,
    db,
)
from test_einlesen_ha import _setze

H = timedelta(hours=1)
M = timedelta(minutes=1)
T = datetime(2026, 12, 16, 20, tzinfo=UTC)


def _w(t, w):
    return (t, float(w), None, "wert")


def _k(t):
    return (t, None, None, "keine_daten")


def test_unveraendert_ueber_die_luecke_gilt_durchgehend() -> None:
    """Backup-Größe: 8937 seit gestern, Lücke am Abend, nächste Änderung um 05:42 Uhr."""
    punkte = [_w(T - 50 * M, 8937), _k(T + 3 * M), _w(T + 8 * H + 42 * M, 8963)]
    lauf = lg.RohLauf([(T + 3 * M, T + 12 * M)])
    mm = lauf.stunden(punkte, T - H, T + 9 * H)
    assert mm[T + 8 * H] == (8937, 8963)
    assert lauf.mittel[T + 8 * H] == pytest.approx((42 * 8937 + 18 * 8963) / 60)


def test_neuer_wert_in_der_luecke_davor_unbekannt() -> None:
    """Kam in der Lücke ein neuer Wert, ist offen, was davor war: Die Zeit bis dahin zählt nicht mit."""
    punkte = [_w(T - 50 * M, 10), _k(T + 4 * M), _w(T + 15 * M, 40), _w(T + 30 * M, 20)]
    lauf = lg.RohLauf([(T + 4 * M, T + 16 * M)])
    assert lauf.stunden(punkte, T - H, T + H)[T] == (10, 40)
    # Abschnitte: 0–5 mit 10, 5–15 unbekannt, 15–30 mit 40, 30–60 mit 20
    assert lauf.mittel[T] == pytest.approx((1 * 10 + 3 * 40 + 6 * 20) / 10)


def test_luecke_ohne_ende_bleibt_unbekannt() -> None:
    punkte = [_w(T - 50 * M, 10), _k(T + 5 * M), _w(T + H + 30 * M, 20)]
    lauf = lg.RohLauf([])
    assert lauf.stunden(punkte, T - H, T + 2 * H)[T + H] == (20, 20)


def test_ausfall_vor_oder_nach_der_luecke() -> None:
    aus = (T - 10 * M, None, None, "ausfall")
    punkte = [_w(T - 50 * M, 10), aus, _k(T + 5 * M), _w(T + 40 * M, 20)]
    lauf = lg.RohLauf([(T + 5 * M, T + 15 * M)])
    assert lauf.stunden(punkte, T - H, T + H)[T] == (20, 20), "war schon ausgefallen"
    punkte = [_w(T - 50 * M, 10), _k(T + 4 * M), (T + 14 * M, None, None, "ausfall"), _w(T + 40 * M, 20)]
    lauf = lg.RohLauf([(T + 4 * M, T + 15 * M)])
    lauf.stunden(punkte, T - H, T + H)
    assert lauf.mittel[T] == pytest.approx((1 * 10 + 4 * 20) / 5), "fällt in der Lücke aus: bis dahin unbekannt"


@pytest.mark.parametrize("breite", [1, 2, 3, 5, 24])
def test_luecke_ueber_fenstergrenzen(breite: int) -> None:
    """Jedes Fenster beginnt mit einer eigenen Lückenzeile, solange die Lücke läuft (wie werte())."""
    beginn, ende = T + 2 * H + 20 * M, T + 11 * H + 10 * M
    werte = [_w(T + 5 * M, 7), _w(T + 13 * H + 30 * M, 9)]
    lauf = lg.RohLauf([(beginn, ende)])
    aus = {}
    a = T
    while a < T + 24 * H:
        b = min(a + breite * H, T + 24 * H)
        zeilen = [p for p in werte if a <= p[0] < b]
        if beginn < b and ende > a:
            zeilen.append(_k(max(beginn, a)))
        aus.update(lauf.stunden(sorted(zeilen, key=lambda p: p[0]), a, b))
        a = b
    assert aus[T + 13 * H] == (7, 9) and lauf.mittel[T + 13 * H] == pytest.approx(8)


def test_ende_genau_auf_der_fenstergrenze() -> None:
    lauf = lg.RohLauf([(T + 30 * M, T + 3 * H)])
    lauf.stunden([_w(T, 5), _k(T + 30 * M)], T, T + H)
    lauf.stunden([_k(T + H)], T + H, T + 3 * H)
    lauf.stunden([_w(T + 3 * H + 30 * M, 7)], T + 3 * H, T + 4 * H)
    assert lauf.mittel[T + 3 * H] == pytest.approx(6)


def test_sensor_laeuft_nach_der_luecke_erst_an() -> None:
    """HA-Neustart: Der Sensor kommt erst Minuten nach dem Ende der Lücke wieder (flur_unten_wohn_lqi, 16.12.)."""
    punkte = [_w(T - 50 * M, 100), _k(T + 4 * M), _w(T + 20 * M, 90)]
    lauf = lg.RohLauf([(T + 4 * M, T + 12 * M)])
    lauf.stunden(punkte, T - H, T + H)
    assert lauf.mittel[T] == pytest.approx((1 * 100 + 8 * 90) / 9)


def test_derselbe_wert_noch_einmal_heisst_ausgefallen() -> None:
    """Wechselrichter nachts, Ausfall nicht aufgezeichnet: 0 vor der Lücke, morgens wieder 0, dann 50 Hz (17.12.)."""
    punkte = [_w(T - 50 * M, 0), _k(T + 4 * M), _w(T + 12 * H + 45 * M, 0), _w(T + 12 * H + 55 * M, 50)]
    for breite in (6, 24):
        lauf = lg.RohLauf([(T + 4 * M, T + 12 * M)])
        a = T - H
        while a < T + 13 * H:
            b = min(a + breite * H, T + 13 * H)
            lauf.stunden([p for p in punkte if a <= p[0] < b], a, b)
            a = b
        assert lauf.mittel[T + 12 * H] == pytest.approx(50 / 3)


def test_ohne_luecken_unveraendert() -> None:
    zufall = random.Random(4)
    punkte = sorted((T + zufall.uniform(-1, 9) * H, *zufall.choice([(5.0, None, "wert"), (8.5, None, "wert"),
                                                                    (None, None, "ausfall")])) for _ in range(150))
    a, b = lg.RohLauf(), lg.RohLauf([(T - 9 * H, T - 8 * H)])
    assert a.stunden(punkte, T - H, T + 9 * H) == b.stunden(punkte, T - H, T + 9 * H) and a.mittel == b.mittel


async def test_export_nach_einer_luecke(recorder_mock, hass: HomeAssistant, db: ExportDB) -> None:
    t0 = _basis(12)
    _setze(hass, "sensor.p", "5", t0, W)
    entry = await _start(hass, db)
    db.geloescht = t0 - 5 * H
    db.stunden("sensor.p", t0, [4.0, *[(4.0, "unveraendert")] * 5, 6.0])
    db.roh["sensor.p"] = [_w(t0 + 10 * M, 4), _k(t0 + 90 * M), _w(t0 + 6 * H + 30 * M, 8)]
    db.luecken = [(t0 + 90 * M, t0 + 100 * M)]
    abfragen = []
    alt = db.datenluecken
    db.datenluecken = lambda von, bis: abfragen.append(von) or alt(von, bis)
    await _export(hass, entry, zeitraum="von_bis", von=t0, bis=t0 + 7 * H, filter="nur_auswahl",
                  auswahl=["sensor.p"])
    da = await _ha_lesen(hass, "sensor.p", t0, t0 + 7 * H)
    r = da[t0 + 6 * H]
    assert (r["min"], r["max"]) == (4.0, 8.0) and r["mean"] == pytest.approx(6.0)
    assert len(abfragen) == 1
