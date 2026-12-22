"""adb fetched from Google's list where the system has no package of it: a list and an archive of the
tests' own, never Google's."""

import hashlib
import io
import os
import pathlib
import tempfile
import unittest
import zipfile
from unittest import mock

from handset import adbtool, android, system

LIST = """<?xml version="1.0" encoding="utf-8"?>
<r:sdk-repository xmlns:r="http://schemas.android.com/sdk/android/repo/repository2/03">
  <license id="stable-terms" type="text">
  Terms to agree to
  </license>
  <license id="preview-terms" type="text">Other terms</license>
  {packages}
</r:sdk-repository>"""


def package(version, channel="channel-0", sha1="0" * 40, size=10, licence="stable-terms", path="platform-tools"):
    major, minor, micro = version.split(".")
    archives = "".join(f"<archive><complete><size>{size}</size><checksum type='sha1'>{sha1}</checksum>"
                       f"<url>platform-tools_r{version}-{host}.zip</url></complete><host-os>{host}</host-os></archive>"
                       for host in ("linux", "macosx", "windows"))
    return (f"<remotePackage path='{path}'><revision><major>{major}</major><minor>{minor}</minor><micro>{micro}</micro>"
            f"</revision><uses-license ref='{licence}'/><channelRef ref='{channel}'/><archives>{archives}</archives>"
            "</remotePackage>")


def listed(*packages):
    return LIST.format(packages="".join(packages)).encode()


class ListTest(unittest.TestCase):
    def test_the_newest_stable_one(self):
        text = listed(package("37.0.4", "channel-2", licence="preview-terms"), package("36.0.2"), package("37.0.3"),
                      package("99.0.0", path="build-tools"))
        tools = adbtool.from_list(text, "macosx")
        self.assertEqual(tools.version, "37.0.3")
        self.assertEqual(tools.url, adbtool.FROM + "platform-tools_r37.0.3-macosx.zip")
        self.assertEqual(tools.terms, "Terms to agree to")
        self.assertEqual(adbtool.from_list(text, "windows").url, adbtool.FROM + "platform-tools_r37.0.3-windows.zip")

    def test_nothing_it_couldnt_check_or_show_the_terms_of(self):
        for bad in (package("1.0.0", sha1=""), package("1.0.0", size=0), package("1.0.0", licence="missing"),
                    package("1.0.0", size=adbtool.MOST + 1)):
            self.assertIsNone(adbtool.from_list(listed(bad), "macosx"))
        self.assertIsNone(adbtool.from_list(listed(package("1.0.0")), "beos"))


class FetchTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        for patch in (mock.patch.dict(os.environ, {"XDG_DATA_HOME": os.path.join(self.folder, "data")}),
                      mock.patch.object(system, "ADB_FROM_GOOGLE", "macosx")):
            patch.start()
            self.addCleanup(patch.stop)

    def archive(self, names=("platform-tools/adb", "platform-tools/lib64/libc++.dylib")):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as file:
            for name in names:
                item = zipfile.ZipInfo(name)
                item.external_attr = 0o755 << 16
                file.writestr(item, b"#!/bin/sh\n")
        path = os.path.join(self.folder, "tools.zip")
        with open(path, "wb") as file:
            file.write(data.getvalue())
        return adbtool.Tools("37.0.3", pathlib.Path(path).as_uri(), len(data.getvalue()),
                             hashlib.sha1(data.getvalue()).hexdigest(), "terms")

    def test_checked_and_put_in_its_place(self):
        said = []
        adbtool.fetch(self.archive(), said.append)
        adb = os.path.join(adbtool.folder(), "adb")
        self.assertTrue(os.access(adb, os.X_OK))
        self.assertEqual(said[-1], 100)
        self.assertEqual(os.listdir(os.path.dirname(adbtool.folder())), ["platform-tools"])  # nothing left over
        with mock.patch.dict(os.environ, {"HANDSET_ADB": "", "PATH": ""}), \
                mock.patch.object(system, "adb_places", lambda: [adb]):
            self.assertEqual(android.adb_binary(), adb)
            self.assertFalse(adbtool.needed())

    def test_anything_else_is_refused_and_the_old_one_kept(self):
        good = self.archive()
        adbtool.fetch(good)
        wrong = [adbtool.Tools("1", good.url, good.size, "0" * 40, ""), adbtool.Tools("1", good.url, good.size - 1, good.sha1, ""),
                 adbtool.Tools("1", good.url, good.size + 1, good.sha1, "")]
        for tools in wrong:
            with self.assertRaises(ValueError):
                adbtool.fetch(tools)
        with self.assertRaises(ValueError):
            adbtool.fetch(self.archive(("platform-tools/fastboot",)))
        self.assertTrue(os.path.isfile(os.path.join(adbtool.folder(), "adb")))
        self.assertEqual(os.listdir(os.path.dirname(adbtool.folder())), ["platform-tools"])

    def test_nothing_lands_outside_its_folder(self):
        adbtool.fetch(self.archive(("platform-tools/adb", "../../outside", "/outside")))
        found = [name for _folder, _folders, names in os.walk(self.folder) for name in names]
        self.assertEqual(sorted(found), ["adb", "tools.zip"])

    def test_needed_only_where_handset_can_fetch_it(self):
        with mock.patch.dict(os.environ, {"HANDSET_ADB": "", "PATH": ""}), \
                mock.patch.object(system, "adb_places", lambda: []):
            self.assertTrue(adbtool.needed())
            with mock.patch.object(system, "ADB_FROM_GOOGLE", None):
                self.assertFalse(adbtool.needed())  # Linux: its package


if __name__ == "__main__":
    unittest.main()
