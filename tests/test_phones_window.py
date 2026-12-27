"""Handset's own window offers what the system it's on has: everything on Linux, and on macOS and
Windows nothing that does nothing there."""

import importlib
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from handset import addphone, adbtool, phones, system  # noqa: E402
from handset.service import Phone  # noqa: E402

DISPLAY = Gtk.init_check()
PIXEL = Phone(id="FAKE7", name="Pixel 7", platform="android", online=True, usb=True, wifi=False, ada_allowed=False,
              ada_doing=None, ada_paused=False, problem=None, model="Pixel 7")


def words(widget, found=None):
    """Every title, label and tooltip shown in a widget."""
    found = [] if found is None else found
    if not widget.get_visible():
        return found
    if isinstance(widget, Adw.PreferencesRow):
        found.append(widget.get_title())
        if isinstance(widget, Adw.ActionRow):
            found.append(widget.get_subtitle() or "")
    if isinstance(widget, Gtk.Label):
        found.append(widget.get_label())
    if isinstance(widget, Gtk.Button) and widget.get_label():
        found.append(widget.get_label())
    child = widget.get_first_child()
    while child:
        words(child, found)
        child = child.get_next_sibling()
    return found


def inside(widget):
    """Every widget in a widget."""
    child = widget.get_first_child()
    while child:
        yield child
        yield from inside(child)
        child = child.get_next_sibling()


def widen(window, width):
    """An open window made this wide: on Windows as a person's drag does it, for a new default size
    leaves an open window as it is there."""
    if sys.platform != "win32":
        window.set_default_size(width, window.get_height())
        return
    import ctypes
    from ctypes import wintypes
    user, box, there = ctypes.windll.user32, wintypes.RECT(), []
    kind = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumThreadWindows(ctypes.windll.kernel32.GetCurrentThreadId(),
                           kind(lambda handle, _: there.append(wintypes.HWND(handle)) or True), 0)
    handle, = (each for each in there if user.IsWindowVisible(each))
    user.GetWindowRect(handle, ctypes.byref(box))
    more = round((width - window.get_width()) * window.get_surface().get_scale())
    size_only = 0x0002 | 0x0004 | 0x0010  # SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE
    user.SetWindowPos(handle, None, 0, 0, box.right - box.left + more, box.bottom - box.top, size_only)


def turn(done, seconds=5):
    """GLib's main loop until `done()`, or for so long."""
    context, end = GLib.MainContext.default(), time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        context.iteration(False)
        time.sleep(0.005)
    return done()


class FakeWatch:
    def start(self):
        pass

    def stop(self):
        pass


@unittest.skipUnless(DISPLAY, "no display")
class OfferedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Adw.Application(application_id="io.github.Officialbabs.HandsetTestWindow")
        cls.app.settings, cls.app.sound = {}, None
        cls.app.is_connected = cls.app.over_wifi = lambda _phone: True
        cls.app.register(None)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in (mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": folder.name, "HANDSET_PHONES": "own",
                                                   "HANDSET_ADB": "/bin/true"}),
                      mock.patch.object(phones, "watch", lambda _changed: FakeWatch()),
                      mock.patch.object(phones.Gio, "bus_get_sync", side_effect=GLib.Error),  # never the real Bluetooth
                      mock.patch.object(addphone, "watch", lambda _changed: FakeWatch())):
            patch.start()
            self.addCleanup(patch.stop)

    def on(self, name):
        module = importlib.import_module(f"handset.system.{name}")
        own = {"starts_at_sign_in": lambda: False, "iphones": lambda: True}  # (asked of the system itself)
        for part in system.__all__:
            if part not in ("PARTS", "config_dir", "data_dir", "cache_dir", "runtime_dir", "prepare", "lock"):
                if part == "desk" and module.NAME == "Windows":
                    # (Windows' own answer is only there on Windows: a laptop's, less its taskbar)
                    patch = mock.patch.object(system, part, lambda width, height: (1280, 672))
                else:
                    patch = mock.patch.object(system, part, own.get(part, getattr(module, part)))
                patch.start()
                self.addCleanup(patch.stop)

    def window(self):
        window = phones.PhonesWindow(self.app)
        self.addCleanup(window.destroy)
        window._phones_changed([PIXEL])
        window._checked(phones.checks())
        return window

    def test_linux_has_it_all(self):
        self.on("linux")
        window = self.window()
        said = words(window.page.view)
        for title in ("Pixel 7", "Notifications", "One thing playing at a time", "Phone files in the file manager",
                      "Send to a nearby phone", "iPhones by cable", "AirDrop", "Bluetooth", "Android apps in desktop layout"):
            self.assertIn(title, said)
        page = words(phones.PhonePage(window, PIXEL).page.view)
        self.assertIn("Open in Files", page)
        self.assertIn("Bluetooth", page)

    def test_elsewhere_only_what_works(self):
        for name, files, never in (("mac", "Finder", ("sound over Bluetooth",)), ("windows", "File Explorer", ("AirDrop",))):
            with self.subTest(name):
                self.on(name)
                window = self.window()
                said = words(window.page.view) + words(phones.PhonePage(window, PIXEL).page.view)
                for title in ("Pixel 7", "Android apps in desktop layout", "Opened apps in windows of their own",
                              "Android phones", "Video on the graphics card", "Show the phone", "Apps", "Play sound here",
                              "Notifications", "One thing playing at a time", "Phone files in the file manager",
                              f"Open in {files}", "Send to a nearby phone", "iPhones", "Start at sign-in"):
                    self.assertIn(title, said)
                everything = " ".join(said)
                for other in ("install.sh", "usbmuxd", "VA-API", "android-tools", "Owly", "dock", "BlueZ", *never):
                    self.assertNotIn(other, everything)

    def test_a_narrow_window_puts_the_button_under_the_words(self):
        """The phone's name has the row's width to itself: beside a button, a switch and an arrow
        a window 360 wide left it two letters to a line."""
        self.on("linux")
        window = self.window()

        def button_under():
            row = window.rows[0]
            button = next(w for w in inside(row) if isinstance(w, Gtk.Button) and w.get_label() == "Show")
            return button.is_ancestor(phones.words_box(row))

        self.assertFalse(button_under())
        window.set_default_size(360, 700)
        window.present()
        self.assertTrue(turn(lambda: window.narrow and button_under()))
        row = window.rows[0]
        self.assertTrue(turn(lambda: phones.words_box(row).get_width() > 110))
        widen(window, phones.NARROW + 40)
        self.assertTrue(turn(lambda: not window.narrow and not button_under()),
                        f"{window.get_width()} wide, narrow: {window.narrow}")

    def test_the_count_is_of_phones_reached_now(self):
        self.on("linux")
        window = self.window()
        self.assertEqual(window.page.subtext.get_label(), "1 phone, 1 connected")
        window._phones_changed([PIXEL, replace(PIXEL, id="FAKE8", online=False, usb=False)])
        self.assertEqual(window.page.subtext.get_label(), "2 phones, 1 connected")

    def test_adding_a_phone_asks_which_of_the_two_kinds(self):
        for name, pages in (("linux", "choose"), ("mac", "choose"), ("windows", "choose")):
            with self.subTest(name):
                self.on(name)
                dialog = addphone.AddPhoneDialog(self.window())
                self.addCleanup(dialog._closed, dialog)
                self.assertEqual(dialog.nav.get_visible_page().get_tag(), pages)

    def test_without_adb_it_offers_to_get_it_first(self):
        self.on("mac")
        offered = []
        with mock.patch.object(adbtool, "needed", lambda: True), \
                mock.patch.object(adbtool, "offer", lambda _window, _say, done: offered.append(done)), \
                mock.patch.object(addphone, "AddPhoneDialog") as dialog:
            window = self.window()
            window._phones_changed([])
            self.assertIn("Get adb…", words(window.phones_group))
            window.add_phone()
            dialog.assert_not_called()
            adbtool.needed = lambda: False
            offered[0]()
            dialog.assert_called_once()
            window._phones_changed([])
            self.assertIn("Add a phone…", words(window.phones_group))

    def test_google_s_terms_are_shown_before_anything_comes(self):
        self.on("mac")
        window = self.window()
        window.present()
        said, shown = [], []
        tools = adbtool.Tools("37.0.3", "https://example.invalid/tools.zip", 16_597_626, "0" * 40, "Terms to agree to")
        with mock.patch.object(adbtool, "look", lambda: tools), \
                mock.patch.object(adbtool, "fetch", lambda _tools: self.fail("fetched without a yes")), \
                mock.patch.object(Adw.AlertDialog, "present", lambda dialog, _on: shown.append(dialog)):
            adbtool.offer(window, said.append, lambda: self.fail("done without a yes"))
            loop = GLib.MainLoop()
            GLib.timeout_add(5000, loop.quit)
            GLib.timeout_add(10, lambda: loop.quit() if shown else True)
            loop.run()
            dialog = shown[0]
            self.assertIn("17 MB", dialog.get_body())
            self.assertIn("Terms to agree to", words(dialog.get_extra_child()))
            self.assertEqual(dialog.get_close_response(), "cancel")
            dialog.emit("response", "cancel")


if __name__ == "__main__":
    unittest.main()
