"""A phone's files as a folder on macOS and Windows, where there's no FUSE (phonefs.py): a WebDAV
server on this computer alone, over the same phonefs.Phone. macOS mounts it itself (mount_webdav,
MacFolder); on Windows handset-desk.exe shows it as a Cloud Files folder (win/src/cloud.rs,
WindowsFolder). Both have phonefs.FileSystem's start(), stop(), mountpoint and phone.

Kept as phonefs.py keeps: a folder's listing is used again a few seconds, a file is fetched whole
when first read and kept a day, one written is sent to the phone once all of it is here.

Only this computer's own file system is to use it: it listens on 127.0.0.1, every path starts
with a secret made anew each time, and a web page is turned away (an Origin, or another Host).
It also wants a password, made anew: the address shows in a Mac's list of mounts and of running
programs, which every account on it can read, so the password goes by neither.
The litter macOS leaves (._ files, .DS_Store…) stays here in memory, never on the phone."""

from __future__ import annotations

import base64
import hashlib
import hmac
import mimetypes
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote_to_bytes, urlsplit
from xml.sax.saxutils import escape

from . import phonefs
from .log import debug
from .phonefs import KEPT_FOR_S, LISTED_FOR_S, Entry, Phone, joined, parent_of

LIST_WITHIN_S = 35  # a little over what a phone's own listing gives up at
CHANGE_WITHIN_S = 70
STALLED_S = 60  # a file coming from the phone without a byte this long: the phone's gone
FETCH_WITHIN_S = 3600
FAILED_FOR_S = 1.5  # a folder that didn't list isn't asked again this soon
PIECE = 1 << 20
LITTER = {".ds_store", ".spotlight-v100", ".trashes", ".fseventsd", ".metadata_never_index"}
LITTER_EACH, LITTER_ALL = 4 << 20, 32 << 20
USER = "handset"
ALLOWED = "OPTIONS, GET, HEAD, PUT, DELETE, PROPFIND, PROPPATCH, MKCOL, MOVE, COPY, LOCK, UNLOCK"


def litter(name: str) -> bool:
    """A file macOS makes for itself, which the phone has no use for."""
    return name.startswith("._") or name.lower() in LITTER


class Refused(Exception):
    """A request's answer when it can't be done: an HTTP status."""

    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


class Fetch:
    """One file on its way from the phone into the cache."""

    def __init__(self, local: str):
        self.local = local
        self.done = threading.Event()
        self.ok = False


class Dav:
    """The server's side of one phone: what the requests do, apart from HTTP."""

    def __init__(self, phone: Phone, cache: str):
        self.phone = phone
        self.cache = cache
        # An Android phone's file comes from its start to its end (adb pull), so it can be passed on
        # as it arrives. An iPhone's may be made at its full size and filled in several places at
        # once: nothing of it can be read until it's all there.
        self.in_order = getattr(phone, "fetches_in_order", isinstance(phone, phonefs.Android))
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.listings: dict[str, tuple[float, dict[str, Entry]]] = {}
        self.failed: dict[str, tuple[float, int]] = {}
        self.listing_locks: dict[str, threading.Lock] = {}
        self.write_locks: dict[str, threading.Lock] = {}
        self.changes = 0  # so a listing begun before a change isn't kept after it
        self.fetches: dict[str, Fetch] = {}
        self.locks: dict[str, str] = {}  # path → the WebDAV lock's token
        self.began = time.time()
        # Litter, by path: its bytes, or None for a folder. Spotlight is told to leave the phone be.
        self.kept: dict[str, tuple[bytes | None, float]] = {"/.metadata_never_index": (b"", self.began)}

    # ---- Asking the phone -----------------------------------------------------------------------

    def ask(self, what, *args, within: float = CHANGE_WITHIN_S):
        """One of the phone's slow calls, not waited for past `within` or the server's end."""
        done, got = threading.Event(), []

        def run():
            try:
                got.append(what(*args))
            except Exception as error:  # noqa: BLE001 - a request gets an answer whatever it was
                debug("the phone's folder:", error)
            finally:
                done.set()

        if self.stopped.is_set():
            raise Refused(503)
        threading.Thread(target=run, daemon=True, name="phonedav-ask").start()
        deadline = time.monotonic() + within
        while not done.wait(0.05):
            if self.stopped.is_set() or time.monotonic() > deadline:
                raise Refused(503)
        if not got:
            raise Refused(502)
        return got[0]

    def forget(self, *paths: str):
        with self.lock:
            self.changes += 1
            for path in paths:
                self.failed.pop(path, None)
                self.failed.pop(parent_of(path), None)
                self.listings.pop(parent_of(path), None)
                for kept in [k for k in self.listings if k == path or k.startswith(path.rstrip("/") + "/")]:
                    del self.listings[kept]

    def listing(self, path: str) -> dict[str, Entry]:
        with self.lock:
            one = self.listing_locks.setdefault(path, threading.Lock())
        while not one.acquire(timeout=0.1):
            if self.stopped.is_set():
                raise Refused(503)
        try:
            kept = self.listings.get(path)
            if kept and time.monotonic() - kept[0] < LISTED_FOR_S:
                return kept[1]
            failed = self.failed.get(path)
            if failed and time.monotonic() - failed[0] < FAILED_FOR_S:
                raise Refused(failed[1])
            changes = self.changes
            try:
                listed = self.ask(self.phone.listing, path, within=LIST_WITHIN_S)
                if isinstance(listed, str):
                    debug("the phone's folder", path, ":", listed)
                    raise Refused(404 if "no such" in listed.lower() else 502)
            except Refused as refused:
                self.failed[path] = (time.monotonic(), refused.status)
                raise
            entries = {e.name: e for e in listed
                       if e.name not in ("", ".", "..") and "/" not in e.name and not litter(e.name)}
            with self.lock:
                if changes == self.changes:
                    self.listings[path] = (time.monotonic(), entries)
            return entries
        finally:
            one.release()

    @staticmethod
    def match(entries: dict[str, Entry], name: str) -> Entry | None:
        """The entry of that name; macOS may write a letter's accent otherwise than the phone."""
        if name in entries:
            return entries[name]
        wanted = unicodedata.normalize("NFC", name)
        return next((e for n, e in entries.items() if unicodedata.normalize("NFC", n) == wanted), None)

    def find(self, parts: list[str]) -> tuple[str, Entry | None]:
        """The phone's path for a request's, and what's there (None: nothing, but its folder is)."""
        if not parts:
            return "/", Entry("", True)
        folder = "/" + "/".join(parts[:-1])
        try:
            entries = self.listing(folder)
        except Refused as refused:
            if refused.status == 503 or folder == "/":
                raise
            folder, entry = self.find(parts[:-1])
            if entry is None or not entry.folder:
                raise Refused(404) from None
            entries = self.listing(folder)
        entry = self.match(entries, parts[-1])
        return joined(folder, entry.name if entry else parts[-1]), entry

    def there(self, parts: list[str]) -> tuple[str, Entry]:
        path, entry = self.find(parts)
        if entry is None:
            raise Refused(404)
        return path, entry

    def room_for(self, parts: list[str]) -> tuple[str, Entry | None]:
        """As find(), for something about to be made: its folder has to be there."""
        try:
            path, entry = self.find(parts)
            if len(parts) > 1 and not self.there(parts[:-1])[1].folder:
                raise Refused(409)
        except Refused as refused:
            raise Refused(409 if refused.status == 404 else refused.status) from None
        return path, entry

    def writing(self, path: str) -> threading.Lock:
        with self.lock:
            return self.write_locks.setdefault(path, threading.Lock())

    # ---- Files ----------------------------------------------------------------------------------

    def fetch(self, path: str, entry: Entry) -> Fetch:
        """The file in the cache, or on its way there."""
        key = hashlib.sha1(f"{path}\n{entry.size}\n{entry.modified}".encode(errors="surrogateescape")).hexdigest()[:24]
        local = os.path.join(self.cache, key)
        with self.lock:
            fetch = self.fetches.get(key)
            if fetch and (not fetch.done.is_set() or fetch.ok and os.path.exists(local)):
                return fetch
            fetch = self.fetches[key] = Fetch(local)
            try:
                if os.path.getsize(local) == entry.size and os.path.exists(local + ".whole"):
                    fetch.ok = True
                    fetch.done.set()
                    return fetch
            except OSError:
                pass
            for stale in (local + ".whole", local):
                try:
                    os.unlink(stale)
                except OSError:
                    pass

        def run():
            try:
                if self.phone.fetch(path, local) and os.path.getsize(local) == entry.size:
                    open(local + ".whole", "wb").close()
                    fetch.ok = True
                else:
                    debug("the phone's file didn't come whole:", path)
                    self.forget(path)  # changed on the phone, maybe: listed afresh
            except Exception as error:  # noqa: BLE001
                debug("the phone's file:", path, error)
            finally:
                fetch.done.set()

        threading.Thread(target=run, daemon=True, name="phonedav-fetch").start()
        return fetch

    def arrived(self, fetch: Fetch, upto: int) -> int:
        """Waits until the file's first `upto` bytes can be read here (all of it, if they can't be
        read on the way); how many can. Refused when it won't come."""
        began = moved = time.monotonic()
        size = -1
        while True:
            if fetch.done.wait(0.02):
                if not fetch.ok:
                    raise Refused(502)
                return os.path.getsize(fetch.local)
            if self.stopped.is_set():
                raise Refused(503)
            now = time.monotonic()
            if self.in_order:
                try:
                    new = os.path.getsize(fetch.local)
                except OSError:
                    new = 0
                if new != size:
                    size, moved = new, now
                if size >= upto:
                    return size
                stalled = now - moved > STALLED_S
            else:
                stalled = now - began > FETCH_WITHIN_S
            if stalled:
                with self.lock:  # the next look starts afresh
                    for key in [k for k, f in self.fetches.items() if f is fetch]:
                        del self.fetches[key]
                raise Refused(503)

    def whole(self, path: str, entry: Entry) -> str:
        fetch = self.fetch(path, entry)
        self.arrived(fetch, entry.size + 1)
        return fetch.local

    def push(self, local: str, path: str):
        """A file from here onto the phone; how long it may take grows with it."""
        with self.writing(path):
            within = max(120, os.path.getsize(local) / 200_000)
            try:
                if not self.ask(self.phone.push, local, path, within=within):
                    raise Refused(502)
            finally:
                self.forget(path)

    def remove(self, path: str, folder: bool):
        """Gone from the phone, a folder with everything in it."""
        if folder:
            listed = self.ask(self.phone.listing, path, within=LIST_WITHIN_S)
            if isinstance(listed, str):
                raise Refused(502)
            for inner in listed:
                if inner.name not in ("", ".", ".."):
                    self.remove(joined(path, inner.name), inner.folder)
        try:
            if not self.ask(self.phone.remove, path, folder):
                raise Refused(403)
        finally:
            self.forget(path)

    def make_folder(self, path: str):
        try:
            if not self.ask(self.phone.make_folder, path):
                raise Refused(403)
        finally:
            self.forget(path)

    def rename(self, old: str, new: str):
        try:
            if not self.ask(self.phone.rename, old, new):
                raise Refused(403)
        finally:
            self.forget(old, new)

    def copy(self, path: str, entry: Entry, target: str, deep: bool):
        if not entry.folder:
            self.push(self.whole(path, entry), target)
            return
        self.make_folder(target)
        if deep:
            for name, inner in self.listing(path).items():
                self.copy(joined(path, name), inner, joined(target, name), True)

    # ---- Litter ---------------------------------------------------------------------------------

    def keep(self, path: str, data: bytes | None):
        with self.lock:
            held = sum(len(d) for p, (d, _) in self.kept.items() if d and p != path)
            if data is not None and (len(data) > LITTER_EACH or held + len(data) > LITTER_ALL):
                raise Refused(507)
            self.kept[path] = (data, time.time())

    def drop(self, path: str) -> bool:
        with self.lock:
            gone = [p for p in self.kept if p == path or p.startswith(path + "/")]
            for p in gone:
                del self.kept[p]
        return bool(gone)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Handset"
    sys_version = ""
    timeout = 600  # a connection left open and silent

    def log_message(self, *_):
        pass  # the request line holds the secret

    # ---- Each request -----------------------------------------------------------------------------

    def parse_request(self) -> bool:
        self.body_left = False
        return super().parse_request()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError, ValueError):
            self.close_connection = True

    def __getattr__(self, name: str):
        if not name.startswith("do_"):
            raise AttributeError(name)
        return lambda: self.answer(name[3:])

    def answer(self, method: str):
        self.dav: Dav = self.server.dav
        self.started = False
        length = self.headers.get("Content-Length")
        chunked = "chunked" in self.headers.get("Transfer-Encoding", "").lower()
        self.body_left = chunked or bool(length and length != "0")
        try:
            parts = self.allowed()
            do = getattr(self, "method_" + method.lower(), None)
            if do is None:
                raise Refused(501)
            if method != "PUT":
                self.text = b"".join(self.body(limit=1 << 20))
            do(parts)
        except Refused as refused:
            self.fail(refused.status)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as error:  # noqa: BLE001
            debug("the phone's folder:", method, type(error).__name__, error)
            self.fail(500)

    def fail(self, status: int):
        debug("the phone's folder:", self.command, status)
        if self.started:  # half an answer: only closing says it failed
            self.close_connection = True
            return
        try:
            if self.body_left and self.command == "PUT":  # read, or the answer may be lost in a reset
                try:
                    for _ in self.body(limit=8 << 20):
                        pass
                except Refused:
                    pass
            self.reply(status, headers={"WWW-Authenticate": 'Basic realm="Handset"'} if status == 401 else None)
        except OSError:
            self.close_connection = True

    def allowed(self) -> list[str]:
        """The path's names after the secret, for a request that's this computer's own."""
        port = self.server.server_address[1]
        hosts = {name + at for name in ("127.0.0.1", "localhost") for at in ("", f":{port}")}
        if self.headers.get("Origin") is not None or self.headers.get("Host", "").lower() not in hosts:
            raise Refused(403)
        parts = self.names(self.path)
        given = self.headers.get("Authorization", "").encode(errors="replace")
        if not hmac.compare_digest(given, self.server.authorization):
            raise Refused(401)
        return parts

    def names(self, url: str) -> list[str]:
        parts = [unquote_to_bytes(p).decode(errors="surrogateescape") for p in urlsplit(url).path.split("/") if p]
        if not parts or not hmac.compare_digest(parts[0].encode(errors="replace"), self.server.secret.encode()):
            raise Refused(404)
        if any(p in (".", "..") or "/" in p or "\0" in p for p in parts):
            raise Refused(400)
        return parts[1:]

    def body(self, limit: int | None = None):
        """The request's body in pieces; Refused if it stops short."""
        total = 0

        def exactly(count: int):
            while count:
                piece = self.rfile.read(min(count, PIECE))
                if not piece:
                    self.close_connection = True
                    raise Refused(400)
                count -= len(piece)
                yield piece

        def pieces():
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                while True:
                    line = self.rfile.readline(1024)
                    try:
                        size = int(line.split(b";")[0], 16)
                    except ValueError:
                        self.close_connection = True
                        raise Refused(400) from None
                    if size == 0:
                        while (trailer := self.rfile.readline(1024)) not in (b"\r\n", b"\n"):
                            if not trailer:
                                raise Refused(400)
                        return
                    yield from exactly(size)
                    self.rfile.readline(1024)
            else:
                yield from exactly(int(self.headers.get("Content-Length") or 0))

        for piece in pieces():
            total += len(piece)
            if limit is not None and total > limit:
                raise Refused(413)
            yield piece
        self.body_left = False

    def reply(self, status: int, body: bytes = b"", headers: dict | None = None, kind: str = ""):
        if self.body_left:
            self.close_connection = True  # what's unread would be taken for the next request
        self.started = True
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if kind:
            self.send_header("Content-Type", kind)
        if status not in (204, 304):
            self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def href(self, parts: list[str], folder: bool) -> str:
        names = [self.server.secret, *parts]
        return "/" + "/".join(quote(n.encode(errors="surrogateescape"), safe="") for n in names) + ("/" if folder else "")

    def xml(self, status: int, inner: str, headers: dict | None = None, root: str = "multistatus"):
        text = f'<?xml version="1.0" encoding="utf-8"?>\n<D:{root} xmlns:D="DAV:" xmlns:H="handset:">{inner}</D:{root}>'
        self.reply(status, text.encode(errors="replace"), headers, 'text/xml; charset="utf-8"')

    # ---- Looking ----------------------------------------------------------------------------------

    def method_options(self, _parts):
        self.reply(200, headers={"DAV": "1, 2", "Allow": ALLOWED, "MS-Author-Via": "DAV", "Accept-Ranges": "bytes"})

    def about(self, parts: list[str], entry: Entry) -> str:
        """One thing's properties, as a PROPFIND answers them."""
        modified = entry.modified or self.dav.began
        name = "".join(c if c.isprintable() else "�" for c in (parts[-1] if parts else ""))
        props = (f"<D:displayname>{escape(name)}</D:displayname>"
                 f"<D:getlastmodified>{formatdate(modified, usegmt=True)}</D:getlastmodified>"
                 f"<D:creationdate>{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(max(0, modified)))}</D:creationdate>"
                 f"<H:modified>{int(modified)}</H:modified>"
                 "<D:supportedlock><D:lockentry><D:lockscope><D:exclusive/></D:lockscope>"
                 "<D:locktype><D:write/></D:locktype></D:lockentry></D:supportedlock>")
        if entry.folder:
            props += ("<D:resourcetype><D:collection/></D:resourcetype>"
                      f"<D:quota-available-bytes>{1 << 40}</D:quota-available-bytes>"
                      "<D:quota-used-bytes>0</D:quota-used-bytes>")
        else:
            props += (f"<D:resourcetype/><D:getcontentlength>{entry.size}</D:getcontentlength>"
                      f"<D:getcontenttype>{mimetypes.guess_type(name)[0] or 'application/octet-stream'}</D:getcontenttype>"
                      f"<D:getetag>{etag(entry)}</D:getetag>")
        return (f"<D:response><D:href>{self.href(parts, entry.folder)}</D:href><D:propstat><D:prop>{props}</D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>")

    def litter_at(self, parts: list[str]) -> Entry | None:
        kept = self.dav.kept.get("/" + "/".join(parts))
        if kept is None:
            return None
        data, when = kept
        return Entry(parts[-1], data is None, len(data or b""), when)

    def look(self, parts: list[str]) -> tuple[str, Entry]:
        if any(litter(p) for p in parts):
            entry = self.litter_at(parts)
            if entry is None:
                raise Refused(404)
            return "/" + "/".join(parts), entry
        return self.dav.there(parts)

    def method_propfind(self, parts):
        depth = self.headers.get("Depth", "1")
        if depth not in ("0", "1"):
            raise Refused(403)
        path, entry = self.look(parts)
        out = self.about(parts, entry)
        if depth == "1" and entry.folder:
            if not any(litter(p) for p in parts):
                for name, inner in sorted(self.dav.listing(path).items()):
                    out += self.about([*parts, name], inner)
            under = "/".join(parts)
            for kept in list(self.dav.kept):
                names = kept[1:].split("/")
                if "/".join(names[:-1]) == under and (found := self.litter_at(names)):
                    out += self.about(names, found)
        self.xml(207, out)

    def method_proppatch(self, parts):
        path, entry = self.look(parts)
        # Accepted and not kept: the phone's files have no place for them.
        names = []
        try:
            from xml.etree import ElementTree

            for prop in ElementTree.fromstring(self.text).iter("{DAV:}prop"):
                names += [child.tag for child in prop]
        except ElementTree.ParseError:
            raise Refused(400) from None
        props = "".join(f'<x:{tag.rpartition("}")[2]} xmlns:x="{escape(tag[1:].rpartition("}")[0], {chr(34): "&quot;"})}"/>'
                        if tag.startswith("{") else f"<{tag}/>" for tag in names)
        self.xml(207, f"<D:response><D:href>{self.href(parts, entry.folder)}</D:href><D:propstat>"
                      f"<D:prop>{props}</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>")

    def wanted(self, size: int) -> tuple[int, int, int]:
        """The Range asked for, as start, end (not included) and status."""
        spec = self.headers.get("Range", "")
        if not spec.startswith("bytes=") or "," in spec:
            return 0, size, 200
        first, _, last = spec[6:].partition("-")
        try:
            if first:
                start, end = int(first), min(int(last) + 1, size) if last else size
            else:
                start, end = max(0, size - int(last)), size
        except ValueError:
            return 0, size, 200
        if start >= size or end <= start:
            raise Refused(416)
        return start, end, 206

    def method_head(self, parts):
        self.method_get(parts)

    def method_get(self, parts):
        path, entry = self.look(parts)
        if entry.folder:
            raise Refused(405)
        tag = etag(entry)
        headers = {"ETag": tag, "Accept-Ranges": "bytes",
                   "Last-Modified": formatdate(entry.modified or self.dav.began, usegmt=True)}
        if self.headers.get("If-None-Match") == tag:
            return self.reply(304, headers=headers)
        start, end, status = self.wanted(entry.size)
        fetch = None
        here = any(litter(p) for p in parts)
        if self.command == "GET" and not here and entry.size:
            fetch = self.dav.fetch(path, entry)
            # Waited for before answering, so a phone that can't give it is an error and not a
            # file cut short. Passed on from the first piece where it can be.
            self.dav.arrived(fetch, start + 1)
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{entry.size}"
        self.started = True
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start))
        self.end_headers()
        if self.command == "HEAD":
            return None
        if here:
            self.wfile.write((self.dav.kept.get(path, (b"", 0))[0] or b"")[start:end])
        elif fetch:
            self.send_file(fetch, start, end, entry.size)
        return None

    def send_file(self, fetch: Fetch, start: int, end: int, size: int):
        at, have = start, 0
        with open(fetch.local, "rb") as file:
            file.seek(start)
            while at < end:
                if have <= at or (not fetch.done.is_set() and have < min(at + PIECE, end)):
                    have = self.dav.arrived(fetch, at + 1)
                upto = min(end, have, at + PIECE)
                # The last byte goes only once the phone's said the whole file came: a fetch that
                # fails at its very end mustn't look like a whole one.
                if upto >= size and not (fetch.done.is_set() and fetch.ok):
                    upto = size - 1
                if upto <= at:
                    self.dav.arrived(fetch, size + 1)
                    have = size
                    continue
                piece = file.read(upto - at)
                if not piece:
                    raise Refused(502)
                self.wfile.write(piece)
                at += len(piece)

    # ---- Changing ---------------------------------------------------------------------------------

    def method_put(self, parts):
        if not parts:
            raise Refused(405)
        if self.headers.get("Content-Range"):
            raise Refused(501)
        here = any(litter(p) for p in parts)
        if here:
            path = "/" + "/".join(parts)
            existed = path in self.dav.kept
            data = b"".join(self.body(limit=LITTER_EACH))
            self.dav.keep(path, data)
            return self.reply(204 if existed else 201)
        path, entry = self.dav.room_for(parts)
        if entry and entry.folder:
            raise Refused(405)
        handle, local = tempfile.mkstemp(dir=self.dav.cache, prefix="coming-")
        try:
            got = 0
            with os.fdopen(handle, "wb") as file:
                for piece in self.body():
                    file.write(piece)
                    got += len(piece)
            expected = self.headers.get("X-Expected-Entity-Length")  # macOS says it, sending in pieces
            if expected and expected.isdigit() and int(expected) != got:
                raise Refused(400)
            self.dav.push(local, path)
        except OSError as error:
            debug("the phone's folder: keeping what's coming", error)
            raise Refused(507) from None
        finally:
            try:
                os.unlink(local)
            except OSError:
                pass
        return self.reply(204 if entry else 201)

    def method_delete(self, parts):
        if not parts:
            raise Refused(403)
        if any(litter(p) for p in parts):
            if not self.dav.drop("/" + "/".join(parts)):
                raise Refused(404)
            return self.reply(204)
        path, entry = self.dav.there(parts)
        self.dav.remove(path, entry.folder)
        self.dav.drop(path)
        return self.reply(204)

    def method_mkcol(self, parts):
        if self.text:
            raise Refused(415)
        if not parts:
            raise Refused(405)
        if any(litter(p) for p in parts):
            if parts[-1].lower() == ".trashes":  # with none, Finder offers to delete for good
                raise Refused(403)
            self.dav.keep("/" + "/".join(parts), None)
            return self.reply(201)
        path, entry = self.dav.room_for(parts)
        if entry:
            raise Refused(405)
        self.dav.make_folder(path)
        return self.reply(201)

    def method_move(self, parts):
        self.transfer(parts, move=True)

    def method_copy(self, parts):
        self.transfer(parts, move=False)

    def transfer(self, parts: list[str], move: bool):
        destination = self.headers.get("Destination")
        if not destination or not parts:
            raise Refused(400)
        try:
            to = self.names(destination)
        except Refused:
            raise Refused(502) from None
        if not to or to == parts:
            raise Refused(403)
        overwrite = self.headers.get("Overwrite", "T").upper() != "F"
        from_here, to_here = any(litter(p) for p in parts), any(litter(p) for p in to)
        source, target = "/" + "/".join(parts), "/" + "/".join(to)
        if from_here:
            kept = self.dav.kept.get(source)
            if kept is None:
                raise Refused(404)
            if to_here:
                existed = target in self.dav.kept
                if existed and not overwrite:
                    raise Refused(412)
                self.dav.keep(target, kept[0])
            else:
                path, entry = self.dav.room_for(to)
                existed = entry is not None
                if existed and (not overwrite or entry.folder):
                    raise Refused(412)
                if kept[0] is None:
                    raise Refused(403)
                with tempfile.NamedTemporaryFile(dir=self.dav.cache, prefix="coming-", delete=False) as file:
                    file.write(kept[0])
                try:
                    self.dav.push(file.name, path)
                finally:
                    os.unlink(file.name)
            if move:
                self.dav.drop(source)
            return self.reply(204 if existed else 201)
        if to_here:
            raise Refused(403)  # the phone's own file isn't put away where only memory holds it
        path, entry = self.dav.there(parts)
        new, other = self.dav.room_for(to)
        if new == path:
            other = None  # the same name written another way
        if entry.folder and (new + "/").startswith(path + "/") and new != path:
            raise Refused(409)
        if other:
            if not overwrite:
                raise Refused(412)
            if other.folder:
                # Only an empty one gives way: what's in it isn't thrown out before the move is sure.
                if self.dav.listing(new):
                    raise Refused(403)
                self.dav.remove(new, True)
            elif entry.folder or not move:
                self.dav.remove(new, False)
            # (a file moved onto a file: the phone's rename replaces it in one go)
        if move:
            self.dav.rename(path, new)
        else:
            self.dav.copy(path, entry, new, self.headers.get("Depth", "infinity") != "0")
        return self.reply(204 if other else 201)

    # ---- Locks (macOS writes only to a server that has them) --------------------------------------

    def method_lock(self, parts):
        status = 200
        try:
            path, entry = self.look(parts)
            folder = entry.folder
        except Refused as refused:
            if refused.status != 404:
                raise
            # A name not there yet: made, empty.
            if any(litter(p) for p in parts):
                path = "/" + "/".join(parts)
                self.dav.keep(path, b"")
            else:
                path, _ = self.dav.room_for(parts)
                with tempfile.NamedTemporaryFile(dir=self.dav.cache, prefix="coming-", delete=False) as file:
                    pass
                try:
                    self.dav.push(file.name, path)
                finally:
                    os.unlink(file.name)
            status, folder = 201, False
        token = self.dav.locks.get(path)
        if not (token and token in self.headers.get("If", "")):
            token = self.dav.locks[path] = f"opaquelocktoken:{uuid.uuid4()}"
        self.xml(status, "<D:lockdiscovery><D:activelock><D:locktype><D:write/></D:locktype>"
                         "<D:lockscope><D:exclusive/></D:lockscope><D:depth>0</D:depth>"
                         "<D:timeout>Second-3600</D:timeout>"
                         f"<D:locktoken><D:href>{token}</D:href></D:locktoken>"
                         f"<D:lockroot><D:href>{self.href(parts, folder)}</D:href></D:lockroot>"
                         "</D:activelock></D:lockdiscovery>", {"Lock-Token": f"<{token}>"}, root="prop")

    def method_unlock(self, _parts):
        token = self.headers.get("Lock-Token", "").strip("<> ")
        for path in [p for p, t in self.dav.locks.items() if t == token]:
            del self.dav.locks[path]
        self.reply(204)


def etag(entry: Entry) -> str:
    return f'"{entry.size:x}-{int(entry.modified * 1000):x}"'


class HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False  # (on Windows it would let another program take the port too)

    def __init__(self, dav: Dav):
        self.dav = dav
        self.secret = secrets.token_urlsafe(24)
        self.password = secrets.token_urlsafe(24)
        self.authorization = b"Basic " + base64.b64encode(f"{USER}:{self.password}".encode())
        self.open: set[socket.socket] = set()
        super().__init__(("127.0.0.1", 0), Handler)

    def server_bind(self):
        # HTTPServer's own also asks for this computer's name, which can take seconds on macOS.
        import socketserver

        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        self.open.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        self.open.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request, client_address):
        debug("the phone's folder: a connection", sys.exc_info()[1])


class Server:
    """The WebDAV server for one phone: start() gives its URL."""

    def __init__(self, phone: Phone, cache: str):
        self.dav = Dav(phone, cache)
        self.http: HTTPServer | None = None
        self.url = self.password = ""

    def start(self) -> str:
        cache = self.dav.cache
        os.makedirs(cache, mode=0o700, exist_ok=True)
        for name in os.listdir(cache):  # copies kept from before, older than a day, and half-received
            path = os.path.join(cache, name)
            try:
                if name.startswith("coming-") or time.time() - os.path.getmtime(path) > KEPT_FOR_S:
                    os.unlink(path)
            except OSError:
                pass
        self.http = HTTPServer(self.dav)
        threading.Thread(target=self.http.serve_forever, args=(0.1,), daemon=True, name="phonedav").start()
        self.password = self.http.password
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}/{self.http.secret}/"
        return self.url

    def stop(self):
        self.dav.stopped.set()  # whoever waits on the phone is answered now
        http, self.http = self.http, None
        if http is None:
            return
        http.shutdown()
        http.server_close()
        time.sleep(0.2)  # for those answers to be written
        for connection in list(http.open):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# ---- The folder -----------------------------------------------------------------------------------


class Folder:
    def __init__(self, phone: Phone, mountpoint: str, cache: str):
        self.phone = phone
        self.mountpoint = mountpoint
        self.name = os.path.basename(mountpoint) or "Phone"
        self.cache = cache
        self.server: Server | None = None

    def _serve(self) -> str:
        self.server = Server(self.phone, self.cache)
        return self.server.start()

    def _end(self):
        server, self.server = self.server, None
        if server:
            server.stop()


def _answering(command: list[str], user: str, password: str, within: float = 30) -> tuple[int, str]:
    """A command that asks a name and a password on its terminal, given them on one of its own:
    its exit status and what it said."""
    import fcntl
    import select
    import termios

    ours, theirs = os.openpty()

    def terminal():  # in the child, a session of its own: this is its terminal
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        process = subprocess.Popen(command, stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True,
                                   preexec_fn=terminal)
    except (OSError, subprocess.SubprocessError) as error:
        os.close(ours)
        os.close(theirs)
        return -1, str(error)
    said, answers, asked, deadline = b"", [user, password], 0, time.monotonic() + within
    try:
        while time.monotonic() < deadline:
            got = b""
            if select.select([ours], [], [], 0.1)[0]:
                try:
                    got = os.read(ours, 4096)
                except OSError:
                    pass
            said += got
            if not got:
                # (once it's ended, a Mac's terminal reads as empty for ever rather than as silent)
                if process.poll() is not None:
                    break
                time.sleep(0.05)
            # A prompt is a line left open at a colon.
            if answers and said[asked:].rstrip(b" ").endswith(b":"):
                asked = len(said)
                time.sleep(0.1)  # (a password's prompt throws away what was typed before it)
                os.write(ours, answers.pop(0).encode() + b"\n")
        if process.poll() is None:
            process.kill()
        code = process.wait(5)
    except (OSError, subprocess.TimeoutExpired) as error:
        process.kill()
        return -1, str(error)
    finally:
        os.close(ours)
        os.close(theirs)
    return code, said.decode(errors="replace").replace(password, "…").strip()


def _run(*command: str, within: float = 15) -> tuple[int, str]:
    try:
        done = subprocess.run(command, capture_output=True, timeout=within, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, str(error)
    return done.returncode, (done.stderr + done.stdout).decode(errors="replace").strip()


def mac_mounted(path: str) -> bool:
    """Whether a folder is mounted there. Asked of the list of mounts: looking at one whose server is
    gone can wait for ever."""
    head, tail = os.path.split(os.path.abspath(path))
    there = f" on {os.path.join(os.path.realpath(head), tail)} ("
    return any(there in line for line in _run("/sbin/mount")[1].splitlines())


class MacFolder(Folder):
    """macOS's own WebDAV file system, on a folder of this person's. It keeps what it has read: a
    file changed on the phone reads anew about a minute later, and a new one shows once its folder
    is listed again (as Finder does), not when asked for by name before that."""

    # Should Handset end without a word (a crash, a forced quit), the folder would stay with nothing
    # behind it, and whoever looked in it would wait: a shell beside it reads a pipe only Handset
    # holds, and takes the folder away once that closes (as fusermount3's auto_unmount on Linux).
    GUARD = """read -r _
/sbin/umount -f "$0" 2>/dev/null || /usr/sbin/diskutil unmount force "$0" >/dev/null 2>&1
/bin/rmdir "$0" 2>/dev/null"""

    guard: subprocess.Popen | None = None

    def _guarded(self, on: bool):
        if on:
            try:
                self.guard = subprocess.Popen(["/bin/sh", "-c", self.GUARD, self.mountpoint], stdin=subprocess.PIPE,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                              start_new_session=True)
            except OSError as error:
                debug("the phone's folder: nothing to take it away should Handset stop:", error)
            return
        guard, self.guard = self.guard, None
        if guard:  # ended first: late, it would take away the next folder there
            guard.kill()
            guard.stdin.close()
            guard.wait()

    def mounted(self) -> bool:
        return mac_mounted(self.mountpoint)

    def unmount(self):
        for command in (("/sbin/umount", self.mountpoint), ("/sbin/umount", "-f", self.mountpoint),
                        ("/usr/sbin/diskutil", "unmount", "force", self.mountpoint)):
            if not self.mounted():
                return
            _run(*command)

    def start(self) -> str | None:
        self.unmount()  # one left from before (Handset stopped)
        try:
            os.makedirs(self.mountpoint, exist_ok=True)
            url = self._serve()
        except OSError as error:
            return f"the phone's folder couldn't be made ({error})"
        code, said = self.mount(url)
        if code or not self.mounted():
            self.unmount()
            self._end()
            return f"the phone's folder couldn't be mounted ({said or code})"
        self._guarded(True)
        return None

    def mount(self, url: str) -> tuple[int, str]:
        """mount_webdav, told the password where no one else can read it: at its own prompt (-i),
        on a terminal made for it."""
        # -S: no dialog if the server stops answering.
        return _answering(["/sbin/mount_webdav", "-S", "-v", self.name, "-i", url, self.mountpoint],
                          USER, self.server.password)

    def stop(self):
        if self.server:
            self.unmount()  # while the server still answers
        self._guarded(False)
        self._end()
        self.phone.stop()
        try:
            os.rmdir(self.mountpoint)
        except OSError:
            pass


class WindowsFolder(Folder):
    """A Cloud Files folder, shown by handset-desk.exe from the server here."""

    READY_WITHIN_S, GONE_WITHIN_S = 20, 30

    def __init__(self, phone: Phone, mountpoint: str, cache: str):
        from .system import file_name

        head, tail = os.path.split(mountpoint)
        super().__init__(phone, os.path.join(head, file_name(tail)), cache)
        self.process: subprocess.Popen | None = None
        self.said: list[dict] = []  # what the helper reports: files it left here, problems

    @staticmethod
    def helper() -> str:  # as desk.helper_path(), which needs GTK's libraries to import
        return os.environ.get("HANDSET_DESK") or os.path.join(getattr(sys, "_MEIPASS", ""), "handset-desk.exe")

    def start(self) -> str | None:
        import json

        ready, first = threading.Event(), {}
        try:
            os.makedirs(self.mountpoint, exist_ok=True)
            url = self._serve()
            self.process = subprocess.Popen(
                [self.helper(), "files", "--root", self.mountpoint, "--name", self.name, "--from", url],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as error:
            self._end()
            return f"the phone's folder couldn't be made ({error})"

        try:  # its first line of input: what the server asks of it, not for a command line
            self.process.stdin.write(f"{USER}:{self.server.password}\n".encode())
            self.process.stdin.flush()
        except OSError:
            pass  # it ended at once: said below

        def read(output):
            for line in output:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                self.said.append(event)
                debug("the phone's folder:", event)
                if event.get("event") in ("ready", "error") and not first:
                    first.update(event)
                    ready.set()
            ready.set()

        self.reader = threading.Thread(target=read, args=(self.process.stdout,), daemon=True, name="phonedav-cloud")
        self.reader.start()
        ready.wait(self.READY_WITHIN_S)
        if first.get("event") != "ready":
            why = first.get("why") or "no answer"
            self._close_helper()
            self._end()
            return f"the phone's folder couldn't be made ({why})"
        return None

    def _close_helper(self):
        process, self.process = self.process, None
        if not process:
            return
        try:
            process.stdin.close()  # its word to take the folder away
        except OSError:
            pass
        try:
            process.wait(self.GONE_WITHIN_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        self.reader.join(timeout=5)
        process.stdout.close()

    def stop(self):
        self._close_helper()  # while the server still answers: it sends what hasn't gone
        self._end()
        self.phone.stop()
        try:
            os.rmdir(self.mountpoint)  # only if nothing was left in it
        except OSError:
            pass
