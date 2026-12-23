"""The phones' apps as Start menu shortcuts or small apps (launchers.py), and one Handset at a time on
macOS (one.py): tried anywhere, with a stand-in for Windows' part."""

import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from gi.repository import GLib

import handset  # noqa: F401
from handset import apps, launchers, one, system
from handset.apps import PhoneApp

# handset-desk.exe's "shortcuts": what each line asks for, kept in the shortcut's place.
SHORTCUTS = """#!{python}
import json, sys
assert sys.argv[1:] == ["shortcuts"]
for line in sys.stdin.buffer:
    args = json.loads(line)
    said = dict(zip(args[::2], args[1::2]))
    json.dump(said, open(said["--to"], "w"))
"""


@unittest.skipIf(sys.platform == "win32", "the stand-in is a script")
class LaunchersTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.where = os.path.join(folder.name, "Phone Apps")
        program = os.path.join(folder.name, "desk")
        with open(program, "w") as file:
            file.write(SHORTCUTS.format(python=sys.executable))
        os.chmod(program, 0o755)
        for patch in (mock.patch.dict(os.environ, {"XDG_DATA_HOME": os.path.join(folder.name, "data"), "HANDSET_DESK": program,
                                                   "HANDSET_LAUNCHERS": self.where}),
                      mock.patch.object(system, "NAME", "Windows")):
            patch.start()
            self.addCleanup(patch.stop)

    def app(self, name, phone="Pixel"):
        return PhoneApp(f"id-{phone}", phone, "android", f"org.example.{name.lower()}", name)

    def names(self):
        return sorted(os.listdir(self.where)) if os.path.isdir(self.where) else []

    def test_like_the_entries_and_no_more_than_needed(self):
        apps.write_phone_entry("id-Pixel", "Pixel", "android")
        for name in ("Chat", "Maps"):
            apps.write_entry(self.app(name))
        self.assertEqual(launchers.match(), 3)
        self.assertEqual(self.names(), ["Chat (Pixel).lnk", "Maps (Pixel).lnk", "Pixel.lnk"])
        with open(os.path.join(self.where, "Chat (Pixel).lnk")) as file:
            said = json.load(file)
        self.assertEqual(said["--id"], self.app("Chat").id)
        self.assertEqual(said["--target"], sys.executable)
        self.assertTrue(said["--args"].endswith("--phone id-Pixel --app org.example.chat"), said["--args"])
        self.assertEqual(launchers.match(), 0)  # as they were
        apps.set_hidden("id-Pixel", "org.example.maps", True)  # its phone's away
        self.assertEqual(launchers.match(), 1)
        self.assertEqual(self.names(), ["Chat (Pixel).lnk", "Pixel.lnk"])
        apps.set_hidden("id-Pixel", "org.example.maps", False)
        os.unlink(os.path.join(self.where, "Chat (Pixel).lnk"))
        self.assertEqual(launchers.match(), 2)
        self.assertEqual(launchers.match([]), 3)
        self.assertFalse(os.path.exists(self.where))

    def test_what_isnt_handsets_stays(self):
        os.makedirs(self.where)
        mine = os.path.join(self.where, "Chat (Pixel).lnk")
        with open(mine, "w") as file:
            file.write("the person's")
        apps.write_entry(self.app("Chat"))
        launchers.match()
        self.assertEqual(self.names(), ["Chat (Pixel) 2.lnk", "Chat (Pixel).lnk"])
        launchers.match([])
        self.assertEqual(self.names(), ["Chat (Pixel).lnk"])
        with open(mine) as file:
            self.assertEqual(file.read(), "the person's")

    def test_names_windows_takes_and_two_phones_alike(self):
        apps.write_entry(PhoneApp("one", "Pixel", "android", "org.example.a", "What: now?"))
        apps.write_entry(PhoneApp("two", "Pixel", "android", "org.example.a", "What: now?"))
        launchers.match()
        self.assertEqual(self.names(), ["What_ now_ (Pixel) 2.lnk", "What_ now_ (Pixel).lnk"])

    def test_a_new_name_is_a_new_shortcut(self):
        apps.write_entry(self.app("Chat"))
        launchers.match()
        apps.write_entry(PhoneApp("id-Pixel", "Pixel", "android", "org.example.chat", "Talk"))
        self.assertEqual(launchers.match(), 1)
        self.assertEqual(self.names(), ["Talk (Pixel).lnk"])

    def test_the_icon_as_windows_wants_it(self):
        apps.write_entry(self.app("Chat"))
        png = apps.named_icon("id-Pixel", "org.example.chat")
        path = launchers.ico(png)
        with open(path, "rb") as file:
            data = file.read()
        with open(png, "rb") as file:
            picture = file.read()
        _zero, kind, count, wide, high, _c, _r, _p, bits, size, at = struct.unpack("<HHHBBBBHHII", data[:22])
        self.assertEqual((kind, count, wide, high, bits, size, at), (1, 1, 192, 192, 32, len(picture), 22))
        self.assertEqual(data[22:], picture)


@unittest.skipIf(sys.platform == "win32", "macOS's")
class OneTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")  # (a socket's path is short)
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": folder.name})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_second_hands_over_and_goes(self):
        first, heard = one.One(), []
        self.assertFalse(first.hand_over(["--phones"]))
        first.listen(heard.append)
        took = []
        second = threading.Thread(target=lambda: took.append(one.One().hand_over(["--phone", "naïve", "--app", "x"])))
        second.start()
        end = time.monotonic() + 5
        while not (heard and took) and time.monotonic() < end:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.005)
        second.join()
        self.assertEqual((heard, took), ([["--phone", "naïve", "--app", "x"]], [True]))
        first.stop()
        after = one.One()
        self.assertFalse(after.hand_over([]))  # the first is gone: this is the one now
        after.stop()

    def test_one_that_doesnt_answer_doesnt_stop_another(self):
        stuck = one.One()
        self.assertFalse(stuck.hand_over([]))  # held, and never listening
        with mock.patch.object(one, "STARTING_S", 0.3):
            self.assertFalse(one.One().hand_over([]))
        stuck.stop()


if __name__ == "__main__":
    unittest.main()
