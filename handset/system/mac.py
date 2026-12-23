"""macOS: a person's Library, the graphics chip's video decoder through VideoToolbox, Command for
shortcuts. What Handset can't do here yet isn't in HAS, and its window doesn't offer it."""

import ctypes
import os
import subprocess

from .linux import desk, file_name, iphones, lock, nice, settle, usbmuxd  # the same calls, and the same iPhone service, at the same place

__all__ = ["desk", "file_name", "iphones", "lock", "nice", "settle", "usbmuxd"]

NAME = "macOS"
# Not here: an iPhone's own Bluetooth services and a phone's sound over Bluetooth (macOS keeps both for
# itself), and a camera of its own (only for apps Apple has signed the maker of).
HAS = frozenset({"notifications", "background", "auto_pause", "launchers", "files_folder", "nearby", "iphone"})
DECODERS = {"h264": ("vtdec_hw", "vtdec", "avdec_h264"),
            "h265": ("vtdec_hw", "vtdec", "avdec_h265")}
# Without it the decoder waits for the next packet to know a picture is whole, and for several more
# in case one is out of order: a quarter of a second late, on streams many phones send.
WHOLE_PICTURES = True
CLIPBOARD_ANYTIME = True
WINDOW_BUTTONS_FIRST = True
SANS = '".AppleSystemUIFont"'  # the system's own letters, for where the look's aren't
ADB_FROM_GOOGLE = "macosx"
DOCK_PINS = False  # the Dock takes what the person drags to it
EXE = ""
FILES = "Finder"
IPHONES_NEED = ""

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


def show_in_folder(path: str) -> bool:
    try:
        subprocess.Popen(["/usr/bin/open", "-R", path])
    except OSError:
        return False
    return True


def computer_name() -> str:
    """Its name in System Settings › General › Sharing."""
    try:
        return subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True, text=True,
                              timeout=5).stdout.strip() or "Mac"
    except (OSError, subprocess.SubprocessError):
        return "Mac"


def starts_at_sign_in() -> bool | None:
    from ..macapp import starts_at_login

    return starts_at_login()


def start_at_sign_in(wanted: bool, _command: list[str]):
    from ..macapp import start_at_login

    start_at_login(wanted)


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
    """GTK draws through OpenGL here, which every Mac's graphics chip does. A virtual Mac without one
    has Apple's software in its place, and that takes half a minute over a first window: there GTK
    draws without OpenGL (and decoder.py's frames come ready for it)."""
    if "GSK_RENDERER" not in os.environ and not opengl_by_chip():
        os.environ["GSK_RENDERER"] = "cairo"


def opengl_by_chip() -> bool:
    """Whether a graphics chip draws what's asked of OpenGL (also when that can't be asked). Asked by
    name: a virtual Mac's software says it's as good as a chip when asked what it can do."""
    try:
        library = ctypes.CDLL("/System/Library/Frameworks/OpenGL.framework/OpenGL")
        library.glGetString.restype = ctypes.c_char_p
        wanted = (ctypes.c_int * 3)(99, 0x3200, 0)  # kCGLPFAOpenGLProfile: 3.2 core, as GTK asks
        form, count, context = ctypes.c_void_p(), ctypes.c_int(), ctypes.c_void_p()
        if library.CGLChoosePixelFormat(wanted, ctypes.byref(form), ctypes.byref(count)) or not form:
            return True
        failed = library.CGLCreateContext(form, None, ctypes.byref(context))
        library.CGLDestroyPixelFormat(form)
        if failed:
            return True
        library.CGLSetCurrentContext(context)
        name = library.glGetString(0x1F01) or b""  # GL_RENDERER
        library.CGLSetCurrentContext(None)
        library.CGLDestroyContext(context)
        return b"Software" not in name
    except (OSError, AttributeError):
        return True


def when_told_to_go(_heard):
    pass
