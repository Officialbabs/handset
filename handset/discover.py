"""Services on the local network, by whichever way this system has: Avahi's on Linux (avahi.py), adb's
own look elsewhere (AdbBrowser). Handset asks it for Android phones with Wireless debugging on. For
Quick Share, which adb knows nothing of, Handset's iPhone helper looks and announces there (Network)."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from collections.abc import Callable

from gi.repository import GLib

from . import system
from .log import debug

LOOK_EVERY_S = 3
# "adb-FAKE7-q1w2e3	_adb-tls-connect._tcp.	192.168.1.5:37123" (older adbs have no dot)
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


class Network:
    """The helper on the local network (ios/src/network.rs), for as long as it's wanted: browse(kind)
    has `on_event` hear {"event": "found", "name", "addresses", "port", "text"} and {"event":
    "lost", "name"} on the main loop; announce() shows a service of this computer's to others."""

    def __init__(self, on_event: Callable[[dict], None] = lambda _event: None):
        self.on_event = on_event
        self.process: subprocess.Popen | None = None

    def start(self) -> str | None:
        """None, or why not in words."""
        from .iphone import helper_binary

        helper = helper_binary()
        if not helper:
            return system.missing("Handset's helper isn't built yet: run ./install.sh in Handset's folder.")
        try:
            self.process = subprocess.Popen([helper, "network"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL)
        except OSError as error:
            return f"Handset's helper didn't start: {error}"
        threading.Thread(target=self._read, args=(self.process,), daemon=True, name="network").start()
        return None

    def browse(self, kind: str):
        self._ask(op="browse", kind=kind)

    def announce(self, kind: str, name: str, port: int, text: dict[str, str]):
        self._ask(op="announce", kind=kind, name=name, port=port, text=text)

    def stop(self):
        """What it announced is taken back as it goes."""
        process, self.process = self.process, None
        if process:
            try:
                process.stdin.close()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()

    def _ask(self, **command):
        if self.process:
            try:
                self.process.stdin.write(json.dumps(command).encode() + b"\n")
                self.process.stdin.flush()
            except OSError as error:
                debug("the network helper ended:", error)

    def _read(self, process: subprocess.Popen):
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("event") == "error":
                debug("the network:", event.get("message"))
            GLib.idle_add(self._heard, process, event)

    def _heard(self, process: subprocess.Popen, event: dict):
        if process is self.process:
            self.on_event(event)
        return GLib.SOURCE_REMOVE


if system.NAME == "Linux":
    from .avahi import Browser
else:
    Browser = AdbBrowser

__all__ = ["AdbBrowser", "Browser", "Network", "parse_services"]
