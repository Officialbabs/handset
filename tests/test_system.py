"""What differs from system to system: each one gives the same names, Linux's are what they always
were, and Handset's windows offer only what the system it's on has."""

import ast
import builtins
import glob
import importlib
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import handset  # noqa: F401
from handset import system

ALL = [importlib.import_module(f"handset.system.{name}") for name in ("linux", "mac", "windows")]
HOME = os.path.expanduser("~")


class EverySystemTest(unittest.TestCase):
    def test_each_gives_every_name(self):
        for module in ALL:
            for name in system.__all__:
                if name != "PARTS":
                    self.assertTrue(hasattr(module, name), (module.__name__, name))
            self.assertLessEqual(module.HAS, system.PARTS)
            self.assertEqual(set(module.DECODERS), {"h264", "h265"})

    def test_the_one_in_use_is_this_ones(self):
        wanted = {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, "Linux")
        self.assertEqual(system.NAME, wanted)

    def test_folders_can_be_chosen_everywhere(self):
        for module in ALL:
            with tempfile.TemporaryDirectory() as folder:
                chosen = {f"XDG_{kind}": os.path.join(folder, kind)
                          for kind in ("CONFIG_HOME", "DATA_HOME", "CACHE_HOME", "RUNTIME_DIR")}
                with mock.patch.dict(os.environ, chosen):
                    self.assertEqual([module.config_dir(), module.data_dir(), module.cache_dir(), module.runtime_dir()],
                                     list(chosen.values()))

    def test_a_lock_is_held_by_one(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "lock")
            with open(path, "w") as first, open(path, "w") as second:
                self.assertTrue(system.lock(first))
                self.assertFalse(system.lock(second))


class LinuxTest(unittest.TestCase):
    def test_everything_as_it_was(self):
        linux = ALL[0]
        self.assertEqual(linux.HAS, system.PARTS)
        without = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        with mock.patch.dict(os.environ, without, clear=True):
            self.assertEqual(linux.config_dir(), os.path.expanduser("~/.config"))
            self.assertEqual(linux.data_dir(), os.path.expanduser("~/.local/share"))
            self.assertEqual(linux.cache_dir(), os.path.expanduser("~/.cache"))
        self.assertEqual(linux.shortcut("<Control><Shift>s"), "<Control><Shift>s")
        self.assertEqual(linux.said("Ctrl+Shift+S"), "Ctrl+Shift+S")
        self.assertEqual(linux.missing("Install it."), "Install it.")
        self.assertEqual(linux.DECODERS["h264"][0], "vah264dec")
        self.assertFalse(linux.WHOLE_PICTURES or linux.CLIPBOARD_ANYTIME or linux.ADB_FROM_GOOGLE or linux.adb_places())


class MacTest(unittest.TestCase):
    mac = ALL[1]

    def test_in_the_persons_library(self):
        without = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        with mock.patch.dict(os.environ, without, clear=True):
            self.assertEqual(self.mac.config_dir(), os.path.join(HOME, "Library", "Application Support", "Handset"))
            self.assertEqual(self.mac.cache_dir(), os.path.join(HOME, "Library", "Caches", "Handset"))
            self.assertTrue(self.mac.adb_places()[0].startswith(self.mac.data_dir()))

    def test_command_for_control(self):
        self.assertEqual(self.mac.shortcut("<Control><Shift>s"), "<Meta><Shift>s")
        self.assertEqual(self.mac.shortcut("<Control>h"), "<Meta><Shift>h")  # ⌘H is the system's
        self.assertEqual(self.mac.shortcut("Print"), "Print")
        self.assertEqual(self.mac.said("Ctrl+Shift+S"), "⇧⌘S")


class WindowsTest(unittest.TestCase):
    windows = ALL[2]

    def test_in_the_persons_local_app_data(self):
        without = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        with mock.patch.dict(os.environ, {**without, "LOCALAPPDATA": "/local"}, clear=True):
            self.assertEqual(self.windows.config_dir(), os.path.join("/local", "Handset", "settings"))
            self.assertEqual(self.windows.data_dir(), os.path.join("/local", "Handset", "data"))
            self.assertIn(os.path.join("/local", "Android", "Sdk", "platform-tools", "adb.exe"), self.windows.adb_places())

    def test_names_windows_takes(self):
        for name, kept in (("IMG_1.jpg", "IMG_1.jpg"), ("Meeting 10:32?.m4a", "Meeting 10_32_.m4a"), ("naïve 写真.txt", "naïve 写真.txt"),
                           ("a/b\\c", "a_b_c"), ("ends. ", "ends"), ("con.txt", "_con.txt"), ("...", "_"), ("COM1", "_COM1"),
                           ("concert", "concert")):
            self.assertEqual(self.windows.file_name(name), kept)
            self.assertEqual(ALL[0].file_name(name), name)

    def test_a_window_is_put_where_all_of_it_shows(self):
        work = (0, 0, 1280, 672)
        for window, place in (((200, 60, 500, 660), (200, 60)),    # it shows: left where it is
                              ((200, 60, 500, 700), (200, 32)),    # its end under the taskbar
                              ((1200, 60, 1500, 660), (980, 60)),  # off the side
                              ((10, 30, 400, 900), (10, 0))):      # too tall: its top shows
            self.assertEqual(self.windows.inside(window, work), place)

    def test_linux_keeps_the_whole_monitor(self):
        for name in ("Linux", "macOS"):
            self.assertEqual(next(s for s in ALL if s.NAME == name).desk(1920, 1080), (1920, 1080))

    def test_a_mac_with_no_graphics_chip_draws_without_opengl(self):
        mac = next(s for s in ALL if s.NAME == "macOS")
        for chip, chosen, drawn in ((True, None, None), (False, None, "cairo"), (False, "gl", "gl")):
            with mock.patch.dict(os.environ), mock.patch.object(mac, "opengl_by_chip", lambda: chip):
                os.environ.pop("GSK_RENDERER", None)
                if chosen:
                    os.environ["GSK_RENDERER"] = chosen
                mac.prepare()
                self.assertEqual(os.environ.get("GSK_RENDERER"), drawn)

    def test_opengl_goes_by_its_name(self):
        mac = next(s for s in ALL if s.NAME == "macOS")

        def library(name):  # macOS's OpenGL, as far as it's asked
            made = lambda _what, one, other: setattr((one or other)._obj, "value", 1) or 0  # noqa: E731
            return mock.Mock(CGLChoosePixelFormat=made, CGLCreateContext=made, glGetString=mock.Mock(return_value=name))

        for name, chip in ((b"Apple M4", True), (b"Apple Software Renderer", False), (None, True)):
            with mock.patch.object(mac.ctypes, "CDLL", lambda _path, name=name: library(name)):
                self.assertEqual(mac.opengl_by_chip(), chip, name)
        with mock.patch.object(mac.ctypes, "CDLL", side_effect=OSError):
            self.assertTrue(mac.opengl_by_chip())

    def test_a_phones_pictures_are_acknowledged_at_once(self):
        with socket.create_server(("127.0.0.1", 0)) as server, \
                socket.create_connection(server.getsockname()) as sock:
            self.assertEqual(system.prompt(sock), True if system.NAME == "Windows" else None)

    def test_tools_open_no_console(self):
        started = []

        class Popen:
            def __init__(self, *args, **kwargs):
                started.append(kwargs)

        with mock.patch.object(subprocess, "Popen", Popen):
            self.windows.prepare()
            self.windows.prepare()  # once is enough
            subprocess.Popen(["adb"])
            subprocess.Popen(["adb"], creationflags=0x200)
        self.assertEqual([k["creationflags"] for k in started], [0x08000000, 0x08000200])


class NamesTest(unittest.TestCase):
    """A line only one system reaches is never run by the others' tests: at least every name in it
    is one that's been made."""

    def test_every_name_is_there(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for path in glob.glob(os.path.join(root, "handset", "**", "*.py"), recursive=True):
            with open(path, encoding="utf-8") as file:
                tree = ast.parse(file.read())
            made = set(dir(builtins)) | {"__file__"}
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    made |= {(alias.asname or alias.name).split(".")[0] for alias in node.names}
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    made.add(node.name)
                elif isinstance(node, ast.arg):
                    made.add(node.arg)
                elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                    made.add(node.id)
                elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                    made.add(node.name)
            missing = {(node.lineno, node.id) for node in ast.walk(tree)
                       if isinstance(node, ast.Name) and node.id not in made}
            self.assertEqual(missing, set(), path)


if __name__ == "__main__":
    unittest.main()
