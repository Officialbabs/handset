"""Phones on Wi-Fi as adb itself finds them, where there's no Avahi."""

import threading
import unittest
from unittest import mock

import handset.android as android
from handset.discover import AdbBrowser, parse_services
from gi.repository import GLib

SAID = ("List of discovered mdns services\r\n"
        "adb-R3CN90ABCDE-q1w2e3\t_adb-tls-connect._tcp\t192.168.1.5:37123\r\n"
        "adb-R3CN90ABCDE-q1w2e3\t_adb-tls-pairing._tcp.\t192.168.1.5:41999\r\n"
        "adb-26 Phone-x\t_adb-tls-connect._tcp\t10.0.0.9:5555\r\n"
        "* daemon started successfully\r\n\r\n")


class ServicesTest(unittest.TestCase):
    def test_what_adb_lists(self):
        self.assertEqual(parse_services(SAID), [
            ("adb-R3CN90ABCDE-q1w2e3", "_adb-tls-connect._tcp", "192.168.1.5", 37123),
            ("adb-R3CN90ABCDE-q1w2e3", "_adb-tls-pairing._tcp", "192.168.1.5", 41999),
            ("adb-26 Phone-x", "_adb-tls-connect._tcp", "10.0.0.9", 5555)])
        self.assertEqual(parse_services("List of discovered mdns services\n"), [])


class BrowserTest(unittest.TestCase):
    def setUp(self):
        self.found, self.lost = [], []
        self.browser = AdbBrowser("_adb-tls-connect._tcp", lambda *at: self.found.append(at), self.lost.append)
        self.ending = threading.Event()

    def listed(self, text):
        self.browser._listed(self.ending, parse_services(text))

    def test_each_once_and_again_when_it_moves(self):
        self.listed(SAID)
        self.listed(SAID)
        self.assertEqual(self.found, [("adb-R3CN90ABCDE-q1w2e3", "192.168.1.5", 37123), ("adb-26 Phone-x", "10.0.0.9", 5555)])
        self.listed(SAID.replace("37123", "37999"))
        self.assertEqual(self.found[2:], [("adb-R3CN90ABCDE-q1w2e3", "192.168.1.5", 37999)])
        self.assertEqual(self.lost, [])

    def test_gone(self):
        self.listed(SAID)
        self.listed("")
        self.assertEqual(sorted(self.lost), ["adb-26 Phone-x", "adb-R3CN90ABCDE-q1w2e3"])

    def test_nothing_once_stopped(self):
        self.ending.set()
        self.listed(SAID)
        self.assertEqual(self.found, [])

    def test_it_asks_adb_and_an_adb_that_isnt_there_isnt_the_end(self):
        asked = []

        def adb(_serial, *args, timeout):
            asked.append(args)
            if len(asked) == 1:
                raise FileNotFoundError("adb isn't installed")
            return SAID

        with mock.patch.object(android, "adb", adb), mock.patch("handset.discover.LOOK_EVERY_S", 0.01):
            self.assertTrue(self.browser.start())
            loop = GLib.MainLoop()
            GLib.timeout_add(5000, loop.quit)
            GLib.timeout_add(10, lambda: loop.quit() if self.found else True)
            loop.run()
            self.browser.stop()
        self.assertEqual(asked[0], ("mdns", "services"))
        self.assertEqual(len(self.found), 2)


if __name__ == "__main__":
    unittest.main()
