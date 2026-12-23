"""What Handset does without a window on macOS and Windows: the sync (appsync.py), and Handset's icon in
the menu bar or by the clock, the way back to its windows. On Windows it's a process of its own,
`Handset --sync`, as on Linux; on macOS it's in Handset itself, which stays in the menu bar when its
last window closes (macOS notifies in an app's name only from the app)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable

from gi.repository import GLib

from . import apps, desk, nearby, system
from .appsync import AppSync, ask_to_receive, ask_to_stop_receiving, take_lock
from .log import debug

HELPER_AGAIN_S = 5  # the desktop's half ended by itself: all of this is started again after this long


class Background:
    def __init__(self, leave: Callable[[], None]):
        self.leave = leave
        self.sync = AppSync()
        self.here = desk.here()
        self.shown: tuple | None = None  # the menu as it was last told

    def start(self):
        from .adbwifi import WifiReconnect

        if self.here:
            self.here.listen("tray-pressed", self._pressed)
        self.sync.on_phones = self._tray
        nearby.heard.append(self._tray)
        self.sync.start()
        self.sync.reconnect = WifiReconnect(self.sync.to_reconnect)
        self.sync.reconnect.start()
        self._tray()

    def stop(self):
        nearby.heard.remove(self._tray)
        self.sync.stop()

    def _tray(self):
        """The icon's menu: the phones here now, Handset's window, and the ways out."""
        if not self.here:
            return
        items: list = [[f"phone:{phone.id}", phone.name, None] for phone in self.sync.phones_now if phone.online]
        items += [[]] if items else []
        items.append(["phones", "Phones and settings…", None])
        if "nearby" in system.HAS:
            items.append(["receive", "Visible to nearby phones", bool(self.sync.nearby and self.sync.nearby.visible)])
        items += [[], ["quit", "Quit Handset", None]]
        told = repr(items)
        if told != self.shown:
            self.shown = told
            self.here.do("tray", words="Handset", items=items)

    def _pressed(self, event: dict):
        what = event.get("id") or ""
        if what.startswith("phone:"):
            apps.open_window(what.partition(":")[2])
        elif what in ("open", "phones"):
            apps.open_window(None)
        elif what == "receive":
            if self.sync.nearby and self.sync.nearby.visible:
                ask_to_stop_receiving()
            else:
                ask_to_receive()
        elif what == "quit":
            self.leave()


def main() -> int:
    """`Handset --sync`, on Windows."""
    held = take_lock()
    if held is None:
        return 0  # one is running already
    system.nice()  # icons are read when nothing else wants the time
    loop = GLib.MainLoop()
    again = []

    def leave():
        quietly([*apps.command(), "--off"])  # the windows too
        loop.quit()

    def ended(_event):
        debug("the desktop's half ended: starting again")
        again.append(True)
        GLib.timeout_add_seconds(HELPER_AGAIN_S, loop.quit)

    background = Background(leave)
    if background.here:
        background.here.listen("ended", ended)
    background.start()
    system.when_told_to_go(loop.quit)
    loop.run()
    background.stop()
    desk.gone()
    held.close()
    if again:
        quietly([*apps.command(), "--sync"])
    return 0


def quietly(command: list[str]):
    try:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        debug("didn't start:", error)
