"""0.1.29: Profile – reine Logik (ohne HA)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.lzs.logik import (
    fenster_aktiv, profil_entscheiden, profil_hinweise, profil_id_aus_name, profil_kurztext,
    profil_pruefen, profile_laden, ziel_deckt, ziel_gueltig, ziel_pruefen,
)

TZ = ZoneInfo("Europe/Berlin")


def sonne(ereignis, tag: date):
    # vereinfacht: Aufgang 08:00, Untergang 16:30 Ortszeit
    return datetime.combine(tag, datetime.min.time(), tzinfo=TZ) + (
        timedelta(hours=8) if ereignis == "sunrise" else timedelta(hours=16, minutes=30))


def P(**k) -> dict:
    d = {"id": "p", "name": "P", "prio": 10, "art": "sperre", "was": "fehler",
         "wann": {"typ": "immer"}, "mindestdauer": 0, "ziele": []}
    d.update(k)
    return d


NACHT = {"typ": "fenster", "beginn": {"bezug": "untergang", "versatz": -30},
         "ende": {"bezug": "aufgang", "versatz": 60}}


def t(h, m=0, tag=7):
    return datetime(2026, 12, tag, h, m, tzinfo=TZ)


def test_ziele_und_abdeckung() -> None:
    assert ziel_gueltig("sensor.growatt_*") and ziel_gueltig("sensor.x")
    assert not ziel_gueltig("sensor.a?") and not ziel_gueltig("Sensor X") and not ziel_gueltig("")
    assert ziel_deckt("sensor.growatt_*", "sensor.growatt_pv1")
    assert ziel_deckt("sensor.growatt_*", "sensor.growatt_pv*")
    assert ziel_deckt("sensor.*", "sensor.*_pv")
    assert not ziel_deckt("sensor.growatt_pv*", "sensor.growatt_*")
    assert not ziel_deckt("sensor.*_pv", "sensor.growatt_*")
    assert not ziel_deckt("sensor.a", "sensor.a*")


def test_pruefen_prio_einmalig_und_mindestdauer() -> None:
    assert profil_pruefen(P(), []) == []
    assert any("schon vergeben" in f for f in profil_pruefen(P(), [P(id="q", name="Q")]))
    assert profil_pruefen(P(prio=0), []) and profil_pruefen(P(prio=100), [])
    assert any("nur bei Sperre + Fehler" in f for f in profil_pruefen(P(was="entitaet", mindestdauer=10), []))
    assert profil_pruefen(P(mindestdauer=10), []) == []
    assert profil_pruefen(P(wann={"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "25:00"},
                                  "ende": {"bezug": "uhr", "zeit": "06:00"}}), [])
    assert profil_pruefen(P(ziele=["sensor.a?"]), [])
    assert profil_id_aus_name("Growatt nachts", {"growatt_nachts"}) == "growatt_nachts_2"


def test_fenster_nachts_ueber_mitternacht_mit_sonne() -> None:
    # Untergang 16:30 −30 = 16:00, Aufgang 08:00 +60 = 09:00
    assert not fenster_aktiv(NACHT, t(15, 59), sonne)
    assert fenster_aktiv(NACHT, t(16, 0), sonne)
    assert fenster_aktiv(NACHT, t(23, 30), sonne)
    assert fenster_aktiv(NACHT, t(3), sonne)        # vom Vortag her
    assert fenster_aktiv(NACHT, t(8, 59), sonne)
    assert not fenster_aktiv(NACHT, t(9, 0), sonne)
    assert not fenster_aktiv(NACHT, t(12), sonne)
    tag = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "07:00"}, "ende": {"bezug": "uhr", "zeit": "19:00"}}
    assert fenster_aktiv(tag, t(12), sonne) and not fenster_aktiv(tag, t(19), sonne) and not fenster_aktiv(tag, t(6, 59), sonne)
    assert fenster_aktiv({"typ": "immer"}, t(1), sonne) and fenster_aktiv(None, t(1), sonne)
    # Kein Sonnenereignis (Polarnacht): kein Fenster
    assert not fenster_aktiv(NACHT, t(23), lambda e, d: None)


def test_fenster_zeitumstellung() -> None:
    nacht = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "22:00"}, "ende": {"bezug": "uhr", "zeit": "06:00"}}
    # Nacht der Umstellung auf Sommerzeit (29.03.2026): 05:30 Ortszeit noch im Fenster
    assert fenster_aktiv(nacht, datetime(2026, 3, 29, 5, 30, tzinfo=TZ), sonne)
    assert not fenster_aktiv(nacht, datetime(2026, 3, 29, 6, 30, tzinfo=TZ), sonne)


@pytest.mark.parametrize("tag", [date(2026, 3, 29), date(2026, 10, 25), date(2026, 12, 7)])
def test_fenster_wie_die_uhr_an_der_wand(tag) -> None:
    """0.1.64: Alle Fenster im Viertelstundenraster um 2 und 3 Uhr, Minute für Minute gegen die Uhr an der Wand verglichen.

    Am 29.3. gibt es 2 bis 3 Uhr nicht: Ein Fenster darin war danach einen ganzen Tag lang aktiv. Am 25.10. gibt es die
    Stunde zweimal: Ob ein Fenster darin beim zweiten Mal gilt, ist Ansichtssache und wird hier nicht geprüft.
    """
    raster = [f"{m // 60:02d}:{m % 60:02d}" for m in range(60, 300, 15)] + ["00:00", "12:00", "22:00", "23:45"]
    start = datetime.combine(tag, datetime.min.time(), tzinfo=TZ).astimezone(UTC)
    zeiten = [(start + timedelta(minutes=5 * i)).astimezone(TZ) for i in range(-24, 12 * 26)]
    zeiten = [z for z in zeiten if not (z.fold or z.date() == tag and z.hour == 2 and tag.month == 10)]
    for a in raster:
        for b in raster:
            w = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": a}, "ende": {"bezug": "uhr", "zeit": b}}
            for z in zeiten:
                uhr = f"{z:%H:%M}"
                soll = a <= uhr < b if a < b else uhr >= a or uhr < b
                assert fenster_aktiv(w, z, sonne) is soll, (a, b, z)


def test_versatz_ueber_die_zeitumstellung() -> None:
    """Aufgang − 5 h am 29.3.: fünf echte Stunden davor, nicht fünf auf der Uhr."""
    auf = datetime(2026, 3, 29, 5, 5, tzinfo=UTC)          # 07:05 Sommerzeit
    w = {"typ": "fenster", "beginn": {"bezug": "aufgang", "versatz": -300}, "ende": {"bezug": "aufgang", "versatz": 0}}
    s = lambda ereignis, tag: (auf + timedelta(days=(tag - date(2026, 3, 29)).days)).astimezone(TZ)  # noqa: E731
    assert not fenster_aktiv(w, datetime(2026, 3, 29, 1, 4, tzinfo=TZ), s)
    assert fenster_aktiv(w, datetime(2026, 3, 29, 1, 5, tzinfo=TZ), s) and fenster_aktiv(w, datetime(2026, 3, 29, 7, 4, tzinfo=TZ), s)
    assert not fenster_aktiv(w, datetime(2026, 3, 29, 7, 5, tzinfo=TZ), s)


def test_entscheiden_reihenfolge() -> None:
    prof = profile_laden([
        P(id="nacht", name="Growatt nachts", prio=20, wann=NACHT, ziele=["sensor.growatt_*"]),
        P(id="kurz", name="Kurz", prio=40, mindestdauer=10, ziele=["sensor.growatt_*", "sensor.therme_*"]),
        P(id="frei", name="Freigabe", prio=99, art="freigabe", ziele=["sensor.*"]),
        P(id="werte", name="Werte weg", prio=50, was="entitaet", ziele=["sensor.therme_x"]),
    ])
    assert [p.prio for p in prof] == [20, 40, 50, 99]
    nachts = lambda p: fenster_aktiv(p.wann, t(23), sonne)
    tags = lambda p: fenster_aktiv(p.wann, t(12), sonne)
    e = profil_entscheiden("sensor.growatt_pv", "fehler", [], [], prof, nachts)
    assert e.erlaubt is False and e.profil == "nacht"
    e = profil_entscheiden("sensor.growatt_pv", "fehler", [], [], prof, tags)
    assert e.erlaubt is True and e.mindestdauer == 10 and e.profil == "kurz"   # tagsüber fällt sie auf Prio 40
    assert profil_entscheiden("sensor.anderes", "fehler", [], [], prof, tags).profil == "frei"
    assert profil_entscheiden("light.x", "fehler", [], [], prof, tags).erlaubt is None
    # Bereiche getrennt: Fehler-Profil wirkt nicht auf Werte
    assert profil_entscheiden("sensor.growatt_pv", "entitaet", [], [], prof, nachts).erlaubt is None
    assert profil_entscheiden("sensor.therme_x", "entitaet", [], [], prof, tags).erlaubt is False
    # Feste Listen über allem; Nie vor Immer
    assert profil_entscheiden("sensor.growatt_pv", "fehler", ["sensor.growatt_pv"], [], prof, nachts).erlaubt is True
    assert profil_entscheiden("sensor.growatt_pv", "fehler", ["sensor.growatt_pv"], ["sensor.growatt_*"], prof, nachts).erlaubt is False
    assert profil_entscheiden("sensor.growatt_pv", "attribute", ["sensor.growatt_pv"], [], prof, nachts).erlaubt is None


def test_laden_ueberspringt_ungueltige_und_doppelte_prio() -> None:
    prof = profile_laden([P(id="a", prio=5), P(id="b", prio=5), P(id="c", prio="x"), {"kaputt": 1}])
    assert [p.id for p in prof] == ["a"]


def test_hinweise_und_ziel_pruefen() -> None:
    ent = ["sensor.growatt_pv1", "sensor.growatt_pv2", "sensor.therme_a", "sensor.zaehler_gas"]
    prof = profile_laden([
        P(id="a", name="A", prio=10, ziele=["sensor.growatt_pv1"]),
        P(id="b", name="B", prio=30, ziele=["sensor.growatt_*", "sensor.growatt_pv2", "sensor.weg_*"]),
    ])
    h = profil_hinweise(prof, ["sensor.zaehler_*"], ["sensor.zaehler_gas"], ent)
    assert h["profile"]["b"]["treffer"] == 2
    assert h["profile"]["b"]["ueberdeckt"] == {"a": ["sensor.growatt_pv1"]}
    assert h["profile"]["b"]["doppelt"] == ["sensor.growatt_pv2 (schon durch sensor.growatt_*)"]
    assert h["profile"]["b"]["leer"] == ["sensor.weg_*"]
    assert h["konflikte"] == [{"entity_id": "sensor.zaehler_gas", "immer": "sensor.zaehler_*", "nie": "sensor.zaehler_gas"}]
    r = ziel_pruefen("sensor.growatt_*", "a", prof, [], [], ent)
    assert r["treffer"] == 2 and r["andere_profile"][0]["profil"] == "b" and r["doppelt"] == []
    r = ziel_pruefen("sensor.growatt_pv1", "b", prof, [], [], ent)
    assert r["doppelt"] == ["sensor.growatt_*"]
    r = ziel_pruefen("sensor.zaehler_*", None, prof, [], ["sensor.zaehler_gas"], ent, liste="immer_senden")
    assert r["konflikt"] == ["sensor.zaehler_gas"]


def test_kurztext() -> None:
    assert profil_kurztext(P(wann=NACHT)) == "Sperre · Fehler · Sonnenuntergang −30 min bis Sonnenaufgang +60 min"
    assert profil_kurztext(P(mindestdauer=10)) == "Sperre · Fehler · immer · erst ab 10 s"
    assert profil_kurztext(P(art="freigabe", was="attribute")) == "Freigabe · Attribute · immer"


# ------------------------------------------------------------- 0.1.58

def test_fenster_in_der_doppelten_stunde_nur_einmal() -> None:
    """25.10.2026, 03:00 Sommerzeit -> 02:00 Winterzeit: 22:00 bis 02:30 endet beim ersten 02:30."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    berlin = ZoneInfo("Europe/Berlin")
    wann = {"typ": "fenster", "beginn": {"bezug": "uhr", "zeit": "22:00"}, "ende": {"bezug": "uhr", "zeit": "02:30"}}
    start = datetime(2026, 10, 24, 18, 0, tzinfo=timezone.utc)
    aktiv = [start + timedelta(minutes=5 * i) for i in range(160)
             if fenster_aktiv(wann, (start + timedelta(minutes=5 * i)).astimezone(berlin), lambda *_a: None)]
    assert aktiv[0] == datetime(2026, 10, 24, 20, 0, tzinfo=timezone.utc)
    assert aktiv[-1] == datetime(2026, 10, 25, 0, 25, tzinfo=timezone.utc)
    assert len(aktiv) == 54     # am Stück, keine zweite Runde


@pytest.mark.parametrize("text", ["sensor.a\n", "sensor.*\n"])
def test_zeilenumbruch_am_ende_ist_ungueltig(text: str) -> None:
    from custom_components.lzs.logik import ausnahme_gueltig, schema_gueltig, ziel_gueltig

    assert not ziel_gueltig(text) and not ausnahme_gueltig(text)
    assert not schema_gueltig("lzs\n") and schema_gueltig("lzs")
