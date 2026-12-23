"""Does the packaged Handset work, driven from outside as a person would have it: opened with no adb,
then with one, a phone (adbd.py) coming, its screen shown, a second Handset finding the first. Needs
only Python, none of Handset's libraries.

    python packaged.py HANDSET OUT --adb FOLDER     (Google's platform-tools)"""

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

from alongside import Alongside  # beside this file

HERE = os.path.dirname(os.path.abspath(__file__))
ADB_PORT, PHONE_PORT = "5099", "5097"
WINDOWS, MAC = sys.platform == "win32", sys.platform == "darwin"
parser = argparse.ArgumentParser()
parser.add_argument("handset")
parser.add_argument("out")
parser.add_argument("--adb", required=True)
arguments = parser.parse_args()
HANDSET, OUT = os.path.abspath(arguments.handset), os.path.abspath(arguments.out)
os.makedirs(OUT, exist_ok=True)

home = tempfile.mkdtemp(prefix="handset-packaged-")
KEPT = ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME",
        "COMPUTERNAME", "USERNAME", "USER", "LOGNAME", "PATHEXT", "COMSPEC", "SystemDrive", "ProgramData")
env = {key: os.environ[key] for key in KEPT if key in os.environ}
env["PATH"] = r"C:\Windows\System32;C:\Windows" if WINDOWS else "/usr/bin:/bin"  # nothing Handset was built with
for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "FAKEADB_DIR"):
    env[key] = os.path.join(home, key.lower())
    os.makedirs(env[key], mode=0o700)
env.update(HANDSET_DEBUG="1", HANDSET_SNAPSHOT=os.path.join(OUT, "drawn.png"), ANDROID_ADB_SERVER_PORT=ADB_PORT,
           ADB_USB="0", ADB_MDNS_AUTO_CONNECT="0", HANDSET_APP_ID="io.github.Officialbabs.Handset.Packaged")
if sys.platform.startswith("linux"):  # trying this script itself out
    env.update({key: os.environ[key] for key in ("WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
                                                 "GDK_DEBUG", "GTK_A11Y", "ADW_DISABLE_PORTAL") if key in os.environ})
    env["PATH"] = home  # (/usr/bin may have an adb)
env["HANDSET_BACKGROUND"] = "1"  # though it isn't the everyday one (packaged for macOS: in the menu bar)
report = {"system": sys.platform, "steps": [], "notes": [], "errors": []}
began = time.monotonic()
running = []
alongside = Alongside(env, OUT, HANDSET, lambda *words: step(*words), report["errors"])  # where launchers and folders go
alongside.before()


def step(*words):
    line = f"{time.monotonic() - began:6.2f}  " + " ".join(str(word) for word in words)
    report["steps"].append(line)
    print(line, flush=True)


def handset(*args, name):
    out = open(os.path.join(OUT, f"{name}.log"), "wb")
    process = subprocess.Popen([HANDSET, *args], env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
    running.append(process)
    return process


def said(name):
    """What a Handset printed: to its own log on Windows, an app there having nowhere else."""
    texts = []
    for path in (os.path.join(OUT, f"{name}.log"), os.path.join(env["XDG_CACHE_HOME"], "handset.log")):
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as file:
                texts.append(file.read())
    return "\n".join(texts)


def wait(what, name, seconds, process=None):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what in said(name):
            step("it says:", what)
            return True
        if process is not None and process.poll() is not None:
            report["errors"].append(f"it ended ({process.returncode}) before it said: {what}\n{said(name)[-2500:]}")
            return False
        time.sleep(0.2)
    report["errors"].append(f"it didn't say in {seconds} s: {what}\n{said(name)[-2500:]}")
    return False


def desktop(name):
    path = os.path.join(OUT, f"{name}.png")
    try:
        if MAC:
            subprocess.run(["/usr/sbin/screencapture", "-x", path], timeout=20, check=True)
        elif WINDOWS:
            subprocess.run([r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-Command",
                            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                            "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
                            "$i=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
                            "$g=[System.Drawing.Graphics]::FromImage($i);$g.CopyFromScreen(0,0,0,0,$i.Size);"
                            f"$i.Save('{path}')"], timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        report["notes"].append(f"no picture of the desktop: {error}")


def places(name, process):
    """On Windows: whether all of each window of Handset's is over the taskbar."""
    if not WINDOWS:
        return
    import ctypes
    from ctypes import wintypes

    user, there = ctypes.windll.user32, []
    # GTK's windows go further than what's seen of them, by the shadow round it: Handset says how far.
    shadows = re.findall(r"its shadow: (\d+) (\d+) (\d+) (\d+)", said("opened") + said("without-adb"))
    shadow = [int(side) for side in shadows[-1]] if shadows else [0] * 4
    work = wintypes.RECT()
    user.SystemParametersInfoW(0x30, 0, ctypes.byref(work), 0)  # SPI_GETWORKAREA

    def each(handle, _):
        whose, box = wintypes.DWORD(), wintypes.RECT()
        user.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(whose))
        if whose.value == process.pid and user.IsWindowVisible(wintypes.HWND(handle)):
            user.GetWindowRect(wintypes.HWND(handle), ctypes.byref(box))
            there.append((box.left + shadow[0], box.top + shadow[1], box.right - shadow[2], box.bottom - shadow[3]))
        return True

    user.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(each), None)
    step(f"windows, {name}:", there, "of", (work.left, work.top, work.right, work.bottom))
    if not there:
        report["errors"].append(f"{name}: no window")
    for left, top, right, bottom in there:
        if left < work.left or top < work.top or right > work.right or bottom > work.bottom:
            report["errors"].append(f"{name}: a window at {left},{top} to {right},{bottom} isn't all over the taskbar")


def colours(path) -> int:
    """How many different colours a PNG has (8 bits a channel, its rows sampled)."""
    with open(path, "rb") as file:
        data = file.read()
    at, packed, wide, deep = 8, b"", 0, 4
    while at < len(data):
        size, kind = struct.unpack(">I4s", data[at:at + 8])
        if kind == b"IHDR":
            wide, _high, bits, colour = struct.unpack(">IIBB", data[at + 8:at + 18])
            deep = {2: 3, 6: 4}[colour] * bits // 8
        elif kind == b"IDAT":
            packed += data[at + 8:at + 8 + size]
        at += 12 + size
    raw, row = zlib.decompress(packed), 1 + wide * deep
    return len({raw[i:i + deep] for start in range(0, len(raw), row * 7) for i in range(start + 1, start + row, deep)})


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()


def opens_files():
    """In the Finder's Open With, and never what a file opens with by itself."""
    subprocess.run(["/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/"
                    "lsregister", "-f", HANDSET.partition("/Contents/")[0]], timeout=30)
    files = [os.path.join(home, name) for name in ("photo.jpg", "paper.pdf", "words.txt", "film.mp4", "many.zip", "letter.docx")]
    for path in files:
        with open(path, "wb") as file:
            file.write(b"x")
    script = f"""ObjC.import("AppKit");
        const space = $.NSWorkspace.sharedWorkspace;
        JSON.stringify({json.dumps(files)}.map(path => {{
            const file = $.NSURL.fileURLWithPath(path), first = space.URLForApplicationToOpenURL(file);
            return [first.isNil() ? "" : first.path.js, space.URLsForApplicationsToOpenURL(file).js.map(url => url.path.js)]}}))"""
    said = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script], capture_output=True, timeout=30)
    try:
        answers = json.loads(said.stdout.decode())
    except ValueError:
        report["errors"].append("what opens a file: " + said.stderr.decode(errors="replace"))
        return
    for path, (first, all_) in zip(files, answers):
        offered = any("Handset" in app for app in all_)
        step(os.path.basename(path), "opens with", os.path.basename(first) or "nothing", "- Handset", "offered" if offered else "NOT offered")
        if "Handset" in first or not offered:
            report["errors"].append(f"{os.path.basename(path)}: Handset should be offered, and never the first ({first})")


def main():
    sys.stdout.reconfigure(errors="backslashreplace")
    adb_name = "adb.exe" if WINDOWS else "adb"
    # What it finds itself to have in it.
    path = os.path.join(OUT, "check.json")
    try:
        code = subprocess.run([HANDSET, "--check", path], env=env, timeout=60, capture_output=True).returncode
        with open(path, encoding="utf-8") as file:
            report["check"] = json.load(file)
        step("what it has:", json.dumps(report["check"], ensure_ascii=False))
        if code:
            report["errors"].append(f"--check ended with {code}")
        if report["check"].get("text") != "utf-8":  # a phone's own words would come out garbled
            report["errors"].append(f"it reads text as {report['check'].get('text')}")
        if "couldn't" in report["check"]["Google's adb"]:
            report["errors"].append(report["check"]["Google's adb"])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report["errors"].append(f"--check: {error}\n{getattr(error, 'stderr', b'') or b''!r}")
    if MAC:
        opens_files()
    # Heard and answered through pipes, as its icon reader (Handset --sync-icons) must be.
    piped = subprocess.run([HANDSET, "--check", "-"], env=env, timeout=30, input="Zoë\n".encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL).stdout.decode("utf-8", "replace").strip()
    step("through pipes:", piped)
    if piped != "heard Zoë":
        report["errors"].append(f"through pipes it says {piped!r}")
    # Its iPhone helper starts here (there's no iPhone, and on Windows none of Apple's own programs).
    helper = os.path.join(os.path.dirname(HANDSET), "_internal", "handset-ios.exe") if WINDOWS else os.path.join(
        os.path.dirname(HANDSET), "..", "Frameworks", "handset-ios")
    try:
        answer = subprocess.run([helper, "apps", "--udid", "00008101-000000000000001E"], env=env, capture_output=True, timeout=30)
        words = (answer.stdout + answer.stderr).decode(errors="replace").strip()
        step("the iPhone helper, with no iPhone:", words[:300])
        if '"event"' not in words:
            report["errors"].append(f"the iPhone helper ended with {answer.returncode}: {words[:500]!r}")
    except (OSError, subprocess.SubprocessError) as error:
        report["errors"].append(f"the iPhone helper: {error}")
    # Opened with no adb on the computer: its own window, then a phone's.
    first = handset(name="opened")
    wait("no adb to reach one with", "opened", 25, first)
    time.sleep(1.5)
    desktop("opened")
    places("opened", first)
    if first.poll() is not None:
        report["errors"].append(f"opened, it ended by itself ({first.returncode})")
    stop(first)
    first = handset("--phone", "FAKE7", name="without-adb")
    wait("One thing to get first", "without-adb", 25, first)
    time.sleep(1.5)
    desktop("without-adb")
    # adb comes to where Handset keeps its own, as it does when it's fetched, and then the phone.
    tools = os.path.join(env["XDG_DATA_HOME"], "handset", "platform-tools")
    shutil.copytree(arguments.adb, tools, dirs_exist_ok=True)
    step("adb is there now")
    phone_env = {**os.environ, "FAKEADB_DIR": env["FAKEADB_DIR"], "PROBE_VIDEO": os.path.join(HERE, "phone-high.scrcpy")}
    running.append(subprocess.Popen([sys.executable, os.path.join(HERE, "adbd.py"), PHONE_PORT], env=phone_env))
    for _ in range(20):
        answer = subprocess.run([os.path.join(tools, adb_name), "connect", f"127.0.0.1:{PHONE_PORT}"], env=env, timeout=30,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()
        step("adb says:", answer.strip())
        if answer.startswith(("connected", "already")):
            break
        time.sleep(0.5)
    if wait("window shows the phone's screen", "without-adb", 30, first):
        time.sleep(1)
        drawn = os.path.join(OUT, "drawn-android.png")
        if not WINDOWS:
            import signal

            time.sleep(2)
            first.send_signal(signal.SIGUSR1)
        for _ in range(60):
            if "saved" in said("without-adb") and os.path.exists(drawn):
                break
            time.sleep(0.2)
        try:
            report["colours in what it drew"] = colours(drawn)
            step("colours in what it drew of the phone:", report["colours in what it drew"])
            if report["colours in what it drew"] < 50:
                report["errors"].append("what it drew is all but one colour")
        except (OSError, KeyError, zlib.error) as error:
            report["errors"].append(f"nothing drawn: {error}")
        desktop("phone")
        places("phone", first)
        report["drawn by"] = next((line.partition("renderer ")[2] for line in said("without-adb").splitlines()
                                   if "renderer " in line), "")
        step("drawn by", report["drawn by"])
    # A second one hands what it's asked to the first and goes. (On a Mac the Finder sees to that.)
    if not MAC:
        second = handset("--phones", name="second")
        try:
            step("a second Handset ended with", second.wait(20))
        except subprocess.TimeoutExpired:
            report["errors"].append("a second Handset stayed: it didn't find the first")
        time.sleep(3)
        desktop("phones")
        places("phones", first)
    if first.poll() is not None:
        report["errors"].append(f"it ended by itself ({first.returncode})")
    # Then with no window: what it does alongside.
    if MAC:
        stop(first)
    without = handset("--background" if MAC else "--sync", name="alongside")
    alongside.look(without)
    if WINDOWS:
        alongside.camera(handset)
    desktop("alongside")
    alongside.go(without)
    trouble = [line for line in said("without-adb").splitlines() if "Traceback" in line or "CRITICAL" in line]
    if trouble:
        report["errors"].append("\n".join(trouble[:5]) + "\n" + said("without-adb")[-2500:])
    subprocess.run([os.path.join(tools, adb_name), "kill-server"], env=env, timeout=30, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


try:
    main()
except Exception as error:  # noqa: BLE001 (it's written down)
    import traceback

    report["errors"].append(traceback.format_exc())
for process in reversed(running):
    stop(process)
log = os.path.join(env["XDG_CACHE_HOME"], "handset.log")
if os.path.exists(log):
    shutil.copy(log, os.path.join(OUT, "handset.log"))
with open(os.path.join(OUT, "packaged.json"), "w", encoding="utf-8") as file:
    json.dump(report, file, indent=1, ensure_ascii=False)
print("\n".join(report["errors"]) or "worked", flush=True)
sys.exit(1 if report["errors"] else 0)
