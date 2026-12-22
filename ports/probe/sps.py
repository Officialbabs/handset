"""What an H.264 stream says of its pictures' order (its SPS), and the same SPS saying outright that
no picture is ever out of order: without that word some decoders (macOS's through GStreamer,
Direct3D's) hold several pictures back in case one is.

    python3 sps.py RECORDING...          what each recording says
    python3 sps.py --as-phones IN OUT    IN with the word taken out, as many phones' encoders leave it
"""

import struct
import sys

HIGH = (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)


class Bits:
    def __init__(self, data: bytes):
        self.bits = "".join(f"{byte:08b}" for byte in data)
        self.at = 0

    def u(self, count: int) -> int:
        value = int(self.bits[self.at:self.at + count] or "0", 2)
        self.at += count
        return value

    def ue(self) -> int:
        zeros = 0
        while self.bits[self.at + zeros] == "0":
            zeros += 1
        self.at += zeros
        return self.u(zeros + 1) - 1

    def se(self) -> int:
        value = self.ue()
        return (value + 1) // 2 if value % 2 else -(value // 2)


def ue_bits(value: int) -> str:
    text = f"{value + 1:b}"
    return "0" * (len(text) - 1) + text


def unescaped(nal: bytes) -> bytes:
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
    """An SPS (its NAL unit, header byte and all): what it says, and where its VUI is."""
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
    said["reorder"] = None  # what bitstream_restriction says, when it's there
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
    """The SPS with bitstream_restriction saying no picture is reordered; or (False) with none."""
    said = read(nal)
    word = "11" + ue_bits(2) + ue_bits(1) + ue_bits(16) * 2 + ue_bits(0) + ue_bits(max(1, said["references"])) \
        if in_order else "0"
    if "restriction at" in said:
        kept = said["bits"][:said["restriction at"]] + word
    elif in_order:  # no VUI: one with nothing else in it
        kept = said["bits"][:said["vui at"]] + "1" + "0" * 8 + word
    else:
        return nal
    kept += "1"
    kept += "0" * (-len(kept) % 8)
    return nal[:1] + escaped(int(kept, 2).to_bytes(len(kept) // 8, "big"))


def units(data: bytes) -> list[bytes]:
    """The NAL units of an Annex B packet."""
    return [unit.rstrip(b"\0") if i else unit for i, unit in enumerate(data.replace(b"\0\0\0\1", b"\0\0\1").split(b"\0\0\1"))
            if unit]


def packets(path: str):
    with open(path, "rb") as file:
        while len(head := file.read(12)) == 12:
            flags, size = struct.unpack(">QI", head)
            yield flags, file.read(size)


def rewritten(data: bytes, in_order: bool) -> bytes:
    if not any(unit[0] & 31 == 7 for unit in units(data)):
        return data
    return b"".join(b"\0\0\0\1" + (saying(u, in_order) if u[0] & 31 == 7 else u) for u in units(data))


def main(args):
    if args[0] == "--as-phones":
        with open(args[2], "wb") as out:
            for flags, data in packets(args[1]):
                data = rewritten(data, False)
                out.write(struct.pack(">QI", flags, len(data)) + data)
        args = args[2:]
    for path in args:
        _flags, first = next(packets(path))
        said = read(next(u for u in units(first) if u[0] & 31 == 7))
        print(path, {k: v for k, v in said.items() if k not in ("bits",) and not k.endswith(" at")})


if __name__ == "__main__":
    main(sys.argv[1:])
