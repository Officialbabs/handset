"""Linux: the freedesktop folders, systemd's runtime folder, everything Handset can do."""

import os
import socket

NAME = "Linux"
HAS = frozenset({"notifications", "background", "auto_pause", "launchers", "files_folder", "nearby", "iphone",
                 "bluetooth", "webcam"})
# The GPU's (VA-API: GStreamer has them wherever the graphics card's video driver is installed,
# intel-media-va-driver for Intel's), then GStreamer's libav ones (from gstreamer1.0-libav), then
# the rest.
DECODERS = {"h264": ("vah264dec", "avdec_h264", "openh264dec"),
            "h265": ("vah265dec", "avdec_h265", "libde265dec")}
WHOLE_PICTURES = True  # VA-API's decoders wait as macOS's do (mac.py), and software's for the next picture
CLIPBOARD_ANYTIME = False  # Wayland lets only the window in front (clipboard.wl_copy goes round it)
WINDOW_BUTTONS_FIRST = False
SANS = '"Noto Sans"'  # the system's own letters, for where the look's aren't
ADB_FROM_GOOGLE = None
DOCK_PINS = True
EXE = ""
FILES = "Files"
IPHONES_NEED = ""


def config_dir() -> str:
    return os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")


def data_dir() -> str:
    return os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")


def cache_dir() -> str:
    return os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")


def runtime_dir() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/handset-{os.getuid()}"


def adb_places() -> list[str]:
    return []


def desk(width: int, height: int) -> tuple[int, int]:
    return width, height


def settle(_shadow) -> bool:
    return True


def file_name(name: str) -> str:
    return name


def lock(file) -> bool:
    import fcntl

    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def nice():
    try:
        os.nice(10)
    except OSError:
        pass


def show_in_folder(_path: str) -> bool:
    return False


def computer_name() -> str:
    return ""


def starts_at_sign_in() -> bool | None:
    return None


def start_at_sign_in(_wanted: bool, _command: list[str]):
    pass


def usbmuxd(timeout: float | None) -> socket.socket:
    from ..finder import USBMUXD

    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(timeout)
    try:
        sock.connect(USBMUXD)
    except OSError:
        sock.close()
        raise
    return sock


def iphones() -> bool:
    return True  # its own words say when it isn't (phones.checks)


def missing(words: str) -> str:
    return words


def shortcut(keys: str) -> str:
    return keys


def said(keys: str) -> str:
    return keys


def prepare():
    pass


def when_told_to_go(_heard):
    pass
