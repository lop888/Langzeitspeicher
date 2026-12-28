"""0.1.65: Wechselt ein laufender Ausfall in einem Sperrfenster von „unbekannt“ zu „nicht verfügbar“, steht das nach dem Fenster da –
im Import wie im Betrieb. Und was beim Neuladen während eines Fensterwechsels gilt.

Gefunden mit neuen Saaten von test_import_wie_betrieb_0164 (812123, 812219, 812161).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.einlesen_logik import Punkt, Strom, verarbeiten
from custom_components.lzs.logik import fehler_code

from test_profile_0129 import FENSTER_JETZT, FENSTER_VORBEI, P, _db, _einrichten, _liefern, _zeilen

E = "sensor.x"
T = datetime(2026, 12, 1, 12, 0, 7, tzinfo=UTC)
MIN = timedelta(minutes=1)
UNBEKANNT, WEG = 1, 2


@pytest.mark.parametrize(("fall", "im_fenster", "danach"), [
    ("wechselt", [(5, "unavailable")], [(T + 9 * MIN + timedelta(seconds=53), WEG)]),
    ("wechselt und wieder zurück", [(5, "unavailable"), (6, "unknown")], []),
    ("bleibt", [], []),
    ("wechselt, dann wieder da", [(5, "unavailable"), (7, "3")], [(T + 7 * MIN, 0)]),
])
def test_import_code_wechselt_im_sperrfenster(fall: str, im_fenster: list, danach: list) -> None:
    """Gesperrt von Minute 2 bis 10. Der Ausfall läuft seit Minute 1."""
    zu, auf = T + 2 * MIN, (T + 10 * MIN).replace(second=0)
    punkte = [Punkt(T, "1"), Punkt(T + MIN, "unknown"), *(Punkt(T + m * MIN, w) for m, w in im_fenster)]
    aus = verarbeiten(punkte, Strom(), ungueltig=frozenset({"unknown", "unavailable"}), modus="verwerfen",
                      wert_aufteilen=lambda s: (float(s), None), nur_attribute_ignorieren=True, attribute=None,
                      werte_erlaubt=lambda _t: True, fehler=lambda t: (not zu <= t < auf, 0), fehler_code=fehler_code, bis=T + 20 * MIN)
    assert aus.fehler == [(T + MIN, UNBEKANNT), *danach], fall


async def test_betrieb_code_wechselt_im_sperrfenster(hass: HomeAssistant, freezer) -> None:
    """Zum Vergleich derselbe Ablauf im Betrieb."""
    db = _db()
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    hass.states.async_set(E, "1")
    hass.states.async_set(E, "unknown")
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "profile": [P(ziele=[E], wann=FENSTER_JETZT())]})
    await hass.async_block_till_done()
    freezer.tick(MIN)
    hass.states.async_set(E, "unavailable")
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=1))
    s._profil_minute(dt_util.utcnow())
    await _liefern(hass, entry)
    assert [w for _t, w in _zeilen(db, E + "#f1g")] == [UNBEKANNT, WEG] and _zeilen(db, E + "#f1g")[-1][0] == dt_util.utcnow()


@pytest.mark.parametrize(("fenster", "damals"), [("noch gesperrt", False), ("schon frei", True)])
async def test_neu_geladen_waehrend_das_fenster_endet(hass: HomeAssistant, freezer, fenster: str, damals: bool) -> None:
    """Der Wert stammt aus der Sperre. In die Datenbank gehört er mit dem Zeitpunkt, ab dem er gespeichert werden darf."""
    hass.states.async_set(E, "7")
    seit = hass.states.get(E).last_updated
    freezer.tick(timedelta(minutes=90 if not damals else 5))
    db = _db()
    entry = await _einrichten(hass, db, profile=[P(was="entitaet", ziele=[E], wann=FENSTER_VORBEI())])
    await _liefern(hass, entry)
    assert _zeilen(db, E) == [(seit if damals else dt_util.utcnow(), 7.0)]
