"""Windows: one folder in the person's local app data, the graphics card's video decoder through
Direct3D, no console windows behind the tools Handset runs. What Handset can't do here yet isn't
in HAS, and its window doesn't offer it."""

import ctypes
import os
import socket
import subprocess

NAME = "Windows"
HAS = frozenset({"notifications", "background", "auto_pause", "launchers", "files_folder", "nearby", "iphone",
                 "bluetooth", "webcam"})
DECODERS = {"h264": ("d3d12h264dec", "d3d11h264dec", "avdec_h264", "openh264dec"),
            "h265": ("d3d12h265dec", "d3d11h265dec", "avdec_h265", "libde265dec")}
WHOLE_PICTURES = True  # Direct3D's decoders wait as macOS's do (mac.py)
CLIPBOARD_ANYTIME = True
WINDOW_BUTTONS_FIRST = False
SANS = '"Segoe UI"'  # the system's own letters, for where the look's aren't
ADB_FROM_GOOGLE = "windows"
DOCK_PINS = False  # the taskbar takes what the person pins to it
EXE = ".exe"
FILES = "File Explorer"
IPHONES_NEED = "Get Apple Devices from the Microsoft Store first: iPhones are reached through it"
# Where Apple's own service (Apple Devices, or iTunes) listens for programs that work an iPhone.
USBMUXD = ("127.0.0.1", 27015)
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
SPI_GETWORKAREA = 0x30
BELOW_NORMAL = 0x4000  # a priority class
SIGN_IN = r"Software\Microsoft\Windows\CurrentVersion\Run"  # what starts at sign-in, in the person's registry
TOLD_TO_GO = "Local\\HandsetGo"
SWP_MOVE_ONLY = 0x01 | 0x04 | 0x10  # its size, its place among the others and what's in front as they are
# Names Windows keeps for devices, whatever comes after a dot.
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{port}{n}" for port in ("COM", "LPT") for n in range(1, 10))}


class RECT(ctypes.Structure):
    _fields_ = [(side, ctypes.c_long) for side in ("left", "top", "right", "bottom")]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", ctypes.c_ulong)]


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


def desk(width: int, height: int) -> tuple[int, int]:
    """A monitor's size without the taskbar, as high on the others as on the main one."""
    user = ctypes.windll.user32
    work = RECT()
    if not user.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(work), 0):
        return width, height
    scale = (user.GetDpiForSystem() or 96) / 96
    return (width - round((user.GetSystemMetrics(0) - (work.right - work.left)) / scale),
            height - round((user.GetSystemMetrics(1) - (work.bottom - work.top)) / scale))


def inside(window: tuple[int, int, int, int], work: tuple[int, int, int, int]) -> tuple[int, int]:
    """Where a window goes (its left and top) to be within the work area, nearest where it is; its
    top left corner there if it's too big (both as left, top, right, bottom)."""
    left, top, right, bottom = window
    return (max(work[0], min(left, work[2] - (right - left))), max(work[1], min(top, work[3] - (bottom - top))))


_settled: set[int] = set()  # the windows already placed: from then on they're where the person puts them


def settle(shadow: tuple[int, int, int, int]) -> bool:
    """Windows opens a window a step down from the last, though its end may be under the taskbar:
    each new one of Handset's is moved to where all of it shows. `shadow` is how much further GTK's
    window goes each way than what's seen of it (left, top, right, bottom). Whether there was one."""
    user = ctypes.windll.user32
    user.MonitorFromWindow.restype = ctypes.c_void_p
    there = []

    def each(handle, _):
        there.append(handle)
        return True

    kind = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user.EnumThreadWindows(ctypes.windll.kernel32.GetCurrentThreadId(), kind(each), None)
    _settled.intersection_update(there)
    before = len(_settled)
    for handle in there:
        window, about = RECT(), MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        if handle in _settled or not user.IsWindowVisible(ctypes.c_void_p(handle)) \
                or not user.GetWindowRect(ctypes.c_void_p(handle), ctypes.byref(window)) \
                or not user.GetMonitorInfoW(ctypes.c_void_p(user.MonitorFromWindow(ctypes.c_void_p(handle), 2)),
                                            ctypes.byref(about)):
            continue
        _settled.add(handle)
        now = (window.left + shadow[0], window.top + shadow[1], window.right - shadow[2], window.bottom - shadow[3])
        left, top = inside(now, (about.rcWork.left, about.rcWork.top, about.rcWork.right, about.rcWork.bottom))
        if (left, top) != now[:2]:
            user.SetWindowPos(ctypes.c_void_p(handle), None, left - shadow[0], top - shadow[1], 0, 0, SWP_MOVE_ONLY)
    return len(_settled) > before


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


def nice():
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.SetPriorityClass(ctypes.c_void_p(kernel.GetCurrentProcess()), BELOW_NORMAL)


def show_in_folder(path: str) -> bool:
    """The Explorer reads its command line its own way: the path in quotes after the comma."""
    try:
        subprocess.Popen(f'explorer.exe /select,"{os.path.normpath(path)}"')
    except OSError:
        return False
    return True


def computer_name() -> str:
    return socket.gethostname() or os.environ.get("COMPUTERNAME") or "PC"


def when_told_to_go(heard):
    """`heard()` on GLib's main loop once Handset's installer wants its files (windows.nsi): what
    has no window for the person to close is told by an event of this name."""
    import threading

    from gi.repository import GLib

    kernel = ctypes.windll.kernel32
    kernel.CreateEventW.restype = ctypes.c_void_p
    event = kernel.CreateEventW(None, True, False, TOLD_TO_GO)
    if not event:
        return

    def wait():
        if kernel.WaitForSingleObject(ctypes.c_void_p(event), -1) == 0:
            GLib.idle_add(heard)

    threading.Thread(target=wait, daemon=True).start()


def starts_at_sign_in() -> bool | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SIGN_IN) as key:
            return bool(winreg.QueryValueEx(key, "Handset")[0])
    except OSError:
        return False


def start_at_sign_in(wanted: bool, command: list[str]):
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SIGN_IN) as key:
        if wanted:
            winreg.SetValueEx(key, "Handset", 0, winreg.REG_SZ, subprocess.list2cmdline(command))
        else:
            try:
                winreg.DeleteValue(key, "Handset")
            except FileNotFoundError:
                pass


def usbmuxd(timeout: float | None) -> socket.socket:
    sock = socket.create_connection(USBMUXD, timeout=2)
    sock.settimeout(timeout)
    return sock


def iphones() -> bool:
    """Whether Apple's iPhone service is on this computer, and running."""
    try:
        usbmuxd(1).close()
    except OSError:
        return False
    return True


def missing(_words: str) -> str:
    """Everything Handset needs comes in it here: there's nothing else to install."""
    return "A part of Handset is missing: install it again."


def shortcut(keys: str) -> str:
    return keys


def said(keys: str) -> str:
    return keys


def prepare():
    """adb and the rest are console programs, and Windows opens a black window for each one an app
    without a console starts, unless it's told not to. And the Handset already open may come in front
    when this one, started by the person, hands over to it."""
    if hasattr(ctypes, "windll"):
        ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_uint32(-1))  # any program
    if getattr(subprocess.Popen, "handset_quiet", False):
        return
    start = subprocess.Popen.__init__

    def quiet(self, *args, **kwargs):
        if len(args) < 14:  # (creationflags wasn't given by its place)
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | NO_WINDOW
        start(self, *args, **kwargs)

    subprocess.Popen.__init__ = quiet
    subprocess.Popen.handset_quiet = True
