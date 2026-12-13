"""Quick Share's receiver (quickshare.py): its protobuf, its names on the network, and whole
transfers from a stand-in Android phone over loopback (Phone below: the sending side of the
protocol, as NearDrop and rquickshare describe it). Nothing is announced on the real network or
over Bluetooth: the receivers here have no announcers, or a recording one."""

import base64
import hashlib
import math
import os
import queue
import socket
import struct
import tempfile
import time
import unittest

from cryptography.hazmat.primitives.asymmetric import ec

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


class Transfers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = os.path.join(self.tmp.name, "Downloads")
        self.offers: queue.Queue = queue.Queue()
        self.done: queue.Queue = queue.Queue()
        self.answer: str | None = "accept"
        self.saved = {name: getattr(qs, name) for name in ("ANSWER_S", "SILENT_S", "LINGER_S")}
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

    def phone(self, **kwargs) -> Phone:
        phone = Phone(self.receiver.port, **kwargs)
        self.phones.append(phone)
        return phone

    def finished(self):
        return self.done.get(timeout=WAIT_S)

    def listing(self) -> list[str]:
        return sorted(os.listdir(self.folder))

    def idle(self) -> bool:
        end = time.monotonic() + WAIT_S
        while self.receiver.transfer is not None and time.monotonic() < end:
            time.sleep(0.02)
        return self.receiver.transfer is None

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
