"""This computer in an Android phone's Quick Share (Google's Nearby Share, Wi-Fi LAN only): a phone
on the same Wi-Fi lists it in its share sheet, and what it sends comes here once the person says
yes. Receiving only; nothing is sent from here.

How a phone finds it: Avahi announces a `_FC9F5ED42C8A._tcp` service (mDNS) for the port Handset
listens on, named and described as Quick Share expects; and BlueZ sends a Bluetooth LE
advertisement of the kind a phone sends while it shares, which has nearby Android devices start
looking on their network (both switchable: tests announce nothing).

What then comes over the connection, as NearDrop (github.com/grishka/NearDrop, PROTOCOL.md),
rquickshare (github.com/Martichou/rquickshare) and pyquickshare (github.com/teaishealthy/
pyquickshare) worked it out, with Google's own .proto files (github.com/google/nearby):

1. Frames, each a protobuf message after its length (4 bytes, big-endian).
2. The phone's connection request (who it is), then UKEY2 (github.com/google/ukey2): the phone
   commits to its P-256 key, this side answers with its own, the phone sends the key it committed
   to, and both derive an authentication string (the 4-digit code both screens show) and the
   keys for what follows. Each side says the connection is accepted, in plain text, last.
3. From then on every frame is a SecureMessage: AES-256-CBC, signed with HMAC-SHA256, numbered
   from 1 on each side. Inside, Quick Share's own frames go as small "bytes" payloads: the
   paired-key frames (answered as a device that knows nobody), then the introduction: the files
   (names, sizes, types) or a text. The person is asked; the answer goes back; files come as
   "file" payloads in chunks, the last one flagged.

Files go into the folder under names not taken ("photo.jpg", else "photo (2).jpg"), written to a
part file first and given their name only once every file of the share has all its bytes: what
fails or is cancelled leaves nothing behind.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import selectors
import shutil
import socket
import string
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import BinaryIO, Protocol

from gi.repository import Gio, GLib

from .log import debug

# How long the phone waits for the person's answer before it's taken as a no (Quick Share's own
# receivers ask for about a minute).
ANSWER_S = 60
SILENT_S = 30  # a phone that says nothing for this long (it sends keep-alives every few seconds) is gone
KEEP_ALIVE_S = 10  # this side's own keep-alives, at least this often (Android expects them)
TICK_S = 0.5  # how often a connection looks at the clock, the answer and stop() when nothing comes
SEND_S = 10  # a send that can't go out in this long ends the connection
LINGER_S = 1.0  # after its last frame, how long this side waits for the phone to close first
RECEIVE_BYTES = 256 * 1024
# Sizes: no frame, and no message carried in "bytes" payloads, is longer than this (as NearDrop
# and rquickshare cap them); only a few of those are put together at once.
MAX_FRAME = 5 * 1024 * 1024
MAX_MESSAGE = MAX_FRAME
MAX_MESSAGES = 4
MAX_FILES = 10_000
MAX_NAME_BYTES = 200  # file names, in UTF-8 (the disk's limit is 255; " (12).part" goes on top)
SPARE_BYTES = 64 * 1024 * 1024  # what a share must leave free on the disk

# ---- What the phone looks for (NearDrop PROTOCOL.md; rquickshare utils.rs gen_mdns_name) ------

SERVICE_TYPE = "_FC9F5ED42C8A._tcp"  # the first 6 bytes of SHA-256("NearbySharing"), in hex
PCP = 0x23  # the name's first byte (Nearby Connections' "PCP")
SERVICE_ID_HASH = bytes.fromhex("fc9f5e")  # the first 3 bytes of SHA-256("NearbySharing")
LAPTOP = 3  # device types: 0 unknown, 1 phone, 2 tablet, 3 laptop
MAX_NAME_INFO = 113  # the visible name, in bytes: the endpoint info stays within 131 (pyquickshare)
ENDPOINT_ALPHABET = string.digits + string.ascii_letters

# The Bluetooth advertisement: Google's service UUID 0xFE2C, with the service data Android sends
# while it shares (NearDrop's PROTOCOL.md: fc 12 8e 01 42, nine zeros, ten more bytes), these
# exact 24 bytes from rquickshare (core_lib/src/hdl/blea.rs, SERVICE_DATA).
SHARING_UUID = "0000fe2c-0000-1000-8000-00805f9b34fb"
TRIGGER_DATA = bytes([252, 18, 142, 1, 66, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                      191, 45, 91, 160, 225, 216, 117, 36, 202, 0])
ADVERTISEMENT_PATH = "/io/github/Officialbabs/Handset/quickshare"
ADVERTISEMENT_XML = """<node><interface name="org.bluez.LEAdvertisement1">
  <method name="Release"/>
  <property name="Type" type="s" access="read"/>
  <property name="ServiceData" type="a{sv}" access="read"/>
</interface></node>"""

AVAHI = "org.freedesktop.Avahi"
AVAHI_GROUP = "org.freedesktop.Avahi.EntryGroup"
ANY_INTERFACE, IPV4 = -1, 0  # Avahi's: every interface; announced over IPv4, as the references do

# ---- Protocol numbers (from the .proto files) -------------------------------------------------

# Nearby Connections (offline_wire_formats.proto): OfflineFrame.version, V1Frame.FrameType
V1 = 1
CONNECTION_REQUEST, CONNECTION_RESPONSE, PAYLOAD_TRANSFER, KEEP_ALIVE, DISCONNECTION = 1, 2, 3, 5, 6
CONNECTION_ACCEPTED = 1  # ConnectionResponseFrame.ResponseStatus
LINUX = 100  # OsInfo.OsType
DATA, CONTROL = 1, 2  # PayloadTransferFrame.PacketType
BYTES, FILE = 1, 2  # PayloadHeader.PayloadType
LAST_CHUNK = 1  # PayloadChunk.Flags
PAYLOAD_ERROR, PAYLOAD_CANCELED = 1, 2  # ControlMessage.EventType
# UKEY2 (ukey.proto)
ALERT, CLIENT_INIT, SERVER_INIT, CLIENT_FINISH = 1, 2, 3, 4
BAD_MESSAGE_TYPE, BAD_MESSAGE_DATA = 2, 4
BAD_VERSION, BAD_RANDOM, BAD_HANDSHAKE_CIPHER, BAD_NEXT_PROTOCOL = 100, 101, 102, 103
P256_SHA512 = 100
NEXT_PROTOCOL = "AES_256_CBC-HMAC_SHA256"
# SecureMessage (securemessage.proto, securegcm.proto)
EC_P256 = 1
HMAC_SHA256, AES_256_CBC = 1, 2
DEVICE_TO_DEVICE_MESSAGE = 13
# Quick Share's own frames (wire_format.proto): V1Frame.FrameType, ConnectionResponseFrame.Status
INTRODUCTION, RESPONSE, PAIRED_KEY_ENCRYPTION, PAIRED_KEY_RESULT, CANCEL = 1, 2, 3, 4, 6
ACCEPT, REJECT, NOT_ENOUGH_SPACE, UNSUPPORTED, TIMED_OUT = 1, 2, 3, 4, 5
UNABLE = 3  # PairedKeyResultFrame.Status: this side can't tell whose the phone is

# The salts of the keys after UKEY2 (NearDrop PROTOCOL.md; rquickshare inbound.rs).
D2D_SALT = hashlib.sha256(b"D2D").digest()  # 82AA55A0…
SECURE_MESSAGE_SALT = hashlib.sha256(b"SecureMessage").digest()  # BF9D2A53…


class ProtocolError(Exception):
    """The phone sent something this side can't follow (or won't): the connection ends."""


# ---- Protobuf, as much as Quick Share needs -----------------------------------------------------

def varint(number: int) -> bytes:
    """A number as protobuf's base-128 varint. Negative numbers go as their 64-bit two's
    complement (ten bytes), as protobuf sends int32 and int64."""
    number &= (1 << 64) - 1
    out = bytearray()
    while True:
        low = number & 0x7F
        number >>= 7
        if not number:
            out.append(low)
            return bytes(out)
        out.append(low | 0x80)


def message(*fields: tuple[int, object]) -> bytes:
    """A protobuf message from (field number, value) pairs, in the order given: an int or bool as a
    varint; bytes or a str (UTF-8) length-delimited, which is also how a nested message goes (its
    encoded bytes). A value of None is left out; a list is a repeated field."""
    out = bytearray()
    for number, value in fields:
        for one in value if isinstance(value, list) else [value]:
            if one is None:
                continue
            if isinstance(one, (bool, int)):
                out += varint(number << 3) + varint(int(one))
            elif isinstance(one, (bytes, bytearray, str)):
                data = one.encode() if isinstance(one, str) else bytes(one)
                out += varint(number << 3 | 2) + varint(len(data)) + data
            else:
                raise TypeError(f"field {number}: can't encode {type(one).__name__}")
    return bytes(out)


def _read_varint(data: bytes, at: int) -> tuple[int, int]:
    number, shift = 0, 0
    for i in range(10):
        if at + i >= len(data):
            raise ProtocolError("a protobuf number cut short")
        byte = data[at + i]
        number |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return number & ((1 << 64) - 1), at + i + 1
        shift += 7
    raise ProtocolError("a protobuf number longer than ten bytes")


class Fields:
    """A protobuf message read without its schema: each field number's values in the order they
    came (varints and fixed numbers as unsigned ints, length-delimited fields as bytes). The getters
    say how a field is meant; a scalar's last value counts, as in protobuf."""

    def __init__(self, data: bytes):
        self.values: dict[int, list[int | bytes]] = {}
        at = 0
        while at < len(data):
            key, at = _read_varint(data, at)
            number, kind = key >> 3, key & 7
            if number == 0:
                raise ProtocolError("a protobuf field numbered 0")
            if kind == 0:
                value, at = _read_varint(data, at)
            elif kind in (1, 5):
                size = 8 if kind == 1 else 4
                if at + size > len(data):
                    raise ProtocolError("a protobuf fixed number cut short")
                value, at = int.from_bytes(data[at:at + size], "little"), at + size
            elif kind == 2:
                length, at = _read_varint(data, at)
                if at + length > len(data):
                    raise ProtocolError("a protobuf field longer than its message")
                value, at = bytes(data[at:at + length]), at + length
            else:
                raise ProtocolError(f"a protobuf wire type {kind} (groups aren't used here)")
            self.values.setdefault(number, []).append(value)

    def has(self, number: int) -> bool:
        return number in self.values

    def _last(self, number: int, kind: type):
        value = self.values[number][-1]
        if not isinstance(value, kind):
            raise ProtocolError(f"protobuf field {number} isn't the kind expected")
        return value

    def number(self, number: int, default: int = 0) -> int:
        """An int32/int64/enum field, signed."""
        if number not in self.values:
            return default
        value = self._last(number, int)
        return value - (1 << 64) if value >= 1 << 63 else value

    def flag(self, number: int) -> bool:
        return bool(self.number(number))

    def data(self, number: int, default: bytes = b"") -> bytes:
        return self._last(number, bytes) if number in self.values else default

    def text(self, number: int, default: str = "") -> str:
        return self.data(number).decode("utf-8", "replace") if number in self.values else default

    def message(self, number: int) -> Fields | None:
        return Fields(self.data(number)) if number in self.values else None

    def messages(self, number: int) -> list[Fields]:
        found = []
        for value in self.values.get(number, []):
            if not isinstance(value, bytes):
                raise ProtocolError(f"protobuf field {number} isn't a message")
            found.append(Fields(value))
        return found


EMPTY = Fields(b"")


# ---- Names: the service's, the files' --------------------------------------------------------

def new_endpoint_id() -> bytes:
    """Four random letters or digits: who this computer is to phones, until it stops."""
    return "".join(secrets.choice(ENDPOINT_ALPHABET) for _ in range(4)).encode()


def url64(data: bytes) -> str:
    """URL-safe base64 without its padding, as Quick Share writes it."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def instance_name(endpoint_id: bytes) -> str:
    """The mDNS service's name: PCP, the endpoint id, the service id's hash, two zero bytes."""
    return url64(bytes([PCP]) + endpoint_id + SERVICE_ID_HASH + b"\0\0")


def endpoint_info(name: str, salt: bytes | None = None) -> bytes:
    """Who this computer is, as the TXT record's `n` carries it: a byte of bits (version 0,
    visible, the device type, a reserved bit), 16 bytes that mean something only with Google's
    account certificates (random here, as in NearDrop), then the name after its length."""
    label = name.encode()[:MAX_NAME_INFO].decode("utf-8", "ignore").encode()
    return bytes([LAPTOP << 1]) + (salt if salt is not None else os.urandom(16)) + bytes([len(label)]) + label


def txt_record(name: str, salt: bytes | None = None) -> bytes:
    return b"n=" + url64(endpoint_info(name, salt)).encode()


def sender_name(info: bytes, given: bytes = b"") -> str:
    """The phone's name from the endpoint info of its connection request (the same layout as
    endpoint_info()); else the name it gave beside it; else what kind of device it is. A phone that
    hides itself (Contacts only) sends no name."""
    hidden = bool(info) and bool(info[0] >> 4 & 1)
    name = b""
    if len(info) >= 18 and not hidden and 18 + info[17] <= len(info):
        name = info[18:18 + info[17]]
    name = name or given
    words = "".join(c for c in name.decode("utf-8", "replace") if c.isprintable()).strip()[:64]
    if words:
        return words
    kind = info[0] >> 1 & 7 if info else 0
    return {1: "Android phone", 2: "Android tablet", 3: "Computer"}.get(kind, "Nearby device")


def safe_name(name: str) -> str:
    """A sent file name made safe to save under: no folders (separators become "_"), no control
    characters, never "." or "..", and short enough for the disk (keeping the extension)."""
    name = "".join("_" if c in "/\\" else c for c in name if c.isprintable()).strip()
    if name in ("", ".", ".."):
        name = "file"
    if len(name.encode()) > MAX_NAME_BYTES:
        stem, extension = _split(name)
        if len(extension.encode()) > 20:
            stem, extension = name, ""
        room = MAX_NAME_BYTES - len(extension.encode())
        name = stem.encode()[:room].decode("utf-8", "ignore") + extension
    return name


def _split(name: str) -> tuple[str, str]:
    """A name's stem and extension; ".tar.gz" and its kind count as one extension."""
    lower = name.lower()
    for double in (".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst"):
        if lower.endswith(double) and len(name) > len(double):
            return name[:-len(double)], name[-len(double):]
    return os.path.splitext(name)


def free_name(folder: str, name: str) -> str:
    """`name` if nothing in `folder` has it, else "stem (2).ext", "stem (3).ext"… the first free."""
    stem, extension = _split(name)
    candidate, number = name, 1
    while os.path.lexists(os.path.join(folder, candidate)):
        number += 1
        candidate = f"{stem} ({number}){extension}"
    return candidate


def claim(part: str, folder: str, name: str) -> str:
    """The part file given its name: the first free one, never over another file (a hard link
    fails if the name was taken meanwhile; then the part file goes). Its path."""
    for _ in range(1000):
        final = os.path.join(folder, free_name(folder, name))
        try:
            os.link(part, final)
        except FileExistsError:
            continue
        except OSError:
            # A disk without hard links: renamed while the name is still free (a narrow race).
            if os.path.lexists(final):
                continue
            os.rename(part, final)
            return final
        os.unlink(part)
        return final
    raise OSError(f"no free name for {name}")


def pin_code(auth: bytes) -> str:
    """The four digits both screens show, from UKEY2's authentication string: Chromium's
    ToFourDigitString (nearby_sharing_service_impl.cc), the bytes taken as signed numbers and C's
    remainders (which keep the sign, unlike Python's %)."""
    def remainder(a: int, b: int) -> int:
        return -(-a % b) if a < 0 else a % b

    total, multiplier = 0, 1
    for byte in auth:
        total = remainder(total + (byte - 256 if byte > 127 else byte) * multiplier, 9973)
        multiplier = remainder(multiplier * 31, 9973)
    return f"{abs(total):04d}"


# ---- Keys and encryption ---------------------------------------------------------------------

_CRYPTO: SimpleNamespace | None = None


def crypto_missing() -> str | None:
    """Why not, when the system's `cryptography` package (P-256 and AES) isn't here."""
    try:
        _crypto()
    except ImportError:
        return "receiving from Android phones needs Python's cryptography package (python3-cryptography)"
    return None


def _crypto() -> SimpleNamespace:
    """The `cryptography` package's parts, imported the first time they're needed, so Handset
    loads without it."""
    global _CRYPTO
    if _CRYPTO is None:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        _CRYPTO = SimpleNamespace(padding=padding, ec=ec, Cipher=Cipher, algorithms=algorithms, modes=modes)
    return _CRYPTO


def hkdf(key: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-SHA256 (RFC 5869)."""
    secret = hmac.new(salt, key, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(secret, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def new_key_pair():
    """A P-256 private key, and its public point (x, y)."""
    c = _crypto()
    private = c.ec.generate_private_key(c.ec.SECP256R1())
    numbers = private.public_key().public_numbers()
    return private, numbers.x, numbers.y


def shared_secret(private, x: int, y: int) -> bytes:
    """ECDH with the other side's point: the shared point's x. ValueError for a point not on the curve."""
    c = _crypto()
    other = c.ec.EllipticCurvePublicNumbers(x, y, c.ec.SECP256R1()).public_key()
    return private.exchange(c.ec.ECDH(), other)


def signed_bytes(number: int) -> bytes:
    """A positive number big-endian with a sign bit (Java's BigInteger.toByteArray), as both
    references send a key's coordinates: 33 bytes when the top bit of 32 is set."""
    return number.to_bytes(number.bit_length() // 8 + 1, "big")


def public_key_message(x: int, y: int) -> bytes:
    """A GenericPublicKey holding a P-256 point."""
    return message((1, EC_P256), (2, message((1, signed_bytes(x)), (2, signed_bytes(y)))))


def read_public_key(raw: bytes) -> tuple[int, int]:
    key = Fields(raw)
    point = key.message(2)
    if key.number(1) != EC_P256 or point is None:
        raise ProtocolError("a key that isn't P-256")
    x, y = point.data(1), point.data(2)
    if not 0 < len(x) <= 33 or not 0 < len(y) <= 33:
        raise ProtocolError("a P-256 key of the wrong size")
    return int.from_bytes(x, "big"), int.from_bytes(y, "big")


@dataclass
class Keys:
    """What UKEY2 leaves a side with: the authentication string (the 4-digit code comes from it),
    and the keys this side decrypts and checks with, and encrypts and signs with."""

    auth: bytes
    decrypt: bytes
    receive_hmac: bytes
    encrypt: bytes
    send_hmac: bytes


def derive_keys(shared: bytes, client_init: bytes, server_init: bytes, server: bool = True) -> Keys:
    """The keys from the shared ECDH secret and the first two UKEY2 messages (as sent, whole):
    UKEY2's auth string and next-protocol secret (github.com/google/ukey2, "Deriving the
    authentication string"), then the device-to-device keys, then SecureMessage's four (as
    NearDrop's PROTOCOL.md and Chromium's d2d_crypto_ops.cc). The server decrypts with the
    client's keys and encrypts with its own; a client (the phone) the other way round."""
    secret = hashlib.sha256(shared).digest()
    info = client_init + server_init
    auth = hkdf(secret, b"UKEY2 v1 auth", info)
    following = hkdf(secret, b"UKEY2 v1 next", info)
    client_key, server_key = hkdf(following, D2D_SALT, b"client"), hkdf(following, D2D_SALT, b"server")
    client = hkdf(client_key, SECURE_MESSAGE_SALT, b"ENC:2"), hkdf(client_key, SECURE_MESSAGE_SALT, b"SIG:1")
    own = hkdf(server_key, SECURE_MESSAGE_SALT, b"ENC:2"), hkdf(server_key, SECURE_MESSAGE_SALT, b"SIG:1")
    if not server:
        client, own = own, client
    return Keys(auth, client[0], client[1], own[0], own[1])


class Refused(ProtocolError):
    """A UKEY2 message this side won't go on with: the alert to send back, and why."""

    def __init__(self, alert: int, why: str):
        super().__init__(why)
        self.alert = alert


def alert(kind: int, why: str) -> bytes:
    return message((1, ALERT), (2, message((1, kind), (2, why))))


class Ukey2Server:
    """UKEY2 from the receiving side: the phone's ClientInit commits to its key (a SHA-512 of the
    ClientFinished message that will carry it), the ServerInit answers with this side's key, and
    the ClientFinished must be exactly what was committed to."""

    def __init__(self):
        self.client_init = self.server_init = self.commitment = b""
        self.private = None

    def answer(self, raw: bytes) -> bytes:
        """The ServerInit for the phone's ClientInit (both whole Ukey2Message frames)."""
        try:
            wrapper = Fields(raw)
            kind = wrapper.number(1)
            init = Fields(wrapper.data(2))
        except ProtocolError as error:
            raise Refused(BAD_MESSAGE_DATA, str(error)) from error
        if kind != CLIENT_INIT:
            raise Refused(BAD_MESSAGE_TYPE, f"UKEY2 began with message type {kind}")
        if init.number(1) != 1:
            raise Refused(BAD_VERSION, f"UKEY2 version {init.number(1)}")
        if len(init.data(2)) != 32:
            raise Refused(BAD_RANDOM, "UKEY2's random isn't 32 bytes")
        try:
            commitments = [one.data(2) for one in init.messages(3) if one.number(1) == P256_SHA512]
        except ProtocolError as error:
            raise Refused(BAD_MESSAGE_DATA, str(error)) from error
        if not commitments or len(commitments[0]) != 64:
            raise Refused(BAD_HANDSHAKE_CIPHER, "no P-256/SHA-512 commitment")
        if init.text(4) != NEXT_PROTOCOL:
            raise Refused(BAD_NEXT_PROTOCOL, f"next protocol {init.text(4)!r}")
        self.commitment, self.client_init = commitments[0], raw
        self.private, x, y = new_key_pair()
        reply = message((1, 1), (2, os.urandom(32)), (3, P256_SHA512), (4, public_key_message(x, y)))
        self.server_init = message((1, SERVER_INIT), (2, reply))
        return self.server_init

    def finish(self, raw: bytes) -> Keys:
        """The keys, from the phone's ClientFinished (the whole Ukey2Message frame)."""
        if not hmac.compare_digest(hashlib.sha512(raw).digest(), self.commitment):
            raise ProtocolError("the phone's key isn't the one it committed to")
        wrapper = Fields(raw)
        if wrapper.number(1) != CLIENT_FINISH:
            raise ProtocolError(f"UKEY2 ended with message type {wrapper.number(1)}")
        x, y = read_public_key(Fields(wrapper.data(2)).data(1))
        try:
            shared = shared_secret(self.private, x, y)
        except ValueError as error:
            raise ProtocolError("the phone's key isn't a point on P-256") from error
        return derive_keys(shared, self.client_init, self.server_init)


class Channel:
    """The encrypted layer: each frame in a DeviceToDeviceMessage with its sequence number, that in
    AES-256-CBC (random IV, PKCS#7), in a SecureMessage signed with HMAC-SHA256. Each side numbers
    what it sends from 1; anything out of turn, or signed wrong, ends the connection."""

    def __init__(self, keys: Keys):
        self.keys = keys
        self.sent = 0
        self.received = 0

    def seal(self, frame: bytes) -> bytes:
        c = _crypto()
        self.sent += 1
        plain = message((1, frame), (2, self.sent))
        padder = c.padding.PKCS7(128).padder()
        plain = padder.update(plain) + padder.finalize()
        iv = os.urandom(16)
        encryptor = c.Cipher(c.algorithms.AES(self.keys.encrypt), c.modes.CBC(iv)).encryptor()
        body = encryptor.update(plain) + encryptor.finalize()
        header = message((1, HMAC_SHA256), (2, AES_256_CBC), (5, iv),
                         (6, message((1, DEVICE_TO_DEVICE_MESSAGE), (2, 1))))
        signed = message((1, header), (2, body))
        return message((1, signed), (2, hmac.new(self.keys.send_hmac, signed, hashlib.sha256).digest()))

    def open(self, raw: bytes) -> bytes:
        c = _crypto()
        outer = Fields(raw)
        signed = outer.data(1)
        if not hmac.compare_digest(hmac.new(self.keys.receive_hmac, signed, hashlib.sha256).digest(), outer.data(2)):
            raise ProtocolError("a message signed with the wrong key")
        inner = Fields(signed)
        header, body = inner.message(1) or EMPTY, inner.data(2)
        iv = header.data(5)
        if len(iv) != 16 or not body or len(body) % 16:
            raise ProtocolError("an encrypted message of the wrong shape")
        decryptor = c.Cipher(c.algorithms.AES(self.keys.decrypt), c.modes.CBC(iv)).decryptor()
        unpadder = c.padding.PKCS7(128).unpadder()
        try:
            plain = unpadder.update(decryptor.update(body) + decryptor.finalize()) + unpadder.finalize()
        except ValueError as error:
            raise ProtocolError("an encrypted message that doesn't decrypt") from error
        inside = Fields(plain)
        self.received += 1
        if inside.number(2) != self.received:
            raise ProtocolError(f"message number {inside.number(2)}, expected {self.received}")
        return inside.data(1)


# ---- Frames ---------------------------------------------------------------------------------

def offline(kind: int, number: int | None = None, part: bytes | None = None) -> bytes:
    """A Nearby Connections OfflineFrame (version 1) of `kind`, with its part in V1Frame's field
    `number`."""
    inner = message((1, kind), (number, part)) if number else message((1, kind))
    return message((1, V1), (2, inner))


def connection_response() -> bytes:
    """Accepted (both the old `status` 0 and the newer `response`), from Linux."""
    return offline(CONNECTION_RESPONSE, 3, message((1, 0), (3, CONNECTION_ACCEPTED), (4, message((1, LINUX)))))


def keep_alive(ack: bool) -> bytes:
    return offline(KEEP_ALIVE, 6, message((1, ack)))


def disconnection() -> bytes:
    return offline(DISCONNECTION, 7, b"")


def bytes_payload(payload_id: int, data: bytes) -> list[bytes]:
    """A message as a "bytes" payload: one chunk with all of it, then an empty one flagged last
    (as Android and NearDrop send them)."""
    header = message((1, payload_id), (2, BYTES), (3, len(data)), (4, False))
    return [offline(PAYLOAD_TRANSFER, 4, message((1, DATA), (2, header), (3, message((1, 0), (2, 0), (3, data))))),
            offline(PAYLOAD_TRANSFER, 4, message((1, DATA), (2, header), (3, message((1, LAST_CHUNK), (2, len(data))))))]


def sharing(kind: int, number: int, part: bytes) -> bytes:
    """One of Quick Share's own frames (version 1)."""
    return message((1, V1), (2, message((1, kind), (number, part))))


def paired_key_encryption() -> bytes:
    """Random, as NearDrop sends it: what's real here needs Google's account certificates."""
    return sharing(PAIRED_KEY_ENCRYPTION, 4, message((1, os.urandom(72)), (2, os.urandom(6))))


def paired_key_result() -> bytes:
    return sharing(PAIRED_KEY_RESULT, 5, message((1, UNABLE)))


def response(status: int) -> bytes:
    return sharing(RESPONSE, 3, message((1, status)))


def payload_id() -> int:
    return secrets.randbits(63)


# ---- The offer ------------------------------------------------------------------------------

@dataclass
class Offer:
    """A phone asking to send: who, and what (files as (name, size, MIME type), or a text or
    link), and the code its screen shows. Answered once, from any thread: the first answer wins
    (and one the phone no longer waits for changes nothing). For a text share, `text` is first
    the phone's preview, then, once it came, the whole text."""

    sender: str
    files: list[tuple[str, int, str]]
    text: str | None = None
    pin: str | None = None
    _answer: bool | None = field(default=None, init=False, repr=False, compare=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _wake: Callable[[], None] | None = field(default=None, init=False, repr=False, compare=False)

    def accept(self) -> None:
        self._give(True)

    def decline(self) -> None:
        self._give(False)

    def _give(self, yes: bool):
        with self._lock:
            if self._answer is not None:
                return
            self._answer = yes
        if self._wake:
            self._wake()

    def _settle(self, otherwise: bool) -> bool:
        """The answer, or `otherwise` (which then stands for good)."""
        with self._lock:
            if self._answer is None:
                self._answer = otherwise
            return self._answer

    def _expire(self) -> bool:
        """No answer in time: a no from now on. Whether it was this that settled it (an answer
        that came just before still counts)."""
        with self._lock:
            if self._answer is not None:
                return False
            self._answer = False
            return True


# ---- Announcing on the network and over Bluetooth -----------------------------------------

class Announcer(Protocol):
    """Something that tells phones about this computer. `needed`: start() fails without it."""

    needed: bool

    def announce(self, port: int, endpoint_id: bytes, name: str) -> str | None: ...

    def withdraw(self) -> None: ...


def avahi_service(port: int, endpoint_id: bytes, name: str, salt: bytes | None = None) -> GLib.Variant:
    """EntryGroup.AddService's arguments for the Quick Share service on `port`."""
    return GLib.Variant("(iiussssqaay)", (ANY_INTERFACE, IPV4, 0, instance_name(endpoint_id), SERVICE_TYPE, "", "",
                                          port, [txt_record(name, salt)]))


class Avahi:
    """The service announced on the local network by the system's Avahi daemon (over D-Bus):
    EntryGroupNew, AddService, Commit; Free takes it back (Avahi also does when Handset ends)."""

    needed = True

    def __init__(self):
        self.bus: Gio.DBusConnection | None = None
        self.group: str | None = None

    def announce(self, port: int, endpoint_id: bytes, name: str) -> str | None:
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
            reply = self.bus.call_sync(AVAHI, "/", "org.freedesktop.Avahi.Server", "EntryGroupNew", None,
                                       GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, 5000, None)
            self.group = reply.unpack()[0]
            self.bus.call_sync(AVAHI, self.group, AVAHI_GROUP, "AddService", avahi_service(port, endpoint_id, name),
                               None, Gio.DBusCallFlags.NONE, 5000, None)
            self.bus.call_sync(AVAHI, self.group, AVAHI_GROUP, "Commit", None, None, Gio.DBusCallFlags.NONE, 5000,
                               None)
        except GLib.Error as error:
            debug("Quick Share: Avahi:", error.message)
            self.withdraw()
            return "Avahi isn't answering, so phones can't find this computer on the network"
        debug("Quick Share: announced as", instance_name(endpoint_id), "on port", port)
        return None

    def withdraw(self):
        if self.bus and self.group:
            self.bus.call(AVAHI, self.group, AVAHI_GROUP, "Free", None, None, Gio.DBusCallFlags.NONE, 2000, None,
                          None, None)
        self.group = None


def advertisement_property(name: str) -> GLib.Variant | None:
    """The Bluetooth advertisement's properties, as BlueZ reads them: not connectable, carrying
    only Google's sharing service data."""
    return {"Type": GLib.Variant("s", "broadcast"),
            "ServiceData": GLib.Variant("a{sv}", {SHARING_UUID: GLib.Variant("ay", TRIGGER_DATA)})}.get(name)


class BluetoothTrigger:
    """A Bluetooth LE advertisement like the one a phone sends while it shares (rquickshare and
    pyquickshare send it when they share; NearDrop documents it): nearby Android devices that see
    it look around on their network. Not needed: without Bluetooth, the network announcement is
    what phones find. BlueZ reads its properties from us while it registers it, so the call is
    answered on the main loop."""

    needed = False

    def __init__(self):
        self.bus: Gio.DBusConnection | None = None
        self.adapter: str | None = None
        self.registration = 0

    def announce(self, port: int, endpoint_id: bytes, name: str) -> str | None:
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
            reply = self.bus.call_sync("org.bluez", "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects",
                                       None, GLib.VariantType("(a{oa{sa{sv}}})"), Gio.DBusCallFlags.NONE, 5000, None)
        except GLib.Error as error:
            return f"no Bluetooth to advertise with ({error.message})"
        self.adapter = next((path for path, interfaces in reply.unpack()[0].items()
                             if "org.bluez.LEAdvertisingManager1" in interfaces), None)
        if not self.adapter:
            return "no Bluetooth adapter that can advertise"
        info = Gio.DBusNodeInfo.new_for_xml(ADVERTISEMENT_XML).interfaces[0]
        try:
            self.registration = self.bus.register_object(ADVERTISEMENT_PATH, info, self._call, self._property, None)
        except GLib.Error as error:
            return f"couldn't offer the Bluetooth advertisement ({error.message})"
        self.bus.call("org.bluez", self.adapter, "org.bluez.LEAdvertisingManager1", "RegisterAdvertisement",
                      GLib.Variant("(oa{sv})", (ADVERTISEMENT_PATH, {})), None, Gio.DBusCallFlags.NONE, 10000, None,
                      self._registered, None)
        return None

    @staticmethod
    def _registered(bus, result, _data):
        try:
            bus.call_finish(result)
            debug("Quick Share: advertising over Bluetooth")
        except GLib.Error as error:
            debug("Quick Share: Bluetooth advertising:", error.message)

    @staticmethod
    def _call(_bus, _sender, _path, _interface, _method, _params, invocation):
        invocation.return_value(None)  # Release: BlueZ is done with it

    @staticmethod
    def _property(_bus, _sender, _path, _interface, name):
        return advertisement_property(name)

    def withdraw(self):
        if self.bus and self.registration:
            self.bus.call("org.bluez", self.adapter, "org.bluez.LEAdvertisingManager1", "UnregisterAdvertisement",
                          GLib.Variant("(o)", (ADVERTISEMENT_PATH,)), None, Gio.DBusCallFlags.NONE, 3000, None,
                          None, None)
            self.bus.unregister_object(self.registration)
            self.registration = 0


# ---- The receiver ---------------------------------------------------------------------------

def listen(address: str = "", port: int = 0) -> socket.socket:
    """A TCP socket listening on `port` (0: a free one), on every interface: IPv6 and IPv4 at once
    where the system has IPv6, else IPv4. With `address`, only there."""
    if address:
        ways = [(socket.AF_INET6 if ":" in address else socket.AF_INET, address)]
    else:
        ways = [(socket.AF_INET6, "::"), (socket.AF_INET, "0.0.0.0")]
    for family, host in ways:
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            if family == socket.AF_INET6 and not address:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.listen(4)
            return sock
        except OSError:
            if sock:
                sock.close()
            if (family, host) == ways[-1]:
                raise
    raise OSError("nowhere to listen")


class Receiver:
    """This computer as a Quick Share receiver, from start() to stop() (both on the main thread).
    A thread of its own accepts connections, and each phone's (one at a time; another meanwhile is
    turned away) runs on a thread of its own, where the callbacks come from:
    `on_offer(offer)` when a phone asks (declined if no answer comes within ANSWER_S), and
    `on_done(offer, paths, None)` once its files are saved ([] for a text, then whole in
    offer.text), or `on_done(offer, None, why)` when it was declined, cancelled or failed. Nothing
    is reported for a phone that went before it asked.

    `announcers` (Avahi and the Bluetooth advertisement unless given), `address` and `port` are
    for tests and for a firewall that needs a fixed port."""

    def __init__(self, name: str, folder: str,
                 on_offer: Callable[[Offer], None],
                 on_done: Callable[[Offer, list[str] | None, str | None], None],
                 *, announcers: list[Announcer] | None = None, address: str = "", port: int = 0):
        self.name, self.folder = name, folder
        self.on_offer, self.on_done = on_offer, on_done
        self.announcers = [Avahi(), BluetoothTrigger()] if announcers is None else announcers
        self.address = address
        self.wanted_port = port  # 0: a free one
        self.port = port  # after start(), the one it listens on
        self.announced: list[Announcer] = []
        self.listener: socket.socket | None = None
        self.wake: socket.socket | None = None  # writing to it ends the listening thread
        self.running = False
        self.lock = threading.Lock()
        self.transfer: _Transfer | None = None

    def start(self) -> str | None:
        """None once it listens and phones are told; else why not, in words."""
        if self.running:
            return None
        missing = crypto_missing()
        if missing:
            return missing
        try:
            os.makedirs(self.folder, exist_ok=True)
        except OSError as error:
            return f"can't save into {self.folder} ({error.strerror})"
        try:
            listener = listen(self.address, self.wanted_port)
        except OSError as error:
            return f"couldn't listen for phones ({error.strerror or error})"
        self.port = listener.getsockname()[1]
        endpoint_id = new_endpoint_id()
        for announcer in self.announcers:
            problem = announcer.announce(self.port, endpoint_id, self.name)
            if problem is None:
                self.announced.append(announcer)
            elif announcer.needed:
                self._withdraw()
                listener.close()
                return problem
            else:
                debug("Quick Share:", problem)
        stopper, self.wake = socket.socketpair()
        # Watched from here, before stop() can close the listener under its thread.
        selector = selectors.DefaultSelector()
        selector.register(listener, selectors.EVENT_READ, "phone")
        selector.register(stopper, selectors.EVENT_READ, "stop")
        self.listener = listener
        self.running = True
        threading.Thread(target=self._listen, args=(selector, listener, stopper, self.wake),
                         name="handset-quickshare-listen", daemon=True).start()
        debug("Quick Share: listening on port", self.port, "as", endpoint_id.decode())
        return None

    def stop(self) -> None:
        """Phones told it's gone, the listening closed, a transfer under way ended (its on_done says
        "stopped"). Quick; again changes nothing."""
        if not self.running:
            return
        self.running = False
        self._withdraw()
        try:
            self.wake.send(b"x")
        except OSError:
            pass
        self.listener.close()  # the port is free at once (its thread closes the rest)
        self.listener = None
        with self.lock:
            transfer = self.transfer
        if transfer:
            transfer.stop()

    def _withdraw(self):
        for announcer in self.announced:
            try:
                announcer.withdraw()
            except GLib.Error as error:
                debug("Quick Share: withdrawing:", error.message)
        self.announced = []

    def _listen(self, selector: selectors.BaseSelector, listener: socket.socket, stopper: socket.socket,
                wake: socket.socket):
        try:
            while True:
                if any(key.data == "stop" for key, _mask in selector.select()):
                    return
                try:
                    sock, address = listener.accept()
                except OSError:
                    continue
                where = str(address[0]).removeprefix("::ffff:")
                with self.lock:  # stop() reads self.transfer under it too, after `running` went false
                    busy = self.transfer is not None or not self.running
                    if not busy:
                        self.transfer = _Transfer(self, sock, where)
                        transfer = self.transfer
                if busy:
                    debug("Quick Share: busy with another phone (or stopping); turned away", where)
                    sock.close()
                    continue
                threading.Thread(target=self._serve, args=(transfer,), name="handset-quickshare-transfer",
                                 daemon=True).start()
        finally:
            selector.close()
            for sock in (listener, stopper, wake):
                sock.close()

    def _serve(self, transfer: _Transfer):
        try:
            transfer.run()
        finally:
            with self.lock:
                if self.transfer is transfer:
                    self.transfer = None

    def _report(self, offer: Offer, paths: list[str] | None, why: str | None):
        debug("Quick Share: done:", paths if paths is not None else why)
        try:
            self.on_done(offer, paths, why)
        except Exception:
            debug("Quick Share: on_done failed:", traceback.format_exc())


class _Over(Exception):
    """The connection's end, for a reason in words (declined, cancelled, gone…)."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


@dataclass
class _Incoming:
    """A file the phone said it would send, as it comes."""

    name: str
    size: int
    mime: str
    part: str | None = None  # its part file, once it began
    handle: BinaryIO | None = None
    received: int = 0
    whole: bool = False


class _Transfer:
    """One phone's connection, on its own thread: the handshake, the question, what it sends."""

    def __init__(self, receiver: Receiver, sock: socket.socket, address: str):
        self.receiver = receiver
        self.folder = receiver.folder
        self.sock = sock
        self.address = address
        self.waker, self.wakeup = socket.socketpair()  # stop() and the person's answer wake the thread
        self.selector = selectors.DefaultSelector()
        self.inbox = bytearray()
        self.heard = self.said = time.monotonic()
        self.silent_s, self.keep_alive_s = SILENT_S, KEEP_ALIVE_S
        self.sender = "Nearby device"
        self.pin: str | None = None
        self.channel: Channel | None = None
        self.answered_paired_key = False
        self.offer: Offer | None = None
        self.answer_by = 0.0
        self.accepted = False
        self.files: dict[int, _Incoming] = {}
        self.text_id: int | None = None
        self.messages: dict[int, bytearray] = {}  # "bytes" payloads coming in, by id
        self.result: list[str] | None = None
        self.stopping = False

    def stop(self):
        self.stopping = True
        self._wake()

    def _wake(self):
        try:
            self.waker.send(b"x")
        except OSError:
            pass

    def run(self):
        paths, why = None, None
        try:
            self.sock.settimeout(SEND_S)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.selector.register(self.sock, selectors.EVENT_READ, "phone")
            self.selector.register(self.wakeup, selectors.EVENT_READ, "wake")
            debug("Quick Share: a connection from", self.address)
            self._handshake()
            self._send_sharing(paired_key_encryption())
            while self.result is None:
                frame = self._next_frame()
                if frame is not None:
                    self._take(frame)
                if self.result is None:
                    self._tick()
            paths = self.result
            self._try_send(disconnection())
        except _Over as over:
            why = over.why
        except Refused as refused:
            debug("Quick Share: UKEY2 refused:", refused)
            self._try_send(alert(refused.alert, str(refused)))
            why = "the phone's handshake was refused"
        except ProtocolError as error:
            debug("Quick Share: protocol:", error)
            why = "the phone sent something unexpected"
        except OSError as error:
            debug("Quick Share: connection:", error)
            why = "the connection broke"
        except Exception:
            debug("Quick Share: failed:", traceback.format_exc())
            why = "something went wrong here"
        finally:
            if why is not None:
                self._discard_parts()
                if self.channel:
                    self._try_send(disconnection())
                if self.offer:
                    self.offer._settle(False)
            self._close()
        if self.offer:
            self.receiver._report(self.offer, paths, why)

    # -- frames in and out

    def _next_frame(self) -> bytes | None:
        """The next whole frame; None when nothing came within a tick, or something woke the thread
        (so the caller looks at the clock, the answer and stop())."""
        frame = self._whole_frame()
        if frame is not None:
            return frame
        for key, _mask in self.selector.select(TICK_S):
            if key.data == "wake":
                try:
                    self.wakeup.recv(64)
                except OSError:
                    pass
            else:
                data = self.sock.recv(RECEIVE_BYTES)
                if not data:
                    raise _Over("the connection was lost")
                self.inbox += data
                self.heard = time.monotonic()
        return self._whole_frame()

    def _whole_frame(self) -> bytes | None:
        if len(self.inbox) < 4:
            return None
        length = int.from_bytes(self.inbox[:4], "big")
        if length > MAX_FRAME:
            raise ProtocolError(f"a frame of {length} bytes")
        if len(self.inbox) < 4 + length:
            return None
        frame = bytes(self.inbox[4:4 + length])
        del self.inbox[:4 + length]
        return frame

    def _plain_frame(self) -> bytes:
        """The next frame of the handshake, waiting for it (and minding stop() and silence)."""
        while True:
            frame = self._next_frame()
            if frame is not None:
                return frame
            self._tick()

    def _send_raw(self, data: bytes):
        self.sock.sendall(len(data).to_bytes(4, "big") + data)
        self.said = time.monotonic()

    def _send(self, frame: bytes):
        """An OfflineFrame, encrypted once the handshake is done."""
        self._send_raw(self.channel.seal(frame) if self.channel else frame)

    def _try_send(self, frame: bytes):
        try:
            self._send(frame) if self.channel else self._send_raw(frame)
        except OSError:
            pass

    def _send_sharing(self, frame: bytes):
        for part in bytes_payload(payload_id(), frame):
            self._send(part)

    def _close(self):
        """Closed after the phone had a moment to read the last frames: closing with its data still
        unread would reset the connection, and could lose them."""
        try:
            self.sock.shutdown(socket.SHUT_WR)
            end = time.monotonic() + LINGER_S
            self.sock.settimeout(LINGER_S)
            while time.monotonic() < end and self.sock.recv(RECEIVE_BYTES):
                pass
        except OSError:
            pass
        self.selector.close()
        for sock in (self.sock, self.waker, self.wakeup):
            sock.close()

    def _tick(self):
        """Between frames: stop(), a silent phone, the person's answer or its lateness, keep-alives."""
        now = time.monotonic()
        if self.stopping:
            raise _Over("stopped")
        if now - self.heard > self.silent_s:
            raise _Over("the phone stopped answering")
        if self.offer and not self.accepted:
            late = self.offer._answer is None and now > self.answer_by and self.offer._expire()
            answer = False if late else self.offer._answer
            if answer is True:
                self._accept()
            elif answer is False:
                self._send_sharing(response(TIMED_OUT if late else REJECT))
                raise _Over("not answered in time" if late else "declined")
        if self.channel and now - self.said >= self.keep_alive_s:
            self._send(keep_alive(False))

    # -- the handshake, in plain text

    def _handshake(self):
        request = Fields(self._plain_frame())
        v1 = request.message(2) or EMPTY
        if v1.number(1) != CONNECTION_REQUEST:
            raise ProtocolError("the connection didn't begin with a connection request")
        asked = v1.message(2) or EMPTY
        self.sender = sender_name(asked.data(6), asked.data(2))
        if asked.number(8) > 0:  # the phone's keep-alive interval
            self.keep_alive_s = min(max(asked.number(8) / 1000, 1.0), KEEP_ALIVE_S)
        debug("Quick Share: a connection request from", self.sender)
        ukey2 = Ukey2Server()
        self._send_raw(ukey2.answer(self._plain_frame()))
        keys = ukey2.finish(self._plain_frame())
        self.pin = pin_code(keys.auth)
        v1 = Fields(self._plain_frame()).message(2) or EMPTY
        while v1.number(1) == KEEP_ALIVE:  # one may come first, in plain text
            v1 = Fields(self._plain_frame()).message(2) or EMPTY
        if v1.number(1) != CONNECTION_RESPONSE:
            raise ProtocolError("no connection response after UKEY2")
        if (v1.message(3) or EMPTY).number(3, CONNECTION_ACCEPTED) != CONNECTION_ACCEPTED:
            raise _Over("the phone didn't go on")
        self._send_raw(connection_response())
        self.channel = Channel(keys)
        debug("Quick Share: connected; the code is", self.pin)

    # -- encrypted frames

    def _take(self, raw: bytes):
        frame = Fields(self.channel.open(raw))
        v1 = frame.message(2) or EMPTY
        kind = v1.number(1)
        if kind == KEEP_ALIVE:
            if not (v1.message(6) or EMPTY).flag(1):
                self._send(keep_alive(True))
        elif kind == DISCONNECTION:
            raise _Over("the phone cancelled")
        elif kind == PAYLOAD_TRANSFER:
            self._payload(v1.message(4) or EMPTY)
        else:
            debug("Quick Share: ignored a frame of type", kind)

    def _payload(self, transfer: Fields):
        header, chunk = transfer.message(2) or EMPTY, transfer.message(3) or EMPTY
        number = header.number(1)
        packet = transfer.number(1, DATA)
        if packet == CONTROL:
            event = (transfer.message(4) or EMPTY).number(1)
            if event in (PAYLOAD_ERROR, PAYLOAD_CANCELED) and (number in self.files or number == self.text_id):
                raise _Over("the phone cancelled")
            return
        if packet != DATA:
            return
        if header.number(2) == FILE:
            self._file_chunk(number, chunk)
        elif header.number(2) == BYTES:
            self._message_chunk(number, header.number(3), chunk)
        else:
            raise ProtocolError(f"a payload of type {header.number(2)}")

    def _message_chunk(self, number: int, total: int, chunk: Fields):
        if total > MAX_MESSAGE:
            raise ProtocolError(f"a message of {total} bytes")
        buffer = self.messages.get(number)
        if buffer is None:
            if len(self.messages) >= MAX_MESSAGES:
                raise ProtocolError("too many messages at once")
            buffer = self.messages[number] = bytearray()
        body = chunk.data(3)
        if chunk.number(2) != len(buffer):
            raise ProtocolError("a message's pieces out of order")
        if len(buffer) + len(body) > MAX_MESSAGE:
            raise ProtocolError("a message longer than allowed")
        buffer += body
        if chunk.number(1) & LAST_CHUNK:
            del self.messages[number]
            if number == self.text_id and self.accepted:
                self.offer.text = bytes(buffer).decode("utf-8", "replace")
                self.result = []
            else:
                self._sharing_frame(bytes(buffer))

    def _sharing_frame(self, data: bytes):
        try:
            frame = Fields(data)
            v1 = frame.message(2)
            kind = v1.number(1) if v1 and frame.number(1) == V1 else None
        except ProtocolError:
            kind = None
        if kind is None:  # a preview, or something newer than this side knows
            debug("Quick Share: ignored a message that isn't a sharing frame")
        elif kind == PAIRED_KEY_ENCRYPTION:
            if not self.answered_paired_key:
                self.answered_paired_key = True
                self._send_sharing(paired_key_result())
        elif kind == PAIRED_KEY_RESULT:
            pass
        elif kind == INTRODUCTION:
            self._introduced(v1.message(2) or EMPTY)
        elif kind == CANCEL:
            raise _Over("the phone cancelled")
        else:
            debug("Quick Share: ignored a sharing frame of type", kind)

    def _introduced(self, introduction: Fields):
        """What the phone wants to send: offered to the person."""
        if self.offer:
            debug("Quick Share: ignored a second introduction")
            return
        files, texts = introduction.messages(1), introduction.messages(2)
        if files and len(files) <= MAX_FILES:
            for meta in files:
                number, size = meta.number(3), meta.number(4)
                if size < 0 or number in self.files:
                    raise ProtocolError("a file listed twice, or of a negative size")
                self.files[number] = _Incoming(safe_name(meta.text(1)), size,
                                               meta.text(5) or "application/octet-stream")
            offer = Offer(self.sender, [(one.name, one.size, one.mime) for one in self.files.values()], pin=self.pin)
        elif len(texts) == 1:
            self.text_id = texts[0].number(4)
            offer = Offer(self.sender, [], text=texts[0].text(2), pin=self.pin)
        else:
            debug("Quick Share: an introduction with nothing this side takes (Wi-Fi networks, apps…)")
            self._send_sharing(response(UNSUPPORTED))
            raise _Over("unsupported")
        offer._wake = self._wake
        self.offer = offer
        self.answer_by = time.monotonic() + ANSWER_S
        debug("Quick Share: offered", offer)
        try:
            self.receiver.on_offer(offer)
        except Exception:
            debug("Quick Share: on_offer failed:", traceback.format_exc())
            offer._settle(False)

    def _accept(self):
        if self.files:
            needed = sum(one.size for one in self.files.values())
            try:
                free = shutil.disk_usage(self.folder).free
            except OSError:
                free = needed + SPARE_BYTES
            if needed + SPARE_BYTES > free:
                self._send_sharing(response(NOT_ENOUGH_SPACE))
                raise _Over(f"not enough space in {self.folder}")
        self._send_sharing(response(ACCEPT))
        self.accepted = True
        debug("Quick Share: accepted")

    def _file_chunk(self, number: int, chunk: Fields):
        incoming = self.files.get(number)
        if not self.accepted or incoming is None:
            raise ProtocolError("a file that wasn't asked for")
        if incoming.whole:
            raise ProtocolError("more of a file that was whole")
        body = chunk.data(3)
        if chunk.number(2) != incoming.received:
            raise ProtocolError("a file's pieces out of order")
        if incoming.received + len(body) > incoming.size:
            raise ProtocolError("a file longer than the phone said")
        try:
            if incoming.handle is None and incoming.part is None:
                incoming.part, incoming.handle = self._open_part(incoming.name)
            if body:
                incoming.handle.write(body)
                incoming.received += len(body)
            if chunk.number(1) & LAST_CHUNK:
                if incoming.received != incoming.size:
                    raise ProtocolError("a file shorter than the phone said")
                incoming.handle.close()
                incoming.handle, incoming.whole = None, True
                if all(one.whole for one in self.files.values()):
                    saved = []
                    for one in self.files.values():
                        saved.append(claim(one.part, self.folder, one.name))
                        one.part = None
                    self.result = saved
        except OSError as error:
            raise _Over(f"couldn't save into {self.folder} ({error.strerror or error})") from error

    def _open_part(self, name: str) -> tuple[str, BinaryIO]:
        """A new part file for `name` (never over anything there)."""
        for _ in range(1000):
            part = os.path.join(self.folder, free_name(self.folder, name + ".part"))
            try:
                return part, open(part, "xb")
            except FileExistsError:
                continue
        raise OSError(f"no free name for {name}.part")

    def _discard_parts(self):
        for incoming in self.files.values():
            if incoming.handle:
                incoming.handle.close()
                incoming.handle = None
            if incoming.part:
                try:
                    os.unlink(incoming.part)
                except OSError:
                    pass
                incoming.part = None
