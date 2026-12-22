# PyInstaller: the probe as an app of its own, with the Python, GTK and GStreamer it needs inside.
import os
import sys

HERE = SPECPATH
ROOT = os.path.dirname(os.path.dirname(HERE))
MAC = sys.platform == "darwin"
PLUGINS = ["app", "coreelements", "libav", "typefindfunctions", "videoconvertscale", "videoparsersbad",
           "applemedia", "d3d11", "d3d12", "opengl"]

a = Analysis(
    [os.path.join(HERE, "probe.py")],
    pathex=[ROOT, HERE],
    datas=[(os.path.join(HERE, "phone.scrcpy"), "."), (os.path.join(HERE, "phone-high.scrcpy"), "."),
           (os.path.join(ROOT, "handset", "look.css"), "handset"), (os.path.join(ROOT, "data", "icons"), "data/icons")],
    hiddenimports=["phone", "sps", "tests.fakeadb", "gi.repository.Rsvg", "gi.repository.GstApp", "gi.repository.GstVideo",
                   "gi.repository.GstAllocators", "cairo"]
                  + [f"handset.{name[:-3]}" for name in os.listdir(os.path.join(ROOT, "handset"))
                     if name.endswith(".py") and not name.startswith("__")],
    hooksconfig={"gi": {"icons": ["Adwaita", "hicolor"], "themes": [], "languages": [],
                        "module-versions": {"Gtk": "4.0", "Gdk": "4.0", "Gsk": "4.0", "Adw": "1"}},
                 "gstreamer": {"include_plugins": PLUGINS}},
    excludes=["tkinter", "gi.repository.GdkWayland"],
)
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="handset-probe", console=True)
collected = COLLECT(exe, a.binaries, a.datas, name="Handset Probe")
if MAC:
    BUNDLE(collected, name="Handset Probe.app", bundle_identifier="io.github.Officialbabs.Handset.Probe",
           info_plist={"NSHighResolutionCapable": True, "LSMinimumSystemVersion": "15.0"})
