"""Does Handset's own window work here? Runs the real app (its window, its drawing, its decoder)
against a fake phone that plays a recording, on whichever system this is, and writes down what
happened: the GTK it got, the decoder, how many frames came and were drawn, how late they were,
what the CPU spent, and pictures of the windows.

    python probe.py OUT [--decoder NAME] [--seconds N] [--adb ADB]

The phone answers in adb's place, or (--adb) as a phone does to that adb, a real one (adbd.py).
Nothing here is a real phone, and Handset's settings go in a folder of the probe's own."""

import argparse
import atexit
import ctypes
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8", errors="replace")

parser = argparse.ArgumentParser()
parser.add_argument("out")
parser.add_argument("--decoder")
parser.add_argument("--seconds", type=float, default=10)
parser.add_argument("--video", default="phone", help="which recording: phone, or phone-high (a High profile one)")
parser.add_argument("--adb", help="a real adb, which gets to the fake phone as to any")
parser.add_argument("--label", default="", help="a word for the report's name, such as how it's drawn")
parser.add_argument("--late-acks", action="store_true", help="as if Handset didn't have Windows acknowledge at once")
parser.add_argument("--quick", action="store_true", help="the measurement alone: no menu, no other window")
arguments = parser.parse_args()
OUT = os.path.abspath(arguments.out)
os.makedirs(OUT, exist_ok=True)
NAME = "-".join(filter(None, (arguments.decoder or "own", arguments.video.removeprefix("phone").strip("-"),
                               "adb" if arguments.adb else "", arguments.label)))

home = tempfile.mkdtemp(prefix="handset-probe-")
for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "FAKEADB_DIR"):
    os.environ[key] = os.path.join(home, key.lower())
    os.makedirs(os.environ[key])
if sys.platform != "linux":  # (on Linux GTK finds the display there)
    os.environ["XDG_RUNTIME_DIR"] = os.path.join(home, "run")
    os.makedirs(os.environ["XDG_RUNTIME_DIR"])
os.environ.update(HANDSET_PHONES="own", HANDSET_APP_ID="io.github.Officialbabs.Handset.Probe",
                  USBMUXD_SOCKET_ADDRESS=os.path.join(home, "no-usbmuxd"),
                  PROBE_VIDEO=os.path.join(HERE, f"{arguments.video}.scrcpy"))
if arguments.adb:
    # A server of its own, that leaves this computer's phones alone.
    os.environ.update(PATH=os.pathsep.join((os.path.dirname(os.path.abspath(arguments.adb)), os.environ["PATH"])),
                      ANDROID_ADB_SERVER_PORT="5099", ADB_USB="0", ADB_MDNS_AUTO_CONNECT="0")
else:
    with open(os.path.join(os.environ["FAKEADB_DIR"], "track"), "w") as file:
        file.write("FAKE7 device usb:1-1 product:panther model:Pixel_7 device:panther transport_id:1\n")
os.makedirs(os.path.join(os.environ["XDG_DATA_HOME"], "handset"))
with open(os.path.join(os.environ["XDG_DATA_HOME"], "handset", "scrcpy-server-v5.1"), "w") as file:
    file.write("not the real one: the fake phone plays its part")

asked = {key: os.environ[key] for key in ("GSK_RENDERER", "GDK_DEBUG", "GDK_DISABLE") if key in os.environ}
report = {"system": platform.platform(), "machine": platform.machine(), "python": platform.python_version(),
          "decoder asked": NAME, "drawing asked": asked, "steps": [], "notes": [], "errors": []}
began = time.monotonic()


def save(*unfinished):
    with open(os.path.join(OUT, f"{NAME}.json"), "w", encoding="utf-8") as file:
        json.dump({**report, "errors": report["errors"] + list(unfinished)}, file, indent=1)


def step(*words):
    line = f"{time.monotonic() - began:6.2f}  " + " ".join(str(w) for w in words)
    report["steps"].append(line)
    print(line, flush=True)
    save("it ended here, before it was done")  # what's left if it crashes or hangs


def failed(kind, value, trace):
    text = "".join(traceback.format_exception(kind, value, trace))
    report["errors"].append(text)
    print(text, file=sys.stderr, flush=True)


sys.excepthook = failed

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
from gi.repository import Adw, Gdk, GLib, Graphene, Gst, Gtk  # noqa: E402

report["gtk"] = f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}"
report["libadwaita"] = Adw.VERSION_S
Gst.init(None)
report["gstreamer"] = Gst.version_string()
step("GTK", report["gtk"], "libadwaita", report["libadwaita"], report["gstreamer"])

from handset import android, decoder  # noqa: E402

FAKE = [sys.executable, os.path.join(HERE, "phone.py")]
PORT = 5097
if arguments.adb:
    daemon = subprocess.Popen([sys.executable, os.path.join(HERE, "adbd.py"), str(PORT)])
    atexit.register(daemon.kill)
else:
    android.adb_binary = lambda: FAKE[0]
    android.adb_command = lambda serial, *args: FAKE + (["-s", serial] if serial else []) + list(args)

CANDIDATES = ("vtdec_hw", "vtdec", "d3d12h264dec", "d3d11h264dec", "mfh264dec", "vah264dec", "avdec_h264", "openh264dec")
report["decoders here"] = [name for name in CANDIDATES if Gst.ElementFactory.find(name)]
if arguments.decoder:
    decoder.DECODERS["h264"] = (arguments.decoder,)
report["adb"] = android.adb_binary()
if arguments.late_acks:
    android.system.prompt = lambda _sock: None
report["decoder"] = decoder.decoder("h264")
step("decoders here:", report["decoders here"], "using", report["decoder"])

lateness = []  # milliseconds from a packet's coming to its frame's leaving the decoder
start_decoder = decoder.Decoder.start


def start_measured(self):
    started = start_decoder(self)
    if started:
        pipeline = self.pipeline

        def probe(_pad, info):
            buffer, clock = info.get_buffer(), pipeline.get_clock()
            if clock and buffer.pts != Gst.CLOCK_TIME_NONE:
                lateness.append((clock.get_time() - pipeline.get_base_time() - buffer.pts) / 1e6)
            return Gst.PadProbeReturn.OK

        pipeline.get_by_name("sink").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, probe)
        report["decoder object"] = self.codec
        measured.append(self)
    return started


measured = []
decoder.Decoder.start = start_measured
came = []  # when each packet came to the decoder
push = decoder.Decoder.push
decoder.Decoder.push = lambda self, data: came.append(time.monotonic()) or push(self, data)
from handset.__main__ import App  # noqa: E402

app = App()
painted = [0]
painting = []  # milliseconds each drawing of the window took


def of_screen(name):
    """A picture of the real screen, as the person would see it."""
    path = os.path.join(OUT, f"{NAME}-{name}-desktop.png")
    try:
        if sys.platform == "darwin":
            subprocess.run(["/usr/sbin/screencapture", "-x", path], timeout=20, check=True)
        elif sys.platform == "win32":
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                            "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
                            "$i=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
                            "$g=[System.Drawing.Graphics]::FromImage($i);$g.CopyFromScreen(0,0,0,0,$i.Size);"
                            f"$i.Save('{path}')"], timeout=15, check=True)
        else:
            return
        step("the desktop's picture:", os.path.basename(path), os.path.getsize(path))
    except (OSError, subprocess.SubprocessError) as error:
        report["notes"].append(f"no picture of the desktop: {error}")


def of_window(window, name, tries=40):
    """What GTK draws of a window, by its own renderer. A window about to draw again has nothing
    to give just then, so it's asked a few times."""
    renderer = window.get_renderer()
    width, height = window.get_width(), window.get_height()
    node = None
    while node is None and renderer is not None and tries:
        snapshot = Gtk.Snapshot()
        Gtk.WidgetPaintable.new(window).snapshot(snapshot, width, height)
        node = snapshot.to_node()
        tries -= 1
        if node is None:
            GLib.MainContext.default().iteration(True)
    if node is None:
        report["errors"].append(f"nothing drawn of {name}")
        return
    path = os.path.join(OUT, f"{NAME}-{name}.png")
    renderer.render_texture(node, Graphene.Rect().init(0, 0, width, height)).save_to_png(path)
    step(name, f"{width}x{height}", "drawn by", type(renderer).__name__)


def later(seconds, what, *args):
    def run():
        try:
            what(*args)
        except Exception:
            failed(*sys.exc_info())
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(int(seconds * 1000), run)


def plug_in():
    """The phone comes to adb, once Handset has adb's server going."""
    time.sleep(1)
    for _ in range(20):
        said = subprocess.run(android.adb_command(None, "connect", f"127.0.0.1:{PORT}"), capture_output=True,
                              timeout=20).stdout.decode()
        step("adb says:", said.strip())
        if said.startswith(("connected", "already")):
            return
        time.sleep(0.5)


def begin(_app):
    def open_phone():
        if arguments.adb:
            threading.Thread(target=plug_in, daemon=True).start()
        window = app.open_window("Fake Pixel")
        step("window made")
        waited = [0]

        def look():
            waited[0] += 1
            if window.frames_seen > 5:
                measure(window)
                return GLib.SOURCE_REMOVE
            if waited[0] > 150:
                report["errors"].append("no picture came in 30 s; the window says: "
                                        f"{window.status.get_title()} / {window.status.get_description()}")
                of_window(window, "no-picture")
                finish()
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        GLib.timeout_add(200, look)

    later(0.2, open_phone)


def measure(window):
    surface = window.get_surface()
    display = Gdk.Display.get_default()
    report["first pictures after"] = round(time.monotonic() - began, 2)
    report["display"] = type(display).__name__
    report["surface"] = type(surface).__name__
    report["renderer"] = type(window.get_renderer()).__name__
    report["scale"] = surface.get_scale()
    report["see-through windows"] = display.is_composited() and display.is_rgba()
    monitor = display.get_monitors().get_item(0)
    box = monitor.get_geometry()
    report["monitor"] = f"{box.width}x{box.height} at {monitor.get_refresh_rate() / 1000:g} Hz"
    step("pictures come:", report["renderer"], report["surface"], report["monitor"])
    clock = window.get_frame_clock()
    started = [0.0]
    clock.connect("before-paint", lambda _c: started.__setitem__(0, time.monotonic()))

    def after(_clock):
        painted[0] += 1
        painting.append((time.monotonic() - started[0]) * 1000)

    clock.connect("after-paint", after)
    later(1, counted, window)


def graphics(surface):
    """The OpenGL driver GTK would draw by: a graphics card's, or one that does it in software."""
    try:
        context = surface.create_gl_context()
        context.realize()
        context.make_current()
        library = ctypes.CDLL({"darwin": "/System/Library/Frameworks/OpenGL.framework/OpenGL",
                               "win32": "opengl32"}.get(sys.platform, "libGLESv2.so.2"))
        library.glGetString.restype = ctypes.c_char_p
        report["opengl"] = " / ".join((library.glGetString(name) or b"?").decode() for name in (0x1F00, 0x1F01, 0x1F02))
        Gdk.GLContext.clear_current()
    except (GLib.Error, OSError) as error:
        report["opengl"] = f"none: {error}"


def counted(window):
    device = measured[-1]
    lateness.clear()
    painting.clear()
    came.clear()
    from_frames, from_decoded, from_painted = window.frames_seen, device.decoded, painted[0]
    cpu, at = time.process_time(), time.monotonic()

    def done():
        took = time.monotonic() - at
        late = sorted(lateness)
        report["over"] = round(took, 2)
        report["decoded a second"] = round((device.decoded - from_decoded) / took, 1)
        report["shown a second"] = round((window.frames_seen - from_frames) / took, 1)
        report["painted a second"] = round((painted[0] - from_painted) / took, 1)
        report["cpu percent of one core"] = round(100 * (time.process_time() - cpu) / took, 1)
        report["came a second"] = round(len(came) / took, 1)
        report["came right after another"] = f"{100 * sum(b - a < 0.004 for a, b in zip(came, came[1:])) // max(1, len(came))}%"
        if painting:
            drawn = sorted(painting)
            report["drawing ms, middle"] = round(drawn[len(drawn) // 2], 1)
        if late:
            report["decode ms, middle"] = round(late[len(late) // 2], 1)
            report["decode ms, 95 of 100"] = round(late[int(len(late) * 0.95)], 1)
        graphics(window.get_surface())
        report["frame made"] = f"{device.width}x{device.height}"
        step("measured:", {k: v for k, v in report.items() if "second" in k or "ms" in k or "cpu" in k})
        of_window(window, "phone")
        of_screen("phone")
        finish() if arguments.quick else after_phone(window)

    later(arguments.seconds, done)


def after_phone(window):
    """The rest of what a window does: a press, its menu, Handset's own window."""
    def press():
        device = window.device
        report["live touch"] = bool(device and device.live_touch)
        if device and device.live_touch:
            device.press(540, 1200)
            device.release()
        window._menu_at(window.above, 60, 30)

    def menu_shown():
        of_screen("menu")
        phones = app.show_phones()
        step("Handset's main window")
        later(2.5, phones_shown, phones)

    def phones_shown(phones):
        of_window(phones, "main")
        of_screen("main")
        an_app = app.open_app("FAKE7", "org.example.chat")
        threading.Thread(target=files, daemon=True).start()
        app_shown(an_app)

    def files():
        """A file to the phone and back, its name in more than plain letters; and the phone's apps."""
        name = "Olá, naïve 写真.txt"
        here, back = os.path.join(home, "sent"), os.path.join(home, "back")
        os.makedirs(here), os.makedirs(back)
        with open(os.path.join(here, name), "wb") as file:
            file.write("Handset’s probe\r\n".encode() * 5000)
        serial = android.find_serial("FAKE7")
        listed = android.list_apps(serial)
        report["apps listed"] = len(listed) if isinstance(listed, list) else f"none: {listed}"
        if not arguments.adb:
            return
        phone = android.AdbFiles(serial)
        sent, _where, trouble = phone.deliver([os.path.join(here, name)])
        came = os.path.join(os.environ["FAKEADB_DIR"], "files", "sdcard", "Download", name)
        got = phone.fetch_file(f"/sdcard/Download/{name}", back)
        same = [open(path, "rb").read() == open(os.path.join(here, name), "rb").read() if path and os.path.exists(path) else False
                for path in (came, got)]
        report["a file there and back"] = all(same)
        if not all(same):
            report["errors"].append(f"a file didn't go there and back: {sent} {trouble} {same} {got}")

    def app_shown(window, tries=30):
        if tries and (window.frames_seen < 30 or arguments.adb and "a file there and back" not in report):
            later(0.5, app_shown, window, tries - 1)
            return
        report["an app's window"] = f"{window.frames_seen} pictures"
        if window.frames_seen < 30:
            report["errors"].append(f"an app's window had {window.frames_seen} pictures; it says: "
                                    f"{window.status.get_title()} / {window.status.get_description()}")
        of_window(window, "app")
        of_screen("app")
        if arguments.adb and "a file there and back" not in report:
            report["errors"].append("the file didn't get there in time")
        finish()

    later(0.1, press)
    later(1.5, menu_shown)


def finish():
    touched = os.path.join(os.environ["FAKEADB_DIR"], "uinput.jsonl")
    if os.path.exists(touched):
        with open(touched) as file:
            report["the phone heard"] = len(file.readlines())
        for name, what in (("phone-sent.txt", "the phone sent"), ("adb-took.txt", "adb took")):
            path = os.path.join(os.environ["FAKEADB_DIR"], name)
            if os.path.exists(path):
                with open(path) as file:
                    report[what] = file.read()
    app.turn_off()
    later(1, app.quit)


def give_up():
    report["errors"].append("the probe took too long")
    save()
    os._exit(3)


app.connect_after("startup", begin)
later(70 + arguments.seconds, give_up)
app.hold()
step("starting")
code = app.run(["handset", "--off"])  # starts, with no window of its own accord
step("ended", code, "errors:", len(report["errors"]))
save()
print(json.dumps(report, indent=1))
sys.stdout.flush()
if arguments.adb:
    subprocess.run(android.adb_command(None, "kill-server"), capture_output=True, timeout=20)
    daemon.kill()
os._exit(1 if report["errors"] else 0)
