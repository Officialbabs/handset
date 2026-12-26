"""Files from nearby phones: AirDrop through Owly (airdrop.py, against a stand-in `owly` saying what
Owly 0.5.0 says) and the questions and notifications around both receivers (nearby.py)."""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from gi.repository import GLib

from handset import airdrop, nearby

HERE = os.path.dirname(os.path.abspath(__file__))


class RustStringTest(unittest.TestCase):
    def test_owlys_quoted_strings(self):
        self.assertEqual(airdrop.rust_string('"Jane’s iPhone" ("iPhone") wants'), ("Jane’s iPhone", ' ("iPhone") wants'))
        self.assertEqual(airdrop.rust_string(r'"Jane\'s \"new\" \u{1f600} a\\b"'), ("Jane's \"new\" 😀 a\\b", ""))
        self.assertIsNone(airdrop.rust_string("no quotes"))
        self.assertIsNone(airdrop.rust_string('"never ends'))


class OwlyCase(unittest.TestCase):
    """The stand-in owly first on the PATH, its state in a folder of the test's own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir)
        owly = os.path.join(bin_dir, "owly")
        with open(owly, "w") as file:
            file.write(f"#!/bin/sh\nexec {sys.executable} {os.path.join(HERE, 'fakeowly.py')} \"$@\"\n")
        os.chmod(owly, os.stat(owly).st_mode | stat.S_IEXEC)
        self.saved = {k: os.environ.get(k) for k in ("PATH", "FAKEOWLY_DIR")}
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
        os.environ["FAKEOWLY_DIR"] = self.tmp.name
        self.folder = os.path.join(self.tmp.name, "Downloads")
        self.offers, self.done, self.down = [], [], []
        self.event = threading.Event()
        self.answer_s = airdrop.ANSWER_S
        self.awdl = False  # Owly's link up, for a radio someone else holds
        self.awdl_up = airdrop.awdl_up
        airdrop.awdl_up = lambda: self.awdl

    def tearDown(self):
        airdrop.ANSWER_S = self.answer_s
        airdrop.awdl_up = self.awdl_up
        if getattr(self, "drop", None):
            self.drop.stop()
            ended(self.drop.radio.process, self.drop.receiver)
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def offering(self, *offers, ask_s=None):
        with open(os.path.join(self.tmp.name, "offers.json"), "w") as file:
            json.dump(list(offers), file)
        if ask_s is not None:
            with open(os.path.join(self.tmp.name, "ask_s"), "w") as file:
                file.write(str(ask_s))

    def start(self, on_offer=None):
        def offered(offer):
            self.offers.append(offer)
            if on_offer:
                on_offer(offer)
            self.event.set()

        def finished(offer, paths, why):
            self.done.append((offer, paths, why))
            self.event.set()

        def gone(why):
            self.down.append(why)
            self.event.set()

        self.drop = airdrop.AirDrop("Sam’s Laptop", self.folder, offered, finished, gone)
        self.assertIsNone(self.drop.start(600))

    def wait_for(self, what, seconds=10):
        end = time.monotonic() + seconds
        while not what() and time.monotonic() < end:
            self.event.wait(0.1)
            self.event.clear()
        self.assertTrue(what(), "never happened")



class AirDropTest(OwlyCase):
    """airdrop.AirDrop running the stand-in owly: radio, receiver, questions and answers."""

    def answers(self):
        try:
            return open(os.path.join(self.tmp.name, "answers")).read().split()
        except OSError:
            return []

    def test_a_photo_accepted_arrives(self):
        self.offering({"sender": 'Jane "Blue" iPhone', "files": [["IMG_0001.jpg", 2131394, "public.jpeg"]]})
        self.start(on_offer=lambda offer: offer.accept())
        self.wait_for(lambda: self.done)
        offer, paths, why = self.done[0]
        self.assertEqual(offer.sender, 'Jane "Blue" iPhone')
        self.assertEqual(offer.files, [("IMG_0001.jpg", 2131394, "public.jpeg")])
        self.assertIsNone(why)
        self.assertEqual(paths, [os.path.join(self.folder, "IMG_0001.jpg")])
        self.assertEqual(os.path.getsize(paths[0]), 2131394)
        self.assertEqual(self.answers(), ["y"])

    def test_several_files_and_then_a_decline(self):
        self.offering({"sender": "Jane’s iPhone", "files": [["a.jpg", 10, "public.jpeg"], ["b.mov", 20, "com.apple.quicktime-movie"]]},
                      {"sender": "Someone", "files": [["c.jpg", 5, "public.jpeg"]]})
        self.start(on_offer=lambda offer: offer.accept() if offer.sender == "Jane’s iPhone" else offer.decline())
        self.wait_for(lambda: len(self.done) == 2)
        self.assertEqual(sorted(os.path.basename(p) for p in self.done[0][1]), ["a.jpg", "b.mov"])
        self.assertEqual(self.done[1][1:], (None, "declined"))
        self.assertFalse(os.path.exists(os.path.join(self.folder, "c.jpg")))
        self.wait_for(lambda: self.answers() == ["y", "n"])  # the "n" is read just after it's sent

    def test_an_answer_too_late_is_never_sent(self):
        airdrop.ANSWER_S = 0.3
        self.offering({"sender": "Jane’s iPhone", "files": [["a.jpg", 10, "public.jpeg"]]}, ask_s=1)
        self.start()
        self.wait_for(lambda: self.offers)
        time.sleep(0.5)
        self.offers[0].accept()  # after ANSWER_S: a "y" here would answer the next request
        self.wait_for(lambda: self.done)
        self.assertEqual(self.done[0][1:], (None, "not answered in time"))
        self.assertEqual(self.answers(), [])

    def test_a_failure_said_on_the_questions_line(self):
        self.offering({"sender": "Jane’s iPhone", "files": [["a.jpg", 10, "public.jpeg"]], "fail": "the connection closed"})
        self.start(on_offer=lambda offer: offer.accept())
        self.wait_for(lambda: self.done)
        self.assertEqual(self.done[0][1:], (None, "the connection closed"))

    def test_a_link(self):
        self.offering({"sender": "Jane’s iPhone", "urls": ["https://example.com/a"]})
        self.start(on_offer=lambda offer: offer.accept())
        self.wait_for(lambda: self.done)
        offer, paths, why = self.done[0]
        self.assertEqual((offer.text, paths, why), ("https://example.com/a", [], None))

    def test_a_radio_that_wont_come_up_says_why(self):
        with open(os.path.join(self.tmp.name, "radio_fails"), "w") as file:
            file.write("your access point is on channel 36: shared mode needs 6, 44 or 149")
        self.start()
        self.wait_for(lambda: self.down)
        self.assertEqual(self.down, ["your access point is on channel 36: shared mode needs 6, 44 or 149"])
        self.assertIsNone(self.drop.receiver)

    def test_stopped_it_gives_the_radio_back(self):
        self.offering()
        self.start()
        self.wait_for(lambda: self.drop.receiver is not None)
        self.drop.stop()
        self.wait_for(lambda: self.down)
        self.assertEqual(self.down, [None])
        ended(self.drop.radio.process, self.drop.receiver)

    def test_a_radio_someone_else_holds_is_borrowed(self):
        with open(os.path.join(self.tmp.name, "radio_busy"), "w") as file:
            file.write("the radio is in use: lease 7")
        self.awdl = True
        self.offering({"sender": "Jane’s iPhone", "files": [["a.jpg", 10, "public.jpeg"]]})
        self.start(on_offer=lambda offer: offer.accept())
        self.wait_for(lambda: self.done)
        self.assertTrue(self.drop.radio.borrowed)
        self.assertEqual(self.done[0][1], [os.path.join(self.folder, "a.jpg")])
        self.awdl = False  # its holder gave it back
        self.wait_for(lambda: self.down)
        self.assertEqual(self.down, ["the radio went down"])
        ended(self.drop.receiver)

    def test_without_owly(self):
        os.environ["PATH"] = "/nonexistent"
        drop = airdrop.AirDrop("x", self.folder, print, print, print)
        self.assertIn("Owly", drop.start(10))


class AirDropSendTest(OwlyCase):
    """Sending: the receivers `owly browse` finds, and `owly send` to one."""

    def receivers(self, *found):
        with open(os.path.join(self.tmp.name, "receivers.json"), "w") as file:
            json.dump(list(found), file)

    def sent(self):
        try:
            return json.load(open(os.path.join(self.tmp.name, "sent.json")))
        except OSError:
            return {}

    def test_receivers_found_and_lost(self):
        browse_s = airdrop.BROWSE_S
        airdrop.BROWSE_S = 0.3
        self.addCleanup(setattr, airdrop, "BROWSE_S", browse_s)
        self.receivers({"id": "334daac4e2d7", "name": "Jane’s iPhone"}, {"id": "1a2b3c4d5e6f", "name": 'Sam "S" iPad'})
        found, lost = [], []
        finder = airdrop.Finder("Sam’s Laptop", found.append, lost.append)
        self.addCleanup(lambda: (finder.stop(), ended(finder.radio.process, finder.browser)))
        self.assertIsNone(finder.start(60))
        self.wait_for(lambda: len(found) == 2)
        self.assertEqual([(f.id, f.name) for f in found],
                         [("334daac4e2d7", "Jane’s iPhone"), ("1a2b3c4d5e6f", 'Sam "S" iPad')])
        self.receivers({"id": "334daac4e2d7", "name": "Jane’s iPhone"})
        self.wait_for(lambda: lost == ["1a2b3c4d5e6f"], seconds=5)
        self.assertEqual(len(found), 2)  # each found once

    def sending(self, answer):
        self.receivers({"id": "334daac4e2d7", "name": "Jane’s iPhone", "answer": answer})
        path = os.path.join(self.tmp.name, "photo one.jpg")
        with open(path, "wb") as file:
            file.write(b"x" * 1000)
        events = []
        send = airdrop.Send(airdrop.Found("334daac4e2d7", "Jane’s iPhone"), [path], "Sam’s Laptop",
                            lambda kind, value: (events.append((kind, value)), self.event.set()))
        send.start()
        return send, events

    def test_sent_and_accepted(self):
        _send, events = self.sending("accept")
        self.wait_for(lambda: events and events[-1][0] in ("done", "failed", "declined"))
        self.assertEqual([kind for kind, _ in events][:2], ["connecting", "asking"])
        self.assertIn(("progress", (1000, 1000)), events)
        self.assertEqual(events[-1], ("done", None))
        self.assertEqual(self.sent(), {"334daac4e2d7": ["photo one.jpg"]})

    def test_declined_and_failed(self):
        _send, events = self.sending("decline")
        self.wait_for(lambda: events and events[-1][0] in ("done", "failed", "declined"))
        self.assertEqual(events[-1], ("declined", None))
        _send, events = self.sending("fail")
        self.wait_for(lambda: events and events[-1][0] in ("done", "failed", "declined"))
        self.assertEqual(events[-1], ("failed", "the connection closed"))

    def test_cancelled_while_asking(self):
        send, events = self.sending("slow")
        self.wait_for(lambda: ("asking", None) in events)
        send.cancel()
        self.wait_for(lambda: events[-1][0] == "failed")
        self.assertEqual(events[-1], ("failed", "cancelled"))
        self.assertEqual([kind for kind, _ in events].count("failed"), 1)

    def test_nobody_there(self):
        self.receivers()
        events = []
        send = airdrop.Send(airdrop.Found("gone", "Gone"), [os.path.abspath(__file__)], "x",
                            lambda kind, value: (events.append((kind, value)), self.event.set()))
        send.start()
        self.wait_for(lambda: events and events[-1][0] == "failed")
        self.assertIn("no AWDL peer answered", events[-1][1])

    def test_a_folder_isnt_sent(self):
        events = []
        airdrop.Send(airdrop.Found("x", "x"), [self.tmp.name], "x", lambda k, v: events.append((k, v)))._send()
        self.assertEqual(events[0][0], "failed")


def ended(*processes, seconds=10):
    """Owly's commands (the stand-in's) ended."""
    for process in processes:
        if process:
            process.wait(timeout=seconds)


class FakeNotifier:
    def __init__(self):
        self.shown, self.closed, self.number = {}, [], 0

    def show(self, summary, body, buttons, on_answer, replaces=0, urgent=False, icon=""):
        self.number += 1
        self.shown[self.number] = (summary, body, [b[0] for b in buttons], on_answer)
        return self.number

    def close(self, number):
        self.closed.append(number)

    def press(self, number, action):
        self.shown[number][3](action)

    def find(self, summary):
        return [n for n, shown in self.shown.items() if shown[0] == summary]


class FakeReceiver:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class FakeOffer:
    def __init__(self, sender="Pixel 7", files=(("IMG_1.jpg", 2_000_000, "image/jpeg"),), text=None, pin=None):
        self.sender, self.files, self.text, self.pin = sender, list(files), text, pin
        self.answers = []

    def accept(self):
        self.answers.append("accept")

    def decline(self):
        self.answers.append("decline")


def turn(seconds=0.2):
    """GLib's main loop, for a moment."""
    context, end = GLib.MainContext.default(), time.monotonic() + seconds
    while time.monotonic() < end:
        context.iteration(False)
        time.sleep(0.01)


class NearbyTest(unittest.TestCase):
    def setUp(self):
        # The Control Center switch's files go to a runtime folder of the test's own.
        self.run = tempfile.TemporaryDirectory()
        self.saved_run = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.run.name
        self.notes = FakeNotifier()
        self.drop, self.share = FakeReceiver(), FakeReceiver()
        self.near = nearby.Nearby(self.notes, folder="/tmp/Downloads", name="Sam’s Laptop",
                                  airdrop_maker=lambda n, s: self.drop, quickshare_maker=lambda n: self.share)
        self.ask_s = dict(nearby.ASK_S)

    def tearDown(self):
        nearby.ASK_S.update(self.ask_s)
        self.near.hide()
        if self.saved_run is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self.saved_run
        self.run.cleanup()

    def switch(self):
        """What the Control Center's switch shows: on or off, and the line under its name."""
        on = os.path.exists(os.path.join(self.run.name, nearby.SHOWN_FILE))
        with open(os.path.join(self.run.name, nearby.WORDS_FILE)) as file:
            return on, file.read().strip()

    def test_the_switch_on_while_visible_and_off_after(self):
        self.near.show(600)
        self.assertEqual(self.switch(), (True, "10 min left"))
        self.near.hide()
        self.assertEqual(self.switch(), (False, "Off"))

    def test_the_switch_off_when_the_time_is_up(self):
        self.near.show(1)
        turn(2.5)  # GLib's whole-second timers come within a second of their time
        self.assertFalse(self.near.visible)
        self.assertEqual(self.switch(), (False, "Off"))

    def test_the_switch_off_when_shown_again_fails(self):
        self.near.show(600)
        self.near.airdrop_maker = lambda n, s: "Owly isn't installed"
        self.near.quickshare_maker = lambda n: "no network"
        self.near.show(600)
        self.assertEqual(self.switch(), (False, "Off"))

    def test_the_switch_says_android_only_without_airdrop(self):
        """AirDrop's radio refused (the Wi-Fi on a channel it can't share): Quick Share still
        listens, and the switch doesn't claim AirDrop does."""
        self.near.airdrop_maker = lambda n, s: "Owly isn't installed"
        self.near.show(600)
        self.assertEqual(self.switch(), (True, nearby.ANDROID_ONLY))
        # Its radio going down after it started says the same.
        self.near.airdrop_maker = lambda n, s: self.drop
        self.near.show(600)
        self.assertEqual(self.switch(), (True, "10 min left"))
        self.near._down("airdrop", "Your Wi-Fi network is on 2412 MHz, but AirDrop can only share channel 6, 44 or 149 with it")
        self.assertEqual(self.switch(), (True, nearby.ANDROID_ONLY))
        self.near._tick()
        self.assertEqual(self.switch(), (True, nearby.ANDROID_ONLY))

    def test_the_minutes_left(self):
        self.assertEqual(nearby.shown_words(1000.0, now=400.0), "10 min left")
        self.assertEqual(nearby.shown_words(1000.0, now=401.0), "10 min left")
        self.assertEqual(nearby.shown_words(1000.0, now=941.0), "1 min left")
        self.assertEqual(nearby.shown_words(1000.0, now=1200.0), "1 min left")

    def test_visible_says_so_and_stops(self):
        self.assertIsNone(self.near.show(600))
        status = self.notes.find("Visible to nearby phones")
        self.assertEqual(len(status), 1)
        body = self.notes.shown[status[0]][1]
        self.assertIn("“Sam’s Laptop” in AirDrop and Quick Share", body)
        self.assertIn("Everyone for 10 Minutes", body)
        self.notes.press(status[0], "stop")
        self.assertTrue(self.drop.stopped and self.share.stopped)
        self.assertFalse(self.near.visible)

    def test_an_offer_asked_and_accepted(self):
        self.near.show(600)
        offer = FakeOffer(pin="4821")
        self.near.offered("quickshare", offer)
        turn()
        asked = self.notes.find("Quick Share")
        self.assertEqual(len(asked), 1)
        summary, body, buttons, _ = self.notes.shown[asked[0]]
        self.assertEqual(body, "Pixel 7 wants to send IMG_1.jpg (2.0 MB). The phone shows the code 4821.")
        self.assertEqual(buttons, ["accept", "decline"])
        self.notes.press(asked[0], "accept")
        self.assertEqual(offer.answers, ["accept"])
        self.assertIn(asked[0], self.notes.closed)  # it stays on screen otherwise (resident)

    def test_a_declined_offer_goes_from_the_screen(self):
        self.near.show(600)
        offer = FakeOffer(sender="Jane’s iPhone")
        self.near.offered("airdrop", offer)
        turn()
        asked = self.notes.find("AirDrop")
        self.notes.press(asked[0], "decline")
        self.assertEqual(offer.answers, ["decline"])
        self.assertEqual(self.notes.closed, [asked[0]])

    def test_unanswered_is_no(self):
        nearby.ASK_S["airdrop"] = 1
        self.near.show(600)
        offer = FakeOffer(sender="Jane’s iPhone")
        self.near.offered("airdrop", offer)
        turn(1.5)
        self.assertEqual(offer.answers, ["decline"])
        self.assertIn(self.notes.find("AirDrop")[0], self.notes.closed)

    def test_dismissed_is_no(self):
        self.near.show(600)
        offer = FakeOffer()
        self.near.offered("quickshare", offer)
        turn()
        self.notes.press(self.notes.find("Quick Share")[0], "closed")
        self.assertEqual(offer.answers, ["decline"])

    def test_what_came_and_what_didnt(self):
        self.near.show(600)
        offer = FakeOffer()
        self.near.done(offer, ["/tmp/Downloads/IMG_1.jpg"], None)
        self.near.done(FakeOffer(sender="Jane’s iPhone"), None, "the iPhone stopped sending")
        self.near.done(FakeOffer(sender="Quiet"), None, "declined")
        turn()
        came = self.notes.find("IMG_1.jpg from Pixel 7")
        self.assertEqual(self.notes.shown[came[0]][2], ["open", "show"])
        failed = self.notes.find("Nothing came from Jane’s iPhone")
        self.assertEqual(self.notes.shown[failed[0]][1], "The iPhone stopped sending.")
        self.assertEqual(self.notes.find("Nothing came from Quiet"), [])  # declined here: nothing to say

    def test_hidden_declines_whats_still_asked(self):
        self.near.show(600)
        offer = FakeOffer()
        self.near.offered("quickshare", offer)
        turn()
        self.near.hide()
        self.assertEqual(offer.answers, ["decline"])

    def test_neither_can_start(self):
        near = nearby.Nearby(self.notes, folder="/tmp", name="x", airdrop_maker=lambda n, s: "Owly isn't installed",
                             quickshare_maker=lambda n: "no Bluetooth")
        self.assertIn("Owly isn't installed", near.show(600))
        self.assertFalse(near.visible)
        self.assertEqual(len(self.notes.find("Not visible to nearby phones")), 1)

    def test_airdrop_going_leaves_quick_share(self):
        self.near.show(600)
        self.near.down("airdrop", "the radio went down: the access point changed channel")
        turn()
        self.assertTrue(self.near.visible)
        self.assertIsNone(self.near.airdrop)
        self.assertEqual(len(self.notes.find("AirDrop stopped")), 1)

    def test_turned_on_again_the_one_before_doesnt_end_it(self):
        """Turned on while it was on: the radio before gives way, and says it's gone a moment
        later, when the new one is already up. It isn't the new one that went."""
        made = []

        class Drop(FakeReceiver):
            def __init__(self, _name, _folder, _on_offer, _on_done, on_down):
                super().__init__()
                self.on_down = on_down
                made.append(self)

            def start(self, _seconds):
                return None

        self.near.airdrop_maker = nearby._airdrop
        with mock.patch.object(airdrop, "AirDrop", Drop), mock.patch.object(nearby.system, "NAME", "Linux"):
            self.near.show(600)
            self.near.show(600)
        self.assertTrue(made[0].stopped)
        made[0].on_down(None)
        turn()
        self.assertIs(self.near.airdrop, made[1])
        self.assertEqual(self.switch(), (True, "10 min left"))
        self.near.hide()
        self.assertTrue(made[1].stopped)
        # Its own going still counts.
        with mock.patch.object(airdrop, "AirDrop", Drop), mock.patch.object(nearby.system, "NAME", "Linux"):
            self.near.show(600)
        made[2].on_down("the radio went down")
        turn()
        self.assertEqual(self.switch(), (True, nearby.ANDROID_ONLY))

    def test_offer_words(self):
        self.assertEqual(nearby.offer_words(FakeOffer(files=[("a", 1500, ""), ("b", 2500, "")])), "2 files (4.0 KB)")
        self.assertEqual(nearby.offer_words(FakeOffer(files=[], text="https://x")), "https://x")


if __name__ == "__main__":
    unittest.main()


class AirDropSwitchTest(unittest.TestCase):
    """The AirDrop switch in Ada's Control Center: its desktop entry, and turning it off."""

    def test_the_entry_names_the_files_and_the_commands(self):
        entry = GLib.KeyFile()
        entry.load_from_file(os.path.join(HERE, "..", "handset-airdrop.desktop.in"), GLib.KeyFileFlags.NONE)
        group = "Desktop Entry"
        self.assertEqual(entry.get_string(group, "X-Ada-ControlCenter"), "toggle")
        self.assertEqual(entry.get_string(group, "X-Ada-ControlCenter-State"), nearby.SHOWN_FILE)
        self.assertEqual(entry.get_string(group, "X-Ada-ControlCenter-Subtitle"), nearby.WORDS_FILE)
        self.assertEqual(entry.get_string(group, "X-Ada-ControlCenter-Name"), "AirDrop")
        # The desktop takes no switch from a hidden entry.
        self.assertNotIn("NoDisplay", entry.get_keys(group)[0])
        self.assertEqual(entry.get_string_list(group, "Actions"), ["on", "off"])
        self.assertEqual(entry.get_string("Desktop Action on", "Exec"), "@EXEC@ --receive")
        self.assertEqual(entry.get_string("Desktop Action off", "Exec"), "@EXEC@ --stop-receiving")

    def test_off_with_no_sync_clears_what_one_left(self):
        from handset import appsync

        with tempfile.TemporaryDirectory() as run:
            saved = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = run
            try:
                with open(os.path.join(run, nearby.SHOWN_FILE), "w") as file:
                    file.write("1\n")
                appsync.ask_to_stop_receiving()  # no sync holds the lock in this folder
                self.assertFalse(os.path.exists(os.path.join(run, nearby.SHOWN_FILE)))
                self.assertFalse(os.path.exists(appsync.stop_receiving_path()))
                with open(os.path.join(run, nearby.WORDS_FILE)) as file:
                    self.assertEqual(file.read().strip(), "Off")
            finally:
                if saved is None:
                    os.environ.pop("XDG_RUNTIME_DIR", None)
                else:
                    os.environ["XDG_RUNTIME_DIR"] = saved
