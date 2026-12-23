"""What the background sync gives the desktop on macOS and Windows, over desk.py: the same calls as
Linux's own (named beside each), so everything that uses them is the same everywhere. The phones'
notifications (Notes, as notifications.Desk), what they play (Player, as media.PhonePlayer), the
questions nearby phones raise (Asker, as nearby.Notifier), one thing playing at a time (OnePlaying, as
autopause.AutoPause), and an iPhone's sound (SoundIn, as bluetooth.BluetoothSound)."""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import time
from collections.abc import Callable

from gi.repository import GLib

from . import apps, autopause
from .desk import Desk
from .log import debug
from .media import JUMP_S, NowPlaying
from .notifications import Note


class Notes:
    """The phones' notifications: each under its app's name and icon, opening the app when pressed."""

    def __init__(self, desk: Desk):
        self.desk = desk
        self.notes: dict[str, Note] = {}  # the desktop's id for it → the note
        self.on_action: Callable[[Note, str], None] | None = None
        desk.listen("note-pressed", self._pressed)
        desk.listen("note-closed", self._closed)

    @staticmethod
    def _id(phone_id: str, key: str) -> str:
        return "phone-" + hashlib.sha1(f"{phone_id}\n{key}".encode()).hexdigest()[:20]

    def show(self, note: Note, phone_name: str, app_name: str | None = None):
        ident = self._id(note.phone_id, note.key)
        earlier = self.notes.get(ident)
        if earlier and earlier.app != note.app:
            self.close(note.phone_id, note.key)  # an iPhone's number come back for another app (as on Linux)
        app = apps.find(note.phone_id, note.app)
        name = app.name if app else (app_name or note.app)
        self.notes[ident] = note
        self.desk.do("note", id=ident, app=f"{name} ({phone_name})", title=note.title or name,
                     text=note.text if note.title else "", icon=apps.named_icon(note.phone_id, note.app) or "",
                     buttons=[list(action) for action in note.actions], urgent=note.urgent)

    def close(self, phone_id: str, key: str):
        ident = self._id(phone_id, key)
        if self.notes.pop(ident, None):
            self.desk.do("note-gone", id=ident)

    def stop(self):
        """All of them taken away: the person has switched them off."""
        for heard in (self._pressed, self._closed):
            self.desk.unlisten(heard)
        for ident in self.notes:
            self.desk.do("note-gone", id=ident)
        self.notes = {}

    def _pressed(self, event: dict):
        note = self.notes.get(event.get("id"))
        if note and self.on_action:
            self.on_action(note, event.get("button", "default"))

    def _closed(self, event: dict):
        self.notes.pop(event.get("id"), None)


class Asker:
    """Handset's own questions and news, each with its buttons, and a callback for the one pressed
    (or "closed", when it went without one)."""

    numbers = itertools.count(1)

    def __init__(self, desk: Desk):
        self.desk = desk
        self.waiting: dict[str, Callable[[str], None]] = {}
        desk.listen("note-pressed", lambda event: self._answered(event, event.get("button", "default")))
        desk.listen("note-closed", lambda event: self._answered(event, "closed"))

    def show(self, summary: str, body: str, buttons: list[tuple[str, str]], on_answer: Callable[[str], None] | None,
             replaces: int = 0, urgent: bool = False, icon: str = "") -> int:
        number = replaces or next(self.numbers)
        ident = f"handset-{number}"
        if on_answer:
            self.waiting[ident] = on_answer
        self.desk.do("note", id=ident, app="Handset", title=summary, text=body, icon="",
                     buttons=[list(button) for button in buttons], urgent=urgent)
        return number

    def close(self, number: int):
        ident = f"handset-{number}"
        self.waiting.pop(ident, None)
        if number:
            self.desk.do("note-gone", id=ident)

    def _answered(self, event: dict, button: str):
        answer = self.waiting.pop(event.get("id"), None)
        if answer:
            answer(button)


class Player:
    """One phone's now playing among the system's media controls, while it has one."""

    def __init__(self, phone_id: str, phone_name: str, control: Callable[[str, float], None], desk: Desk):
        self.phone_id = phone_id
        self.phone_name = phone_name
        self.control = control
        self.desk = desk
        self.now: NowPlaying | None = None
        desk.listen("media", self._asked)

    def show(self, now: NowPlaying | None):
        if now is not None and not now.title:
            now = None  # nothing to show without a title
        before, self.now = self.now, now
        if now is None:
            if before is not None:
                self.desk.do("playing-gone", id=self.phone_id)
            return
        still = before is not None and dataclasses.replace(before, position=0.0, at=0.0) == \
            dataclasses.replace(now, position=0.0, at=0.0)
        if still and abs(before.now() - now.now()) < JUMP_S:
            return  # as it was, further on: the desktop counts by itself
        self.desk.do("playing", id=self.phone_id, name=self.phone_name, title=now.title, artist=now.artist,
                     album=now.album, art=now.art, playing=now.playing, duration=now.duration, position=now.now(),
                     can_next=now.can_next, can_previous=now.can_previous, can_seek=now.can_seek and now.duration > 0)

    def stop(self):
        self.show(None)
        self.desk.unlisten(self._asked)

    def _asked(self, event: dict):
        now, command = self.now, event.get("command")
        if event.get("id") != self.phone_id or now is None:
            return
        if command in ("play", "pause", "toggle"):
            self.control(command, 0.0)
            playing = not now.playing if command == "toggle" else command == "play"
            # As the phone will have it in a moment: the desktop's button turns at once.
            self.show(dataclasses.replace(now, playing=playing, position=now.now(), at=time.monotonic()))
        elif command in ("next", "previous"):
            self.control(command, 0.0)
        elif command == "seek" and now.can_seek:
            place = max(0.0, min(float(event.get("place") or 0), now.duration or float("inf")))
            self.control("seek", place)
            self.show(dataclasses.replace(now, position=place, at=time.monotonic()))


class OnePlaying:
    """A phone starting to play pauses the other phones and this computer's players, and one of those
    starting pauses the phones; what paused plays again once it's over. The rules are autopause.py's
    (how long a sound is one, how long what paused waits), but for lowering the phones' sound for a
    moment's: only Linux's sound server is asked to."""

    def __init__(self, phones: Callable[[], dict], desk: Desk, android: Callable[[str], bool] = lambda _phone_id: False):
        self.phones = phones
        self.android = android
        self.desk = desk
        self.players: dict[str, dict] = {}  # this computer's, as last said
        self.waiting: dict[tuple[str, str], int] = {}  # what started → the timer that has the others give way
        self.resuming: dict[tuple[str, str], int] = {}  # what stopped → the timer that has them play again
        self.held: dict[tuple[str, str], tuple[set[tuple[str, str]], float]] = {}  # what paused for what, and when

    def start(self):
        self.desk.listen("players", self._players)
        self.desk.do("players", wanted=True)

    def stop(self):
        self.desk.unlisten(self._players)
        self.desk.do("players", wanted=False)
        for timer in [*self.waiting.values(), *self.resuming.values()]:
            GLib.source_remove(timer)
        self.waiting, self.resuming, self.held, self.players = {}, {}, {}, {}

    # -- what starts and stops

    def phone_started(self, phone_id: str):
        for paused, _when in self.held.values():
            paused.discard(("phone", phone_id))  # started: the person's again
        self._started(("phone", phone_id))

    def phone_stopped(self, phone_id: str):
        self._stopped(("phone", phone_id))

    def _players(self, event: dict):
        now = {player["id"]: player for player in event.get("players", [])}
        before, self.players = self.players, now
        for ident in now.keys() | before.keys():
            was, plays = before.get(ident, {}).get("playing", False), now.get(ident, {}).get("playing", False)
            if plays and not was:
                self._started(("desk", ident))
            elif was and not plays:
                self._stopped(("desk", ident))

    def _started(self, what: tuple[str, str]):
        timer = self.resuming.pop(what, None)
        if timer:  # the next song, a moment's buffering: the same thing going on
            GLib.source_remove(timer)
            return
        if what not in self.waiting:
            self.waiting[what] = GLib.timeout_add_seconds(autopause.SOUND_S, self._give_way, what)

    def _stopped(self, what: tuple[str, str]):
        timer = self.waiting.pop(what, None)
        if timer:  # a moment's sound: nothing gave way to it
            GLib.source_remove(timer)
        elif what in self.held and what not in self.resuming:
            self.resuming[what] = GLib.timeout_add(autopause.BETWEEN_MS, self._over, what)

    # -- giving way, and coming back

    def _listening(self, what: tuple[str, str]) -> bool:
        """Whether it plays something to listen to: playing, and not a sound (a short track)."""
        kind, ident = what
        if kind == "phone":
            player = self.phones().get(ident)
            now = player.now if player else None
            return bool(now and now.playing and not 0 < now.duration < autopause.SHORT_S)
        player = self.players.get(ident, {})
        return bool(player.get("playing")) and not 0 < (player.get("duration") or 0) < autopause.SHORT_S

    def _give_way(self, what: tuple[str, str]):
        self.waiting.pop(what, None)
        if not self._listening(what):
            return GLib.SOURCE_REMOVE
        others = [("phone", phone_id) for phone_id in self.phones()]
        if what[0] == "phone":  # two players of the computer's own are its own business
            others += [("desk", ident) for ident in self.players]
        paused = {other for other in others if other != what and self._listening(other)}
        for other in paused:
            debug("auto pause:", *other)
            self._tell(other, "pause")
        if paused:
            held, when = self.held.get(what, (set(), 0.0))
            fresh = time.monotonic() - when < autopause.HELD_FOR_S
            self.held[what] = ((held if fresh else set()) | paused, time.monotonic())
        return GLib.SOURCE_REMOVE

    def _over(self, what: tuple[str, str]):
        self.resuming.pop(what, None)
        paused, when = self.held.pop(what, (set(), 0.0))
        everything = [("phone", p) for p in self.phones()] + [("desk", i) for i in self.players]
        if time.monotonic() - when < autopause.HELD_FOR_S and not any(self._listening(w) for w in everything):
            for kind, ident in paused:
                if kind == "phone":
                    player = self.phones().get(ident)
                    if not player or not (player.now or self.android(ident)) or (player.now and player.now.playing):
                        continue
                elif ident not in self.players or self.players[ident].get("playing"):
                    continue
                debug("auto pause:", kind, ident, "plays again")
                self._tell((kind, ident), "play")
        return GLib.SOURCE_REMOVE

    def _tell(self, what: tuple[str, str], command: str):
        kind, ident = what
        if kind == "phone":
            self.phones()[ident].control(command, 0.0)
        else:
            self.desk.do("player", id=ident, command=command)
            if ident in self.players:  # as it will be in a moment: not taken for one still playing
                self.players[ident] = {**self.players[ident], "playing": command == "play"}


class SoundIn:
    """A phone's sound over Windows' own Bluetooth, as bluetooth.BluetoothSound: asked for until it's
    stopped, and `ended(why)` when it isn't coming for now."""

    keeps_trying = True

    def __init__(self, desk: Desk, name: str, ended: Callable[[str], None]):
        self.desk, self.name, self.ended = desk, name, ended

    def start(self):
        self.desk.listen("sound-in", self._said)
        self.desk.do("sound-in", wanted=True, name=self.name)

    def stop(self):
        self.desk.unlisten(self._said)
        self.desk.do("sound-in", wanted=False, name=self.name)

    def _said(self, event: dict):
        if not event.get("there") and event.get("why"):
            self.ended(event["why"])
