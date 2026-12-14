"""The window as its phone (window.py's _shape, _keep_shape, _fullscreen_changed; topbar.fit): an
iPhone by its model, turned as its screen shows; an Android phone as it said; an app's own screen
flat under the bar; resized by hand, the window coming back round the phone; the bar's name, then
its tools, giving way in a narrow window; and full screen, the bar floating. Stand-in windows: no
display, no phone."""

import unittest
from types import SimpleNamespace
from unittest import mock

from handset import body as bodies
from handset.topbar import END, GAP, NAME_GAP, START, fit
from handset.window import CONTROLS, Window


class FakeBody:
    def __init__(self):
        self.set = None
        self.shape = None

    def set_body(self, body, rotation=0, cutout=True):
        self.set = (body, rotation, cutout)


def a_window(platform, model, shown, own=False, said=None):
    device = SimpleNamespace(shown=shown, link=SimpleNamespace(natural=(1080, 2400)), rotation=0)
    return SimpleNamespace(phone=SimpleNamespace(id="PHONE", platform=platform, model=model), device=device,
                           android_shape=said, body=FakeBody(), own_screen=lambda: own, _fit_bar=lambda: None)


class ShapeTest(unittest.TestCase):
    def test_an_iphone_by_its_model(self):
        shown = a_window("ios", "iPhone 12", (1170, 2532))
        body, rotation = Window._shape(shown)
        self.assertEqual((body.cutout.kind, rotation), ("notch", 0))
        self.assertEqual(shown.body.set, (body, 0, True))
        turned = a_window("ios", "iPhone 12", (2532, 1170))
        self.assertEqual(Window._shape(turned)[1], 90)

    def test_an_android_phone_as_it_said(self):
        said = bodies.Body((1080, 2400), 47.0, bodies.Cutout("hole", 506, 34, 68, 68))
        shown = a_window("android", "Pixel 7", (1080, 2400), said=said)
        shown.device.rotation = 270
        self.assertEqual(Window._shape(shown), (said, 270))

    def test_an_apps_own_screen_meets_the_bar_flat(self):
        said = bodies.Body((1080, 2400), 47.0, bodies.Cutout("hole", 506, 34, 68, 68))
        shown = a_window("android", "Pixel 7", (720, 1600), own=True, said=said)
        body, rotation = Window._shape(shown)
        self.assertEqual((body.screen, body.cutout, rotation), ((720, 1600), None, 0))
        self.assertEqual((body.corner, bodies.rim(body, 1.0)), (0.0, 0.0))  # the window's corners round it
        self.assertFalse(shown.body.set[2])
        self.assertEqual(bodies.rim(said, 1.0), bodies.RIM)  # the phone keeps its glass


class KeepShapeTest(unittest.TestCase):
    def test_resized_by_hand_it_comes_back_round_the_phone(self):
        sized = []
        shown = SimpleNamespace(body=SimpleNamespace(shape=SimpleNamespace(outer=(50.0, 0.0, 300.4, 640.0))),
                                get_default_size=lambda: (400, 684), set_default_size=lambda w, h: sized.append((w, h)))
        Window._keep_shape(shown)
        self.assertEqual(sized, [(300, 640 + CONTROLS)])
        sized.clear()
        shown.get_default_size = lambda: (300, 640 + CONTROLS)  # round it already
        Window._keep_shape(shown)
        self.assertEqual(sized, [])


class BarTest(unittest.TestCase):
    """topbar.fit: the parts' own widths, (Back and the icon, the name, the tools, More and the
    window buttons), and a bar's width; where they go."""

    PARTS = (60, 200, 108, 120)  # lead, name, tools, end

    def test_all_of_it_the_tools_in_the_middle(self):
        shown, tools, at = fit(960, *self.PARTS)
        self.assertEqual((shown, tools, at), (200, True, (960 - 108) / 2))

    def test_the_tools_after_the_name_where_the_middle_is_taken(self):
        width = START + 60 + NAME_GAP + 200 + GAP + 108 + GAP + 120 + END + 20  # a little more than all
        shown, tools, at = fit(width, *self.PARTS)
        self.assertEqual((shown, tools, at), (200, True, START + 60 + NAME_GAP + 200 + GAP))

    def test_the_name_gives_way_first(self):
        width = START + 60 + NAME_GAP + 100 + GAP + 108 + GAP + 120 + END
        shown, tools, _at = fit(width, *self.PARTS)
        self.assertEqual((shown, tools), (100, True))  # cut short
        shown, tools, at = fit(START + 60 + GAP + 108 + GAP + 120 + END + 10, *self.PARTS)
        self.assertEqual((shown, tools), (0, True))  # gone: the app's icon says which app
        self.assertGreaterEqual(at, START + 60 + GAP)

    def test_then_the_tools_more_and_the_window_buttons_stay(self):
        shown, tools, _at = fit(START + 60 + GAP + 100 + GAP + 120 + END, *self.PARTS)
        self.assertEqual((shown, tools), (104, False))  # More's menu has them first; the name takes their room
        shown, tools, _at = fit(START + 60 + GAP + 40 + GAP + 120 + END, *self.PARTS)
        self.assertEqual((shown, tools), (0, False))  # too short a name to show

    def test_a_phones_window_has_no_back_or_icon(self):
        shown, tools, at = fit(400, 0, 120, 72, 88)
        self.assertEqual((shown, tools), (120, True))
        self.assertGreaterEqual(at, START + 120 + GAP)


class Holder:
    """The handle above the phone, or the floating spot the bar can be put in."""

    def __init__(self, child=None):
        self.child, self.visible, self.revealed = child, True, False

    def set_child(self, child):
        self.child = child

    def set_visible(self, visible):
        self.visible = visible

    def set_reveal_child(self, revealed):
        self.revealed = revealed


class FullScreenTest(unittest.TestCase):
    def test_on_black_the_bar_floating_and_back(self):
        full = [True]
        above, floating = Holder(), Holder()
        classes = set()
        bar = SimpleNamespace(get_parent=lambda: above if above.child is bar else floating,
                              add_css_class=classes.add, remove_css_class=classes.discard)
        above.child = bar
        bare = []
        shown = SimpleNamespace(is_fullscreen=lambda: full[0], body=SimpleNamespace(set_bare=bare.append),
                                bar=bar, above=above, floating=floating, float_timer=0, _fit_bar=lambda: None,
                                _float_later=lambda: None, _room_changed=lambda: None)
        Window._fullscreen_changed(shown)
        self.assertEqual((bare, above.visible, floating.child, floating.revealed), ([True], False, bar, True))
        self.assertEqual(classes, {"floating"})  # a capsule of its own over the screen
        full[0] = False
        Window._fullscreen_changed(shown)
        self.assertEqual((bare[-1], above.visible, above.child, floating.child), (False, True, bar, None))
        self.assertEqual(classes, set())


if __name__ == "__main__":
    unittest.main()


class DesktopLayoutTest(unittest.TestCase):
    """An Android app's window in desktop layout: unless Handset's settings or the app say not,
    and its size kept apart from the phone-shaped app windows'."""

    def window(self, settings, app="org.example.chat"):
        holder = SimpleNamespace(settings=settings, desktop_layout=False, desktop_view=False,
                                 phone_app=SimpleNamespace(phone_id="phone1", app=app))
        holder.wants = lambda: Window.wants_desktop_layout(holder)
        holder.key = lambda: Window.size_key(holder, "phone1")
        return holder

    def test_by_default(self):
        self.assertTrue(self.window({}).wants())

    def test_switched_off_for_every_app(self):
        self.assertFalse(self.window({"desktop_layout": False}).wants())

    def test_switched_off_for_one_app(self):
        settings = {"phone_layout_apps": ["phone1/com.snapchat.android"]}
        self.assertFalse(self.window(settings, "com.snapchat.android").wants())
        self.assertTrue(self.window(settings).wants())

    def test_not_the_whole_phone(self):
        holder = self.window({})
        holder.phone_app = None
        self.assertFalse(Window.wants_desktop_layout(holder))
        self.assertEqual(holder.key(), "phone1")

    def test_its_own_size(self):
        holder = self.window({})
        self.assertEqual(holder.key(), "apps")
        holder.desktop_layout = True
        self.assertEqual(holder.key(), "apps-desktop")


class RealMouseTest(unittest.TestCase):
    """An app's window in desktop layout has a real mouse on the phone: the pointer hovers, and a
    right-click is the app's own. Anywhere else a right-click goes back."""

    def window(self, mouse):
        sent = []
        device = SimpleNamespace(mouse=mouse, awake=True, hover=lambda *a: sent.append(("hover",) + a),
                                 mouse_button=lambda *a: sent.append(("button",) + a))
        fit = SimpleNamespace(to_screen=lambda x, y: (int(x * 2), int(y * 2)),
                              clamp=lambda x, y: (int(x * 2), int(y * 2)))
        holder = SimpleNamespace(device=device, finger=None, pointer=(5.0, 6.0), hover_timer=1, secondary_at=None,
                                 own_screen=lambda: True, _fit=lambda: fit,
                                 _key=lambda name: sent.append(("key", name)))
        holder._real_mouse = lambda: Window._real_mouse(holder)
        return holder, sent

    def test_right_click_is_the_apps_own(self):
        holder, sent = self.window(mouse=True)
        Window._secondary_down(holder, None, 10, 20)
        Window._secondary_up(holder, None, 1, 1)
        self.assertEqual(sent, [("button", 2, True, 20, 40), ("button", 2, False, 22, 42)])

    def test_right_click_goes_back_without_one(self):
        holder, sent = self.window(mouse=False)
        Window._secondary_down(holder, None, 10, 20)
        Window._secondary_up(holder, None, 1, 1)
        self.assertEqual(sent, [("key", "back")])

    def test_the_pointer_hovers(self):
        holder, sent = self.window(mouse=True)
        Window._hover(holder)
        self.assertEqual((sent, holder.hover_timer), ([("hover", 10, 12)], 0))
        holder.finger = (1.0, 1.0)  # a finger down: no hover
        Window._hover(holder)
        self.assertEqual(len(sent), 1)


class FlexibleDisplayTest(unittest.TestCase):
    """An app's display in desktop layout fills its window: all the room under the bar (an app's
    own screen has no rim), in the monitor's pixels."""

    def test_the_room_in_the_monitors_pixels(self):
        asked = []
        holder = SimpleNamespace(device=SimpleNamespace(flex=True, resize=lambda w, h: asked.append((w, h))),
                                 flex_timer=7, own_screen=lambda: True,
                                 body=SimpleNamespace(get_width=lambda: 700, get_height=lambda: 400,
                                                      body=bodies.Body((700, 400), 0.0, rimless=True)),
                                 picture=SimpleNamespace(scale=lambda: 2.0))
        holder._flexible = lambda: Window._flexible(holder)
        Window._fill_room(holder)
        self.assertEqual((asked, holder.flex_timer), ([(1400.0, 800.0)], 0))
        holder.device.flex = False  # the phone's own layout: the window keeps the phone's shape
        Window._fill_room(holder)
        self.assertEqual(len(asked), 1)


class DesktopViewTest(unittest.TestCase):
    """The whole phone's window shows its screen, or its desktop (Desktop view): kept by phone,
    an Android phone's only, with a size of its own."""

    def window(self, settings, platform="android"):
        holder = SimpleNamespace(settings=settings, phone_app=None, desktop_layout=False, desktop_view=False,
                                 device=None)
        phone = SimpleNamespace(id="phone1", platform=platform)
        holder.wants = lambda: Window.wants_desktop_view(holder, phone)
        holder.key = lambda: Window.size_key(holder, "phone1")
        return holder

    def test_by_phone(self):
        self.assertFalse(self.window({}).wants())
        self.assertTrue(self.window({"desktop_view_phones": ["phone1"]}).wants())
        self.assertFalse(self.window({"desktop_view_phones": ["phone2"]}).wants())

    def test_android_only(self):
        self.assertFalse(self.window({"desktop_view_phones": ["phone1"]}, "ios").wants())

    def test_not_an_apps_window(self):
        holder = self.window({"desktop_view_phones": ["phone1"]})
        holder.phone_app = SimpleNamespace(phone_id="phone1", app="org.example.chat")
        self.assertFalse(holder.wants())

    def test_its_own_size_and_screen(self):
        holder = self.window({})
        self.assertEqual(holder.key(), "phone1")
        holder.desktop_view = True
        self.assertEqual(holder.key(), "phone1/desktop")
        self.assertFalse(Window.own_screen(holder))  # nothing open yet
        holder.device = SimpleNamespace(package=None)
        self.assertTrue(Window.own_screen(holder))

    def own_desktop(self, windows=True, live=True):
        """A Desktop view window on Handset's own desktop (the phone has none to show)."""
        holder = self.window({"desktop_view_phones": ["phone1"]})
        holder.desktop_view = True
        holder.opened, holder.said, holder.shown, holder.toasted = [], [], [], []
        holder.device = SimpleNamespace(package=None, own_desktop=True, windows=windows, live_touch=live,
                                        awake=True, type_timer=0,
                                        open_app=lambda app: holder.opened.append(app) or True,
                                        key=lambda name: holder.said.append(name))
        holder.say = holder.said.append
        holder.show_phone_apps = lambda: holder.shown.append(True)
        holder.toasts = SimpleNamespace(add_toast=holder.toasted.append)
        holder.type_timer = 0
        holder.apps_offered = False
        holder.opens_apps_here = lambda: Window.opens_apps_here(holder)
        return holder

    def test_apps_open_on_its_own_desktop(self):
        """Handset's own desktop: the phone's apps open on it, once it's ready; the phone's own
        desktop (or one not ready) leaves them to windows of their own."""
        holder = self.own_desktop()
        self.assertTrue(Window.open_here(holder, "org.example.chat", "Chat"))
        self.assertEqual(holder.opened, ["org.example.chat"])
        self.assertEqual(holder.said, ["Opening Chat…"])
        holder.device.live_touch = False
        self.assertFalse(Window.open_here(holder, "org.example.chat", "Chat"))
        holder.device = SimpleNamespace(package=None, own_desktop=False, live_touch=True)
        self.assertFalse(Window.opens_apps_here(holder))
        holder.desktop_view = False
        holder.device = SimpleNamespace(package="org.example.chat", live_touch=True)
        self.assertFalse(Window.opens_apps_here(holder))

    def test_the_apps_list_opens_them_there(self):
        """The apps list (Phone apps…) opens an app on Handset's own desktop where it was asked
        for there, else in a window of its own."""
        from handset.appsdialog import AppsDialog

        for here in (True, False):
            opened, own, closed = [], [], []
            window = SimpleNamespace(open_here=lambda app, name: opened.append(app) or here,
                                     get_application=lambda: SimpleNamespace(
                                         open_app=lambda phone_id, app, _phone_app: own.append(app)))
            dialog = SimpleNamespace(window=window, phone=SimpleNamespace(id="phone1"), close=lambda: closed.append(1),
                                     _phone_app=lambda name, app: None)
            AppsDialog._open(dialog, "Chat", "org.example.chat")
            self.assertEqual((opened, own, closed), (["org.example.chat"], [] if here else ["org.example.chat"], [1]))

    def test_its_home_button_shows_the_apps(self):
        holder = self.own_desktop()
        Window._key(holder, "home")
        self.assertEqual(holder.shown, [True])
        Window._key(holder, "back")
        self.assertEqual(holder.said, ["back"])  # (the device's key)

    def test_its_apps_offered_once(self):
        """Opened, with nothing on it (and so no picture): a page saying so, with its apps to open
        there, once; with no freeform windows, how to get them."""
        for windows in (False, True):
            holder = self.own_desktop(windows=windows)
            holder.frames_seen, holder.phone, holder.pages = 0, SimpleNamespace(name="Pixie"), []
            holder._show_status = lambda *a, **k: holder.pages.append((a, k))
            holder._room_changed = lambda: None
            holder._offer_apps = lambda: Window._offer_apps(holder)
            Window._touch_changed(holder, True)
            Window._touch_changed(holder, True)
            self.assertEqual(holder.shown, [True])
            (_icon, title, how), shown = holder.pages[0]
            self.assertEqual((len(holder.pages), title, shown), (1, "Nothing open on Pixie's desktop", {"apps": True}))
            self.assertEqual("Enable freeform windows" in how, not windows)
            self.assertEqual(holder.toasted, [])

    def test_its_tip_over_a_picture(self):
        """Reopened with a picture already there (and no freeform windows): the tip as a toast."""
        holder = self.own_desktop(windows=False)
        holder.frames_seen = 5
        Window._offer_apps(holder)
        self.assertEqual(len(holder.toasted), 1)
        self.assertIn("Enable freeform windows", holder.toasted[0].get_title())

    def test_no_picture_is_fine_there(self):
        """An empty desktop of Handset's own sends no picture: not a reason to open it again."""
        holder = self.own_desktop()
        holder.picture_timer, holder.frames_seen, holder.picture_tries = 1, 0, 0
        Window._picture_check(holder, 0)
        self.assertEqual(holder.picture_tries, 0)


class RoomTest(unittest.TestCase):
    """The phone's rim says the room it's given whenever that changes, however it changed (a tiled
    window's resize reaches no GTK size notice), once per change."""

    def test_told_once_per_change(self):
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        from handset.phonebody import PhoneBody

        body = PhoneBody(Gtk.Label(label="screen"))
        told = []
        body.on_room = lambda width, height: told.append((width, height))
        for size in ((400, 800), (400, 800), (900, 800), (900, 800), (640, 800)):
            PhoneBody.do_size_allocate(body, *size, -1)
        self.assertEqual(told, [(400, 800), (900, 800), (640, 800)])

    def test_the_window_refits_its_app(self):
        """Told of new room, a flexible app's window fits the app's display to it a moment later,
        and remembers its size; a phone-shaped one leaves both to GTK's own size notices."""
        from handset import window as windows

        for flexible, timers in ((True, [windows.FLEX_MS, 600]), (False, [])):
            holder = SimpleNamespace(flex_timer=0, size_timer=0, _flexible=lambda: flexible,
                                     _fill_room=None, _remember_size=None)
            with mock.patch.object(windows.GLib, "timeout_add", side_effect=lambda ms, _f: ms) as added:
                windows.Window._room_changed(holder, remember=True)
            self.assertEqual([call.args[0] for call in added.call_args_list], timers)


class DoubleClickTest(unittest.TestCase):
    def test_handles_keep_the_window_as_it_is(self):
        """The strip above the phone and the status page catch a double-click before GTK's handle
        would maximise the window: a primary-button gesture, in the capture phase."""
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        from handset.window import keep_on_double_click

        handle = Gtk.WindowHandle(child=Gtk.Box())
        gesture = keep_on_double_click(handle)
        self.assertEqual(gesture.get_propagation_phase(), Gtk.PropagationPhase.CAPTURE)
        self.assertEqual(gesture.get_button(), 1)
        self.assertIn(gesture, list(handle.observe_controllers()))


class FlexibleSizeTest(unittest.TestCase):
    """A desktop-layout window remembers the room its app has, not its picture of the moment."""

    def holder(self, flexible, width, height, box):
        from handset import window as windows

        settings = {"sizes": {}, "maximized": {}}
        holder = SimpleNamespace(size_timer=1, phone=SimpleNamespace(id="phone1"), settings=settings,
                                 is_maximized=lambda: False, is_fullscreen=lambda: False,
                                 size_key=lambda _id: "apps-desktop", _flexible=lambda: flexible,
                                 _keep_shape=lambda: None,
                                 body=SimpleNamespace(get_width=lambda: width, get_height=lambda: height,
                                                      screen_box=lambda: box,
                                                      body=bodies.Body((width, height), 0.0, rimless=flexible)))
        holder._room_longer = lambda: windows.Window._room_longer(holder)
        holder._screen_longer = lambda: windows.Window._screen_longer(holder)
        return holder

    def test_the_room_not_the_picture(self):
        from handset import window as windows

        # A narrow tall column: the landscape picture still in it is small, the room isn't.
        holder = self.holder(True, 345, 718, (2, 250, 341, 213))
        with mock.patch.object(windows, "save_settings"):
            windows.Window._remember_size(holder)
        self.assertEqual(holder.settings["sizes"]["apps-desktop"], 718)  # an app's own screen: no rim

    def test_a_phone_shaped_window_its_picture(self):
        from handset import window as windows

        holder = self.holder(False, 345, 718, (2, 2, 341, 714))
        with mock.patch.object(windows, "save_settings"):
            windows.Window._remember_size(holder)
        self.assertEqual(holder.settings["sizes"]["apps-desktop"], 714)
