"""Quick Share (quickshare.py): its protobuf, its names on the network, whole transfers from a
stand-in Android phone over loopback (Phone below: the sending side of the protocol, as NearDrop
and rquickshare describe it, written apart from the module's own sender), this computer's sender
to its own receiver, and the finder on a stand-in Avahi. Nothing is announced on the real network
or over Bluetooth: the receivers here have no announcers, or a recording one, and the finders a
stand-in bus and no Bluetooth."""

import base64
import hashlib
import math
import os
import queue
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric import ec
from gi.repository import GLib

from handset import quickshare as qs
from handset.quickshare import EMPTY, Fields, message

WAIT_S = 10


class Phone:
    """A stand-in Android phone sending to the receiver on `port`, the client's side of Quick Share."""

    def __init__(self, port: int, name: str = "Pixel 9"):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=WAIT_S)
        self.name = name
        self.channel: qs.Channel | None = None
        self.pin = ""
        self.keep_alive_acks = 0
        self.messages: dict[int, bytearray] = {}

    # -- frames

    def send_raw(self, data: bytes):
        self.sock.sendall(len(data).to_bytes(4, "big") + data)

    def read_exact(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            more = self.sock.recv(size - len(data))
            if not more:
                raise EOFError("the receiver closed the connection")
            data += more
        return data

    def read_raw(self) -> bytes:
        return self.read_exact(int.from_bytes(self.read_exact(4), "big"))

    def send(self, frame: bytes):
        self.send_raw(self.channel.seal(frame))

    def read(self) -> Fields:
        """The next OfflineFrame's V1Frame."""
        return Fields(self.channel.open(self.read_raw())).message(2) or EMPTY

    def closed(self) -> bool:
        """Whether the receiver closes the connection (after whatever it still sends)."""
        try:
            while self.sock.recv(65536):
                pass
            return True
        except OSError:
            return False

    # -- the handshake

    def handshake(self, commitment_ok: bool = True):
        info = bytes([1 << 1]) + os.urandom(16) + bytes([len(self.name.encode())]) + self.name.encode()
        request = message((1, "AB12"), (4, 7), (5, [5]), (6, info), (8, 5000), (9, 30000))
        self.send_raw(qs.offline(qs.CONNECTION_REQUEST, 2, request))
        private = ec.generate_private_key(ec.SECP256R1())
        point = private.public_key().public_numbers()
        finish = message((1, qs.CLIENT_FINISH), (2, message((1, qs.public_key_message(point.x, point.y)))))
        commitment = hashlib.sha512(finish if commitment_ok else finish + b"!").digest()
        init = message((1, qs.CLIENT_INIT), (2, message(
            (1, 1), (2, os.urandom(32)), (3, [message((1, qs.P256_SHA512), (2, commitment))]),
            (4, qs.NEXT_PROTOCOL))))
        self.send_raw(init)
        server_init = self.read_raw()
        wrapper = Fields(server_init)
        assert wrapper.number(1) == qs.SERVER_INIT, wrapper.number(1)
        x, y = qs.read_public_key(Fields(wrapper.data(2)).data(4))
        keys = qs.derive_keys(qs.shared_secret(private, x, y), init, server_init, server=False)
        self.send_raw(finish)
        if not commitment_ok:
            return
        self.send_raw(qs.offline(qs.CONNECTION_RESPONSE, 3, message((3, 1), (4, message((1, 1))))))
        answer = Fields(self.read_raw()).message(2)
        assert answer.number(1) == qs.CONNECTION_RESPONSE
        assert answer.message(3).number(3) == qs.CONNECTION_ACCEPTED
        self.channel = qs.Channel(keys)
        self.pin = qs.pin_code(keys.auth)

    def setup(self):
        """The paired-key frames, as a phone that knows nobody here."""
        self.expect_sharing(qs.PAIRED_KEY_ENCRYPTION)
        self.send_sharing(qs.sharing(qs.PAIRED_KEY_ENCRYPTION, 4, message((1, os.urandom(72)), (2, os.urandom(6)))))
        result = self.expect_sharing(qs.PAIRED_KEY_RESULT)
        assert result.message(5).number(1) == qs.UNABLE
        self.send_sharing(qs.sharing(qs.PAIRED_KEY_RESULT, 5, message((1, qs.UNABLE))))

    # -- Quick Share's frames

    def send_sharing(self, frame: bytes):
        for part in qs.bytes_payload(qs.payload_id(), frame):
            self.send(part)

    def read_sharing(self) -> Fields:
        """The next sharing frame's V1Frame (keep-alives on the way counted)."""
        while True:
            v1 = self.read()
            kind = v1.number(1)
            if kind == qs.KEEP_ALIVE:
                if (v1.message(6) or EMPTY).flag(1):
                    self.keep_alive_acks += 1
                continue
            if kind == qs.DISCONNECTION:
                raise EOFError("disconnected")
            assert kind == qs.PAYLOAD_TRANSFER, kind
            transfer = v1.message(4)
            header, chunk = transfer.message(2), transfer.message(3)
            buffer = self.messages.setdefault(header.number(1), bytearray())
            assert chunk.number(2) == len(buffer)
            buffer += chunk.data(3)
            if chunk.number(1) & qs.LAST_CHUNK:
                return Fields(bytes(self.messages.pop(header.number(1)))).message(2)

    def expect_sharing(self, kind: int) -> Fields:
        v1 = self.read_sharing()
        assert v1.number(1) == kind, (v1.number(1), kind)
        return v1

    def introduce(self, files: list[tuple[str, int, int]]):
        """(name, payload id, size) of each file."""
        metadata = [message((1, name), (2, 1), (3, number), (4, size), (5, "image/jpeg"), (6, number + 1))
                    for name, number, size in files]
        self.send_sharing(qs.sharing(qs.INTRODUCTION, 2, message((1, metadata))))

    def introduce_text(self, title: str, number: int, size: int):
        text = message((2, title), (3, 2), (4, number), (5, size), (6, 1))
        self.send_sharing(qs.sharing(qs.INTRODUCTION, 2, message((2, [text]))))

    def wait_for_ack(self):
        """Until the receiver has answered a keep-alive, before anything else of its."""
        ack = self.read()
        assert ack.number(1) == qs.KEEP_ALIVE and (ack.message(6) or EMPTY).flag(1)
        self.keep_alive_acks += 1

    def answer(self) -> int:
        return self.expect_sharing(qs.RESPONSE).message(3).number(1)

    def send_file(self, number: int, data: bytes, chunk: int = 4096, stop_after: int | None = None):
        header = message((1, number), (2, qs.FILE), (3, len(data)))
        for offset in range(0, len(data), chunk):
            if stop_after is not None and offset >= stop_after:
                return
            body = data[offset:offset + chunk]
            self.send(qs.offline(qs.PAYLOAD_TRANSFER, 4, message(
                (1, qs.DATA), (2, header), (3, message((1, 0), (2, offset), (3, body))))))
        self.send(qs.offline(qs.PAYLOAD_TRANSFER, 4, message(
            (1, qs.DATA), (2, header), (3, message((1, qs.LAST_CHUNK), (2, len(data)))))))

    def send_bytes(self, number: int, data: bytes):
        for part in qs.bytes_payload(number, data):
            self.send(part)

    def close(self):
        self.sock.close()


class Recorder:
    """An announcer that only remembers what it was told."""

    needed = True

    def __init__(self, problem: str | None = None):
        self.problem = problem
        self.announced: list[tuple[int, bytes, str]] = []
        self.withdrawn = 0

    def announce(self, port: int, endpoint_id: bytes, name: str) -> str | None:
        self.announced.append((port, endpoint_id, name))
        return self.problem

    def withdraw(self):
        self.withdrawn += 1


class Loopback(unittest.TestCase):
    """A receiver on loopback that announces nothing, answering as `answer` says."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = os.path.join(self.tmp.name, "Downloads")
        self.offers: queue.Queue = queue.Queue()
        self.done: queue.Queue = queue.Queue()
        self.answer: str | None = "accept"
        self.saved = {name: getattr(qs, name) for name in ("ANSWER_S", "SILENT_S", "LINGER_S", "ASKING_S",
                                                           "PROGRESS_S")}
        qs.LINGER_S = 0.2
        self.receiver = self.make()
        self.assertIsNone(self.receiver.start())
        self.phones: list[Phone] = []

    def tearDown(self):
        for phone in self.phones:
            phone.close()
        self.receiver.stop()
        for name, value in self.saved.items():
            setattr(qs, name, value)
        self.tmp.cleanup()

    def make(self, **kwargs) -> qs.Receiver:
        def offered(offer):
            self.offers.put(offer)
            if self.answer == "accept":
                offer.accept()
            elif self.answer == "decline":
                offer.decline()

        return qs.Receiver("Sam’s Laptop", self.folder, offered, lambda *done: self.done.put(done),
                           announcers=kwargs.pop("announcers", []), address="127.0.0.1", **kwargs)

    def finished(self):
        return self.done.get(timeout=WAIT_S)

    def listing(self) -> list[str]:
        return sorted(os.listdir(self.folder))

    def idle(self) -> bool:
        end = time.monotonic() + WAIT_S
        while self.receiver.transfer is not None and time.monotonic() < end:
            time.sleep(0.02)
        return self.receiver.transfer is None


class Transfers(Loopback):
    def phone(self, **kwargs) -> Phone:
        phone = Phone(self.receiver.port, **kwargs)
        self.phones.append(phone)
        return phone

    # -- whole transfers

    def test_files_arrive_whole_under_free_names(self):
        with open(os.path.join(self.folder, "photo.jpg"), "wb") as file:
            file.write(b"already here")
        photo, notes = os.urandom(150_000), b"plain words\n" * 100
        self.answer = None
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("photo.jpg", 11, len(photo)), ("../../notes.txt", -7, len(notes))])
        offer = self.offers.get(timeout=WAIT_S)
        self.assertEqual(offer.sender, "Pixel 9")
        self.assertEqual(offer.files, [("photo.jpg", len(photo), "image/jpeg"),
                                       (".._.._notes.txt", len(notes), "image/jpeg")])
        self.assertIsNone(offer.text)
        self.assertEqual(offer.pin, phone.pin)
        self.assertRegex(offer.pin, r"^\d{4}$")
        phone.send(qs.keep_alive(False))  # while the person thinks
        phone.wait_for_ack()
        offer.accept()
        offer.decline()  # the first answer wins
        self.assertEqual(phone.answer(), qs.ACCEPT)
        self.assertEqual(phone.keep_alive_acks, 1)
        phone.send_file(11, photo, chunk=50_000)
        phone.send_file(-7, notes)
        self.assertTrue(phone.closed())  # the receiver says goodbye and closes
        done_offer, paths, why = self.finished()
        self.assertIs(done_offer, offer)
        self.assertIsNone(why)
        self.assertEqual([os.path.basename(path) for path in paths], ["photo (2).jpg", ".._.._notes.txt"])
        for path, data in zip(paths, (photo, notes)):
            with open(path, "rb") as file:
                self.assertEqual(file.read(), data)
        self.assertEqual(self.listing(), [".._.._notes.txt", "photo (2).jpg", "photo.jpg"])

    def test_decline(self):
        self.answer = "decline"
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("photo.jpg", 1, 10)])
        self.assertEqual(phone.answer(), qs.REJECT)
        self.assertTrue(phone.closed())
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "declined"))
        self.assertEqual(self.listing(), [])

    def test_not_answered_in_time(self):
        qs.ANSWER_S = 0.5
        self.answer = None
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("photo.jpg", 1, 10)])
        offer = self.offers.get(timeout=WAIT_S)
        self.assertEqual(phone.answer(), qs.TIMED_OUT)
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "not answered in time"))
        offer.accept()  # too late: changes nothing

    def test_the_phone_cancelling_midway_leaves_nothing(self):
        data = os.urandom(100_000)
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("video.mp4", 5, len(data)), ("other.jpg", 6, 10)])
        self.assertEqual(phone.answer(), qs.ACCEPT)
        phone.send_file(5, data, chunk=10_000, stop_after=50_000)
        phone.send_sharing(qs.sharing(qs.CANCEL, 2, b""))
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "the phone cancelled"))
        self.assertEqual(self.listing(), [])

    def test_the_phone_going_away_midway_leaves_nothing(self):
        data = os.urandom(100_000)
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("a.jpg", 1, 10), ("video.mp4", 2, len(data))])
        self.assertEqual(phone.answer(), qs.ACCEPT)
        phone.send_file(1, b"0123456789")  # whole, but the share isn't
        phone.send_file(2, data, chunk=10_000, stop_after=30_000)
        time.sleep(0.2)
        phone.close()
        _offer, paths, why = self.finished()
        self.assertIsNone(paths)
        self.assertEqual(why, "the connection was lost")
        self.assertEqual(self.listing(), [])

    def test_a_file_longer_than_said_is_refused(self):
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("a.jpg", 1, 10)])
        self.assertEqual(phone.answer(), qs.ACCEPT)
        phone.send_file(1, b"x" * 20)
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "the phone sent something unexpected"))
        self.assertEqual(self.listing(), [])

    def test_text(self):
        url = "https://example.com/" + "a-long-path/" * 10
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce_text("example.com", 42, len(url))
        offer = self.offers.get(timeout=WAIT_S)
        self.assertEqual((offer.files, offer.text), ([], "example.com"))
        self.assertEqual(phone.answer(), qs.ACCEPT)
        phone.send_bytes(42, url.encode())
        done_offer, paths, why = self.finished()
        self.assertIs(done_offer, offer)
        self.assertEqual((paths, why, offer.text), ([], None, url))
        self.assertEqual(self.listing(), [])

    def test_stop_while_asking(self):
        self.answer = None
        phone = self.phone()
        phone.handshake()
        phone.setup()
        phone.introduce([("photo.jpg", 1, 10)])
        self.offers.get(timeout=WAIT_S)
        started = time.monotonic()
        self.receiver.stop()
        self.receiver.stop()
        self.assertLess(time.monotonic() - started, 0.5)
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "stopped"))
        with self.assertRaises(OSError):
            Phone(self.receiver.port)

    # -- refused before anything is asked

    def test_a_wrong_commitment_is_refused(self):
        phone = self.phone()
        phone.handshake(commitment_ok=False)
        self.assertTrue(phone.closed())
        self.assertTrue(self.idle())
        self.assertTrue(self.offers.empty())
        self.assertTrue(self.done.empty())
        # …and the next phone is served.
        good = self.phone()
        good.handshake()
        good.setup()

    def test_a_silent_phone_is_dropped(self):
        qs.SILENT_S = 0.5
        phone = self.phone()
        self.assertTrue(phone.closed())
        self.assertTrue(self.idle())

    def test_an_oversized_frame_is_refused(self):
        phone = self.phone()
        phone.sock.sendall((qs.MAX_FRAME + 1).to_bytes(4, "big") + b"\0" * 1000)
        self.assertTrue(phone.closed())
        self.assertTrue(self.idle())

    def test_one_phone_at_a_time(self):
        self.answer = None
        first = self.phone()
        first.handshake()
        second = self.phone()
        self.assertTrue(second.closed())
        first.setup()

    def test_announcing(self):
        recorder = Recorder()
        receiver = self.make(announcers=[recorder])
        self.assertIsNone(receiver.start())
        self.assertIsNone(receiver.start())  # started already
        ((port, endpoint_id, name),) = recorder.announced
        self.assertEqual((port, name), (receiver.port, "Sam’s Laptop"))
        self.assertRegex(endpoint_id.decode(), r"^[0-9A-Za-z]{4}$")
        receiver.stop()
        receiver.stop()
        self.assertEqual(recorder.withdrawn, 1)

    def test_no_announcing_no_start(self):
        failing, fine = Recorder("Avahi isn't answering"), Recorder()
        fine.needed = False
        receiver = self.make(announcers=[fine, failing])
        self.assertEqual(receiver.start(), "Avahi isn't answering")
        self.assertEqual(fine.withdrawn, 1)
        receiver.stop()  # nothing to stop


class Sending(Loopback):
    """This computer's sender to its own receiver, over loopback."""

    def setUp(self):
        super().setUp()
        self.source = os.path.join(self.tmp.name, "To send")
        os.makedirs(self.source)
        self.events: queue.Queue = queue.Queue()
        self.found = qs.Found("AB12", "Sam’s Laptop", "laptop", "127.0.0.1", self.receiver.port)

    def file(self, name: str, data: bytes) -> str:
        path = os.path.join(self.source, name)
        with open(path, "wb") as file:
            file.write(data)
        return path

    def sender(self, paths: list[str], found: qs.Found | None = None, on_event=None) -> qs.Send:
        return qs.Send(found or self.found, paths, "Alex’s Laptop",
                       on_event or (lambda kind, value: self.events.put((kind, value))))

    def outcome(self) -> list[tuple]:
        """The events, up to the last one."""
        seen = []
        while not seen or seen[-1][0] not in ("done", "declined", "failed"):
            seen.append(self.events.get(timeout=WAIT_S))
        return seen

    def test_files_arrive_whole_under_their_names(self):
        with open(os.path.join(self.folder, "photo.jpg"), "wb") as file:
            file.write(b"already here")
        photo, notes = os.urandom(2 * qs.CHUNK_BYTES + 1000), b"plain words\n" * 100
        paths = [self.file("photo.jpg", photo), self.file("notes.txt", notes), self.file("empty", b"")]
        self.sender(paths).start()
        seen = self.outcome()
        offer = self.offers.get_nowait()
        self.assertEqual(offer.sender, "Alex’s Laptop")
        self.assertEqual(offer.files, [("photo.jpg", len(photo), "image/jpeg"), ("notes.txt", len(notes), "text/plain"),
                                       ("empty", 0, "application/octet-stream")])
        self.assertEqual(seen[:2], [("connecting", None), ("asking", offer.pin)])  # the same code on both sides
        self.assertRegex(offer.pin, r"^\d{4}$")
        total = len(photo) + len(notes)
        progress = [value for kind, value in seen if kind == "progress"]
        self.assertEqual((progress[0], progress[-1]), ((0, total), (total, total)))
        self.assertEqual(progress, sorted(progress))
        self.assertEqual(seen[-1], ("done", None))
        _offer, saved, why = self.finished()
        self.assertIsNone(why)
        self.assertEqual([os.path.basename(path) for path in saved], ["photo (2).jpg", "notes.txt", "empty"])
        for path, data in zip(saved, (photo, notes, b"")):
            with open(path, "rb") as file:
                self.assertEqual(file.read(), data)
        self.assertEqual(self.listing(), ["empty", "notes.txt", "photo (2).jpg", "photo.jpg"])

    def test_declined(self):
        self.answer = "decline"
        self.sender([self.file("photo.jpg", b"x" * 10)]).start()
        self.assertEqual([kind for kind, _value in self.outcome()], ["connecting", "asking", "declined"])
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "declined"))
        self.assertEqual(self.listing(), [])

    def test_cancelled_midway_leaves_nothing(self):
        qs.PROGRESS_S = 0
        data = os.urandom(4 * qs.CHUNK_BYTES)

        def on_event(kind, value):
            self.events.put((kind, value))
            if kind == "progress" and value[0] >= qs.CHUNK_BYTES:
                send.cancel()

        send = self.sender([self.file("video.mp4", data), self.file("b.jpg", b"x")], on_event=on_event)
        send.start()
        seen = self.outcome()
        self.assertEqual(seen[-1], ("failed", "cancelled"))
        self.assertLess([value for kind, value in seen if kind == "progress"][-1][0], len(data))
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "the phone cancelled"))
        self.assertEqual(self.listing(), [])  # no part files
        send.cancel()  # over already: changes nothing
        self.assertTrue(self.events.empty())

    def test_cancelled_while_asking(self):
        self.answer = None

        def on_event(kind, value):
            self.events.put((kind, value))
            if kind == "asking":
                send.cancel()

        send = self.sender([self.file("photo.jpg", b"x")], on_event=on_event)
        send.start()
        self.assertEqual(self.outcome()[-1], ("failed", "cancelled"))
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "the phone cancelled"))

    def test_not_answered_in_time(self):
        qs.ASKING_S = 0.5
        self.answer = None
        self.sender([self.file("photo.jpg", b"x")]).start()
        self.assertEqual(self.outcome()[-1], ("failed", "not answered in time"))
        offer = self.offers.get(timeout=WAIT_S)
        _offer, paths, why = self.finished()
        self.assertEqual((paths, why), (None, "the phone cancelled"))  # told, not left waiting
        offer.accept()  # too late: changes nothing

    def test_only_files_and_up_front(self):
        photo = self.file("photo.jpg", b"x")
        for paths, why in (([photo, self.source], "folders can't be sent (To send)"),
                           ([os.path.join(self.source, "gone.jpg")], "can't read gone.jpg (" + (
                               "The system cannot find the file specified)" if sys.platform == "win32" else "No such file or directory)")),
                           ([], "nothing to send")):
            self.sender(paths).start()
            self.assertEqual(self.outcome(), [("failed", why)])
        self.assertTrue(self.idle())
        self.assertTrue(self.offers.empty())

    def test_nobody_there(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        gone = qs.Found("ZZ99", "Pixel", "phone", "127.0.0.1", sock.getsockname()[1])
        sock.close()
        self.sender([self.file("photo.jpg", b"x")], found=gone).start()
        self.assertEqual(self.outcome(), [("connecting", None), ("failed", "the phone stopped receiving")])


class FakeBus:
    """The system bus, with Avahi on it as a stand-in: what's asked is kept, and its signals and
    resolutions come when a test says."""

    BROWSER = "/Client1/ServiceBrowser1"

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.handler = None
        self.asked: list[tuple[str, tuple | None]] = []
        self.waiting: list[tuple] = []  # resolutions not answered yet
        self.unsubscribed = 0

    def signal_subscribe(self, _sender, _interface, _member, _path, _arg0, _flags, handler):
        self.handler = handler
        return 7

    def signal_unsubscribe(self, _number):
        self.unsubscribed += 1

    def call_sync(self, _name, _path, _interface, method, params, *_rest):
        self.asked.append((method, params.unpack()))
        if self.fail:
            raise GLib.Error("The name org.freedesktop.Avahi was not provided by any .service files")
        return GLib.Variant("(o)", (self.BROWSER,))

    def call(self, _name, _path, _interface, method, params, _type, _flags, _timeout, _cancel, callback, token):
        self.asked.append((method, params.unpack() if params else None))
        if callback:
            self.waiting.append((callback, token, params.unpack()))

    @staticmethod
    def call_finish(result):
        if isinstance(result, Exception):
            raise result
        return result

    def resolving(self) -> list[tuple]:
        return [arguments for method, arguments in self.asked if method == "ResolveService"]

    def item(self, change: str, service: str, protocol: int = qs.IPV4, interface: int = 2):
        self.handler(self, ":1.5", self.BROWSER, qs.AVAHI_BROWSER, change,
                     GLib.Variant("(iisssu)", (interface, protocol, service, qs.SERVICE_TYPE, "local", 0)))

    def resolve(self, address: str, txt: list[bytes], port: int = 41234):
        callback, token, (interface, protocol, service, kind, domain, wanted, _flags) = self.waiting.pop(0)
        callback(self, GLib.Variant("(iissssisqaayu)", (interface, protocol, service, kind, domain, "Android.local",
                                                       wanted, address, port, txt, 0)), token)

    def fail_resolve(self):
        callback, token, _arguments = self.waiting.pop(0)
        callback(self, GLib.Error("Timeout reached"), token)


def txt(info: bytes) -> list[bytes]:
    return [b"f=2447", b"n=" + qs.url64(info).encode(), b"IPv4=192.168.1.9"]


PIXEL = txt(bytes([1 << 1]) + bytes(16) + b"\x07Pixel 9")


class Finding(unittest.TestCase):
    def setUp(self):
        self.found: list[qs.Found] = []
        self.lost: list[str] = []
        self.bus = FakeBus()
        self.finder = qs.Finder(self.found.append, self.lost.append, own_id=b"MINE", trigger=False)
        self.finder.bus = self.bus
        self.assertIsNone(self.finder.start())

    def tearDown(self):
        self.finder.stop()

    def test_browsing(self):
        self.assertEqual(self.bus.asked, [("ServiceBrowserNew", (-1, -1, "_FC9F5ED42C8A._tcp", "local", 0))])
        self.assertIsNone(self.finder.start())  # browsing already
        self.assertEqual(len(self.bus.asked), 1)

    def test_a_phone_on_ipv4_and_ipv6_is_one(self):
        pixel = qs.instance_name(b"PX01")
        self.bus.item("ItemNew", pixel, qs.IPV6)
        self.bus.item("ItemNew", pixel, qs.IPV4)
        self.assertEqual([arguments[5] for arguments in self.bus.resolving()], [qs.IPV6, qs.IPV4])
        self.bus.resolve("fe80::1", PIXEL)
        self.assertEqual(self.found, [qs.Found("PX01", "Pixel 9", "phone", "fe80::1%2", 41234)])
        self.bus.resolve("192.168.1.9", PIXEL)
        self.assertEqual(len(self.found), 2)
        self.assertIs(self.found[1], self.found[0])  # the same one, updated
        self.assertEqual(self.found[0].host, "192.168.1.9")
        self.bus.item("ItemRemove", pixel, qs.IPV4)
        self.assertEqual((self.found[-1].host, self.lost), ("fe80::1%2", []))
        self.bus.item("ItemRemove", pixel, qs.IPV6)
        self.assertEqual(self.lost, ["PX01"])

    def test_what_isnt_listed(self):
        receiver = qs.Receiver("Sam’s Laptop", tempfile.gettempdir(), print, print, announcers=[],
                               address="127.0.0.1")
        self.assertIsNone(receiver.start())
        try:
            for service in (qs.instance_name(b"MINE"), qs.instance_name(receiver.endpoint_id), "Living room TV"):
                self.bus.item("ItemNew", service)
        finally:
            receiver.stop()
        self.assertEqual(self.bus.resolving(), [])
        for record in ([b"n=abc"], [b"f=2447"], txt(bytes(16))):
            self.bus.item("ItemNew", qs.instance_name(b"TV01"))
            self.bus.resolve("192.168.1.20", record)
        self.bus.item("ItemNew", qs.instance_name(b"GONE"))
        self.bus.fail_resolve()
        self.assertEqual((self.found, self.lost), ([], []))

    def test_stopping(self):
        self.bus.item("ItemNew", qs.instance_name(b"PX01"))
        self.finder.stop()
        self.finder.stop()
        self.assertEqual(self.bus.unsubscribed, 1)
        self.assertEqual([method for method, _arguments in self.bus.asked].count("Free"), 1)
        self.bus.resolve("192.168.1.9", PIXEL)  # too late
        self.assertEqual(self.found, [])
        self.assertIsNone(self.finder.start())  # and again
        self.bus.item("ItemNew", qs.instance_name(b"PX01"))
        self.bus.resolve("192.168.1.9", PIXEL)
        self.assertEqual([found.id for found in self.found], ["PX01"])

    def test_no_avahi(self):
        finder = qs.Finder(print, print, trigger=False)
        finder.bus = bus = FakeBus(fail=True)
        self.assertEqual(finder.start(), "Avahi isn't answering, so phones on the network can't be found")
        self.assertEqual(bus.unsubscribed, 1)
        finder.stop()


class OnTheHelpersNetwork(unittest.TestCase):
    """The same finding and announcing where Handset's helper looks round the network, not Avahi: two
    of a stand-in for it, joined by a file."""

    HELPER = """#!{python}
import json, sys, threading, time
ground, asked = {ground!r}, []
def tell(event): print(json.dumps(event), flush=True)
def browse(kind):
    seen = 0
    while True:
        lines = open(ground, encoding="utf-8").read().splitlines()
        for line in lines[seen:]: tell(json.loads(line))
        seen = len(lines); time.sleep(0.02)
mine = []
for line in sys.stdin:
    said = json.loads(line)
    if said["op"] == "browse": threading.Thread(target=browse, args=(said["kind"],), daemon=True).start()
    if said["op"] == "announce":
        mine.append(said["name"])
        with open(ground, "a", encoding="utf-8") as file:
            file.write(json.dumps({{"event": "found", "kind": said["kind"], "name": said["name"], "port": said["port"],
                                   "addresses": ["fe80::1%2", "192.168.1.9"], "text": said["text"]}}) + "\\n")
for name in mine:
    with open(ground, "a", encoding="utf-8") as file: file.write(json.dumps({{"event": "lost", "name": name}}) + "\\n")
"""

    @unittest.skipIf(sys.platform == "win32", "the stand-in is a script")
    def test_found_and_lost(self):
        with tempfile.TemporaryDirectory() as folder:
            ground, helper = os.path.join(folder, "ground"), os.path.join(folder, "helper")
            open(ground, "w").close()
            with open(helper, "w") as file:
                file.write(self.HELPER.format(python=sys.executable, ground=ground))
            os.chmod(helper, 0o755)
            found, lost = [], []
            with mock.patch.dict(os.environ, {"HANDSET_IOS_HELPER": helper}):
                finder, network = qs.NetworkFinder(found.append, lost.append, trigger=False), qs.OnNetwork()
                self.assertIsNone(finder.start())
                self.assertIsNone(network.announce(41234, b"PX01", "Sam’s PC"))
                self.wait(lambda: found)
                self.assertEqual(found, [qs.Found("PX01", "Sam’s PC", "laptop", "192.168.1.9", 41234)])
                network.withdraw()
                self.wait(lambda: lost)
                self.assertEqual(lost, ["PX01"])
                finder.stop()

    @staticmethod
    def wait(true):
        end = time.monotonic() + 5
        while not true() and time.monotonic() < end:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.005)


class Protobuf(unittest.TestCase):
    def test_encoding(self):
        # protobuf's own examples (protobuf.dev, "Encoding")
        self.assertEqual(message((1, 150)), bytes.fromhex("089601"))
        self.assertEqual(message((2, "testing")), bytes.fromhex("120774657374696e67"))
        self.assertEqual(message((3, message((1, 150)))), bytes.fromhex("1a03089601"))
        self.assertEqual(message((1, -1)), b"\x08" + b"\xff" * 9 + b"\x01")
        self.assertEqual(message((1, True), (2, None), (4, [1, 2])), bytes.fromhex("0801200120 02".replace(" ", "")))
        self.assertEqual(message((5, b"")), b"\x2a\x00")

    def test_a_keep_alive_byte_for_byte(self):
        # OfflineFrame{version: V1, v1: {type: KEEP_ALIVE, keep_alive: {ack: true}}}
        self.assertEqual(qs.keep_alive(True), bytes.fromhex("0801120608053202 0801".replace(" ", "")))

    def test_decoding(self):
        fields = Fields(message((1, -5), (2, "héllo"), (3, message((1, 7))), (3, message((1, 8))), (4, 2 ** 40)))
        self.assertEqual(fields.number(1), -5)
        self.assertEqual(fields.text(2), "héllo")
        self.assertEqual([one.number(1) for one in fields.messages(3)], [7, 8])
        self.assertEqual(fields.message(3).number(1), 8)
        self.assertEqual(fields.number(4), 2 ** 40)
        self.assertEqual(fields.number(9, 3), 3)
        self.assertEqual(fields.data(9), b"")
        self.assertIsNone(fields.message(9))
        fixed = Fields(b"\x09" + struct.pack("<q", 5) + b"\x15" + struct.pack("<i", 6))
        self.assertEqual((fixed.number(1), fixed.number(2)), (5, 6))

    def test_malformed(self):
        for data in (b"\x08", b"\x12\x05abc", b"\x08" + b"\xff" * 10 + b"\x01", b"\x0b", b"\x00\x01"):
            with self.assertRaises(qs.ProtocolError, msg=data.hex()):
                Fields(data)
        with self.assertRaises(qs.ProtocolError):
            Fields(message((1, b"x"))).number(1)


class Names(unittest.TestCase):
    def test_service_name(self):
        # A Samsung phone's own Quick Share service, as rquickshare's debug log shows it (issue #358).
        self.assertEqual(qs.instance_name(b"SI60"), "I1NJNjD8n14AAA")
        self.assertEqual(base64.urlsafe_b64decode(qs.instance_name(b"abcd") + "=="),
                         bytes([0x23]) + b"abcd" + bytes([0xFC, 0x9F, 0x5E, 0, 0]))
        self.assertEqual(qs.SERVICE_TYPE, "_" + hashlib.sha256(b"NearbySharing").hexdigest()[:12].upper() + "._tcp")

    def test_endpoint_info(self):
        salt = bytes(range(16))
        name = "Sam’s Laptop"
        info = qs.endpoint_info(name, salt)
        # rquickshare's gen_mdns_endpoint_info: device_type << 1, 16 bytes, the name's length, the name
        self.assertEqual(info, bytes([3 << 1]) + salt + bytes([len(name.encode())]) + name.encode())
        self.assertEqual((info[0] >> 1) & 7, 3)  # laptop, as rquickshare's parse_mdns_endpoint_info reads it
        self.assertEqual((info[0] >> 4) & 1, 0)  # visible
        self.assertEqual(qs.txt_record(name, salt), b"n=" + base64.urlsafe_b64encode(info).rstrip(b"="))
        self.assertLessEqual(len(qs.endpoint_info("x" * 300)), 131)
        self.assertEqual(qs.endpoint_info("é" * 100)[18:].decode(), "é" * 56)  # cut between characters
        self.assertTrue(qs.endpoint_info("x")[1:17] != qs.endpoint_info("x")[1:17])  # random each time

    def test_avahi_arguments(self):
        args = qs.avahi_service(40123, b"SI60", "Laptop", bytes(16)).unpack()
        self.assertEqual(args[:8], (-1, 0, 0, "I1NJNjD8n14AAA", "_FC9F5ED42C8A._tcp", "", "", 40123))
        self.assertEqual(bytes(args[8][0]), qs.txt_record("Laptop", bytes(16)))

    def test_bluetooth_advertisement(self):
        # rquickshare core_lib/src/hdl/blea.rs SERVICE_DATA, byte for byte
        self.assertEqual(qs.TRIGGER_DATA, bytes([252, 18, 142, 1, 66, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                                                 191, 45, 91, 160, 225, 216, 117, 36, 202, 0]))
        self.assertEqual(qs.TRIGGER_DATA[:5], bytes.fromhex("fc128e0142"))  # NearDrop PROTOCOL.md
        self.assertEqual(qs.advertisement_property("Type").unpack(), "broadcast")
        data = qs.advertisement_property("ServiceData").unpack()
        self.assertEqual({uuid: bytes(value) for uuid, value in data.items()},
                         {"0000fe2c-0000-1000-8000-00805f9b34fb": qs.TRIGGER_DATA})

    def test_found_names(self):
        self.assertEqual(qs.endpoint_of("I1NJNjD8n14AAA"), "SI60")
        self.assertEqual(qs.endpoint_of(qs.instance_name(b"ab12")), "ab12")
        for name in ("Living room TV", "", "I1NJNjD8n14", qs.url64(b"\x24SI60\xfc\x9f\x5e\0\0"),
                     qs.url64(b"\x23SI60\xfc\x9f\x5f\0\0"), qs.url64(b"\x23S\xffI6\xfc\x9f\x5e\0\0")):
            self.assertIsNone(qs.endpoint_of(name), name)
        self.assertEqual(qs.device_of(txt(qs.endpoint_info("Sam’s Laptop"))), ("Sam’s Laptop", "laptop"))
        no_name = bytes([1 << 1]) + bytes(16)  # 17 bytes, as some phones send (rquickshare #431)
        self.assertEqual(qs.device_of(txt(no_name)), ("Android phone", "phone"))
        hidden = bytes([2 << 1 | 1 << 4]) + bytes(16) + b"\x03Tab"
        self.assertEqual(qs.device_of(txt(hidden)), ("Android tablet", "tablet"))
        self.assertEqual(qs.device_of(txt(bytes([5 << 1]) + bytes(16) + b"\x02TV")), ("TV", "device"))
        for record in ([b"n=abc"], [b"n=a"], txt(bytes(16)), [b"f=2447"], []):
            self.assertIsNone(qs.device_of(record), record)

    def test_file_types(self):
        self.assertEqual(qs.file_type("image/jpeg", "a.jpg"), qs.IMAGE)
        self.assertEqual(qs.file_type("video/mp4", "a.mp4"), qs.VIDEO)
        self.assertEqual(qs.file_type("audio/ogg", "a.ogg"), qs.AUDIO)
        self.assertEqual(qs.file_type(qs.APK, "a.apk"), qs.ANDROID_APP)
        self.assertEqual(qs.file_type("application/octet-stream", "B.APK"), qs.ANDROID_APP)
        self.assertEqual(qs.file_type("application/pdf", "a.pdf"), 0)
        self.assertEqual(qs.shown_name("/home/sam/Photos/"), "Photos")
        self.assertEqual(qs.shown_name("/tmp/caf\udce9.txt"), "caf\ufffd.txt")

    def test_the_finders_bluetooth_advertisement_is_its_own(self):
        finder = qs.Finder(print, print)
        self.assertNotEqual(finder.trigger.path, qs.BluetoothTrigger().path)
        finder.stop()  # never started: nothing to end

    def test_sender_names(self):
        def info(name: bytes, bits: int = 1 << 1) -> bytes:
            return bytes([bits]) + bytes(16) + bytes([len(name)]) + name

        self.assertEqual(qs.sender_name(info("Pixel 9 \x07".encode())), "Pixel 9")
        self.assertEqual(qs.sender_name(bytes([1 << 1 | 1 << 4]) + bytes(16)), "Android phone")  # hidden
        self.assertEqual(qs.sender_name(bytes([2 << 1]) + bytes(16), b"Tab"), "Tab")
        self.assertEqual(qs.sender_name(b""), "Nearby device")
        self.assertEqual(qs.sender_name(info(b"x", 0)[:18] + b""), "Nearby device")

    def test_safe_names(self):
        self.assertEqual(qs.safe_name("../../etc/passwd"), ".._.._etc_passwd")
        self.assertEqual(qs.safe_name("a\\b\x00c\n.txt"), "a_bc.txt")
        for empty in ("", ".", "..", "/"):
            self.assertNotIn("/", qs.safe_name(empty))
            self.assertNotIn(qs.safe_name(empty), ("", ".", ".."))
        long = qs.safe_name("é" * 300 + ".jpeg")
        self.assertTrue(long.endswith(".jpeg"))
        self.assertLessEqual(len(long.encode()), qs.MAX_NAME_BYTES)

    def test_free_names(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(qs.free_name(folder, "photo.jpg"), "photo.jpg")
            for name in ("photo.jpg", "photo (2).jpg", "notes", "backup.tar.gz"):
                open(os.path.join(folder, name), "w").close()
            self.assertEqual(qs.free_name(folder, "photo.jpg"), "photo (3).jpg")
            self.assertEqual(qs.free_name(folder, "notes"), "notes (2)")
            self.assertEqual(qs.free_name(folder, "backup.tar.gz"), "backup (2).tar.gz")
            part = os.path.join(folder, "x.part")
            with open(part, "w") as file:
                file.write("new")
            final = qs.claim(part, folder, "photo.jpg")
            self.assertEqual(os.path.basename(final), "photo (3).jpg")
            self.assertFalse(os.path.exists(part))
            with open(os.path.join(folder, "photo.jpg")) as file:
                self.assertEqual(file.read(), "")  # never written over


class Keys(unittest.TestCase):
    def test_salts(self):
        # NearDrop PROTOCOL.md and rquickshare inbound.rs give these in hex
        self.assertEqual(qs.D2D_SALT.hex().upper(), "82AA55A0D397F88346CA1CEE8D3909B95F13FA7DEB1D4AB38376B8256DA85510")
        self.assertEqual(qs.SECURE_MESSAGE_SALT.hex().upper(),
                         "BF9D2A53C63616D75DB0A7165B91C1EF73E537F2427405FA23610A4BE657642E")

    def test_hkdf(self):
        # RFC 5869, test case 1
        key, salt = bytes([0x0B] * 22), bytes(range(13))
        info = bytes(range(0xF0, 0xFA))
        self.assertEqual(qs.hkdf(key, salt, info, 42).hex(),
                         "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865")

    def test_pin(self):
        def pyquickshare(data: bytes) -> str:  # pyquickshare's to_pin, with math.fmod
            total, multiplier = 0, 1
            for byte in struct.unpack("b" * len(data), data):
                total = int(math.fmod(total + byte * multiplier, 9973))
                multiplier = int(math.fmod(multiplier * 31, 9973))
            return f"{abs(total):04d}"

        for _ in range(200):
            auth = os.urandom(32)
            self.assertEqual(qs.pin_code(auth), pyquickshare(auth))
        self.assertEqual(qs.pin_code(bytes(32)), "0000")

    def test_signed_coordinates(self):
        self.assertEqual(len(qs.signed_bytes(2 ** 255 + 1)), 33)
        self.assertEqual(qs.signed_bytes(2 ** 255 + 1)[0], 0)
        self.assertEqual(len(qs.signed_bytes(2 ** 254)), 32)

    def test_both_sides_agree(self):
        server = qs.Ukey2Server()
        private = ec.generate_private_key(ec.SECP256R1())
        point = private.public_key().public_numbers()
        finish = message((1, qs.CLIENT_FINISH), (2, message((1, qs.public_key_message(point.x, point.y)))))
        init = message((1, qs.CLIENT_INIT), (2, message((1, 1), (2, bytes(32)), (3, [message(
            (1, qs.P256_SHA512), (2, hashlib.sha512(finish).digest()))]), (4, qs.NEXT_PROTOCOL))))
        server_init = server.answer(init)
        theirs = server.finish(finish)
        x, y = qs.read_public_key(Fields(Fields(server_init).data(2)).data(4))
        mine = qs.derive_keys(qs.shared_secret(private, x, y), init, server_init, server=False)
        self.assertEqual(theirs.auth, mine.auth)
        self.assertEqual((theirs.decrypt, theirs.receive_hmac), (mine.encrypt, mine.send_hmac))
        phone, computer = qs.Channel(mine), qs.Channel(theirs)
        for word in (b"one", b"two" * 100):
            self.assertEqual(computer.open(phone.seal(word)), word)
        sealed = phone.seal(b"three")
        with self.assertRaises(qs.ProtocolError):
            computer.open(sealed[:-1] + bytes([sealed[-1] ^ 1]))  # signed wrong
        with self.assertRaises(qs.ProtocolError):
            qs.Channel(theirs).open(phone.seal(b"four"))  # out of turn

    def test_client_and_server_agree(self):
        client, server = qs.Ukey2Client(), qs.Ukey2Server()
        server_init = server.answer(client.client_init)
        mine = client.finish(server_init)
        theirs = server.finish(client.client_finish)
        self.assertEqual(mine.auth, theirs.auth)
        self.assertEqual(qs.Channel(theirs).open(qs.Channel(mine).seal(b"hello")), b"hello")
        self.assertEqual(qs.Channel(mine).open(qs.Channel(theirs).seal(b"hi")), b"hi")
        with self.assertRaises(qs.ProtocolError):
            client.finish(qs.alert(qs.BAD_VERSION, "UKEY2 version 2"))
        with self.assertRaises(qs.ProtocolError):
            qs.Ukey2Server().finish(qs.Ukey2Client().client_finish)  # committed to nothing

    def test_refusals(self):
        def init(**change) -> bytes:
            parts = {"version": 1, "random": bytes(32), "cipher": qs.P256_SHA512, "next": qs.NEXT_PROTOCOL}
            parts.update(change)
            return message((1, qs.CLIENT_INIT), (2, message((1, parts["version"]), (2, parts["random"]), (3, [message(
                (1, parts["cipher"]), (2, bytes(64)))]), (4, parts["next"]))))

        for change, alert in (({"version": 2}, qs.BAD_VERSION), ({"random": b"x"}, qs.BAD_RANDOM),
                              ({"cipher": 200}, qs.BAD_HANDSHAKE_CIPHER), ({"next": "AES_256_GCM"}, qs.BAD_NEXT_PROTOCOL)):
            with self.assertRaises(qs.Refused) as caught:
                qs.Ukey2Server().answer(init(**change))
            self.assertEqual(caught.exception.alert, alert)
        with self.assertRaises(qs.Refused):
            qs.Ukey2Server().answer(message((1, qs.CLIENT_FINISH)))


if __name__ == "__main__":
    unittest.main()
