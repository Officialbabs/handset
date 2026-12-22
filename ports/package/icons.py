"""Handset's icon as macOS (.icns) and Windows (.ico) keep one: the drawing at each size, as PNGs in
their container.

    python icons.py FOLDER"""

import io
import os
import struct
import sys

import cairo
import gi

gi.require_version("Rsvg", "2.0")
from gi.repository import Rsvg  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SVG = os.path.join(ROOT, "data", "icons", "hicolor", "scalable", "apps", "io.github.Officialbabs.Handset.svg")
ICO = (16, 20, 24, 32, 40, 48, 64, 128, 256)
# What each size is called in an .icns file, those for dense screens too.
ICNS = {"icp4": 16, "icp5": 32, "icp6": 64, "ic07": 128, "ic08": 256, "ic09": 512, "ic10": 1024, "ic11": 32, "ic12": 64,
        "ic13": 256, "ic14": 512}


def picture(size: int) -> bytes:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    box = Rsvg.Rectangle()
    box.x = box.y = 0
    box.width = box.height = size
    Rsvg.Handle.new_from_file(SVG).render_document(cairo.Context(surface), box)
    data = io.BytesIO()
    surface.write_to_png(data)
    return data.getvalue()


def ico() -> bytes:
    pictures = [picture(size) for size in ICO]
    head, at = struct.pack("<3H", 0, 1, len(ICO)), 6 + 16 * len(ICO)
    for size, data in zip(ICO, pictures):
        head += struct.pack("<4B2H2I", size % 256, size % 256, 0, 0, 1, 32, len(data), at)
        at += len(data)
    return head + b"".join(pictures)


def icns() -> bytes:
    parts = b"".join(kind.encode() + struct.pack(">I", 8 + len(data)) + data
                     for kind, data in ((kind, picture(size)) for kind, size in ICNS.items()))
    return b"icns" + struct.pack(">I", 8 + len(parts)) + parts


if __name__ == "__main__":
    os.makedirs(sys.argv[1], exist_ok=True)
    for name, data in (("handset.ico", ico()), ("handset.icns", icns())):
        with open(os.path.join(sys.argv[1], name), "wb") as file:
            file.write(data)
