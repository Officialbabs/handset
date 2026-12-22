"""Does Handset's own window work here? Runs the real app (its window, its drawing, its decoder)
against a fake phone that plays a recording, on whichever system this is, and writes down what
happened: the GTK it got, the decoder, how many frames came and were drawn, how late they were,
what the CPU spent, and pictures of the windows.

    python probe.py OUT [--decoder NAME] [--seconds N]

Nothing here is a real phone, and Handset's settings go in a folder of the probe's own."""

import argparse
import ctypes
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import traceback
import types

PACKAGED = getattr(sys, "frozen", False)  # by PyInstaller: everything's in one folder
HERE = sys._MEIPASS if PACKAGED else os.path.dirname(os.path.abspath(__file__))
if not PACKAGED:
    sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
if sys.argv[1:2] == ["--fake-phone"]:  # packaged, there's no Python to run phone.py with
    from phone import fakeadb

    sys.exit(fakeadb.main(sys.argv[2:]))
if PACKAGED and sys.platform == "win32":
    # MSYS2's FFmpeg brings a library (ggml) that ends the program when it's loaded a second time,
    # which GStreamer's look through its plugins does in a packaged app. Loaded first, it stays.
    import glob

    for library in glob.glob(os.path.join(HERE, "**", "avfilter-*.dll"), recursive=True)[:1]:
        kept = ctypes.WinDLL(library)
for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8", errors="replace")

parser = argparse.ArgumentParser()
parser.add_argument("out")
parser.add_argument("--decoder")
parser.add_argument("--seconds", type=float, default=10)
parser.add_argument("--video", default="phone", help="which recording: phone, or phone-high (a High profile one)")
parser.add_argument("--au", action="store_true", help="tell the parser each packet is a whole picture")
parser.add_argument("--in-order", action="store_true", help="have the stream say no picture is reordered (sps.py)")
parser.add_argument("--ready", action="store_true", help="pictures made ready to copy: the window's own size, in RGB")
parser.add_argument("--label", default="", help="a word for the report's name, such as how it's drawn")
parser.add_argument("--quick", action="store_true", help="the measurement alone: no menu, no other window")
arguments = parser.parse_args()
OUT = os.path.abspath(arguments.out)
os.makedirs(OUT, exist_ok=True)
NAME = "-".join(filter(None, (arguments.decoder or "own", arguments.video.removeprefix("phone").strip("-"),
                               "au" if arguments.au else "", "in-order" if arguments.in_order else "", "ready" if arguments.ready else "",
                               arguments.label)))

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

# What Handset takes from Unix and Windows' Python hasn't got: just enough for it to load.
shimmed = []
for name in ("fcntl", "pwd"):
    try:
        __import__(name)
    except ImportError:
        module = types.ModuleType(name)
        if name == "fcntl":
            module.LOCK_EX = module.LOCK_NB = 0
            module.flock = lambda *_a: None
        sys.modules[name] = module
        shimmed.append(name)
if not hasattr(os, "getuid"):
    os.getuid = os.getgid = lambda: 0
    shimmed.append("os.getuid")
report["shimmed"] = shimmed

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

FAKE = [sys.executable, "--fake-phone"] if PACKAGED else [sys.executable, os.path.join(HERE, "phone.py")]
android.adb_binary = lambda: FAKE[0]
android.adb_command = lambda serial, *args: FAKE + (["-s", serial] if serial else []) + list(args)

CANDIDATES = ("vtdec_hw", "vtdec", "d3d12h264dec", "d3d11h264dec", "mfh264dec", "vah264dec", "avdec_h264", "openh264dec")
report["decoders here"] = [name for name in CANDIDATES if Gst.ElementFactory.find(name)]
if arguments.decoder:
    decoder.DECODERS["h264"] = (arguments.decoder,)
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
if arguments.au:
    launch = Gst.parse_launch
    decoder.Gst.parse_launch = lambda text: launch(text.replace("stream-format=byte-stream !",
                                                                "stream-format=byte-stream,alignment=au !"))

if arguments.in_order:
    import sps

    push = decoder.Decoder.push
    decoder.Decoder.push = lambda self, data: push(self, sps.rewritten(data, True))

if arguments.ready:
    # Without a graphics card to draw with, GTK turns every picture from the phone's colours into
    # the screen's and shrinks it by itself, slowly. Here GStreamer does both, on several cores at
    # once, and what GTK gets is only copied.
    decoder.FORMATS["BGRx"] = Gdk.MemoryFormat.B8G8R8X8
    make, size = decoder.Decoder.__init__, decoder.Decoder.scaled_size

    def made(self, *args, **kwargs):
        make(self, *args, **kwargs)
        self.formats, self.gpu_frames = ("BGRx",), False

    def window_size(self):
        self.exact = None
        if not self.shown_at or not self.native or self.native_crop:
            return size(self)
        wide, high = self.shown_at
        if wide > self.native[0] or high > self.native[1]:
            return None  # enlarging it here costs more than leaving that to GTK (measured)
        self.exact = ((wide, high), (wide, high))
        return wide, high

    decoder.Decoder.__init__, decoder.Decoder.scaled_size = made, window_size
    ready_launch = decoder.Gst.parse_launch
    decoder.Gst.parse_launch = lambda text: ready_launch(text.replace(
        "videoconvert ! videoscale name=scaler method=bilinear",
        # (one picture waiting at most, the newest: what the scaling can't keep up with is left
        # out, never shown late)
        "queue max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream ! "
        f"videoconvertscale name=scaler method=catrom n-threads={min(4, os.cpu_count() or 1)}"))
    decoder.color_state = lambda *_a: Gdk.ColorState.get_srgb()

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


def begin(_app):
    def open_phone():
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
        finish()

    later(0.1, press)
    later(1.5, menu_shown)


def finish():
    touched = os.path.join(os.environ["FAKEADB_DIR"], "uinput.jsonl")
    if os.path.exists(touched):
        with open(touched) as file:
            report["the phone heard"] = len(file.readlines())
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
os._exit(1 if report["errors"] else 0)
