"""Files to a nearby phone, anyone's: iPhones by AirDrop (airdrop.py, through Owly) and Android
phones by Quick Share (quickshare.py). Phones set up with Handset get files without a question
(drop them on the phone's window); this is for the others, whose person accepts on the phone.

A window lists the phones that answer while it's open, each a row: picking one sends the files
to it, and the row says how it goes (the code Quick Share shows, the progress, sent or not).
`handset --send FILE…`, Send to a nearby phone in a file manager's Open With, or the Phones window.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import look, nearby, system
from .log import debug

LOOK_S = 1800  # how long the window looks for phones (and holds the AirDrop radio) at most
HINT = ("iPhones show up with AirDrop set to Everyone for 10 minutes, and Android phones with Quick "
        "Share's visibility set to Everyone. Their screens need to be on.")
if system.NAME != "Linux":  # AirDrop is macOS's own there, in its own window, and Windows has none
    HINT = "Android phones show up with Quick Share's visibility set to Everyone. Their screens need to be on."


def files_words(paths: list[str]) -> tuple[str, str]:
    """The files, as the window's first row says them: what, and how big."""
    total = sum(os.path.getsize(path) for path in paths if os.path.isfile(path))
    what = os.path.basename(paths[0]) if len(paths) == 1 else f"{len(paths)} files"
    return what, nearby.size_words(total)


def device_icon(name: str, kind: str) -> str:
    lower = name.lower()
    if kind in ("laptop", "computer") or "mac" in lower:
        return "computer-symbolic"
    if kind == "tablet" or "ipad" in lower or "tablet" in lower:
        return "tablet-symbolic"
    return "phone-symbolic"


class DeviceRow(Adw.ActionRow):
    """A phone that answered: picked, it's sent the files; its subtitle says how that goes."""

    def __init__(self, way: str, found, kind: str, on_pick: Callable[[DeviceRow], None]):
        super().__init__(title=GLib.markup_escape_text(found.name), activatable=True)
        self.way, self.found, self.kind = way, found, kind
        self.base = "AirDrop" if way == "airdrop" else "Quick Share"
        self.set_subtitle(self.base)
        self.add_prefix(Gtk.Image(icon_name=device_icon(found.name, kind)))
        # Quick Share's 4-digit code, large: the other person checks their phone shows the same.
        self.code = Gtk.Label(visible=False, valign=Gtk.Align.CENTER,
                              tooltip_text="Their phone shows the same code")
        self.code.add_css_class("title-3")
        self.code.add_css_class("numeric")
        self.spinner = Adw.Spinner(visible=False)
        self.progress = Gtk.ProgressBar(visible=False, valign=Gtk.Align.CENTER, width_request=72)
        self.result = Gtk.Image(visible=False)
        self.cancel = Gtk.Button(icon_name="process-stop-symbolic", tooltip_text="Stop sending",
                                 valign=Gtk.Align.CENTER, visible=False)
        self.cancel.add_css_class("flat")
        for widget in (self.code, self.spinner, self.progress, self.result, self.cancel):
            self.add_suffix(widget)
        self.sending = None
        self.connect("activated", lambda _row: on_pick(self))

    def show(self, state: str, words: str, fraction: float | None = None, code: str | None = None):
        """How sending goes: "busy" (spinner), "progress", "done", "not", or "" (ready again);
        `code`, Quick Share's, while the other person is asked."""
        self.set_subtitle(GLib.markup_escape_text(f"{self.base} · {words}" if words else self.base))
        self.code.set_label(code or "")
        self.code.set_visible(bool(code))
        self.spinner.set_visible(state == "busy" and not code)
        self.progress.set_visible(state == "progress")
        if fraction is not None:
            self.progress.set_fraction(fraction)
        self.cancel.set_visible(state in ("busy", "progress"))
        self.set_activatable(state not in ("busy", "progress"))
        self.result.set_visible(state in ("done", "not"))
        if state in ("done", "not"):
            self.result.set_from_icon_name("object-select-symbolic" if state == "done" else "dialog-warning-symbolic")
            for css in ("success", "warning"):
                self.result.remove_css_class(css)
            self.result.add_css_class("success" if state == "done" else "warning")


class SendWindow(Adw.ApplicationWindow):
    def __init__(self, app, paths: list[str]):
        super().__init__(application=app, title="Send to a nearby phone", default_width=460, default_height=560)
        self.paths: list[str] = []
        self.name = nearby.computer_name()
        self.rows: dict[tuple[str, str], DeviceRow] = {}
        self.finders: dict[str, object] = {}
        self.troubles: dict[str, str] = {}
        self.airdrop_sends = 0

        self.page = look.Page("Send to a nearby phone", "Pick the files, then the phone")
        files = Adw.PreferencesGroup()
        self.files_row = Adw.ActionRow(use_markup=False)
        self.files_row.add_prefix(Gtk.Image(icon_name="document-send-symbolic"))
        self.choose_button = Gtk.Button(label="Choose files…", valign=Gtk.Align.CENTER)
        self.choose_button.connect("clicked", lambda _b: self.choose())
        self.files_row.add_suffix(self.choose_button)
        files.add(self.files_row)
        self.page.body.append(files)
        self.devices = Adw.PreferencesGroup(title="Nearby phones", description=HINT)
        self.looking = Adw.ActionRow(title="Looking for phones…", use_markup=False)
        self.looking_spinner = Adw.Spinner()
        self.looking.add_prefix(self.looking_spinner)
        self.devices.add(self.looking)
        self.page.body.append(self.devices)
        if system.NAME == "macOS":
            iphones = Adw.PreferencesGroup(title="iPhones and other Macs")
            row = Adw.ActionRow(title="Send with AirDrop", use_markup=False, activatable=True)
            row.add_css_class("ada-act")
            row.connect("activated", lambda _r: self._macs_airdrop())
            iphones.add(row)
            self.page.body.append(iphones)
        self.toasts = Adw.ToastOverlay(child=self.page.view)
        self.set_content(self.toasts)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._dropped)
        self.add_controller(drop)
        self.connect("close-request", self._closing)
        self.set_paths(paths)
        GLib.idle_add(self._start)

    # ---- The files -----------------------------------------------------------------------------

    def set_paths(self, paths: list[str]):
        paths = [os.path.abspath(path) for path in paths]
        folders = [path for path in paths if os.path.isdir(path)]
        paths = [path for path in paths if os.path.isfile(path)]
        if folders:
            self.say("Couldn't send folders: only files")
        self.paths = paths
        if paths:
            what, size = files_words(paths)
            self.files_row.set_title(what)
            self.files_row.set_subtitle(size)
        else:
            self.files_row.set_title("No files yet")
            self.files_row.set_subtitle("Choose files, or drop them here")

    def choose(self):
        dialog = Gtk.FileDialog(title="Send to a nearby phone", accept_label="Choose")
        dialog.open_multiple(self, None, self._chosen)

    def _chosen(self, dialog, result):
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # dismissed
        self.set_paths([f.get_path() for f in files if f.get_path()])

    def _dropped(self, _target, value, _x, _y) -> bool:
        paths = [f.get_path() for f in value.get_files() if f.get_path()]
        if paths:
            self.set_paths(paths)
        return bool(paths)

    def say(self, text: str):
        self.toasts.add_toast(Adw.Toast(title=text))

    # ---- Looking -------------------------------------------------------------------------------

    def _macs_airdrop(self):
        """macOS's own AirDrop window, with these files."""
        from .macapp import airdrop

        if not self.paths:
            self.choose()
        elif not airdrop(self.paths):
            self.say("Couldn't open AirDrop: turn on Wi-Fi and Bluetooth")

    def _start(self):
        from . import airdrop

        if system.NAME != "Linux":
            pass
        elif airdrop.available():
            finder = airdrop.Finder(self.name, lambda f: GLib.idle_add(self._found, "airdrop", f, ""),
                                    lambda found_id: GLib.idle_add(self._lost, "airdrop", found_id),
                                    lambda why: GLib.idle_add(self._down, "airdrop", why))
            problem = finder.start(LOOK_S)
            if problem:
                self.troubles["airdrop"] = problem
            else:
                self.finders["airdrop"] = finder
        else:
            self.troubles["airdrop"] = "Couldn't look for iPhones: AirDrop needs Owly (github.com/t4t5/owly)"
        try:
            from . import quickshare

            finder = quickshare.finder(lambda f: GLib.idle_add(self._found, "quickshare", f, f.kind),
                                       lambda found_id: GLib.idle_add(self._lost, "quickshare", found_id))
            problem = finder.start()
        except ImportError as error:
            finder, problem = None, str(error)
        if problem:
            self.troubles["quickshare"] = problem
        else:
            self.finders["quickshare"] = finder
        for way, why in self.troubles.items():
            debug(f"not looking by {way}:", why)
        self._say_troubles()
        return False

    def _say_troubles(self):
        ways = {"airdrop": "AirDrop", "quickshare": "Quick Share"}
        lines = [f"{ways[way]}: {why}" for way, why in self.troubles.items()]
        self.devices.set_description(HINT + ("\n\n" + "\n".join(lines) if lines else ""))
        if not self.finders:
            self.looking.set_title("Couldn't look for phones")
            self.looking_spinner.set_visible(False)

    def _found(self, way: str, found, kind: str):
        key = (way, found.id)
        row = self.rows.get(key)
        if row:  # found again: a phone that gave no name at first may give it now
            row.found = found
            row.set_title(GLib.markup_escape_text(found.name))
            return False
        row = DeviceRow(way, found, kind, self._pick)
        row.cancel.connect("clicked", lambda _b: row.sending and row.sending.cancel())
        self.rows[key] = row
        self.devices.add(row)
        self.looking.set_visible(False)
        return False

    def _lost(self, way: str, found_id: str):
        row = self.rows.get((way, found_id))
        if row and row.sending is None:
            self.rows.pop((way, found_id))
            self.devices.remove(row)
        self.looking.set_visible(not self.rows)
        return False

    def _down(self, way: str, why: str | None):
        self.finders.pop(way, None)
        if why:
            self.troubles[way] = why
            self._say_troubles()
        return False

    # ---- Sending -------------------------------------------------------------------------------

    def _pick(self, row: DeviceRow):
        if not self.paths:
            self.choose()
            return
        if row.sending:
            return
        if row.way == "airdrop":
            from . import airdrop

            send = airdrop.Send(row.found, list(self.paths), self.name,
                                lambda kind, value: GLib.idle_add(self._event, row, kind, value))
            self.airdrop_sends += 1
            if self.finders.get("airdrop"):
                self.finders["airdrop"].pause()
        else:
            from . import quickshare

            send = quickshare.Send(row.found, list(self.paths), self.name,
                                   lambda kind, value: GLib.idle_add(self._event, row, kind, value))
        row.sending = send
        row.show("busy", "Connecting…")
        send.start()

    def _event(self, row: DeviceRow, kind: str, value):
        if kind == "connecting":
            row.show("busy", "Connecting…")
        elif kind == "asking":
            row.show("busy", "Waiting for them to accept", code=value or None)
        elif kind == "progress":
            sent, total = value
            fraction = sent / total if total else 1.0
            row.show("progress", f"Sending… {round(fraction * 100)}%", fraction)
        else:
            row.sending = None
            if row.way == "airdrop":
                self.airdrop_sends -= 1
                if not self.airdrop_sends and self.finders.get("airdrop"):
                    self.finders["airdrop"].resume()
            if kind == "done":
                row.show("done", "Sent")
            elif kind == "declined":
                row.show("not", "Declined")
            else:
                why = str(value or "it didn't go")
                row.show("not", "Stopped" if why == "cancelled" else f"Couldn't send: {why}")
        return False

    def _closing(self, _window):
        for row in self.rows.values():
            if row.sending:
                row.sending.cancel()
        for finder in self.finders.values():
            finder.stop()
        self.finders = {}
        return False


def open_window(app, paths: list[str]) -> SendWindow:
    window = SendWindow(app, paths)
    window.present()
    if not paths:
        window.choose()
    return window
