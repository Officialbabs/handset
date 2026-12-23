"""What macOS and Windows get in the place of Linux's D-Bus: the phones' notifications, what they play,
one thing playing at a time, an iPhone's Bluetooth services, all over desk.py, with a desktop that only
writes down what it's told."""

import json
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

from gi.repository import GLib

import handset  # noqa: F401
from handset import ams, ancs, apps, autopause, deskparts, gatt
from handset.desk import Desk, Helper
from handset.media import NowPlaying
from handset.notifications import Note

PHONE = "phone-1"


class Told(Desk):
    """A desktop that keeps what it's told."""

    def __init__(self):
        super().__init__()
        self.said = []

    def do(self, kind, **more):
        self.said.append({"do": kind, **more})

    def of(self, kind):
        return [said for said in self.said if said["do"] == kind]


def until(true, most=5.0):
    context, end = GLib.MainContext.default(), time.monotonic() + most
    while not true() and time.monotonic() < end:
        context.iteration(False)
        time.sleep(0.005)
    return bool(true())


class DeskTest(unittest.TestCase):
    def test_a_helper_is_told_and_heard(self):
        """A line of JSON each way with a program of its own, and its end known."""
        program = ("import json,sys\nprint(json.dumps({'on':'ready','can':['note']}),flush=True)\n"
                   "for line in sys.stdin:\n    said=json.loads(line)\n    if said['do']=='quit': break\n"
                   "    print('not json',flush=True)\n    print(json.dumps({'on':'note-pressed','id':said['id']}),flush=True)\n")
        desk, heard, ended = Helper([sys.executable, "-X", "utf8", "-c", program]), [], []
        desk.listen("note-pressed", heard.append)
        desk.listen("ended", ended.append)
        desk.do("note", id="naïve 写真")
        self.assertTrue(until(lambda: heard))
        self.assertEqual((heard[0]["id"], desk.can), ("naïve 写真", {"note"}))
        desk.stop()
        self.assertEqual(desk.process.returncode, 0)
        until(lambda: ended, 0.3)
        self.assertEqual(ended, [])  # asked to: nobody needs to know

        desk = Helper([sys.executable, "-c", "pass"])
        desk.listen("ended", ended.append)
        self.assertTrue(until(lambda: ended))
        desk.do("note", id="late")  # to nobody: nothing happens
        desk.stop()


class NotesTest(unittest.TestCase):
    def setUp(self):
        self.desk = Told()
        self.notes = deskparts.Notes(self.desk)
        patch = mock.patch.object(apps, "applications_dir", lambda: "/nowhere")
        patch.start()
        self.addCleanup(patch.stop)

    def test_shown_changed_pressed_and_gone(self):
        pressed = []
        self.notes.on_action = lambda note, button: pressed.append((note.key, button))
        note = Note(PHONE, "7", "org.example.chat", "Sam", "Hello", True, (("ancs-positive", "Accept"),))
        self.notes.show(note, "Pixel", "Chat")
        self.notes.show(Note(PHONE, "7", "org.example.chat", "Sam", "Hello again"), "Pixel", "Chat")
        first, second = self.desk.of("note")
        self.assertEqual(first["id"], second["id"])  # the same one, changed
        self.assertEqual((first["app"], first["title"], first["text"], first["buttons"], first["urgent"]),
                         ("Chat (Pixel)", "Sam", "Hello", [["ancs-positive", "Accept"]], True))
        self.desk.happened({"on": "note-pressed", "id": first["id"], "button": "default"})
        self.desk.happened({"on": "note-pressed", "id": "another's", "button": "default"})
        self.assertEqual(pressed, [("7", "default")])
        self.notes.close(PHONE, "7")
        self.notes.close(PHONE, "7")  # gone already
        self.assertEqual(self.desk.of("note-gone"), [{"do": "note-gone", "id": first["id"]}])

    def test_another_apps_under_the_same_number(self):
        self.notes.show(Note(PHONE, "7", "org.example.chat", "Sam", "Hello"), "iPhone")
        self.notes.show(Note(PHONE, "7", "org.example.mail", "News", "Hello"), "iPhone")
        self.assertEqual([said["do"] for said in self.desk.said], ["note", "note-gone", "note"])

    def test_switched_off_takes_them_all_away(self):
        for key in "12":
            self.notes.show(Note(PHONE, key, "org.example.chat", "Sam", "Hello"), "Pixel")
        self.notes.stop()
        self.assertEqual(len(self.desk.of("note-gone")), 2)
        self.assertFalse(any(self.desk.heard.values()))

    def test_a_question_is_answered_once(self):
        asker, answers = deskparts.Asker(self.desk), []
        number = asker.show("Quick Share", "Sam wants to send", [("accept", "Accept")], answers.append)
        other = asker.show("Another", "", [], answers.append)
        ident = self.desk.of("note")[0]["id"]
        self.desk.happened({"on": "note-pressed", "id": ident, "button": "accept"})
        self.desk.happened({"on": "note-closed", "id": ident})
        self.assertEqual(answers, ["accept"])
        self.assertNotEqual(number, other)
        asker.close(other)
        self.desk.happened({"on": "note-closed", "id": f"handset-{other}"})
        self.assertEqual(answers, ["accept"])  # taken away by Handset: nobody declined
        self.assertEqual(asker.show("Another", "", [], None, replaces=other), other)


class PlayerTest(unittest.TestCase):
    def setUp(self):
        self.desk, self.asked = Told(), []
        self.player = deskparts.Player(PHONE, "Pixel", lambda *said: self.asked.append(said), self.desk)

    def now(self, **more):
        return NowPlaying(**{"app": "org.example.music", "title": "Song", "artist": "Band", "playing": True, "duration": 200.0,
                             "position": 10.0, "at": time.monotonic(), "can_seek": True, **more})

    def test_told_when_it_changes_and_not_as_it_goes(self):
        self.player.show(self.now())
        self.player.show(self.now(position=10.4))  # the same song a moment on
        self.assertEqual(len(self.desk.of("playing")), 1)
        self.player.show(self.now(position=90.0))
        self.player.show(self.now(title=""))
        self.assertEqual([said["do"] for said in self.desk.said], ["playing", "playing", "playing-gone"])
        self.assertAlmostEqual(self.desk.said[1]["position"], 90.0, delta=1)

    def test_the_desktops_buttons_reach_the_phone(self):
        self.player.show(self.now())
        for event in ({"command": "toggle"}, {"command": "next"}, {"command": "seek", "place": 500}):
            self.desk.happened({"on": "media", "id": PHONE, **event})
        self.desk.happened({"on": "media", "id": "another", "command": "pause"})
        self.assertEqual(self.asked, [("toggle", 0.0), ("next", 0.0), ("seek", 200.0)])  # never past its end
        self.assertFalse(self.desk.of("playing")[1]["playing"])  # as it will be in a moment
        self.player.stop()
        self.desk.happened({"on": "media", "id": PHONE, "command": "play"})
        self.assertEqual(len(self.asked), 3)


class OnePlayingTest(unittest.TestCase):
    """What a phone and the computer's players do to each other, in quick time."""

    def setUp(self):
        for name, value in (("SOUND_S", 0), ("BETWEEN_MS", 20)):
            patch = mock.patch.object(autopause, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.desk, self.asked = Told(), []
        self.phones = {}
        for phone_id in ("a", "b"):
            player = mock.Mock(now=None)
            player.control = lambda command, _place, p=phone_id: self._control(p, command)
            self.phones[phone_id] = player
        self.one = deskparts.OnePlaying(lambda: self.phones, self.desk)
        self.one.start()
        self.addCleanup(self.one.stop)

    def _control(self, phone_id, command):
        self.asked.append((phone_id, command))
        self.play(phone_id, command == "play")

    def settled(self):
        """What started has had its say (seconds' timers come together, on the second)."""
        self.assertTrue(until(lambda: not self.one.waiting))

    def play(self, phone_id, on, duration=200.0):
        self.phones[phone_id].now = NowPlaying(title="Song", playing=on, duration=duration, app="x")
        (self.one.phone_started if on else self.one.phone_stopped)(phone_id)

    def desk_plays(self, on, duration=0.0):
        self.desk.happened({"on": "players", "players": [{"id": "music", "name": "Music", "playing": on, "duration": duration}]})

    def test_a_phone_pauses_the_computers_and_gives_it_back(self):
        self.desk_plays(True)
        self.settled()
        self.play("a", True)
        self.assertTrue(until(lambda: self.desk.of("player")))
        self.assertEqual(self.desk.of("player"), [{"do": "player", "id": "music", "command": "pause"}])
        self.desk_plays(False)
        self.play("a", False)
        self.assertTrue(until(lambda: len(self.desk.of("player")) == 2))
        self.assertEqual(self.desk.of("player")[1]["command"], "play")

    def test_the_computers_pauses_the_phones(self):
        self.play("a", True)
        self.settled()
        self.desk_plays(True)
        self.assertTrue(until(lambda: self.asked))
        self.assertEqual(self.asked, [("a", "pause")])

    def test_a_moments_sound_changes_nothing(self):
        self.play("a", True)
        self.settled()
        self.desk_plays(True, duration=2.0)
        self.settled()
        self.assertEqual(self.asked, [])


NOTE, CONTROL, DATA = ancs.NOTIFICATION_SOURCE, ancs.CONTROL_POINT, ancs.DATA_SOURCE


class GattTest(unittest.TestCase):
    """An iPhone's services over the desktop's half: the bytes are ANCS's and AMS's own."""

    def setUp(self):
        self.desk, self.notes, self.gone, self.playing, self.known = Told(), [], [], [], []
        self.ancs = gatt.DeskAncs(self.desk, self.notes.append, lambda *key: self.gone.append(key), set, self.known.append,
                                  self.playing.append, lambda name: f"app of {name}")
        self.ancs.start()
        self.ancs.allow(True)

    def here(self, *chars):
        self.desk.happened({"on": "gatt-here", "address": "somewhere", "name": "iPhone", "chars": list(chars)})

    def value(self, char, data):
        self.desk.happened({"on": "gatt-value", "char": char, "data": data.hex()})

    def written(self):
        """The writes so far, each answered as done."""
        done = 0
        while done < len(writes := self.desk.of("gatt-write")):
            self.desk.happened({"on": "gatt-done", "token": writes[done]["token"], "ok": True})
            done += 1
        return [(said["char"], bytes.fromhex(said["data"])) for said in self.desk.of("gatt-write")]

    def test_a_notification_comes_and_goes(self):
        self.assertEqual(self.desk.said, [{"do": "gatt", "wanted": True}])
        self.here(NOTE, CONTROL, DATA)
        self.assertEqual(self.known, ["somewhere"])
        flags = ancs.POSITIVE | ancs.NEGATIVE
        self.value(NOTE, struct.pack("<BBBBI", ancs.ADDED, flags, ancs.INCOMING_CALL, 1, 9))
        self.assertEqual(self.written()[-1], (CONTROL, ancs.ask_notification(9, flags)))
        texts = {ancs.APP_ID: "com.apple.mobilephone", ancs.TITLE: "Sam", ancs.SUBTITLE: "", ancs.MESSAGE: "Calling",
                 ancs.POSITIVE_LABEL: "Accept", ancs.NEGATIVE_LABEL: "Decline"}
        reply = struct.pack("<BI", ancs.GET_NOTIFICATION, 9) + b"".join(
            struct.pack("<BH", key, len(text)) + text.encode() for key, text in texts.items())
        self.value(DATA, reply[:20])  # in pieces, as it comes
        self.value(DATA, reply[20:])
        self.assertEqual(self.written()[-1], (CONTROL, ancs.ask_app("com.apple.mobilephone")))
        self.value(DATA, bytes([ancs.GET_APP]) + b"com.apple.mobilephone\0" + struct.pack("<BH", 0, 5) + b"Phone")
        note = self.notes[0]
        self.assertEqual((note.title, note.text, note.urgent, note.actions),
                         ("Sam", "Calling", True, (("ancs-positive", "Accept"), ("ancs-negative", "Decline"))))
        self.assertEqual(self.ancs.app_name(note.app), "Phone")
        self.ancs.act("9", False)
        self.assertEqual(self.written()[-1], (CONTROL, ancs.perform(9, False)))
        self.value(NOTE, struct.pack("<BBBBI", ancs.REMOVED, 0, 0, 0, 9))
        self.assertEqual(self.gone, [("iphone", "9")])

    def test_what_it_plays(self):
        self.here(NOTE, CONTROL, DATA, *ams.AMS_CHARS)
        self.assertEqual([char for char, _data in self.written()], [ams.ENTITY_UPDATE] * 2)  # what it's to say
        self.value(ams.ENTITY_UPDATE, bytes([ams.PLAYER, ams.PLAYBACK, 0]) + b"1,1.0,42.0")
        self.value(ams.ENTITY_UPDATE, bytes([ams.PLAYER, ams.NAME, 0]) + b"Music")
        self.value(ams.ENTITY_UPDATE, bytes([ams.TRACK, ams.TITLE, ams.TRUNCATED]) + b"A long")
        self.assertEqual(self.written()[-1], (ams.ENTITY_ATTRIBUTE, bytes([ams.TRACK, ams.TITLE])))
        read = self.desk.of("gatt-read")[-1]
        self.desk.happened({"on": "gatt-done", "token": read["token"], "ok": True, "data": b"A long title".hex()})
        self.assertTrue(until(lambda: self.playing))
        self.assertEqual((self.playing[-1].title, self.playing[-1].playing, self.playing[-1].app),
                         ("A long title", True, "app of Music"))
        self.ancs.media.control("next")
        self.assertEqual(self.written()[-1], (ams.REMOTE_COMMAND, bytes([ams.COMMANDS["next"]])))
        self.here(NOTE, CONTROL, DATA)  # it stops offering it
        self.assertIsNone(self.playing[-1])

    def test_not_connected_no_notifications(self):
        self.ancs.allow(False)
        self.here(NOTE, CONTROL, DATA)
        self.value(NOTE, struct.pack("<BBBBI", ancs.ADDED, 0, 0, 1, 9))
        self.assertEqual((self.desk.said[-1], self.known), ({"do": "gatt", "wanted": False}, []))
        self.ancs.stop()
        self.assertFalse(any(self.desk.heard.values()))


class SoundInTest(unittest.TestCase):
    def test_asked_for_and_told_why_not(self):
        desk, why = Told(), []
        sound = deskparts.SoundIn(desk, "iPhone", why.append)
        sound.start()
        desk.happened({"on": "sound-in", "there": True})
        desk.happened({"on": "sound-in", "there": False, "why": "Pair it first"})
        sound.stop()
        self.assertEqual((why, [said["wanted"] for said in desk.said]), (["Pair it first"], [True, False]))


if __name__ == "__main__":
    unittest.main()
