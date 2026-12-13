"""This computer in an iPhone's AirDrop, through Owly (github.com/t4t5/owly), which does what Linux
lacks: AirDrop runs over AWDL, Apple's own Wi-Fi link between devices, and Owly's radio service
(owlyd) lends the Wi-Fi card for it, beside the normal connection on cards that can (shared mode).

Handset runs Owly's two commands and reads what they say: `owly radio up --for N` holds the radio
(and gives it back by itself after N seconds), and `owly receive` answers iPhones, saying who
wants to send what and asking whether to take it. Handset answers that question from its own
notification (nearby.py); the receiver declines by itself after 15 s, as AirDrop expects (Owly's
spec, ASK-2), so an answer later than ANSWER_S is never sent: a late "y" would be read as the
answer to the next request. Both commands end with Handset (setpriv --pdeathsig), so the radio is
always given back.

Tested with Owly 0.5.0 and an iPhone 12 on a Realtek RTL8852BE-VT in shared mode (13 Dec 2026): a
2.1 MB photo came in a few seconds. An iPhone lists this computer only with its AirDrop set to
Everyone for 10 Minutes.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .log import debug

ANSWER_S = 13  # the receiver's own limit is 15 s
RADIO_UP_S = 25  # how long the radio may take to come up
PROMPT = "accept? [y/N] "


def available() -> bool:
    """Whether Owly is here."""
    return shutil.which("owly") is not None


def rust_string(text: str) -> tuple[str, str] | None:
    """A string as Owly prints it (Rust's {:?}: in quotes, with \\" \\\\ \\n \\t \\r \\0 \\' and \\u{…}
    escapes) at the start of `text`: it and the rest of the line, or None if it isn't one."""
    if not text.startswith('"'):
        return None
    out, i = [], 1
    while i < len(text):
        c = text[i]
        if c == '"':
            return "".join(out), text[i + 1:]
        if c == "\\" and i + 1 < len(text):
            n = text[i + 1]
            if n == "u" and text[i + 2:i + 3] == "{":
                end = text.find("}", i + 3)
                if end < 0:
                    return None
                try:
                    out.append(chr(int(text[i + 3:end], 16)))
                except ValueError:
                    return None
                i = end + 1
                continue
            out.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0"}.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    return None


@dataclass
class Offer:
    """An iPhone asking to send: who, and what (files as (name, size, type), or links as text)."""

    sender: str
    files: list[tuple[str, int, str]] = field(default_factory=list)
    text: str | None = None
    pin: str | None = None  # Quick Share's; AirDrop has none
    asked: float = field(default_factory=time.monotonic)
    _answer: Callable[[bool], None] | None = field(default=None, repr=False)
    _answered: bool = field(default=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def accept(self):
        self._give(True)

    def decline(self):
        self._give(False)

    def _give(self, yes: bool):
        with self._lock:
            if self._answered:
                return
            self._answered = True
        if time.monotonic() - self.asked > ANSWER_S:
            debug("AirDrop: an answer too late for the iPhone's request, not sent")
            return
        if self._answer:
            self._answer(yes)


class AirDrop:
    """Owly's radio and receiver, for a while. Its callbacks come from its own threads:
    on_offer(offer) when an iPhone asks (answered by offer.accept()/decline()), on_done(offer,
    paths or None, why not) when it's over, on_down(why or None) when the radio is gone (None:
    its time was up, or it was stopped)."""

    def __init__(self, name: str, folder: str, on_offer: Callable[[Offer], None],
                 on_done: Callable[[Offer, list[str] | None, str | None], None],
                 on_down: Callable[[str | None], None]):
        self.name, self.folder = name, folder
        self.on_offer, self.on_done, self.on_down = on_offer, on_done, on_down
        self.radio: subprocess.Popen | None = None
        self.receiver: subprocess.Popen | None = None
        self.offer: Offer | None = None  # the one asked or coming in
        self.paths: list[str] = []
        self.finish: threading.Timer | None = None
        self.stopping = False
        self.lock = threading.Lock()

    def start(self, seconds: int) -> str | None:
        """The radio asked for, for `seconds`; None if it's on its way (on_down says if it doesn't
        come), else why not."""
        if not available():
            return "Owly isn't installed (github.com/t4t5/owly)"
        try:
            self.radio = self._run(["owly", "radio", "up", "--for", str(int(seconds))], stdin=False)
        except OSError as error:
            return str(error)
        threading.Thread(target=self._radio_said, name="handset-airdrop-radio", daemon=True).start()
        return None

    def stop(self):
        """Both commands asked to end (as Ctrl-C would): the radio is given back."""
        self.stopping = True
        for process in (self.receiver, self.radio):
            if process and process.poll() is None:
                try:
                    process.send_signal(signal.SIGINT)
                except OSError:
                    pass
        threading.Thread(target=self._reap, name="handset-airdrop-stop", daemon=True).start()

    def _reap(self):
        for process in (self.receiver, self.radio):
            if not process:
                continue
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    @staticmethod
    def _run(command: list[str], stdin: bool) -> subprocess.Popen:
        """One of Owly's commands, what it prints and what it tells its person in one stream, in
        the order it said them: the files saved (printed) come before the next request (told)."""
        # Ended with Handset: SIGINT, which has Owly give the radio back.
        if shutil.which("setpriv"):
            command = ["setpriv", "--pdeathsig", "INT", "--"] + command
        return subprocess.Popen(command, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    # ---- The radio ---------------------------------------------------------------------------

    def _radio_said(self):
        radio, said, up = self.radio, None, False
        for raw in radio.stdout:
            line = raw.decode(errors="replace").rstrip("\n")
            if " is up: " in line and not up:
                up = True
                debug("AirDrop: the radio is up:", line)
                problem = self._start_receiver()
                if problem:
                    said = problem
                    self.stop()
            elif line.startswith("owly: "):
                said = line.removeprefix("owly: ")
                debug("AirDrop:", said)
        radio.wait()
        if self.receiver and self.receiver.poll() is None:
            self.receiver.send_signal(signal.SIGINT)
        if not up and not said:
            said = "the radio didn't come up"
        self.on_down(None if self.stopping or (up and said is None) else said)

    # ---- The receiver ------------------------------------------------------------------------

    def _start_receiver(self) -> str | None:
        if self.stopping:
            return None
        os.makedirs(self.folder, exist_ok=True)
        try:
            self.receiver = self._run(["owly", "receive", "--dir", self.folder, "--name", self.name], stdin=True)
        except OSError as error:
            return str(error)
        threading.Thread(target=self._receiver_said, name="handset-airdrop-receiver", daemon=True).start()
        return None

    def _receiver_said(self):
        """What the receiver says: who wants to send what, then its question (with no line end after
        it), how a request ended, and each file it saved, its path on a line of its own."""
        # The question ends no line: what comes after it (once answered) goes on from there, so
        # it's a separator of its own, wherever it falls.
        stream, pending, asking = self.receiver.stdout, "", None
        while chunk := os.read(stream.fileno(), 4096):
            pending += chunk.decode(errors="replace")
            while True:
                question, end = pending.find(PROMPT), pending.find("\n")
                if question >= 0 and (end < 0 or question < end):
                    before, pending = pending[:question], pending[question + len(PROMPT):]
                    if before.strip():
                        asking = self._read_line(before, asking)
                    if asking:
                        self._ask(asking)
                        asking = None
                elif end >= 0:
                    line, pending = pending[:end], pending[end + 1:]
                    asking = self._read_line(line, asking)
                else:
                    break  # a line, or the question, still coming

    def _read_line(self, line: str, asking: Offer | None) -> Offer | None:
        if line.startswith("/"):
            self._saved(line)
            return asking
        if self.paths:  # what follows the files saved: that request is over
            self._ended(None)
        if line.endswith(" wants to send:"):
            self._ended("nothing came")  # one before it, if it was left open
            parsed = rust_string(line)
            return Offer(parsed[0] if parsed else "An iPhone")
        if asking and line.startswith("  "):
            item = rust_string(line[2:])
            if item:
                value, rest = item
                parts = rest.split()
                if parts:  # a file: its type, then its size if given
                    size = int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else 0
                    asking.files.append((os.path.basename(value) or value, size, parts[0]))
                else:  # a link
                    asking.text = value if asking.text is None else asking.text + "\n" + value
            return asking
        if line.strip() == "timed out":
            self._ended("not answered in time")
        elif line == "the request was withdrawn":
            self._ended("the iPhone stopped sending")
        elif line.startswith("transfer failed: "):
            self._ended(line.removeprefix("transfer failed: "))
        elif line.startswith("receiving as "):
            debug("AirDrop:", line)
        return asking

    def _ask(self, offer: Offer):
        with self.lock:
            self.offer, self.paths = offer, []
        offer._answer = lambda yes, receiver=self.receiver: self._answer(receiver, yes)
        self.on_offer(offer)

    def _answer(self, receiver: subprocess.Popen | None, yes: bool):
        if not receiver or receiver.poll() is not None or receiver is not self.receiver:
            return
        try:
            receiver.stdin.write(b"y\n" if yes else b"n\n")
            receiver.stdin.flush()
        except OSError:
            return
        if not yes:
            self._ended("declined")
        elif self.offer and self.offer.text is not None and not self.offer.files:
            self._ended(None)  # a link: nothing to upload

    def _saved(self, path: str):
        """A file saved; the request is over once all it offered are, or (if the receiver kept
        them as fewer) once it says nothing more for a moment."""
        with self.lock:
            if self.offer is None:
                return
            self.paths.append(path)
            if self.finish:
                self.finish.cancel()
                self.finish = None
            if len(self.paths) < len(self.offer.files):
                self.finish = threading.Timer(2.0, self._ended, (None,))
                self.finish.daemon = True
                self.finish.start()
                return
        self._ended(None)

    def _ended(self, why: str | None):
        with self.lock:
            offer, paths = self.offer, self.paths
            self.offer, self.paths = None, []
            if self.finish:
                self.finish.cancel()
                self.finish = None
        if offer is None:
            return
        if why is None and paths:
            self.on_done(offer, paths, None)
        elif why is None and offer.text is not None:
            self.on_done(offer, [], None)
        else:
            self.on_done(offer, None, why or "nothing came")
