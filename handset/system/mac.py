"""macOS: a person's Library, the graphics chip's video decoder through VideoToolbox, Command for
shortcuts. What Handset can't do here yet isn't in HAS, and its window doesn't offer it."""

import os

from .linux import desk, file_name, lock, settle, usbmuxd  # the same calls, and the same iPhone service, at the same place

__all__ = ["desk", "file_name", "lock", "settle", "usbmuxd"]

NAME = "macOS"
HAS = frozenset()
DECODERS = {"h264": ("vtdec_hw", "vtdec", "avdec_h264"),
            "h265": ("vtdec_hw", "vtdec", "avdec_h265")}
# Without it the decoder waits for the next packet to know a picture is whole, and for several more
# in case one is out of order: a quarter of a second late, on streams many phones send.
WHOLE_PICTURES = True
CLIPBOARD_ANYTIME = True
WINDOW_BUTTONS_FIRST = True
SANS = '".AppleSystemUIFont"'  # the system's own letters, for where the look's aren't
ADB_FROM_GOOGLE = "macosx"

FOLDER = "Handset"  # its own in each of Library's


def _library(kind: str, *more: str) -> str:
    return os.path.join(os.path.expanduser("~/Library"), kind, FOLDER, *more)


def config_dir() -> str:
    return os.environ.get("XDG_CONFIG_HOME") or _library("Application Support")


def data_dir() -> str:
    return os.environ.get("XDG_DATA_HOME") or _library("Application Support")


def cache_dir() -> str:
    return os.environ.get("XDG_CACHE_HOME") or _library("Caches")


def runtime_dir() -> str:
    return _made(os.environ.get("XDG_RUNTIME_DIR") or _library("Caches", "run"))


def _made(folder: str) -> str:
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def adb_places() -> list[str]:
    """Handset's own (adbtool.py), Android Studio's and Homebrew's: an app opened from the Finder
    has none of them on its PATH."""
    return [os.path.join(data_dir(), "handset", "platform-tools", "adb"),
            os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
            "/opt/homebrew/bin/adb", "/usr/local/bin/adb"]


def missing(_words: str) -> str:
    """Everything Handset needs comes in it here: there's nothing else to install."""
    return "A part of Handset is missing: install it again."


def shortcut(keys: str) -> str:
    """Command where other systems have Control ("<Control>w" is ⌘W), but for the few macOS keeps
    for itself: ⌘H hides an app, F11 shows the desktop."""
    return {"<Control>h": "<Meta><Shift>h", "F11": "<Meta><Control>f"}.get(keys, keys.replace("<Control>", "<Meta>"))


def said(keys: str) -> str:
    """"Ctrl+Shift+S" as a Mac's menus write it: ⇧⌘S."""
    *held, key = keys.split("+")
    return "".join(sign for name, sign in (("Alt", "⌥"), ("Shift", "⇧"), ("Ctrl", "⌘")) if name in held) + key


def prepare():
    pass
