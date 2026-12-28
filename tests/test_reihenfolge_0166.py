"""0.1.66: Was HA beim Beenden rettet, ist nicht ganz nach der Zeit sortiert (gefunden mit test_zufall_alles_0163, Folge 20045).

Fielen vorher Messwerte weg, weil die Warteschlange voll war, steht ihr letzter Stand in der Sicherung hinter dem Puffer (_sichern). Nach dem
Start kommt beides in ein Paket. Wurde die Warteschlange wieder voll, blieb beim Ausdünnen je Minute die hinterste Zeile stehen, also dieser
ältere Wert. Die neueren derselben Minute fielen weg, und das Lebenszeichen behauptete weiter, dort sei alles da.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.lzs.const import OPT_WARTESCHLANGE_MB
from custom_components.lzs.logik import ausduennen
from custom_components.lzs.schreiber_zeile import Zeile

from test_integration import db  # noqa: F401  (Fixture)
from test_sicherung_tabelle_0165 import MB, _ersetzen, _s, _speichern, _uhr_steht, _z  # noqa: F401  (Fixture)

SEK = timedelta(seconds=1)
T0 = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)


def test_ausduennen_entscheidet_nach_der_zeit() -> None:
    """In welcher Reihenfolge die Zeilen auch stehen: Je Entität und Minute bleibt die mit der spätesten Zeit, mit dem jüngsten Attributsatz."""
    minute = lambda z: (z.e, z.zeit.replace(second=0))  # noqa: E731
    roh = [("a", 5, "w"), ("a", 20, "x"), ("a", 40, None), ("b", 10, "y"), ("a", 70, None), ("Z", 30, "z")]
    for folge in permutations(roh):
        zeilen = [SimpleNamespace(e=e, zeit=T0 + s * SEK, attr_hash=h, attr_json=h, s=s) for e, s, h in folge]
        behalten, weg = ausduennen(zeilen, lambda z: z.e == "Z", minute, lambda z: z.zeit)
        assert sorted(z.s for z in behalten) == [10, 30, 40, 70] and sorted(z.s for z in weg) == [5, 20], folge
        assert [z.s for z in behalten] == [s for _e, s, _h in folge if s in (10, 30, 40, 70)], "Reihenfolge bleibt"
        assert {z.s: z.attr_hash for z in behalten} == {10: "y", 30: "z", 40: "x", 70: None}, folge


def test_ausduennen_gleiche_zeit() -> None:
    """Zwei Zeilen mit derselben Zeit: die hintere, wie bisher."""
    zeilen = [SimpleNamespace(zeit=T0, nr=i, attr_hash=h, attr_json=h) for i, h in enumerate(("x", "y", None))]
    behalten, weg = ausduennen(zeilen, lambda z: False, lambda z: 0, lambda z: z.zeit)
    assert [z.nr for z in behalten] == [2] and [z.nr for z in weg] == [0, 1] and behalten[0].attr_hash == "y"


async def test_volle_warteschlange_nach_dem_neustart_behauptet_nichts_falsches(hass: HomeAssistant, db) -> None:  # noqa: F811
    s = await _s(hass, db, **{OPT_WARTESCHLANGE_MB: 1})
    beginn = dt_util.utcnow().replace(second=0, microsecond=0) - 600 * SEK
    # Beim Beenden: Ein Wert von :00 war der letzte, der wegen der vollen Warteschlange wegfiel, danach kamen noch drei
    s._verworfen_stand = {"sensor.a": _z(zeit=beginn, wert=1.0)}
    s.puffer = [_z(zeit=beginn + 15 * SEK, wert=2.0), _z(zeit=beginn + 30 * SEK, wert=3.0), _z(zeit=beginn + 30 * SEK, wert=9.0, eid="sensor.z", zaehler=True)]
    gesichert: list = []
    with patch.object(s._store, "async_save", _speichern(gesichert)):
        await s._sichern(mit_puffer=True)
    zeilen = [Zeile.aus_json(z) for z in gesichert[0]["puffer"]]
    assert sorted(z.wert_num for z in zeilen) == [1.0, 2.0, 3.0, 9.0]
    # Nach dem Start liegt das als ein Paket auf der Platte. Ab der ersten Minute danach lief HA, und nichts davon fehlt
    s._verworfen_stand, s._verworfen_zeiten, s.puffer = {}, [], []
    s._lebend_frueher = [(beginn + SEK, beginn + 50 * SEK)]
    p = await s.warteschlange.ablegen(zeilen)
    p.groesse = 2 * MB
    folge: list = []
    ersetzen = _ersetzen(2 * MB)          # auch danach reicht der Platz nicht: erst ausdünnen, dann verwerfen

    async def mitschreiben(paket, behalten) -> None:
        folge.append([z.wert_num for z in behalten])
        await ersetzen(paket, behalten)

    with patch.object(s.warteschlange, "ersetzen", mitschreiben), patch.object(s._store, "async_save", _speichern([])):
        await s._warteschlange_begrenzen()
    assert [sorted(w) for w in folge] == [[3.0, 9.0], [9.0]], "der neueste der Minute bleibt am längsten"
    assert s._verworfen_stand["sensor.a"].wert_num == 3.0
    fehlt = [beginn + 15 * SEK, beginn + 30 * SEK]
    assert not [t for t in fehlt for a, b in s._lebend_frueher if a < t < b], "gilt als lückenlos, obwohl die Werte weg sind"
    assert all(any(a <= t <= b for a, b in s._verworfen_zeiten) for t in fehlt)
