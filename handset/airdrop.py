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

Tested with Owly 0.5.0 and an iPhone in shared mode (13 Dec 2026): a
2.1 MB photo came in a few seconds, and a 51 MB video went at 2.3 MB/s with extras/airdrop-faster
(0.5 MB/s at Owly's own rate, with stalls whenever the router moved Wi-Fi to its other band). An iPhone lists this computer only with its AirDrop set to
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


def run(command: list[str], stdin: bool = False) -> subprocess.Popen:
    """One of Owly's commands, what it prints and what it tells its person in one stream, in the
    order it said them: the files saved (printed) come before the next request (told)."""
    # Ended with Handset: SIGINT, which has Owly give the radio back.
    if shutil.which("setpriv"):
        command = ["setpriv", "--pdeathsig", "INT", "--"] + command
    return subprocess.Popen(command, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def end(process: subprocess.Popen | None):
    """A command asked to end, as Ctrl-C would (the radio given back), and waited for, off the
    caller's thread; killed if it hasn't ended in 10 s."""
    if not process or process.poll() is not None:
        return
    try:
        process.send_signal(signal.SIGINT)
    except OSError:
        return

    def reap():
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    threading.Thread(target=reap, name="handset-owly-end", daemon=True).start()


def awdl_up() -> bool:
    """Whether Owly's link (awdl0) is up now: the radio held by someone."""
    try:
        with open("/sys/class/net/awdl0/flags") as file:
            return bool(int(file.read().strip(), 16) & 1)
    except (OSError, ValueError):
        return False


class Radio:
    """Owly's radio, for a while. Its service lends it to one holder at a time, so when another
    part of Handset holds it already (receiving, while a send window is open, or the other way
    round), it's borrowed: used while it lasts. on_up() once it can be used, on_down(why or None)
    once it's gone (None: its time was up, or stopped); both from its own thread."""

    def __init__(self, on_up: Callable[[], None], on_down: Callable[[str | None], None]):
        self.on_up, self.on_down = on_up, on_down
        self.process: subprocess.Popen | None = None
        self.stopping = False
        self.borrowed = False

    def start(self, seconds: int) -> str | None:
        if not available():
            return "Owly isn't installed (github.com/t4t5/owly)"
        try:
            self.process = run(["owly", "radio", "up", "--for", str(int(seconds))])
        except OSError as error:
            return str(error)
        threading.Thread(target=self._said, name="handset-airdrop-radio", daemon=True).start()
        return None

    def stop(self):
        self.stopping = True
        end(self.process)

    def _said(self):
        process, said, up = self.process, None, False
        for raw in process.stdout:
            line = raw.decode(errors="replace").rstrip("\n")
            if " is up: " in line and not up:
                up = True
                debug("AirDrop: the radio is up:", line)
                self.on_up()
            elif line.startswith("owly: "):
                said = line.removeprefix("owly: ")
                debug("AirDrop:", said)
        process.wait()
        if not up and process.returncode == 3 and awdl_up() and not self.stopping:
            # Held by another: used while it lasts.
            debug("AirDrop: the radio is someone else's; borrowing it")
            self.borrowed = True
            self.on_up()
            while awdl_up() and not self.stopping:
                time.sleep(1)
            self.on_down(None if self.stopping else "the radio went down")
            return
        if not up and not said:
            said = "the radio didn't come up"
        self.on_down(None if self.stopping or (up and said is None) else said)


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
        self.radio = Radio(self._radio_up, self._radio_down)
        self.receiver: subprocess.Popen | None = None
        self.offer: Offer | None = None  # the one asked or coming in
        self.paths: list[str] = []
        self.finish: threading.Timer | None = None
        self.stopping = False
        self.lock = threading.Lock()

    def start(self, seconds: int) -> str | None:
        """The radio asked for, for `seconds`; None if it's on its way (on_down says if it doesn't
        come), else why not."""
        return self.radio.start(seconds)

    def stop(self):
        """The receiver and the radio asked to end (as Ctrl-C would): the radio is given back."""
        self.stopping = True
        end(self.receiver)
        self.radio.stop()

    def _radio_up(self):
        problem = self._start_receiver()
        if problem:
            debug("AirDrop: no receiver:", problem)
            self.radio.stop()

    def _radio_down(self, why: str | None):
        end(self.receiver)
        self.on_down(why)

    # ---- The receiver ------------------------------------------------------------------------

    def _start_receiver(self) -> str | None:
        if self.stopping:
            return None
        os.makedirs(self.folder, exist_ok=True)
        try:
            self.receiver = run(["owly", "receive", "--dir", self.folder, "--name", self.name], stdin=True)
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


# ---- Sending ----------------------------------------------------------------------------------

BROWSE_S = 15  # one round of looking: a receiver not seen for two rounds has gone
SEND_LOOK_S = 30  # how long a send looks for its receiver again


@dataclass
class Found:
    """An AirDrop receiver that answered: an iPhone, iPad or Mac set to receive from everyone."""

    id: str  # Owly's name for it: its service id, or its AWDL address
    name: str  # as it calls itself ("Jane’s iPhone")
    address: str = ""


def found_line(line: str) -> Found | None:
    """A receiver as `owly browse` lists it: its id, its name (quoted) and its address."""
    instance, _, rest = line.strip().partition(" ")
    parsed = rust_string(rest.lstrip())
    if not instance or not parsed:
        return None
    name, after = parsed
    address = after.strip().removeprefix("(").removesuffix(")")
    return Found(instance, name, address)


class Finder:
    """The AirDrop receivers nearby, while a send window is open: Owly's radio, and `owly browse`
    round after round. on_found(found) for each new one, on_lost(id) once it hasn't answered for
    two rounds, on_down(why or None) if the radio goes; all from its own threads."""

    def __init__(self, name: str, on_found: Callable[[Found], None], on_lost: Callable[[str], None],
                 on_down: Callable[[str | None], None] = lambda why: None):
        self.name = name
        self.on_found, self.on_lost, self.on_down = on_found, on_lost, on_down
        self.radio = Radio(self._radio_up, self._radio_down)
        self.browser: subprocess.Popen | None = None
        self.seen: dict[str, int] = {}  # a receiver's id → the round it last answered in
        self.round = 0
        self.paused = threading.Event()
        self.stopping = False
        self.up = False

    def start(self, seconds: int = 1800) -> str | None:
        return self.radio.start(seconds)

    def stop(self):
        self.stopping = True
        self.paused.set()
        end(self.browser)
        self.radio.stop()

    def pause(self):
        """No looking while a send goes: the radio's air is the send's."""
        self.paused.set()
        end(self.browser)

    def resume(self):
        self.paused.clear()

    def _radio_up(self):
        self.up = True
        threading.Thread(target=self._rounds, name="handset-airdrop-browse", daemon=True).start()

    def _radio_down(self, why: str | None):
        self.up = False
        end(self.browser)
        for found_id in list(self.seen):
            self.seen.pop(found_id)
            self.on_lost(found_id)
        self.on_down(why)

    def _rounds(self):
        while not self.stopping and self.up:
            if self.paused.is_set():
                time.sleep(0.5)
                continue
            self.round += 1
            try:
                self.browser = run(["owly", "browse", "--name", self.name, "--seconds", str(BROWSE_S)])
            except OSError as error:
                debug("AirDrop: can't browse:", error)
                return
            for raw in self.browser.stdout:
                line = raw.decode(errors="replace").rstrip("\n")
                found = found_line(line) if not line.startswith(("owly: ", "not ")) else None
                if found is None:
                    if line:
                        debug("AirDrop: browse:", line)
                    continue
                new = found.id not in self.seen
                self.seen[found.id] = self.round
                if new:
                    self.on_found(found)
            self.browser.wait()
            if self.paused.is_set():
                continue  # cut short: nothing learned about who's gone
            for found_id, last in list(self.seen.items()):
                if last < self.round - 1:
                    self.seen.pop(found_id)
                    self.on_lost(found_id)


class Send:
    """Files to an AirDrop receiver, by `owly send`, in its own thread. on_event(kind, value):
    ("connecting", None), ("asking", None) while the receiver's person is asked, ("progress",
    (sent, total)), then ("done", None), ("declined", None) or ("failed", why)."""

    def __init__(self, found: Found, paths: list[str], name: str, on_event: Callable[[str, object], None]):
        self.found, self.paths, self.name, self.on_event = found, paths, name, on_event
        self.process: subprocess.Popen | None = None
        self.cancelled = False
        self.ended = False

    def start(self):
        threading.Thread(target=self._send, name="handset-airdrop-send", daemon=True).start()

    def cancel(self):
        self.cancelled = True
        end(self.process)

    def _event(self, kind: str, value=None):
        if kind in ("done", "declined", "failed"):
            if self.ended:
                return
            self.ended = True
        self.on_event(kind, value)

    def _send(self):
        for path in self.paths:
            if not os.path.isfile(path):
                self._event("failed", f"{os.path.basename(path) or path} isn't a file")
                return
        total = sum(os.path.getsize(path) for path in self.paths)
        self._event("connecting")
        command = ["owly", "send", "--to", self.found.id, "--name", self.name, "--seconds", str(SEND_LOOK_S),
                   "--", *self.paths]
        try:
            self.process = run(command)
        except OSError as error:
            self._event("failed", str(error))
            return
        said, last_progress, pending = None, 0.0, ""
        while chunk := os.read(self.process.stdout.fileno(), 4096):
            pending += chunk.decode(errors="replace")
            *lines, pending = pending.replace("\r", "\n").split("\n")
            for line in lines:
                line = line.strip()
                if line.startswith("sending to "):
                    self._event("asking")
                elif line == "accepted":
                    self._event("progress", (0, total))
                elif line.endswith(" bytes") and " / " in line:
                    sent, _, of = line.removesuffix(" bytes").partition(" / ")
                    now = time.monotonic()
                    if sent.isdigit() and of.isdigit() and (now - last_progress > 0.1 or sent == of):
                        last_progress = now
                        self._event("progress", (int(sent), int(of)))
                elif line == "delivered":
                    self._event("done")
                elif line == "declined":
                    self._event("declined")
                elif line.startswith("failed: "):
                    self._event("failed", line.removeprefix("failed: "))
                elif line.startswith("owly: "):
                    said = line.removeprefix("owly: ")
                    debug("AirDrop: send:", said)
        self.process.wait()
        if self.cancelled:
            self._event("failed", "cancelled")
        self._event("failed", said or f"owly stopped ({self.process.returncode})")
