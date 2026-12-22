"""Windows: one folder in the person's local app data, the graphics card's video decoder through
Direct3D, no console windows behind the tools Handset runs. What Handset can't do here yet isn't
in HAS, and its window doesn't offer it."""

import os
import socket
import subprocess

NAME = "Windows"
HAS = frozenset()
DECODERS = {"h264": ("d3d12h264dec", "d3d11h264dec", "avdec_h264", "openh264dec"),
            "h265": ("d3d12h265dec", "d3d11h265dec", "avdec_h265", "libde265dec")}
WHOLE_PICTURES = True  # Direct3D's decoders wait as macOS's do (mac.py)
CLIPBOARD_ANYTIME = True
WINDOW_BUTTONS_FIRST = False
ADB_FROM_GOOGLE = "windows"
# Where Apple's own service (Apple Devices, or iTunes) listens for programs that work an iPhone.
USBMUXD = ("127.0.0.1", 27015)
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
# Names Windows keeps for devices, whatever comes after a dot.
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{port}{n}" for port in ("COM", "LPT") for n in range(1, 10))}


def _own(*more: str) -> str:
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    return os.path.join(local, "Handset", *more)


def config_dir() -> str:
    return os.environ.get("XDG_CONFIG_HOME") or _own("settings")


def data_dir() -> str:
    return os.environ.get("XDG_DATA_HOME") or _own("data")


def cache_dir() -> str:
    return os.environ.get("XDG_CACHE_HOME") or _own("cache")


def runtime_dir() -> str:
    folder = os.environ.get("XDG_RUNTIME_DIR") or _own("run")
    os.makedirs(folder, exist_ok=True)
    return folder


def adb_places() -> list[str]:
    """Handset's own (adbtool.py), and Android Studio's."""
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    return [os.path.join(data_dir(), "handset", "platform-tools", "adb.exe"),
            os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe")]


def file_name(name: str) -> str:
    """A phone's file's name as Windows takes one: without the characters and endings it refuses."""
    kept = "".join("_" if char in '<>:"/\\|?*' or ord(char) < 32 else char for char in name).rstrip(". ") or "_"
    return "_" + kept if kept.partition(".")[0].upper() in RESERVED else kept


def lock(file) -> bool:
    import msvcrt

    try:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def usbmuxd(timeout: float | None) -> socket.socket:
    sock = socket.create_connection(USBMUXD, timeout=2)
    sock.settimeout(timeout)
    return sock


def missing(_words: str) -> str:
    """Everything Handset needs comes in it here: there's nothing else to install."""
    return "A part of Handset is missing: install it again."


def shortcut(keys: str) -> str:
    return keys


def said(keys: str) -> str:
    return keys


def prepare():
    """adb and the rest are console programs, and Windows opens a black window for each one an app
    without a console starts, unless it's told not to."""
    if getattr(subprocess.Popen, "handset_quiet", False):
        return
    start = subprocess.Popen.__init__

    def quiet(self, *args, **kwargs):
        if len(args) < 14:  # (creationflags wasn't given by its place)
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | NO_WINDOW
        start(self, *args, **kwargs)

    subprocess.Popen.__init__ = quiet
    subprocess.Popen.handset_quiet = True
