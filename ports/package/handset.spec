# PyInstaller: Handset as an app of its own, with the Python, GTK, libadwaita and GStreamer it needs
# inside. Run from the checkout, after helpers.sh, fetch.py and icons.py have filled build/parts (package.sh).
import glob
import os
import platform
import shutil
import sys

HERE = SPECPATH
ROOT = os.path.dirname(os.path.dirname(HERE))
PARTS = os.path.join(ROOT, "build", "parts")
MAC = sys.platform == "darwin"
sys.path.insert(0, ROOT)
from handset import DEFAULT_APP_ID, VERSION  # noqa: E402

# GStreamer's parts Handset asks for: the phones' pictures and sound, in and out.
PLUGINS = ["app", "coreelements", "typefindfunctions", "videoconvertscale", "videoparsersbad", "libav",
           "opus", "audioconvert", "audioresample", "autodetect"]
PLUGINS += ["applemedia", "osxaudio"] if MAC else ["d3d11", "d3d12", "wasapi2", "wasapi", "directsound"]

# The files Handset is among the Finder's Open With for: any, as macOS 15 takes the first ones; macOS 26
# goes by a file's own kind alone, so the everyday ones are named.
OFFICE = "org.openxmlformats."
KINDS = ["public.data", "public.content", "public.item", "public.archive", "public.zip-archive",
         "public.jpeg", "public.png", "public.heic", "public.heif", "com.compuserve.gif", "org.webmproject.webp", "public.tiff",
         "public.mpeg-4", "com.apple.quicktime-movie", "public.mp3", "com.apple.m4a-audio", "com.microsoft.waveform-audio",
         "com.adobe.pdf", "public.plain-text", "public.comma-separated-values-text", "public.html", "public.rtf",
         OFFICE + "wordprocessingml.document", OFFICE + "spreadsheetml.sheet", OFFICE + "presentationml.presentation"]

binaries = [(os.path.join(PARTS, "handset-ios" if MAC else "handset-ios.exe"), ".")]
datas, hidden = [], []
if MAC:
    # What macdesk.py and macapp.py ask of macOS (PyObjC), named here as they're looked for only when used.
    hidden += ["objc", "AppKit", "Foundation", "UserNotifications", "MediaPlayer"]
else:
    binaries.append((os.path.join(PARTS, "handset-desk.exe"), "."))
    # (as data: PyInstaller would look for what the 32-bit one needs among this computer's 64-bit parts)
    datas += [(os.path.join(PARTS, name), ".") for name in ("handset-camera.dll", "handset-camera-32.dll")]
    datas.append((os.path.join(PARTS, "handset.ico"), "."))  # its notifications' and the tray's
    # GLib starts this one, beside itself, for the session's bus: how a second Handset finds the first.
    binaries.append((shutil.which("gdbus"), "."))

a = Analysis(
    [os.path.join(HERE, "start.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=[(os.path.join(ROOT, "handset", "look.css"), "handset"), (os.path.join(ROOT, "data", "icons"), "data/icons"),
           (os.path.join(ROOT, "data", "handset-media.jar"), "data"), (os.path.join(ROOT, "LICENSE"), "."),
           (glob.glob(os.path.join(PARTS, "scrcpy-server-v*"))[0], "data"), *datas],
    hiddenimports=["gi.repository.Rsvg", "gi.repository.GstApp", "gi.repository.GstVideo", "gi.repository.GstAllocators",
                   "gi.repository.GdkPixbuf", "cairo", *hidden]
                  + [f"handset.{name[:-3]}" for name in os.listdir(os.path.join(ROOT, "handset"))
                     if name.endswith(".py") and not name.startswith("__")],
    hooksconfig={"gi": {"icons": ["Adwaita", "hicolor"], "themes": [], "languages": [],
                        "module-versions": {"Gtk": "4.0", "Gdk": "4.0", "Gsk": "4.0", "Adw": "1"}},
                 "gstreamer": {"include_plugins": PLUGINS}},
    excludes=["tkinter", "gi.repository.GdkWayland"],
)
# What the phone and its tools say is UTF-8; Windows' Python would take it for the computer's old alphabet.
exe = EXE(PYZ(a.pure), a.scripts, [("X utf8", None, "OPTION")], exclude_binaries=True, name="Handset", console=False,
          icon=os.path.join(PARTS, "handset.icns" if MAC else "handset.ico"))
collected = COLLECT(exe, a.binaries, a.datas, name="Handset")
if MAC:
    BUNDLE(collected, name="Handset.app", icon=os.path.join(PARTS, "handset.icns"), bundle_identifier=DEFAULT_APP_ID,
           version=VERSION, info_plist={
               "NSHighResolutionCapable": True,
               # In the Finder's Open With, for any file, and never what opens one by itself: to a nearby phone.
               "CFBundleDocumentTypes": [{"CFBundleTypeName": "File for a nearby phone", "CFBundleTypeRole": "Viewer",
                                          "LSHandlerRank": "Alternate",
                                          "LSItemContentTypes": KINDS}],
               "LSApplicationCategoryType": "public.app-category.utilities",
               # What it's built on is what its libraries need at least.
               "LSMinimumSystemVersion": platform.mac_ver()[0].split(".")[0] + ".0",
               "NSLocalNetworkUsageDescription": "Handset looks for your phone on this Wi-Fi, and connects to it.",
               "NSBonjourServices": ["_adb-tls-connect._tcp", "_adb-tls-pairing._tcp", "_adb._tcp",
                                     "_remotepairing._tcp", "_remotepairing-manual-pairing._tcp",  # iPhones
                                     "_FC9F5ED42C8A._tcp"],  # Quick Share
               "NSAppleEventsUsageDescription": "Handset pauses the Mac's music when your phone plays, and plays "
                                                "it again after."})
