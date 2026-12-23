"""Prüfung 19.12.2026 (0.1.48): laufende Ausfälle nach einem Start ohne db-server.

Gefunden im Ende-zu-Ende-Dauerlauf (tests_extern/e2e): Startet HA, während der db-server weg ist,
weiß lzs noch nicht, ob der Server Fehler-Entitäten behält (SQL 013) – in dieser Zeit schreibt es keine.
Blieb ein Sensor danach ungültig, kam kein neues Event mehr: Die Fehler-Entität stand weiter auf 0
(bzw. auf ihrem alten Code), der laufende Ausfall fehlte in Ausfall-Liste, Rangliste und Board, bis
sich der Sensor wieder änderte oder HA neu startete.

Gegenprobe: _fehler_nachpruefen in schreiber_start.py zu `return` machen – die Tests mit "nachgetragen"
schlagen fehl.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

from test_integration import DATEN, FalscheDB, _einrichten, _liefern
from test_offline_0133 import Weg

F = "sensor.a#f1g"


class DB(FalscheDB):
    """Wie die echte Datenbank: Ob der Server Fehler-Entitäten kennt, steht erst nach der Schema-Prüfung fest."""

    def __init__(self) -> None:
        super().__init__()
        self.mit_fehler = False

    async def schema_pruefen(self):
        self.mit_fehler = True
        return 4

    def fehler(self, eid: str) -> list[tuple]:
        """(Zeit, Code) der Fehler-Entität, in der Reihenfolge der Zeit."""
        name = eid + "#f1g"
        if name not in self.register:
            return []
        nr = self.nr(name)
        return sorted((r[0], r[2]) for r in self.messung if r[1] == nr)

    def offen(self, eid: str, code: float, zeit) -> None:
        """In der DB steht aus der Zeit vor dem Neustart ein offener Ausfall."""
        name = eid + "#f1g"
        self.register[name] = (len(self.register) + 1, "letzter", None)
        self.letzte[name] = (zeit, code, None)


async def _offline(hass: HomeAssistant, db: DB, **optionen) -> tuple[MockConfigEntry, Weg]:
    weg = Weg(db)
    optionen.setdefault("startsperre", 0)
    optionen.setdefault("fehler_entitaeten", True)
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, **optionen},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, weg


async def _sperre_abwarten(s) -> None:
    """Das Ende der Startsperre (Timer mit 0 s) läuft je nach HA-Version erst einen Schleifendurchlauf später."""
    for _ in range(200):
        if s._sperre_vorbei is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Ende der Startsperre nicht gelaufen")


async def test_offline_start_laufender_ausfall_wird_nachgetragen(hass: HomeAssistant) -> None:
    db = DB()
    entry, weg = await _offline(hass, db)
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    assert s.offline and not s.fehler_aktiv
    hass.states.async_set("sensor.a", "5")
    hass.states.async_set("sensor.a", "unavailable")     # fällt aus, solange der db-server weg ist
    hass.states.async_set("sensor.b", "1")
    hass.states.async_set("sensor.b", "unknown")
    hass.states.async_set("sensor.b", "2")               # kurzer Ausfall ganz in der Zeit ohne db-server
    await hass.async_block_till_done()
    seit = hass.states.get("sensor.a").last_changed
    await _liefern(hass, entry)                           # Versuch scheitert
    assert db.messung == []

    weg.an = True
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert not s.offline and s.fehler_aktiv
    assert db.werte("sensor.a") == [(5.0, None)]
    assert db.fehler("sensor.a") == [(seit, 2.0)]         # vorher: keine Zeile, Ausfall unsichtbar
    assert db.fehler("sensor.b") == []                    # begann und endete offline: fehlt wie dokumentiert
    assert s.stats["fehler_nachgetragen"] == 1 and not s._fehler_verpasst

    hass.states.async_set("sensor.a", "6")                # der Betrieb schließt ihn wie gewohnt
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert [c for _z, c in db.fehler("sensor.a")] == [2.0, 0.0]
    # kein zweites Mal
    await _liefern(hass, entry)
    assert [c for _z, c in db.fehler("sensor.a")] == [2.0, 0.0]


async def test_offline_start_stand_aus_der_db_wird_fortgeschrieben(hass: HomeAssistant) -> None:
    """Offene Ausfälle von vor dem Neustart: gleicher Code -> nichts, anderer Code -> Wechsel, gültig -> 0."""
    db = DB()
    alt = dt_util.utcnow() - timedelta(hours=5)
    for eid in ("sensor.gleich", "sensor.wechsel", "sensor.zurueck"):
        db.offen(eid, 2.0, alt)
    hass.states.async_set("sensor.gleich", "unavailable")
    hass.states.async_set("sensor.wechsel", "unknown")
    hass.states.async_set("sensor.zurueck", "7")
    entry, weg = await _offline(hass, db)
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    ende_sperre = s._sperre_vorbei
    weg.an = True
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.fehler("sensor.gleich") == []                               # läuft unverändert weiter
    assert db.fehler("sensor.wechsel") == [(ende_sperre, 1.0)]            # unavailable -> unknown
    assert [c for _z, c in db.fehler("sensor.zurueck")] == [0.0]          # wie bisher vom Startbestand


async def test_offline_start_zeitpunkt_fruehestens_ende_der_startsperre(hass: HomeAssistant, freezer) -> None:
    """Schon beim Start ungültig: Der Ausfall beginnt wie bei einem Start mit db-server am Ende der Startsperre."""
    db = DB()
    hass.states.async_set("sensor.a", "unavailable")
    freezer.tick(timedelta(seconds=30))
    entry, weg = await _offline(hass, db, startsperre=60)
    s = entry.runtime_data.schreiber
    ende = s._start_bis
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert s._sperre_vorbei == ende and s._fehler_verpasst
    freezer.tick(timedelta(seconds=300))
    weg.an = True
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.fehler("sensor.a") == [(ende, 2.0)]


async def test_verbindung_kommt_in_der_startsperre_zurueck_genau_eine_zeile(hass: HomeAssistant, freezer) -> None:
    """Der Startbestand läuft dann vor dem Ende der Sperre: Dort wird erfasst, nicht doppelt."""
    db = DB()
    hass.states.async_set("sensor.a", "unavailable")
    entry, weg = await _offline(hass, db, startsperre=60)
    s = entry.runtime_data.schreiber
    ende = s._start_bis
    freezer.tick(timedelta(seconds=10))
    weg.an = True
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert not s.offline and not s._startbestand_offen and db.fehler("sensor.a") == []   # Sperre läuft noch
    freezer.tick(timedelta(seconds=51))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.fehler("sensor.a") == [(ende, 2.0)]
    assert s.stats["fehler_nachgetragen"] == 0 and not s._fehler_verpasst


async def test_sql_013_erst_spaeter_eingespielt(hass: HomeAssistant) -> None:
    """Server ohne SQL 013: Ein toter Sensor wird erfasst, sobald die Schema-Prüfung 013 findet (alle 10 min)."""
    db = FalscheDB()
    db.mit_fehler = False
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    assert F not in db.register
    db.mit_fehler = True
    assert await s.schema_nachpruefen() is None
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None)]


async def test_normaler_start_unveraendert(hass: HomeAssistant) -> None:
    """Mit db-server beim Start: keine Nachprüfung, keine zusätzliche Zeile."""
    db = FalscheDB()
    db.mit_fehler = True
    hass.states.async_set("sensor.a", "unavailable")
    entry = await _einrichten(hass, db, fehler_entitaeten=True)
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    hass.states.async_set("sensor.b", "unknown")
    await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert db.werte(F) == [(2.0, None)] and db.werte("sensor.b#f1g") == [(1.0, None)]
    assert s.stats["fehler_nachgetragen"] == 0 and not s._fehler_verpasst


async def test_option_aus_keine_nachpruefung(hass: HomeAssistant) -> None:
    db = DB()
    entry, weg = await _offline(hass, db, fehler_entitaeten=False)
    s = entry.runtime_data.schreiber
    await _sperre_abwarten(s)
    hass.states.async_set("sensor.a", "unavailable")
    await hass.async_block_till_done()
    weg.an = True
    await _liefern(hass, entry)
    await _liefern(hass, entry)
    assert not s._fehler_verpasst and db.fehler("sensor.a") == []


# ---------------------------------------------------------------- Beenden, während eine Lieferung gebildet wird
#
# Gefunden im Dauerlauf mit hängender Verbindung: Für eine Lieferung nimmt lzs die Zeilen aus dem Puffer und
# lässt den db-server neue Entitäten/Attributsätze nummerieren. Antwortet der in diesem Moment nicht (Verbindung
# hängt, kein Abbruch) und wird HA beendet oder die Integration neu geladen, wartete das Beenden 15 s und
# sicherte dann Puffer und offene Lieferung – die Zeilen dieses Takts standen in keinem von beiden und gingen
# verloren (bis zu etwa einer Minute an Werten).
# Gegenprobe: in _sichern das `*self._in_arbeit,` entfernen -> erster Test rot; die Prüfung
# `if self._beendet and not letzter: break` vor dem Senden entfernen -> zweiter Test rot.

async def _haengende_lieferung(hass, db):
    """Ein Takt bleibt beim Nummerieren einer neuen Entität am db-server hängen; danach kommt noch ein Wert."""
    entry = await _einrichten(hass, db)
    s = entry.runtime_data.schreiber
    haengt, frei = asyncio.Event(), asyncio.Event()
    orig = db.entitaeten_registrieren

    async def wartet(neue):
        haengt.set()
        await frei.wait()
        return await orig(neue)

    db.entitaeten_registrieren = wartet
    hass.states.async_set("sensor.neu", "1")
    await hass.async_block_till_done()
    takt = asyncio.ensure_future(s.leeren())
    await asyncio.wait_for(haengt.wait(), 5)
    hass.states.async_set("sensor.neu", "2")
    await hass.async_block_till_done()
    return entry, s, takt, frei, orig


async def _neu_starten(hass, db, entry) -> None:
    with patch("custom_components.lzs.Datenbank", return_value=db):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _liefern(hass, entry)
    await _liefern(hass, entry)


async def test_beenden_waehrend_lieferung_gebildet_wird_verliert_nichts(hass: HomeAssistant) -> None:
    db = FalscheDB()
    entry, s, takt, frei, orig = await _haengende_lieferung(hass, db)
    assert s.puffer_laenge == 2                       # beide Werte zählen als nicht ausgeliefert
    with patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    # Die Verbindung des beendeten Schreibers ist zu: Sein hängender Takt scheitert jetzt
    db.ausfall = True
    frei.set()
    await takt
    db.ausfall = False
    db.entitaeten_registrieren = orig
    assert db.messung == []
    await _neu_starten(hass, db, entry)
    assert db.werte("sensor.neu") == [(1.0, None), (2.0, None)]      # vorher fehlte die 1


async def test_beenden_waehrend_lieferung_gebildet_wird_nichts_doppelt(hass: HomeAssistant) -> None:
    """Kommt die Antwort des db-servers erst nach der Sicherung, sendet der alte Takt nicht mehr."""
    db = FalscheDB()
    entry, s, takt, frei, orig = await _haengende_lieferung(hass, db)
    with patch("custom_components.lzs.schreiber.LETZTER_VERSUCH_SEKUNDEN", 0.2):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    frei.set()                                        # db-server antwortet doch noch, Verbindung steht
    await takt
    db.entitaeten_registrieren = orig
    assert db.messung == []
    await _neu_starten(hass, db, entry)
    assert db.werte("sensor.neu") == [(1.0, None), (2.0, None)]


async def test_antwort_kommt_noch_vor_dem_zeitlimit(hass: HomeAssistant) -> None:
    """Löst sich der Hänger innerhalb der 15 s, liefert der letzte Versuch alles normal aus."""
    db = FalscheDB()
    entry, s, takt, frei, orig = await _haengende_lieferung(hass, db)
    hass.loop.call_later(0.1, frei.set)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await takt
    db.entitaeten_registrieren = orig
    assert db.werte("sensor.neu") == [(1.0, None), (2.0, None)]
    await _neu_starten(hass, db, entry)
    assert db.werte("sensor.neu") == [(1.0, None), (2.0, None)]


# ---------------------------------------------------------------- Obergrenze für jeden Aufruf am db-server
#
# Gefunden im Dauerlauf mit hängender Verbindung: asyncpg schließt abgelaufene vorbereitete Anweisungen ohne
# Zeitlimit (connection.py, _cleanup_stmts: „so we ignore the timeout“). Antwortete der db-server genau dort
# nicht mehr, wartete der Lieferlauf ohne Ende und hielt seine Sperre – keine Lieferung, kein Versiegeln.
# Gegenprobe: bei einer Methode in db.py das @_begrenzt entfernen – der zugehörige Aufruf hier läuft ins Zeitlimit
# des Tests (asyncio.wait_for) statt in den TimeoutError der Datenbank-Schicht.

class _Haengt:
    """Pool, dessen Aufrufe nie antworten (wie asyncpg beim Schließen einer Anweisung ohne Zeitlimit)."""

    def __init__(self) -> None:
        self.aufrufe = 0

    async def _nie(self, *a, **k):
        self.aufrufe += 1
        await asyncio.Event().wait()

    fetch = fetchval = fetchrow = execute = _nie

    def acquire(self):
        pool = self

        class _Kontext:
            async def __aenter__(self):
                await pool._nie()

            async def __aexit__(self, *a):
                return False

        return _Kontext()


def _echte_db():
    from custom_components.lzs.db import Datenbank, Verbindungsdaten

    db = Datenbank(Verbindungsdaten(host="db", port=5432, database="ha", user="u", password="p", schema="lzs"), "test")
    db._pool = _Haengt()
    db.version = 16
    return db


async def test_jeder_db_aufruf_endet_nach_der_obergrenze() -> None:
    from custom_components.lzs.db import Lieferung

    db = _echte_db()
    t = dt_util.utcnow()
    lief = Lieferung(datensaetze=[(t, 1, 1.0, None, None)])
    aufrufe = [
        ("schema_pruefen", ()), ("register_laden", ()), ("art_fest_laden", ()), ("alias_laden", ()),
        ("letzte_werte_laden", ()), ("fehlende_datensaetze", (lief,)), ("entitaeten_registrieren", ([("sensor.a", None, "letzter")],)),
        ("attribute_registrieren", ([(b"h", "{}")],)), ("fehler_ausnahmen_lesen", ()), ("fehler_ausnahmen_setzen", (["a"],)),
        ("art_setzen", (["sensor.a"], "letzter")), ("lebenszeichen", (t, t)), ("liefern", (lief,)), ("zustand", ()),
        ("groessen", ()), ("import_grenzen", ()), ("roh_zeiten", ([1], t, t)), ("roh_entitaeten", ([1], t, t)),
        ("archiv_importieren", ([(1, t, 1.0, 1, 1.0, None)], "test")), ("import_bestand", ([1], t, t)), ("tls_abfragen", ()),
        ("notfall_setzen", (False,)),   # 0.1.54
    ]
    with patch("custom_components.lzs.db.DB_ZEITLIMIT_S", 0.05):
        for name, args in aufrufe:
            try:
                await asyncio.wait_for(getattr(db, name)(*args), timeout=5)
            except TimeoutError as err:
                assert "db-server antwortet nicht" in str(err), f"{name}: ohne Obergrenze ({err!r})"
            else:
                raise AssertionError(f"{name}: kein TimeoutError")
    assert db._pool.aufrufe >= len(aufrufe)


async def test_obergrenze_laesst_andere_fehler_durch() -> None:
    """Ein Fehler des db-servers oder ein Zeitlimit von asyncpg selbst bleibt, was er ist."""
    db = _echte_db()

    async def kaputt(*a, **k):
        raise ConnectionError("Verbindung weg")

    db._pool.fetchval = kaputt
    try:
        await db.schema_pruefen()
    except ConnectionError as err:
        assert str(err) == "Verbindung weg"
    else:
        raise AssertionError("kein Fehler")

    async def schnell(*a, **k):
        return 3

    db._pool.fetchval = schnell
    assert await db.art_setzen(["sensor.a"], "letzter") == 3


async def test_haengender_db_server_gibt_die_liefersperre_wieder_frei(hass: HomeAssistant) -> None:
    """Der Lieferlauf endet mit einem gewöhnlichen Fehlschlag: Sperre frei, Zeilen bleiben, nächster Versuch später."""
    from custom_components.lzs.db import Datenbank, Verbindungsdaten

    class DbHaengt(Datenbank):
        """Echte Datenbank-Schicht, nur der Pool antwortet beim Liefern nie."""

        def __init__(self) -> None:
            super().__init__(Verbindungsdaten(host="db", port=5432, database="ha", user="u", password="p", schema="lzs"), "t")
            self._pool = _Haengt()
            self.version = 4
            self.version_server = 4
            self.mit_ausnahmen = False
            self.verschluesselt = False

        async def verbinden(self): ...
        async def schliessen(self): ...
        async def schema_pruefen(self): return 4
        async def register_laden(self): return {"sensor.a": (1, "letzter", None)}
        async def art_fest_laden(self): return set()
        async def alias_laden(self): return {}
        async def letzte_werte_laden(self): return {}
        async def zustand(self): return {"jobs": 0, "jobs_fehler": 0, "jobs_fehler_liste": [], "lieferungen_24h": 0, "zeilen_24h": 0, "abweichungen_24h": 0}
        async def groessen(self): return []
        async def tls_abfragen(self): return {}
        async def lebenszeichen(self, von, bis): ...

    db = DbHaengt()
    entry = MockConfigEntry(domain=DOMAIN, data=DATEN, options={**DEFAULT_OPTIONS, "startsperre": 0},
                            unique_id="db:5432/homeassistant/lzs")
    entry.add_to_hass(hass)
    with patch("custom_components.lzs.Datenbank", return_value=db), patch("custom_components.lzs.db.DB_ZEITLIMIT_S", 0.1):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.a", "1")
        await hass.async_block_till_done()
        await asyncio.wait_for(s.leeren(), timeout=5)            # vorher: ohne Ende
        assert not s._lock.locked() and s._fehler_in_folge >= 1 and s.puffer_laenge == 1
        assert "antwortet nicht" in (s.stats["letzter_fehler"] or "")
        db._pool = None                                           # zum Entladen: kein Pool mehr, der hängt
        s._naechster_versuch = dt_util.utcnow() + timedelta(hours=1)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
