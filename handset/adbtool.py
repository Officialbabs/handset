"""adb where the system has no package of it (macOS, Windows): Google's own, fetched once from Google
into Handset's data folder when the person agrees to Google's terms, and checked against the
checksum Google's list of tools gives for it. An adb already on the computer (on the PATH, Android
Studio's) is used as it is, and nothing's fetched.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import ssl
import subprocess
import threading
import urllib.request
import xml.etree.ElementTree as ElementTree
import zipfile
from collections.abc import Callable
from dataclasses import dataclass

from . import system
from .log import debug

FROM = "https://dl.google.com/android/repository/"
LIST = "repository2-3.xml"
STABLE = "channel-0"
MOST = 80 * 1024 * 1024  # bytes: more than it could be


@dataclass
class Tools:
    """Google's platform-tools for this system, as its list has them."""

    version: str
    url: str
    size: int
    sha1: str
    terms: str

    @property
    def megabytes(self) -> int:
        return max(1, round(self.size / 1_000_000))


def folder() -> str:
    return os.path.join(system.data_dir(), "handset", "platform-tools")


def needed() -> bool:
    """Whether adb is missing here and Handset can fetch it."""
    from .android import adb_binary

    return bool(system.ADB_FROM_GOOGLE) and not adb_binary()


def from_list(text: bytes, host: str) -> Tools | None:
    """The newest stable platform-tools for `host` ("macosx", "windows") in Google's list."""
    root = ElementTree.fromstring(text)
    terms = {entry.get("id"): (entry.text or "").strip() for entry in root.iter("license")}
    best = None
    for package in root.iter("remotePackage"):
        channel, licence = package.find("channelRef"), package.find("uses-license")
        if package.get("path") != "platform-tools" or channel is None or channel.get("ref") != STABLE:
            continue
        number = tuple(int(package.findtext(f"revision/{part}") or 0) for part in ("major", "minor", "micro"))
        for archive in package.iter("archive"):
            if archive.findtext("host-os") != host:
                continue
            url, sha1 = archive.findtext("complete/url") or "", archive.findtext("complete/checksum") or ""
            size = int(archive.findtext("complete/size") or 0)
            words = terms.get(licence.get("ref") if licence is not None else None, "")
            if url and "/" not in url and len(sha1) == 40 and 0 < size < MOST and words and (
                    best is None or number > best[0]):
                best = (number, Tools(".".join(map(str, number)), FROM + url, size, sha1.lower(), words))
    return best[1] if best else None


def trusted() -> ssl.SSLContext:
    """The certificates this computer trusts. Python in an app of its own on macOS has none, and
    can't see the system's: they're read from its keychain of roots."""
    context = ssl.create_default_context()
    if system.NAME == "macOS" and not context.cert_store_stats().get("x509_ca"):
        roots = subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p",
                                "/System/Library/Keychains/SystemRootCertificates.keychain"],
                               capture_output=True, timeout=20)
        context.load_verify_locations(cadata=roots.stdout.decode("ascii", "ignore"))
    return context


def _open(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "Handset"})
    return urllib.request.urlopen(request, timeout=30, context=trusted() if url.startswith("https:") else None)


def look() -> Tools:
    """What Google has for this system now. Raises OSError or ValueError when it can't be told."""
    with _open(FROM + LIST) as reply:
        text = reply.read(MOST)
    try:
        tools = from_list(text, system.ADB_FROM_GOOGLE or "")
    except ElementTree.ParseError as error:
        raise ValueError(f"Google's list couldn't be read ({error})") from error
    if not tools:
        raise ValueError("Google's list has no adb for this computer")
    return tools


def fetch(tools: Tools, said: Callable[[int], None] | None = None) -> str:
    """adb fetched, checked and put in its place: where it is. `said(percent)` as it comes. Raises
    OSError or ValueError, leaving what was there as it was."""
    place = folder()
    new = place + ".new"
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(new)
    archive = os.path.join(new, "tools.zip")
    digest, had = hashlib.sha1(), 0
    try:
        with _open(tools.url) as reply, open(archive, "wb") as file:
            while chunk := reply.read(1 << 18):
                had += len(chunk)
                if had > tools.size:
                    break
                digest.update(chunk)
                file.write(chunk)
                if said:
                    said(100 * had // tools.size)
        if had != tools.size or digest.hexdigest() != tools.sha1:
            raise ValueError("What came isn't what Google's list says it is")
        with zipfile.ZipFile(archive) as inside:
            for item in inside.infolist():
                # (extract() keeps every file inside the folder, whatever its name says)
                path = inside.extract(item, new)
                if not item.is_dir() and item.external_attr >> 16 & 0o100:
                    os.chmod(path, 0o755)
        came = os.path.join(new, "platform-tools")
        if not any(os.path.isfile(os.path.join(came, name)) for name in ("adb", "adb.exe")):
            raise ValueError("There's no adb in what came")
        if os.path.isdir(place):
            shutil.rmtree(place)
        os.replace(came, place)
    except zipfile.BadZipFile as error:
        raise ValueError("What came couldn't be opened") from error
    finally:
        shutil.rmtree(new, ignore_errors=True)
    debug("adb", tools.version, "is in", place)
    return place


def offer(window, say: Callable[[str], None], done: Callable[[], None]):
    """Asks the person (on `window`) whether to fetch adb, Google's terms with it, and fetches it.
    `say(words)` tells how it goes; `done()` once it's there."""
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk

    def told(tools: Tools | str):
        if isinstance(tools, str):
            say(tools)
            return GLib.SOURCE_REMOVE
        dialog = Adw.AlertDialog(
            heading="Get adb from Google?",
            body=f"Handset reaches Android phones through adb, Google's own tool for them ({tools.megabytes} MB). "
                 "It comes from Google, and Handset keeps it in its own folder. These are Google's terms for it:")
        words = Gtk.Label(label=tools.terms, wrap=True, xalign=0, selectable=True, css_classes=["ada-subtext"])
        dialog.set_extra_child(Gtk.ScrolledWindow(child=words, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                  min_content_height=220, max_content_height=220))
        dialog.add_response("cancel", "Not now")
        dialog.add_response("fetch", "Agree and download")
        dialog.set_response_appearance("fetch", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, answer: answer == "fetch" and get(tools))
        dialog.present(window)
        return GLib.SOURCE_REMOVE

    def get(tools: Tools):
        say("Getting adb from Google…")

        def work():
            try:
                fetch(tools)
            except (OSError, ValueError) as error:
                GLib.idle_add(say, f"Couldn't get adb: {error}")
                return
            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def ask():
        try:
            tools = look()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            debug("Google's list of tools:", error)
            tools = "Couldn't reach Google for adb: check this computer's connection, and try again"
        GLib.idle_add(told, tools)

    threading.Thread(target=ask, daemon=True).start()
