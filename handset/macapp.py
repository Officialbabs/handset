"""What makes Handset a proper Mac app: starting at sign-in, being in the Dock only while it has a
window, a small app for each phone app, and AirDrop's own sheet.

Only the calls that need AppKit import it, so the rest can be tried anywhere."""

from __future__ import annotations

import io
import os
import plistlib
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile

from . import DEFAULT_APP_ID
from .log import debug

LABEL = DEFAULT_APP_ID
MARKER = "HandsetLauncher"  # in a launcher's Info.plist: its ident, and that Handset made it
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/"
              "lsregister")


def executable() -> str:
    """The running app's program: Handset.app/Contents/MacOS/Handset (from a checkout, Python)."""
    return os.path.abspath(sys.executable)


def bundle() -> str | None:
    """The running Handset.app, or None when run from a checkout."""
    path = executable()
    app, inside, _rest = path.partition(".app/Contents/MacOS/")
    return app + ".app" if inside and getattr(sys, "frozen", False) else None


def command() -> list[str]:
    """What starts Handset again."""
    if getattr(sys, "frozen", False):
        return [executable()]
    return [executable(), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "handset")]


# ---- At sign-in ---------------------------------------------------------------------------------

def agent_path() -> str:
    return os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")


def agent(start: list[str]) -> dict:
    return {"Label": LABEL, "ProgramArguments": start + ["--background"], "RunAtLoad": True,
            "AssociatedBundleIdentifiers": [LABEL], "LimitLoadToSessionType": "Aqua", "ProcessType": "Interactive"}


def starts_at_login() -> bool:
    try:
        with open(agent_path(), "rb") as file:
            kept = plistlib.load(file)
        return bool(kept.get("RunAtLoad")) and os.path.exists(kept["ProgramArguments"][0])
    except (OSError, ValueError, KeyError, IndexError, plistlib.InvalidFileException):
        return False


def launchctl(*words: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *words], capture_output=True, text=True, timeout=30)


def start_at_login(on: bool):
    """launchd reads the folder at each sign-in. It isn't asked to load the job now: with RunAtLoad
    that would start another Handset at once. Taken off, a job it did load is forgotten too,
    unless it's running: unloading that would end it (and may be this very Handset)."""
    path, job = agent_path(), f"gui/{os.getuid()}/{LABEL}"
    if on:
        data = plistlib.dumps(agent(command()))
        try:
            with open(path, "rb") as file:
                same = file.read() == data
        except OSError:
            same = False
        if not same:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write(path, data)
        launchctl("enable", job)  # in case it was once turned off with launchctl
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    loaded = launchctl("print", job)
    if not loaded.returncode and os.environ.get("XPC_SERVICE_NAME") != LABEL and "state = running" not in loaded.stdout:
        launchctl("bootout", job)


def write(path: str, data: bytes, mode: int = 0o644):
    """A file whole or not at all."""
    handle, new = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        os.chmod(new, mode)
        os.replace(new, path)
    except BaseException:
        os.unlink(new)
        raise


# ---- The Dock -----------------------------------------------------------------------------------

def in_dock(on: bool):
    """In the Dock (and ⌘Tab), or only in the menu bar. Call it on the main thread, once GTK has
    started (GTK puts the app in the Dock as it starts)."""
    from AppKit import NSApplication

    app = NSApplication.sharedApplication()
    if app.activationPolicy() == (0 if on else 1):  # regular, accessory
        return  # another window: it isn't Handset's to come in front of what's being used
    app.setActivationPolicy_(0 if on else 1)
    if on:
        app.activateIgnoringOtherApps_(True)


# ---- A small app for each phone app -------------------------------------------------------------

def icns(pictures: dict[str, bytes]) -> bytes:
    """An .icns file of PNGs, each under its size's name."""
    parts = b"".join(kind.encode() + struct.pack(">I", 8 + len(data)) + data for kind, data in pictures.items())
    return b"icns" + struct.pack(">I", 8 + len(parts)) + parts


def sized(png: bytes, side: int) -> bytes:
    """The PNG as a square of `side` dots (drawn here: a program run per size is too slow for every app)."""
    import cairo

    source = cairo.ImageSurface.create_from_png(io.BytesIO(png))
    wide, high = source.get_width(), source.get_height()
    if wide == high == side:
        return png
    target = cairo.ImageSurface(cairo.FORMAT_ARGB32, side, side)
    cr = cairo.Context(target)
    scale = side / max(wide, high)
    cr.translate((side - wide * scale) / 2, (side - high * scale) / 2)
    cr.scale(scale, scale)
    cr.set_source_surface(source, 0, 0)
    cr.paint()
    out = io.BytesIO()
    target.write_to_png(out)
    return out.getvalue()


def launcher_plist(ident: str, name: str) -> dict:
    return {"CFBundleIdentifier": re.sub(r"[^A-Za-z0-9.-]", "-", ident), "CFBundleName": name,
            "CFBundleDisplayName": name, "CFBundleExecutable": "launch", "CFBundleIconFile": "icon",
            "CFBundlePackageType": "APPL", "CFBundleInfoDictionaryVersion": "6.0", "LSUIElement": True,
            # A script has no chip of its own: without this an Apple chip may ask for Rosetta.
            "LSArchitecturePriority": ["arm64", "x86_64"], MARKER: ident}


def launcher_script(start: list[str]) -> bytes:
    return ("#!/bin/sh\nexec " + " ".join(shlex.quote(word) for word in start) + "\n").encode()


def ours(app: str) -> bool:
    """Whether Handset made the bundle there (nothing else is ever replaced or removed)."""
    if os.path.islink(app):
        return False
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as file:
            return MARKER in plistlib.load(file)
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
        return False


def make_launcher(path: str, ident: str, name: str, icon: str, start: list[str]) -> bool:
    """The phone app's own small app at `path`, which runs `start`, with the PNG at `icon`; one of
    Handset's there is replaced. False when it couldn't be made, or something else is there.

    It isn't signed: it's a script, made on this Mac and so not quarantined, and it opens as it is."""
    if os.path.lexists(path) and not ours(path):
        return False
    folder = os.path.dirname(path)
    try:
        with open(icon, "rb") as file:
            png = file.read()
        os.makedirs(folder, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".new-", dir=folder) as work:  # made aside, moved in whole
            new = os.path.join(work, "new.app")
            contents = os.path.join(new, "Contents")
            os.makedirs(os.path.join(contents, "MacOS"))
            os.makedirs(os.path.join(contents, "Resources"))
            with open(os.path.join(contents, "Info.plist"), "wb") as file:
                plistlib.dump(launcher_plist(ident, name), file)
            with open(os.path.join(contents, "Resources", "icon.icns"), "wb") as file:
                file.write(icns({"ic07": sized(png, 128), "ic08": sized(png, 256)}))
            program = os.path.join(contents, "MacOS", "launch")
            with open(program, "wb") as file:
                file.write(launcher_script(start))
            os.chmod(program, 0o755)
            if os.path.lexists(path):
                os.rename(path, os.path.join(work, "old.app"))
            os.rename(new, path)
    except Exception as error:  # noqa: BLE001 (cairo has its own for a picture it can't read)
        debug("no launcher for", name, "-", error)
        return False
    return True


def remove_launcher(path: str):
    """The bundle at `path`, if Handset made it. (Launch Services sees it's gone by itself.)"""
    if ours(path):
        shutil.rmtree(path, ignore_errors=True)


def register(paths: list[str]):
    """Told to Launch Services, all in one go, so they're found by name at once."""
    if paths:
        try:
            subprocess.run([LSREGISTER, "-f", *paths], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            debug("launchers not registered:", error)


# ---- Opened again -------------------------------------------------------------------------------

_reopen = None  # who hears it


def on_reopen(heard):
    """`heard()`, on GLib's loop, when Handset is opened while it's running without a window
    (clicked in the Finder, the Dock or Spotlight, or `open -a`). Main thread, once GTK has started:
    AppKit sets its own answer as the app starts."""
    global _reopen
    from AppKit import NSApplication
    from Foundation import NSAppleEventManager, NSObject
    from .macdesk import later

    if _reopen is None:
        class HandsetReopen(NSObject):
            def reopened_reply_(self, _event, _reply):
                # This answer is instead of AppKit's: with a window, what that would have done.
                app = NSApplication.sharedApplication()
                windows = [w for w in app.windows() if w.canBecomeMainWindow() and (w.isVisible() or w.isMiniaturized())]
                if not windows:
                    later(lambda: self.heard() and False)
                    return
                app.activateIgnoringOtherApps_(True)
                if all(w.isMiniaturized() for w in windows):
                    windows[0].deminiaturize_(None)

        _reopen = HandsetReopen.alloc().init()
        NSAppleEventManager.sharedAppleEventManager().setEventHandler_andSelector_forEventClass_andEventID_(
            _reopen, b"reopened:reply:", 0x61657674, 0x72617070)  # "aevt", "rapp"
    _reopen.heard = heard


# ---- AirDrop ------------------------------------------------------------------------------------

_sharing = None  # kept while macOS's sheet is up


def airdrop(paths: list[str]) -> bool:
    """macOS's own AirDrop window, for these files. False when it can't be offered. Main thread."""
    global _sharing
    if not paths or not all(os.path.exists(path) for path in paths):
        return False
    from AppKit import NSApplication, NSSharingService, NSSharingServiceNameSendViaAirDrop
    from Foundation import NSURL

    service = NSSharingService.sharingServiceNamed_(NSSharingServiceNameSendViaAirDrop)
    items = [NSURL.fileURLWithPath_(os.path.abspath(path)) for path in paths]
    if service is None or not service.canPerformWithItems_(items):
        return False
    _sharing = service
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    service.performWithItems_(items)
    return True
