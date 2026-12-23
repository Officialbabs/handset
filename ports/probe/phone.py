"""The tests' fake phone (tests/fakeadb.py), its screen a recording played back at its own speed
instead of one encoded as it goes: the same stream on every system, and no encoder to install."""

import os
import socket
import struct
import sys
import threading
import time

if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from handset import sps  # noqa: E402
from tests import fakeadb  # noqa: E402

live = fakeadb.scrcpy
CONFIG = 1 << 62  # the flag on a packet that's the stream's headers alone


def packets(path):
    with open(path, "rb") as file:
        while len(head := file.read(12)) == 12:
            flags, size = struct.unpack(">QI", head)
            data = file.read(size)
            headers, picture = sps.parted(data)
            if headers and picture and len(headers) > 16:  # as a phone's encoder gives them: apart
                yield CONFIG, headers
                data = picture
            yield flags, data


def scrcpy(command):
    options = dict(word.split("=", 1) for word in command.split()[4:] if "=" in word)
    if options.get("list_apps") == "true" or options.get("video") == "false":
        return live(command)
    recorded = list(packets(os.environ["PROBE_VIDEO"]))
    with open(os.path.join(fakeadb.HERE, f"forward_{options['scid']}")) as file:
        server = socket.create_server(("127.0.0.1", int(file.read())))
    video, _ = server.accept()
    video.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    video.sendall(b"\0" + struct.pack(">I", 0x68323634))
    if options.get("control") == "false":  # its camera, as a webcam
        control = None
    else:
        control, _ = server.accept()

    def listen():
        with open(os.path.join(fakeadb.HERE, "control.bin"), "ab") as file:
            while data := control.recv(4096):
                file.write(data)
                file.flush()

    if control:
        threading.Thread(target=listen, daemon=True).start()
    if "new_display" in options:
        print(f"[server] INFO: New display: 1080x2400/425 (id={fakeadb.new_display()})", flush=True)
    video.sendall(struct.pack(">III", 0x80000000, *fakeadb.NATURAL))
    due = began = time.monotonic()
    sent = pairs = 0
    last = 0.0
    try:
        while True:
            for flags, data in recorded:
                now, before = time.monotonic(), last
                video.sendall(struct.pack(">QI", flags, len(data)) + data)
                if flags == CONFIG:
                    continue
                due += 1 / 60
                sent, last = sent + 1, now
                pairs += now - before < 0.004
                if sent % 60 == 0:
                    with open(os.path.join(fakeadb.HERE, "phone-sent.txt"), "w") as file:
                        file.write(f"{sent / (time.monotonic() - began):.1f} a second, {100 * pairs // sent}% right after another")
                time.sleep(max(0, due - time.monotonic()))
    except OSError:
        return 0


fakeadb.scrcpy = scrcpy

if __name__ == "__main__":
    sys.stdout.reconfigure(newline="\n")  # as a phone's shell ends its lines, on Windows too
    sys.exit(fakeadb.main(sys.argv[1:]))
