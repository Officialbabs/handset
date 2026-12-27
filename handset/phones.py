"""Handset's own window: the phones it knows (each with a page: show it, its apps, its sound,
forget it), setting a new one up, Handset's settings, and what this computer has for it.

Where the desktop has a phone service (Ada's), phones are set up there and listed here as it
knows them; elsewhere Handset finds them itself (finder.py) and sets them up here (pairing.py).
"""

from __future__ import annotations

import os
import shutil
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import look, system  # noqa: E402
from .log import debug  # noqa: E402
from .service import Phone, has_service, status_line, watch  # noqa: E402

# Settings with a switch here: (key, title, subtitle). Each is on unless it says false.
SWITCHES = (
    ("phone_notifications", "Notifications",
     "The phones' notifications on this computer; selecting one opens its app"),
    ("auto_pause", "One thing playing at a time",
     "A phone or this computer starting to play pauses the others"),
    ("pop_out_apps", "Opened apps in windows of their own",
     "An Android app another app opens comes out into its own window"),
    ("desktop_layout", "Android apps in desktop layout",
     "An Android app in a window of its own lays out as on a tablet or computer; "
     "each app can go back to its phone layout from its window's menu"),
    ("phone_files", "Phone files in the file manager",
     "Each connected phone as a folder in Phones, in your home folder"),
)
# The ones that need a part of Handset not every system has (system.HAS): the rest are offered anywhere.
NEEDS = {"phone_notifications": "notifications", "auto_pause": "auto_pause", "phone_files": "files_folder"}


# A window this wide or less: a phone's button goes under its words, which it would leave no room.
NARROW = 480


def offered(key: str) -> bool:
    """Whether a switch does anything on this system."""
    return NEEDS.get(key) is None or NEEDS[key] in system.HAS


def autostart_path() -> str:
    from . import APP_ID

    config = system.config_dir()
    return os.path.join(config, "autostart", f"{APP_ID}.Sync.desktop")


def starts_at_sign_in() -> bool:
    """Whether the sync starts at sign-in: its autostart entry is there and not hidden (on macOS and
    Windows, whatever they keep of it)."""
    if system.NAME != "Linux":
        return bool(system.starts_at_sign_in())
    entry = GLib.KeyFile()
    try:
        entry.load_from_file(autostart_path(), GLib.KeyFileFlags.KEEP_COMMENTS)
    except GLib.Error:
        return False
    try:
        return not entry.get_boolean("Desktop Entry", "Hidden")
    except GLib.Error:
        return True


def start_at_sign_in(wanted: bool) -> bool:
    """Hides or shows the sync's autostart entry (install.sh makes it); False when there's none."""
    if system.NAME != "Linux":
        from .apps import command

        system.start_at_sign_in(wanted, [*command(), "--sync"])
        return True
    entry = GLib.KeyFile()
    try:
        entry.load_from_file(autostart_path(), GLib.KeyFileFlags.KEEP_COMMENTS)
    except GLib.Error:
        return False
    entry.set_boolean("Desktop Entry", "Hidden", not wanted)
    entry.save_to_file(autostart_path())
    return True


def checks() -> list[tuple[str, bool, str]]:
    """What this computer has for the phones: (what, there, words). Slow-ish: off the main loop."""
    from . import android, finder, iphone
    from .decoder import hardware

    if system.NAME != "Linux":
        return packaged_checks()
    found = []
    found.append(("Android phones", bool(android.adb_binary()),
                  "adb is here" if android.adb_binary() else "Install adb (android-tools) to reach Android phones"))
    version = android.scrcpy_version()
    found.append(("Android apps and sound", bool(version),
                  f"scrcpy {version} is here" if version else
                  "Run Handset's install.sh for apps in their own windows, sound here, and the smoothest picture"))
    usbmuxd = os.path.exists(finder.USBMUXD)
    found.append(("iPhones by cable", usbmuxd, "usbmuxd is running" if usbmuxd else
                  "Install usbmuxd (and plug an iPhone in) to reach iPhones"))
    helper = iphone.helper_binary()
    found.append(("Handset's iPhone helper", bool(helper), "Built and in place" if helper else
                  "Run ./install.sh in Handset's folder to build it (it needs Rust)"))
    gpu = hardware("h264") and hardware("h265")
    found.append(("Video on the graphics card", gpu, "The phones' pictures are decoded by the graphics card"
                  if gpu else "Install your graphics card's VA-API driver for a lighter, smoother picture"))
    bluez = False
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
        bluez = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                              "NameHasOwner", GLib.Variant("(s)", ("org.bluez",)), GLib.VariantType("(b)"),
                              Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
    except GLib.Error:
        pass
    found.append(("Bluetooth", bluez, "For an iPhone's notifications and sound" if bluez else
                  "Turn Bluetooth on for an iPhone's notifications and sound"))
    from . import airdrop, quickshare

    owly = airdrop.available()
    found.append(("AirDrop", owly, "Owly is here, for AirDrop with iPhones" if owly else
                  "Install Owly (github.com/t4t5/owly) for AirDrop with iPhones"))
    missing = quickshare.crypto_missing()
    found.append(("Quick Share", not missing, "For Quick Share with Android phones" if not missing else
                  "Install Python's cryptography package for Quick Share with Android phones"))
    return found


def packaged_checks() -> list[tuple[str, bool, str]]:
    """The same on macOS and Windows, where everything but adb comes in Handset itself."""
    from . import android
    from .decoder import hardware

    adb, version, gpu = android.adb_binary(), android.scrcpy_version(), hardware("h264")
    found = [("Android phones", bool(adb), "adb is here" if adb else "Get adb from Google to reach Android phones"),
             ("Android apps and sound", bool(version), f"scrcpy {version} is here" if version else system.missing(""))]
    if "iphone" in system.HAS:
        from .iphone import helper_binary

        there, helper = system.iphones(), helper_binary()
        found.append(("iPhones", bool(there and helper), system.missing("") if not helper else
                      "Apple's iPhone service is running" if there else system.IPHONES_NEED))
    found.append(("Video on the graphics card", gpu, "The phones' pictures are decoded by the graphics card" if gpu else
                  "This computer's processor decodes the phones' pictures"))
    return found


def phone_picture(phone: Phone, size: int, **props) -> Gtk.Image:
    """The phone's own icon (as its entry has: Android's robot, an iPhone's plain screen)."""
    from gi.repository import Gdk

    from .apps import phone_icon

    texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(phone_icon(phone.name, phone.platform, size * 2)))
    return Gtk.Image(paintable=texture, pixel_size=size, css_classes=["ada-picture"], **props)


def words_box(row: Adw.ActionRow) -> Gtk.Box | None:
    """Where a row keeps its title and subtitle (libadwaita's box.title, as look.css knows it)."""
    child = row.get_child().get_first_child()
    while child and not (isinstance(child, Gtk.Box) and child.has_css_class("title")):
        child = child.get_next_sibling()
    return child


def action_row(title: str, icon: str | None, act, cue: str | None = None, destructive: bool = False) -> Adw.ActionRow:
    """A row that does something when selected. One that acts at once has no glyph at its end and its
    words in the accent (red when it destroys); one that opens a page ends in a chevron, one that
    opens another app in the external-link mark (`cue`)."""
    row = Adw.ActionRow(title=title, use_markup=False, activatable=True)
    row.add_css_class("ada-act-bad" if destructive else "ada-act")
    if icon:
        row.add_prefix(Gtk.Image(icon_name=icon))
    if cue:
        row.add_suffix(Gtk.Image(icon_name=cue))
        row.remove_css_class("ada-act")
    row.connect("activated", lambda _r: act())
    return row


def ago(when: float | None) -> str:
    """When it was, in a few words: "3 min ago", "Yesterday, 18:02", "12 October at 09:15"."""
    if not when:
        return "Not yet"
    import time

    seconds = time.time() - when
    if seconds < 90:
        return "Just now"
    if seconds < 3600:
        return f"{round(seconds / 60)} min ago"
    if seconds < 6 * 3600:
        hours = round(seconds / 3600)
        return f"{hours} hour{'s' if hours > 1 else ''} ago"
    moment = GLib.DateTime.new_from_unix_local(int(when))
    today = GLib.DateTime.new_now_local()
    if moment.get_day_of_year() == today.get_day_of_year() and moment.get_year() == today.get_year():
        return moment.format("Today, %H:%M")
    if today.add_days(-1).get_day_of_year() == moment.get_day_of_year():
        return moment.format("Yesterday, %H:%M")
    return moment.format("%-d %B at %H:%M")


def battery_words(phone: Phone) -> str:
    if phone.battery is None:
        return ""
    words = f"{phone.battery}%" + (", charging" if phone.charging and phone.online else "")
    return words if phone.online else f"{words} when last seen"


class BluetoothState:
    """Which phones are connected to this computer over Bluetooth (BlueZ), as it changes:
    `on_change()` then. A phone is its paired device by the address it shares its notifications
    by (an iPhone), or by its name."""

    def __init__(self, on_change):
        self.on_change = on_change
        self.devices: list[tuple[str, str, bool]] = []  # paired: (address, name, connected)
        self.signals: list[int] = []
        self.timer = 0
        self.bus = None
        if "bluetooth" not in system.HAS or system.NAME != "Linux":
            return
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
        except GLib.Error:
            return
        self.signals.append(self.bus.signal_subscribe("org.bluez", "org.freedesktop.DBus.Properties",
                                                      "PropertiesChanged", None, "org.bluez.Device1",
                                                      Gio.DBusSignalFlags.NONE, lambda *_a: self._soon()))
        for signal in ("InterfacesAdded", "InterfacesRemoved"):
            self.signals.append(self.bus.signal_subscribe("org.bluez", "org.freedesktop.DBus.ObjectManager", signal,
                                                          "/", None, Gio.DBusSignalFlags.NONE, lambda *_a: self._soon()))
        self._read()

    def stop(self):
        for signal in self.signals:
            self.bus.signal_unsubscribe(signal)
        self.signals = []
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0

    def _soon(self):
        if not self.timer:
            self.timer = GLib.timeout_add(300, self._read)

    def _read(self):
        self.timer = 0
        self.bus.call("org.bluez", "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", None,
                      GLib.VariantType("(a{oa{sa{sv}}})"), Gio.DBusCallFlags.NONE, 5000, None, self._got, None)
        return GLib.SOURCE_REMOVE

    def _got(self, bus, result, _data):
        try:
            objects = bus.call_finish(result).unpack()[0]
        except GLib.Error:
            return
        devices = []
        for interfaces in objects.values():
            device = interfaces.get("org.bluez.Device1")
            if device and device.get("Paired"):
                devices.append((device.get("Address", ""), device.get("Alias") or device.get("Name") or "",
                                bool(device.get("Connected"))))
        if devices != self.devices:
            self.devices = devices
            self.on_change()

    def state(self, phone: Phone) -> str | None:
        """"connected", "paired" (not now), or None (not paired with this computer)."""
        from .appsync import known_iphones

        known = known_iphones() if phone.platform == "ios" else set()
        for address, name, connected in self.devices:
            if address in known or (name and name.casefold() == phone.name.casefold()):
                return "connected" if connected else "paired"
        return None


BLUETOOTH = {"connected": ("bluetooth-active-symbolic", "Connected over Bluetooth"),
             "paired": ("bluetooth-disconnected-symbolic", "Paired, not connected over Bluetooth now")}


def height() -> int:
    """How tall the window opens: no taller than its desktop, where that isn't seen to (Windows)."""
    monitors = Gdk.Display.get_default().get_monitors() if system.NAME == "Windows" else None
    if not monitors or not monitors.get_n_items():
        return 700
    geometry = monitors.get_item(0).get_geometry()
    return min(700, system.desk(geometry.width, geometry.height)[1])


class PhonesWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Handset", default_width=520, default_height=height())
        self.set_size_request(360, 400)
        self.settings = app.settings
        self.own = not has_service()
        self.phones: list[Phone] = []
        self.rows: list[Gtk.Widget] = []
        self.waiting_rows: list[Gtk.Widget] = []
        self.pages: dict[str, PhonePage] = {}
        self.narrow = False
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(f"max-width: {NARROW}sp"))
        narrow.connect("apply", lambda _b: self._narrowed(True))
        narrow.connect("unapply", lambda _b: self._narrowed(False))
        self.add_breakpoint(narrow)

        self.nav = Adw.NavigationView()
        self.toasts = Adw.ToastOverlay(child=self.nav)
        self.set_content(self.toasts)

        self.page = look.Page("Phones")
        # The bar's one action; with no phones yet the list's own row offers it, so the bar has none.
        self.add_button = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add a phone", visible=False)
        self.add_button.update_property([Gtk.AccessibleProperty.LABEL], ["Add a phone"])
        self.add_button.connect("clicked", lambda _b: self.add_phone())
        self.page.header.pack_end(self.add_button)
        self.phones_group = Adw.PreferencesGroup()
        self.page.body.append(self.phones_group)
        self.waiting_group = Adw.PreferencesGroup(title="Plugged in, not ready yet", visible=False)
        self.page.body.append(self.waiting_group)
        self.page.body.append(self._settings_group())
        if "nearby" in system.HAS:
            self.page.body.append(self._nearby_group())
        self.computer = Adw.PreferencesGroup(title="This computer")
        self.page.body.append(self.computer)
        self.nav.add(Adw.NavigationPage(title="Handset", tag="phones", child=self.page.view))

        self.bluetooth = BluetoothState(self._bluetooth_changed)
        self._fill_phones()
        self.watch = watch(self._phones_changed)
        self.watch.start()
        self.connect("close-request", self._closing)
        self.checked: list[Gtk.Widget] = []
        self._check_again()
        self.waiting_timer = GLib.timeout_add_seconds(1, self._fill_waiting) if self.own else 0

    def say(self, text: str):
        self.toasts.add_toast(Adw.Toast(title=text))

    def _closing(self, _window):
        self.watch.stop()
        self.bluetooth.stop()
        if self.waiting_timer:
            GLib.source_remove(self.waiting_timer)
            self.waiting_timer = 0
        return False

    # ---- The phones -------------------------------------------------------------------------

    def _phones_changed(self, phones: list[Phone]):
        self.phones = phones
        self._fill_phones()
        for phone_id, page in list(self.pages.items()):
            page.update(next((p for p in phones if p.id == phone_id), None))
        self._fill_waiting()

    def _bluetooth_changed(self):
        self._fill_phones()
        for page in self.pages.values():
            page.update(page.phone)

    def _narrowed(self, narrow: bool):
        self.narrow = narrow
        self._fill_phones()

    def _fill_phones(self):
        for row in self.rows:
            self.phones_group.remove(row)
        self.rows = [self._row(phone) for phone in self.phones]
        if not self.rows:
            from .adbtool import needed

            empty = Adw.ActionRow(title="No phones yet", use_markup=False,
                                  subtitle="Add one to show it here, with its apps and files")
            add = Gtk.Button(label="Add a phone…", valign=Gtk.Align.CENTER)
            if needed():
                debug("no phones, and no adb to reach one with")
                empty.set_title("One thing to get first")
                empty.set_subtitle("Handset reaches Android phones through adb, a small tool of Google's")
                add.set_label("Get adb…")
            add.connect("clicked", lambda _b: self.add_phone())
            empty.add_suffix(add)
            self.rows = [empty]
        for row in self.rows:
            self.phones_group.add(row)
        self.add_button.set_visible(bool(self.phones))
        app = self.get_application()
        connected = sum(1 for phone in self.phones if phone.online and app.is_connected(phone.id))
        count = len(self.phones)
        self.page.set_subtext(f"{count} phone{'s' if count != 1 else ''}, {connected} connected" if count else "")

    def _row(self, phone: Phone) -> Adw.ActionRow:
        """One phone: its icon, name and how it's connected (a click opens its page); while it's
        connected, the button that shows it: at the row's end, or in a narrow window under the words."""
        app = self.get_application()
        words = " · ".join(x for x in (phone.model if phone.model != phone.name else "",
                                       phone.problem or status_line(phone),
                                       battery_words(phone) if phone.online else "") if x)
        row = Adw.ActionRow(title=phone.name, subtitle=words, use_markup=False, activatable=True)
        row.add_prefix(phone_picture(phone, 40))
        connected = app.is_connected(phone.id)
        show = sign = None
        if connected:
            show = Gtk.Button(valign=Gtk.Align.CENTER, label="Show", tooltip_text=f"Show {phone.name}")
            show.connect("clicked", lambda _b, p=phone.id: app.open_window(p))
        state = self.bluetooth.state(phone)
        if state:
            icon, tip = BLUETOOTH[state]
            sign = Gtk.Image(icon_name=icon, tooltip_text=tip)
        box = words_box(row) if self.narrow and show else None
        if box:
            under = Gtk.Box(spacing=8, margin_top=8, css_classes=["ada-under"])
            under.append(show)
            if sign:
                under.append(sign)
            box.append(under)
        else:
            for part in (sign, show):
                if part:
                    row.add_suffix(part)
        # The row switches and opens a page: two targets, the switch and the rest of the row.
        switch = Gtk.Switch(active=connected, valign=Gtk.Align.CENTER,
                            tooltip_text="Connected" if connected else "Not connected")
        switch.update_property([Gtk.AccessibleProperty.LABEL], [f"Connect {phone.name}"])
        switch.connect("notify::active", lambda s, _p, p=phone.id:
                       app.is_connected(p) != s.get_active() and app.choose_phone(p, connected=s.get_active()))
        row.add_suffix(switch)
        row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        row.connect("activated", lambda _r, p=phone.id: self.show_phone_page(p))
        return row

    def _fill_waiting(self):
        """Phones plugged in that can't be used yet, and why (Handset's own finder only)."""
        from .finder import Subscription

        hub = Subscription.hub
        waiting = dict(hub.waiting) if hub else {}
        for row in self.waiting_rows:
            self.waiting_group.remove(row)
        self.waiting_rows = []
        for key, why in sorted(waiting.items()):
            kind, _, ident = key.partition(":")
            phone = next((p for p in self.phones if p.id == ident), None)
            name = phone.name if phone else ("An iPhone" if kind == "ios" else "An Android phone")
            row = Adw.ActionRow(title=name, subtitle=why, use_markup=False)
            row.add_prefix(Gtk.Image(icon_name="phone-symbolic"))
            if kind == "ios" and phone:
                button = Gtk.Button(label="Set up…", valign=Gtk.Align.CENTER)
                button.connect("clicked", lambda _b, p=phone: self.add_phone("ios", p))
                row.add_suffix(button)
            self.waiting_rows.append(row)
            self.waiting_group.add(row)
        self.waiting_group.set_visible(bool(self.waiting_rows))
        return GLib.SOURCE_CONTINUE

    def show_phone_page(self, phone_id: str):
        phone = next((p for p in self.phones if p.id == phone_id), None)
        if phone is None:
            return
        page = self.pages.get(phone_id)
        if page is None:
            page = PhonePage(self, phone)
            self.pages[phone_id] = page
            page.connect("hidden", lambda _p, i=phone_id: self.pages.pop(i, None))
        self.nav.push(page)

    def add_phone(self, kind: str | None = None, phone: Phone | None = None):
        """Adding a phone: where the desktop sets phones up itself, its settings (Ada's Settings ›
        Phones); elsewhere Handset's own steps."""
        from .service import open_phone_settings

        if not self.own:
            if not open_phone_settings():
                self.say("Set phones up in the desktop's settings, under Phones")
            return
        from . import adbtool
        from .addphone import AddPhoneDialog

        if adbtool.needed() and kind != "ios":  # without it there's no Android phone to add
            adbtool.offer(self, self.say, lambda: self._adb_came(kind, phone))
            return
        AddPhoneDialog(self, kind, phone).present(self)

    def _adb_came(self, kind: str | None, phone: Phone | None):
        from .service import refresh_all

        self._check_again()
        refresh_all()  # the windows that said it was missing
        self.say("adb is here: now add your phone")
        self.add_phone(kind, phone)
        return GLib.SOURCE_REMOVE

    # ---- Settings ---------------------------------------------------------------------------

    def _settings_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Settings")
        for key, title, subtitle in SWITCHES:
            if not offered(key):
                continue
            row = Adw.SwitchRow(title=title, subtitle=subtitle, active=self.settings.get(key, True) is not False)
            row.connect("notify::active", self._switched, key)
            group.add(row)
        if "background" in system.HAS and (system.NAME != "Linux" or os.path.exists(autostart_path())):
            row = Adw.SwitchRow(title="Start at sign-in", active=starts_at_sign_in(),
                                subtitle="Phone apps among yours, notifications and media controls, "
                                         "without Handset's window open")
            row.connect("notify::active", self._sign_in_switched)
            group.add(row)
        return group

    def _nearby_group(self) -> Adw.PreferencesGroup:
        """Files with anyone's phone nearby, by AirDrop and Quick Share (nearby.py, sendnearby.py):
        no setting up, and the other side accepts."""
        group = Adw.PreferencesGroup(title="Nearby phones", description=(
            "Quick Share with Android phones, anyone's: each file is accepted on the other side"
            if system.NAME == "Windows" else
            "AirDrop with iPhones and Quick Share with Android phones, anyone's: each file is accepted on the other side"))
        for title, subtitle, label, act in (
                ("Send to a nearby phone", "Pick the files, then the phone", "Send…",
                 lambda _b: self.get_application().send_nearby([])),
                ("Receive from nearby phones", "This computer shows up in their share sheet for 10 minutes"
                 if system.NAME != "macOS" else "Android phones see this Mac for 10 minutes; AirDrop is always the Mac's own",
                 "Receive", self._receive)):
            row = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False)
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.connect("clicked", act)
            row.add_suffix(button)
            row.set_activatable_widget(button)
            group.add(row)
        return group

    def _receive(self, _button):
        from .appsync import ask_to_receive, start_if_needed

        start_if_needed()
        ask_to_receive()
        self.say("Visible to nearby phones for 10 minutes")

    def _switched(self, row, _param, key: str):
        from .window import save_settings

        self.settings[key] = row.get_active()
        save_settings(self.settings)

    def _sign_in_switched(self, row, _param):
        from .appsync import start_if_needed

        start_at_sign_in(row.get_active())
        if row.get_active():
            start_if_needed()

    # ---- This computer ----------------------------------------------------------------------

    def _check_again(self):
        threading.Thread(target=lambda: GLib.idle_add(self._checked, checks()), daemon=True).start()

    def _checked(self, found: list[tuple[str, bool, str]]):
        for row in self.checked:
            self.computer.remove(row)
        self.checked = []
        for what, there, words in found:
            row = Adw.ActionRow(title=what, subtitle=words, use_markup=False)
            icon = Gtk.Image(icon_name="object-select-symbolic" if there else "dialog-warning-symbolic")
            icon.add_css_class("success" if there else "warning")
            row.add_suffix(icon)
            self.checked.append(row)
            self.computer.add(row)
        return GLib.SOURCE_REMOVE


class PhonePage(Adw.NavigationPage):
    """One phone: how it's connected, showing it, its apps, its sound here, forgetting it."""

    def __init__(self, window: PhonesWindow, phone: Phone):
        super().__init__(title=phone.name, tag=f"phone-{phone.id}")
        self.window = window
        self.phone = phone
        self.page = look.Page(phone.name)
        body = self.page.body
        # The phone's own picture sits under its name and words, bare.
        body.append(phone_picture(phone, 72, halign=Gtk.Align.START, margin_bottom=8))

        top = Adw.PreferencesGroup()
        app = window.get_application()
        self.connected = Adw.SwitchRow(title="Connected", active=app.is_connected(phone.id),
                                       subtitle="Handset uses this phone: its window, "
                                                + ("notifications, " if "notifications" in system.HAS else "")
                                                + "clipboard and sound. Off, it leaves the phone alone")
        self.connected.connect("notify::active", lambda row, _p: app.is_connected(self.phone.id) != row.get_active()
                               and app.choose_phone(self.phone.id, connected=row.get_active()))
        top.add(self.connected)
        self.wifi_on = Adw.SwitchRow(title="Over Wi-Fi", active=app.over_wifi(phone.id),
                                     subtitle="Off: only by its cable")
        self.wifi_on.connect("notify::active", lambda row, _p: app.over_wifi(self.phone.id) != row.get_active()
                             and app.choose_phone(self.phone.id, wifi=row.get_active()))
        top.add(self.wifi_on)
        body.append(top)

        about = Adw.PreferencesGroup(title="About")
        self.about = {}
        for key, title in (("battery", "Battery"), ("system", "System"), ("seen", "Last connected"),
                           ("bluetooth", "Bluetooth")):
            if key == "bluetooth" and ("bluetooth" not in system.HAS or system.NAME != "Linux"):
                continue
            row = Adw.ActionRow(title=title, use_markup=False)  # a fact: its value in sub, no click
            value = Gtk.Label(css_classes=["ada-value"], ellipsize=3, selectable=True)
            row.add_suffix(value)
            self.about[key] = value
            about.add(row)
        body.append(about)

        use = Adw.PreferencesGroup()
        use.add(action_row("Show the phone", "video-display-symbolic", lambda: window.get_application().open_window(self.phone.id)))
        apps = action_row("Apps", "view-app-grid-symbolic", self._apps, cue="go-next-symbolic")
        use.add(apps)
        self.files = action_row(f"Open in {system.FILES}", "folder-symbolic", self._open_files, cue="adw-external-link-symbolic")
        self.files.set_visible("files_folder" in system.HAS)
        use.add(self.files)
        body.append(use)

        here = Adw.PreferencesGroup(title="On this computer")
        sound = window.get_application().sound
        self.sound = Adw.SwitchRow(title="Play sound here", active=bool(sound and sound.is_on(phone.id)),
                                   subtitle="The phone's sound on this computer while a window shows it"
                                   + (", its calls too" if phone.platform == "ios" else ""))
        self.sound.connect("notify::active", self._sound_switched)
        here.add(self.sound)
        # An iPhone's sound comes over Bluetooth, which macOS keeps for itself.
        self.sound.set_visible(phone.platform != "ios" or "bluetooth" in system.HAS)
        if phone.platform == "ios" and "bluetooth" in system.HAS:
            pair = Adw.ActionRow(title="Notifications over Bluetooth", use_markup=False,
                                 subtitle="Pair the iPhone with this computer once, from its Bluetooth settings")
            button = Gtk.Button(label="Pair…", valign=Gtk.Align.CENTER)
            button.connect("clicked", lambda _b: self._pair_bluetooth())
            pair.add_suffix(button)
            here.add(pair)
        body.append(here)

        # Turning adb to Wi-Fi by the cable: Handset's own phones; on a desktop with a phone
        # service, an Android phone the service has no Wi-Fi for (it looked for it on wlan0 alone,
        # say), so it works over Wi-Fi anyway.
        from .service import CABLE_ONLY

        if phone.platform == "android" and (window.own or (not phone.wifi and phone.problem != CABLE_ONLY)):
            wifi = Adw.PreferencesGroup()
            self.wifi = action_row("Use over Wi-Fi too", "network-wireless-symbolic", self._wifi)
            wifi.add(self.wifi)
            body.append(wifi)
        else:
            self.wifi = None
        if window.own:
            # What removes or resets comes last, in a group of its own, in red words.
            setup = Adw.PreferencesGroup()
            if phone.platform == "ios":
                setup.add(action_row("Set up again…", None, lambda: window.add_phone("ios", self.phone)))
            setup.add(action_row("Forget this phone", None, self._forget, destructive=True))
            body.append(setup)

        self.set_child(self.page.view)
        self.update(phone)

    def update(self, phone: Phone | None):
        if phone is None:
            self.page.set_subtext("Forgotten")
            return
        self.phone = phone
        if self.wifi is not None:
            self.wifi.set_visible(phone.usb)
        app = self.window.get_application()
        self.connected.set_active(app.is_connected(phone.id))  # switched in its window, say
        self.wifi_on.set_active(app.over_wifi(phone.id))
        self.about["battery"].set_label(battery_words(phone) or "Not known")
        self.about["system"].set_label(phone.system_name or "Not known yet")
        self.about["seen"].set_label("Now" if phone.online else ago(phone.last_seen))
        if "bluetooth" in self.about:
            bluetooth = self.window.bluetooth.state(phone)
            self.about["bluetooth"].set_label({"connected": "Connected", "paired": "Not connected"}.get(
                bluetooth, "Not paired with this computer"))
        self.set_title(phone.name)
        self.page.set_title(phone.name)
        self.page.set_subtext(" · ".join(x for x in (phone.model if phone.model != phone.name else "",
                                                     phone.problem or status_line(phone)) if x))

    def _wifi(self):
        """adb turned to Wi-Fi by its cable, and the address remembered (it lasts until the phone
        restarts; plugged in again, it's turned on again here)."""
        from . import android
        from .finder import Subscription
        from .pairing import wifi_by_cable

        self.wifi.set_sensitive(False)
        phone = self.phone

        def work():
            serial = android.find_serial(phone.id)
            done = wifi_by_cable(serial) if serial else f"Couldn't use {phone.name} over Wi-Fi: it isn't connected"
            GLib.idle_add(finished, done)

        def finished(done):
            self.wifi.set_sensitive(True)
            if isinstance(done, str):
                self.window.say(done)
                return
            if Subscription.hub:
                Subscription.hub.remember_address(phone.id, *done)
            self.window.say(f"{phone.name} works over Wi-Fi too, until it restarts")

        threading.Thread(target=work, daemon=True).start()

    def _open_files(self):
        """The phone's folder (~/Phones/NAME) in the file manager."""
        from .phonefs import mounted_folder

        folder = mounted_folder(self.phone.name)
        if not folder:
            self.window.say(f"Couldn't open {self.phone.name}'s folder: connect it, and turn on Phone files in Settings")
            return
        Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(folder).get_uri(), None)

    def _apps(self):
        from .appsdialog import AppsDialog

        AppsDialog(self.window, self.phone).present(self.window)

    def _sound_switched(self, row, _param):
        app = self.window.get_application()
        if not app.sound:
            return
        app.sound.choose(self.phone.id, row.get_active(), app.window_for(self.phone.id))

    def _pair_bluetooth(self):
        from .appsync import ask_to_pair_iphone, start_if_needed

        start_if_needed()
        if system.NAME == "Windows":  # Windows pairs from its own settings, and finds the phone there
            Gio.AppInfo.launch_default_for_uri("ms-settings:bluetooth", None)
            self.window.say("Open Bluetooth on the iPhone too, then add it here. Allow notifications when it asks")
            return
        ask_to_pair_iphone()
        self.window.say("On the iPhone: Settings › Bluetooth, then choose this computer")

    def _forget(self):
        dialog = Adw.AlertDialog(heading=f"Forget {self.phone.name}?",
                                 body="It goes from Handset's phones"
                                      + (", and its apps from your apps" if "launchers" in system.HAS else "")
                                      + ". Plugged in again, it comes back.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("forget", "Forget")
        dialog.set_response_appearance("forget", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._forget_answered)
        dialog.present(self.window)

    def _forget_answered(self, _dialog, response: str):
        if response != "forget":
            return
        from . import apps
        from .finder import Subscription, forget

        phone_id = self.phone.id
        for app in apps.entries(phone_id):
            apps.remove_entry(phone_id, app.app)
        if Subscription.hub:
            Subscription.hub.forget(phone_id)
        else:
            forget(phone_id)
        debug("forgot", phone_id)
        self.window.nav.pop()
        self.window.say(f"{self.phone.name} is forgotten")
