"""The phones' files served to this computer's own file system (phonedav.py), asked as macOS and
handset-desk.exe ask: plain HTTP, against a stand-in phone whose storage is a folder of the test's."""

import base64
import http.client
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from handset import phonedav, phonefs
from handset.phonedav import MacFolder, Server, WindowsFolder

from tests.test_phonefs import FolderPhone

ODD = "été 📷 #1 100% +;&.txt"


class SlowPhone(FolderPhone):
    """Its files arrive in two halves, the second when `rest` is set; it can go quiet, or fail."""

    fetches_in_order = True

    def __init__(self, top):
        super().__init__(top)
        self.rest, self.quiet = threading.Event(), threading.Event()
        self.rest.set()
        self.quiet.set()
        self.fails = False

    def rename(self, old, new):
        os.replace(self._here(old), self._here(new))  # over a file there, as a phone's does
        return True

    def listing(self, path):
        self.quiet.wait()
        return super().listing(path)

    def fetch(self, path, local):
        self.calls.append("fetch " + path)
        with open(self._here(path), "rb") as source, open(local, "wb") as out:
            data = source.read()
            out.write(data[: len(data) // 2])
            out.flush()
            self.rest.wait(10)
            if self.fails:
                return False
            out.write(data[len(data) // 2:])
        return True


class DavTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = os.path.join(self.tmp.name, "phone")
        os.makedirs(os.path.join(self.storage, "DCIM"))
        self.photo = os.urandom(200_000)
        self.put_there("DCIM/photo.jpg", self.photo)
        self.put_there("notes.txt", b"on the phone")
        self.phone = SlowPhone(self.storage)
        self.server = Server(self.phone, os.path.join(self.tmp.name, "cache"))
        url = urlsplit(self.server.start())
        self.addCleanup(self.server.stop)
        self.port, self.base = url.port, url.path
        self.auth = "Basic " + base64.b64encode(f"handset:{self.server.password}".encode()).decode()

    def put_there(self, path, data):
        with open(os.path.join(self.storage, path), "wb") as file:
            file.write(data)

    def on_phone(self, path):
        with open(os.path.join(self.storage, path), "rb") as file:
            return file.read()

    def url(self, path):
        return self.base + "/".join(quote(p, safe="") for p in path.split("/"))

    def ask(self, method, path="", body=None, headers=None, raw=None, **more):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Authorization": self.auth, **(headers or {})}
        headers = {name: value for name, value in headers.items() if value is not None}
        if "to" in more:
            headers["Destination"] = f"http://127.0.0.1:{self.port}{self.url(more['to'])}"
        connection.request(method, raw if raw is not None else self.url(path), body, headers, **(
            {"encode_chunked": True} if more.get("chunked") else {}))
        answer = connection.getresponse()
        return answer.status, answer.read(), answer.headers

    def names(self, path=""):
        status, body, _ = self.ask("PROPFIND", path, headers={"Depth": "1"})
        self.assertEqual(status, 207)
        found = [r.findtext(".//{DAV:}displayname") for r in ElementTree.fromstring(body).findall("{DAV:}response")]
        return sorted(found[1:])

    def test_looking(self):
        self.assertEqual(self.ask("OPTIONS")[2]["DAV"], "1, 2")
        self.assertEqual(self.names(), [".metadata_never_index", "DCIM", "notes.txt"])
        self.assertEqual(self.ask("PROPFIND", "nothing", headers={"Depth": "0"})[0], 404)
        self.assertEqual(self.ask("PROPFIND", "no/thing", headers={"Depth": "0"})[0], 404)
        self.assertEqual(self.ask("GET", "DCIM/photo.jpg")[:2], (200, self.photo))
        status, body, headers = self.ask("GET", "DCIM/photo.jpg", headers={"Range": "bytes=150000-150099"})
        self.assertEqual((status, body), (206, self.photo[150000:150100]))
        self.assertEqual(headers["Content-Range"], "bytes 150000-150099/200000")
        self.assertEqual(self.ask("GET", "DCIM/photo.jpg", headers={"Range": "bytes=-10"})[1], self.photo[-10:])
        self.assertEqual(self.ask("GET", "DCIM/photo.jpg", headers={"Range": "bytes=999999-"})[0], 416)
        self.assertEqual(self.ask("HEAD", "DCIM/photo.jpg")[2]["Content-Length"], "200000")
        self.assertEqual(sum(c.startswith("fetch") for c in self.phone.calls), 1)  # fetched once, kept

    def test_only_this_computers_own(self):
        self.assertEqual(self.ask("PROPFIND", raw="/")[0], 404)
        self.assertEqual(self.ask("PROPFIND", raw="/guess/")[0], 404)
        self.assertEqual(self.ask("PROPFIND", headers={"Origin": "http://127.0.0.1"})[0], 403)
        self.assertEqual(self.ask("PROPFIND", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.ask("PUT", "x", b"x", headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.ask("GET", raw=self.base + "%2e%2e/x")[0], 400)
        self.assertEqual(self.ask("GET", raw=self.base + "a%2Fb")[0], 400)
        self.assertNotIn("x", os.listdir(self.storage))

    def test_a_password_too(self):
        """The secret shows in a Mac's list of mounts: alone, it reads nothing."""
        status, body, headers = self.ask("GET", "notes.txt", headers={"Authorization": None})
        self.assertEqual((status, body), (401, b""))
        self.assertTrue(headers["WWW-Authenticate"].startswith("Basic "))
        wrong = "Basic " + base64.b64encode(b"handset:guess").decode()
        self.assertEqual(self.ask("PUT", "x", b"x", headers={"Authorization": wrong})[0], 401)
        self.assertNotIn("x", os.listdir(self.storage))

    def test_changing(self):
        self.assertEqual(self.ask("PUT", ODD, b"odd")[0], 201)
        self.assertEqual(self.on_phone(ODD), b"odd")
        self.assertIn(ODD, self.names())
        self.assertEqual(self.ask("GET", ODD)[1], b"odd")
        self.assertEqual(self.ask("PUT", "notes.txt", iter([b"sent ", b"in pieces"]), chunked=True)[0], 204)
        self.assertEqual(self.on_phone("notes.txt"), b"sent in pieces")
        self.assertEqual(self.ask("MKCOL", "Made")[0], 201)
        self.assertEqual(self.ask("MKCOL", "Made")[0], 405)
        self.assertEqual(self.ask("MKCOL", "no/such")[0], 409)
        self.assertEqual(self.ask("PUT", "no/such", b"x")[0], 409)
        self.assertEqual(self.ask("MOVE", ODD, to="Made/moved é.txt")[0], 201)
        self.assertEqual(self.on_phone("Made/moved é.txt"), b"odd")
        self.assertEqual(self.ask("COPY", "Made", to="Copied")[0], 201)
        self.assertEqual(self.on_phone("Copied/moved é.txt"), b"odd")
        self.assertEqual(self.ask("MOVE", "notes.txt", to="Copied/moved é.txt", headers={"Overwrite": "F"})[0], 412)
        self.assertEqual(self.ask("MOVE", "notes.txt", to="Copied/moved é.txt")[0], 204)
        self.assertEqual(self.on_phone("Copied/moved é.txt"), b"sent in pieces")
        self.assertEqual(self.ask("MOVE", "Copied", to="Copied/in")[0], 409)
        self.assertEqual(self.ask("MOVE", "Made", to="Copied")[0], 403)  # not thrown out for the move
        self.assertEqual(self.ask("DELETE", "Copied")[0], 204)  # with what's in it
        self.assertEqual(self.ask("DELETE", "Made")[0], 204)
        self.assertEqual(sorted(os.listdir(self.storage)), ["DCIM"])
        self.assertEqual(self.ask("DELETE")[0], 403)

    def test_an_accent_written_otherwise(self):
        self.put_there("é.txt", b"composed")
        self.assertEqual(self.ask("GET", "é.txt")[1], b"composed")

    def test_half_a_file_never_reaches_the_phone(self):
        import socket

        with socket.create_connection(("127.0.0.1", self.port)) as sock:
            sock.sendall(f"PUT {self.url('notes.txt')} HTTP/1.1\r\nHost: localhost\r\nAuthorization: {self.auth}\r\n"
                         "Content-Length: 100\r\n\r\nonly this much".encode())
            sock.shutdown(socket.SHUT_WR)
            self.assertIn(b" 400 ", sock.recv(100))
        with socket.create_connection(("127.0.0.1", self.port)) as sock:  # pieces, and no last one
            sock.sendall(f"PUT {self.url('notes.txt')} HTTP/1.1\r\nHost: localhost\r\nAuthorization: {self.auth}\r\n"
                         "Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n".encode())
            sock.shutdown(socket.SHUT_WR)
            sock.recv(100)
        self.assertEqual(self.on_phone("notes.txt"), b"on the phone")
        self.assertNotIn("push /notes.txt", self.phone.calls)

    def test_macs_litter_stays_here(self):
        for name in ("._photo.jpg", ".DS_Store"):
            self.assertEqual(self.ask("PUT", "DCIM/" + name, b"mac")[0], 201)
            self.assertEqual(self.ask("GET", "DCIM/" + name)[1], b"mac")
        self.assertIn(".DS_Store", self.names("DCIM"))
        self.assertEqual(self.ask("MKCOL", ".Trashes")[0], 403)
        self.assertEqual(self.ask("MKCOL", ".fseventsd")[0], 201)
        self.assertEqual(self.ask("MOVE", "notes.txt", to="._notes.txt")[0], 403)
        self.assertEqual(self.ask("DELETE", "DCIM/._photo.jpg")[0], 204)
        self.assertEqual(os.listdir(os.path.join(self.storage, "DCIM")), ["photo.jpg"])
        self.assertFalse(any(c.startswith("push") for c in self.phone.calls))

    def test_locks(self):
        lock = b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:"><D:lockscope><D:exclusive/></D:lockscope></D:lockinfo>'
        status, _, headers = self.ask("LOCK", "new.txt", lock)
        self.assertEqual(status, 201)
        self.assertEqual(self.on_phone("new.txt"), b"")
        token = headers["Lock-Token"]
        status, _, again = self.ask("LOCK", "new.txt", headers={"If": f"({token})"})
        self.assertEqual((status, again["Lock-Token"]), (200, token))
        self.assertEqual(self.ask("UNLOCK", "new.txt", headers={"Lock-Token": token})[0], 204)
        patch = b'<D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:x"><D:set><D:prop><Z:when>1</Z:when></D:prop></D:set></D:propertyupdate>'
        status, body, _ = self.ask("PROPPATCH", "new.txt", patch)
        self.assertEqual(status, 207)
        ElementTree.fromstring(body)

    def test_changed_on_the_phone(self):
        self.assertEqual(self.ask("GET", "notes.txt")[1], b"on the phone")
        with mock.patch.object(phonedav, "LISTED_FOR_S", 0):
            self.put_there("notes.txt", b"changed there, and longer")
            self.assertEqual(self.ask("GET", "notes.txt")[1], b"changed there, and longer")

    def test_passed_on_as_it_arrives(self):
        self.phone.rest.clear()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", self.url("DCIM/photo.jpg"), headers={"Authorization": self.auth})
        answer = connection.getresponse()
        self.assertEqual(answer.read(50_000), self.photo[:50_000])  # before the phone's sent the rest
        self.phone.rest.set()
        self.assertEqual(answer.read(), self.photo[50_000:])

    def test_a_fetch_that_fails_never_looks_whole(self):
        self.phone.rest.clear()
        self.phone.fails = True
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", self.url("DCIM/photo.jpg"), headers={"Authorization": self.auth})
        answer = connection.getresponse()
        self.phone.rest.set()
        with self.assertRaises((http.client.IncompleteRead, ConnectionError)):
            answer.read()

    def test_a_phone_gone_quiet(self):
        self.phone.quiet.clear()
        self.addCleanup(self.phone.quiet.set)
        answers = []
        asking = [threading.Thread(target=lambda: answers.append(self.ask("PROPFIND")[0])) for _ in range(3)]
        for thread in asking:
            thread.start()
        self.assertEqual(self.ask("OPTIONS")[0], 200)  # others are answered meanwhile
        time.sleep(0.2)
        began = time.monotonic()
        with mock.patch.object(phonedav, "LIST_WITHIN_S", 0.3):
            self.server.stop()
        for thread in asking:
            thread.join(3)
        self.assertLess(time.monotonic() - began, 2)
        self.assertFalse(any(t.is_alive() for t in asking))


class FolderTest(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "no terminals of this kind")
    def test_a_prompt_answered_on_its_own_terminal(self):
        asks = ("import getpass; name = input('Username: '); word = getpass.getpass('Password: ');"
                "print(name, len(word))")
        began = time.monotonic()
        code, said = phonedav._answering([sys.executable, "-c", asks], "handset", "s3cret", within=10)
        self.assertLess(time.monotonic() - began, 5)  # done when it ends, not when time's up
        self.assertEqual(code, 0, said)
        self.assertIn("handset 6", said)
        self.assertNotIn("s3cret", said)

    def test_a_mac_folder_that_wont_mount_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            ran = []
            def nope(command, *_):
                ran.append(tuple(command))
                return 1, "nope"

            with mock.patch.object(phonedav, "_run", lambda *a, **k: ran.append(a) or (1, "nope")), \
                    mock.patch.object(phonedav, "_answering", nope):
                folder = MacFolder(FolderPhone(tmp), os.path.join(tmp, "Phones", "Test"), os.path.join(tmp, "c"))
                self.assertIn("nope", folder.start())
                self.assertFalse([a for a in ran if "handset:" in " ".join(a)])
            mounts = [a for a in ran if a[0] == "/sbin/mount_webdav"]
            self.assertEqual(mounts[0][1:4], ("-S", "-v", "Test"))
            self.assertIsNone(folder.server)

    def test_a_mac_s_folder_is_looked_for_in_the_list_of_mounts(self):
        home = os.path.realpath(self.tmp.name if hasattr(self, "tmp") else tempfile.gettempdir())
        phone = os.path.join(home, "Pixel 9")
        listed = f"/dev/disk3s1 on / (apfs, local)\nhttp://127.0.0.1:5/x/ on {phone} (webdav, nodev, noexec)\n"
        with mock.patch.object(phonedav, "_run", lambda *_command, **_more: (0, listed)), \
                mock.patch.object(phonefs.system, "NAME", "macOS"), \
                mock.patch.dict(os.environ, {"HANDSET_PHONES_FOLDER": home}), \
                mock.patch.object(os.path, "ismount", side_effect=AssertionError("looked at, it could hang")):
            self.assertEqual(phonefs.mounted_folder("Pixel 9"), phone)
            self.assertIsNone(phonefs.mounted_folder("Pixel"))

    @unittest.skipIf(os.name == "nt", "a Mac's, in a shell")
    def test_a_mac_s_folder_goes_though_handset_was_killed(self):
        # (nothing's mounted there: the folder itself going is the last thing the shell does)
        holds = ("import sys, time; from handset.phonedav import MacFolder; folder = MacFolder(None, sys.argv[1], '');"
                 "folder._guarded(True); print('there', flush=True); time.sleep(60)")
        with tempfile.TemporaryDirectory() as tmp:
            there = os.path.join(tmp, "Phones of Zoë's", "Test $HOME")
            os.makedirs(there)
            handset = subprocess.Popen([sys.executable, "-c", holds, there], stdout=subprocess.PIPE,
                                       cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            self.addCleanup(handset.stdout.close)
            self.assertEqual(handset.stdout.readline().strip(), b"there")
            time.sleep(0.3)
            self.assertTrue(os.path.isdir(there))  # not before Handset ends
            handset.kill()
            handset.wait(5)
            until = time.monotonic() + 8
            while os.path.isdir(there) and time.monotonic() < until:
                time.sleep(0.05)
            self.assertFalse(os.path.isdir(there))

    @unittest.skipIf(os.name == "nt", "a Mac's, in a shell")
    def test_a_mac_s_next_folder_isn_t_taken_by_the_last_ones_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = MacFolder(FolderPhone(tmp), os.path.join(tmp, "Test"), "")
            os.makedirs(folder.mountpoint)
            folder._guarded(True)
            shell = folder.guard
            folder._guarded(False)
            self.assertIsNotNone(shell.poll())  # ended, not only told to
            time.sleep(0.2)
            self.assertTrue(os.path.isdir(folder.mountpoint))

    @unittest.skipIf(os.name == "nt", "the stand-in helper is a script")
    def test_a_windows_folder_and_its_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = os.path.join(tmp, "helper")
            with open(helper, "w") as file:
                file.write(f"#!{sys.executable}\nimport sys\nprint('{{\"event\":\"ready\"}}', flush=True)\n"
                           "sys.stdin.read()\nprint('{\"event\":\"kept\",\"path\":\"x\"}')\n")
            os.chmod(helper, 0o755)
            phone = FolderPhone(tmp)
            folder = WindowsFolder(phone, os.path.join(tmp, "Phones", "Test"), os.path.join(tmp, "c"))
            with mock.patch.dict(os.environ, HANDSET_DESK=helper):
                self.assertIsNone(folder.start())
            folder.stop()
            self.assertEqual([e["event"] for e in folder.said], ["ready", "kept"])
            self.assertTrue(phone.stopped)
            self.assertFalse(os.path.exists(folder.mountpoint))


if __name__ == "__main__":
    unittest.main()
