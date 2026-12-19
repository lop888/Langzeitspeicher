"""TCP-Zwischenstück vor PostgreSQL: Netzwerkstörungen nachstellen, ohne den Cluster anzuhalten.

Läuft in einem eigenen Thread mit eigener Ereignisschleife und echter Uhr. In der Schleife des Tests
(eingefrorene Uhr, dieselben Socket-Nummern wie der Client) blieben Verbindungen stumm offen, wenn der
Annahme-Socket geschlossen und mit derselben Nummer neu geöffnet wurde – ein Fehler der Prüfeinrichtung.

Arten der Störung:
  abweisen   Port geschlossen (wie Server aus / Firewall mit REJECT), bestehende Verbindungen getrennt
  schliessen Port offen, jede Verbindung wird sofort hart beendet (RST), bestehende getrennt
  haengen    nichts geht mehr durch, nichts wird geschlossen (Server eingefroren, Kabel gezogen, WLAN weg);
             beim Öffnen läuft das Aufgestaute verspätet weiter
"""
from __future__ import annotations

import asyncio
import socket
import struct
import threading


def _hart_schliessen(sock: socket.socket) -> None:
    """Mit RST schließen – wie ein abgestürzter Server oder eine Firewall, nicht wie ein sauberes Ende."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


class Proxy:
    def __init__(self, host: str, port: int) -> None:
        self.ziel = (host, port)
        self.port: int | None = None
        self.modus = "offen"
        self._sock: socket.socket | None = None
        self._annahme: asyncio.Task | None = None
        self._paare: set = set()
        self._tasks: set = set()
        self._frei: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self.verbindungen = 0

    # ------------------------------------------------------------ Aufrufe aus dem Test (anderer Thread)

    def _im_proxy(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=20)

    async def start(self) -> None:
        bereit = threading.Event()

        def lauf() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._frei = asyncio.Event()
            self._frei.set()
            self._loop.call_soon(bereit.set)
            self._loop.run_forever()
            self._loop.close()

        self._thread = threading.Thread(target=lauf, daemon=True, name="e2e-proxy")
        self._thread.start()
        bereit.wait(10)
        self._im_proxy(self._horchen())

    async def stoeren(self, art: str) -> None:
        self._im_proxy(self._stoeren(art))

    async def oeffnen(self) -> None:
        self._im_proxy(self._oeffnen())

    async def stop(self) -> None:
        if self._loop is None:
            return
        self._im_proxy(self._stop())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop = None

    # ------------------------------------------------------------ in der Schleife des Zwischenstücks

    async def _horchen(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.port or 0))
        s.listen(100)
        s.setblocking(False)
        self._sock = s
        self.port = s.getsockname()[1]
        self._annahme = asyncio.ensure_future(self._annehmen(s))

    async def _annehmen(self, s: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                conn, _addr = await loop.sock_accept(s)
            except (OSError, asyncio.CancelledError):
                return
            self.verbindungen += 1
            if self.modus in ("abweisen", "schliessen"):
                _hart_schliessen(conn)
                continue
            asyncio.ensure_future(self._client(conn))   # wird nie abgebrochen: prüft die Art selbst

    async def _pipe(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while True:
                d = await r.read(65536)
                if not d:
                    break
                await self._frei.wait()      # "haengen": Aufgestautes bleibt liegen und läuft später weiter
                w.write(d)
                await w.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass

    async def _client(self, conn: socket.socket) -> None:
        w = w2 = None
        try:
            conn.setblocking(False)
            r, w = await asyncio.open_connection(sock=conn)
            r2, w2 = await asyncio.open_connection(*self.ziel)
            if self.modus in ("abweisen", "schliessen"):
                return      # Störung begann, während die Verbindung zum Server aufgebaut wurde
            paar = (w, w2)
            self._paare.add(paar)
            t1 = asyncio.ensure_future(self._pipe(r, w2))
            t2 = asyncio.ensure_future(self._pipe(r2, w))
            self._tasks.update((t1, t2))
            try:
                await asyncio.gather(t1, t2, return_exceptions=True)
            finally:
                self._paare.discard(paar)
                self._tasks.difference_update((t1, t2))
        except OSError:
            pass
        finally:
            for x in (w, w2):
                if x is not None:
                    try:
                        x.transport.abort()
                    except Exception:  # noqa: BLE001
                        pass
            if w is None:
                _hart_schliessen(conn)

    async def _alle_trennen(self) -> None:
        for w, w2 in list(self._paare):
            for x in (w, w2):
                try:
                    x.transport.abort()
                except Exception:  # noqa: BLE001
                    pass
        for t in list(self._tasks):
            t.cancel()
        await asyncio.sleep(0)

    async def _port_zu(self) -> None:
        if self._annahme is not None:
            self._annahme.cancel()
            await asyncio.gather(self._annahme, return_exceptions=True)
            await asyncio.sleep(0)      # Leser des Sockets ist jetzt abgemeldet
            self._annahme = None
        if self._sock is not None:
            self._sock.close()          # der Kernel setzt wartende, noch nicht angenommene Verbindungen zurück
            self._sock = None

    async def _stoeren(self, art: str) -> None:
        self.modus = art
        if art == "haengen":
            self._frei.clear()
            return
        self._frei.set()
        await self._alle_trennen()
        if art == "abweisen":
            await self._port_zu()

    async def _oeffnen(self) -> None:
        self.modus = "offen"
        self._frei.set()
        if self._sock is None:
            await self._horchen()

    async def _stop(self) -> None:
        self.modus = "offen"
        self._frei.set()
        await self._alle_trennen()
        await self._port_zu()
        for _ in range(5):          # kein sleep mit Dauer: die Uhr der Schleife ist im Test eingefroren
            await asyncio.sleep(0)
        await self._alle_trennen()
