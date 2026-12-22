"""An Android phone over adb, the way Ada's phone service reaches it: the same adb server and the
same "Allow this computer" the person already gave. Handset takes the screen as live video and
gives the phone touches through a virtual touchscreen of its own, which the phone, and Ada's
service, take for a finger on the glass.

Everything that waits on the phone runs off GLib's main loop; results come back through
GLib.idle_add.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from queue import Queue

import gi
from gi.repository import GLib  # noqa: E402

from . import system  # noqa: E402
from .gestures import Gesture  # noqa: E402
from .log import DEBUG, debug  # noqa: E402

if TYPE_CHECKING:
    from .decoder import Decoder


def _decoder(*args, **kwargs) -> Decoder:
    """A video decoder: GStreamer is loaded only once a screen shows (not to list apps, say)."""
    from .decoder import Decoder

    return Decoder(*args, **kwargs)


# Where the phone-side tools' own complaints go: nowhere, or Handset's stderr when debugging.
TOOL_ERRORS = None if DEBUG else subprocess.DEVNULL

# scrcpy's server: live video with no time limit that stays steady through rotations, the
# phone's apps in windows of their own, its sound. Handset's own copy, of the version it's made for
# (install.sh fetches it from the scrcpy project, checked against its published checksum); else a
# scrcpy package's. Without either, Android's own screenrecord.
SCRCPY_VERSION = "5.1"
SCRCPY_SERVER = "/usr/share/scrcpy/scrcpy-server"
# Where it goes on the phone: Handset's own name, so a running scrcpy's copy is never touched.
PHONE_SERVER = "/data/local/tmp/handset-scrcpy-server.jar"
# The video's longest edge, in the phone's pixels, when the window doesn't say (0: the screen's
# own size). The window asks for what its monitor can show (stream_edge).
MAX_EDGE = 0
# Enough for a whole phone screen at 60 frames a second without blocky moving text, over Wi-Fi;
# a cable carries twice that, for moving text as sharp as still.
BIT_RATE = 12_000_000
CABLE_BIT_RATE = 24_000_000
# Frames a second asked of the phone when the window doesn't say (it asks for its monitor's).
FRAME_RATE = 60


def bit_rate(serial: str) -> int:
    """What the phone's video may use: more over a cable than over Wi-Fi (an adb serial over
    Wi-Fi is an address and port, or the phone's wireless debugging name)."""
    return BIT_RATE if ":" in serial or "_adb-tls-connect" in serial else CABLE_BIT_RATE


def stream_edge(monitor_pixels: int, natural: tuple[int, int]) -> int:
    """The video's longest edge for a monitor whose shorter side is `monitor_pixels` (its own
    pixels; an upright phone's length runs along it): twice that, so the window, drawing it
    smaller with mipmaps, stays sharp even at full screen; never more than the phone's screen; a
    multiple of 8, as encoders like. 0: the screen's own size."""
    edge = monitor_pixels * 2 // 8 * 8
    return 0 if edge <= 0 or edge >= max(natural) else edge
# What may change how the screen shows, as the phone's event log says it (ScreenNews): on or
# off, the lock screen shown or gone, its configuration changed (a turn).
SCREEN_EVENTS = "screen_toggled wm_set_keyguard_shown wm_set_keyguard_occluded configuration_changed"
# Between them, the screen is looked at anyway this often: locked (its unlocking says little in the
# event log), awake, asleep.
CHECK_LOCKED_S = 2.0
CHECK_AWAKE_S = 15.0
CHECK_ASLEEP_S = 120.0
# After news, it's looked at once more this much later: a turn takes a moment to finish.
SETTLE_S = 1.0
# After Handset wakes the phone, a reading that it's still off is believed only this much later:
# waking takes a moment, and meanwhile the person's next press must reach the phone.
WAKING_S = 2.0
# An app's window here is a display of the phone's in a display group of its own (scrcpy makes it
# so), and the phone counts use of a group for that group alone: worked only from such windows,
# its own screen-off time ran out under them, the phone slept and locked, and they went black. So
# while they're used, the phone hears of it on its own display: a key no app acts on (keycode 0),
# at most this often.
IN_USE_S = 10.0
IN_USE = "input -d 0 keyevent 0"


class PhoneInUse:
    """Tells a phone it's in use (IN_USE) on behalf of every window working it, now and then."""

    lock = threading.Lock()
    told: dict[str, float] = {}

    @classmethod
    def tell(cls, serial: str) -> bool:
        """Says so unless it was said less than IN_USE_S ago; whether it was said."""
        now = time.monotonic()
        with cls.lock:
            if serial in cls.told and now - cls.told[serial] < IN_USE_S:
                return False
            cls.told[serial] = now
        threading.Thread(target=cls._say, args=(serial,), daemon=True).start()
        return True

    @staticmethod
    def _say(serial: str):
        try:
            shell(serial, IN_USE, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            debug("couldn't say the phone's in use:", error)


# One look at the screen in one adb call: its rotation, and whether it's on. Costly to the phone
# (three of its services written out whole): only when ScreenNews says so.
SCREEN_STATE = ("dumpsys input | grep -m1 'Viewport INTERNAL'; dumpsys power | grep -m1 'mWakefulness='; "
                "dumpsys window | grep -m1 'isKeyguardShowing='")


class ScreenNews:
    """The phone's event log followed for SCREEN_EVENTS, by one reader per phone that every window
    showing it shares: each window's `nudged` (a threading.Event) is set at each, and its screen
    looked at then (follow_screen), not every moment: looking costs the phone, and warms it."""

    readers: dict[str, "ScreenNews"] = {}
    lock = threading.Lock()

    def __init__(self, serial: str):
        self.serial = serial
        self.waiting: set[threading.Event] = set()
        self.process: subprocess.Popen | None = None

    @classmethod
    def join(cls, serial: str) -> threading.Event:
        nudged = threading.Event()
        with cls.lock:
            reader = cls.readers.get(serial)
            if reader is None:
                reader = cls.readers[serial] = ScreenNews(serial)
                threading.Thread(target=reader._read, daemon=True).start()
            reader.waiting.add(nudged)
        return nudged

    @classmethod
    def leave(cls, serial: str, nudged: threading.Event):
        with cls.lock:
            reader = cls.readers.get(serial)
            if reader is None:
                return
            reader.waiting.discard(nudged)
            if reader.waiting:
                return
            del cls.readers[serial]
            process, reader.process = reader.process, None
        if process and process.poll() is None:
            process.kill()

    @classmethod
    def nudge(cls, serial: str):
        """Every window showing the phone looks at its screen now."""
        with cls.lock:
            reader = cls.readers.get(serial)
            for nudged in reader.waiting if reader else ():
                nudged.set()

    def _read(self):
        while True:
            with ScreenNews.lock:
                if ScreenNews.readers.get(self.serial) is not self:
                    return
                try:
                    self.process = subprocess.Popen(
                        adb_command(self.serial, "shell", f"logcat -b events -v epoch -T 1 -s {SCREEN_EVENTS}"),
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                except OSError:
                    return
                process = self.process
            for _line in process.stdout:
                ScreenNews.nudge(self.serial)
            process.wait()
            time.sleep(3)  # the link dropped: read again once it's back


def follow_screen(device, take: Callable[[str], bool]):
    """Looks at the phone's screen (SCREEN_STATE) for `device` (Android, AppScreen) until it stops:
    when ScreenNews says it may have changed, and once more a moment after; then now and then
    besides (CHECK_*_S). take(state) gets each look, and asks for another soon by saying True."""
    serial = device.link.serial
    nudged = ScreenNews.join(serial)
    soon = True  # a first look: whether it's locked
    try:
        while not device.stopped:
            if soon:
                wait = SETTLE_S
            elif not device.awake:
                wait = CHECK_ASLEEP_S
            else:
                wait = CHECK_LOCKED_S if device.locked else CHECK_AWAKE_S
            news = nudged.wait(wait)
            nudged.clear()
            if device.stopped:
                return
            try:
                state = shell(serial, SCREEN_STATE, timeout=5)
            except (OSError, subprocess.SubprocessError):
                soon = False
                continue
            if device.stopped:
                return
            soon = take(state) or news
    finally:
        ScreenNews.leave(serial, nudged)


def adb_binary() -> str | None:
    """adb, or HANDSET_ADB (the tests' stand-in)."""
    return os.environ.get("HANDSET_ADB") or shutil.which("adb") or next(
        (place for place in system.adb_places() if os.path.isfile(place)), None)


def through_adb(port: int, timeout: float) -> socket.socket:
    """A connection to the phone's end of `adb forward`, on this computer's `port`."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    system.prompt(sock)
    return sock


SERVER_CHECK_S = 10.0  # whether adb's server is there, asked at most this often
_server_checked = -SERVER_CHECK_S


def keep_server(binary: str):
    """adb's server, kept in a systemd scope of its own. Any adb call starts one when there's none,
    but as a process of whoever called, and systemd ends an app's processes with it: the sync
    restarted, or Handset closed, would take the server along, and every phone's Wi-Fi link with it
    (a new server doesn't dial them again). Not for a stand-in adb (HANDSET_ADB)."""
    global _server_checked
    now = time.monotonic()
    if os.environ.get("HANDSET_ADB") or now - _server_checked < SERVER_CHECK_S:
        return
    _server_checked = now
    try:
        port = int(os.environ.get("ANDROID_ADB_SERVER_PORT") or 5037)
    except ValueError:
        port = 5037
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return  # there already
    except OSError:
        pass
    if system.NAME != "Linux":
        # On its own first, its words nowhere: a server started by a call whose words are read keeps
        # hold of where they go, and on Windows the reading would never end; and from a folder of
        # nobody's, as it holds on to that too (Handset's own couldn't be taken off).
        try:
            subprocess.run([binary, "start-server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, cwd=os.path.expanduser("~"))
        except (OSError, subprocess.SubprocessError) as error:
            debug("adb's server didn't start:", error)
        return
    runner = shutil.which("systemd-run")
    if not runner:
        return  # the next adb call starts it, as ever
    try:
        subprocess.run([runner, "--user", "--scope", "--quiet", "--collect",
                        "--description=adb's server (started by Handset)", binary, "start-server"],
                       capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as error:
        debug("adb's server wasn't started in a scope of its own:", error)


def adb_command(serial: str | None, *args: str) -> list[str]:
    binary = adb_binary()
    if not binary:
        raise FileNotFoundError("adb isn't installed")
    keep_server(binary)
    return [binary] + (["-s", serial] if serial else []) + list(args)


def adb(serial: str | None, *args: str, timeout: float = 10) -> str:
    """One adb command's output; raises OSError or subprocess.SubprocessError when it fails."""
    result = subprocess.run(adb_command(serial, *args), capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise subprocess.SubprocessError(result.stderr.decode(errors="replace").strip() or "adb failed")
    return result.stdout.decode(errors="replace")


def shell(serial: str, command: str, timeout: float = 10) -> str:
    return adb(serial, "shell", command, timeout=timeout)


def parse_devices(text: str) -> list[str]:
    """The serials `adb devices` lists as ready, leaving out offline and unauthorized ones."""
    serials = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def find_serial(phone_id: str, address: str | None = None, port: int | None = None) -> str | None:
    """The adb serial of the phone Ada's service calls `phone_id`, by cable or over Wi-Fi, from
    one look at everything adb has. By cable the serial is the id, and it's taken first; over
    Wi-Fi adb lists the phone by address, or by the name wireless debugging gives it (which
    holds the id). Failing those, every other phone is asked its serial number, all at once.
    Where it's found on Wi-Fi is remembered (adbwifi), to connect it again there."""
    serial = _find_serial(phone_id, address, port)
    at = re.fullmatch(r"(\d+\.\d+\.\d+\.\d+):(\d+)", serial or "")
    if at:
        from . import adbwifi

        adbwifi.remember(phone_id, at[1], int(at[2]))
    return serial


def _find_serial(phone_id: str, address: str | None, port: int | None) -> str | None:
    try:
        serials = parse_devices(adb(None, "devices", timeout=5))
    except (OSError, subprocess.SubprocessError):
        return None
    if phone_id in serials:
        return phone_id
    if address and f"{address}:{port or 5555}" in serials:
        return f"{address}:{port or 5555}"
    named = [serial for serial in serials if serial.startswith(f"adb-{phone_id}-")]
    if named:
        return named[0]

    def number(serial: str) -> str | None:
        try:
            return shell(serial, "getprop ro.serialno", timeout=5).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    if not serials:
        return None
    pool = ThreadPoolExecutor(max_workers=len(serials))
    try:
        asked = {pool.submit(number, serial): serial for serial in serials}
        return next((asked[done] for done in as_completed(asked) if done.result() == phone_id), None)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def parse_density(text: str) -> int | None:
    """The screen's density from `wm density`: the one set over it, if one is."""
    found = re.search(r"Override density:\s*(\d+)", text) or re.search(r"Physical density:\s*(\d+)", text)
    return int(found[1]) if found else None


def scrcpy_size(screen: tuple[int, int], edge: int) -> tuple[int, int]:
    """The size of scrcpy's video of a screen this big, its longest edge at most `edge` (0: as it
    is): its other edge in proportion, then both to multiples of 8 as scrcpy's server rounds them
    (Size.limit, then round8). The server takes positions only in its video's size."""
    width, height = screen
    portrait = height > width
    major, minor = (height, width) if portrait else (width, height)
    if edge and major > edge:
        major, minor = edge, edge * minor // major
    if major % 8 or minor % 8:
        major, minor = major & ~7, min((minor + 4) & ~7, major & ~7)
    return (minor, major) if portrait else (major, minor)


def parse_wm_size(text: str) -> tuple[int, int] | None:
    """The screen's upright size from `wm size` ("Physical size: 1080x2400")."""
    match = re.search(r"Physical size:\s*(\d+)\s*x\s*(\d+)", text)
    return (int(match[1]), int(match[2])) if match else None


_ROTATIONS = {"0": 0, "1": 90, "2": 180, "3": 270, "90": 90, "180": 180, "270": 270}


def parse_rotation(text: str) -> int | None:
    """The built-in screen's rotation in degrees, from the input system's viewport line
    (`dumpsys input`: "Viewport INTERNAL: … orientation=1 …", or "orientation=ROTATION_90")."""
    for line in text.splitlines():
        if "Viewport INTERNAL" in line:
            match = re.search(r"orientation=(?:ROTATION_)?(\d+)", line)
            if match and match[1] in _ROTATIONS:
                return _ROTATIONS[match[1]]
    return None


def parse_locked(text: str) -> bool | None:
    """Whether the lock screen shows, from `dumpsys window` ("isKeyguardShowing=true")."""
    match = re.search(r"isKeyguardShowing=(true|false)", text)
    return match[1] == "true" if match else None


def parse_awake(text: str) -> bool | None:
    """Whether the screen is on, from `dumpsys power` ("mWakefulness=Awake"). Asleep and Dozing
    are off (a dozing phone shows at most its clock, and sends no picture); Dreaming is a screen
    saver, on."""
    match = re.search(r"mWakefulness=(\w+)", text)
    if not match:
        return None
    return match[1] in ("Awake", "Dreaming")


def shown_size(natural: tuple[int, int], rotation: int) -> tuple[int, int]:
    """The screen's size as it shows now, turned `rotation` degrees from upright."""
    w, h = natural
    return (h, w) if rotation in (90, 270) else (w, h)


def to_natural(x: int, y: int, natural: tuple[int, int], rotation: int) -> tuple[int, int]:
    """A point on the screen as it shows now, in the upright screen's pixels, which is how a
    touchscreen counts (Android turns its touches with the screen)."""
    w, h = natural
    if rotation == 90:
        return w - 1 - y, x
    if rotation == 180:
        return w - 1 - x, h - 1 - y
    if rotation == 270:
        return y, h - 1 - x
    return x, y


def even_size(natural: tuple[int, int], rotation: int, edge: int = MAX_EDGE) -> tuple[int, int]:
    """The video size for screenrecord: the screen as it shows, its longest edge at most `edge`
    (0: its own size), both sides even (encoders refuse odd ones)."""
    w, h = shown_size(natural, rotation)
    scale = min(1.0, edge / max(w, h)) if edge else 1.0
    return max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)


# ---- Touches -------------------------------------------------------------------------------

# uinput hands each configuration entry's type to the kernel as the ioctl's number, so a type
# its labels lack still goes through: 110 is UI_SET_PROPBIT. INPUT_PROP_DIRECT makes the device
# a touchscreen; without it Android takes it for a touchpad and shows a pointer.
UI_SET_PROPBIT = 110
INPUT_PROP_DIRECT = 1
# pid.codes' test vendor and product: no device file on the phone matches them.
TOUCH_VID, TOUCH_PID = 0x1209, 0x0001
TOUCH_NAME = "Handset touch"


def _axis(code: str, maximum: int) -> dict:
    return {"code": code, "info": {"value": 0, "minimum": 0, "maximum": maximum,
                                   "fuzz": 0, "flat": 0, "resolution": 0}}


def touch_device(natural: tuple[int, int]) -> dict:
    """uinput's "register" for a one-finger touchscreen the size of the upright screen."""
    w, h = natural
    return {
        "id": 1, "command": "register", "name": TOUCH_NAME, "vid": TOUCH_VID, "pid": TOUCH_PID,
        "bus": "usb",
        "configuration": [
            {"type": "UI_SET_EVBIT", "data": ["EV_KEY", "EV_ABS"]},
            {"type": "UI_SET_KEYBIT", "data": ["BTN_TOUCH"]},
            {"type": "UI_SET_ABSBIT", "data": ["ABS_MT_SLOT", "ABS_MT_TRACKING_ID",
                                               "ABS_MT_POSITION_X", "ABS_MT_POSITION_Y"]},
            {"type": UI_SET_PROPBIT, "data": [INPUT_PROP_DIRECT]},
        ],
        "abs_info": [_axis("ABS_MT_SLOT", 9), _axis("ABS_MT_TRACKING_ID", 65535),
                     _axis("ABS_MT_POSITION_X", w - 1), _axis("ABS_MT_POSITION_Y", h - 1)],
    }


def down_events(tracking: int, x: int, y: int) -> list:
    return ["EV_ABS", "ABS_MT_SLOT", 0, "EV_ABS", "ABS_MT_TRACKING_ID", tracking,
            "EV_ABS", "ABS_MT_POSITION_X", x, "EV_ABS", "ABS_MT_POSITION_Y", y,
            "EV_KEY", "BTN_TOUCH", 1, "EV_SYN", "SYN_REPORT", 0]


def move_events(x: int, y: int) -> list:
    return ["EV_ABS", "ABS_MT_SLOT", 0, "EV_ABS", "ABS_MT_POSITION_X", x, "EV_ABS", "ABS_MT_POSITION_Y", y,
            "EV_SYN", "SYN_REPORT", 0]


def up_events() -> list:
    return ["EV_ABS", "ABS_MT_SLOT", 0, "EV_ABS", "ABS_MT_TRACKING_ID", -1, "EV_KEY", "BTN_TOUCH", 0,
            "EV_SYN", "SYN_REPORT", 0]


def fingers_events(points: list[tuple[int, int]], had: int, tracking: int) -> list:
    """Several fingers at once (a pinch): the first len(points) slots down or moved to the points
    (new ones tracked from `tracking` up), the ones after them up to `had` lifted."""
    events = []
    for slot, (x, y) in enumerate(points):
        events += ["EV_ABS", "ABS_MT_SLOT", slot]
        if slot >= had:
            events += ["EV_ABS", "ABS_MT_TRACKING_ID", (tracking + slot) % 65536]
        events += ["EV_ABS", "ABS_MT_POSITION_X", x, "EV_ABS", "ABS_MT_POSITION_Y", y]
    for slot in range(len(points), had):
        events += ["EV_ABS", "ABS_MT_SLOT", slot, "EV_ABS", "ABS_MT_TRACKING_ID", -1]
    events += ["EV_ABS", "ABS_MT_SLOT", 0, "EV_KEY", "BTN_TOUCH", 1 if points else 0, "EV_SYN", "SYN_REPORT", 0]
    return events


class Touch:
    """A virtual touchscreen on the phone, made with Android's own `uinput` tool over adb and kept
    while Handset shows the phone; it goes when its uinput ends. Positions are the upright
    screen's pixels. `on_ready()` once the phone has it; `on_failed()` if it can't be made."""

    READY_AFTER_SYNC_S = 0.4  # uinput answers before Android has added the device
    GIVE_UP_S = 8.0

    def __init__(self, serial: str, natural: tuple[int, int], on_ready: Callable[[], None],
                 on_failed: Callable[[], None]):
        self.serial = serial
        self.natural = natural
        self.on_ready = on_ready
        self.on_failed = on_failed
        self.process: subprocess.Popen | None = None
        self.ready = False
        self.ended = False
        self.tracking = 0
        self.held = 0  # fingers down at once (a pinch)
        self.lock = threading.Lock()

    def start(self):
        try:
            self.process = subprocess.Popen(adb_command(self.serial, "shell", "-T", "uinput", "-"),
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=TOOL_ERRORS)
        except OSError:
            GLib.idle_add(self._failed)
            return
        self._send(touch_device(self.natural))
        self._send({"id": 1, "command": "sync", "syncToken": "handset-ready"})
        threading.Thread(target=self._listen, daemon=True).start()
        threading.Thread(target=self._deadline, daemon=True).start()

    def stop(self):
        self.ended = True
        process, self.process = self.process, None
        if process:
            try:
                process.stdin.close()  # uinput takes its device away at the end of its input
            except OSError:
                pass
            try:
                process.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                process.kill()

    def down(self, x: int, y: int):
        self.tracking = (self.tracking + 1) % 65536
        self._inject(down_events(self.tracking, x, y))

    def move(self, x: int, y: int):
        self._inject(move_events(x, y))

    def up(self):
        self._inject(up_events())

    def fingers(self, points: list[tuple[int, int]]):
        """Several fingers on the screen at once (none: all up)."""
        had = self.held
        if not had and points:
            self.tracking = (self.tracking + 2) % 65536
        self._inject(fingers_events(points, had, self.tracking))
        self.held = len(points)

    def _inject(self, events: list):
        if self.ready:
            self._send({"id": 1, "command": "inject", "events": events})

    def _send(self, command: dict):
        with self.lock:
            if not self.process or not self.process.stdin:
                return
            try:
                self.process.stdin.write((json.dumps(command) + "\n").encode())
                self.process.stdin.flush()
            except OSError:
                pass

    def _listen(self):
        process = self.process
        for line in iter(process.stdout.readline, b""):
            debug("uinput says", line.decode(errors="replace").strip())
            if b"handset-ready" in line and not self.ready:
                time.sleep(self.READY_AFTER_SYNC_S)
                GLib.idle_add(self._became_ready)
        if not self.ended:
            GLib.idle_add(self._failed)

    def _deadline(self):
        time.sleep(self.GIVE_UP_S)
        if not self.ready and not self.ended:
            # No answer to the sync, yet uinput still runs: some versions name it differently.
            if self.process and self.process.poll() is None:
                GLib.idle_add(self._became_ready)

    def _became_ready(self):
        if not self.ready and not self.ended:
            debug("virtual touchscreen ready", self.natural)
            self.ready = True
            self.on_ready()
        return GLib.SOURCE_REMOVE

    def _failed(self):
        self.ready = False
        if not self.ended:
            debug("virtual touchscreen failed")
            self.ended = True
            self.on_failed()
        return GLib.SOURCE_REMOVE


# ---- Keys, text and taps by command -------------------------------------------------------

KEYS = {
    "back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "recents": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER", "delete": "KEYCODE_DEL", "forward_delete": "KEYCODE_FORWARD_DEL",
    "tab": "KEYCODE_TAB", "escape": "KEYCODE_ESCAPE", "space": "KEYCODE_SPACE",
    "up": "KEYCODE_DPAD_UP", "down": "KEYCODE_DPAD_DOWN", "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT", "move_home": "KEYCODE_MOVE_HOME", "move_end": "KEYCODE_MOVE_END",
    "volume_up": "KEYCODE_VOLUME_UP", "volume_down": "KEYCODE_VOLUME_DOWN",
    "power": "KEYCODE_POWER", "wake": "KEYCODE_WAKEUP",
}


def key_command(name: str) -> str | None:
    if name == "notifications":
        return "cmd statusbar expand-notifications"
    if name == "quick_settings":
        return "cmd statusbar expand-settings"
    code = KEYS.get(name)
    return f"input keyevent {code}" if code else None


def text_command(text: str) -> tuple[str | None, int]:
    """`input text` for what it can type (plain ASCII: it has no way to type other characters),
    and how many characters were left out."""
    kept = "".join(c for c in text if 32 <= ord(c) < 127)
    if not kept:
        return None, len(text)
    # input text reads %s as a space; the device's shell gets it single-quoted.
    words = kept.replace("%", "").replace(" ", "%s")
    quoted = "'" + words.replace("'", "'\\''") + "'"
    return f"input text {quoted}", len(text) - len(kept)


def gesture_command(gesture: Gesture) -> str:
    """A gesture as `input` does it, in the screen's pixels as it shows now."""
    x, y = gesture.start
    if gesture.kind == "tap":
        return f"input tap {x} {y}"
    if gesture.kind == "press":
        return f"input swipe {x} {y} {x} {y} {max(gesture.ms, 600)}"
    ex, ey = gesture.end
    return f"input swipe {x} {y} {ex} {ey} {gesture.ms}"


class Commands:
    """Shell commands for the phone, one at a time and in order, off the main thread."""

    def __init__(self, serial: str):
        self.serial = serial
        self.queue: Queue[str | None] = Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def run(self, command: str | None):
        if command:
            self.queue.put(command)

    def stop(self):
        self.queue.put(None)

    def _work(self):
        while (command := self.queue.get()) is not None:
            try:
                shell(self.serial, command, timeout=15)
            except (OSError, subprocess.SubprocessError) as error:
                debug("command failed:", command, error)


# ---- Video ---------------------------------------------------------------------------------

def own_scrcpy_server() -> str:
    data = system.data_dir()
    return os.path.join(data, "handset", f"scrcpy-server-v{SCRCPY_VERSION}")


def scrcpy_server() -> tuple[str, str] | None:
    """The scrcpy server to send the phone and its version, which it insists on hearing back:
    Handset's own copy, else the scrcpy package's when it's the same version (its stream and
    options change between versions)."""
    # (its own copy where install.sh puts it, or in Handset's package on macOS and Windows)
    for own in (own_scrcpy_server(), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                  "data", f"scrcpy-server-v{SCRCPY_VERSION}")):
        if os.path.exists(own):
            return own, SCRCPY_VERSION
    if not os.path.exists(SCRCPY_SERVER):
        return None
    version = package_version("scrcpy")
    return (SCRCPY_SERVER, version) if version == SCRCPY_VERSION else None


def push_scrcpy_server(serial: str):
    """scrcpy's server onto the phone; raises OSError or subprocess.SubprocessError when it can't."""
    found = scrcpy_server()
    if not found:
        raise FileNotFoundError("scrcpy's server isn't on this computer")
    adb(serial, "push", found[0], PHONE_SERVER, timeout=30)


def scrcpy_version() -> str | None:
    found = scrcpy_server()
    return found[1] if found else None


def package_version(package: str) -> str | None:
    """An installed package's version ("3.3.4"), whichever package manager installed it."""
    for asked in (["dpkg-query", "-W", "-f=${Version}", package], ["rpm", "-q", "--qf", "%{VERSION}", package],
                  ["pacman", "-Q", package]):
        if not shutil.which(asked[0]):
            continue
        try:
            result = subprocess.run(asked, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"(?:^|[\s:])(\d+(?:\.\d+)+)", result.stdout.decode()) if result.returncode == 0 else None
        if match:
            return match[1]
    return None


def read_exactly(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("the phone's video ended")
        data += chunk
    return data


# scrcpy's stream (its server's send_stream_meta and send_frame_meta): the codec's id (4 bytes),
# then 12-byte headers. A session's, bit 63 set (flags, width, height: u32 each), comes before
# the first picture and each time the picture starts afresh (the phone turned, a screen
# resized); a packet's (its time and flags, u64; its size, u32) comes before each packet.
PACKET_SESSION, PACKET_CONFIG, PACKET_KEY = 1 << 63, 1 << 62, 1 << 61
H264 = 0x68323634  # "h264"
STREAM = "send_stream_meta=true send_frame_meta=true"  # the server options that make it


def read_codec(sock: socket.socket) -> int:
    """The stream's codec id (H264, OPUS…), first on its socket."""
    return struct.unpack(">I", read_exactly(sock, 4))[0]


def stream(sock: socket.socket):
    """scrcpy's stream after its codec id: (None, (width, height)) for each session, (packet,
    flags) for each packet; ConnectionError when it ends."""
    while True:
        header = read_exactly(sock, 12)
        if header[0] & 0x80:
            _flags, width, height = struct.unpack(">III", header)
            yield None, (width, height)
        else:
            flags, size = struct.unpack(">QI", header)
            yield read_exactly(sock, size), flags


class Video:
    """The phone's screen as live video: H.264 from the phone, decoded here, every frame handed to
    `on_frame(texture)` on GLib's main loop (a slow window just gets the newest). `on_ended(why)`
    when it stops for good. scrcpy's server when the scrcpy package is installed; otherwise
    Android's screenrecord, started again on its own when it ends or the screen turns."""

    def __init__(self, serial: str, natural: tuple[int, int], rotation: int,
                 on_frame: Callable[[object], None], on_ended: Callable[[str], None]):
        self.serial = serial
        self.natural = natural
        self.rotation = rotation
        self.on_frame = on_frame
        self.on_ended = on_ended
        self.version = scrcpy_version()
        self.kind = "scrcpy" if self.version else "screenrecord"
        self.decoder = _decoder("h264", on_frame, self._decoder_broken)
        self.process: subprocess.Popen | None = None
        self.sock: socket.socket | None = None
        self.control: socket.socket | None = None  # scrcpy's control socket: scrolling goes through it
        self.scroller = Scroller(420)
        self.forward_port: int | None = None
        self.edge = MAX_EDGE  # the video's longest edge (0: the screen's own size)
        self.stream_size: tuple[int, int] | None = None  # scrcpy's video's, as its stream last said
        self.fps = FRAME_RATE
        self.stopped = False
        self.session = 0  # each start of the phone's side; a stale reader stops quietly
        self.time_limit = True  # screenrecord's "--time-limit 0"; older Androids refuse it

    def start(self):
        self.decoder.whole = self.kind == "scrcpy"  # (screenrecord's come as the pipe cuts them)
        if not self.decoder.start():
            GLib.idle_add(self.on_ended, system.missing("Install gstreamer1.0-libav to show the phone's screen."))
            return
        self._start_phone()

    def stop(self):
        self.stopped = True
        self._stop_phone()
        self.decoder.stop()

    def _decoder_broken(self):
        if not self.stopped:
            self._stop_phone()
            self._start_phone()

    def turned(self, rotation: int):
        """The screen turned. screenrecord keeps its first size, so it starts again in the new
        one; scrcpy's server follows by itself."""
        if rotation == self.rotation:
            return
        self.rotation = rotation
        if self.kind == "screenrecord" and not self.stopped:
            self._stop_phone()
            self._start_phone()

    def _start_phone(self):
        self.session += 1
        target = self._scrcpy if self.kind == "scrcpy" else self._screenrecord
        debug("video from", self.kind, "rotation", self.rotation)
        threading.Thread(target=target, args=(self.session,), daemon=True).start()

    def _stop_phone(self):
        self.session += 1
        process, self.process = self.process, None
        if process and process.poll() is None:
            process.kill()
        for sock in (self.sock, self.control):
            if sock:
                sock.close()
        self.sock = self.control = None
        port, self.forward_port = self.forward_port, None
        if port:
            try:
                adb(self.serial, "forward", "--remove", f"tcp:{port}", timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass

    def _push(self, data: bytes):
        self.decoder.push(data)

    def _screenrecord(self, session: int):
        w, h = even_size(self.natural, self.rotation, self.edge)
        limit = "--time-limit 0 " if self.time_limit else ""
        command = adb_command(self.serial, "exec-out",
                              f"screenrecord --output-format=h264 {limit}--size {w}x{h} "
                              f"--bit-rate {bit_rate(self.serial)} -")
        started = time.monotonic()
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=TOOL_ERRORS)
        except OSError as error:
            GLib.idle_add(self._ended, session, str(error))
            return
        self.process = process
        received = 0
        while session == self.session:
            chunk = process.stdout.read1(65536)
            if not chunk:
                break
            received += len(chunk)
            self._push(chunk)
        process.wait()
        if session != self.session:
            return
        if received == 0 and self.time_limit and time.monotonic() - started < 5:
            self.time_limit = False  # an Android older than 14: the three-minute limit it is
            GLib.idle_add(self._again, session)
        elif time.monotonic() - started > 5:
            GLib.idle_add(self._again, session)  # its time ran out, or it was interrupted
        else:
            GLib.idle_add(self._ended, session, "The phone's screen recorder stopped.")

    def _scrcpy(self, session: int):
        scid = f"{secrets.randbits(31):08x}"
        try:
            push_scrcpy_server(self.serial)
            port = int(adb(self.serial, "forward", "tcp:0", f"localabstract:scrcpy_{scid}").strip())
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            GLib.idle_add(self._fall_back, session, str(error))
            return
        self.forward_port = port
        options = (f"scid={scid} log_level=warn tunnel_forward=true audio=false control=true power_on=false "
                   f"clipboard_autosync=false cleanup=false send_device_meta=false {STREAM} "
                   "send_dummy_byte=true min_size_alignment=8 "
                   f"video_codec=h264 max_size={self.edge} "
                   f"video_bit_rate={bit_rate(self.serial)} max_fps={self.fps}")
        command = adb_command(self.serial, "shell",
                              f"CLASSPATH={PHONE_SERVER} app_process / com.genymobile.scrcpy.Server "
                              f"{self.version} {options}")
        try:
            self.process = subprocess.Popen(command, stdout=TOOL_ERRORS, stderr=TOOL_ERRORS)
        except OSError as error:
            GLib.idle_add(self._fall_back, session, str(error))
            return
        # The server listens a moment after it starts: until then adb's forward closes at once,
        # before the byte the server sends first.
        sock = None
        for _ in range(60):
            if session != self.session or (self.process and self.process.poll() is not None):
                break
            try:
                sock = through_adb(port, timeout=2)
                if sock.recv(1):
                    break
            except OSError:
                pass
            if sock:
                sock.close()
                sock = None
            time.sleep(0.1)
        if not sock:
            if session == self.session:
                GLib.idle_add(self._fall_back, session, "scrcpy's server didn't answer")
            return
        self.sock = sock
        try:
            # Its control socket next (the server sends no picture before it's there); only
            # scrolls go through it, touches having the virtual touchscreen.
            self.control = through_adb(port, timeout=5)
        except OSError as error:
            sock.close()
            if session == self.session:
                GLib.idle_add(self._fall_back, session, f"scrcpy's control didn't connect ({error})")
            return
        try:
            sock.settimeout(None)
            codec = read_codec(sock)
            if codec != H264:
                raise ConnectionError("the phone can't send H.264 video")
            for packet, said in stream(sock):
                if session != self.session:
                    break
                if packet is None:
                    debug("scrcpy video", said)
                    self.stream_size = said
                else:
                    self._push(packet)
        except OSError:
            pass
        if session == self.session:
            GLib.idle_add(self._ended, session, "The phone's video stopped.")

    def scroll(self, x: int, y: int, right: float, down: float) -> bool:
        """What's under (x, y) of the screen as it shows scrolled by `right` and `down` of its
        pixels, as a mouse wheel does; False with no control socket (screenrecord's video)."""
        control = self.control
        if control is None:
            return False
        screen = shown_size(self.natural, self.rotation)
        size = scrcpy_size(screen, self.edge)
        if self.stream_size and (self.stream_size[0] > self.stream_size[1]) == (size[0] > size[1]):
            size = self.stream_size  # the server's own (it takes positions only in its video's size)
        at = (min(int(x * size[0] / screen[0]), size[0] - 1), min(int(y * size[1] / screen[1]), size[1] - 1))
        message = self.scroller.message(*at, size, right, down)
        try:
            if message:
                control.sendall(message)
        except OSError:
            return False
        return True

    def _again(self, session: int):
        if session == self.session and not self.stopped:
            self._stop_phone()
            self._start_phone()
        return GLib.SOURCE_REMOVE

    def _fall_back(self, session: int, why: str):
        """scrcpy's server didn't start: screenrecord instead."""
        debug("scrcpy didn't start:", why)
        if session == self.session and not self.stopped:
            self._stop_phone()
            self.kind = "screenrecord"
            self._start_phone()
        return GLib.SOURCE_REMOVE

    def _ended(self, session: int, why: str):
        debug("video ended:", why)
        if session == self.session and not self.stopped:
            self.on_ended(why)
        return GLib.SOURCE_REMOVE

# ---- The phone as a whole ------------------------------------------------------------------

@dataclass
class Link:
    """What Handset found out opening the phone."""

    serial: str
    natural: tuple[int, int]
    rotation: int
    awake: bool = True
    density: int = 420  # dots per inch, as Android lays out by


def open_link(phone_id: str, address: str | None, port: int | None) -> Link | str:
    """Find the phone on adb and its screen's size and rotation (slow: run it off the main
    loop). A Link, or why it can't be reached, in words."""
    if not adb_binary():
        return "adb isn't installed."
    serial = find_serial(phone_id, address, port)
    if not serial:
        return "Plug it in, or connect it over Wi-Fi (Settings › Phones)."
    try:
        sizes = shell(serial, "wm size; wm density", timeout=8)
        state = shell(serial, SCREEN_STATE, timeout=8)
    except (OSError, subprocess.SubprocessError) as error:
        return f"The phone didn't answer: {error}"
    natural = parse_wm_size(sizes) or (1080, 2400)
    rotation = parse_rotation(state) or 0
    awake = parse_awake(state) is not False
    debug("phone", serial, "screen", natural, "rotation", rotation, "on" if awake else "off")
    return Link(serial, natural, rotation, awake, parse_density(sizes) or 420)


class Android:
    """One Android phone in the window: its video, its touchscreen, its keys. Positions are the
    screen's pixels as it shows now (`shown`). `on_frame(texture)`, `on_turned()` (the shown
    size changed), `on_touch(live)` (whether touches go through the virtual touchscreen),
    `on_awake(on)` (the screen went on or off) and `on_ended(why)` run on GLib's main loop."""

    def __init__(self, link: Link, on_frame, on_turned, on_touch, on_ended, on_awake=None,
                 edge: int | None = None, fps: int = FRAME_RATE):
        self.link = link
        self.on_turned = on_turned
        self.on_touch = on_touch
        self.on_awake = on_awake
        self.rotation = link.rotation
        self.awake = link.awake
        self.woken_at = 0.0
        self.locked = False  # the lock screen shows (its PIN pad is hidden from screen sharing)
        self.on_frame = on_frame
        self.turn_seen = 0.0
        self.video = Video(link.serial, link.natural, link.rotation, self._frame, on_ended)
        self.video.scroller = Scroller(link.density)
        self.video.edge = MAX_EDGE if edge is None else edge
        self.video.fps = fps
        self.touch = Touch(link.serial, link.natural, self._touch_ready, self._touch_failed)
        self.commands = Commands(link.serial)
        self.live_touch = False
        self.pressed = False
        self.stopped = False

    @property
    def shown(self) -> tuple[int, int]:
        return shown_size(self.link.natural, self.rotation)

    def start(self):
        # Opening the phone in the window is wanting to see it: an asleep screen sends no picture.
        if not self.awake:
            self.wake()
        self.video.start()
        self.touch.start()
        threading.Thread(target=self._watch_screen, daemon=True).start()

    def wake(self):
        """Wakes the screen, and counts it awake straight away, so the next press is a touch."""
        self.commands.run("input keyevent KEYCODE_WAKEUP")
        self.woken_at = time.monotonic()
        ScreenNews.nudge(self.link.serial)  # whether it did is looked at
        if not self.awake:
            self._awake_changed(True)

    def _frame(self, texture):
        """A picture the other way round from the screen as it was: it turned, so it's looked at."""
        width, height = self.shown
        if ((texture.get_width() > texture.get_height()) != (width > height)
                and time.monotonic() - self.turn_seen > SETTLE_S):
            self.turn_seen = time.monotonic()
            ScreenNews.nudge(self.link.serial)
        self.on_frame(texture)

    def show_at(self, width: int, height: int):
        """The screen shows this big in the window (the monitor's pixels)."""
        self.video.decoder.show_at(width, height)

    def scroll(self, x: int, y: int, right: float, down: float) -> bool:
        """What's under (x, y) scrolled by `right` and `down` of the screen's pixels, as a mouse
        wheel scrolls it: no finger on the glass, so nothing pressed, held or flung. False when
        it can't be (screenrecord's video), and a finger has to."""
        return self.video.scroll(x, y, right, down)

    def stop(self):
        self.stopped = True
        ScreenNews.nudge(self.link.serial)  # its look at the screen ends now, not at its next
        if self.pressed:
            self.release()
        self.video.stop()
        self.touch.stop()
        self.commands.stop()

    # A finger on the glass, live: down, moves, up.
    def press(self, x: int, y: int):
        if self.live_touch:
            self.pressed = True
            self.touch.down(*to_natural(x, y, self.link.natural, self.rotation))

    def drag(self, x: int, y: int):
        if self.live_touch and self.pressed:
            self.touch.move(*to_natural(x, y, self.link.natural, self.rotation))

    def release(self):
        if self.pressed:
            self.pressed = False
            self.touch.up()

    def fingers(self, points: list[tuple[int, int]]):
        """Several fingers at once, as the screen shows (a pinch); none: all up."""
        if self.live_touch:
            self.touch.fingers([to_natural(x, y, self.link.natural, self.rotation) for x, y in points])

    def gesture(self, gesture: Gesture):
        """A whole gesture at once (a scroll, or anything when there's no live touch)."""
        if not self.live_touch:
            self.commands.run(gesture_command(gesture))
        elif gesture.kind == "swipe":
            threading.Thread(target=self._swipe, args=(gesture,), daemon=True).start()
        else:
            self.press(*gesture.start)
            GLib.timeout_add(max(gesture.ms, 40), self._lift)

    def key(self, name: str):
        self.commands.run(key_command(name))

    def shortcut(self, letter: str, shift: bool = False):
        """Ctrl(+Shift)+letter, in order with what was typed."""
        self.commands.run(combo_command(letter, shift))

    def type(self, text: str) -> int:
        """Types `text`; answers how many characters it couldn't."""
        command, left_out = text_command(text)
        self.commands.run(command)
        return left_out

    def _lift(self):
        self.release()
        return GLib.SOURCE_REMOVE

    def _swipe(self, gesture: Gesture):
        (x0, y0), (x1, y1) = gesture.start, gesture.end
        steps = max(4, gesture.ms // 16)
        natural, rotation = self.link.natural, self.rotation
        self.touch.down(*to_natural(x0, y0, natural, rotation))
        for i in range(1, steps + 1):
            time.sleep(gesture.ms / 1000 / steps)
            x, y = x0 + (x1 - x0) * i // steps, y0 + (y1 - y0) * i // steps
            self.touch.move(*to_natural(x, y, natural, rotation))
        self.touch.up()

    def _touch_ready(self):
        self.live_touch = True
        self.on_touch(True)

    def _touch_failed(self):
        self.live_touch = False
        self.pressed = False
        self.on_touch(False)

    def _watch_screen(self):
        follow_screen(self, self._looked)

    def _looked(self, state: str) -> bool:
        rotation, awake = parse_rotation(state), parse_awake(state)
        locked = parse_locked(state)
        if locked is not None:
            self.locked = locked
        if rotation is not None and rotation != self.rotation:
            GLib.idle_add(self._turned, rotation)
        if awake is False and time.monotonic() - self.woken_at < WAKING_S:
            return True  # still waking: looked at again soon
        if awake is not None and awake != self.awake:
            GLib.idle_add(self._awake_changed, awake)
        return False

    def _awake_changed(self, awake: bool):
        if awake != self.awake and not self.stopped:
            debug("screen", "on" if awake else "off")
            self.awake = awake
            if not awake and self.pressed:
                self.release()
            if self.on_awake:
                self.on_awake(awake)
        return GLib.SOURCE_REMOVE

    def _turned(self, rotation: int):
        debug("screen turned to", rotation)
        if self.pressed:
            self.release()
        self.rotation = rotation
        self.video.turned(rotation)
        self.on_turned()
        return GLib.SOURCE_REMOVE


# ---- One app on a screen of its own -----------------------------------------------------------

def parse_app_list(text: str) -> list[tuple[str, str]]:
    """(name, package) for each app scrcpy's server lists (`list_apps=true`): after "List of
    apps:", a line per app, " * " (the system's) or " - " (the person's), the name padded to 30
    and the package; a name that long puts the package on the next line."""
    apps, waiting = [], None
    lines = text.splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if "List of apps:" in line), len(lines))
    for line in lines[start:]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped[:2] in ("* ", "- "):
            rest = stripped[2:].rstrip()
            name, _, package = rest.rpartition(" ")
            if name.strip() and re.fullmatch(r"[A-Za-z][\w.]*\.[\w.]+", package):
                apps.append((name.strip(), package))
                waiting = None
            else:
                waiting = rest.strip()
        elif waiting and re.fullmatch(r"[A-Za-z][\w.]*\.[\w.]+", stripped):
            apps.append((waiting, stripped))
            waiting = None
    return apps


def parse_drawer(text: str) -> set[str]:
    """The packages in `cmd package query-activities --brief --components` lines (pkg/activity)."""
    return {line.strip().split("/", 1)[0] for line in text.splitlines() if "/" in line}


def drawer(serial: str) -> set[str] | None:
    """The packages the phone's app drawer shows (a launcher activity each); None: not known."""
    try:
        found = parse_drawer(shell(serial, "cmd package query-activities --brief --components "
                                           "-a android.intent.action.MAIN -c android.intent.category.LAUNCHER",
                                   timeout=15))
    except (OSError, subprocess.SubprocessError):
        return None
    return found or None


def list_apps(serial: str) -> list[tuple[str, str]] | str:
    """The phone's apps as its app drawer has them, (name, package) by name; or why not, in
    words. Through scrcpy's server, which asks the phone for each app's name; the system's parts
    that open but have no place in the drawer (accessibility tools, say) are left out."""
    version = scrcpy_version()
    if not version:
        return "Run Handset's install.sh (it fetches scrcpy's server) to open the phone's apps on the desk."
    try:
        push_scrcpy_server(serial)
        text = adb(serial, "shell", f"CLASSPATH={PHONE_SERVER} app_process / com.genymobile.scrcpy.Server "
                                    f"{version} log_level=info cleanup=false list_apps=true", timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return f"The phone didn't list its apps ({error})."
    listed = parse_app_list(text)
    shown = drawer(serial)
    if shown:
        listed = [(name, package) for name, package in listed if package in shown]
    return sorted(listed, key=lambda app: app[0].casefold())


def parse_versions(text: str) -> dict[str, str]:
    """{package: versionCode} from `pm list packages --show-versioncode`."""
    found = {}
    for line in text.splitlines():
        match = re.match(r"package:(\S+) versionCode:(\d+)", line.strip())
        if match:
            found[match[1]] = match[2]
    return found


def app_versions(serial: str) -> dict[str, str]:
    """Every app's version, in one look: an icon kept from before is read again once it's changed."""
    try:
        return parse_versions(shell(serial, "pm list packages --show-versioncode", timeout=15))
    except (OSError, subprocess.SubprocessError):
        return {}


# scrcpy's control socket takes these (big-endian): keys, text, touches, an app to start, and a
# flexible display's new size.
INJECT_KEYCODE, INJECT_TEXT, INJECT_TOUCH, START_APP, RESET_VIDEO, RESIZE_DISPLAY = 0, 1, 2, 16, 17, 21
SMALLEST_DISPLAY = 320  # pixels either way: a window made smaller shows the display scaled down
DOWN, UP, MOVE = 0, 1, 2
FINGER = -2  # scrcpy's "generic finger" pointer
# Its mouse: a hover, or a press of any button but the first, reaches Android as a real mouse's
# (the first alone is a finger's). Android's button bits.
MOUSE = -1
HOVER_MOVE = 7
BUTTON_PRIMARY, BUTTON_SECONDARY, BUTTON_TERTIARY, BUTTON_BACK, BUTTON_FORWARD = 1, 2, 4, 8, 16
PINCH_POINTER = 0x100  # a pinch's fingers: pointers of their own from here
KEYCODES = {
    "back": 4, "enter": 66, "delete": 67, "forward_delete": 112, "tab": 61, "escape": 111,
    "space": 62, "up": 19, "down": 20, "left": 21, "right": 22, "move_home": 122, "move_end": 123,
    "volume_up": 24, "volume_down": 25,
}
DESKTOP_KEYS = {"home": 3, "recents": 187}  # the phone's desktop's own (Desktop view)
MOST_TEXT = 300  # bytes of text in one message


INJECT_SCROLL = 3
NOTCH_DP = 64  # how far Android scrolls a view for a mouse wheel's notch (ViewConfiguration's)


def scroll_message(x: int, y: int, size: tuple[int, int], right: float, down: float) -> bytes:
    """A mouse wheel turned at (x, y) of a video `size` big, `right` and `down` in its notches (16
    at most, as scrcpy's 16-bit fixed point carries them; up is positive to Android): Android
    scrolls whatever is under (x, y), as for a mouse."""
    def fixed(notches: float) -> int:
        return max(-32768, min(32767, round(notches / 16 * 32768)))

    width, height = size
    return struct.pack(">BiiHHhhi", INJECT_SCROLL, x, y, width, height, fixed(right), fixed(-down), 0)


class Scroller:
    """A scroll by the screen's pixels as a mouse wheel's notches (scroll_message): whole pixels
    at a time, a hair over (Android's views round what they're given, RecyclerView cuts it), what's
    left kept for the next."""

    def __init__(self, density: int):
        self.notch = NOTCH_DP * density / 160  # the screen's pixels a notch scrolls
        self.rest = [0.0, 0.0]

    def message(self, x: int, y: int, size: tuple[int, int], right: float, down: float) -> bytes | None:
        notches = []
        for axis, pixels in enumerate((right, down)):
            total = self.rest[axis] + pixels
            whole = int(total)
            self.rest[axis] = total - whole
            notches.append((whole + (0.1 if whole > 0 else -0.1)) / self.notch if whole else 0.0)
        return scroll_message(x, y, size, *notches) if any(notches) else None


def touch_message(action: int, x: int, y: int, size: tuple[int, int], pointer: int = FINGER,
                  button: int = 0, buttons: int = 0) -> bytes:
    """A finger down, moving or up at (x, y) of a video `size` big: the server drops one whose
    size isn't the video's as it is now. Several at once each have a pointer of their own. The
    mouse's (MOUSE) has the button that changed and the buttons held after it."""
    width, height = size
    pressure = 0 if action in (UP, HOVER_MOVE) else 0xFFFF
    return struct.pack(">BBqiiHHHii", INJECT_TOUCH, action, pointer, x, y, width, height, pressure, button,
                       buttons)


# Ctrl (and Shift) with a letter, as a keyboard sends them: select all, copy, cut, paste, undo and
# redo in any app's text. Android's meta state for left Ctrl, left Shift; their keys.
META_CTRL, META_SHIFT = 0x3000, 0x41
CTRL_LEFT, SHIFT_LEFT = 113, 59


def combo_messages(letter: str, shift: bool = False) -> bytes:
    """INJECT_KEYCODEs for Ctrl(+Shift)+letter: the modifiers pressed, the letter, let go."""
    code = 29 + ord(letter) - ord("a")  # KEYCODE_A is 29
    meta = META_CTRL | (META_SHIFT if shift else 0)
    keys = [(DOWN, CTRL_LEFT, META_CTRL)] + ([(DOWN, SHIFT_LEFT, meta)] if shift else [])
    keys += [(DOWN, code, meta), (UP, code, meta)]
    keys += ([(UP, SHIFT_LEFT, META_CTRL)] if shift else []) + [(UP, CTRL_LEFT, 0)]
    return b"".join(struct.pack(">BBiii", INJECT_KEYCODE, action, key, 0, state) for action, key, state in keys)


def combo_command(letter: str, shift: bool = False) -> str:
    """The same as a shell command (Android 13 and later)."""
    keys = ["KEYCODE_CTRL_LEFT"] + (["KEYCODE_SHIFT_LEFT"] if shift else []) + [f"KEYCODE_{letter.upper()}"]
    return "input keycombination " + " ".join(keys)


def resize_message(width: int, height: int) -> bytes:
    """A flexible display (scrcpy's flex_display) made `width` × `height` pixels."""
    return struct.pack(">BHH", RESIZE_DISPLAY, width, height)


def display_pixels(width: float, height: float) -> tuple[int, int]:
    """A display's size for room this many pixels: no smaller than SMALLEST_DISPLAY, in
    multiples of 8 (as video encoders take), within what one message carries."""
    def side(n: float) -> int:
        return min(max(int(n), SMALLEST_DISPLAY), 0xFFF8) // 8 * 8

    return side(width), side(height)


def key_messages(code: int) -> bytes:
    return b"".join(struct.pack(">BBiii", INJECT_KEYCODE, action, code, 0, 0) for action in (DOWN, UP))


def text_messages(text: str) -> bytes:
    """Text in pieces the server takes, never splitting a character."""
    out, piece = b"", b""
    for char in text:
        data = char.encode()
        if len(piece) + len(data) > MOST_TEXT:
            out += struct.pack(">BI", INJECT_TEXT, len(piece)) + piece
            piece = b""
        piece += data
    if piece:
        out += struct.pack(">BI", INJECT_TEXT, len(piece)) + piece
    return out


def start_app_message(package: str) -> bytes:
    name = package.encode()[:255]
    return struct.pack(">BB", START_APP, len(name)) + name


# The server's word on the display it made: "New display: 1080x2400/425 (id=121)".
DISPLAY_MADE = re.compile(r"New display: .*\(id=(\d+)\)")


def display_size(natural: tuple[int, int]) -> tuple[int, int]:
    """An app's own screen: the phone's, upright, in whole blocks of 8 (as the video is made)."""
    width, height = sorted(natural)
    return max(8, width // 8 * 8), max(8, height // 8 * 8)


# An app's own screen in desktop layout: wide, at the desktop's own scale (Android's baseline,
# 160 dpi, is one of its dp to a logical pixel here), and at least LARGE_DP across its shorter
# side, where apps take their large-screen layouts (tablet and desktop, Android's "expanded"
# width from 840 dp), and Chrome its desktop sites where it does. An app's window, as tall as the
# desktop lets it be, has it that shape and as large as fits; Desktop view, at most this size.
DESKTOP_SCREEN = (1024, 640)  # dp, 16:10
LARGE_DP = 600


def desktop_display(room: tuple[float, float], scale: float = 1.0, grow: bool = False) -> tuple[int, int, int]:
    """(width, height, dpi) of an app's screen in desktop layout: DESKTOP_SCREEN where `room` (the
    window's, under its bar, in logical pixels) holds it, else as much of it as fits, the same
    shape (`grow`: as much as fits either way, an app's window as tall as the desktop lets it
    be); in the monitor's pixels (`scale` of them to a logical one), in whole blocks of 8; its
    density so that each dp is a logical pixel, or a little less where that leaves it under
    LARGE_DP."""
    scale = max(1.0, scale)
    width, height = DESKTOP_SCREEN
    fits = min(max(1, room[0]) / width, max(1, room[1]) / height)
    if not grow:
        fits = min(1.0, fits)
    pixels_w = max(8, int(width * fits * scale) // 8 * 8)
    pixels_h = max(8, int(height * fits * scale) // 8 * 8)
    dpi = round(160 * scale)
    if min(pixels_w, pixels_h) * 160 / dpi < LARGE_DP:
        dpi = max(80, int(min(pixels_w, pixels_h) * 160 / LARGE_DP))
    return pixels_w, pixels_h, dpi


# What Desktop view can show (phone_desktop): from Android 17 a new screen is the phone's desktop
# (its taskbar, apps in windows) only where Android offers one; where it doesn't, it holds "Mirror
# built-in display" on, and a new screen copies the phone's own instead.
ANDROID_17 = 37
DESKTOP_PROBE = ("getprop ro.build.version.sdk; settings get secure mirror_built_in_display; "
                 "settings get global enable_freeform_support; "
                 "cmd package has-feature android.software.freeform_window_management; true")  # (it fails saying false)
FREEFORM = 5  # Android's freeform windowing mode, for a display's apps


def phone_desktop(serial: str) -> tuple[bool, bool]:
    """(own, windows) for the phone's Desktop view. `own`: Handset's own desktop, where Android 17
    has none to offer (a screen with no launcher, apps opened onto it from Handset's list), rather
    than the phone's (its launcher on a screen of its own, before 17; its desktop, from 17).
    `windows`: whether apps there get Android's freeform windows (a title bar to move them by,
    maximise and close), which the phone has where it's made for them or has Developer options ›
    Enable freeform windows on (from the phone's next restart); else each app fills the screen."""
    try:
        said = shell(serial, DESKTOP_PROBE, timeout=10).split("\n")
    except (OSError, subprocess.SubprocessError):
        return False, False
    said = [line.strip() for line in said] + [""] * 4
    sdk = int(said[0]) if said[0].isdigit() else 0
    own = sdk >= ANDROID_17 and said[1] == "1"
    return own, own and (said[2] == "1" or said[3] == "true")


class AppScreen:
    """One app of an Android phone on a screen of its own: a virtual display scrcpy's server
    makes on the phone, as big as the phone's own, that only that app shows on. Its picture
    comes here, and touches, keys and text go back to it through scrcpy's control socket; the
    phone's own screen carries on as it was (an app open there moves over). Closing it closes
    the app. The same calls and callbacks as Android; positions are the video's pixels.

    The screen goes on and off with the phone's own (Android puts it in the phone's display
    group), and shows nothing while the phone is locked: so it wakes the phone when it opens,
    and watches it, as Android does (`awake`, `locked`)."""

    def __init__(self, link: Link, package: str, on_frame, on_turned, on_touch, on_ended, on_awake=None,
                 edge: int | None = None, fps: int = FRAME_RATE, task: int | None = None, on_display=None,
                 desktop: tuple[int, int, int] | None = None):
        self.link = link
        # In desktop layout (desktop_display's width, height and dpi), else the phone's own.
        self.desktop = desktop
        self.package = package
        self.task = task  # a task of the app's already open (another app's window's), moved here
        self.on_display = on_display  # called with the phone's id for this screen, once it's made
        self.display: int | None = None
        self.fps = fps
        self.on_frame = on_frame
        self.on_turned = on_turned
        self.on_touch = on_touch
        self.on_ended = on_ended
        self.size = desktop[:2] if desktop else display_size(link.natural)
        self.shown = self.size
        self.decoder = _decoder("h264", self._frame, self._decoder_broken)
        self.version = scrcpy_version()
        self.process: subprocess.Popen | None = None
        self.video: socket.socket | None = None
        self.control: socket.socket | None = None
        self.forward_port: int | None = None
        self.lock = threading.Lock()  # one control message at a time
        self.scroller = Scroller(desktop[2] if desktop else link.density)
        self.on_awake = on_awake
        self.awake = link.awake
        self.woken_at = 0.0
        self.locked = False
        self.live_touch = False
        self.pressed = False
        self.finger = (0, 0)  # where the finger is (or was last)
        self.held: list[tuple[int, int]] = []  # a pinch's fingers, while they're down
        # In desktop layout the pointer is a real mouse's: it hovers, and its right button is the
        # app's own (its menus).
        self.mouse = desktop is not None
        self.buttons = 0  # the mouse's buttons held (but its first, a finger's)
        # In desktop layout its display resizes with the window (scrcpy's flex_display), the app
        # laying itself out again as in a resized desktop window.
        self.flex = desktop is not None
        self.asked: tuple[int, int] | None = None  # the size last asked of it
        # Desktop view of Handset's own (phone_desktop): no launcher on it, apps opened onto it
        # (open_app), in Android's freeform windows where the phone has them.
        self.own_desktop = False
        self.windows = False
        self.stopped = False
        self.problem: str | None = None  # what the server said went wrong

    def start(self):
        if not self.version:
            GLib.idle_add(self._ended,
                          system.missing("Run Handset's install.sh (it fetches scrcpy's server) to open the phone's "
                                         "apps on the desk."))
            return
        self.decoder.whole = True
        if not self.decoder.start():
            GLib.idle_add(self._ended, system.missing("Install gstreamer1.0-libav to show the phone's screen."))
            return
        if not self.awake:
            self.wake()
        threading.Thread(target=self._run, daemon=True).start()
        threading.Thread(target=self._watch_screen, daemon=True).start()

    def stop(self):
        self.stopped = True
        ScreenNews.nudge(self.link.serial)
        if self.pressed:
            self.release()
        for sock in (self.control, self.video):
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
        self.control = self.video = None
        threading.Thread(target=self._end_server, args=(self.process, self.forward_port), daemon=True).start()
        self.process = None
        self.decoder.stop()

    def _end_server(self, process: subprocess.Popen | None, port: int | None):
        """The server ends by itself once its sockets close, giving its display back (and the app
        with it); one that doesn't is stopped."""
        if process:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        if port:
            try:
                adb(self.link.serial, "forward", "--remove", f"tcp:{port}", timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass

    def wake(self):
        """Wakes the phone (its screen and this one with it), counted awake straight away."""
        def press():
            try:
                shell(self.link.serial, "input keyevent KEYCODE_WAKEUP", timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass

        threading.Thread(target=press, daemon=True).start()
        self.woken_at = time.monotonic()
        ScreenNews.nudge(self.link.serial)
        if not self.awake:
            self._awake_changed(True)

    def show_at(self, width: int, height: int):
        self.decoder.show_at(width, height)

    def _watch_screen(self):
        """Whether the phone is awake and locked, as Android._watch_screen watches it."""
        follow_screen(self, self._looked)

    def _looked(self, state: str) -> bool:
        awake, locked = parse_awake(state), parse_locked(state)
        if locked is not None:
            self.locked = locked
        if awake is False and time.monotonic() - self.woken_at < WAKING_S:
            return True  # still waking
        if awake is not None and awake != self.awake:
            GLib.idle_add(self._awake_changed, awake)
        return False

    def _awake_changed(self, awake: bool):
        if awake != self.awake and not self.stopped:
            debug("phone", "awake" if awake else "asleep", "under an app's screen")
            self.awake = awake
            if not awake and self.pressed:
                self.release()
            if self.on_awake:
                self.on_awake(awake)
        return GLib.SOURCE_REMOVE

    # ---- Its server --------------------------------------------------------------------------

    def _run(self):
        scid = f"{secrets.randbits(31):08x}"
        serial = self.link.serial
        try:
            push_scrcpy_server(serial)
            self.forward_port = int(adb(serial, "forward", "tcp:0", f"localabstract:scrcpy_{scid}").strip())
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            GLib.idle_add(self._ended, f"The phone's video didn't start ({error}).")
            return
        width, height = self.size
        # The phone's density unless in desktop layout (scrcpy's own, scaled from the phone's).
        density = f"/{self.desktop[2]}" if self.desktop else ""
        if self.package is None:
            self.own_desktop, self.windows = phone_desktop(serial)
        # An app's screen shows that app alone. The phone's desktop has the system's own parts
        # (its launcher, and on Android 17 its desktop: a taskbar and windows), Handset's own none
        # (on Android 17 they'd make it a copy of the phone's screen); the apps on either go back
        # to the phone's screen when it closes.
        if self.package is not None:
            decorations = "vd_system_decorations=false"
        elif self.own_desktop:
            decorations = "vd_system_decorations=false vd_destroy_content=false"
        else:
            decorations = "vd_system_decorations=true vd_destroy_content=false"
        options = (f"scid={scid} log_level=info tunnel_forward=true audio=false control=true cleanup=false "
                   f"clipboard_autosync=false send_device_meta=false {STREAM} "
                   "send_dummy_byte=true video_codec=h264 max_size=0 "
                   f"video_bit_rate={bit_rate(serial)} max_fps={self.fps} new_display={width}x{height}{density} "
                   f"{'flex_display=true ' if self.flex else ''}{decorations} display_ime_policy=hide")
        command = adb_command(serial, "shell", f"CLASSPATH={PHONE_SERVER} app_process / "
                                               f"com.genymobile.scrcpy.Server {self.version} {options}")
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as error:
            GLib.idle_add(self._ended, str(error))
            return
        threading.Thread(target=self._read_log, args=(self.process,), daemon=True).start()
        video = self._connect(self.process, first=True)
        control = video and self._connect(self.process, first=False)
        if not (video and control):
            if video:
                video.close()
            if not self.stopped:
                GLib.idle_add(self._ended, self.problem or "scrcpy's server didn't answer.")
            return
        if self.stopped:
            video.close()
            control.close()
            return
        self.video, self.control = video, control
        try:
            if read_codec(video) != H264:
                raise ConnectionError("the phone can't send H.264 video")
            started = False
            for packet, said in stream(video):
                if self.stopped:
                    break
                if packet is not None:
                    self.decoder.push(packet)
                    continue
                debug("app video", said)
                if started:  # the app turned its screen, or the display was resized
                    GLib.idle_add(self._new_size, tuple(said))
                    continue
                started = True
                self.shown = said
                # The server knows its display only once the video starts; the app goes on it then.
                if self.task is not None:
                    if not self._take_task():
                        return
                elif self.package:  # (the phone's desktop starts no app: its launcher's there)
                    self._send(start_app_message(self.package))
                elif self.windows:
                    self._windowed()
                GLib.idle_add(self._touch_ready)
        except OSError:
            pass
        if not self.stopped:
            GLib.idle_add(self._ended, self.problem or "The app's video stopped.")

    def _connect(self, process: subprocess.Popen, first: bool) -> socket.socket | None:
        """The video socket (the server's first, which sends one byte when it's there), then the
        control one."""
        for _ in range(60):
            if self.stopped or process.poll() is not None:
                return None
            try:
                sock = through_adb(self.forward_port, timeout=2)
            except OSError:
                time.sleep(0.1)
                continue
            if not first:
                sock.settimeout(None)
                return sock
            try:
                if sock.recv(1):
                    sock.settimeout(None)
                    return sock
            except OSError:
                pass
            sock.close()
            time.sleep(0.1)
        return None

    def _display_known(self) -> bool:
        """Whether the server has said which display it made (it says so as the video starts)."""
        for _ in range(40):
            if self.display is not None or self.stopped:
                break
            time.sleep(0.05)
        return self.display is not None

    def _windowed(self):
        """Handset's own desktop, its apps in freeform windows: the display's mode, before any app
        opens on it (they take it from the display, and go back to the phone's screen as they
        were there)."""
        if not self._display_known():
            return
        try:
            said = shell(self.link.serial, f"cmd window set-display-windowing-mode -d {self.display} {FREEFORM}",
                         timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            said = str(error)
        if said.strip():
            debug("the desktop's windows:", said.strip()[:300])

    def open_app(self, package: str) -> bool:
        """An app opened on Handset's own desktop (in a window of Android's, or filling it); one
        already open on the phone's screen moves here."""
        if not (self.own_desktop and self.live_touch and self.control) or self.stopped:
            return False
        self._send(start_app_message(package))
        return True

    def _take_task(self) -> bool:
        """The app's task, open on another app's screen, moved to this one (as it is: the video
        the link opened, say, rather than the app's start)."""
        if not self._display_known():
            GLib.idle_add(self._ended, "The phone didn't say which screen it made.")
            return False
        try:
            said = shell(self.link.serial, f"am display move-stack {self.task} {self.display}", timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            said = f"Exception: {error}"
        if "Exception" not in said:
            return True
        debug("the task didn't move:", said.strip()[:300])
        GLib.idle_add(self._ended, "The app closed before it got here.")
        return False

    def _read_log(self, process: subprocess.Popen):
        """What the server says: its trouble (an app that isn't there) in words for the window,
        and the display it made."""
        for raw in process.stdout:
            line = raw.decode(errors="replace").rstrip()
            debug("scrcpy:", line)
            made = DISPLAY_MADE.search(line)
            if made:
                self.display = int(made.group(1))
                if self.on_display:
                    GLib.idle_add(self._display_made)
            if "No app found" in line:
                self.problem = "That app isn't on the phone any more."
                GLib.idle_add(self._ended, self.problem)
            elif "ERROR" in line and not self.problem:
                self.problem = line.split("ERROR:", 1)[-1].strip() or line
        process.stdout.close()

    def _display_made(self):
        if not self.stopped and self.display is not None:
            self.on_display(self.display)
        return GLib.SOURCE_REMOVE

    def _send(self, message: bytes):
        control = self.control
        if not control or not message:
            return
        try:
            with self.lock:
                control.sendall(message)
        except OSError:
            return
        if self.awake:
            PhoneInUse.tell(self.link.serial)  # (it's worked here: its own screen keeps awake)

    def _touch_ready(self):
        if not self.stopped:
            self.live_touch = True
            self.on_touch(True)
        return GLib.SOURCE_REMOVE

    def _new_size(self, size: tuple[int, int]):
        """The stream says its picture's new size: the app turned its screen (a video, a game),
        or its display was resized. The same screen, a new shape."""
        self.asked = None
        if not self.stopped and size != tuple(self.shown):
            if self.pressed:
                self.release()
            self.shown = size
            self.on_turned()
        return GLib.SOURCE_REMOVE

    def _frame(self, texture):
        self.on_frame(texture)

    def _decoder_broken(self):
        """The decoder started afresh (copying its frames, say, where the GPU's weren't taken):
        the phone starts its video afresh too, so there's a picture to begin from. Starting the
        server again would close the app."""
        if self.stopped:
            return
        if self.control:
            self._send(bytes([RESET_VIDEO]))
        else:
            self._ended("The app's video broke off.")

    def _ended(self, why: str):
        debug("app screen ended:", why)
        if not self.stopped:
            self.on_ended(why)
        return GLib.SOURCE_REMOVE

    # ---- Touches, keys and text ------------------------------------------------------------

    def _at(self, x: int, y: int) -> tuple[int, int]:
        width, height = self.shown
        return min(max(int(x), 0), width - 1), min(max(int(y), 0), height - 1)

    def scroll(self, x: int, y: int, right: float, down: float) -> bool:
        """What's under (x, y) scrolled by `right` and `down` of the screen's pixels, as
        Android.scroll does."""
        if self.control is None:
            return False
        message = self.scroller.message(*self._at(x, y), self.shown, right, down)
        if message:
            self._send(message)
        return True

    def press(self, x: int, y: int):
        if self.live_touch:
            self.pressed = True
            self.finger = self._at(x, y)
            self._send(touch_message(DOWN, *self.finger, self.shown))

    def drag(self, x: int, y: int):
        if self.live_touch and self.pressed:
            self.finger = self._at(x, y)
            self._send(touch_message(MOVE, *self.finger, self.shown))

    def resize(self, width: float, height: float) -> bool:
        """Its display made about `width` × `height` pixels (display_pixels): the video comes back
        at the new size. False when it can't be (not flexible, not started) or already is."""
        if not (self.flex and self.control and self.live_touch):
            return False
        size = display_pixels(width, height)
        shown = tuple(self.shown)
        if size == self.asked or (abs(size[0] - shown[0]) <= 8 and abs(size[1] - shown[1]) <= 8):
            return False  # asked already, or as good as it is
        self.asked = size
        debug("app display resized to", size)
        self._send(resize_message(*size))
        return True

    def hover(self, x: int, y: int):
        """The pointer over (x, y), no button down: what's under it lights up, as for a mouse."""
        if self.mouse and self.live_touch and not self.pressed and not self.buttons:
            self._send(touch_message(HOVER_MOVE, *self._at(x, y), self.shown, MOUSE))

    def mouse_button(self, button: int, down: bool, x: int, y: int):
        """A mouse button but the first (BUTTON_SECONDARY…) pressed or let go at (x, y), as
        Android's own: a right-click opens an app's menu where it has one."""
        if not (self.mouse and self.live_touch):
            return
        at = self._at(x, y)
        if down:
            self.buttons |= button
            self._send(touch_message(DOWN, *at, self.shown, MOUSE, button, self.buttons))
        elif self.buttons & button:
            self.buttons &= ~button
            self._send(touch_message(UP, *at, self.shown, MOUSE, button, self.buttons))

    def fingers(self, points: list[tuple[int, int]]):
        """Several fingers at once (a pinch), each a pointer of its own; none: all up."""
        if not self.live_touch:
            return
        had = self.held
        messages = b""
        for index, (x, y) in enumerate(points):
            action = MOVE if index < len(had) else DOWN
            messages += touch_message(action, *self._at(x, y), self.shown, PINCH_POINTER + index)
        for index in range(len(points), len(had)):
            messages += touch_message(UP, *had[index], self.shown, PINCH_POINTER + index)
        self.held = [self._at(x, y) for x, y in points]
        self._send(messages)

    def release(self):
        if self.pressed:
            self.pressed = False
            self._send(touch_message(UP, *self.finger, self.shown))

    def gesture(self, gesture: Gesture):
        if gesture.kind == "swipe":
            threading.Thread(target=self._swipe, args=(gesture,), daemon=True).start()
        else:
            self.press(*gesture.start)
            GLib.timeout_add(max(gesture.ms, 40), self._lift)

    def _lift(self):
        self.release()
        return GLib.SOURCE_REMOVE

    def _swipe(self, gesture: Gesture):
        (x0, y0), (x1, y1) = gesture.start, gesture.end
        steps = max(4, gesture.ms // 16)
        self._send(touch_message(DOWN, *self._at(x0, y0), self.shown))
        for i in range(1, steps + 1):
            time.sleep(gesture.ms / 1000 / steps)
            x, y = x0 + (x1 - x0) * i // steps, y0 + (y1 - y0) * i // steps
            self._send(touch_message(MOVE, *self._at(x, y), self.shown))
        self._send(touch_message(UP, *self._at(x1, y1), self.shown))

    def key(self, name: str):
        """The keys an app takes; the phone's own (home, recents, its shade) aren't on an app's
        screen. The phone's desktop has its own home and recents (Handset's own has neither)."""
        desktop_keys = self.package is None and not self.own_desktop
        code = KEYCODES.get(name) or (DESKTOP_KEYS.get(name) if desktop_keys else None)
        if code:
            self._send(key_messages(code))

    def type(self, text: str) -> int:
        self._send(text_messages(text))
        return 0

    def shortcut(self, letter: str, shift: bool = False):
        self._send(combo_messages(letter, shift))


# ---- The phone's clipboard ---------------------------------------------------------------------

SET_CLIPBOARD = 9
DEVICE_CLIPBOARD, DEVICE_ACK = 0, 1
MOST_CLIPBOARD = 262130  # bytes: more than the phone's binder takes in one go


# A paste waits this long at most for the phone to say its clipboard is set.
SET_WAIT_MS = 1500
# Images on the phone's clipboard: files in the Shell app's own files, which its provider lends to
# the app that pastes one (never in the gallery or the phone's files). Only the last one is kept.
CLIP_FOLDER = "/data/user_de/0/com.android.shell/files/bugreports"
CLIP_URI = "content://com.android.shell/bugreports/"
CLIP_PREFIX = "handset-clip-"
CLIP_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg"}


def clipboard_message(text: str, sequence: int = 0) -> bytes:
    """SET_CLIPBOARD: acknowledged when `sequence` isn't 0, nothing pasted; cut to what the phone
    takes, never splitting a character."""
    data = text.encode()
    if len(data) > MOST_CLIPBOARD:
        data = data[:MOST_CLIPBOARD].decode(errors="ignore").encode()
    return struct.pack(">BQBI", SET_CLIPBOARD, sequence, 0, len(data)) + data


class ClipboardLink:
    """The phone's clipboard, both ways, through scrcpy's server run for that alone (no video, no
    display): `on_text(text)` on GLib's main loop whenever something is copied on the phone (by any
    app; nothing while it's locked), and set(text) to put text on it. Text only. Android says on
    the phone when its clipboard is read ("Shell pasted…") and opens its clipboard editor when
    it's set. It starts again by itself if the link drops."""

    def __init__(self, serial: str, on_text: Callable[[str], None]):
        self.serial = serial
        self.on_text = on_text
        self.control: socket.socket | None = None
        self.process: subprocess.Popen | None = None
        self.port: int | None = None
        self.stopped = False
        self.last = None  # the text last seen either way, so neither side hears its own echo
        self.lock = threading.Lock()
        self.sequence = 0
        self.waiting: dict[int, Callable[[], None]] = {}  # set's sequence → what waits for it (a paste)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.stopped = True
        control, self.control = self.control, None
        if control:
            try:
                control.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            control.close()
        process, self.process = self.process, None
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if self.port:
            try:
                adb(self.serial, "forward", "--remove", f"tcp:{self.port}", timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass

    def set(self, text: str, then: Callable[[], None] | None = None):
        """`text` on the phone's clipboard; `then` once it's there (the phone says so, or it was)."""
        control = self.control
        if not text or text == self.last or not control:
            if then:
                then()
            return
        self.last = text
        self.sequence += 1
        if then:
            self.waiting[self.sequence] = then
            GLib.timeout_add(SET_WAIT_MS, self._set_done, self.sequence)  # in case it never says
        try:
            with self.lock:
                control.sendall(clipboard_message(text, self.sequence if then else 0))
        except OSError:
            self._set_done(self.sequence)

    def _set_done(self, sequence: int):
        then = self.waiting.pop(sequence, None)
        if then:
            then()
        return GLib.SOURCE_REMOVE

    def set_image(self, path: str, mime: str, then: Callable[[], None] | None = None):
        """An image on the phone's clipboard, for any app that takes images to paste; `then` once
        it's there (or it couldn't be). Off the main loop: it's a push and a helper run."""
        threading.Thread(target=self._set_image, args=(path, mime, then), daemon=True).start()

    def _set_image(self, path: str, mime: str, then):
        import hashlib

        from .androidmedia import HELPER, PHONE_HELPER

        with open(path, "rb") as file:
            name = f"{CLIP_PREFIX}{hashlib.sha1(file.read()).hexdigest()[:12]}.{CLIP_EXTENSIONS.get(mime, 'png')}"
        try:
            # The folder only the Shell app (and adb's shell) may open; the image before goes.
            shell(self.serial, f"mkdir -p {CLIP_FOLDER} && chmod 700 {CLIP_FOLDER} && "
                               f"find {CLIP_FOLDER} -name '{CLIP_PREFIX}*' ! -name {name} -delete", timeout=10)
            adb(self.serial, "push", path, f"{CLIP_FOLDER}/{name}", timeout=60)
            try:
                adb(self.serial, "push", HELPER, PHONE_HELPER, timeout=30)
            except (OSError, subprocess.SubprocessError) as error:
                debug("the phone-side jar didn't go (it may be there already):", error)
            said = shell(self.serial, f"CLASSPATH={PHONE_HELPER} app_process / io.github.officialbabs.handset.HandsetClip "
                                      f"{CLIP_URI}{name} {shlex.quote(mime)}", timeout=20)
        except (OSError, subprocess.SubprocessError) as error:
            said = str(error)
        if said.strip() == "set":
            self.last = CLIP_URI + name  # the clip as text, which scrcpy's server says next: not news
            debug("an image is on the phone's clipboard")
        else:
            debug("the image didn't go on the phone's clipboard:", said.strip()[:200])
        if then:
            GLib.idle_add(then)

    def _run(self):
        delay = 2
        while not self.stopped:
            started = time.monotonic()
            self._session()
            if self.stopped:
                return
            delay = 2 if time.monotonic() - started > 60 else min(delay * 2, 60)
            time.sleep(delay)

    def _session(self):
        version = scrcpy_version()
        if not version:
            return
        scid = f"{secrets.randbits(31):08x}"
        try:
            push_scrcpy_server(self.serial)
            self.port = int(adb(self.serial, "forward", "tcp:0", f"localabstract:scrcpy_{scid}").strip())
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            debug("the phone's clipboard didn't open:", error)
            return
        options = (f"scid={scid} log_level=warn tunnel_forward=true video=false audio=false control=true "
                   "clipboard_autosync=true power_on=false cleanup=false send_device_meta=false send_dummy_byte=true")
        command = adb_command(self.serial, "shell", f"CLASSPATH={PHONE_SERVER} app_process / "
                                                    f"com.genymobile.scrcpy.Server {version} {options}")
        try:
            self.process = subprocess.Popen(command, stdout=TOOL_ERRORS, stderr=TOOL_ERRORS)
        except OSError:
            return
        control = None
        for _ in range(60):  # the control socket is the first here: it sends the one byte
            if self.stopped or self.process.poll() is not None:
                break
            try:
                sock = through_adb(self.port, timeout=2)
                if sock.recv(1) == b"\0":
                    control = sock
                    break
                sock.close()
            except OSError:
                pass
            time.sleep(0.1)
        if not control:
            return
        control.settimeout(None)
        self.control = control
        debug("the phone's clipboard is linked")
        try:
            while not self.stopped:
                kind = read_exactly(control, 1)[0]
                if kind == DEVICE_CLIPBOARD:
                    (length,) = struct.unpack(">I", read_exactly(control, 4))
                    text = read_exactly(control, length).decode(errors="replace")
                    if text.startswith(CLIP_URI + CLIP_PREFIX):
                        continue  # Handset's own image on the clipboard, as text
                    if text and text != self.last:
                        self.last = text
                        GLib.idle_add(self.on_text, text)
                elif kind == DEVICE_ACK:
                    (sequence,) = struct.unpack(">Q", read_exactly(control, 8))
                    GLib.idle_add(self._set_done, sequence)
                else:
                    break  # something this doesn't know: start afresh
        except (OSError, ConnectionError):
            pass
        self.control = None
        process, self.process = self.process, None
        if process and process.poll() is None:
            process.kill()
            process.wait()


# scrcpy's message turning the phone's display on or off, the phone awake either way.
SET_DISPLAY_POWER = 10


def display_power_message(on: bool) -> bytes:
    return bytes([SET_DISPLAY_POWER, 1 if on else 0])


class ScreenOff:
    """An Android phone's own screen dark while Handset shows and works it: scrcpy's server run
    for that alone powers the phone's display down with the phone awake (Android's
    DisplayControl), so its picture here, its touches and its apps' windows go on as before. It
    keeps its own screen-off time: touches from here are use, so it stays awake while it's worked
    from here, and goes to sleep as ever when it isn't. Stopped, it turns the screen on (but not
    on a phone gone to sleep); and if the link goes first (the phone unplugged, Handset killed),
    the server's own clean-up does it. `on_ended(why)` on GLib's main loop when it ends by itself."""

    def __init__(self, serial: str, on_ended: Callable[[str], None] | None = None):
        self.serial = serial
        self.on_ended = on_ended
        self.control: socket.socket | None = None
        self.process: subprocess.Popen | None = None
        self.port: int | None = None
        self.stopped = False

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self, light: bool = True):
        """The phone's screen on again (`light`: not for a phone gone to sleep, which keeps it dark)."""
        self.stopped = True
        control, self.control = self.control, None
        if control:
            try:
                if light:
                    control.sendall(display_power_message(True))
                control.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            control.close()
        process, self.process = self.process, None
        if process and process.poll() is None:
            try:
                process.wait(timeout=3)  # the server ends with its socket, cleaning up
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self.port:
            try:
                adb(self.serial, "forward", "--remove", f"tcp:{self.port}", timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass

    def _ended(self, why: str):
        if not self.stopped and self.on_ended:
            self.on_ended(why)
        return GLib.SOURCE_REMOVE

    def _run(self):
        version = scrcpy_version()
        if not version:
            GLib.idle_add(self._ended,
                          "Run Handset's install.sh (it fetches scrcpy's server) to turn the phone's screen off.")
            return
        scid = f"{secrets.randbits(31):08x}"
        try:
            push_scrcpy_server(self.serial)
            self.port = int(adb(self.serial, "forward", "tcp:0", f"localabstract:scrcpy_{scid}").strip())
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            GLib.idle_add(self._ended, f"The phone's screen didn't turn off ({error}).")
            return
        # The server's clean-up stays on (cleanup is left as it is): it puts the screen and the
        # screen-off time back however this ends.
        options = (f"scid={scid} log_level=warn tunnel_forward=true video=false audio=false control=true "
                   "clipboard_autosync=false power_on=false "
                   "send_device_meta=false send_dummy_byte=true")
        command = adb_command(self.serial, "shell", f"CLASSPATH={PHONE_SERVER} app_process / "
                                                    f"com.genymobile.scrcpy.Server {version} {options}")
        try:
            self.process = subprocess.Popen(command, stdout=TOOL_ERRORS, stderr=TOOL_ERRORS)
        except OSError as error:
            GLib.idle_add(self._ended, f"The phone's screen didn't turn off ({error}).")
            return
        control = None
        for _ in range(60):  # the control socket: it sends the one byte
            if self.stopped or self.process is None or self.process.poll() is not None:
                break
            try:
                sock = through_adb(self.port, timeout=2)
                if sock.recv(1) == b"\0":
                    control = sock
                    break
                sock.close()
            except OSError:
                pass
            time.sleep(0.1)
        if not control or self.stopped:
            if control:
                control.close()
            if not self.stopped:
                GLib.idle_add(self._ended, "The phone's screen didn't turn off: scrcpy's server didn't answer.")
            return
        control.settimeout(None)
        try:
            control.sendall(display_power_message(False))
        except OSError:
            control.close()
            GLib.idle_add(self._ended, "The phone's screen didn't turn off.")
            return
        self.control = control
        debug("the phone's own screen is off")
        try:
            while not self.stopped and control.recv(4096):  # nothing's asked of it: it only ends
                pass
        except OSError:
            pass
        if not self.stopped:
            self.control = None
            GLib.idle_add(self._ended, "The phone's screen is back on: its link went.")


def screencap(serial: str, path: str) -> bool:
    """The phone's screen as a PNG at its own size, from the phone itself."""
    try:
        done = subprocess.run(adb_command(serial, "exec-out", "screencap -p"), capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode or not done.stdout.startswith(b"\x89PNG"):
        return False
    with open(path, "wb") as file:
        file.write(done.stdout)
    return True


# ---- Files on the phone ----------------------------------------------------------------------

DOWNLOADS = "/sdcard/Download"


@dataclass
class PhoneFile:
    """One thing in a folder on the phone."""

    name: str
    path: str
    folder: bool
    size: int
    modified: float  # seconds since the epoch


def parse_listing(data: bytes, folder: str, hidden: bool = False) -> list[PhoneFile]:
    """`find -printf '%M\\t%s\\t%T@\\t%f\\0'` output: folders first, then by name; hidden ones left out
    (unless `hidden`)."""
    found = []
    for entry in data.split(b"\0"):
        parts = entry.decode(errors="surrogateescape").split("\t", 3)
        if len(parts) != 4 or not parts[3] or (parts[3].startswith(".") and not hidden):
            continue
        mode, size, when, name = parts
        try:
            found.append(PhoneFile(name, f"{folder.rstrip('/')}/{name}", mode.startswith("d"), int(size), float(when)))
        except ValueError:
            continue
    return sorted(found, key=lambda f: (not f.folder, f.name.casefold()))


# A search gives at most this many of what it finds.
MOST_FOUND = 300


def parse_found(data: bytes) -> list[PhoneFile]:
    """`find -printf '%M\\t%s\\t%T@\\t%p\\0'` output (whole paths): hidden ones and what's in
    hidden folders left out, at most MOST_FOUND, folders first, then by name."""
    found = []
    for entry in data.split(b"\0"):
        parts = entry.decode(errors="surrogateescape").split("\t", 3)
        if len(parts) != 4 or not parts[3]:
            continue
        mode, size, when, path = parts
        if any(part.startswith(".") for part in path.split("/") if part):
            continue
        try:
            found.append(PhoneFile(path.rsplit("/", 1)[-1], path, mode.startswith("d"), int(size), float(when)))
        except ValueError:
            continue
        if len(found) >= MOST_FOUND:
            break
    return sorted(found, key=lambda f: (not f.folder, f.name.casefold()))


def find_files(serial: str, folder: str, text: str) -> list[PhoneFile] | str:
    """What's named like `text` (any case) in a folder on the phone and the folders in it."""
    pattern = "*" + "".join("\\" + c if c in "*?[]\\" else c for c in text) + "*"
    # Hidden folders and apps' own data (Android/data, Android/obb) aren't looked through: slow, and
    # nothing a person keeps there.
    command = (f"find {shlex.quote(folder.rstrip('/') + '/')} -mindepth 1 "
               "\\( -name '.*' -o -path '*/Android/data' -o -path '*/Android/obb' \\) -prune -o "
               f"-iname {shlex.quote(pattern)} -printf '%M\\t%s\\t%T@\\t%p\\0' 2>/dev/null")
    try:
        result = subprocess.run(adb_command(serial, "exec-out", command), capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        return f"The phone didn't answer ({error})."
    return parse_found(result.stdout)


def list_folder(serial: str, folder: str, hidden: bool = False) -> list[PhoneFile] | str:
    """What's in a folder on the phone, or why not, in words."""
    quoted = shlex.quote(folder.rstrip("/") + "/")
    try:
        result = subprocess.run(adb_command(serial, "exec-out", f"find {quoted} -mindepth 1 -maxdepth 1 "
                                                               "-printf '%M\\t%s\\t%T@\\t%f\\0' 2>/dev/null"),
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return f"The phone didn't answer ({error})."
    if result.returncode:
        return "The phone didn't list that folder."
    return parse_listing(result.stdout, folder, hidden)


def free_name(serial: str, folder: str, name: str) -> str:
    """A name in the phone's folder that isn't taken: the name, or "name (2).ext" and on."""
    stem, dot, ext = name.rpartition(".") if "." in name.strip(".") else (name, "", "")
    listed = list_folder(serial, folder)
    taken = {f.name for f in listed} if isinstance(listed, list) else set()
    candidate, number = name, 2
    while candidate in taken:
        candidate = f"{stem} ({number}){dot}{ext}"
        number += 1
    return candidate


# A file this big or more goes to a phone on Wi-Fi as one plain stream straight to it (stream_to_phone),
# the way LocalSend sends: adb's own copy reached a fifth of the link's speed (16.5 against 79.7 MB/s
# to a phone on 5 GHz Wi-Fi, 13 Dec 2026). Smaller ones aren't worth setting a stream up for.
STREAM_FROM = 4 * 1024 * 1024
# The phone has this long to call back once it's asked to, and a stream this long without a byte.
CALL_BACK_S, STREAM_IDLE_S = 10, 30


def plain_wifi(serial: str) -> tuple[str, int] | None:
    """The phone's address and adb port when adb reaches it over Wi-Fi by address ("ip:port"),
    else None (by cable, or by the name wireless debugging gives it). Whether that link is
    plain (`adb tcpip`) or wireless debugging's encrypted one only the phone can say: see
    stream_to_phone."""
    found = re.fullmatch(r"(\d+\.\d+\.\d+\.\d+):(\d+)", serial)
    return (found[1], int(found[2])) if found else None


def stream_to_phone(serial: str, local: str, target: str) -> bool:
    """`local` straight to `target` on the phone over Wi-Fi, as one TCP stream (as LocalSend
    sends). Only where adb's own link is the plain one (`adb tcpip`: the phone's
    service.adb.tcp.port is the port adb reaches), so the stream gives nothing away that adb
    wouldn't; over wireless debugging's encrypted link the phone says no and adb's push does it.
    The phone's own nc (toybox) calls back to a port here, says the one-time word adb gave it,
    and writes what comes into a part file, kept under the target's name only if every byte
    came. Only that call, from the phone's address and with that word, gets the file. True when
    the file is there."""
    at = plain_wifi(serial)
    if not at:
        return False
    phone_ip, adb_port = at
    size = os.path.getsize(local)
    word = secrets.token_hex(16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((phone_ip, 9))   # no packet: just the address here that faces the phone
        here = probe.getsockname()[0]
    part = shlex.quote(f"{target}.handset-part")
    with socket.create_server((here, 0)) as server:
        port = server.getsockname()[1]
        command = (f"[ \"$(getprop service.adb.tcp.port)\" = {adb_port} ] || exit 4; "
                   f"printf '%s\\n' {word} | toybox nc -n -w {CALL_BACK_S} -W {STREAM_IDLE_S} {here} {port} > {part}"
                   f" && [ \"$(stat -c %s {part})\" = {size} ] && mv -f {part} {shlex.quote(target)}"
                   f" || {{ rm -f {part}; exit 3; }}")
        phone = subprocess.Popen(adb_command(serial, "shell", command),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            connection = _phones_call(server, phone, phone_ip, word)
            if not connection:
                return False
            with connection, open(local, "rb") as file:
                connection.settimeout(STREAM_IDLE_S)
                connection.sendfile(file)
                connection.shutdown(socket.SHUT_WR)
            code = phone.wait(timeout=STREAM_IDLE_S + 10)
            if code:
                debug("streamed to the phone, but it kept nothing:", phone.stderr.read().decode(errors="replace").strip())
            return code == 0
        finally:
            if phone.poll() is None:
                phone.kill()
                phone.wait()
                try:
                    shell(serial, f"rm -f {part}", timeout=10)
                except (OSError, subprocess.SubprocessError):
                    pass
            phone.stderr.close()


def _phones_call(server: socket.socket, phone: subprocess.Popen, phone_ip: str, word: str) -> socket.socket | None:
    """The phone's call to `server`, once it has said `word`; None if the phone said no or gave up
    first (its shell ended: 4, the link is encrypted; 127, no nc), and TimeoutError if it doesn't
    call in time. Anyone else's call is hung up on."""
    server.settimeout(0.2)
    deadline = time.monotonic() + CALL_BACK_S
    while True:
        try:
            connection, (caller, _) = server.accept()
        except TimeoutError:
            if phone.poll() is not None:
                debug("the phone didn't take a stream:", phone.returncode, "(4: an encrypted link)")
                return None
            if time.monotonic() > deadline:
                raise TimeoutError("the phone didn't call back") from None
            continue
        connection.settimeout(5)
        said = b""
        try:
            while not said.endswith(b"\n") and len(said) < 64:
                chunk = connection.recv(64 - len(said))
                if not chunk:
                    break
                said += chunk
        except OSError:
            pass
        if caller == phone_ip and said.strip() == word.encode():
            return connection
        connection.close()   # not the phone's call: still waiting for it


def push_file(serial: str, local: str, target: str, timeout: float = 3600) -> str | None:
    """A file from here to `target` on the phone: streamed straight to it over plain Wi-Fi if it's
    big enough to be worth it (stream_to_phone), else, or if that fails, adb's own push. None when
    it's there, else why not."""
    # (elsewhere the phone's call back to this computer would meet its firewall, and a question about it)
    if system.NAME == "Linux" and os.path.isfile(local) and os.path.getsize(local) >= STREAM_FROM and plain_wifi(serial):
        began = time.monotonic()
        try:
            if stream_to_phone(serial, local, target):
                took = time.monotonic() - began
                debug(f"streamed {os.path.getsize(local) / 1e6:.0f} MB to the phone at "
                      f"{os.path.getsize(local) / 1e6 / max(took, 0.001):.1f} MB/s")
                return None
        except (OSError, subprocess.SubprocessError, TimeoutError) as error:
            debug("no stream to the phone, adb's push instead:", error)
    try:
        result = subprocess.run(adb_command(serial, "push", local, target), capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    if result.returncode:
        said = result.stderr.decode(errors="replace").strip().splitlines()
        return said[-1] if said else "adb push failed"
    return None


# Paths waiting for the phone's media index to learn them, by phone (learn_later).
_to_learn: dict[str, list[str]] = {}
_to_learn_lock = threading.Lock()


def learn_later(serial: str, target: str):
    """The phone's media index learns `target`, so its apps (Photos, a music app) show it: in
    the background, as MediaProvider's scan_file is a Java tool the phone starts each time, about
    a second (13 Dec 2026), longer than a 64 MB file's own trip over Wi-Fi. One at a time
    per phone, in order; a path already waiting isn't asked twice."""
    with _to_learn_lock:
        waiting = _to_learn.get(serial)
        if waiting is None:
            waiting = _to_learn[serial] = []
            threading.Thread(target=_learn, args=(serial,), name="handset-media-index", daemon=True).start()
        if target not in waiting:
            waiting.append(target)


def _learn(serial: str):
    while True:
        with _to_learn_lock:
            waiting = _to_learn[serial]
            if not waiting:
                del _to_learn[serial]
                return
            target = waiting.pop(0)
        try:
            shell(serial, f"content call --uri content://media --method scan_file --arg {shlex.quote(target)}",
                  timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass


def learned(within: float = 5) -> bool:
    """Whether every path handed to learn_later is learned, waiting up to `within` seconds for it.
    Handset waits for this as it ends, so a file sent just before still shows in the phone's apps."""
    deadline = time.monotonic() + within
    while True:
        with _to_learn_lock:
            if not _to_learn:
                return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)


atexit.register(learned)


def send_files(serial: str, paths: list[str], folder: str = DOWNLOADS) -> tuple[list[str], str | None]:
    """Files (or folders) from this computer to a folder on the phone, under names not taken
    there; then the phone's media index learns each file (learn_later), so its apps show it. The
    paths they got on the phone, and why the rest didn't go."""
    sent, trouble = [], None
    for path in paths:
        target = f"{folder.rstrip('/')}/{free_name(serial, folder, os.path.basename(path.rstrip('/')))}"
        problem = push_file(serial, path, target)
        if problem:
            trouble = problem
            continue
        sent.append(target)
        if os.path.isfile(path):
            learn_later(serial, target)
    return sent, trouble


def fetch_file(serial: str, path: str, folder: str) -> str | None:
    """A file from the phone into a folder here, under a name not taken there (its date kept):
    where it went, or None."""
    name = system.file_name(os.path.basename(path))
    stem, dot, ext = name.rpartition(".") if "." in name.strip(".") else (name, "", "")
    target, number = os.path.join(folder, name), 2
    while os.path.exists(target):
        target = os.path.join(folder, f"{stem} ({number}){dot}{ext}")
        number += 1
    os.makedirs(folder, exist_ok=True)
    try:
        result = subprocess.run(adb_command(serial, "pull", "-a", path, target), capture_output=True, timeout=3600)
    except (OSError, subprocess.SubprocessError):
        return None
    return target if result.returncode == 0 and os.path.exists(target) else None


class AdbFiles:
    """An Android phone's files, as the Files dialog and dropped files use them (as
    iphone.FilesSession): its storage, a folder at a time."""

    top = "/sdcard"
    downloads = DOWNLOADS

    def __init__(self, serial: str):
        self.serial = serial

    def list_folder(self, folder: str) -> list[PhoneFile] | str:
        return list_folder(self.serial, folder)

    def fetch_file(self, path: str, folder: str) -> str | None:
        return fetch_file(self.serial, path, folder)

    def find_files(self, folder: str, text: str) -> list[PhoneFile] | str:
        return find_files(self.serial, folder, text)

    def drop_folder(self, _paths: list[str]) -> tuple[str, str]:
        """Where files dropped on the phone go, and how a person finds them there."""
        return self.downloads, "Download folder"

    def deliver(self, paths: list[str]) -> tuple[list[str], str, str | None]:
        """Files dropped on the phone, into its Download folder: what went, where, why not."""
        sent, trouble = self.send_files(paths, self.downloads)
        return sent, "Download folder", trouble

    def send_files(self, paths: list[str], folder: str) -> tuple[list[str], str | None]:
        return send_files(self.serial, paths, folder)

    def stop(self):
        pass


# ---- The phone's sound, played here -----------------------------------------------------------

OPUS = 0x6F707573  # "opus"
AUDIO_DISABLED, AUDIO_FAILED = 0, 1  # the codec ids the server sends when it can't capture


class SoundLink:
    """The phone's sound played on this computer: scrcpy's server capturing the phone's whole
    audio output (which silences the phone itself while it does) as Opus, decoded here and played
    through the computer's speakers. Stopped, the phone plays its own sound again. Android 11 and
    later. `on_ended(why)` on GLib's main loop if it can't go on."""

    def __init__(self, serial: str, on_ended: Callable[[str], None] | None = None):
        self.serial = serial
        self.on_ended = on_ended
        self.process: subprocess.Popen | None = None
        self.sock: socket.socket | None = None
        self.port: int | None = None
        self.pipeline = None
        self.source = None
        self.stopped = False
        self.packets = 0

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.stopped = True
        sock, self.sock = self.sock, None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        process, self.process = self.process, None
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if self.port:
            try:
                adb(self.serial, "forward", "--remove", f"tcp:{self.port}", timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        pipeline, self.pipeline, self.source = self.pipeline, None, None
        if pipeline:
            from gi.repository import Gst

            pipeline.set_state(Gst.State.NULL)

    def _ended(self, why: str):
        debug("the phone's sound here stopped:", why)
        if not self.stopped and self.on_ended:
            self.on_ended(why)
        return GLib.SOURCE_REMOVE

    def _player(self):
        """Opus packets in, the computer's speakers out (the desktop's own choice of them)."""
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        Gst.init(None)
        from .autopause import HANDSET_SOUND

        # Named, so the sound server (and auto-pause, lowering it a moment) knows it as the phone's.
        pulse = system.NAME == "Linux" and Gst.ElementFactory.find("pulsesink")
        sink = f'pulsesink client-name="{HANDSET_SOUND}"' if pulse else "autoaudiosink"
        pipeline = Gst.parse_launch(
            "appsrc name=source is-live=true do-timestamp=true format=time "
            'caps="audio/x-opus,channel-mapping-family=(int)0,rate=(int)48000,channels=(int)2" ! '
            "queue max-size-time=200000000 leaky=downstream ! opusdec plc=true ! audioconvert ! audioresample ! "
            f"{sink} sync=false")
        pipeline.set_state(Gst.State.PLAYING)
        return pipeline, pipeline.get_by_name("source")

    def _run(self):
        from gi.repository import Gst

        version = scrcpy_version()
        if not version:
            GLib.idle_add(self._ended,
                          system.missing("Run Handset's install.sh (it fetches scrcpy's server) to play the phone's "
                                         "sound here."))
            return
        scid = f"{secrets.randbits(31):08x}"
        try:
            push_scrcpy_server(self.serial)
            self.port = int(adb(self.serial, "forward", "tcp:0", f"localabstract:scrcpy_{scid}").strip())
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            GLib.idle_add(self._ended, f"The phone's sound didn't start ({error}).")
            return
        options = (f"scid={scid} log_level=warn tunnel_forward=true video=false audio=true control=false "
                   "audio_codec=opus audio_source=output power_on=false cleanup=false send_device_meta=false "
                   f"send_dummy_byte=true {STREAM}")
        command = adb_command(self.serial, "shell", f"CLASSPATH={PHONE_SERVER} app_process / "
                                                    f"com.genymobile.scrcpy.Server {version} {options}")
        try:
            self.process = subprocess.Popen(command, stdout=TOOL_ERRORS, stderr=TOOL_ERRORS)
        except OSError as error:
            GLib.idle_add(self._ended, str(error))
            return
        sock = None
        for _ in range(60):  # the audio socket is the first here: it sends the one byte
            if self.stopped or self.process.poll() is not None:
                break
            try:
                candidate = through_adb(self.port, timeout=2)
                if candidate.recv(1) == b"\0":
                    sock = candidate
                    break
                candidate.close()
            except OSError:
                pass
            time.sleep(0.1)
        if not sock:
            if not self.stopped:
                GLib.idle_add(self._ended, "scrcpy's server didn't answer.")
            return
        sock.settimeout(None)
        self.sock = sock
        try:
            codec = read_codec(sock)
            if codec in (AUDIO_DISABLED, AUDIO_FAILED) or codec != OPUS:
                GLib.idle_add(self._ended, "The phone didn't let its sound be shared (it needs Android 11 or later).")
                return
            self.pipeline, self.source = self._player()
            debug("the phone's sound plays here")
            for data, pts_flags in stream(sock):
                if self.stopped:
                    break
                if data is None or pts_flags & PACKET_CONFIG:
                    continue  # the Opus header: the caps say as much
                source = self.source
                if source:
                    source.emit("push-buffer", Gst.Buffer.new_wrapped(data))
                    self.packets += 1
        except (OSError, ConnectionError):
            pass
        if not self.stopped:
            GLib.idle_add(self._ended, "The phone's sound stopped.")
