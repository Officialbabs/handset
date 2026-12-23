"""A phone's files as a folder here (phonedav.py), tried for real on macOS or Windows: a stand-in
phone whose storage is a temporary folder, mounted as Handset mounts one, then worked on with the
system's own file calls (and a few of its own tools), then taken away.

    python folder.py [BIG_MB]

On Windows HANDSET_DESK says where handset-desk.exe is."""

import faulthandler
import hashlib
import http.client
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from handset import phonedav  # noqa: E402
from handset.phonedav import MacFolder, WindowsFolder  # noqa: E402
from handset.phonefs import Entry, Phone  # noqa: E402

MAC, WINDOWS = sys.platform == "darwin", sys.platform == "win32"
BIG_MB = int(sys.argv[1]) if len(sys.argv) > 1 else 200
results: list[tuple[bool, str]] = []


class FolderPhone(Phone):
    """A phone whose storage is a folder here; it can be told to refuse."""

    fetches_in_order = True

    def __init__(self, top):
        self.top, self.refuses, self.stopped = top, False, False

    # A phone's names may hold what NTFS can't: kept there under look-alikes.
    ODD = str.maketrans(":?", "\ua789\uff1f") if WINDOWS else {}
    BACK = str.maketrans("\ua789\uff1f", ":?") if WINDOWS else {}

    def here(self, path):
        return os.path.join(self.top, *path.strip("/").translate(self.ODD).split("/")) if path != "/" else self.top

    def listing(self, path):
        here = self.here(path)
        if not os.path.isdir(here):
            return "no such folder"
        found = []
        with os.scandir(here) as entries:
            for e in entries:
                info = e.stat()
                found.append(Entry(e.name.translate(self.BACK), e.is_dir(), 0 if e.is_dir() else info.st_size, int(info.st_mtime)))
        return found

    def _do(self, what, *args):
        if self.refuses:
            return False
        try:
            what(*args)
            return True
        except OSError as error:
            print("    (the stand-in phone:", error, ")", flush=True)
            return False

    def fetch(self, path, local):
        return self._do(shutil.copyfile, self.here(path), local)

    def push(self, local, path):
        return self._do(shutil.copyfile, local, self.here(path))

    def remove(self, path, folder):
        return self._do(os.rmdir if folder else os.unlink, self.here(path))

    def make_folder(self, path):
        return self._do(os.mkdir, self.here(path))

    def rename(self, old, new):
        return self._do(os.replace, self.here(old), self.here(new))

    def stop(self):
        self.stopped = True


def check(words, what, within=0):
    """One thing tried: `what` gives a true value, at once or within that long."""
    began = time.monotonic()
    while True:
        try:
            ok, more = bool(what()), ""
        except Exception as error:  # noqa: BLE001 - said, and the rest goes on
            ok, more = False, f" ({type(error).__name__}: {error})"
        if ok or time.monotonic() - began >= within:
            break
        time.sleep(0.5)
    took = time.monotonic() - began
    results.append((ok, words))
    print(f"{'ok  ' if ok else 'FAIL'} {words} [{took:.1f} s]{more}", flush=True)
    return ok


def read(path):
    with open(path, "rb") as file:
        return file.read()


def write(path, data):
    with open(path, "wb") as file:
        file.write(data)


def digest(path):
    sum = hashlib.sha256()
    with open(path, "rb") as file:
        while piece := file.read(1 << 20):
            sum.update(piece)
    return sum.hexdigest()


def tool(*command, within=60):
    """One of the system's own tools: whether it did it, and what it said."""
    try:
        done = subprocess.run(command, capture_output=True, timeout=within)
    except subprocess.TimeoutExpired:
        print(f"    {command[0]}: still going after {within} s", flush=True)
        return False
    if done.returncode:
        print(f"    {command[0]}: {(done.stderr or done.stdout).decode(errors='replace').strip()[:400]}", flush=True)
    return done.returncode == 0


def powershell(script, within=60):
    return tool("powershell", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop'; " + script,
                within=within)


def attributes(path):
    return f"{os.stat(path).st_file_attributes:#x}" if WINDOWS else ""


def work(top, storage, mounted, outside):
    phone = lambda *p: os.path.join(storage, *p)  # noqa: E731
    here = lambda *p: os.path.join(mounted, *p)  # noqa: E731
    visible = lambda folder: sorted(n for n in os.listdir(folder) if n != ".metadata_never_index")  # noqa: E731

    check("listed", lambda: visible(mounted) == ["DCIM", "Download", "notes.txt"], 20)
    check("a folder listed", lambda: visible(here("DCIM")) == ["photo.jpg"], 10)
    check("its size known before it's read", lambda: os.path.getsize(here("DCIM", "photo.jpg")) == os.path.getsize(phone("DCIM", "photo.jpg")))
    if WINDOWS:
        print("    photo.jpg's attributes before:", attributes(here("DCIM", "photo.jpg")), flush=True)
    check("opened", lambda: read(here("notes.txt")) == b"on the phone")
    check("copied out", lambda: shutil.copyfile(here("DCIM", "photo.jpg"), os.path.join(outside, "p.jpg")) and
          read(os.path.join(outside, "p.jpg")) == read(phone("DCIM", "photo.jpg")))
    if WINDOWS:
        print("    photo.jpg's attributes after:", attributes(here("DCIM", "photo.jpg")), flush=True)

    fresh = os.urandom(3_000_000)
    write(os.path.join(outside, "new.bin"), fresh)
    check("copied in", lambda: shutil.copyfile(os.path.join(outside, "new.bin"), here("new.bin")))
    check("and on the phone", lambda: read(phone("new.bin")) == fresh, 30)
    check("and reads back", lambda: read(here("new.bin")) == fresh)
    time.sleep(2 if WINDOWS else 0)
    check("written over", lambda: write(here("notes.txt"), b"edited on the computer") or True)
    check("the edit is on the phone", lambda: read(phone("notes.txt")) == b"edited on the computer", 30)

    check("renamed", lambda: os.rename(here("new.bin"), here("renamed.bin")) or True)
    check("renamed on the phone", lambda: os.path.exists(phone("renamed.bin")) and not os.path.exists(phone("new.bin")), 15)
    check("a folder made", lambda: os.mkdir(here("Made here")) or True)
    check("made on the phone", lambda: os.path.isdir(phone("Made here")), 30)
    time.sleep(2 if WINDOWS else 0)
    check("moved into it", lambda: os.rename(here("renamed.bin"), here("Made here", "moved.bin")) or True)
    check("moved on the phone", lambda: read(phone("Made here", "moved.bin")) == fresh, 15)
    check("the folder renamed", lambda: os.rename(here("Made here"), here("Kept")) or True)
    check("renamed on the phone, with what's in it", lambda: read(phone("Kept", "moved.bin")) == fresh, 15)
    check("and still read", lambda: read(here("Kept", "moved.bin")) == fresh)

    # Saved as editors save: a second file, then put over the first.
    def safe_save():
        write(here("notes.txt.saving"), b"saved safely")
        os.replace(here("notes.txt.saving"), here("notes.txt"))
        return True

    check("saved through a second file", safe_save)
    check("and that is what the phone has", lambda: read(phone("notes.txt")) == b"saved safely"
          and not os.path.exists(phone("notes.txt.saving")), 20)

    check("a file deleted", lambda: os.remove(here("Kept", "moved.bin")) or True)
    check("deleted on the phone", lambda: not os.path.exists(phone("Kept", "moved.bin")), 15)
    check("a folder deleted", lambda: os.rmdir(here("Kept")) or True)
    check("folder deleted on the phone", lambda: not os.path.exists(phone("Kept")), 15)

    # Changed on the phone.
    write(phone("notes.txt"), b"changed on the phone, and longer than before")
    write(phone("Download", "arrived.txt"), b"new on the phone")
    os.remove(phone("DCIM", "photo.jpg"))
    check("a new file on the phone appears", lambda: "arrived.txt" in os.listdir(here("Download")), 20)
    def reread():
        os.listdir(mounted)
        return read(here("notes.txt")) == b"changed on the phone, and longer than before"

    check("a changed one reads anew, its folder listed again", reread, 90)
    check("one gone from the phone goes", lambda: "photo.jpg" not in os.listdir(here("DCIM")), 20)

    # Names.
    names = ["with space.txt", "été 📷.txt", "#1 100% +;&.txt", "a.b.c (2).txt"]
    for name in names:
        write(phone("Download", name), name.encode())
    check("odd names listed", lambda: set(names) <= set(os.listdir(here("Download"))), 20)
    check("and opened", lambda: all(read(here("Download", n)) == n.encode() for n in names))
    check("an odd name copied in", lambda: write(here("Download", "né #2 %20 🎵.txt"), b"mine") or True)
    check("is the same name on the phone", lambda: read(phone("Download", "né #2 %20 🎵.txt")) == b"mine", 30)
    deep = os.path.join("Download", *["a folder with quite a long name, number %d" % i for i in range(5)])
    os.makedirs(phone(deep))
    write(phone(deep, "bottom.txt"), b"deep")
    def walk_down():
        at = here("Download")
        for part in deep.split(os.sep)[1:]:
            os.listdir(at)
            at = os.path.join(at, part)
        os.listdir(at)
        return read(os.path.join(at, "bottom.txt")) == b"deep"

    check("a long way down, a folder at a time", walk_down, 20)

    os.mkdir(phone("Many"))
    for i in range(1000):
        write(phone("Many", f"IMG_{i:04}.jpg"), b"x")
    check("a new folder seen", lambda: "Many" in os.listdir(mounted), 20)
    check("1000 files listed", lambda: len(os.listdir(here("Many"))) == 1000, 20)

    if WINDOWS:
        windows_only(phone, here, outside)
    else:
        mac_only(phone, here, outside)
    big(phone, here, outside)


def windows_only(phone, here, outside):
    write(phone("Download", "what\ua789 now\uff1f.txt"), b"colon")  # "what: now?.txt" to the computer
    check("a name Windows can't have is shown another way", lambda: "what_ now_.txt" in os.listdir(here("Download")), 20)
    check("and opens", lambda: read(here("Download", "what_ now_.txt")) == b"colon")
    check("renaming it renames the phone's", lambda: os.rename(here("Download", "what_ now_.txt"), here("Download", "plain.txt")) or
          (os.path.exists(phone("Download", "plain.txt")) and not os.path.exists(phone("Download", "what\ua789 now\uff1f.txt"))), 10)

    ps = lambda p: "'" + p.replace("'", "''") + "'"  # noqa: E731
    write(phone("Download", "for explorer.txt"), os.urandom(100_000))
    check("seen", lambda: "for explorer.txt" in os.listdir(here("Download")), 20)
    check("Explorer's own copy (Shell.Application)", lambda: powershell(
        f"$s = New-Object -ComObject Shell.Application; $s.Namespace({ps(outside)}).CopyHere({ps(here('Download', 'for explorer.txt'))}, 1556); Start-Sleep 3")
        and read(os.path.join(outside, "for explorer.txt")) == read(phone("Download", "for explorer.txt")), 20)
    write(os.path.join(outside, "pasted.txt"), b"pasted by Explorer")
    check("Explorer's own copy in", lambda: powershell(
        f"$s = New-Object -ComObject Shell.Application; $s.Namespace({ps(here('Download'))}).CopyHere({ps(os.path.join(outside, 'pasted.txt'))}, 1556); Start-Sleep 3"))
    check("is on the phone", lambda: read(phone("Download", "pasted.txt")) == b"pasted by Explorer", 30)

    def bin_holds():
        done = subprocess.run(["powershell", "-NoProfile", "-Command",
                               "(New-Object -ComObject Shell.Application).Namespace(10).Items() | % { $_.Name + '|' + $_.Size }"],
                              capture_output=True, text=True, timeout=60)
        return done.stdout

    for name, opened in (("binned unopened.txt", False), ("binned opened.txt", True)):
        write(phone("Download", name), name.encode() * 100)
        check(f"{name}: seen", lambda: name in os.listdir(here("Download")), 20)
        if opened:
            read(here("Download", name))
        check(f"{name}: sent to the Recycle Bin", lambda: powershell(
            "Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("
            f"{ps(here('Download', name))}, 'OnlyErrorDialogs', 'SendToRecycleBin')"))
        check(f"{name}: in the bin, whole", lambda: f"{name.removesuffix('.txt')}" in bin_holds() and
              f"|{len(name.encode()) * 100}" in bin_holds())
        check(f"{name}: gone from the phone", lambda: not os.path.exists(phone("Download", name)), 15)
    write(phone("Download", "unopened.txt"), b"deleted without being opened")
    check("seen", lambda: "unopened.txt" in os.listdir(here("Download")), 20)
    check("a file never opened deleted", lambda: os.remove(here("Download", "unopened.txt")) or True)
    check("gone from the phone a moment later", lambda: not os.path.exists(phone("Download", "unopened.txt")), 15)
    # Opened through folders never looked in.
    os.makedirs(phone("x", "y", "z"))
    write(phone("x", "y", "z", "f.txt"), b"straight there")
    check("seen", lambda: "x" in os.listdir(here()), 20)
    check("opened through folders never listed", lambda: read(here("x", "y", "z", "f.txt")) == b"straight there")
    write(phone("Download", "moved out.txt"), b"moved away, never opened")
    check("seen", lambda: "moved out.txt" in os.listdir(here("Download")), 20)
    out = os.path.join(outside, "moved out.txt")
    check("moved out of the folder without being opened", lambda: tool("cmd", "/c", "move", here("Download", "moved out.txt"), out))
    time.sleep(2)

    def moved():
        try:
            return repr(read(out))
        except OSError as error:
            return f"unreadable ({error})"

    print("    moved out: reads", moved(), " still on the phone:", os.path.exists(phone("Download", "moved out.txt")), flush=True)
    check("nothing lost by moving it out", lambda: os.path.exists(phone("Download", "moved out.txt"))
          or read(out) == b"moved away, never opened")


def locked_out(folder):
    """What another account on this Mac could learn from `mount` and `ps`, and do with it."""
    password = folder.server.password
    mounts = subprocess.run(["/sbin/mount"], capture_output=True, text=True).stdout
    running = subprocess.run(["/bin/ps", "-axww", "-o", "command"], capture_output=True, text=True).stdout
    line = next(line for line in mounts.splitlines() if "handset-probe" in line)
    print("    mount says:", line.replace(folder.server.http.secret, "<secret>"), flush=True)
    print("    ps shows:", [c.replace(folder.server.http.secret, "<secret>") for c in running.splitlines() if "webdav" in c], flush=True)
    check("the password is in neither", lambda: password and password not in mounts and password not in running)
    url = urlsplit(folder.server.url)  # (which `mount` gives whole)
    for method, path in (("PROPFIND", url.path), ("GET", url.path + "notes.txt")):
        def turned_away():
            connection = http.client.HTTPConnection("127.0.0.1", url.port, timeout=10)
            connection.request(method, path, headers={"Depth": "1"})
            answer = connection.getresponse()
            return answer.status == 401 and not answer.read()

        check(f"that address alone: {method} is turned away", turned_away)
    check("another account can't read the folder", lambda: not tool(
        "sudo", "-n", "-u", "nobody", "/bin/cat", os.path.join(folder.mountpoint, "notes.txt")))


def mac_only(phone, here, outside):
    source = os.path.join(outside, "tagged.txt")
    write(source, b"with attributes")
    tool("xattr", "-w", "com.example.tag", "blue", source)
    check("cp with attributes", lambda: tool("cp", source, here("tagged.txt")))
    check("ditto", lambda: tool("ditto", source, here("Download", "dittoed.txt")))
    check("on the phone", lambda: read(phone("tagged.txt")) == b"with attributes" and
          read(phone("Download", "dittoed.txt")) == b"with attributes", 30)
    print("    litter shown in the folder:", [n for n in os.listdir(here()) if n.startswith(".")], flush=True)
    left = [n for _, folders, files in os.walk(phone()) for n in folders + files if n.startswith(".")]
    check("none of the Mac's litter on the phone", lambda: not left)
    check("mv", lambda: tool("mv", here("tagged.txt"), here("Download", "mv.txt")) and os.path.exists(phone("Download", "mv.txt")), 10)
    check("rm -r of a folder with things in it", lambda: os.makedirs(phone("Full", "in")) or write(phone("Full", "in", "x"), b"x") or True)
    check("seen", lambda: "Full" in os.listdir(here()), 20)
    check("rm -r", lambda: tool("rm", "-r", here("Full")) and not os.path.exists(phone("Full")), 15)

    def finder(script):
        return tool("osascript", "-e", f'with timeout of 25 seconds\ntell application "Finder" to {script}\nend timeout', within=40)

    print("    Finder itself (may not be allowed on a build machine):", flush=True)
    check("Finder copies out", lambda: finder(f'duplicate (POSIX file "{here("notes.txt")}" as alias) to '
          f'(POSIX file "{outside}" as alias) with replacing') and os.path.exists(os.path.join(outside, "notes.txt")))
    write(os.path.join(outside, "from finder.txt"), b"Finder's")
    check("Finder copies in", lambda: finder(f'duplicate (POSIX file "{os.path.join(outside, "from finder.txt")}" as alias) '
          f'to (POSIX file "{here("Download")}" as alias)') and read(phone("Download", "from finder.txt")) == b"Finder's")


def big(phone, here, outside):
    size = BIG_MB << 20
    block = os.urandom(1 << 20)
    with open(phone("big.bin"), "wb") as file:
        for i in range(BIG_MB):
            file.write(i.to_bytes(4, "big") + block[4:])
    want = digest(phone("big.bin"))
    check("the big file seen", lambda: "big.bin" in os.listdir(here()) and os.path.getsize(here("big.bin")) == size, 30)
    began = time.monotonic()
    out = os.path.join(outside, "big.bin")
    check(f"{BIG_MB} MB copied out", lambda: shutil.copyfile(here("big.bin"), out) and digest(out) == want)
    took = time.monotonic() - began
    print(f"    out: {size / 1e6 / took:.0f} MB/s", flush=True)
    began = time.monotonic()
    if not check(f"{BIG_MB} MB copied in", lambda: shutil.copyfile(out, here("big back.bin"))):
        return
    check("and all on the phone", lambda: os.path.getsize(phone("big back.bin")) == size and digest(phone("big back.bin")) == want, 60)
    took = time.monotonic() - began
    print(f"    in: {size / 1e6 / took:.0f} MB/s", flush=True)


def mounted_there(mounted):
    if MAC:
        return "handset-probe" in subprocess.run(["/sbin/mount"], capture_output=True, text=True).stdout
    return os.path.exists(mounted)


def main():
    faulthandler.dump_traceback_later(360, exit=True)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    top = tempfile.mkdtemp(prefix="handset-probe-")
    storage, outside = os.path.join(top, "phone"), os.path.join(top, "outside")
    mounted = os.path.join(top, "Phones", "Test Phone")
    os.makedirs(os.path.join(storage, "DCIM"))
    os.makedirs(os.path.join(storage, "Download"))
    os.makedirs(outside)
    write(os.path.join(storage, "DCIM", "photo.jpg"), b"\xff\xd8" + os.urandom(1_000_000))
    write(os.path.join(storage, "notes.txt"), b"on the phone")
    kind = MacFolder if MAC else WindowsFolder
    prompt = phonedav._answering if MAC else None

    def answering(command, *more, **kw):  # said here: which way the password got to macOS
        code, said = prompt(command, *more, **kw)
        print(f"    mount_webdav -i on a terminal: exit {code}, said {said!r}", flush=True)
        return code, said

    if MAC:
        phonedav._answering = answering

    phone = FolderPhone(storage)
    folder = kind(phone, mounted, os.path.join(top, "cache"))
    began = time.monotonic()
    problem = folder.start()
    took = time.monotonic() - began
    print(f"started in {took:.1f} s:", problem or folder.mountpoint, flush=True)
    check("without a wait", lambda: took < 10)
    check("mounted", lambda: problem is None)
    if problem is None:
        if MAC:
            locked_out(folder)
        try:
            work(top, storage, folder.mountpoint, outside)
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stdout)
            check("the work went through", lambda: False)
        began = time.monotonic()
        folder.stop()
        print(f"stopped in {time.monotonic() - began:.1f} s", flush=True)
        check("nothing mounted after", lambda: not mounted_there(mounted), 5)
        if os.path.isdir(mounted):
            print("    left behind:", [os.path.relpath(os.path.join(r, n), mounted) for r, d, f in os.walk(mounted) for n in d + f][:30])
        check("its folder gone", lambda: not os.path.exists(mounted))
        check("the phone let go", lambda: phone.stopped)
        if WINDOWS:
            print("    said:", [e for e in folder.said if e.get("event") != "ready"], flush=True)

    # A phone that refuses, then goes: nothing unsent is thrown away.
    phone = FolderPhone(storage)
    folder = kind(phone, mounted, os.path.join(top, "cache"))
    if MAC:  # the other way in, should the prompt ever change: through a pipe
        phonedav._answering = lambda *_: (1, "not tried")
    began = time.monotonic()
    problem = folder.start()
    print(f"started again in {time.monotonic() - began:.1f} s", flush=True)
    if check("mounted again", lambda: problem is None):
        where = folder.mountpoint
        check("listed again", lambda: "notes.txt" in os.listdir(where), 20)
        phone.refuses = True

        def refused(what):
            try:
                what()
            except OSError as error:
                print("    refused:", error, flush=True)
                return True
            return False

        if WINDOWS:
            check("a file made while the phone refuses", lambda: write(os.path.join(where, "unsent.txt"), b"not on the phone yet") or True)
            read(os.path.join(where, "notes.txt"))  # all here: the phone is asked before it goes
            check("a delete the phone refuses is refused", lambda: refused(lambda: os.remove(os.path.join(where, "notes.txt"))))
            check("and a rename", lambda: refused(lambda: os.rename(os.path.join(where, "notes.txt"), os.path.join(where, "other.txt"))))
            time.sleep(3)
            folder.stop()
            print("    said:", [e for e in folder.said if e.get("event") != "ready"], flush=True)
            check("the unsent file is still here", lambda: read(os.path.join(mounted, "unsent.txt")) == b"not on the phone yet")
            check("and only it", lambda: os.listdir(mounted) == ["unsent.txt"])
            phone = FolderPhone(storage)
            folder = kind(phone, mounted, os.path.join(top, "cache"))
            if check("mounted over it", lambda: folder.start() is None):
                check("what was left is sent", lambda: read(os.path.join(storage, "unsent.txt")) == b"not on the phone yet", 20)
                folder.stop()
                check("and the folder goes", lambda: not os.path.exists(mounted))
        else:
            check("a copy in the phone refuses says so", lambda: refused(lambda: write(os.path.join(where, "unsent.txt"), b"x" * 100_000)))
            print("    the phone has it:", os.path.exists(os.path.join(storage, "unsent.txt")), flush=True)
            phone.stopped = True
            folder.server.dav.stopped.set()  # the phone goes, mid-mount
            began = time.monotonic()
            check("a phone gone answers with an error", lambda: refused(lambda: os.listdir(os.path.join(where, "Many"))))
            check("quickly", lambda: time.monotonic() - began < 10)
            folder.stop()
            check("nothing mounted after that", lambda: not mounted_there(where), 5)

    failed = [words for ok, words in results if not ok]
    print(f"\n{len(results) - len(failed)} of {len(results)} passed" + (f"; failed: {'; '.join(failed)}" if failed else ""))
    shutil.rmtree(top, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
