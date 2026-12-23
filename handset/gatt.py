"""An iPhone's notifications and what it plays over Windows' own Bluetooth: the same services and the
same protocol as on Linux (ancs.py, ams.py), carried by the desktop's half (desk.py's "gatt" words)
instead of BlueZ. The iPhone is paired with the computer in Windows' Bluetooth settings; the desktop's
half finds it, subscribes, and passes each value on. A characteristic is its UUID here, its path there.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable

from .ams import AMS_CHARS, ENTITY_UPDATE, REMOTE_COMMAND, Ams, Writes
from .ancs import CONTROL_POINT, DATA_SOURCE, NOTIFICATION_SOURCE, Ancs
from .desk import Desk
from .log import debug


class DeskWrites(Writes):
    """Writes and reads, each answered by its token ("gatt-done")."""

    tokens = itertools.count(1)

    def __init__(self, desk: Desk):
        super().__init__(None)
        self.desk = desk
        self.going: dict[str, Callable[[bool, bytes], None]] = {}  # a token → what its answer does
        desk.listen("gatt-done", self._answered)

    def clear(self):
        super().clear()
        self.going = {}

    def _send(self, path: str):
        value, _then = self.pending[path][0]
        self.desk.do("gatt-write", char=path, data=value.hex(), token=self._token(lambda ok, _data: self._over(path, ok)))

    def read(self, path: str, then: Callable[[bytes], None]):
        self.desk.do("gatt-read", char=path, token=self._token(lambda ok, data: ok and then(data)))

    def _token(self, answer: Callable[[bool, bytes], None]) -> str:
        token = f"g{next(self.tokens)}"
        self.going[token] = answer
        return token

    def _answered(self, event: dict):
        answer = self.going.pop(event.get("token"), None)
        if answer:
            answer(bool(event.get("ok")), bytes.fromhex(event.get("data") or ""))


class DeskAms(Ams):
    def _follow(self):
        self._ask_updates()  # subscribed to already

    def _read_from(self, path: str, key: tuple[int, int]):
        self.writes.read(path, lambda value: self._whole(key, value))


class DeskAncs(Ancs):
    def __init__(self, desk: Desk, *args):
        self.desk = desk
        super().__init__(*args)

    def _reach(self, on_media, app_of):
        self.bus = None
        self.writes = DeskWrites(self.desk)
        self.media = DeskAms(None, self.writes, on_media, app_of) if on_media else None

    def start(self):
        for kind, heard in (("gatt-here", self._here), ("gatt-gone", self._gone), ("gatt-value", self._value)):
            self.desk.listen(kind, heard)

    def stop(self):
        self.allow(False)
        for heard in (self._here, self._gone, self._value, self.writes._answered):
            self.desk.unlisten(heard)

    def pair(self):
        """Paired in Windows' own settings, which Handset opens (phones.py): nothing to do here."""

    def allow(self, on: bool):
        if on == self.allowed:
            return
        self.allowed = on
        debug("iPhone notifications", "on: it's connected" if on else "off: it isn't connected")
        self.desk.do("gatt", wanted=on)
        if not on:
            self._drop()

    def _here(self, event: dict):
        """An iPhone's services, all it has now (again when it offers its media service or stops)."""
        chars = {uuid: uuid for uuid in event.get("chars", [])}
        if not self.allowed or not {NOTIFICATION_SOURCE, CONTROL_POINT, DATA_SOURCE} <= set(chars):
            return
        if self.device != event.get("address"):
            self._drop()
            debug("iPhone notifications from", event.get("name") or event.get("address"))
        self.device = self.address = event.get("address") or "iphone"
        self.chars = {uuid: uuid for uuid in chars if uuid not in AMS_CHARS}
        self.remember(self.address)
        if self.media:
            media = {uuid: uuid for uuid in chars if uuid in AMS_CHARS}
            if {REMOTE_COMMAND, ENTITY_UPDATE} <= set(media):
                self.media.attach(media)
            else:
                self.media.detach()

    def _gone(self, event: dict):
        if self.device:
            debug("the iPhone went:", event.get("why") or "")
            self._drop()

    def _value(self, event: dict):
        char, value = event.get("char"), bytes.fromhex(event.get("data") or "")
        if not self.device:
            return
        if char == NOTIFICATION_SOURCE:
            self._source(value)
        elif char == DATA_SOURCE:
            self._data(value)
        elif self.media and self.media.owns(char):
            self.media.changed(char, value)
