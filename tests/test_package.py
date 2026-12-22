"""What goes in Handset's packages for macOS and Windows (ports/package): the same scrcpy server the
Linux app uses, and icons their systems can read."""

import importlib.util
import os
import struct
import tempfile
import unittest
from unittest import mock

import handset  # noqa: F401
from handset import android

PACKAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ports", "package")


def part(name):
    spec = importlib.util.spec_from_file_location(f"handset_package_{name}", os.path.join(PACKAGE, f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ServerTest(unittest.TestCase):
    def test_the_one_install_sh_fetches(self):
        version, address, checksum = part("fetch").pinned()
        self.assertEqual(version, android.SCRCPY_VERSION)
        self.assertEqual(address, "https://github.com/Genymobile/scrcpy/releases/download/"
                                  f"v{version}/scrcpy-server-v{version}")
        self.assertRegex(checksum, r"^[0-9a-f]{64}$")

    def test_another_file_never_goes_in(self):
        fetch = part("fetch")
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, f"scrcpy-server-v{android.SCRCPY_VERSION}")
            with mock.patch.object(fetch.urllib.request, "urlopen") as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = b"something else"
                self.assertRaises(SystemExit, fetch.main, folder)
                self.assertFalse(os.path.exists(path))
                with open(path, "wb") as file:  # nor one left there
                    file.write(b"something else")
                self.assertRaises(SystemExit, fetch.main, folder)


class IconsTest(unittest.TestCase):
    def picture(self, data):
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        return struct.unpack(">II", data[16:24])

    def test_windows(self):
        icons = part("icons")
        data = icons.ico()
        self.assertEqual(struct.unpack("<3H", data[:6]), (0, 1, len(icons.ICO)))
        for i, size in enumerate(icons.ICO):
            wide, high, *_, long, at = struct.unpack("<4B2H2I", data[6 + 16 * i:22 + 16 * i])
            self.assertEqual((wide or 256, high or 256), (size, size))
            self.assertEqual(self.picture(data[at:at + long]), (size, size))

    def test_macos(self):
        icons = part("icons")
        data, at, found = icons.icns(), 8, {}
        self.assertEqual((data[:4], struct.unpack(">I", data[4:8])[0]), (b"icns", len(data)))
        while at < len(data):
            kind, long = data[at:at + 4].decode(), struct.unpack(">I", data[at + 4:at + 8])[0]
            found[kind], at = self.picture(data[at + 8:at + long]), at + long
        self.assertEqual(found, {kind: (size, size) for kind, size in icons.ICNS.items()})


if __name__ == "__main__":
    unittest.main()
