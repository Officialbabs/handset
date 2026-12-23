"""The phones' apps among the computer's own on macOS and Windows, which have no menu entries to
read: a small app for each in the person's Applications folder (Spotlight and the Apps view find
them), or a shortcut in the Start menu. Handset keeps its menu entries there too, as its own record
of the apps (apps.py); match() makes these like them, all at once: made, changed, or gone."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import struct
import subprocess
import sys
import threading
from dataclasses import dataclass

from gi.repository import GLib

from . import APP_ID, apps, system
from .log import debug

FORMAT = "1"  # changed when they're made another way, so each is made again
_one = threading.Lock()


@dataclass(frozen=True)
class Wanted:
    ident: str  # the entry's id
    name: str
    icon: str
    args: tuple[str, ...]
    about: str

    @property
    def digest(self) -> str:
        return hashlib.sha1("\0".join((FORMAT, self.name, self.icon, *apps.command(), *self.args)).encode()).hexdigest()


def folder() -> str:
    """Where they go (HANDSET_LAUNCHERS for trying)."""
    if os.environ.get("HANDSET_LAUNCHERS"):
        return os.environ["HANDSET_LAUNCHERS"]
    if system.NAME == "Windows":
        roaming = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
        return os.path.join(roaming, "Microsoft", "Windows", "Start Menu", "Programs", "Phone Apps")
    return os.path.expanduser("~/Applications/Phone Apps")


def record_path() -> str:
    return os.path.join(system.data_dir(), "handset", "launchers.json")


def wanted() -> list[Wanted]:
    """The entries shown now: hidden while their phone's away, and so are these."""
    found = []
    for path in sorted(glob.glob(os.path.join(glob.escape(apps.applications_dir()), f"{APP_ID}.*.desktop"))):
        entry = GLib.KeyFile()
        try:
            entry.load_from_file(path, GLib.KeyFileFlags.NONE)
            phone = entry.get_string(apps.ENTRY, "X-Handset-Phone")
            has = lambda key: key in entry.get_keys(apps.ENTRY)[0]  # noqa: E731
            if has("NoDisplay") and entry.get_boolean(apps.ENTRY, "NoDisplay"):
                continue
            app = entry.get_string(apps.ENTRY, "X-Handset-App") if has("X-Handset-App") else None
            found.append(Wanted(os.path.basename(path)[:-len(".desktop")], entry.get_string(apps.ENTRY, "Name"),
                                entry.get_string(apps.ENTRY, "Icon"),
                                ("--phone", phone, *(("--app", app) if app else ())),
                                entry.get_string(apps.ENTRY, "Comment")))
        except GLib.Error:
            continue
    return found


def match(everything: list[Wanted] | None = None) -> int:
    """These as the entries are (or as given; [] takes them all away): how many changed."""
    with _one:
        there = {w.ident: w for w in (wanted() if everything is None else everything)}
        kept, where = _record(), folder()
        gone = [ident for ident, (_digest, path) in kept.items() if ident not in there]
        for ident in gone:
            _remove(kept.pop(ident)[1])
        new = [w for w in there.values() if kept.get(w.ident, ("",))[0] != w.digest or not os.path.exists(kept[w.ident][1])]
        if new:
            os.makedirs(where, exist_ok=True)
        taken = {path.casefold() for _digest, path in kept.values()}
        paths = []
        for w in new:
            had = kept.pop(w.ident, None)
            path = had[1] if had and _named(w, had[1]) else _free(where, w.name, taken)
            if had and had[1] != path:
                _remove(had[1])
            taken.add(path.casefold())
            paths.append((w, path))
        made = _make(paths)
        kept.update({w.ident: (w.digest, path) for w, path in paths if path in made})
        if gone or new:
            os.makedirs(os.path.dirname(record_path()), exist_ok=True)
            GLib.file_set_contents(record_path(), json.dumps(kept, sort_keys=True).encode())
            debug("launchers:", len(made), "made,", len(gone), "gone,", len(kept), "in all")
        if not kept:
            try:
                os.rmdir(where)  # only when nothing else is in it
            except OSError:
                pass
        return len(made) + len(gone)


def _record() -> dict[str, tuple[str, str]]:
    try:
        with open(record_path(), encoding="utf-8") as file:
            kept = json.load(file)
        return {ident: (digest, path) for ident, (digest, path) in kept.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _ending() -> str:
    return ".lnk" if system.NAME == "Windows" else ".app"


def _plain(name: str) -> str:
    """The name as a file's: what the Start menu and Spotlight show."""
    from .system.windows import file_name

    return file_name(name).lstrip(".")[:120].strip() or "Phone app"


def _named(w: Wanted, path: str) -> bool:
    return os.path.basename(path).startswith(_plain(w.name)) and os.path.dirname(path) == folder()


def _free(where: str, name: str, taken: set[str]) -> str:
    number, path = 1, os.path.join(where, _plain(name) + _ending())
    while path.casefold() in taken or os.path.lexists(path):  # another phone of the same name, or not Handset's
        number += 1
        path = os.path.join(where, f"{_plain(name)} {number}{_ending()}")
    return path


def _remove(path: str):
    if not path.endswith(_ending()):
        return
    if system.NAME == "Windows":
        try:
            os.unlink(path)
        except OSError:
            pass
    else:
        from .macapp import remove_launcher

        remove_launcher(path)


def _make(paths: list[tuple[Wanted, str]]) -> set[str]:
    """Those made, of these."""
    if not paths:
        return set()
    if system.NAME == "Windows":
        return _shortcuts(paths)
    from .macapp import make_launcher, register

    start = ["/usr/bin/env", "HANDSET_LAUNCHED=1", *apps.command()]  # (what that's for: __main__.main)
    made = {path for w, path in paths if make_launcher(path, w.ident, w.name, w.icon, [*start, *w.args])}
    register(sorted(made))
    return made


def _shortcuts(paths: list[tuple[Wanted, str]]) -> set[str]:
    """Windows' shortcuts, made by the desktop's half (only a program that speaks COM can)."""
    from .desk import helper_path

    program, *before = apps.command()
    lines = []
    for w, path in paths:
        lines.append(json.dumps(["--to", path, "--target", program, "--args",
                                 subprocess.list2cmdline([*before, *w.args]), "--icon", ico(w.icon), "--id", w.ident,
                                 "--about", w.about], ensure_ascii=False))
    try:
        subprocess.run([helper_path(), "shortcuts"], input="\n".join(lines).encode() + b"\n", timeout=120,
                       stdout=subprocess.DEVNULL, stderr=None if sys.stderr else subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        debug("no shortcuts:", error)
    return {path for _w, path in paths if os.path.exists(path)}


def ico(png: str) -> str:
    """The PNG as Windows wants an icon: the same picture, with an .ico's few words before it."""
    path = os.path.splitext(png)[0] + ".ico"
    if not os.path.exists(path):
        try:
            with open(png, "rb") as file:
                data = file.read()
            wide, high = struct.unpack(">II", data[16:24])
            head = struct.pack("<HHHBBBBHHII", 0, 1, 1, wide % 256, high % 256, 0, 0, 1, 32, len(data), 22)
            GLib.file_set_contents(path, head + data)
        except (OSError, struct.error, GLib.Error):
            return png
    return path
