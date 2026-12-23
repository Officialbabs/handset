"""handset-desk.exe on a Windows machine, driven as handset/desk.py drives it, and looked at from
outside: other processes read Windows' notification history and media sessions, the taskbar is asked
where the icon is, PowerShell reads the shortcut. Prints what it saw; exits 1 if anything wasn't so.

    python ports/probe/desk.py PATH\\handset-desk.exe FOLDER
"""

import ctypes
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import winreg
import zlib
from ctypes import wintypes

APP = "io.github.Officialbabs.Handset"
OTHER = "Handset.Probe.Other"
exe = os.path.abspath(sys.argv[1])
folder = os.path.abspath(sys.argv[2])
os.makedirs(folder, exist_ok=True)
failed = []

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32")
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.RegisterWindowMessageW.restype = wintypes.UINT


def check(what, ok, seen=""):
    print(("ok   " if ok else "FAIL ") + what + (f": {seen}" if seen != "" else ""), flush=True)
    if not ok:
        failed.append(what)
    return ok


def png(path):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + bytes((30, 120, 220, 255)) * 64 for _ in range(64))
    with open(path, "wb") as file:
        file.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 6, 0, 0, 0))
                   + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def ico(path):
    size = 16
    pixels = bytes((220, 120, 30, 255)) * size * size
    image = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0) + pixels + bytes(4 * size)
    with open(path, "wb") as file:
        file.write(struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(image), 22)
                   + image)


class Helper:
    def __init__(self, *args):
        self.process = subprocess.Popen([exe, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.seen = queue.Queue()
        self.kept = []
        self.junk = []
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                self.junk.append(line)
                continue
            print("     <-", line.decode(errors="replace").strip()[:700], flush=True)
            self.seen.put(event)

    def do(self, kind, **more):
        self.process.stdin.write(json.dumps({"do": kind, **more}).encode() + b"\n")
        self.process.stdin.flush()

    def wait(self, on, wanted=lambda e: True, seconds=10):
        end = time.monotonic() + seconds
        while True:
            for event in self.kept:
                if event.get("on") == on and wanted(event):
                    self.kept.remove(event)
                    return event
            try:
                self.kept.append(self.seen.get(timeout=max(0.01, end - time.monotonic())))
            except queue.Empty:
                return None

    def problems(self, seconds=1.0):
        time.sleep(seconds)
        while not self.seen.empty():
            self.kept.append(self.seen.get())
        found = [e for e in self.kept if e.get("on") == "problem"]
        self.kept = [e for e in self.kept if e.get("on") != "problem"]
        return found


def test(*args):
    """One of the helper's --test looks, from a process of its own."""
    ran = subprocess.run([exe, "--test", *args], capture_output=True, timeout=30)
    lines = [json.loads(line) for line in ran.stdout.splitlines()]
    if ran.returncode:
        print("     --test", args, "->", ran.returncode, lines, flush=True)
    return lines[-1] if lines else {}


def toasts():
    return test("history").get("toasts", [])


def sessions():
    return test("sessions").get("sessions", [])


def session(title):
    return next((s for s in sessions() if s["title"] == title), None)


def registry():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\AppUserModelId\\" + APP) as key:
            return {name: winreg.QueryValueEx(key, name)[0] for name in ("DisplayName", "IconUri")}
    except OSError:
        return None


def desk_window(pid):
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(window, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(window, name, 64)
        if owner.value == pid and name.value == "HandsetDesk":
            found.append(window)
        return True

    user32.EnumWindows(each, 0)
    return found[0] if found else None


class Identifier(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("guid", ctypes.c_byte * 16)]


def icon_is_up(window):
    identifier = Identifier(ctypes.sizeof(Identifier), window, 1)
    rect = wintypes.RECT()
    result = shell32.Shell_NotifyIconGetRect(ctypes.byref(identifier), ctypes.byref(rect))
    return result == 0, f"0x{result & 0xffffffff:08x} at {rect.left},{rect.top} {rect.right - rect.left}x{rect.bottom - rect.top}"


icon, picture = os.path.join(folder, "handset.ico"), os.path.join(folder, "phone picture.png")
ico(icon)
png(picture)

print("--- ready")
desk = Helper("--icon", icon)
ready = desk.wait("ready", seconds=30)
check("ready is said", ready is not None, ready)
can = set((ready or {}).get("can", []))
for event in desk.problems(0.5):
    print("     problem at start:", event)
check("registered for this person", registry() == {"DisplayName": "Handset", "IconUri": icon}, registry())

print("--- notifications")
if "note" in can:
    desk.do("note", id="phone:one", app="Messages", title="Ada <1>", text="Lunch & \"talk\"?", icon=picture,
            buttons=[["accept", "Accept"], ["decline", "Decline"]], urgent=False)
    check("no problem showing", not (p := desk.problems(2)), p)
    shown = toasts()
    check("in Windows' history", len(shown) == 1 and shown[0]["group"] == "phones", shown)
    desk.do("note", id="phone:one", app="Messages", title="Ada again", text="Changed", icon="", buttons=[],
            urgent=True)
    check("no problem replacing", not (p := desk.problems(2)), p)
    shown = toasts()
    check("replaced, not added", len(shown) == 1 and "Ada again" in shown[0]["xml"], shown)
    check("the replacement is silent", shown and "silent" in shown[0]["xml"])
    desk.do("note", id="phone:two", app="Phone", title="Second", text="", icon="", buttons=[], urgent=False)
    time.sleep(1)
    check("a second beside it", len(toasts()) == 2)
    desk.do("note-gone", id="phone:one")
    time.sleep(1)
    shown = toasts()
    check("note-gone takes it", len(shown) == 1 and "Second" in shown[0]["xml"], [t["tag"] for t in shown])
    check("no problem", not (p := desk.problems(0)), p)
else:
    check("notifications can be done here", False)

print("--- now playing")
other = Helper("--test-id", OTHER)
other.wait("ready", seconds=30)
if "playing" in can:
    playing = dict(id="p1", name="Pixel", title="Probe song", artist="Someone", album="Record", art=picture,
                   playing=True, duration=200.0, position=10.0, can_next=True, can_previous=False, can_seek=True)
    desk.do("playing", **playing)
    check("no problem publishing", not (p := desk.problems(3)), p)
    seen = session("Probe song")
    check("another process sees it", seen is not None, seen or sessions())
    if seen:
        check("as told", (seen["artist"], seen["album"], seen["status"], seen["duration"]) ==
              ("Someone", "Record", 4, 200.0), seen)
        check("only the buttons allowed", seen["can"] == {"next": True, "previous": False, "seek": True}, seen["can"])
        check("it has its picture", seen["art"])
        time.sleep(7)
        later = session("Probe song")
        check("the position moves by itself", later and later["position"] > seen["position"] + 3,
              (seen["position"], later and later["position"]))
        for what, command, place in (("pause", "pause", 0), ("next", "next", 0), ("seek", "seek", 42)):
            took = test("press", "Probe song", what, str(place))
            event = desk.wait("media", lambda e: e["command"] == command, 5)
            check(f"{what} pressed comes back", event and event["id"] == "p1"
                  and (command != "seek" or abs(event["place"] - 42) < 0.1), (took, event))
        desk.do("playing", **{**playing, "playing": False, "can_seek": False})
        time.sleep(2)
        seen = session("Probe song")
        check("paused is said", seen and seen["status"] == 5 and not seen["can"]["seek"], seen)
        took = test("press", "Probe song", "play", "0")
        check("play pressed comes back", desk.wait("media", lambda e: e["command"] == "play", 5) is not None, took)
    desk.do("playing", **{**playing, "id": "p2", "title": "Second phone's song", "art": ""})
    time.sleep(3)
    titles = [(s["id"], s["title"]) for s in sessions()]
    print("     two phones, as Windows lists them:", titles)
    check("each phone has its own entry", {"Probe song", "Second phone's song"} <= {t for _, t in titles}, titles)
    took = test("press", "Second phone's song", "pause", "0")
    event = desk.wait("media", lambda e: e["id"] == "p2", 5)
    check("the second's button says whose", event is not None, (took, event))
    check("no problem", not (p := desk.problems(0)), p)
else:
    check("media controls can be done here", False)

print("--- the computer's players")
if "players" in can:
    desk.do("players", wanted=True)
    first = desk.wait("players", seconds=10)
    check("told when asked, without the phones'", first is not None and first["players"] == [], first)
    started = time.monotonic()
    other.do("playing", id="x", name="x", title="Another program's song", artist="", album="", art="",
             playing=True, duration=90.0, position=1.0, can_next=False, can_previous=False, can_seek=False)
    told = desk.wait("players", lambda e: any(p["playing"] and p["duration"] == 90 for p in e["players"]), 10)
    check("another program's shows", told is not None, (told, f"{time.monotonic() - started:.2f} s"))
    if told:
        it = told["players"][0]
        desk.do("player", id=it["id"], command="pause")
        event = other.wait("media", seconds=5)
        check("player pause reaches it", event and event["command"] == "pause", event)
        other.do("playing", id="x", name="x", title="Another program's song", artist="", album="", art="",
                 playing=False, duration=90.0, position=1.0, can_next=False, can_previous=False, can_seek=False)
        check("its pausing is told", desk.wait("players", lambda e: not any(p["playing"] for p in e["players"]), 10))
        desk.do("player", id=it["id"], command="play")
        event = other.wait("media", seconds=5)
        check("player play reaches it", event and event["command"] == "play", event)
    other.do("playing-gone", id="x")
    check("and its going is told", desk.wait("players", lambda e: e["players"] == [], 10) is not None)
    desk.do("players", wanted=False)
    check("no problem", not (p := desk.problems(0.5)), p)
else:
    check("players can be followed here", False)
if "playing" in can:
    desk.do("playing-gone", id="p1")
    desk.do("playing-gone", id="p2")
    time.sleep(3)
    left = [s for s in sessions() if s["title"] in ("Probe song", "Second phone's song")]
    check("playing-gone takes them", not left, left)

print("--- tray")
window = desk_window(desk.process.pid)
desk.do("tray", words="Handset: probe", items=[["show", "Show", None], [], ["sync", "Sync", True]])
troubles = desk.problems(2)
print("     taskbar:", bool(user32.FindWindowW("Shell_TrayWnd", None)), "problems:", troubles)
if check("its window is there", window is not None):
    check("the icon is up", *icon_is_up(window))
    # What the taskbar would send: not a real click.
    user32.PostMessageW(window, 0x8001, 0, 0x400)
    event = desk.wait("tray-pressed", seconds=5)
    check("a click opens", event and event["id"] == "open", event)
    user32.PostMessageW(window, 0x8001, 0, 0x7B)
    time.sleep(1.5)
    menu = user32.FindWindowW("#32768", None)
    check("a right click puts the menu up", bool(menu))
    for key in (0x28, 0x0D):  # down, return
        user32.PostMessageW(window, 0x100, key, 0)
        time.sleep(0.3)
    event = desk.wait("tray-pressed", seconds=5)
    check("an item chosen comes back", event and event["id"] == "show", event)
    user32.PostMessageW(window, user32.RegisterWindowMessageW("TaskbarCreated"), 0, 0)
    time.sleep(1)
    check("still up after TaskbarCreated", *icon_is_up(window))

print("--- Bluetooth (no radio here)")
print("     in ready:", sorted(can & {"gatt", "gatt-write", "gatt-read", "sound-in", "beacon"}) or "none of it")
desk.do("gatt", wanted=True)
desk.do("gatt-write", char="9b3c81d8-57b1-4a8a-b8df-0e56f7ca51c2", data="00", token=7)
done = desk.wait("gatt-done", seconds=20)
check("a write with no phone is answered, not ok", done and done["token"] == 7 and done["ok"] is False, done)
desk.do("sound-in", wanted=True, name="Nobody's phone")
said = desk.wait("sound-in", seconds=20)
print("     sound-in:", said or desk.problems(0))
desk.do("beacon", wanted=True, uuid="fe2c", data="fc128e0142")
print("     beacon:", desk.problems(3))
desk.do("beacon", wanted=False, uuid="fe2c", data="")
desk.do("sound-in", wanted=False, name="")
desk.do("gatt", wanted=False)

print("--- shortcut and window")
link = os.path.join(folder, "Probe app.lnk")
ran = subprocess.run([exe, "shortcut", "--to", link, "--target", exe, "--args", "--open \"a phone\"", "--icon", icon,
                      "--id", APP + ".probe", "--about", "A phone's app"], capture_output=True, timeout=30)
check("shortcut made, silently", ran.returncode == 0 and not ran.stdout and os.path.exists(link), ran)
script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LINK);"
          "$i = (New-Object -ComObject Shell.Application).Namespace((Split-Path $env:LINK))"
          ".ParseName((Split-Path $env:LINK -Leaf));"
          "@{id=$i.ExtendedProperty('System.AppUserModel.ID'); target=$s.TargetPath; args=$s.Arguments;"
          "icon=$s.IconLocation; about=$s.Description} | ConvertTo-Json -Compress")
read = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60,
                      env={**os.environ, "LINK": link})
print("     PowerShell reads:", read.stdout.strip(), read.stderr.strip())
check("its app id reads back", APP + ".probe" in read.stdout)
ran = subprocess.run([exe, "shortcut", "--to", "Z:\\no\\such.lnk", "--target", exe], capture_output=True, timeout=30)
check("a shortcut that can't be: exit code, no output", ran.returncode == 1 and not ran.stdout, ran)

mine = user32.CreateWindowExW(0, "STATIC", "a viewer", 0x00CF0000, 0, 0, 200, 100, None, None, None, None)
message = wintypes.MSG()


def pumped(command):
    """A program run while this window answers what it's sent."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE)
    end = time.monotonic() + 30
    while process.poll() is None and time.monotonic() < end:
        while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            user32.DispatchMessageW(ctypes.byref(message))
        time.sleep(0.01)
    return process.returncode, process.stdout.read()


code, out = pumped([exe, "window", "--hwnd", str(mine), "--id", APP + ".viewer", "--name", "Probe viewer",
                    "--command", f"\"{exe}\" --open", "--icon", icon])
check("window: another process's window, taken", code == 0 and not out, (code, out))
code, out = pumped([exe, "--test", "window", str(mine)])
read = json.loads(out.splitlines()[-1]) if out else {}
check("read back from a third process, after the setter ended",
      read.get("id") == APP + ".viewer" and read.get("name") == "Probe viewer", read)
user32.DestroyWindow(mine)

print("--- going")
desk.process.stdin.write(b"not json\n{\"do\": \"unheard-of\"}\n")
desk.process.stdin.flush()
if "note" in can:
    check("still there after junk", desk.process.poll() is None and len(toasts()) == 1)
if "playing" in can:
    desk.do("playing", id="p3", name="P", title="Left at quit", artist="", album="", art="", playing=True,
            duration=5.0, position=0.0, can_next=False, can_previous=False, can_seek=False)
    time.sleep(1)
if window:
    user32.PostMessageW(window, 0x8001, 0, 0x7B)  # quit is asked with the menu up
    time.sleep(1)
    check("the menu is up again", bool(user32.FindWindowW("#32768", None)))
started = time.monotonic()
desk.do("quit")
try:
    code = desk.process.wait(3)
except subprocess.TimeoutExpired:
    code = None
    desk.process.kill()
check("quit ends it within 3 s", code == 0, (code, f"{time.monotonic() - started:.2f} s"))
other.process.stdin.close()
try:
    code = other.process.wait(3)
except subprocess.TimeoutExpired:
    code = None
    other.process.kill()
check("a closed stdin ends it", code == 0, code)
check("nothing but JSON was printed", not desk.junk and not other.junk, desk.junk + other.junk)
time.sleep(2)
check("no notifications left", toasts() == [], toasts())
left = [s for s in sessions() if s["title"] == "Left at quit"]
check("no media session left", not left, left)
if window:
    check("no icon left", not icon_is_up(window)[0])
ran = subprocess.run([exe, "--forget"], capture_output=True, timeout=30)
check("--forget", ran.returncode == 0 and not ran.stdout and registry() is None, (ran.returncode, registry()))
shutil.rmtree(folder, ignore_errors=True)

print(f"\n{len(failed)} not so:" if failed else "\nall so", *failed, sep="\n  ")
sys.exit(1 if failed else 0)
