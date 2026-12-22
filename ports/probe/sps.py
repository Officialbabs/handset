"""What recordings' H.264 headers say of their pictures' order (handset/sps.py).

    python3 sps.py RECORDING...          what each recording says
    python3 sps.py --as-phones IN OUT    IN with the word taken out, as many phones' encoders leave it
"""

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from handset.sps import SPS, out_of_order, read, rewritten, saying, units  # noqa: E402,F401


def packets(path: str):
    with open(path, "rb") as file:
        while len(head := file.read(12)) == 12:
            flags, size = struct.unpack(">QI", head)
            yield flags, file.read(size)


def main(args):
    if args[0] == "--as-phones":
        with open(args[2], "wb") as out:
            for flags, data in packets(args[1]):
                data = rewritten(data, False)
                out.write(struct.pack(">QI", flags, len(data)) + data)
        args = args[2:]
    for path in args:
        _flags, first = next(packets(path))
        said = read(next(u for u in units(first) if u[0] & 31 == SPS))
        print(path, {k: v for k, v in said.items() if k not in ("bits",) and not k.endswith(" at")})


if __name__ == "__main__":
    main(sys.argv[1:])
