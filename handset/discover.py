"""Services on the local network, by whichever way this system has: Avahi's on Linux (avahi.py), adb's
own look elsewhere (AdbBrowser). Handset asks it for Android phones with Wireless debugging on."""

from __future__ import annotations

import re
import subprocess
import threading
from collections.abc import Callable

from gi.repository import GLib

from . import system
from .log import debug

LOOK_EVERY_S = 3
# "adb-R3CN90ABCDE-q1w2e3	_adb-tls-connect._tcp.	192.168.1.5:37123" (older adbs have no dot)
SERVICE = re.compile(r"^(\S.*?)\s+(_[\w-]+\._(?:tcp|udp))\.?\s+(\d+\.\d+\.\d+\.\d+):(\d+)\s*$")


def parse_services(text: str) -> list[tuple[str, str, str, int]]:
    """`adb mdns services`: (name, kind, address, port) of each."""
    found = []
    for line in text.splitlines():
        match = SERVICE.match(line)
        if match:
            found.append((match[1], match[2], match[3], int(match[4])))
    return found


class AdbBrowser:
    """The same calls as avahi.Browser, answered by adb, which looks for phones on the network by
    itself: asked every few seconds, off the main loop. `on_found(name, address, port)` for each
    new one (or one that moved), `on_lost(name)` when one goes."""

    def __init__(self, kind: str, on_found: Callable[[str, str, int], None],
                 on_lost: Callable[[str], None] | None = None):
        self.kind = kind
        self.on_found = on_found
        self.on_lost = on_lost
        self.there: dict[str, tuple[str, int]] = {}
        self.ending: threading.Event | None = None

    def start(self) -> bool:
        """Looks for as long as it isn't stopped: an adb that isn't there may be fetched yet."""
        self.ending = threading.Event()
        threading.Thread(target=self._look, args=(self.ending,), daemon=True).start()
        return True

    def stop(self):
        if self.ending:
            self.ending.set()
            self.ending = None

    def _look(self, ending: threading.Event):
        from .android import adb

        while not ending.is_set():
            try:
                said = adb(None, "mdns", "services", timeout=10)
                GLib.idle_add(self._listed, ending, parse_services(said))
            except (OSError, subprocess.SubprocessError) as error:
                debug("adb didn't say what's on the network:", error)
            ending.wait(LOOK_EVERY_S)

    def _listed(self, ending: threading.Event, services: list[tuple[str, str, str, int]]):
        if ending.is_set():
            return GLib.SOURCE_REMOVE
        now = {name: (address, port) for name, kind, address, port in services if kind == self.kind}
        gone, new = set(self.there) - set(now), {n: at for n, at in now.items() if self.there.get(n) != at}
        self.there = now
        for name in gone:
            if self.on_lost:
                self.on_lost(name)
        for name, (address, port) in new.items():
            self.on_found(name, address, port)
        return GLib.SOURCE_REMOVE


if system.NAME == "Linux":
    from .avahi import Browser
else:
    Browser = AdbBrowser

__all__ = ["AdbBrowser", "Browser", "parse_services"]
