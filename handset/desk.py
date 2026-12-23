"""The computer's own desktop, where it isn't one with a session bus (macOS, Windows): the phones'
notifications, what they play, Handset's icon in the menu bar or by the clock, the computer's own
players, and an iPhone's Bluetooth services. Linux has all of these over D-Bus (notifications.py,
media.py, autopause.py, ancs.py) and none of this is used there.

Handset tells it things and hears from it, each a small dictionary: "do" says what's asked, "on"
what happened. On macOS they go to macdesk.py, in this process (macOS lets an app's own bundle, and
nothing else, notify in its name); on Windows to a program of Handset's (win/, handset-desk.exe)
as lines of JSON, on its standard input and output.

  do                 with
  note               id, app (the name it's under), title, text, icon (a PNG's path, or ""), buttons
                     ([[id, label], ...]), urgent. Shown; one with the same id is replaced, quietly.
  note-gone          id. Taken away, wherever it's kept.
  playing            id (a phone's), name (the phone's), title, artist, album, art (a picture's path, or
                     ""), playing, duration, position (seconds), can_next, can_previous, can_seek.
                     Among the system's media controls, there until playing-gone; told again when
                     anything changes.
  playing-gone       id
  tray               words (over the icon), items ([[id, label, ticked or null], ...]; [] is a line
                     between them). Shows Handset's icon, or its menu anew.
  players            wanted (true or false). Whether to follow the computer's own media players.
  player             id, command ("play" or "pause")
  gatt               wanted. An iPhone paired with this computer over Bluetooth: its notification and
                     media services followed, whenever one is near (Windows only).
  gatt-write         char (a characteristic's UUID), data (hex), token
  gatt-read          char, token
  sound-in           wanted, name (the phone's). Its sound on this computer over Bluetooth (Windows only).
  beacon             wanted, uuid ("fe2c"), data (hex). A Bluetooth advertisement with that service
                     data, while wanted (Windows only).
  quit               everything taken away, and it ends.

  on                 with
  ready              can: which of the above it can do here (["note", "playing", ...]). The first word.
  note-pressed       id, button: a button's id, or "default" for the notification itself
  note-closed        id: the person dismissed it, or the system let it go
  media              id, command ("play", "pause", "toggle", "next", "previous", "seek"), place (seconds)
  tray-pressed       id: an item's, or "open" for the icon itself
  players            players: [{id, name, playing, duration (seconds, 0 when it doesn't say)}, ...], all
                     there are, whenever any changes. Never the phones' own ("playing").
  gatt-here          address, name, chars (the UUIDs of the two services' characteristics it has,
                     subscribed to where they notify)
  gatt-gone          why
  gatt-value         char, data (hex)
  gatt-done          token, ok, data (hex, what was read)
  sound-in           there (true or false), why (words for the person, when it isn't)
  problem            what (the "do" it's about), why: said, and nothing else changes
  ended              Windows' program is gone, without having been told to quit

UUIDs are lower case, whole. Unknown words are ignored, both ways."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Callable

from gi.repository import GLib

from .log import debug

QUIT_S = 3  # it takes everything away and ends within this


class Desk:
    """What macOS's and Windows' have in common: who hears what. listen(kind, heard) gives each "on"
    of that kind to `heard`, on GLib's main loop; do(kind, ...) asks."""

    def __init__(self):
        self.heard: dict[str, list[Callable[[dict], None]]] = defaultdict(list)
        self.can: set[str] = set()  # what it can do here, once it's ready

    def listen(self, kind: str, heard: Callable[[dict], None]):
        self.heard[kind].append(heard)

    def unlisten(self, heard: Callable[[dict], None]):
        for listeners in self.heard.values():
            listeners[:] = [h for h in listeners if h != heard]

    def happened(self, event: dict):
        """An "on", on the main loop."""
        kind = event.get("on")
        if kind == "ready":
            self.can = set(event.get("can") or [])
            debug("the desktop can:", ", ".join(sorted(self.can)))
        elif kind == "problem":
            debug("the desktop:", event.get("what"), "-", event.get("why"))
        for heard in list(self.heard.get(kind, [])):
            heard(event)
        return GLib.SOURCE_REMOVE

    def do(self, kind: str, **more):
        raise NotImplementedError

    def stop(self):
        self.do("quit")


class Helper(Desk):
    """The desktop through a program of Handset's, a line of JSON each way."""

    def __init__(self, command: list[str]):
        super().__init__()
        self.lock = threading.Lock()  # one line at a time
        self.stopping = False
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=None if sys.stderr else subprocess.DEVNULL)
        threading.Thread(target=self._read, daemon=True, name="desk").start()

    def do(self, kind: str, **more):
        line = json.dumps({"do": kind, **more}, ensure_ascii=False).encode() + b"\n"
        with self.lock:
            try:
                self.process.stdin.write(line)
                self.process.stdin.flush()
            except (OSError, ValueError):
                pass  # it ended: said once, by _read

    def _read(self):
        for line in self.process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                GLib.idle_add(self.happened, event)
        self.process.wait()
        if not self.stopping:
            debug("the desktop's helper ended:", self.process.returncode)
            GLib.idle_add(self.happened, {"on": "ended"})

    def stop(self):
        self.stopping = True
        super().stop()
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(QUIT_S)
        except subprocess.TimeoutExpired:
            self.process.kill()


def helper_command() -> list[str]:
    """It, and Handset's icon for what it shows."""
    icon = os.path.join(getattr(sys, "_MEIPASS", ""), "handset.ico")
    return [helper_path()] + (["--icon", icon] if os.path.exists(icon) else [])


def helper_path() -> str:
    """handset-desk.exe: in Handset's package, or as HANDSET_DESK says."""
    return os.environ.get("HANDSET_DESK") or os.path.join(getattr(sys, "_MEIPASS", ""), "handset-desk.exe")


_here: Desk | None = None


def here() -> Desk | None:
    """This computer's, made the first time it's asked for; None where there's none (Linux, or a
    part of Handset missing)."""
    global _here
    if _here is None:
        try:
            if sys.platform == "darwin":
                from .macdesk import MacDesk

                _here = MacDesk()
            elif os.environ.get("HANDSET_DESK") or sys.platform == "win32":
                _here = Helper(helper_command())
        except (OSError, ImportError) as error:
            debug("no desktop to tell:", error)
    return _here


def gone():
    """Everything of Handset's taken off the desktop (Handset is going)."""
    global _here
    if _here is not None:
        _here.stop()
        _here = None
