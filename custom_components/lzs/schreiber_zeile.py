"""Schreiber, Zeile: eine gepufferte Messung und ihre Form in den Sicherungsdateien."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import sys
import uuid

from .const import ART_LETZTER, ART_MITTEL
from .logik import ist_fehler_entitaet, merkmal_text, text_bereinigen

# 0.1.39: feste ID für beim Beenden gerettete lose Zeilen. Aus dem Inhalt abgeleitet, damit
# derselbe Rest nach einem Absturz dieselbe Lieferungs-ID bekommt – die DB erkennt ihn dann.
_REST_NS = uuid.UUID("6f1c2a4e-0d3b-4c1e-9a7b-5e2f8c0d1a39")


def _rest_id_039(zeilen: list) -> uuid.UUID:
    return uuid.uuid5(_REST_NS, json.dumps([z.als_json() for z in zeilen], default=str, sort_keys=True))


def _rest_id(zeilen: list, quelle: str) -> uuid.UUID:
    """0.1.41: die Quelle (Eintrag) gehört zur ID – zwei unabhängige Schreiber mit zufällig gleichem
    Rest sind zwei Lieferungen, nicht eine."""
    return uuid.uuid5(_REST_NS, quelle + "|" + json.dumps([z.als_json() for z in zeilen], default=str, sort_keys=True))


@dataclass(slots=True)
class Zeile:
    """Eine gepufferte Messung, noch mit entity_id statt Nummer."""

    zeit: datetime
    entity_id: str
    wert_num: float | None
    wert_text: str | None
    attr_hash: bytes | None
    attr_json: str | None
    art: str
    einheit: str | None
    zaehler: bool = False
    # 0.1.64: Zeit der Zeile, an der der Attributsatz dieser Zeile steht (sie selbst, wenn sie ihn trägt). Nur im Speicher;
    # None nach dem Laden aus einer Datei oder ohne Attribute
    attr_ab: datetime | None = field(default=None, compare=False, repr=False)

    @property
    def ist_null(self) -> bool:
        return self.wert_num is None and self.wert_text is None

    @property
    def wichtig(self) -> bool:
        """Bei vollem Puffer zuletzt verwerfen: Zähler, Ausfall-Markierungen, Fehler-Entitäten."""
        return self.zaehler or self.ist_null

    def als_json(self) -> list:
        return [self.zeit.isoformat(), self.entity_id, self.wert_num, self.wert_text,
                self.attr_hash.hex() if self.attr_hash else None, self.attr_json,
                self.art, self.einheit, self.zaehler]

    @classmethod
    def aus_json(cls, d: list) -> Zeile:
        # 0.1.57: Textwert und Einheit so bereinigen wie beim Erfassen. Eine Sicherung oder ein Paket aus
        # einer älteren Version kann eine Zahl als Einheit oder ein halbes Unicode-Zeichen enthalten (damit
        # stand die Lieferung dort still) – diese Zeilen sollen nach dem Update ankommen, nicht liegen bleiben.
        # 0.1.65: Name, Art und Einheit nur einmal im Speicher, wie beim Erfassen. Nach einem langen Ausfall sind es Hunderttausende
        # Zeilen von ein paar Tausend Entitäten, und jede brachte ihre eigene Kopie mit
        eid, art, einheit = d[1], d[6], d[7] if isinstance(d[7], (list, dict)) else merkmal_text(d[7])
        return cls(datetime.fromisoformat(d[0]), sys.intern(eid) if type(eid) is str else eid, d[2],
                   text_bereinigen(d[3]) if isinstance(d[3], str) else d[3],
                   bytes.fromhex(d[4]) if d[4] else None, d[5], sys.intern(art) if type(art) is str else art,
                   sys.intern(einheit) if type(einheit) is str else einheit, d[8])

    @classmethod
    def aus_json_geprueft(cls, d: list) -> Zeile:
        """Wie aus_json, aber jeder Wert muss die Form haben, in der diese Integration ihn schreibt (0.1.57).

        Für Paketdateien der Warteschlange: Eine von Hand veränderte Datei mit gültigem JSON, aber
        z. B. einer Liste als Messwert oder einer Zahl als Name wurde vorher geladen und hielt dann
        die Lieferung an (jeder Versuch scheiterte an derselben Zeile). Jetzt gilt so eine Datei als
        unlesbar: Sie bleibt liegen und wird gemeldet.
        """
        if not isinstance(d, list) or len(d) < 9:
            raise ValueError("Zeile hat nicht die erwarteten 9 Felder")
        zeit, eid, num, text, ahash, ajson, art, einheit, zaehler = d[:9]
        if not isinstance(zeit, str):
            raise ValueError("Zeit ist kein Text")
        if not isinstance(eid, str) or not eid or "\x00" in eid:
            raise ValueError("Name der Entität fehlt oder ist kein Text")
        if num is not None and (isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(num)):
            raise ValueError(f"Messwert von {eid} ist keine endliche Zahl")
        if text is not None and not isinstance(text, str):
            raise ValueError(f"Textwert von {eid} ist kein Text")
        if (ahash is None) != (ajson is None) or (ahash is not None and not (isinstance(ahash, str) and isinstance(ajson, str))):
            raise ValueError(f"Attributsatz von {eid} unvollständig oder kein Text")
        if ajson is not None and not isinstance(json.loads(ajson), dict):
            raise ValueError(f"Attributsatz von {eid} ist kein JSON-Objekt")
        if art not in (ART_MITTEL, ART_LETZTER):
            raise ValueError(f"Art von {eid} unbekannt")
        if einheit is not None and not isinstance(einheit, (str, bool, int, float)):
            # Zahl oder wahr/falsch als Einheit konnte eine ältere Version selbst schreiben: wird zu Text
            raise ValueError(f"Einheit von {eid} ist weder Text noch Zahl")
        if not isinstance(zaehler, bool):
            raise ValueError(f"Zähler-Angabe von {eid} ist weder true noch false")
        z = cls.aus_json(d)           # bereinigt Textwert und Einheit
        if z.zeit.utcoffset() is None:
            raise ValueError(f"Zeit von {eid} ohne Zeitzone")
        for s in (z.entity_id, z.attr_json):
            if s is not None:
                s.encode("utf-8")     # halbe Unicode-Zeichen: UnicodeEncodeError ist ein ValueError
        return z


class _IndexSicht:
    """Register-Namen ohne Fehler-Entitäten, ohne Kopie (Prüfen in O(1) bei jedem Event)."""

    __slots__ = ("_reg",)

    def __init__(self, reg: dict) -> None:
        self._reg = reg

    def __contains__(self, eid: object) -> bool:
        return eid in self._reg and not ist_fehler_entitaet(str(eid))

    def __iter__(self):
        return (e for e in self._reg if not ist_fehler_entitaet(e))
