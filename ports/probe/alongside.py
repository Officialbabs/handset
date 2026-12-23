"""What the packaged Handset does without a window (packaged.py's second half): the fake phone's
notification, its song, its apps and its files, each looked for where the system keeps them."""

import json
import os
import subprocess
import sys
import time

WINDOWS, MAC = sys.platform == "win32", sys.platform == "darwin"
CHAT = "org.example.chat"
KEY = f"0|{CHAT}|7|null|10123"
RECORD = f"""    NotificationRecord(0x0abc: pkg={CHAT} user=UserHandle{{0}} id=7 tag=null importance=4 key={KEY}: Notification(channel=msgs))
      uid=10123 userId=0
      flags=0x10
      key={KEY}
      notification=
            extras={{
                android.title=String (Zoë)
                android.text=String (See you at 6)
            }}
      mIntercept=false
      mUpdateTimeMs=4102444800000
"""
SONG = {"event": "media", "package": CHAT, "title": "Fake Song", "artist": "Fake Singer", "album": "", "duration": 195000,
        "state": 3, "position_now": 1000, "speed": 1.0, "actions": 0x337}
# What macOS says plays, asked through Apple's own osascript (as in macdesk.py's probe).
PLAYS = """ObjC.import('Foundation');
$.NSBundle.bundleWithPath('/System/Library/PrivateFrameworks/MediaRemote.framework').load;
const R = $.NSClassFromString('MRNowPlayingRequest'), item = R.localNowPlayingItem;
const info = item.isNil() ? null : item.nowPlayingInfo;
const word = k => { const v = info.valueForKey('kMRMediaRemoteNowPlayingInfo' + k); return v.isNil() ? null : ObjC.unwrap(v) };
JSON.stringify(info === null ? {} : {app: ObjC.unwrap(R.localNowPlayingPlayerPath.client.displayName),
  title: word('Title'), artist: word('Artist'), playing: Boolean(R.localIsPlaying)})"""


class Alongside:
    def __init__(self, env, out, handset, step, errors):
        self.env, self.out, self.step, self.errors = env, out, step, errors
        self.program = handset
        self.phone = env["FAKEADB_DIR"]
        self.launchers = env["HANDSET_LAUNCHERS"] = os.path.join(out, "launchers", "Phone Apps")
        self.phones = env["HANDSET_PHONES_FOLDER"] = os.path.join(env["XDG_DATA_HOME"], "Phones")
        self.desk = os.path.join(os.path.dirname(handset), "_internal", "handset-desk.exe")

    def write(self, name, text, how="w"):
        path = os.path.join(self.phone, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, how, encoding="utf-8", newline="\n") as file:
            file.write(text)

    def until(self, what, true, seconds=25):
        """`true()`'s answer once it has one."""
        end = time.monotonic() + seconds
        seen = None
        while time.monotonic() < end:
            try:
                seen = true()
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                seen = None
                last = error
            else:
                last = None
            if seen:
                self.step("so:", what, "" if seen is True else seen)
                return seen
            time.sleep(0.3)
        self.errors.append(f"not so in {seconds} s: {what}" + (f" ({last})" if last else ""))
        self.step("NOT so:", what)
        return None

    def asked(self, *args):
        """What handset-desk.exe reads back from Windows itself (win/src/test.rs)."""
        done = subprocess.run([self.desk, "--test", *args], env=self.env, capture_output=True, timeout=20)
        lines = done.stdout.decode("utf-8", "replace").splitlines()
        return json.loads(lines[-1]) if lines else {}

    def before(self):
        """The phone, ready before Handset looks at it."""
        self.write("sdcard/Download/From the phone.txt", "a phone's words\n")
        self.write("media_helper.jsonl", json.dumps(SONG) + "\n")

    def look(self, process):
        ending = ".lnk" if WINDOWS else ".app"
        self.until("the phone's apps are among the computer's", lambda: self.names(self.launchers, ending), 40)
        self.files()
        if WINDOWS:
            # Windows' media controls need its sound service, on in every Windows but some servers.
            subprocess.run(["net", "start", "Audiosrv"], capture_output=True, timeout=30)
            self.until("Windows shows the phone's song", lambda: any("Fake Song" in json.dumps(session)
                                                                    for session in self.asked("sessions")["sessions"]))
            self.asked("press", "Fake Song", "pause")
            self.until("pressed there, the phone is told to pause", lambda: self.read("helper_commands.jsonl"), 10)
        if MAC:
            def plays():
                done = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", PLAYS], capture_output=True, timeout=20)
                words = done.stdout.decode(errors="replace").strip()
                return words if "Fake Song" in words else None

            self.until("macOS shows the phone's song", plays)
        self.write("records/" + KEY.replace("|", "_"), RECORD)
        self.write("events", f"{time.time() + 1:.3f}  1583  4118 I notification_enqueue: [10123,4118,{CHAT},7,NULL,0,"
                             "Notification(channel=msgs flags=0x10),0,1]\n", "a")
        if WINDOWS:
            self.until("Windows has the phone's notification", lambda: next(
                (t["tag"] + " " + t["xml"][:400] for t in self.asked("history")["toasts"] if "See you at 6" in t["xml"]), None), 15)
        if process.poll() is not None:
            self.errors.append(f"without a window, it ended by itself ({process.returncode})")

    @staticmethod
    def names(folder, ending):
        names = sorted(name for name in os.listdir(folder) if name.endswith(ending))
        return ", ".join(names) if len(names) >= 3 else None

    def read(self, name):
        with open(os.path.join(self.phone, name), encoding="utf-8") as file:
            return file.read().strip()

    def files(self):
        def there():
            for phone in os.listdir(self.phones):
                if "Download" in os.listdir(os.path.join(self.phones, phone)):
                    return os.path.join(self.phones, phone)

        self.folder = self.until("the phone is a folder", there)
        if not self.folder:
            return
        inside = os.path.join(self.folder, "Download")

        def words():
            with open(os.path.join(inside, "From the phone.txt"), encoding="utf-8") as file:
                return file.read().strip()

        self.until("its file reads", words)

        def written():
            with open(os.path.join(inside, "From the computer.txt"), "w", encoding="utf-8") as file:
                file.write("a computer's words")
            return True

        if self.until("a file is written there", written, 10):
            self.until("and reaches the phone", lambda: self.read("sdcard/Download/From the computer.txt") == "a computer's words")

    def camera(self, start):
        """The phone's camera as Windows' webcam: started as Handset's window starts it, its pictures
        looked for where the camera's filter takes them (wincam.py; the filter itself: probe/wincam.py)."""
        import ctypes
        import mmap
        import struct

        size = 64 + 2 * 1280 * 720 * 2
        process = start("--webcam", "FAKE7", name="webcam")
        clock = ctypes.windll.kernel32.GetTickCount64
        clock.restype = ctypes.c_uint64
        there = {}

        def offered():
            memory = there.get("memory") or mmap.mmap(-1, size, tagname="Local\\HandsetCamera")
            there["memory"] = memory
            return memory[:4] == b"HCAM" and struct.unpack_from("Q", memory, 16)[0] > 0

        def picture():
            memory = there["memory"]
            struct.pack_into("Q", memory, 32, clock())  # an app watching
            newest = struct.unpack_from("Q", memory, 16)[0] & 1
            at = 64 + newest * 1280 * 720 * 2
            colours = len(set(memory[at + 1280 * 720:at + 1280 * 720 + 20000]))
            return f"{colours} shades in part of it" if colours > 8 else None

        if self.until("the camera is offered", offered):
            self.until("watched, it shows the phone's picture", picture)
        there["memory"].close()
        for name in os.listdir(os.path.join(self.env["XDG_RUNTIME_DIR"], "handset")):
            if name.startswith("handset-camera-"):  # as Handset's window switches it off
                os.unlink(os.path.join(self.env["XDG_RUNTIME_DIR"], "handset", name))
        try:
            self.step("switched off, the webcam ended with", process.wait(10))
        except subprocess.TimeoutExpired:
            self.errors.append("switched off, the webcam stayed on")

    def go(self, process):
        """Told to go as the installer tells it, on Windows; on macOS as the system does."""
        began = time.monotonic()
        if WINDOWS:
            import ctypes

            kernel = ctypes.windll.kernel32
            kernel.OpenEventW.restype = ctypes.c_void_p
            event = kernel.OpenEventW(2, False, "Local\\HandsetGo")
            if not event or not kernel.SetEvent(ctypes.c_void_p(event)):
                self.errors.append("nothing to tell it to go by")
        else:
            process.terminate()
        try:
            process.wait(15)
            self.step(f"told to go, it went in {time.monotonic() - began:.1f} s ({process.returncode})")
        except subprocess.TimeoutExpired:
            self.errors.append("told to go, it stayed")
        if getattr(self, "folder", None):
            # (on a Mac by the list of mounts: looking in one with nothing behind it can wait, or say it's gone when it isn't)
            self.until("the folder went with it", (lambda: not os.path.exists(os.path.join(self.folder, "Download"))) if WINDOWS
                       else lambda: f"/{os.path.basename(self.folder)} (" not in subprocess.run(["/sbin/mount"], capture_output=True,
                                                                                              text=True).stdout, 10)
        subprocess.run([self.program, "--forget-all" if WINDOWS else "--forget-apps"], env=self.env, timeout=60)
        self.until("the phone's apps are gone, once asked", lambda: not os.path.exists(self.launchers), 5)
