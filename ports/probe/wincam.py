"""The Windows webcam (win/camera, handset/wincam.py), tried on a Windows machine: registered as
an ordinary user would, frames written here, the camera read through DirectShow by other programs
(ffmpeg, Chrome, Edge).

    python ports/probe/wincam.py FOLDER_FOR_WHAT_IT_SEES

COM ignores a user's own registrations in an elevated process, and test machines run elevated, so
it starts itself again at medium integrity, as a person's programs run, and does everything there.
Needs HANDSET_CAMERA (the DLL) and ffmpeg on PATH (or FFMPEG)."""

from __future__ import annotations

import ctypes
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from handset import wincam  # noqa: E402

NAME = "Probe phone camera"
FFMPEG = os.environ.get("FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
WIDTH, HEIGHT = wincam.SIZE
ROW = WIDTH * 2
FAILED: list[str] = []


def check(ok: bool, what: str):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        FAILED.append(what)


# ---- At medium integrity ---------------------------------------------------------------------

def integrity() -> str:
    out = subprocess.run(["whoami", "/groups"], capture_output=True, text=True, timeout=30).stdout
    for line in out.splitlines():
        if "Mandatory Level" in line:
            return line.split("\\", 1)[1].split("  ")[0]
    return "?"


def as_ordinary_user(args: list[str], seconds: int) -> int:
    """This script again, with the administrators' rights taken off the token and its
    integrity put at medium: what a person's own programs have."""
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE

    def must(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    class SidAttributes(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

    class Startup(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("r1", wintypes.LPWSTR), ("desktop", wintypes.LPWSTR),
                    ("title", wintypes.LPWSTR), ("x", wintypes.DWORD * 8), ("show", wintypes.WORD),
                    ("r2", wintypes.WORD), ("r3", ctypes.c_void_p), ("std", wintypes.HANDLE * 3)]

    class Process(ctypes.Structure):
        _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                    ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]

    token, restricted = wintypes.HANDLE(), wintypes.HANDLE()
    must(advapi.OpenProcessToken(wintypes.HANDLE(kernel.GetCurrentProcess()), 0xF01FF, ctypes.byref(token)))
    must(advapi.CreateRestrictedToken(token, 0x4, 0, None, 0, None, 0, None, ctypes.byref(restricted)))  # LUA_TOKEN
    sid = ctypes.c_void_p()
    must(advapi.ConvertStringSidToSidW("S-1-16-8192", ctypes.byref(sid)))
    label = SidAttributes(sid, 0x20)
    must(advapi.SetTokenInformation(restricted, 25, ctypes.byref(label), ctypes.sizeof(label) + 12))
    # The elevated token's default access list names only administrators: the user put in it.
    who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                         timeout=30).stdout.strip().split(",")[1].strip('"')
    descriptor = ctypes.c_void_p()
    must(advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"D:(A;;GA;;;{who})(A;;GA;;;SY)", 1, ctypes.byref(descriptor), None))
    present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
    must(advapi.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)))
    must(advapi.SetTokenInformation(restricted, 6, ctypes.byref(dacl), ctypes.sizeof(dacl)))

    startup, process = Startup(), Process()
    startup.cb = ctypes.sizeof(startup)
    line = ctypes.create_unicode_buffer(subprocess.list2cmdline([sys.executable, os.path.abspath(__file__), *args]))
    must(advapi.CreateProcessAsUserW(restricted, None, line, None, None, False, 0, None, os.getcwd(),
                                     ctypes.byref(startup), ctypes.byref(process)))
    if kernel.WaitForSingleObject(process.process, seconds * 1000):
        kernel.TerminateProcess(process.process, 1)
        print("FAIL  the ordinary user's run took too long")
        return 1
    code = wintypes.DWORD()
    kernel.GetExitCodeProcess(process.process, ctypes.byref(code))
    return code.value


# ---- Frames ----------------------------------------------------------------------------------

def frame(number: int) -> bytes:
    """Grey, a bar that moves, a red square, and the frame's number in sixteen blocks of black
    or white along the top and again along the bottom (two numbers that differ: a torn frame)."""
    row = bytearray(bytes([120, 128]) * WIDTH)
    bar = (number * 8) % (WIDTH - 32)
    row[bar * 2:(bar + 32) * 2] = bytes([200, 128]) * 32
    picture = bytearray(bytes(row) * HEIGHT)
    for y in range(300, 400):
        picture[y * ROW + 100 * 2:y * ROW + 200 * 2] = bytes([81, 90, 81, 240]) * 50
    blocks = b"".join(bytes([235 if number >> bit & 1 else 16, 128]) * 64 for bit in range(16))
    blocks += bytes([120, 128]) * (WIDTH - 16 * 64)
    for first in (0, HEIGHT - 32):
        picture[first * ROW:(first + 32) * ROW] = blocks * 32
    return bytes(picture)


def number_at(picture: bytes, y: int) -> int:
    return sum((picture[y * ROW + (bit * 64 + 32) * 2] > 128) << bit for bit in range(16))


class Writer(threading.Thread):
    """Writes frames at 30 a second while `writing`, and notes what watched() says."""

    def __init__(self):
        super().__init__(daemon=True)
        self.shared = wincam.Shared.create()
        self.writing = True
        self.done = False
        self.number = 0
        self.watched: list[tuple[float, bool]] = []

    def run(self):
        due = time.monotonic()
        while not self.done:
            if self.writing:
                self.number += 1
                self.shared.write(frame(self.number & 0xFFFF))
            self.watched.append((time.monotonic(), self.shared.watched()))
            due += 1 / 30
            time.sleep(max(0.0, due - time.monotonic()))


# ---- ffmpeg ----------------------------------------------------------------------------------

def devices() -> str:
    return subprocess.run([FFMPEG, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                          capture_output=True, text=True, errors="replace", timeout=60).stderr


def read_command(seconds: float, to: str) -> list[str]:
    return [FFMPEG, "-hide_banner", "-nostdin", "-f", "dshow", "-rtbufsize", "500M", "-i", f"video={NAME}",
            "-t", str(seconds), "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuyv422", "-y", to]


def frames_of(path: str):
    with open(path, "rb") as file:
        while len(picture := file.read(wincam.FRAME)) == wincam.FRAME:
            yield picture


def capture(seconds: float, folder: str, label: str) -> tuple[list[bytes], str]:
    """`seconds` of the camera through ffmpeg's DirectShow input: a little of each frame."""
    to = os.path.join(folder, label + ".yuv")
    try:
        done = subprocess.run(read_command(seconds, to), capture_output=True, text=True, errors="replace",
                              timeout=seconds + 30)
        said = done.stderr
    except subprocess.TimeoutExpired as error:
        said = f"ffmpeg didn't end: {error.stderr}"
    got = list(frames_of(to)) if os.path.exists(to) else []
    if os.path.exists(to):
        os.unlink(to)
    return got, said


def is_black(picture: bytes) -> bool:
    return picture[0::2].count(16) == WIDTH * HEIGHT and picture[1::2].count(128) == WIDTH * HEIGHT


def judge(got: list[bytes], seconds: float, label: str):
    numbers = [number_at(p, 16) for p in got]
    torn = sum(number_at(p, 16) != number_at(p, HEIGHT - 16) for p in got)
    fps = len(got) / seconds
    fresh = len(set(numbers))
    print(f"      {label}: {len(got)} frames in {seconds} s ({fps:.1f} a second), {fresh} different, "
          f"{torn} torn, numbers {numbers[:4]}..{numbers[-3:]}")
    check(27 <= fps <= 32, f"{label}: about 30 frames a second")
    check(fresh >= seconds * 25, f"{label}: the picture moves with the writer")
    check(torn == 0, f"{label}: no frame half written")
    check(numbers == sorted(numbers), f"{label}: never an older frame after a newer one")
    if got:
        red = got[-1][350 * ROW + 150 * 2:350 * ROW + 150 * 2 + 4]
        check(bytes(red) == bytes([81, 90, 81, 240]), f"{label}: the red square is as written ({list(red)})")


# ---- Chrome and Edge -------------------------------------------------------------------------

PAGE = """<!doctype html><video autoplay playsinline muted></video><canvas width=1280 height=720></canvas><script>
const say = what => fetch('/said', {method: 'POST', body: JSON.stringify(what)});
(async () => {
  try {
    let list = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'videoinput');
    if (!list.some(d => d.label)) {
      try { (await navigator.mediaDevices.getUserMedia({video: true})).getTracks().forEach(t => t.stop()) } catch (e) {}
      list = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'videoinput');
    }
    const ours = list.find(d => d.label.includes('NAME'));
    if (!ours) return say({cameras: list.map(d => d.label), found: false});
    const stream = await navigator.mediaDevices.getUserMedia(
      {video: {deviceId: {exact: ours.deviceId}, width: 1280, height: 720}});
    const video = document.querySelector('video');
    video.srcObject = stream;
    await video.play();
    let frames = 0;
    const count = () => { frames++; video.requestVideoFrameCallback(count) };
    video.requestVideoFrameCallback(count);
    await new Promise(r => setTimeout(r, 4000));
    const g = document.querySelector('canvas').getContext('2d');
    g.drawImage(video, 0, 0);
    say({cameras: list.map(d => d.label), found: true, frames, seconds: 4,
         width: video.videoWidth, height: video.videoHeight,
         red: [...g.getImageData(150, 350, 1, 1).data],
         grey: [...g.getImageData(640, 500, 1, 1).data]});
  } catch (e) { say({error: String(e)}) }
})();
</script>""".replace("NAME", NAME)


def browser(program: str, label: str, writer: Writer, folder: str):
    said: list[dict] = []
    heard = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE.encode())

        def do_POST(self):
            said.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()
            heard.set()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    profile = tempfile.mkdtemp(dir=folder)
    process = subprocess.Popen(
        [program, "--headless=new", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
         "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required",
         f"http://127.0.0.1:{server.server_address[1]}/"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    heard.wait(45)
    watched = writer.shared.watched()
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=30)
    server.shutdown()
    print(f"      {label}: {said[0] if said else 'said nothing'}")
    seen = said[0] if said else {}
    check(bool(seen.get("found")), f"{label} lists the camera")
    red = seen.get("red") or [0, 0, 0]
    check(seen.get("frames", 0) >= 80 and red[0] > 180 and red[1] < 70 and red[2] < 70,
          f"{label} plays its picture")
    print(f"      watched() as {label} finished: {watched}")


# ---- The run ---------------------------------------------------------------------------------

def inside(folder: str) -> int:
    os.makedirs(folder, exist_ok=True)
    print(f"      running at: {integrity()}")
    check("Medium" in integrity(), "at medium integrity, as a person's programs run")
    wincam.unregister()
    check(NAME not in devices(), "not listed before it's registered")
    why = wincam.register(NAME)
    check(why is None, f"registered ({why or 'no complaint'})")
    listed = devices()
    check(NAME in listed, "ffmpeg's DirectShow list has it")
    print("\n".join("      " + line for line in listed.splitlines() if "dshow" in line))
    options = subprocess.run([FFMPEG, "-hide_banner", "-list_options", "true", "-f", "dshow", "-i", f"video={NAME}"],
                             capture_output=True, text=True, errors="replace", timeout=60).stderr
    print("\n".join("      " + line for line in options.splitlines() if "dshow" in line))

    got, said = capture(2, folder, "nobody")
    check(bool(got) and all(map(is_black, got)), f"black with no Handset running ({len(got)} frames)")
    if not got:
        print(said[-3000:])

    # An app that opened the camera before Handset started: its picture comes once it does.
    late: list[Writer] = []
    timer = threading.Timer(3, lambda: (late.append(Writer()), late[0].start()))
    timer.start()
    got, said = capture(6, folder, "late")
    check(bool(got) and is_black(got[0]) and not any(map(is_black, got[-45:])),
          f"an app already reading gets the picture once Handset starts ({len(got)} frames)")
    timer.join()
    writer = late[0]
    time.sleep(2)  # the app just gone is taken for watching for a second more
    check(not writer.shared.watched(), "watched() false while no app reads")
    start = time.monotonic()
    got, said = capture(5, folder, "moving")
    end = time.monotonic()
    judge(got, 5, "ffmpeg")
    if not got:
        print(said[-3000:])
    during = [w for t, w in writer.watched if start + 2 < t < end - 0.5]
    check(bool(during) and all(during), f"watched() true while it reads ({sum(during)}/{len(during)})")
    print(f"      the whole capture took {end - start:.1f} s for 5 s of picture")
    time.sleep(2)
    check(not writer.shared.watched(), "watched() false once it has closed")

    # Two programs at once, each with a filter of its own.
    paths = [os.path.join(folder, f"two-{n}.yuv") for n in (1, 2)]
    both = [subprocess.Popen(read_command(3, path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for path in paths]
    for process, path in zip(both, paths):
        try:
            process.wait(40)
        except subprocess.TimeoutExpired:
            process.kill()
        count = os.path.getsize(path) // wincam.FRAME if os.path.exists(path) else 0
        check(count >= 80, f"two at once: {count} frames")
        if os.path.exists(path):
            os.unlink(path)

    # The writer stops while an app is reading: black within a second or so.
    timer = threading.Timer(3, lambda: setattr(writer, "writing", False))
    timer.start()
    got, said = capture(7, folder, "stopping")
    blacks = [is_black(p) for p in got]
    check(bool(got) and not blacks[0] and all(blacks[-45:]),
          f"black once the writer stops ({blacks.count(True)} of {len(got)} frames black)")
    writer.writing = True

    for program, label in ((r"C:\Program Files\Google\Chrome\Application\chrome.exe", "Chrome"),
                           (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "Edge")):
        if os.path.exists(program):
            browser(program, label, writer, folder)
        else:
            print(f"      no {label} here")

    writer.done = True
    writer.join(5)
    writer.shared.close()
    got, said = capture(2, folder, "closed")
    check(bool(got) and all(map(is_black, got)), f"black after close() ({len(got)} frames)")

    thirty_two = r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"
    if os.path.exists(os.path.join(os.path.dirname(wincam.dll_path()), wincam.DLL32)):
        done = subprocess.run(
            [thirty_two, "-NoProfile", "-Command",
             "$c=[Activator]::CreateInstance([type]::GetTypeFromCLSID([guid]'daf84e18-d64f-4c30-ba9b-619c05e581d5'));"
             "if($c){'made'}"], capture_output=True, text=True, timeout=60)
        check("made" in done.stdout, f"a 32-bit program can create the 32-bit filter {done.stderr[:200]}")

    wincam.unregister()
    check(NAME not in devices(), "gone from the list once unregistered")
    print(f"{len(FAILED)} failed", flush=True)
    return 1 if FAILED else 0


def main() -> int:
    if sys.argv[1:2] == ["--inside"]:
        folder = sys.argv[2]
        with open(os.path.join(folder, "log.txt"), "w", buffering=1, encoding="utf-8") as log:
            sys.stdout = sys.stderr = log
            try:
                return inside(folder)
            except BaseException:
                import traceback

                traceback.print_exc()
                return 1
    folder = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "cam-seen")
    os.makedirs(folder, exist_ok=True)
    print(f"this process is at: {integrity()}")
    code = as_ordinary_user(["--inside", folder], 420)
    try:
        with open(os.path.join(folder, "log.txt"), encoding="utf-8") as log:
            print(log.read())
    except OSError:
        print("FAIL  nothing was written by the ordinary user's run")
        return 1
    # For the record: what the elevated process sees of a registration made for the user.
    wincam.register(NAME)
    print(f"elevated, ffmpeg lists it: {NAME in devices()}")
    wincam.unregister()
    return code


if __name__ == "__main__":
    sys.exit(main())
