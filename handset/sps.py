"""What an H.264 stream says of its pictures' order (its SPS, the header that comes first), and the
same header saying outright that no picture is ever out of order. A phone's screen video never has
one, but many phones' encoders don't say so, and some decoders (macOS's, Direct3D's) then hold back
several pictures in case one is: a quarter of a second late (in_order()). Should a phone send one
all the same (out_of_order()), its header has to go as it came, or those pictures are lost."""

from __future__ import annotations

HIGH = (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)  # profiles with colour fields
SPS = 7  # its kind of NAL unit
HEADERS = (6, 7, 8, 9)  # the kinds with no picture in them


class Bits:
    def __init__(self, data: bytes):
        self.bits = "".join(f"{byte:08b}" for byte in data)
        self.at = 0

    def u(self, count: int) -> int:
        if self.at + count > len(self.bits):
            raise ValueError("an SPS cut short")
        value = int(self.bits[self.at:self.at + count] or "0", 2)
        self.at += count
        return value

    def ue(self) -> int:
        zeros = 0
        while not self.u(1):
            zeros += 1
        return (1 << zeros | self.u(zeros)) - 1 if zeros else 0

    def se(self) -> int:
        value = self.ue()
        return (value + 1) // 2 if value % 2 else -(value // 2)


def ue_bits(value: int) -> str:
    text = f"{value + 1:b}"
    return "0" * (len(text) - 1) + text


def unescaped(nal: bytes) -> bytes:
    """Without the 3s put in so a start code never shows inside a unit."""
    out, zeros = bytearray(), 0
    for byte in nal:
        if zeros >= 2 and byte == 3:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def escaped(nal: bytes) -> bytes:
    out, zeros = bytearray(), 0
    for byte in nal:
        if zeros >= 2 and byte <= 3:
            out.append(3)
            zeros = 0
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def read(nal: bytes) -> dict:
    """An SPS (its NAL unit, header byte and all): what it says, and where its last part (the VUI,
    whose end is the word on the pictures' order) starts. ValueError for one it can't follow."""
    b = Bits(unescaped(nal[1:]))
    said = {"profile": b.u(8), "constraints": b.u(8), "level": b.u(8)}
    b.ue()
    if said["profile"] in HIGH:
        if b.ue() == 3:
            b.u(1)
        b.ue(), b.ue(), b.u(1)
        if b.u(1):
            raise ValueError("an SPS with scaling lists")
    b.ue()
    said["order"] = b.ue()
    if said["order"] == 0:
        b.ue()
    elif said["order"] == 1:
        b.u(1), b.se(), b.se()
        for _ in range(b.ue()):
            b.se()
    said["references"] = b.ue()
    b.u(1), b.ue(), b.ue()
    if not b.u(1):
        b.u(1)
    b.u(1)
    if b.u(1):
        b.ue(), b.ue(), b.ue(), b.ue()
    said["vui at"] = b.at
    said["reorder"] = None  # how many pictures may be out of order, when it says
    if b.u(1):
        if b.u(1) and b.u(8) == 255:
            b.u(32)
        if b.u(1):
            b.u(1)
        if b.u(1):
            b.u(4)
            if b.u(1):
                b.u(24)
        if b.u(1):
            b.ue(), b.ue()
        if b.u(1):
            b.u(65)
        hrd = 0
        for _ in range(2):
            if b.u(1):
                hrd = 1
                count = b.ue() + 1
                b.u(8)
                for _ in range(count):
                    b.ue(), b.ue(), b.u(1)
                b.u(20)
        if hrd:
            b.u(1)
        b.u(1)
        said["restriction at"] = b.at
        if b.u(1):
            b.u(1)
            b.ue(), b.ue(), b.ue(), b.ue()
            said["reorder"] = b.ue()
            said["buffered"] = b.ue()
    said["bits"] = b.bits
    return said


def saying(nal: bytes, in_order: bool) -> bytes:
    """The SPS with its last word on the pictures' order: none is out of order; or (False) nothing."""
    said = read(nal)
    word = "11" + ue_bits(2) + ue_bits(1) + ue_bits(16) * 2 + ue_bits(0) + ue_bits(max(1, said["references"])) \
        if in_order else "0"
    if "restriction at" in said:
        kept = said["bits"][:said["restriction at"]] + word
    elif in_order:  # no last part: one with nothing else in it
        kept = said["bits"][:said["vui at"]] + "1" + "0" * 8 + word
    else:
        return nal
    kept += "1"
    kept += "0" * (-len(kept) % 8)
    return nal[:1] + escaped(int(kept, 2).to_bytes(len(kept) // 8, "big"))


def units(data: bytes) -> list[bytes]:
    """The NAL units of an Annex B packet."""
    return [unit.rstrip(b"\0") for unit in data.replace(b"\0\0\0\1", b"\0\0\1").split(b"\0\0\1") if unit.rstrip(b"\0")]


def out_of_order(data: bytes) -> bool:
    """Whether a packet's picture is of the kind (B) that's sent after one it's shown before."""
    at = data.find(b"\0\0\1")
    while at >= 0:
        if data[at + 3:at + 4] and data[at + 3] & 31 in (1, 5):
            slice_head = Bits(unescaped(data[at + 4:at + 20]))
            try:
                slice_head.ue()  # where in the picture it starts
                return slice_head.ue() % 5 == 1
            except ValueError:
                return False
        at = data.find(b"\0\0\1", at + 3)
    return False


def only_headers(data: bytes) -> bool:
    """Whether a packet has the stream's headers alone, no picture (scrcpy sends them so, first)."""
    return len(data) < 512 and all(unit[0] & 31 in HEADERS for unit in units(data))


def parted(data: bytes) -> tuple[bytes, bytes]:
    """A packet's headers and its picture, apart (as a phone's encoder gives them to scrcpy)."""
    apart = units(data)
    count = next((i for i, unit in enumerate(apart) if unit[0] & 31 not in HEADERS), len(apart))
    return tuple(b"".join(b"\0\0\0\1" + unit for unit in part) for part in (apart[:count], apart[count:]))


def rewritten(data: bytes, in_order: bool) -> bytes:
    """A packet with its SPS (if it has one) made to say so; any other packet as it is."""
    # The SPS comes first where there is one: the pictures themselves, most packets, are only glanced at.
    if not any(unit[0] & 31 == SPS for unit in units(data[:512])):
        return data
    return b"".join(b"\0\0\0\1" + (saying(unit, in_order) if unit[0] & 31 == SPS else unit) for unit in units(data))


def in_order(data: bytes) -> bytes:
    """A packet of a phone's screen video, its header saying no picture is out of order. One that
    can't be read goes as it came."""
    try:
        return rewritten(data, True)
    except ValueError:
        return data
