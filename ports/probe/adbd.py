"""The fake phone as a real adb sees one: what adb talks to on a phone (adbd), over TCP, its answers
phone.py's. So Google's own adb can be tried with Handset where there's no phone.

    python adbd.py PORT         then: adb connect 127.0.0.1:PORT

It speaks adb's protocol as Android's docs have it (protocol.txt, SYNC.TXT, shell_protocol.h), with
no keys asked for, and listens on this computer alone."""

import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION, MOST = 0x01000001, 256 * 1024
BANNER = b"device::ro.product.name=panther;ro.product.model=Pixel 7;ro.product.device=panther;features=shell_v2,cmd"
STDIN, STDOUT, STDERR, EXIT, CLOSE_STDIN = range(5)


def folder(*names):
    return os.path.join(os.environ["FAKEADB_DIR"], *names)


def exactly(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError
        data += chunk
    return data


class Stream:
    """One service adb opened: bytes both ways, a piece at a time, each acknowledged."""

    def __init__(self, link, number, other):
        self.link, self.number, self.other = link, number, other
        self.ready = threading.Event()
        self.ready.set()
        self.closed = False
        self.sending = threading.Lock()
        self.came, self.news = b"", threading.Condition()
        self.pieces, self.bytes, self.waited, self.sent_at = 0, 0, 0.0, None

    def write(self, data):
        with self.sending:
            for at in range(0, len(data), MOST):
                self.ready.wait()
                if self.closed:
                    raise ConnectionError
                self.ready.clear()
                self.pieces, self.bytes, self.sent_at = self.pieces + 1, self.bytes + len(data), time.monotonic()
                self.link.send(b"WRTE", self.number, self.other, data[at:at + MOST])

    def take(self, data):
        with self.news:
            self.came += data
            self.news.notify_all()

    def read(self, count=0):
        """Exactly `count` bytes, or (0) whatever's there; b"" once adb closed it."""
        with self.news:
            while not self.closed and (len(self.came) < count if count else not self.came):
                self.news.wait()
            if count and len(self.came) < count:
                raise ConnectionError
            count = count or len(self.came)
            data, self.came = self.came[:count], self.came[count:]
            return data

    def close(self, told=True):
        with self.news:
            if self.closed:
                return
            self.closed = True
            self.news.notify_all()
        self.ready.set()
        if told:
            self.link.send(b"CLSE", self.number, self.other)


class Link:
    """adb's one connection, and the services open on it."""

    def __init__(self, sock):
        self.sock = sock
        self.streams = {}
        self.writing = threading.Lock()

    def send(self, command, one, two, data=b""):
        number = struct.unpack("<I", command)[0]
        with self.writing:
            self.sock.sendall(struct.pack("<6I", number, one, two, len(data), sum(data) & 0xFFFFFFFF,
                                          number ^ 0xFFFFFFFF) + data)

    def run(self):
        count = 0
        while True:
            command, one, two, size, _sum, _magic = struct.unpack("<6I", exactly(self.sock, 24))
            command, data = struct.pack("<I", command), exactly(self.sock, size)
            stream = self.streams.get(two)
            if command == b"CNXN":
                self.send(b"CNXN", VERSION, MOST, BANNER)
            elif command == b"OPEN":
                count += 1
                stream = self.streams[count] = Stream(self, count, one)
                threading.Thread(target=self.serve, args=(stream, data.rstrip(b"\0").decode()), daemon=True).start()
            elif command == b"OKAY" and stream:
                if stream.sent_at:
                    stream.waited += time.monotonic() - stream.sent_at
                stream.ready.set()
            elif command == b"WRTE" and stream:
                stream.take(data)
                self.send(b"OKAY", stream.number, stream.other)
            elif command == b"CLSE" and stream:
                stream.close()
                self.streams.pop(two, None)

    def serve(self, stream, service):
        kind, _, what = service.partition(":")
        name = kind.split(",")[0]
        try:
            if name == "localabstract":
                abstract(stream, what)
                return
            serving = {"shell": lambda: shell(stream, what, "v2" in kind.split(",")), "exec": lambda: shell(stream, what, False, "exec-out"),
                       "sync": lambda: sync(stream)}.get(name)
            if not serving:
                print("no service for", service, flush=True)
                stream.close()
                return
            self.send(b"OKAY", stream.number, stream.other)
            serving()
        except (ConnectionError, OSError):
            pass
        stream.close()


def shell(stream, command, framed, how="shell"):
    """A command on the phone: phone.py's answer to it."""
    if "com.genymobile.scrcpy.Server" in command and "scid=" in command:
        with socket.socket() as free:  # where its abstract socket is, on this computer
            free.bind(("127.0.0.1", 0))
            with open(folder("forward_" + re.search(r"scid=(\w+)", command)[1]), "w") as file:
                file.write(str(free.getsockname()[1]))
    args = ["shell", "-T", "uinput", "-"] if command == "uinput -" else [how, command]
    phone = subprocess.Popen([sys.executable, os.path.join(HERE, "phone.py"), *args], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def listen():
        try:
            while True:
                if framed:
                    kind, size = struct.unpack("<BI", stream.read(5))
                    data = stream.read(size) if size else b""
                    if kind == CLOSE_STDIN:
                        phone.stdin.close()
                        continue
                    if kind != STDIN:
                        continue
                else:
                    data = stream.read()
                    if not data:
                        break
                phone.stdin.write(data)
                phone.stdin.flush()
        except (ConnectionError, OSError, ValueError):
            pass
        phone.kill()  # adb left

    def pour(pipe, kind):
        try:
            while data := pipe.read1(65536):
                stream.write(struct.pack("<BI", kind, len(data)) + data if framed else data)
        except (ConnectionError, OSError):
            pass

    threading.Thread(target=listen, daemon=True).start()
    pours = [threading.Thread(target=pour, args=at, daemon=True) for at in ((phone.stdout, STDOUT), (phone.stderr, STDERR))]
    for thread in pours:
        thread.start()
    for thread in pours:
        thread.join()
    code = phone.wait()
    if framed:
        stream.write(struct.pack("<BIB", EXIT, 1, code & 0xFF))


def abstract(stream, name):
    """`adb forward`'s other end: the socket scrcpy's server listens on, once it does."""
    try:
        with open(folder("forward_" + name.removeprefix("scrcpy_"))) as file:
            sock = socket.create_connection(("127.0.0.1", int(file.read())), timeout=2)
    except (OSError, ValueError):
        stream.link.send(b"CLSE", 0, stream.other)
        return
    sock.settimeout(None)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    stream.link.send(b"OKAY", stream.number, stream.other)

    def listen():
        try:
            while data := stream.read():
                sock.sendall(data)
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    threading.Thread(target=listen, daemon=True).start()
    try:
        while data := sock.recv(65536):
            stream.write(data)
            if stream.pieces % 60 == 0:  # how long adb takes with each piece of the phone's screen
                with open(folder("adb-took.txt"), "w") as file:
                    file.write(f"{stream.waited / stream.pieces * 1000:.1f} ms a piece of {stream.bytes // stream.pieces} bytes")
    except (ConnectionError, OSError):
        pass
    sock.close()
    stream.close()


def sync(stream):
    """push and pull: the phone's files are FAKEADB_DIR/files/…, by their whole path there; its
    storage's where fakeadb.py lists them."""
    def place(path):
        if path.startswith("/sdcard"):
            return folder("sdcard", path.removeprefix("/sdcard").strip("/"))
        return folder("files", path.strip("/"))

    while True:
        kind, size = struct.unpack("<4sI", stream.read(8))
        said = stream.read(size).decode() if size and kind != b"DONE" else ""
        if kind == b"QUIT":
            return
        if kind == b"STAT":
            try:
                about = os.stat(place(said))
                stream.write(struct.pack("<4s3I", b"STAT", about.st_mode, about.st_size, int(about.st_mtime)))
            except OSError:
                stream.write(struct.pack("<4s3I", b"STAT", 0, 0, 0))
        elif kind == b"SEND":
            path = place(said.rpartition(",")[0])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as file:
                while (piece := struct.unpack("<4sI", stream.read(8)))[0] == b"DATA":
                    file.write(stream.read(piece[1]) if piece[1] else b"")  # (an empty file has an empty piece)
            os.utime(path, (piece[1], piece[1]))
            stream.write(struct.pack("<4sI", b"OKAY", 0))
        elif kind == b"RECV":
            with open(place(said), "rb") as file:
                while data := file.read(65536):
                    stream.write(struct.pack("<4sI", b"DATA", len(data)) + data)
            stream.write(struct.pack("<4sI", b"DONE", 0))
        else:
            print("sync: no", kind, flush=True)
            return


def serve(port):
    server = socket.create_server(("127.0.0.1", port))

    def one(sock):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            Link(sock).run()
        except (ConnectionError, OSError):
            pass

    while True:
        threading.Thread(target=one, args=(server.accept()[0],), daemon=True).start()


if __name__ == "__main__":
    serve(int(sys.argv[1]))
