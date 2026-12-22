"""Ende-zu-Ende gegen die echte Datenbank (0.1.57): Bleibt die Lieferung in Gang, wenn etwas nicht speicherbar ist?

Prüfdurchgang vom 21.12.2026, Befunde B1 und B3. Echte HA-Testinstanz, echte Integration, PostgreSQL mit
TimescaleDB und dem vollen Schema – weil erst der db-server (und asyncpg beim Verpacken) entscheidet, was sich
speichern lässt. Die Attrappe der normalen Testreihe nimmt alles an.

  * 36 ungewöhnliche LIVE-Zustände (Einheit als Zahl, Null-Zeichen, halbe Unicode-Zeichen, Listen als
    Attribute, nan/inf, riesige Werte …): Die Werte des gesunden Sensors kommen immer an.
    0.1.56: 6 Fälle hielten die ganze Lieferung an, 3 brachen das Ereignis ab.
  * 27 von Hand veränderte Paketdateien (gültiges JSON, richtiger Name, falscher Typ in einer Zeile):
    Die Pakete davor und dahinter und neue Werte kommen an; das veränderte Paket bleibt liegen oder
    seine Zeile geht in die Quarantäne. 0.1.56: 11 Fälle hielten die Lieferung an.
  * Eine Entität, die der db-server ablehnt (hier über eine CHECK-Regel): nur ihre Zeilen warten; nach
    dem Beheben werden sie geliefert, auch über ein Neuladen der Integration hinweg.

    LZS_PG_HOST=127.0.0.1 LZS_PG_PORT=55433 python3 -m pytest tests_extern/e2e/test_e2e_ungewoehnlich.py -q -p no:logging
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import uuid

import asyncpg
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lzs.const import DEFAULT_OPTIONS, DOMAIN

import e2e_hilfe as h

pytestmark = [pytest.mark.usefixtures("socket_enabled")]
DBN, SCH = os.environ.get("E2E_DB_U", "lzs_test_e2e_u"), os.environ.get("E2E_SCHEMA_U", "lzs_e2eu")


class Ding:
    def __str__(self) -> str:
        return "ding\x00mit null"


# Zustand, Attribute, erwartete Einheit im Register ("-" = nicht geprüft)
LIVE = {
    "zustand_halbes_zeichen": ("abc\ud800def", {}, "-"),
    "zustand_nullzeichen": ("abc\x00def", {}, "-"),
    "einheit_nullzeichen": ("5", {"unit_of_measurement": "W\x00"}, "W"),
    "einheit_halbes_zeichen": ("5", {"unit_of_measurement": "W\ud800"}, "W?"),
    "einheit_zahl": ("5", {"unit_of_measurement": 5}, "5"),
    "einheit_kommazahl": ("5", {"unit_of_measurement": 1.5}, "1.5"),
    "einheit_liste": ("5", {"unit_of_measurement": ["W"]}, None),
    "einheit_woerterbuch": ("5", {"unit_of_measurement": {"a": 1}}, None),
    "einheit_wahr": ("5", {"unit_of_measurement": True}, "True"),
    "einheit_riesig": ("5", {"unit_of_measurement": "W" * 300000}, "W" * 300000),
    "einheit_leer": ("5", {"unit_of_measurement": ""}, ""),
    "attr_halbes_zeichen": ("5", {"x": "a\ud800b"}, "-"),
    "attr_schluessel_halbes_zeichen": ("5", {"k\ud800": 1}, "-"),
    "attr_nullzeichen": ("5", {"x": "a\x00b", "y\x00": 2}, "-"),
    "attr_schluessel_zahl": ("5", {1: "a", "b": 2}, "-"),
    "attr_schluessel_gemischt": ("5", {1: "a", "1": "b", (1, 2): "c"}, "-"),
    "attr_bytes": ("5", {"x": b"\xff\x00\xfe"}, "-"),
    "attr_datum": ("5", {"x": datetime(2026, 1, 1, tzinfo=timezone.utc), "d": Decimal("1.5")}, "-"),
    "attr_menge": ("5", {"x": {3, "a", 2.5}, "f": frozenset({1})}, "-"),
    "attr_objekt": ("5", {"x": Ding(), "n": float("nan"), "i": float("inf")}, "-"),
    "attr_tief": ("5", {"x": [[[[[[[[[[{"a": [1, {"b": (1, 2)}]}]]]]]]]]]]}, "-"),
    "attr_riesig": ("5", {"x": "y" * 2_000_000}, "-"),
    "attr_grosse_zahl": ("5", {"x": 10 ** 400, "y": -(10 ** 30)}, "-"),
    "klassen_zahl": ("5", {"state_class": 5, "device_class": 7}, "-"),
    "klassen_liste": ("5", {"state_class": ["measurement"], "device_class": ["energy"]}, "-"),
    "zahl_1e400": ("1e400", {}, "-"),
    "zahl_nan": ("nan", {}, "-"),
    "zahl_minus_unendlich": ("-inf", {}, "-"),
    "zahl_arabisch": ("١٢٣", {}, "-"),
    "zahl_unterstrich": ("1_0", {}, "-"),
    "zahl_leerzeichen": (" 5 ", {}, "-"),
    "zahl_hex": ("0x10", {}, "-"),
    "zahl_sehr_gross": ("1e308", {"unit_of_measurement": "W"}, "-"),      # Kontrollsumme läuft über: Quarantäne
    "zahl_sehr_klein": ("5e-324", {"unit_of_measurement": "W"}, "W"),
    "zahl_minus_null": ("-0.0", {"unit_of_measurement": "W"}, "W"),
    "leer": ("", {}, "-"),
}
# Fälle, in denen der Wert des ungewöhnlichen Sensors selbst nicht in messung steht
LIVE_OHNE_ZEILE = {"zahl_sehr_gross", "leer"}

GUT = ["sensor.gut", 5.0, None, None, None, "mittel", "W", False]
PAKET = {
    "name_zahl": [123, 5.0, None, None, None, "mittel", "W", False],
    "name_null": [None, 5.0, None, None, None, "mittel", "W", False],
    "name_leer": ["", 5.0, None, None, None, "mittel", "W", False],
    "name_ohne_punkt": ["keinpunkt", 5.0, None, None, None, "mittel", "W", False],
    "name_liste": [["sensor.x"], 5.0, None, None, None, "mittel", "W", False],
    "name_nullzeichen": ["sensor.gi\u0000ft", 5.0, None, None, None, "mittel", "W", False],
    "wert_text": ["sensor.gift", "abc", None, None, None, "mittel", "W", False],
    "wert_liste": ["sensor.gift", [1, 2], None, None, None, "mittel", "W", False],
    "wert_wahr": ["sensor.gift", True, None, None, None, "mittel", "W", False],
    "wert_nan": ["sensor.gift", float("nan"), None, None, None, "mittel", "W", False],
    "wert_unendlich": ["sensor.gift", float("inf"), None, None, None, "mittel", "W", False],
    "wert_riesig": ["sensor.gift", 1e308, None, None, None, "mittel", "W", False],
    "text_zahl": ["sensor.gift", None, 17, None, None, "letzter", None, False],
    "text_woerterbuch": ["sensor.gift", None, {"a": 1}, None, None, "letzter", None, False],
    "text_nullzeichen": ["sensor.gift", None, "a\u0000b", None, None, "letzter", None, False],
    "text_riesig": ["sensor.gift", None, "x" * 300000, None, None, "letzter", None, False],
    "art_unbekannt": ["sensor.gift", 5.0, None, None, None, "quatsch", "W", False],
    "art_null": ["sensor.gift", 5.0, None, None, None, None, "W", False],
    "einheit_liste": ["sensor.gift", 5.0, None, None, None, "mittel", ["W"], False],
    "einheit_woerterbuch": ["sensor.gift", 5.0, None, None, None, "mittel", {"e": "W"}, False],
    # was 0.1.56 selbst in ein Paket schreiben konnte (daran stand die Lieferung dort): wird bereinigt und geliefert
    "einheit_zahl": ["sensor.gift", 5.0, None, None, None, "mittel", 7, False],
    "einheit_wahr": ["sensor.gift", 5.0, None, None, None, "mittel", True, False],
    "einheit_halbes_zeichen": ["sensor.gift", 5.0, None, None, None, "mittel", "W\ud800", False],
    "text_halbes_zeichen": ["sensor.gift", None, "a\ud800b", None, None, "letzter", None, False],
    "zaehler_text": ["sensor.gift", 5.0, None, None, None, "mittel", "W", "ja"],
    "attribute_zahl": ["sensor.gift", 5.0, None, "ab12", 5, "mittel", "W", False],
    "attribute_kein_json": ["sensor.gift", 5.0, None, "ab12", "{kein json", "mittel", "W", False],
    "attribute_ohne_text": ["sensor.gift", 5.0, None, "ab12", None, "mittel", "W", False],
    "zeile_zu_lang": ["sensor.gift", 5.0, None, None, None, "mittel", "W", False, "extra", 1],
    "zeit_jahr_1": None,
    "zeit_jahr_9999": None,
}
# lesbar und behandelbar: geliefert oder – wo der db-server ablehnt – in der Quarantäne. Alle anderen bleiben liegen.
PAKET_LESBAR = {"name_ohne_punkt", "wert_riesig", "text_nullzeichen", "text_riesig", "zeile_zu_lang", "zeit_jahr_1",
                "einheit_zahl", "einheit_wahr", "einheit_halbes_zeichen", "text_halbes_zeichen"}
# Einheit im Register bzw. Textwert in der DB nach dem Bereinigen
PAKET_EINHEIT = {"einheit_zahl": "7", "einheit_wahr": "True", "einheit_halbes_zeichen": "W?"}
PAKET_TEXT = {"text_halbes_zeichen": "a?b", "text_nullzeichen": "ab"}


@pytest.fixture(scope="module")
def schema():
    h.schema_neu(DBN, SCH)
    yield
    h.psql("postgres", f"DROP DATABASE IF EXISTS {DBN} WITH (FORCE);")
    for rolle in (f"{SCH}_writer", f"{SCH}_reader"):
        h.psql("postgres", f"DROP ROLE IF EXISTS {rolle};")


async def _db(sql: str) -> list:
    con = await asyncpg.connect(host=h.HOST, port=h.PORT, user="postgres", database=DBN)
    try:
        return await con.fetch(sql)
    finally:
        await con.close()


async def _zeilen() -> list:
    return await _db(f"""SELECT e.entity_id, e.einheit, m.wert_num, m.wert_text
                         FROM {SCH}.messung m JOIN {SCH}.entitaet e ON e.id = m.entitaet_id ORDER BY m.zeit""")


def _eintrag(hass: HomeAssistant, **optionen) -> MockConfigEntry:
    h.psql(DBN, f"TRUNCATE {SCH}.messung, {SCH}.lieferung, {SCH}.letzter_wert;")
    entry = MockConfigEntry(domain=DOMAIN, data=h.daten(DBN, SCH), options={**DEFAULT_OPTIONS, "startsperre": 0, **optionen},
                            unique_id=f"{h.HOST}:{h.PORT}/{DBN}/{SCH}")
    entry.add_to_hass(hass)
    return entry


async def _takte(hass: HomeAssistant, s, n: int = 8) -> None:
    for _ in range(n):
        s._naechster_versuch = None
        await s.leeren()
        await hass.async_block_till_done()


@pytest.mark.parametrize("fall", sorted(LIVE))
async def test_ungewoehnlicher_live_zustand(hass: HomeAssistant, schema, fall: str) -> None:
    h.stoerungen_dulden(hass)
    wild = f"sensor.wild_{fall}"
    entry = _eintrag(hass, attribute_speichern=True, attribute_entitaeten=[wild])
    zustand, attribute, einheit = LIVE[fall]
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.gut", "1")
        await hass.async_block_till_done()
        hass.states.async_set(wild, zustand, attribute)
        await hass.async_block_till_done()
        hass.states.async_set("sensor.gut", "2")
        await hass.async_block_till_done()
        await _takte(hass, s)
        zeilen = await _zeilen()
        assert [r["wert_num"] for r in zeilen if r["entity_id"] == "sensor.gut"] == [1.0, 2.0], "gesunder Sensor"
        da = [r for r in zeilen if r["entity_id"] == wild]
        assert len(da) == (0 if fall in LIVE_OHNE_ZEILE else 1), da
        if einheit != "-":
            assert da[0]["einheit"] == einheit
        assert s.stats["nicht_registrierbar"] == [] and s._zurueck == []
        assert len(s.puffer) == 0
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id), "Entladen (mit Sichern des Puffers) muss gelingen"
        await hass.async_block_till_done()


def _paketdatei(ordner: str, basis: datetime, zeilen: list, versatz: int) -> str:
    pid = uuid.uuid4()
    erstellt = basis + timedelta(seconds=versatz)
    name = f"{erstellt:%Y%m%dT%H%M%S%f}_{pid}.json"
    os.makedirs(ordner, exist_ok=True)
    with open(os.path.join(ordner, name), "w", encoding="utf-8") as f:
        json.dump({"id": str(pid), "erstellt": erstellt.isoformat(), "zeilen": zeilen}, f)
    return name


@pytest.mark.parametrize("fall", sorted(PAKET))
async def test_veraenderte_paketdatei(hass: HomeAssistant, schema, fall: str) -> None:
    h.stoerungen_dulden(hass)
    entry = _eintrag(hass)
    ordner = hass.config.path(".storage", f"{DOMAIN}_{entry.entry_id}_warteschlange")
    basis = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=2)

    def z(sek: int, rest: list) -> list:
        return [(basis + timedelta(seconds=sek)).isoformat(), *rest]

    _paketdatei(ordner, basis, [z(1, GUT), z(2, GUT)], 30)
    if fall == "zeit_jahr_1":
        giftzeile = ["0001-01-01T00:00:00+00:00", "sensor.gift", 5.0, None, None, None, "mittel", "W", False]
    elif fall == "zeit_jahr_9999":
        giftzeile = ["9999-12-31T23:59:59+00:00", "sensor.gift", 5.0, None, None, None, "mittel", "W", False]
    else:
        giftzeile = z(12, PAKET[fall])
    gift_name = "sensor.gift"
    if fall in PAKET_EINHEIT or fall in PAKET_TEXT:
        # eigener Name je Fall: Das Schema gilt für das ganze Modul, und eine Entität behält ihre erste Einheit
        gift_name = f"sensor.gift_{fall}"
        giftzeile = [giftzeile[0], gift_name, *giftzeile[2:]]
    gift = _paketdatei(ordner, basis, [z(11, GUT), giftzeile, z(13, GUT)], 31)
    _paketdatei(ordner, basis, [z(21, GUT), z(22, GUT)], 32)
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.neu", "42")
        await hass.async_block_till_done()
        await _takte(hass, s, 10)
        zeilen = await _zeilen()
        rest = [f for f in os.listdir(ordner) if f.endswith(".json")]
        lesbar = fall in PAKET_LESBAR
        assert sum(r["entity_id"] == "sensor.gut" for r in zeilen) == (6 if lesbar else 4), "saubere Zeilen kommen an"
        assert sum(r["entity_id"] == "sensor.neu" for r in zeilen) == 1, "neue Werte laufen weiter"
        if lesbar:
            assert rest == [] and s.warteschlange.unlesbar == []
            gift_da = [r for r in zeilen if r["entity_id"] == gift_name]
            if fall in PAKET_EINHEIT:
                assert [r["einheit"] for r in gift_da] == [PAKET_EINHEIT[fall]] and gift_da[0]["wert_num"] == 5.0
            if fall in PAKET_TEXT:
                assert [r["wert_text"] for r in gift_da] == [PAKET_TEXT[fall]]
        else:
            assert rest == [gift] and s.warteschlange.unlesbar == [gift], "das veränderte Paket bleibt liegen"
            assert not any(r["entity_id"] == "sensor.gift" for r in zeilen)
        assert all(r["wert_num"] is None or abs(r["wert_num"]) < 1e300 for r in zeilen), "kein unbrauchbarer Wert in der DB"
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_entitaet_die_der_db_server_ablehnt(hass: HomeAssistant, schema) -> None:
    """Der db-server nimmt genau eine Entität nicht an: Ihre Werte warten, alles andere läuft. Nach dem
    Beheben werden sie geliefert – auch wenn die Integration dazwischen neu geladen wurde."""
    h.stoerungen_dulden(hass)
    entry = _eintrag(hass)
    h.psql(DBN, f"ALTER TABLE {SCH}.entitaet DROP CONSTRAINT IF EXISTS probe_kaputt;")
    h.psql(DBN, f"DELETE FROM {SCH}.entitaet WHERE entity_id = 'sensor.kaputt';")
    h.psql(DBN, f"ALTER TABLE {SCH}.entitaet ADD CONSTRAINT probe_kaputt CHECK (entity_id <> 'sensor.kaputt');")
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.gut", "1")
        hass.states.async_set("sensor.kaputt", "10")
        hass.states.async_set("sensor.gut", "2")
        await hass.async_block_till_done()
        await _takte(hass, s, 4)
        zeilen = await _zeilen()
        assert [r["wert_num"] for r in zeilen if r["entity_id"] == "sensor.gut"] == [1.0, 2.0]
        assert s.stats["nicht_registrierbar"] == ["sensor.kaputt"] and s.stats["zurueckgestellt"] == 1
        assert any("sensor.kaputt lässt sich am db-server nicht registrieren" in m for m in s.fehler_log)
        hass.states.async_set("sensor.kaputt", "11")
        await hass.async_block_till_done()
        await _takte(hass, s, 2)
        assert s.stats["zurueckgestellt"] == 2

        # Neuladen: die zurückgestellten Zeilen stehen in der Sicherung und kommen wieder
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        s = entry.runtime_data.schreiber
        hass.states.async_set("sensor.gut", "3")
        await hass.async_block_till_done()
        await _takte(hass, s, 4)
        zeilen = await _zeilen()
        assert [r["wert_num"] for r in zeilen if r["entity_id"] == "sensor.gut"] == [1.0, 2.0, 3.0]
        assert not any(r["entity_id"] == "sensor.kaputt" for r in zeilen) and s.stats["zurueckgestellt"] == 2

        # Ursache behoben, Wartezeit um
        h.psql(DBN, f"ALTER TABLE {SCH}.entitaet DROP CONSTRAINT probe_kaputt;")
        s._zurueck_versuch = dt_util.utcnow() - timedelta(seconds=1)
        hass.states.async_set("sensor.gut", "4")
        await hass.async_block_till_done()
        await _takte(hass, s, 4)
        zeilen = await _zeilen()
        assert sorted(r["wert_num"] for r in zeilen if r["entity_id"] == "sensor.kaputt") == [10.0, 11.0]
        assert len(zeilen) == 6, "jede Zeile genau einmal"
        assert s.stats["nicht_registrierbar"] == [] and s.stats["zurueckgestellt"] == 0
    finally:
        h.psql(DBN, f"ALTER TABLE {SCH}.entitaet DROP CONSTRAINT IF EXISTS probe_kaputt;")
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
