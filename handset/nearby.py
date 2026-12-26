"""Files from nearby phones: for a while (VISIBLE_S, ten minutes, as AirDrop's and Quick Share's
own "Everyone" modes last), this computer shows up in an iPhone's AirDrop (airdrop.py, through
Owly) and in an Android phone's Quick Share (quickshare.py). Each offer is asked about in a
notification, Accept or Decline, and what's accepted goes to Downloads, under names not taken.

`handset --receive` (or the launcher's Receive from nearby phones, or the AirDrop switch in the
desktop's Control Center) asks the running sync for it; a notification says how long it lasts and
stops it early, as `handset --stop-receiving` (the switch turned off) does.

While it lasts there's a file in the runtime folder, SHOWN_FILE, and another, WORDS_FILE, says
what's left ("9 min left", else "Off"): what the Control Center's switch shows, without
asking (its desktop entry names both).
"""

from __future__ import annotations

import os
import socket
import time
from collections.abc import Callable

from gi.repository import Gio, GLib

from . import APP_ID, system
from .log import debug

VISIBLE_S = 600
# How long a question stays answerable: AirDrop's receiver gives up at 15 s (airdrop.ANSWER_S
# stops short of it), Quick Share's waits a minute.
ASK_S = {"airdrop": 13, "quickshare": 55}
# Quick Share's port, fixed so a firewall can let phones in (`ufw allow 48143/tcp`, say); a free
# one if it's taken.
QUICKSHARE_PORT = 48143
LAPTOP_CHASSIS = {"8", "9", "10", "14", "31", "32"}  # SMBIOS chassis types: portable, laptop, notebook…
SHOWN_FILE, WORDS_FILE = "handset-nearby.on", "handset-nearby.words"


def runtime_dir() -> str:
    return system.runtime_dir()


# The switch's line while only Quick Share listens (AirDrop's radio couldn't come up: the
# Wi-Fi on a channel AirDrop can't share, say). Short: the pill is narrow.
ANDROID_ONLY = "Android only"


def shown_words(until: float, now: float | None = None, airdrop: bool = True) -> str:
    """The switch's line while visible: the minutes left, rounded up (short: the pill is narrow);
    without AirDrop, that only Android phones can send."""
    if not airdrop:
        return ANDROID_ONLY
    left = max(0.0, until - (time.time() if now is None else now))
    return f"{max(1, int(-(-left // 60)))} min left"


heard: list[Callable[[], object]] = []  # told in this process whenever that changes


def say_shown(until: float | None, airdrop: bool = True):
    """Visible until `until`, or not (None), in the runtime folder's two files; `airdrop`: with
    AirDrop too, not Quick Share alone."""
    folder = runtime_dir()
    shown, words = os.path.join(folder, SHOWN_FILE), os.path.join(folder, WORDS_FILE)
    try:
        # The words first, so the switch never shows on with the last time's line.
        GLib.file_set_contents(words, ((shown_words(until, airdrop=airdrop) if until else "Off") + "\n").encode())
        if until:
            GLib.file_set_contents(shown, f"{os.getpid()}\n".encode())
        elif os.path.exists(shown):
            os.unlink(shown)
    except (OSError, GLib.Error) as error:
        debug("the Control Center's switch wasn't told:", error)
    for each in list(heard):
        each()


def computer_name() -> str:
    """The name phones show for this computer: its pretty name if it has one (hostnamectl
    --pretty), else its person's, as Apple and Google name theirs ("Sam’s Laptop"), else its
    host name."""
    if system.NAME != "Linux":
        return system.computer_name()
    try:
        with open("/etc/machine-info") as file:
            for line in file:
                if line.startswith("PRETTY_HOSTNAME="):
                    pretty = line.split("=", 1)[1].strip().strip('"').strip()
                    if pretty:
                        return pretty
    except OSError:
        pass
    import pwd

    try:
        person = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].split()[0]
    except (KeyError, IndexError):
        person = ""
    if person:
        try:
            with open("/sys/class/dmi/id/chassis_type") as file:
                kind = "Laptop" if file.read().strip() in LAPTOP_CHASSIS else "Computer"
        except OSError:
            kind = "Computer"
        return f"{person}’s {kind}"
    return socket.gethostname()


def downloads() -> str:
    return GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or os.path.expanduser("~/Downloads")


def size_words(size: int) -> str:
    for unit, step in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if size >= step:
            return f"{size / step:.1f} {unit}"
    return f"{size} bytes"


def offer_words(offer) -> str:
    """What's offered, as a notification says it: "IMG_0001.jpg (2.1 MB)", "3 files (12.4 MB)"."""
    if offer.files:
        total = sum(size for _name, size, _kind in offer.files)
        what = offer.files[0][0] if len(offer.files) == 1 else f"{len(offer.files)} files"
        return f"{what} ({size_words(total)})" if total else what
    return offer.text or "something"


class Notifier:
    """Handset's own notifications for this: each with its buttons, and a callback for the button
    pressed (or "closed", when it went without one)."""

    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.waiting: dict[int, Callable[[str], None]] = {}
        for name, handler in (("ActionInvoked", self._action), ("NotificationClosed", self._closed)):
            self.bus.signal_subscribe("org.freedesktop.Notifications", "org.freedesktop.Notifications", name,
                                      "/org/freedesktop/Notifications", None, Gio.DBusSignalFlags.NONE, handler)

    def show(self, summary: str, body: str, buttons: list[tuple[str, str]], on_answer: Callable[[str], None] | None,
             replaces: int = 0, urgent: bool = False, icon: str = "phone-symbolic") -> int:
        actions = [part for button in buttons for part in button]
        hints = {"urgency": GLib.Variant("y", 2 if urgent else 1),
                 "desktop-entry": GLib.Variant("s", APP_ID)}
        if urgent:
            hints["resident"] = GLib.Variant("b", True)
        try:
            reply = self.bus.call_sync(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                "Notify", GLib.Variant("(susssasa{sv}i)", ("Handset", replaces, icon, summary,
                                                           GLib.markup_escape_text(body), actions, hints,
                                                           0 if urgent else -1)),
                GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None)
        except GLib.Error as error:
            debug("the desk didn't take a notification:", error.message)
            return 0
        number = reply.unpack()[0]
        if on_answer:
            self.waiting[number] = on_answer
        return number

    def close(self, number: int):
        self.waiting.pop(number, None)
        if number:
            self.bus.call("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                          "org.freedesktop.Notifications", "CloseNotification", GLib.Variant("(u)", (number,)),
                          None, Gio.DBusCallFlags.NONE, 5000, None, None)

    def _action(self, _bus, _sender, _path, _interface, _signal, parameters):
        number, action = parameters.unpack()
        answer = self.waiting.pop(number, None)
        if answer:
            answer(action)

    def _closed(self, _bus, _sender, _path, _interface, _signal, parameters):
        answer = self.waiting.pop(parameters.unpack()[0], None)
        if answer:
            answer("closed")


def notifier():
    """Whatever asks the person here: the desk's notifications, or (macOS, Windows) desk.py's; None
    where there's nothing to ask with."""
    if system.NAME == "Linux":
        return Notifier()
    from . import desk
    from .deskparts import Asker

    here = desk.here()
    return Asker(here) if here else None


class Nearby:
    """Both receivers, while this computer is visible, and the questions they ask. Everything
    here runs on GLib's main loop; the receivers' callbacks are brought to it."""

    def __init__(self, notifier=None, folder: str | None = None, name: str | None = None,
                 airdrop_maker=None, quickshare_maker=None):
        self.notifier = notifier
        self.folder = folder or downloads()
        self.name = name or computer_name()
        self.airdrop_maker = airdrop_maker or _airdrop
        self.quickshare_maker = quickshare_maker or _quickshare
        self.airdrop = None
        self.quickshare = None
        self.until = 0.0
        self.timer = 0
        self.ticker = 0  # the switch's minutes left, told each minute
        self.status = 0  # the "visible" notification's number
        self.asking: dict[int, object] = {}  # a question's notification number → its offer

    @property
    def visible(self) -> bool:
        return bool(self.airdrop or self.quickshare)

    def show(self, seconds: int = VISIBLE_S) -> str | None:
        """Visible for `seconds` (again, if it was already); None, else why neither could start."""
        if self.visible:
            self.hide(quietly=True)
        self._notifier()
        troubles = []
        self.airdrop = self.airdrop_maker(self, seconds)
        if isinstance(self.airdrop, str):
            troubles.append(f"AirDrop: {self.airdrop}")
            self.airdrop = None
        self.quickshare = self.quickshare_maker(self)
        if isinstance(self.quickshare, str):
            troubles.append(f"Quick Share: {self.quickshare}")
            self.quickshare = None
        for trouble in troubles:
            debug("not visible to", trouble)
        if not self.visible:
            say_shown(None)
            self._say("Not visible to nearby phones", "\n".join(troubles))
            return "; ".join(troubles)
        self.until = time.time() + seconds
        self.timer = GLib.timeout_add_seconds(seconds, self._time_up)
        self.ticker = GLib.timeout_add_seconds(60, self._tick)
        say_shown(self.until, bool(self.airdrop))
        self._show_status(troubles)
        return None

    def hide(self, quietly: bool = False):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        if self.ticker:
            GLib.source_remove(self.ticker)
            self.ticker = 0
        for receiver in (self.airdrop, self.quickshare):
            if receiver:
                receiver.stop()
        self.airdrop = self.quickshare = None
        for number, offer in list(self.asking.items()):
            offer.decline()
            self._close(number)
        self.asking = {}
        if self.status:
            self._close(self.status)
            self.status = 0
        if not quietly:
            say_shown(None)
            debug("no longer visible to nearby phones")

    def _tick(self):
        if not self.visible:
            self.ticker = 0
            return False
        say_shown(self.until, bool(self.airdrop))
        return True

    def _time_up(self):
        self.timer = 0
        self.hide()
        return False

    def _notifier(self):
        if self.notifier is None:
            try:
                self.notifier = notifier()
            except GLib.Error as error:
                debug("no notifications for nearby phones:", error.message)

    def _say(self, summary: str, body: str, buttons=(), on_answer=None, urgent: bool = False) -> int:
        if not self.notifier:
            return 0
        return self.notifier.show(summary, body, list(buttons), on_answer, urgent=urgent)

    def _close(self, number: int):
        if self.notifier and number:
            self.notifier.close(number)

    def _show_status(self, troubles: list[str]):
        until = time.strftime("%H:%M", time.localtime(self.until))
        ways = [way for way, on in (("AirDrop", self.airdrop), ("Quick Share", self.quickshare)) if on]
        body = f"As “{self.name}” in {' and '.join(ways)}, until {until}."
        if self.airdrop:
            body += " On an iPhone, set AirDrop to Everyone for 10 Minutes."
        if troubles:
            body += "\n" + "\n".join(troubles)
        if self.notifier:
            self.status = self.notifier.show("Visible to nearby phones", body, [("stop", "Stop")],
                                             lambda action: action == "stop" and self.hide(), replaces=self.status)

    # ---- What the receivers say (from their threads) ------------------------------------------

    def offered(self, kind: str, offer):
        GLib.idle_add(self._ask, kind, offer)

    def done(self, offer, paths: list[str] | None, why: str | None):
        GLib.idle_add(self._done, offer, paths, why)

    def down(self, kind: str, why: str | None, receiver=None):
        GLib.idle_add(self._down, kind, why, receiver)

    def _ask(self, kind: str, offer):
        if not self.visible:
            offer.decline()
            return False
        if not self.notifier:  # nobody to ask: no
            offer.decline()
            return False
        body = f"{offer.sender} wants to send {offer_words(offer)}."
        if getattr(offer, "pin", None):
            body += f" The phone shows the code {offer.pin}."
        number = 0

        def answered(action: str):
            self.asking.pop(number, None)
            if action == "accept":
                offer.accept()
            else:
                offer.decline()
            # A resident notification stays after its button is pressed until its sender closes it.
            if action != "closed":
                self._close(number)

        number = self.notifier.show("AirDrop" if kind == "airdrop" else "Quick Share", body,
                                    [("accept", "Accept"), ("decline", "Decline")], answered, urgent=True)
        self.asking[number] = offer

        def too_late():
            if self.asking.pop(number, None) is not None:
                offer.decline()
                self._close(number)
            return False

        GLib.timeout_add(int(ASK_S[kind] * 1000), too_late)
        return False

    def _done(self, offer, paths: list[str] | None, why: str | None):
        for number, asked in list(self.asking.items()):
            if asked is offer:  # over before it was answered: the sender stopped
                self.asking.pop(number)
                self._close(number)
        if paths:
            what = os.path.basename(paths[0]) if len(paths) == 1 else f"{len(paths)} files"
            first = paths[0]

            def opened(action: str):
                if action == "open":
                    Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(first), None)
                elif action == "show":
                    _show_in_folder(first)

            self._say(f"{what} from {offer.sender}", f"In {os.path.basename(self.folder) or self.folder}.",
                      [("open", "Open"), ("show", "Show in Folder")], opened)
        elif paths == [] and getattr(offer, "text", None):
            self._say(f"From {offer.sender}", offer.text)
        elif why and why not in ("declined", "not answered in time"):
            self._say(f"Nothing came from {offer.sender}", why[:1].upper() + why[1:] + ".")
        return False

    def _down(self, kind: str, why: str | None, receiver=None):
        if receiver is not None and receiver is not self.airdrop:
            return False  # one stopped before, saying so only now: the one that's on is another
        if kind == "airdrop" and self.airdrop:
            self.airdrop = None
            if why:
                self._say("AirDrop stopped", why[:1].upper() + why[1:] + ".")
            if self.visible:
                say_shown(self.until, False)
                self._show_status([f"AirDrop: {why}"] if why else [])
            else:
                self.hide()
        return False


def _show_in_folder(path: str):
    """The file selected in the file manager (FileManager1, which most offer), else its folder opened."""
    if system.show_in_folder(path):
        return
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        bus.call_sync("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1",
                      "ShowItems", GLib.Variant("(ass)", ([GLib.filename_to_uri(path)], "")),
                      None, Gio.DBusCallFlags.NONE, 5000, None)
    except GLib.Error:
        Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(os.path.dirname(path)), None)


def _airdrop(nearby: Nearby, seconds: int):
    if system.NAME != "Linux":
        return None  # a Mac receives AirDrop by itself, and a PC's Wi-Fi can't
    from . import airdrop

    receiver = airdrop.AirDrop(nearby.name, nearby.folder, lambda offer: nearby.offered("airdrop", offer),
                               nearby.done, lambda why: nearby.down("airdrop", why, receiver))
    return receiver.start(seconds) or receiver


def _quickshare(nearby: Nearby):
    try:
        from . import quickshare
    except ImportError as error:
        return str(error)
    problem = None
    for port in (QUICKSHARE_PORT, 0):
        # Announced on the network only: phones look there when they share. The Bluetooth trigger
        # is for waking phones to receive, and would tell people nearby that something is sharing.
        receiver = quickshare.Receiver(nearby.name, nearby.folder, lambda offer: nearby.offered("quickshare", offer),
                                       nearby.done, port=port, announcers=[quickshare.announcer()])
        problem = receiver.start()
        if problem is None:
            return receiver
        if not problem.startswith("couldn't listen"):
            break
        debug(f"Quick Share: not on port {port}:", problem)
    return problem
