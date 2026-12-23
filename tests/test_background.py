"""Handset without a window on macOS and Windows (background.py): the menu of its icon, and what
choosing from it does; and what an iPhone is told of a computer that can't be asked its name."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import handset  # noqa: F401
from handset import appsync, background, nearby, pairing, system
from handset.desk import Desk


class FakeDesk(Desk):
    def __init__(self):
        super().__init__()
        self.told = []

    def do(self, what, **more):
        self.told.append((what, more))


class FakeSync:
    def __init__(self):
        self.on_phones, self.nearby, self.reconnect, self.phones_now, self.events = None, None, None, [], []

    def start(self):
        self.events.append("start")

    def stop(self):
        self.events.append("stop")

    def to_reconnect(self):
        return set()


class TrayTest(unittest.TestCase):
    def setUp(self):
        self.desk, self.left, self.opened, self.commands = FakeDesk(), [], [], []
        for patch in (mock.patch.object(background, "AppSync", FakeSync),
                      mock.patch.object(background.desk, "here", lambda: self.desk),
                      mock.patch.object(background.apps, "open_window", self.opened.append),
                      mock.patch.object(background, "ask_to_receive", lambda: self.commands.append("receive")),
                      mock.patch.object(background, "ask_to_stop_receiving", lambda: self.commands.append("stop receiving")),
                      mock.patch.object(system, "HAS", system.HAS | {"nearby"}),
                      mock.patch("handset.adbwifi.WifiReconnect", lambda _wanted: SimpleNamespace(start=lambda: None))):
            patch.start()
            self.addCleanup(patch.stop)
        self.background = background.Background(lambda: self.left.append(True))
        self.background.start()

    def tearDown(self):
        self.background.stop()
        self.assertNotIn(self.background._tray, nearby.heard)

    def menu(self):
        return self.desk.told[-1][1]["items"]

    def test_the_menu_is_the_phones_here_now(self):
        self.assertEqual([item[1] for item in self.menu() if item], ["Phones and settings…", "Visible to nearby phones", "Quit Handset"])
        self.background.sync.phones_now = [SimpleNamespace(id="P1", name="Pixel", online=True),
                                           SimpleNamespace(id="P2", name="Old one", online=False)]
        self.background.sync.on_phones()
        self.assertEqual(self.menu()[:2], [["phone:P1", "Pixel", None], []])
        told = len(self.desk.told)
        self.background.sync.on_phones()  # as it was: not told again
        self.assertEqual(len(self.desk.told), told)
        self.background.sync.nearby = SimpleNamespace(visible=True)
        self.background.sync.on_phones()
        self.assertIn(["receive", "Visible to nearby phones", True], self.menu())

    def test_what_choosing_does(self):
        for ident in ("phone:P1", "open", "phones", "receive"):
            self.desk.happened({"on": "tray-pressed", "id": ident})
        self.background.sync.nearby = SimpleNamespace(visible=True)
        self.background._pressed({"id": "receive"})
        self.assertEqual((self.opened, self.commands, self.left), (["P1", None, None], ["receive", "stop receiving"], []))
        self.background._pressed({"id": "quit"})
        self.assertEqual(self.left, [True])


class ComputerTest(unittest.TestCase):
    def test_an_iphone_knows_this_computer_again(self):
        self.assertIsNone(pairing.this_computer() if system.NAME == "Linux" else None)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(system, "NAME", "Windows"), \
                mock.patch.object(system, "config_dir", lambda: folder), mock.patch.object(system, "computer_name", lambda: "Zoë’s PC"):
            first, again = pairing.this_computer(), pairing.this_computer()
            self.assertEqual((first["HANDSET_COMPUTER"], len(first["HANDSET_COMPUTER_ID"])), ("Zoë’s PC", 32))
            self.assertEqual(first["HANDSET_COMPUTER_ID"], again["HANDSET_COMPUTER_ID"])
            self.assertEqual(os.listdir(os.path.join(folder, "handset")), ["computer-id"])


class ForgetTest(unittest.TestCase):
    def test_what_windows_was_told_is_taken_back(self):
        ran, asked = [], []
        with mock.patch.object(system, "start_at_sign_in", lambda *args: asked.append(args)), \
                mock.patch.object(appsync.subprocess, "run", lambda command, **_more: ran.append(command[-1])):
            appsync.forget_computer()
        self.assertEqual((asked, ran), ([(False, [])], ["--forget"]))


if __name__ == "__main__":
    unittest.main()
