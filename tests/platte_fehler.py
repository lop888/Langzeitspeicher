"""0.1.66: Jeden einzelnen Schritt beim Schreiben eines Pakets scheitern lassen (warteschlange.py sieht ein eigenes os-Modul).

Genutzt von test_paket_identitaet_0166.py und tests_extern/e2e/test_e2e_paket_identitaet.py. Kennt nur Namen, die es auch in älteren
Fassungen gibt: So läuft beides als Gegenprobe auch gegen 0.1.65.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from unittest.mock import patch

from custom_components.lzs import warteschlange as ws

# Vor dem Umbenennen: Die Datei gibt es danach sicher nicht. Beim Umbenennen: offen. Danach: Es gibt sie.
VORHER = ["oeffnen", "schreiben", "datei_fsync", "groesse"]
DABEI = ["umbenennen", "umbenannt_mit_fehler"]
DANACH = ["ordner_oeffnen", "ordner_fsync", "ordner_zu"]
# Fragte lzs nach dem Umbenennen noch die Größe ab (bis 0.1.65), scheiterte daran das ganze Paket
GROESSE_DANACH = "groesse_nach_dem_umbenennen"
KEIN_FD = 1_000_000


def eio() -> OSError:
    return OSError(errno.EIO, "Input/output error")


@contextmanager
def platte(schritt: str | None, mal: int | None = None, fehler=eio, davor=None):
    """Diesen Schritt beim Schreiben von Paketen scheitern lassen. mal: so oft (None: immer). Liefert, wie oft es bisher geschah.

    davor: wird an der Stelle aufgerufen, statt einen Fehler auszulösen (z. B. echter Stromausfall); der Schritt geschieht danach."""
    zahl = [0]
    ordner_fds: set[int] = set()

    def jetzt(name: str) -> None:
        if name != schritt or (mal is not None and zahl[0] >= mal):
            return
        zahl[0] += 1
        if davor is not None:
            davor()
            return
        raise fehler()

    class Datei:
        def __init__(self, f) -> None:
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *a) -> None:
            self._f.close()

        def __getattr__(self, name):
            return getattr(self._f, name)

        def write(self, text):
            try:
                jetzt("schreiben")
            except BaseException:
                self._f.write(text[:len(text) // 2])
                raise
            return self._f.write(text)

    def oeffnen(pfad, modus="r", **k):
        if "w" not in modus:
            return open(pfad, modus, **k)
        jetzt("oeffnen")
        return Datei(open(pfad, modus, **k))

    class Pfad:
        def __getattr__(self, name):
            return getattr(os.path, name)

        def getsize(self, p):
            if str(p).endswith(".json"):
                jetzt(GROESSE_DANACH)
            return os.path.getsize(p)

    class Os:
        path = Pfad()

        def __getattr__(self, name):
            return getattr(os, name)

        def fsync(self, fd):
            jetzt("ordner_fsync" if fd in ordner_fds else "datei_fsync")
            return None if fd == KEIN_FD else os.fsync(fd)

        def fstat(self, fd):
            jetzt("groesse")
            return os.fstat(fd)

        def replace(self, a, b):
            jetzt("umbenennen")
            os.replace(a, b)
            jetzt("umbenannt_mit_fehler")

        def open(self, p, *a):
            jetzt("ordner_oeffnen")
            fd = KEIN_FD if os.name == "nt" else os.open(p, *a)      # Windows kann keinen Ordner öffnen
            ordner_fds.add(fd)
            return fd

        def close(self, fd):
            ordner_fds.discard(fd)
            if fd != KEIN_FD:
                os.close(fd)
            jetzt("ordner_zu")

    with patch.object(ws, "os", Os()), patch.object(ws, "open", oeffnen, create=True):
        yield zahl
