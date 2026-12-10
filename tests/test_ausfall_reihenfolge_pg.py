"""Audit Runde 5, Befund 3: ausfall_seit bei Lieferungen in anderer Reihenfolge."""
from test_db_pg import SCHEMA, _abfrage, _t, db  # noqa: F401
from test_db_pg import pytestmark  # noqa: F401
from test_db_pg import auto_enable_custom_integrations  # noqa: F401

from custom_components.lzs.db import Lieferung


async def _stand(a):
    r = await _abfrage(f"SELECT zeit, wert_num, ausfall_seit FROM {SCHEMA}.letzter_wert WHERE entitaet_id = $1", a)
    return r[0]["zeit"], r[0]["wert_num"], r[0]["ausfall_seit"]


async def test_aeltere_lieferung_beendet_laufenden_ausfall_nicht(db) -> None:
    """Gültig um 0, Ausfall ab 5 (läuft). Danach kommt eine ältere Lieferung (gültig um 3)."""
    a = (await db.entitaeten_registrieren([("sensor.x", None, "mittel")]))["sensor.x"][0]
    await db.liefern(Lieferung([(_t(0), a, 1.0, None, None), (_t(5), a, None, None, None)]))
    await db.liefern(Lieferung([(_t(3), a, 2.0, None, None)]))
    assert await _stand(a) == (_t(3), 2.0, _t(5)), "laufender Ausfall durch ältere Daten beendet"


async def test_neuerer_gueltiger_wert_beendet_ausfall_weiterhin(db) -> None:
    """Gegenstück: Ein gültiger Wert nach dem Ausfallbeginn beendet ihn wie bisher."""
    a = (await db.entitaeten_registrieren([("sensor.y", None, "mittel")]))["sensor.y"][0]
    await db.liefern(Lieferung([(_t(0), a, 1.0, None, None), (_t(5), a, None, None, None)]))
    await db.liefern(Lieferung([(_t(7), a, 3.0, None, None)]))
    assert await _stand(a) == (_t(7), 3.0, None)


async def test_gleicher_zeitpunkt_wie_ausfallbeginn(db) -> None:
    """Gültiger Wert mit derselben Zeit wie der Ausfallbeginn, später geliefert: Der
    Ausfall bleibt (in einer Lieferung gewinnt bei gleicher Zeit ebenfalls die Markierung)."""
    a = (await db.entitaeten_registrieren([("sensor.z", None, "mittel")]))["sensor.z"][0]
    await db.liefern(Lieferung([(_t(0), a, 1.0, None, None), (_t(5), a, None, None, None)]))
    await db.liefern(Lieferung([(_t(5), a, 2.0, None, None)]))
    assert (await _stand(a))[2] == _t(5)
