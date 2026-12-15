"""Handset tests for the Android side: what it reads from the phone, how it turns points, what it
asks uinput and `input` for, and the live video and touchscreen against a stand-in adb."""

import json
import subprocess
import socket
import struct
import os
import tempfile
import time
import unittest
from unittest import mock

from gi.repository import GLib

from handset import android
from handset.android import (Android, AppScreen, ClipboardLink, Link, clipboard_message, fetch_file, list_folder,
                             parse_listing, send_files, Touch, Video, display_size, down_events, even_size,
                             find_serial, gesture_command, list_apps, parse_app_list, start_app_message,
                             text_messages, touch_message,
                             key_command, parse_awake, parse_devices, parse_locked, parse_rotation, parse_wm_size,
                             shown_size,
                             stream_edge, text_command, to_natural, touch_device, up_events)
from handset.gestures import Gesture

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE_ADB = os.path.join(HERE, "fakeadb.py")


def spin(until, seconds=8.0):
    context = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while not until():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        context.iteration(False)
        time.sleep(0.005)


class ReadingTest(unittest.TestCase):
    def test_devices(self):
        text = ("List of devices attached\n1A2B3C4D5E6F7G\tdevice usb:1-1 product:panther\n"
                "192.168.18.20:5555\toffline\nemulator-5554\tunauthorized\n\n")
        self.assertEqual(parse_devices(text), ["1A2B3C4D5E6F7G"])

    def test_wm_size(self):
        self.assertEqual(parse_wm_size("Physical size: 1080x2400\n"), (1080, 2400))
        self.assertEqual(parse_wm_size("Physical size: 1080x2400\nOverride size: 720x1600\n"), (1080, 2400))
        self.assertIsNone(parse_wm_size("nope"))

    def test_rotation(self):
        line = "  Viewport INTERNAL: displayId=0, uniqueId=local:1, port=1, orientation={}, logicalFrame=[0, 0]"
        self.assertEqual(parse_rotation(line.format(0)), 0)
        self.assertEqual(parse_rotation(line.format(1)), 90)
        self.assertEqual(parse_rotation(line.format("ROTATION_270")), 270)
        self.assertIsNone(parse_rotation("Viewport EXTERNAL: orientation=1"))
        self.assertIsNone(parse_rotation(""))


class AwakeTest(unittest.TestCase):
    def test_wakefulness(self):
        self.assertTrue(parse_awake("  mWakefulness=Awake\n"))
        self.assertTrue(parse_awake("mWakefulness=Dreaming"))
        self.assertFalse(parse_awake("  mWakefulness=Dozing"))
        self.assertFalse(parse_awake("mWakefulness=Asleep"))
        self.assertIsNone(parse_awake("mWakefulnessChanging=false"))


class LockedTest(unittest.TestCase):
    def test_lock_screen(self):
        self.assertTrue(parse_locked("    isKeyguardShowing=true\n"))
        self.assertFalse(parse_locked("isKeyguardShowing=false"))
        self.assertIsNone(parse_locked("mWakefulness=Awake"))


class TurningTest(unittest.TestCase):
    NATURAL = (1080, 2400)

    def test_shown_size(self):
        self.assertEqual(shown_size(self.NATURAL, 0), (1080, 2400))
        self.assertEqual(shown_size(self.NATURAL, 90), (2400, 1080))

    def test_corners_land_on_the_upright_screen(self):
        # Turned 90°: the shown top-left corner is the upright screen's top-right.
        self.assertEqual(to_natural(0, 0, self.NATURAL, 90), (1079, 0))
        self.assertEqual(to_natural(2399, 1079, self.NATURAL, 90), (0, 2399))
        self.assertEqual(to_natural(0, 0, self.NATURAL, 270), (0, 2399))
        self.assertEqual(to_natural(0, 0, self.NATURAL, 180), (1079, 2399))
        self.assertEqual(to_natural(5, 7, self.NATURAL, 0), (5, 7))

    def test_every_shown_point_stays_on_the_screen(self):
        for rotation in (0, 90, 180, 270):
            w, h = shown_size(self.NATURAL, rotation)
            for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
                nx, ny = to_natural(x, y, self.NATURAL, rotation)
                self.assertTrue(0 <= nx < 1080 and 0 <= ny < 2400, (rotation, x, y))

    def test_even_video_size(self):
        self.assertEqual(even_size(self.NATURAL, 0), (1080, 2400))  # the screen's own size
        self.assertEqual(even_size(self.NATURAL, 0, 1600), (720, 1600))
        self.assertEqual(even_size(self.NATURAL, 90, 1600), (1600, 720))
        self.assertEqual(even_size((1081, 1201), 0), (1080, 1200))


class FoundTest(unittest.TestCase):
    def test_what_a_search_found(self):
        data = (b"drwxrwx--x\t4096\t1.5\t/sdcard/DCIM\0-rw-rw----\t10\t2.5\t/sdcard/DCIM/a photo.jpg\0"
                b"-rw-rw----\t1\t1\t/sdcard/.thumbnails/a photo.jpg\0")
        found = android.parse_found(data)
        self.assertEqual([(f.name, f.path, f.folder) for f in found],
                         [("DCIM", "/sdcard/DCIM", True), ("a photo.jpg", "/sdcard/DCIM/a photo.jpg", False)])


class BitRateTest(unittest.TestCase):
    def test_more_over_a_cable(self):
        self.assertEqual(android.bit_rate("0A1B2C3D4E5F6G"), android.CABLE_BIT_RATE)
        self.assertEqual(android.bit_rate("192.168.0.5:41234"), android.BIT_RATE)
        self.assertEqual(android.bit_rate("adb-0A1B2C3D4E5F6G-x1._adb-tls-connect._tcp"), android.BIT_RATE)


class EdgeTest(unittest.TestCase):
    def test_twice_the_monitor_and_no_more_than_the_phone(self):
        self.assertEqual(stream_edge(768, (1080, 2400)), 1536)  # a 1366×768 laptop
        self.assertEqual(stream_edge(1080, (1080, 2400)), 2160)  # a 1080p monitor
        self.assertEqual(stream_edge(1440, (1080, 2400)), 0)  # the phone's own size
        self.assertEqual(stream_edge(0, (1080, 2400)), 0)


class CommandsTest(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(key_command("back"), "input keyevent KEYCODE_BACK")
        self.assertEqual(key_command("recents"), "input keyevent KEYCODE_APP_SWITCH")
        self.assertEqual(key_command("notifications"), "cmd statusbar expand-notifications")
        self.assertIsNone(key_command("teleport"))

    def test_text(self):
        self.assertEqual(text_command("hi there"), ("input text 'hi%sthere'", 0))
        self.assertEqual(text_command("it's"), ("input text 'it'\\''s'", 0))
        self.assertEqual(text_command("café"), ("input text 'caf'", 1))
        self.assertEqual(text_command("😀"), (None, 1))

    def test_gestures(self):
        self.assertEqual(gesture_command(Gesture("tap", (5, 6))), "input tap 5 6")
        self.assertEqual(gesture_command(Gesture("press", (5, 6), ms=800)), "input swipe 5 6 5 6 800")
        self.assertEqual(gesture_command(Gesture("swipe", (5, 6), (7, 8), 250)), "input swipe 5 6 7 8 250")

    def test_touchscreen(self):
        device = touch_device((1080, 2400))
        self.assertEqual(device["command"], "register")
        self.assertEqual(device["bus"], "usb")
        # type before data, as uinput reads them; the property makes it a touchscreen.
        self.assertTrue(all(list(entry)[:2] == ["type", "data"] for entry in device["configuration"]))
        self.assertIn({"type": 110, "data": [1]}, device["configuration"])
        axes = {a["code"]: a["info"]["maximum"] for a in device["abs_info"]}
        self.assertEqual(axes["ABS_MT_POSITION_X"], 1079)
        self.assertEqual(axes["ABS_MT_POSITION_Y"], 2399)
        self.assertEqual(len(down_events(1, 2, 3)) % 3, 0)
        self.assertEqual(up_events()[-3:], ["EV_SYN", "SYN_REPORT", 0])


class ScrcpyServerTest(unittest.TestCase):
    def test_handsets_own_first_then_a_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved = (android.SCRCPY_SERVER, android.own_scrcpy_server, os.environ.get("PATH"))
            try:
                android.own_scrcpy_server = lambda: os.path.join(tmp, "scrcpy-server-v3.3.4")
                android.SCRCPY_SERVER = os.path.join(tmp, "packaged")
                self.assertIsNone(android.scrcpy_server())
                # A package's, its version as pacman says (the only package manager here).
                open(android.SCRCPY_SERVER, "w").close()
                with open(os.path.join(tmp, "pacman"), "w") as file:
                    file.write('#!/bin/sh\n[ "$2" = scrcpy ] && echo "scrcpy 3.3.4-1"\n')
                os.chmod(os.path.join(tmp, "pacman"), 0o755)
                os.environ["PATH"] = tmp
                self.assertIsNone(android.scrcpy_server())  # another version's stream isn't Handset's
                with open(os.path.join(tmp, "pacman"), "w") as file:
                    file.write(f'#!/bin/sh\n[ "$2" = scrcpy ] && echo "scrcpy {android.SCRCPY_VERSION}-1"\n')
                self.assertEqual(android.scrcpy_server(), (android.SCRCPY_SERVER, android.SCRCPY_VERSION))
                self.assertIsNone(android.package_version("something-else"))
                # Handset's own, of the version it's made for, whatever the package is.
                open(android.own_scrcpy_server(), "w").close()
                self.assertEqual(android.scrcpy_server(), (android.own_scrcpy_server(), android.SCRCPY_VERSION))
            finally:
                android.SCRCPY_SERVER, android.own_scrcpy_server, os.environ["PATH"] = saved


class FakeAdb(unittest.TestCase):
    """The stand-in adb, for tests that talk to it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("HANDSET_ADB", "FAKEADB_DIR")}
        os.environ["HANDSET_ADB"] = FAKE_ADB
        os.environ["FAKEADB_DIR"] = self.tmp.name
        self.scrcpy = (android.SCRCPY_SERVER, android.own_scrcpy_server)
        android.SCRCPY_SERVER = os.path.join(self.tmp.name, "no-scrcpy")
        android.own_scrcpy_server = lambda: os.path.join(self.tmp.name, "no-own-scrcpy")

    def tearDown(self):
        android.learned(10)  # the media index's scans in the background reach this test's phone
        android.SCRCPY_SERVER, android.own_scrcpy_server = self.scrcpy
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def event(self, text):
        """A line in the phone's event log, as `logcat -b events -v epoch` says it."""
        with open(os.path.join(self.tmp.name, "events"), "a") as file:
            file.write(f"{time.time():.3f}  1583  1583 I {text}\n")

    def logged(self, name):
        path = os.path.join(self.tmp.name, name)
        if not os.path.exists(path):
            return []
        with open(path) as file:
            return [json.loads(line) for line in file if line.strip()]


class ScreenOffTest(FakeAdb):
    """The phone's own screen off while it's shown, through the stand-in for scrcpy's server."""

    def setUp(self):
        super().setUp()
        self.server = android.scrcpy_server
        android.scrcpy_server = lambda: (__file__, android.SCRCPY_VERSION)  # any file: the stand-in adb takes it

    def tearDown(self):
        android.scrcpy_server = self.server
        super().tearDown()

    def said(self, kind):
        return [e for e in self.logged("control.jsonl") if e.get("type") == kind]

    def test_off_kept_awake_and_on_again(self):
        ended = []
        screen = android.ScreenOff("FAKE7", ended.append)
        screen.start()
        spin(lambda: self.said("display_power"))
        self.assertEqual(self.said("display_power"), [{"type": "display_power", "on": False}])
        # The phone's own screen-off time kept (it sleeps when it isn't used).
        self.assertEqual(self.said("session"), [])
        screen.stop()
        spin(lambda: len(self.said("display_power")) == 2)
        self.assertEqual(self.said("display_power")[-1], {"type": "display_power", "on": True})
        self.assertEqual(ended, [])  # stopped: nothing to say

    def test_the_link_going(self):
        ended = []
        screen = android.ScreenOff("FAKE7", ended.append)
        screen.start()
        spin(lambda: screen.control is not None)
        open(os.path.join(self.tmp.name, "unplugged"), "w").close()  # the server's clean-up turns it on
        spin(lambda: ended)
        self.assertIn("back on", ended[0])
        spin(lambda: self.said("cleanup"))
        screen.stop()


class ScrollTest(unittest.TestCase):
    def test_scrcpys_video_size(self):
        # As the server answered on the test platform's phone (1080x2400), at each longest edge.
        for edge, size in ((1536, (688, 1536)), (1600, (720, 1600)), (1000, (448, 1000)), (0, (1080, 2400))):
            self.assertEqual(android.scrcpy_size((1080, 2400), edge), size, edge)
        self.assertEqual(android.scrcpy_size((2400, 1080), 1536), (1536, 688))  # turned

    def test_whole_pixels_and_the_rest_kept(self):
        scroller = android.Scroller(160)  # a notch: 64 pixels
        message = scroller.message(10, 20, (100, 200), 0, 7.5)
        self.assertEqual(len(message), 21)
        kind, x, y, w, h, right, up, buttons = struct.unpack(">BiiHHhhi", message)
        self.assertEqual((kind, x, y, w, h, right, buttons), (3, 10, 20, 100, 200, 0, 0))
        self.assertAlmostEqual(-up / 32768 * 16 * 64, 7.1, places=1)  # 7 pixels, a hair over; up is positive
        self.assertIsNone(scroller.message(10, 20, (100, 200), 0, 0.4))  # under a pixel: kept
        message = scroller.message(10, 20, (100, 200), -2.0, 0.2)  # 0.5 + 0.4 + 0.2: one more
        _k, _x, _y, _w, _h, right, up, _b = struct.unpack(">BiiHHhhi", message)
        self.assertAlmostEqual(-up / 32768 * 16 * 64, 1.1, places=1)
        self.assertAlmostEqual(right / 32768 * 16 * 64, -2.1, places=1)

    def test_density(self):
        self.assertEqual(android.parse_density("Physical density: 420\nOverride density: 425"), 425)
        self.assertEqual(android.parse_density("Physical density: 420"), 420)
        self.assertIsNone(android.parse_density(""))


class FakePhone(FakeAdb):
    def test_finding_the_phone(self):
        self.assertEqual(find_serial("FAKE7"), "FAKE7")
        self.assertIsNone(find_serial("SOMEONE-ELSE"))
        link = android.open_link("FAKE7", None, None)
        self.assertEqual(link, Link("FAKE7", (1080, 2400), 0, True, 425))  # the density set over its own
        with open(os.path.join(self.tmp.name, "wakefulness"), "w") as file:
            file.write("Dozing")
        self.assertFalse(android.open_link("FAKE7", None, None).awake)
        self.assertIsInstance(android.open_link("SOMEONE-ELSE", None, None), str)

    def test_finding_it_by_cable_or_wifi_at_once(self):
        with open(os.path.join(self.tmp.name, "others"), "w") as file:
            file.write("192.168.18.20:5555 FAKE7 0\n"  # the same phone over Wi-Fi
                       "adb-PIXEL9-x1Yz._adb-tls-connect._tcp PIXEL9 0\n"
                       "slow-one SLOW 3\n"
                       "quick-one QUICK 0\n")
        self.assertEqual(find_serial("FAKE7", "192.168.18.20", 5555), "FAKE7")  # the cable first
        self.assertEqual(find_serial("PIXEL9"), "adb-PIXEL9-x1Yz._adb-tls-connect._tcp")
        began = time.monotonic()
        self.assertEqual(find_serial("QUICK"), "quick-one")
        self.assertLess(time.monotonic() - began, 2.5)  # not waiting on the slow one first

    def test_live_video(self):
        frames, ended = [], []
        video = Video("FAKE7", (1080, 2400), 0, frames.append, ended.append)
        video.start()
        try:
            spin(lambda: len(frames) >= 3 or ended)
        finally:
            video.stop()
        self.assertEqual(ended, [])
        self.assertEqual(video.kind, "screenrecord")
        self.assertEqual((frames[-1].get_width(), frames[-1].get_height()), (1080, 2400))
        asked = [" ".join(a) for a in self.logged("log.jsonl")]
        self.assertTrue(any("--time-limit 0" in a and "--size 1080x2400" in a for a in asked))

    def test_turning_restarts_screenrecord_in_the_new_shape(self):
        frames, ended = [], []
        video = Video("FAKE7", (1080, 2400), 0, frames.append, ended.append)
        video.start()
        try:
            spin(lambda: len(frames) >= 1)
            video.turned(90)
            spin(lambda: frames and frames[-1].get_width() == 2400)
        finally:
            video.stop()
        self.assertEqual(frames[-1].get_height(), 1080)

    def test_virtual_touchscreen(self):
        states = []
        touch = Touch("FAKE7", (1080, 2400), lambda: states.append("ready"), lambda: states.append("failed"))
        touch.start()
        try:
            spin(lambda: states)
            self.assertEqual(states, ["ready"])
            touch.down(10, 20)
            touch.move(30, 40)
            touch.up()
            spin(lambda: len(self.logged("uinput.jsonl")) >= 5)
        finally:
            touch.stop()
        commands = self.logged("uinput.jsonl")
        self.assertEqual([c["command"] for c in commands], ["register", "sync", "inject", "inject", "inject"])
        self.assertEqual(commands[2]["events"][:6], ["EV_ABS", "ABS_MT_SLOT", 0, "EV_ABS", "ABS_MT_TRACKING_ID", 1])

    def test_a_phone_without_uinput_falls_back_to_input(self):
        states = []
        os.environ["HANDSET_ADB"] = os.path.join(self.tmp.name, "missing-adb")
        touch = Touch("FAKE7", (1080, 2400), lambda: states.append("ready"), lambda: states.append("failed"))
        touch.start()
        spin(lambda: states)
        self.assertEqual(states, ["failed"])

    def test_the_phone_turned_touches_follow(self):
        frames, turned = [], []
        phone = Android(Link("FAKE7", (1080, 2400), 0), frames.append, lambda: turned.append(1),
                        lambda live: None, lambda why: None)
        try:
            phone.start()
            spin(lambda: phone.live_touch)
            with open(os.path.join(self.tmp.name, "rotation"), "w") as file:
                file.write("90")
            self.event("configuration_changed: 1152")  # as the phone says a turn
            spin(lambda: turned)
            self.assertEqual(phone.shown, (2400, 1080))
            phone.press(0, 0)
            phone.release()
            spin(lambda: len(self.logged("uinput.jsonl")) >= 4)
        finally:
            phone.stop()
        down = self.logged("uinput.jsonl")[2]["events"]
        self.assertEqual(down[6:12], ["EV_ABS", "ABS_MT_POSITION_X", 1079, "EV_ABS", "ABS_MT_POSITION_Y", 0])

    def test_one_event_reader_for_all_its_windows(self):
        def readers():
            return [c for c in self.logged("log.jsonl") if "screen_toggled" in " ".join(c)]

        spin(lambda: "FAKE7" not in android.ScreenNews.readers)  # windows stopped before have let go
        first, second = android.ScreenNews.join("FAKE7"), android.ScreenNews.join("FAKE7")
        try:
            spin(readers)
            self.event("screen_toggled: 1")
            spin(lambda: first.is_set() and second.is_set())
            self.assertEqual(len(readers()), 1)
        finally:
            android.ScreenNews.leave("FAKE7", first)
            android.ScreenNews.leave("FAKE7", second)
        self.assertNotIn("FAKE7", android.ScreenNews.readers)

    def test_a_window_stopped_lets_go_at_once(self):
        phone = Android(Link("FAKE7", (1080, 2400), 0), lambda t: None, lambda: None, lambda live: None,
                        lambda why: None)
        phone.start()
        spin(lambda: "FAKE7" in android.ScreenNews.readers)
        phone.stop()
        spin(lambda: "FAKE7" not in android.ScreenNews.readers, seconds=3)  # not at its next look, 15 s on

    def test_a_sleeping_phone_is_woken_and_said_so(self):
        with open(os.path.join(self.tmp.name, "wakefulness"), "w") as file:
            file.write("Dozing")
        changes = []
        phone = Android(Link("FAKE7", (1080, 2400), 0, False), lambda t: None, lambda: None,
                        lambda live: None, lambda why: None, changes.append)
        try:
            phone.start()
            spin(lambda: changes == [True])  # woken by Handset, and counted on at once
            # The wake key reaches the phone a moment later; only then does it go back to sleep.
            spin(lambda: ["shell", "input keyevent KEYCODE_WAKEUP"] in self.logged("log.jsonl"))
            with open(os.path.join(self.tmp.name, "wakefulness"), "w") as file:
                file.write("Asleep")
            time.sleep(android.WAKING_S)  # (a reading that it's off is believed only then)
            self.event("screen_toggled: 0")
            spin(lambda: changes == [True, False])
        finally:
            phone.stop()
        self.assertFalse(phone.awake)
        self.assertIn(["shell", "input keyevent KEYCODE_WAKEUP"], self.logged("log.jsonl"))

    def test_keys_and_text_go_in_order(self):
        phone = Android(Link("FAKE7", (1080, 2400), 0), lambda t: None, lambda: None, lambda live: None,
                        lambda why: None)
        phone.type("hello")
        phone.key("enter")
        spin(lambda: sum(1 for a in self.logged("log.jsonl") if a[:1] == ["shell"]) >= 2)
        phone.stop()
        shells = [a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "dumpsys" not in a[1]]
        self.assertEqual(shells, ["input text 'hello'", "input keyevent KEYCODE_ENTER"])


class AppMessagesTest(unittest.TestCase):
    def test_the_app_list(self):
        text = ("[server] INFO: Device: [Google] google Pixel 7 (Android 17)\n"
                "[server] INFO: List of apps:\n"
                " * Settings                       com.android.settings\n"
                " - WhatsApp                       com.whatsapp\n"
                " - An Application With A Long Name\n"
                "   org.example.long\n")
        self.assertEqual(parse_app_list(text), [("Settings", "com.android.settings"), ("WhatsApp", "com.whatsapp"),
                                                ("An Application With A Long Name", "org.example.long")])

    def test_messages(self):
        touch = touch_message(0, 10, 20, (1080, 2400))
        self.assertEqual(len(touch), 32)
        self.assertEqual(touch[:2], bytes([2, 0]))
        self.assertEqual(start_app_message("com.whatsapp"), bytes([16, 12]) + b"com.whatsapp")
        long = text_messages("é" * 200)  # 400 bytes: two messages, no character split
        self.assertEqual(long[:5], bytes([1, 0, 0, 1, 44]))
        self.assertEqual(len(long), 5 + 300 + 5 + 100)

    def test_two_fingers(self):
        events = android.fingers_events([(100, 200), (300, 200)], 0, 7)
        self.assertEqual(events[:6], ["EV_ABS", "ABS_MT_SLOT", 0, "EV_ABS", "ABS_MT_TRACKING_ID", 7])
        self.assertIn(8, events)  # the second finger, tracked on its own
        self.assertEqual(events[-6:], ["EV_KEY", "BTN_TOUCH", 1, "EV_SYN", "SYN_REPORT", 0])
        lifted = android.fingers_events([], 2, 7)
        self.assertEqual(lifted.count("ABS_MT_TRACKING_ID"), 2)  # both up
        self.assertEqual(lifted[-6:], ["EV_KEY", "BTN_TOUCH", 0, "EV_SYN", "SYN_REPORT", 0])
        message = android.touch_message(0, 10, 20, (1080, 2400), android.PINCH_POINTER + 1)
        self.assertEqual(struct.unpack(">BBq", message[:10])[2], android.PINCH_POINTER + 1)

    def test_keyboard_shortcuts(self):
        sent = android.combo_messages("c")
        self.assertEqual([struct.unpack(">BBiii", sent[i:i + 14]) for i in range(0, len(sent), 14)], [
            (0, 0, 113, 0, 0x3000), (0, 0, 31, 0, 0x3000), (0, 1, 31, 0, 0x3000), (0, 1, 113, 0, 0)])
        redo = android.combo_messages("z", shift=True)
        self.assertEqual(len(redo), 6 * 14)
        self.assertEqual(struct.unpack(">BBiii", redo[28:42]), (0, 0, 54, 0, 0x3041))  # Z, Ctrl and Shift held
        self.assertEqual(android.combo_command("v"), "input keycombination KEYCODE_CTRL_LEFT KEYCODE_V")

    def test_scrcpys_stream(self):
        """scrcpy 5's stream: its codec, then sessions (a size) and packets, each with a header."""
        left, right = socket.socketpair()
        try:
            left.sendall(struct.pack(">I", android.H264) + struct.pack(">III", 1 << 31, 1024, 640)
                         + struct.pack(">QI", android.PACKET_CONFIG, 3) + b"sps"
                         + struct.pack(">QI", android.PACKET_KEY | 40, 2) + b"k1"
                         + struct.pack(">III", (1 << 31) | 1, 1280, 800)  # resized
                         + struct.pack(">QI", 80, 1) + b"p")
            left.close()
            self.assertEqual(android.read_codec(right), android.H264)
            said = []
            with self.assertRaises(ConnectionError):
                for item in android.stream(right):
                    said.append(item)
        finally:
            right.close()
        self.assertEqual(said, [(None, (1024, 640)), (b"sps", android.PACKET_CONFIG),
                                (b"k1", android.PACKET_KEY | 40), (None, (1280, 800)), (b"p", 80)])

    def test_its_screen_is_the_phones_upright(self):
        self.assertEqual(display_size((1080, 2400)), (1080, 2400))
        self.assertEqual(display_size((2400, 1080)), (1080, 2400))
        self.assertEqual(display_size((1179, 2556)), (1176, 2552))

    def test_its_screen_in_desktop_layout(self):
        """Wide, a dp to each logical pixel, and large-screen wide (600 dp or more) everywhere."""
        # A laptop's 1366×768 (nine tenths of it, less a bar): the whole of it, at Android's
        # baseline density.
        self.assertEqual(android.desktop_display((1229, 651), 1.0), (1024, 640, 160))
        # A HiDPI monitor (2560×1440 at 2): its pixels, twice the density, the same dp.
        width, height, dpi = android.desktop_display((1152, 608), 2.0)
        self.assertEqual(dpi, 320)
        self.assertEqual((width % 8, height % 8), (0, 0))
        self.assertGreaterEqual(min(width, height) * 160 / dpi, android.LARGE_DP)
        # A small one: smaller, the same shape, and the density lowered to keep 600 dp.
        width, height, dpi = android.desktop_display((921, 500), 1.0)
        self.assertLess(width, 1024)
        self.assertAlmostEqual(width / height, 1.6, places=1)
        self.assertLess(dpi, 160)
        self.assertGreaterEqual(min(width, height) * 160 / dpi, android.LARGE_DP)


    def test_its_screen_as_tall_as_its_window(self):
        """An app's window as tall as the desktop lets it be: its screen fills that height, wide."""
        width, height, dpi = android.desktop_display((1346, 704), 1.0, grow=True)
        self.assertEqual((width, height, dpi), (1120, 704, 160))
        # Where the room is the wider shape, its width is the one that's filled.
        width, height, _dpi = android.desktop_display((900, 704), 1.0, grow=True)
        self.assertEqual(width, 896)
        self.assertAlmostEqual(width / height, 1.6, places=1)


class AppScreenTest(FakeAdb):
    """One app on a screen of its own, through the stand-in for scrcpy's server."""

    def setUp(self):
        super().setUp()
        self.version = android.scrcpy_server
        android.scrcpy_server = lambda: (__file__, android.SCRCPY_VERSION)  # any file: the stand-in adb takes it

    def tearDown(self):
        android.scrcpy_server = self.version
        super().tearDown()

    def test_listing_the_apps(self):
        self.assertEqual(list_apps("FAKE7"), [("A Very Long Application Name Indeed", "org.example.long"),
                                              ("Fake Chat", "org.example.chat"), ("Settings", "com.android.settings")])

    def control_said(self, kind):
        return [e for e in self.logged("control.jsonl") if e.get("type") == kind]

    def test_the_phones_screen_scrolled_as_by_a_mouse_wheel(self):
        phone = Android(Link("FAKE7", (1080, 2400), 0, True, 425), lambda t: None, lambda: None,
                        lambda live: None, lambda why: None, edge=1536)
        try:
            phone.start()
            spin(lambda: phone.video.control is not None)
            self.assertTrue(phone.scroll(540, 1200, 0, 300.4))
            spin(lambda: self.control_said("scroll"))
        finally:
            phone.stop()
        said = self.control_said("scroll")[0]
        # Where, in the video's own size (the server drops any other); how far, in notches of 64 dp.
        self.assertEqual((said["x"], said["y"], said["size"]), (344, 768, [688, 1536]))
        self.assertAlmostEqual(said["down"], 300.1 / (64 * 425 / 160), places=3)
        self.assertEqual(said["right"], 0)

    def test_an_app_on_its_own_screen(self):
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append, lambda: None,
                           touch.append, ended.append)
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertEqual(ended, [])
            screen.press(100, 200)
            screen.drag(300, 400)
            screen.release()
            screen.key("back")
            screen.key("home")  # the phone's own: not on this screen
            screen.type("hi")
            screen._decoder_broken()  # a decoder started afresh: the phone's video does too
            spin(lambda: len(self.logged("control.jsonl")) >= 8)
        finally:
            screen.stop()
        sent = self.logged("control.jsonl")
        self.assertEqual(sent[0], {"type": "start_app", "package": "org.example.chat"})
        self.assertEqual([(m["action"], m["x"], m["y"], m["size"]) for m in sent if m["type"] == "touch"],
                         [(0, 100, 200, [1080, 2400]), (2, 300, 400, [1080, 2400]), (1, 300, 400, [1080, 2400])])
        self.assertEqual([(m["action"], m["code"]) for m in sent if m["type"] == "key"], [(0, 4), (1, 4)])
        self.assertEqual([m["text"] for m in sent if m["type"] == "text"], ["hi"])
        self.assertEqual(sent[-1], {"type": "reset_video"})
        self.assertEqual(ended, [])  # the app stays open
        started = next(a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "Server" in a[1])
        self.assertIn("new_display=1080x2400", started)
        self.assertIn("control=true", started)

    def test_its_use_keeps_the_phone_awake(self):
        """Touches in an app's window count as use of the phone's own screen too (the window's
        display group of its own counts them for itself alone): the phone hears of it on its own
        display, once for any number of touches close together."""
        android.PhoneInUse.told.clear()
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append, lambda: None,
                           touch.append, ended.append)
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            for _ in range(3):
                screen.press(100, 200)
                screen.release()
            spin(lambda: ["shell", android.IN_USE] in self.logged("log.jsonl"))
            time.sleep(0.3)
        finally:
            screen.stop()
        self.assertEqual(self.logged("log.jsonl").count(["shell", android.IN_USE]), 1)
        self.assertEqual(android.IN_USE, "input -d 0 keyevent 0")

    def test_the_phone_hears_its_use_now_and_then(self):
        android.PhoneInUse.told.clear()
        with mock.patch.object(android, "shell") as shell, mock.patch.object(android.time, "monotonic") as now:
            now.return_value = 100.0
            self.assertTrue(android.PhoneInUse.tell("A"))
            self.assertFalse(android.PhoneInUse.tell("A"))
            self.assertTrue(android.PhoneInUse.tell("B"))  # another phone's own
            now.return_value = 100.0 + android.IN_USE_S
            self.assertTrue(android.PhoneInUse.tell("A"))
            spin(lambda: shell.call_count == 3)
        android.PhoneInUse.told.clear()

    def test_an_app_in_desktop_layout(self):
        """Its screen wide at the desktop's density: what the app lays out for, and touches in it."""
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append, lambda: None,
                           touch.append, ended.append, desktop=(1024, 640, 160))
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertEqual(ended, [])
            self.assertEqual(tuple(screen.shown), (1024, 640))
            screen.press(100, 200)
            screen.release()
            spin(lambda: len([m for m in self.logged("control.jsonl") if m["type"] == "touch"]) >= 2)
        finally:
            screen.stop()
        started = next(a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "Server" in a[1])
        self.assertIn("new_display=1024x640/160 ", started)
        sent = [m for m in self.logged("control.jsonl") if m["type"] == "touch"]
        self.assertEqual(sent[0]["size"], [1024, 640])

    def test_a_real_mouse_in_desktop_layout(self):
        """In desktop layout the pointer hovers, and a right-click is the app's own: scrcpy's mouse
        pointer, its button and the buttons held. The first button stays a finger's."""
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append, lambda: None,
                           touch.append, ended.append, desktop=(1024, 640, 160))
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            screen.hover(300, 200)
            screen.mouse_button(android.BUTTON_SECONDARY, True, 310, 205)
            screen.hover(320, 210)  # nothing while a button's down
            screen.mouse_button(android.BUTTON_SECONDARY, False, 312, 206)
            screen.mouse_button(android.BUTTON_SECONDARY, False, 312, 206)  # nothing: it's up
            screen.press(50, 60)
            screen.release()
            spin(lambda: len(self.control_said("touch")) >= 5)
        finally:
            screen.stop()
        said = [(m["action"], m.get("pointer"), m.get("button"), m.get("buttons"), m["x"], m["y"])
                for m in self.control_said("touch")]
        self.assertEqual(said, [(android.HOVER_MOVE, "mouse", 0, 0, 300, 200),
                                (android.DOWN, "mouse", 2, 2, 310, 205),
                                (android.UP, "mouse", 2, 0, 312, 206),
                                (android.DOWN, None, None, None, 50, 60),
                                (android.UP, None, None, None, 50, 60)])

    def test_its_display_resized_with_the_window(self):
        """In desktop layout its display is flexible: resized, the video comes back at the new size
        (in multiples of 8, never tiny), and touches go in that size."""
        frames, touch, ended, turned = [], [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append,
                           lambda: turned.append(tuple(screen.shown)), touch.append, ended.append,
                           desktop=(1024, 640, 160))
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertFalse(screen.resize(1027, 645))  # as good as it is
            self.assertTrue(screen.resize(1405.5, 803))
            self.assertFalse(screen.resize(1400, 800))  # asked already
            spin(lambda: turned, seconds=20)
            self.assertEqual(turned, [(1400, 800)])
            screen.press(1300, 700)
            screen.release()
            spin(lambda: len(self.control_said("touch")) >= 2)
            self.assertTrue(screen.resize(100, 2000))
            spin(lambda: len(turned) > 1, seconds=20)
        finally:
            screen.stop()
        started = next(a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "Server" in a[1])
        self.assertIn(" flex_display=true ", started)
        self.assertEqual([m["size"] for m in self.control_said("resize")], [[1400, 800], [320, 2000]])
        self.assertEqual(self.control_said("touch")[0]["size"], [1400, 800])
        self.assertEqual(turned[-1], (320, 2000))

    def test_the_phones_desktop(self):
        """Desktop view: a wide, flexible screen of its own with the system's parts (its launcher,
        a taskbar on Android 17), no app started, its apps kept when it closes."""
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), None, frames.append, lambda: None,
                           touch.append, ended.append, desktop=(1024, 640, 160))
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertEqual(ended, [])
            screen.key("home")
            spin(lambda: self.control_said("key"))
        finally:
            screen.stop()
        started = next(a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "Server" in a[1])
        for option in ("new_display=1024x640/160 ", "flex_display=true ", "vd_system_decorations=true ",
                       "vd_destroy_content=false "):
            self.assertIn(option, started)
        self.assertEqual(self.control_said("start_app"), [])
        self.assertEqual([k["code"] for k in self.control_said("key")], [3, 3])  # home, down and up
        self.assertTrue(screen.mouse)

    def test_handsets_own_desktop(self):
        """Desktop view where Android 17 would copy the phone's screen to a new one: a screen with
        no system parts, freeform windows, apps opened onto it, no home or recents of its own."""
        for name in ("mirror", "freeform"):
            open(os.path.join(self.tmp.name, name), "w").close()
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), None, frames.append, lambda: None,
                           touch.append, ended.append, desktop=(1024, 640, 160))
        self.assertFalse(screen.open_app("org.example.chat"))  # not open yet
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertEqual(ended, [])
            self.assertTrue(screen.own_desktop and screen.windows)
            self.assertTrue(screen.open_app("org.example.chat"))
            spin(lambda: self.control_said("start_app"))
            screen.key("home")
            screen.key("back")
            spin(lambda: self.control_said("key"))
        finally:
            screen.stop()
        logged = [a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and len(a) > 1]
        started = next(a for a in logged if "Server" in a)
        for option in ("flex_display=true ", "vd_system_decorations=false ", "vd_destroy_content=false "):
            self.assertIn(option, started)
        made = next(n for n in logged if n.startswith("cmd window set-display-windowing-mode"))
        self.assertTrue(made.endswith(f" {android.FREEFORM}"), made)
        self.assertIn(f"-d {screen.display} ", made)
        self.assertEqual([m["package"] for m in self.control_said("start_app")], ["org.example.chat"])
        self.assertEqual({k["code"] for k in self.control_said("key")}, {4})  # back only: no home here

    def test_handsets_own_desktop_without_windows(self):
        """A phone with no freeform windows: Handset's own desktop all the same (apps fill it), its
        display left as it is."""
        open(os.path.join(self.tmp.name, "mirror"), "w").close()
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), None, frames.append, lambda: None,
                           touch.append, ended.append, desktop=(1024, 640, 160))
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertTrue(screen.own_desktop)
            self.assertFalse(screen.windows)
        finally:
            screen.stop()
        logged = [a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and len(a) > 1]
        self.assertFalse(any(n.startswith("cmd window") for n in logged))

    def test_what_desktop_view_can_be(self):
        """phone_desktop reads Android's version, its mirroring and its freeform windows."""
        cases = {"36\n1\n1\nfalse": (False, False), "37\nnull\n0\nfalse": (False, False),
                 "37\n0\n1\ntrue": (False, False), "37\n1\n0\nfalse": (True, False),
                 "37\n1\n1\nfalse": (True, True), "37\n1\nnull\ntrue": (True, True), "": (False, False)}
        for said, wanted in cases.items():
            with mock.patch.object(android, "shell", return_value=said):
                self.assertEqual(android.phone_desktop("FAKE7"), wanted, said)
        with mock.patch.object(android, "shell", side_effect=subprocess.TimeoutExpired("adb", 10)):
            self.assertEqual(android.phone_desktop("FAKE7"), (False, False))

    def test_no_mouse_in_phone_layout(self):
        """An app in its phone layout keeps the pointer a finger: no hovers, no right button."""
        frames, touch, ended = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append, lambda: None,
                           touch.append, ended.append)
        screen.start()
        try:
            spin(lambda: (touch and frames) or ended, seconds=20)
            self.assertFalse(screen.mouse or screen.flex)
            self.assertFalse(screen.resize(800, 800))
            screen.hover(300, 200)
            screen.mouse_button(android.BUTTON_SECONDARY, True, 300, 200)
            screen.press(50, 60)
            screen.release()
            spin(lambda: len(self.control_said("touch")) >= 2)
        finally:
            screen.stop()
        self.assertEqual([m.get("pointer") for m in self.control_said("touch")], [None, None])

    def test_an_app_moved_in(self):
        """Another app's window opened this one: its task, as it is, moves to this screen."""
        with open(os.path.join(self.tmp.name, "tasks"), "w") as file:
            file.write("RootTask id=480 bounds=[0,0][1080,2400] displayId=3 userId=0\n"
                       " configuration={mWindowingMode=fullscreen mActivityType=standard}\n"
                       "  taskId=480: org.example.chat/.Video bounds=[0,0][1080,2400] userId=0 visible=true\n")
        frames, ended, displays = [], [], []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", frames.append, lambda: None,
                           lambda live: None, ended.append, task=480, on_display=displays.append)
        screen.start()
        try:
            spin(lambda: (frames and displays) or ended, seconds=20)
        finally:
            screen.stop()
        self.assertEqual((ended, displays), ([], [7]))
        self.assertIn(["shell", "am display move-stack 480 7"], self.logged("log.jsonl"))
        self.assertEqual([m for m in self.logged("control.jsonl") if m["type"] == "start_app"], [])  # not started afresh

    def test_an_app_that_closed_before_it_moved(self):
        ended = []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.chat", lambda t: None, lambda: None,
                           lambda live: None, ended.append, task=999)
        screen.start()
        try:
            spin(lambda: ended, seconds=20)
        finally:
            screen.stop()
        self.assertEqual(ended, ["The app closed before it got here."])

    def test_an_app_thats_gone(self):
        ended = []
        screen = AppScreen(Link("FAKE7", (1080, 2400), 0), "org.example.gone", lambda t: None, lambda: None,
                           lambda live: None, ended.append)
        screen.start()
        try:
            spin(lambda: ended, seconds=20)
        finally:
            screen.stop()
        self.assertEqual(ended, ["That app isn't on the phone any more."])


class ClipboardTest(FakeAdb):
    """The phone's clipboard both ways, through the stand-in for scrcpy's server."""

    def setUp(self):
        super().setUp()
        self.version = android.scrcpy_server
        android.scrcpy_server = lambda: (__file__, android.SCRCPY_VERSION)  # any file: the stand-in adb takes it

    def tearDown(self):
        android.scrcpy_server = self.version
        super().tearDown()

    def test_the_message(self):
        message = clipboard_message("héllo")
        self.assertEqual(message[:14], bytes([9]) + bytes(8) + bytes([0]) + (6).to_bytes(4, "big"))
        self.assertEqual(message[14:], "héllo".encode())
        self.assertEqual(len(clipboard_message("é" * 200000)) - 14, android.MOST_CLIPBOARD)  # whole characters

    def test_a_paste_waits_for_its_text(self):
        link = ClipboardLink("FAKE7", lambda text: None)
        link.start()
        pasted = []
        try:
            spin(lambda: link.control is not None)
            link.set("to paste", then=lambda: pasted.append(open(os.path.join(self.tmp.name, "phone_clipboard")).read()))
            spin(lambda: pasted, seconds=3)
            self.assertEqual(pasted, ["to paste"])  # the phone had it when the paste went
            link.set("to paste", then=lambda: pasted.append("again"))  # there already: at once
            self.assertEqual(pasted[-1], "again")
        finally:
            link.stop()

    def test_an_image_on_its_clipboard(self):
        link = ClipboardLink("FAKE7", lambda text: None)
        picture = os.path.join(self.tmp.name, "picture.png")
        with open(picture, "wb") as file:
            file.write(b"\x89PNG a picture")
        done = []
        link.set_image(picture, "image/png", then=lambda: done.append(True))
        spin(lambda: done)
        clip = next(m for m in self.logged("control.jsonl") if m["type"] == "set_clip")
        self.assertTrue(clip["uri"].startswith(android.CLIP_URI + android.CLIP_PREFIX))
        self.assertEqual(clip["mime"], "image/png")
        pushed = [a for a in self.logged("log.jsonl") if a[:1] == ["push"] and a[2].startswith(android.CLIP_FOLDER)]
        self.assertEqual(len(pushed), 1)  # in the Shell app's own files: not the gallery, not Download
        self.assertEqual(link.last, clip["uri"])  # the clip, as text, isn't heard back

    def test_both_ways(self):
        with open(os.path.join(self.tmp.name, "phone_clipboard"), "w") as file:
            file.write("from before")  # there when it opens: not news
        heard = []
        link = ClipboardLink("FAKE7", heard.append)
        link.start()
        try:
            spin(lambda: link.control is not None)
            with open(os.path.join(self.tmp.name, "phone_clipboard"), "w") as file:
                file.write("copied on the phone")
            spin(lambda: heard)
            self.assertEqual(heard, ["copied on the phone"])
            link.set("copied on the computer")
            link.set("copied on the computer")  # the same again: sent once
            spin(lambda: self.logged("control.jsonl"))
            time.sleep(0.5)
            self.assertEqual(self.logged("control.jsonl"), [{"type": "set_clipboard", "text": "copied on the computer",
                                                            "paste": 0}])
            self.assertEqual(heard, ["copied on the phone"])  # its own isn't heard back
            started = next(a[1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "Server" in a[1])
            self.assertIn("video=false", started)
            self.assertIn("power_on=false", started)
        finally:
            link.stop()


class FilesTest(FakeAdb):
    """Files to and from the stand-in phone's storage (FAKEADB_DIR/sdcard)."""

    def put(self, path, text="x"):
        full = os.path.join(self.tmp.name, "sdcard", path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as file:
            file.write(text)

    def test_reading_a_listing(self):
        data = (b"drwxrws---\t3452\t1768388897.605\tCamera\0-rw-rw----\t12\t1768388000.5\tb.txt\0"
                b"-rw-rw----\t3\t1768388000.5\t.hidden\0-rw-rw----\t9\t1768388000.5\tA.jpg\0")
        files = parse_listing(data, "/sdcard/DCIM/")
        self.assertEqual([(f.name, f.folder, f.path) for f in files], [
            ("Camera", True, "/sdcard/DCIM/Camera"), ("A.jpg", False, "/sdcard/DCIM/A.jpg"),
            ("b.txt", False, "/sdcard/DCIM/b.txt")])

    def test_a_folder_on_the_phone(self):
        self.put("Download/notes.txt", "hello")
        self.put("Download/Trips/one.jpg")
        files = list_folder("FAKE7", "/sdcard/Download")
        self.assertEqual([(f.name, f.folder) for f in files], [("Trips", True), ("notes.txt", False)])
        self.assertEqual(files[1].size, 5)
        self.assertIsInstance(list_folder("FAKE7", "/sdcard/Nowhere"), str)

    def test_sending_files_never_overwrites(self):
        self.put("Download/photo.jpg", "on the phone already")
        here = os.path.join(self.tmp.name, "photo.jpg")
        with open(here, "w") as file:
            file.write("from the computer")
        sent, trouble = send_files("FAKE7", [here, here])
        self.assertIsNone(trouble)
        self.assertEqual(sent, ["/sdcard/Download/photo (2).jpg", "/sdcard/Download/photo (3).jpg"])
        with open(os.path.join(self.tmp.name, "sdcard", "Download", "photo.jpg")) as file:
            self.assertEqual(file.read(), "on the phone already")
        self.assertTrue(android.learned(10))
        scanned = [a for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "scan_file" in a[1]]
        self.assertEqual(len(scanned), 2)  # the phone's apps show them, in the background

    def big_file(self, name="video.mp4", size=None):
        here = os.path.join(self.tmp.name, name)
        with open(here, "wb") as file:
            file.write(os.urandom(size or android.STREAM_FROM + 12345))
        return here

    def on_phone(self, path):
        with open(os.path.join(self.tmp.name, "sdcard", path), "rb") as file:
            return file.read()

    def pushed(self):
        return [a for a in self.logged("log.jsonl") if a[:1] == ["push"]]

    def test_a_big_file_streams_straight_to_a_phone_on_wifi(self):
        here = self.big_file()
        self.assertIsNone(android.push_file("127.0.0.1:5555", here, "/sdcard/Download/video.mp4"))
        with open(here, "rb") as file:
            self.assertEqual(self.on_phone("Download/video.mp4"), file.read())
        self.assertEqual(self.pushed(), [])  # not through adb's own copy
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "sdcard", "Download", "video.mp4.handset-part")))
        self.assertEqual(android.plain_wifi("127.0.0.1:5555"), ("127.0.0.1", 5555))

    def test_only_the_phones_own_call_gets_the_file(self):
        open(os.path.join(self.tmp.name, "rogue"), "w").close()  # someone else calls first
        here = self.big_file()
        self.assertIsNone(android.push_file("127.0.0.1:5555", here, "/sdcard/Download/video.mp4"))
        with open(os.path.join(self.tmp.name, "rogue_got")) as file:
            self.assertEqual(file.read(), "0")
        self.assertEqual(len(self.on_phone("Download/video.mp4")), os.path.getsize(here))

    def test_adbs_own_push_when_a_stream_isnt_worth_it_or_cant_be(self):
        small = self.big_file("note.txt", 1000)
        self.assertIsNone(android.push_file("127.0.0.1:5555", small, "/sdcard/Download/note.txt"))  # too small
        big = self.big_file()
        self.assertIsNone(android.push_file("FAKE7", big, "/sdcard/Download/a.mp4"))  # by cable
        open(os.path.join(self.tmp.name, "encrypted"), "w").close()
        began = time.monotonic()
        self.assertIsNone(android.push_file("127.0.0.1:5555", big, "/sdcard/Download/c.mp4"))  # wireless debugging
        self.assertLess(time.monotonic() - began, 3)  # the phone's no, not a wait for its call
        os.unlink(os.path.join(self.tmp.name, "encrypted"))
        open(os.path.join(self.tmp.name, "no_nc"), "w").close()
        self.assertIsNone(android.push_file("127.0.0.1:5555", big, "/sdcard/Download/b.mp4"))  # no nc there
        self.assertEqual([a[2] for a in self.pushed()], ["/sdcard/Download/note.txt", "/sdcard/Download/a.mp4",
                                                         "/sdcard/Download/c.mp4", "/sdcard/Download/b.mp4"])
        self.assertEqual(len(self.on_phone("Download/b.mp4")), os.path.getsize(big))
        self.assertIsNone(android.plain_wifi("adb-FAKE7-AbCdEf._adb-tls-connect._tcp"))  # encrypted: never plain

    def test_sending_big_files_over_wifi_names_them_freely(self):
        self.put("Download/video.mp4", "on the phone already")
        here = self.big_file()
        sent, trouble = send_files("127.0.0.1:5555", [here])
        self.assertIsNone(trouble)
        self.assertEqual(sent, ["/sdcard/Download/video (2).mp4"])
        self.assertEqual(self.on_phone("Download/video.mp4"), b"on the phone already")
        self.assertEqual(self.pushed(), [])

    def test_the_media_index_learns_in_the_background_once_each(self):
        release = os.path.join(self.tmp.name, "slow_scan")
        open(release, "w").close()  # the phone's scans wait until this goes
        android.learn_later("FAKE7", "/sdcard/Download/a.jpg")
        android.learn_later("FAKE7", "/sdcard/Download/b.jpg")
        android.learn_later("FAKE7", "/sdcard/Download/b.jpg")  # already waiting
        self.assertFalse(android.learned(0.2))  # nothing held up meanwhile
        os.unlink(release)
        self.assertTrue(android.learned(10))
        scanned = [a[1].split()[-1] for a in self.logged("log.jsonl") if a[:1] == ["shell"] and "scan_file" in a[1]]
        self.assertEqual(scanned, ["/sdcard/Download/a.jpg", "/sdcard/Download/b.jpg"])

    def test_fetching_a_file(self):
        self.put("Download/notes.txt", "hello")
        folder = os.path.join(self.tmp.name, "Downloads")
        first = fetch_file("FAKE7", "/sdcard/Download/notes.txt", folder)
        second = fetch_file("FAKE7", "/sdcard/Download/notes.txt", folder)
        self.assertEqual((os.path.basename(first), os.path.basename(second)), ("notes.txt", "notes (2).txt"))
        self.assertIsNone(fetch_file("FAKE7", "/sdcard/Download/gone.txt", folder))


if __name__ == "__main__":
    unittest.main()
