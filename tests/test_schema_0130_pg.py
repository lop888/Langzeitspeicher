"""0.1.30 Punkt 5: Schema-Prüfung gegen echtes PostgreSQL.

Nicht nur die Versionsnummer, auch die Objekte, ohne die nicht geschrieben werden darf.
Geprüft wird als Writer (Katalogabfrage, keine Rechte auf die Objekte nötig).

    LZS_PG_HOST=127.0.0.1 python3 -m pytest tests/test_schema_0130_pg.py
"""

from __future__ import annotations

import pytest

from custom_components.lzs.const import SCHEMA_VERSION_MAX, SCHEMA_VERSION_MIN
from custom_components.lzs.db import Datenbank, SchemaFehler, Verbindungsdaten
from test_db_pg import HOST, PORT, SCHEMA, _psql, _schema_anlegen
from test_db_pg import pytestmark  # noqa: F401


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    yield


async def _pruefen(user: str | None = None) -> Datenbank:
    """Als Writer verbinden und prüfen; Rückgabe die (geschlossene) Datenbank."""
    d = Datenbank(Verbindungsdaten(HOST, PORT, "postgres", user or f"{SCHEMA}_writer", "", SCHEMA), "test")
    await d.verbinden()
    try:
        await d.schema_pruefen()
    finally:
        await d.schliessen()
    return d


async def _fehler() -> SchemaFehler:
    with pytest.raises(SchemaFehler) as info:
        await _pruefen()
    return info.value


async def test_vollstaendig_ok_und_ohne_843() -> None:
    _schema_anlegen()
    d = await _pruefen()
    assert d.version == 5 and d.mit_ausnahmen is False


async def test_fehlende_funktion_unvollstaendig() -> None:
    _schema_anlegen()
    _psql(f"DROP FUNCTION {SCHEMA}.setze_art(text[], text);")
    err = await _fehler()
    assert err.art == "unvollstaendig" and err.fehlt == ["setze_art(text[],text)"]
    assert "setze_art" in str(err)


async def test_fehlende_tabelle_unvollstaendig() -> None:
    _schema_anlegen()
    _psql(f"DROP TABLE {SCHEMA}.lieferung CASCADE;")
    err = await _fehler()
    assert err.art == "unvollstaendig" and err.fehlt == ["lieferung"]


async def test_spalte_nur_ab_ihrer_version() -> None:
    """ausfall_seit (005) wird erst ab Version 5 verlangt."""
    _schema_anlegen()
    _psql(f"ALTER TABLE {SCHEMA}.letzter_wert DROP COLUMN ausfall_seit CASCADE;")
    err = await _fehler()
    assert err.fehlt == ["letzter_wert.ausfall_seit"]
    _schema_anlegen(version_005=False)   # Version 4: ohne Spalte in Ordnung
    assert (await _pruefen()).version == 4


async def test_version_13_ohne_013_objekte() -> None:
    """Versionsnummer 13 eingetragen, aber 013 fehlt: Fehler-Entitäten würden verdichtet."""
    _schema_anlegen()
    _psql(f"INSERT INTO {SCHEMA}.schema_version SELECT g, 'x' FROM generate_series(6, 13) g;")
    err = await _fehler()
    assert err.art == "unvollstaendig"
    assert err.fehlt == ["roh_behalten", "ausfaelle(timestamptz,timestamptz)"]


async def test_843_erkannt() -> None:
    _schema_anlegen()
    _psql(f"""CREATE FUNCTION {SCHEMA}.fehler_ausnahmen_lesen() RETURNS text[] LANGUAGE sql AS $$ SELECT '{{}}'::text[] $$;
              CREATE FUNCTION {SCHEMA}.setze_fehler_ausnahmen(text[]) RETURNS int LANGUAGE sql AS $$ SELECT 0 $$;""")
    assert (await _pruefen()).mit_ausnahmen is True
    _psql(f"DROP FUNCTION {SCHEMA}.setze_fehler_ausnahmen(text[]);")
    assert (await _pruefen()).mit_ausnahmen is False   # nur halb da = nicht nutzbar


async def test_zu_alt_und_zu_neu_unterschieden() -> None:
    _schema_anlegen(version_005=False)
    _psql(f"DELETE FROM {SCHEMA}.schema_version WHERE version >= {SCHEMA_VERSION_MIN};")
    err = await _fehler()
    assert err.art == "zu_alt" and "zu alt" in str(err)
    _psql(f"INSERT INTO {SCHEMA}.schema_version VALUES ({SCHEMA_VERSION_MAX + 1}, 'zukunft');")
    err = await _fehler()
    assert err.art == "zu_neu" and str(SCHEMA_VERSION_MAX + 1) in str(err)


async def test_objekte_nur_im_eigenen_schema() -> None:
    """Eine gleichnamige Funktion in public darf eine fehlende im Schema nicht verdecken."""
    _schema_anlegen()
    _psql(f"DROP FUNCTION {SCHEMA}.setze_art(text[], text);"
          "CREATE OR REPLACE FUNCTION public.setze_art(text[], text) RETURNS int LANGUAGE sql AS $$ SELECT 0 $$;")
    try:
        assert (await _fehler()).fehlt == ["setze_art(text[],text)"]
    finally:
        _psql("DROP FUNCTION IF EXISTS public.setze_art(text[], text);")


async def test_0132_schema_14_wird_angenommen() -> None:
    """0.1.32: Integration kennt Schema 14 (werte() aus 014) – sonst schriebe sie nach dem
    Einspielen von 014 nicht mehr."""
    _schema_anlegen()
    _psql(f"INSERT INTO {SCHEMA}.schema_version SELECT g, 'x' FROM generate_series(6, 14) g;"
          f"CREATE TABLE {SCHEMA}.roh_behalten (LIKE {SCHEMA}.messung);"
          f"CREATE FUNCTION {SCHEMA}.ausfaelle(timestamptz, timestamptz) RETURNS int LANGUAGE sql AS $$ SELECT 0 $$;")
    assert (await _pruefen()).version == 14
