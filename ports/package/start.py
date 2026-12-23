"""Handset as an app of its own on macOS and Windows: what PyInstaller's app starts.

    Handset --check FILE     what this computer has for Handset, written down (for a report of a problem);
                             FILE "-": only whether it hears and answers another program, as its icon reader must
"""

import os
import stat
import sys

WINDOWS = sys.platform == "win32"
MOST_WORDS = 1_000_000  # bytes of them kept
if WINDOWS:
    # MSYS2's FFmpeg brings a library (ggml) that ends the program when it's loaded a second time,
    # which GStreamer's look through its plugins does in a packaged app. Loaded first, it stays.
    import ctypes
    import glob

    for library in glob.glob(os.path.join(sys._MEIPASS, "**", "avfilter-*.dll"), recursive=True)[:1]:
        kept = ctypes.WinDLL(library)

from handset import VERSION, system  # noqa: E402


def nowhere() -> bool:
    """Whether what Handset prints goes nowhere: opened as an app, there's no terminal."""
    if sys.stderr is None:
        return True
    try:
        return os.path.samestat(os.fstat(2), os.stat(os.devnull))
    except OSError:
        return False


def listened_to() -> bool:
    """Whether another program reads what's printed (Handset itself, of its icon reader)."""
    try:
        return sys.stdout is not None and stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
    except (OSError, ValueError):
        return False


def keep_words():
    """What Handset prints, errors above all, in handset.log in its cache folder, after the last
    runs' (one that finds Handset open already, and goes, leaves the open one's words there)."""
    folder = system.cache_dir()
    path = os.path.join(folder, "handset.log")
    try:
        os.makedirs(folder, exist_ok=True)
        mode = "w" if os.path.exists(path) and os.path.getsize(path) > MOST_WORDS else "a"
        file = open(path, mode, encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return
    sys.stderr = file
    if not listened_to():
        sys.stdout = file
    try:
        os.dup2(file.fileno(), 2)  # the libraries' own words too
    except OSError:
        pass


def know_the_plugins():
    """GStreamer looks for its plugins where they are, and keeps its list of them in the cache folder.
    PyInstaller has it look through the whole app, loading every library there and letting it go
    again, which on a Mac takes away what some had added to its classes: Handset then ended, now and
    then, while it opened. And it has the list written in the app, whose signature that breaks."""
    import glob
    import hashlib

    plugins = os.path.join(sys._MEIPASS, "gst_plugins")
    if not os.path.isdir(plugins):
        return
    mark = f"{VERSION} {plugins} {os.stat(plugins).st_mtime_ns}"  # another Handset, or moved: another list
    folder = system.cache_dir()
    listed = os.path.join(folder, f"gstreamer-{hashlib.sha256(mark.encode()).hexdigest()[:12]}.bin")
    os.environ.update(GST_PLUGIN_PATH=plugins, GST_REGISTRY=listed)
    try:
        os.makedirs(folder, exist_ok=True)
        for old in glob.glob(os.path.join(glob.escape(folder), "gstreamer-*.bin")):
            if old != listed:
                os.unlink(old)
    except OSError:
        pass  # listed again each time, then


def check(path: str):
    import json
    import locale
    import platform

    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gst, Gtk

    from handset import adbtool, decoder
    from handset.phones import checks

    Gst.init(None)
    found = {"handset": VERSION, "system": platform.platform(), "machine": platform.machine(),
             "text": locale.getpreferredencoding(False).lower(),
             "gtk": f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}",
             "libadwaita": Adw.VERSION_S, "gstreamer": Gst.version_string(),
             "decoders": {codec: [n for n in names if Gst.ElementFactory.find(n)] for codec, names in decoder.DECODERS.items()},
             "sound": [n for n in ("opusdec", "audioconvert", "audioresample", "autoaudiosink", "osxaudiosink", "wasapi2sink")
                       if Gst.ElementFactory.find(n)],
             "checks": [{"what": what, "there": there, "words": words} for what, there, words in checks()]}
    try:
        tools = adbtool.look()
        found["Google's adb"] = f"{tools.version}, {tools.megabytes} MB, {len(tools.terms)} characters of terms"
    except (OSError, ValueError) as error:
        found["Google's adb"] = f"couldn't be asked: {error}"
    with open(path, "w", encoding="utf-8") as file:
        json.dump(found, file, indent=1, ensure_ascii=False)


if nowhere():
    keep_words()
if sys.argv[1:] == ["--check", "-"]:
    for line in sys.stdin:
        print("heard", line.strip(), flush=True)
    sys.exit(0)
know_the_plugins()
if sys.argv[1:2] == ["--check"] and len(sys.argv) == 3:
    check(sys.argv[2])
    sys.exit(0)

from handset.__main__ import main  # noqa: E402

sys.exit(main(sys.argv))
