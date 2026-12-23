"""One Handset at a time on macOS, which has no session bus for GTK's own way of it: the first listens on
a socket in its runtime folder, and another one started (a phone app's launcher, a terminal) hands it
what it was asked and goes."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Callable

from gi.repository import GLib

from . import APP_ID, system
from .log import debug

STARTING_S = 5  # the first one may still be starting: it's asked again this long


def _path(kind: str) -> str:
    return os.path.join(system.runtime_dir(), f"{APP_ID.rpartition('.')[2].lower()}.{kind}")


class One:
    """hand_over(args): whether another Handset took them. If none did, this is the one, until
    stop(): listen(heard) then has `heard(args)` on the main loop."""

    def __init__(self):
        self.held = None
        self.listener: socket.socket | None = None

    def hand_over(self, args: list[str]) -> bool:
        end = time.monotonic() + STARTING_S
        while True:
            file = open(_path("one"), "w")
            if system.lock(file):
                self.held = file
                return False
            file.close()
            try:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(STARTING_S)
                    sock.connect(_path("sock"))
                    sock.sendall(json.dumps(args).encode() + b"\n")
                    if sock.recv(2) == b"ok":
                        return True
            except OSError as error:
                debug("the other Handset:", error)
            if time.monotonic() > end:
                return False  # it's there but doesn't answer: better two than none
            time.sleep(0.1)

    def listen(self, heard: Callable[[list[str]], object]):
        path = _path("sock")
        try:
            os.unlink(path)  # one that ended without taking it away
        except OSError:
            pass
        self.listener = socket.socket(socket.AF_UNIX)
        try:
            self.listener.bind(path)
            self.listener.listen()
        except OSError as error:
            debug("another Handset couldn't reach this one:", error)
            return
        threading.Thread(target=self._take, args=(self.listener, heard), daemon=True, name="one").start()

    @staticmethod
    def _take(listener: socket.socket, heard: Callable[[list[str]], object]):
        def tell(args: list[str]):
            heard(args)
            return GLib.SOURCE_REMOVE

        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return  # stopped
            with sock:
                try:
                    sock.settimeout(STARTING_S)
                    args = json.loads(sock.makefile("rb").readline(1 << 20))
                    sock.sendall(b"ok")
                except (OSError, ValueError):
                    continue
            if isinstance(args, list) and all(isinstance(arg, str) for arg in args):
                GLib.idle_add(tell, args)

    def stop(self):
        if self.listener:
            try:
                self.listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.listener.close()
            try:
                os.unlink(_path("sock"))
            except OSError:
                pass
        if self.held:
            self.held.close()
        self.listener = self.held = None
