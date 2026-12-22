"""What a key held with others means, on each system."""

import unittest
from unittest import mock

from handset import keys, system
from handset.keys import ALT, COMMAND, CONTROL, SHIFT, SUPER

NONE = ALT & SHIFT


class KeysTest(unittest.TestCase):
    def on(self, name):
        patch = mock.patch.object(system, "NAME", name)
        patch.start()
        self.addCleanup(patch.stop)

    def test_linux(self):
        self.on("Linux")
        self.assertTrue(keys.shortcut(CONTROL) and keys.shortcut(CONTROL | SHIFT))
        for state in (CONTROL | ALT, CONTROL | SUPER, SHIFT, COMMAND):
            self.assertFalse(keys.shortcut(state))
        self.assertTrue(keys.typing(NONE) and keys.typing(SHIFT))
        for state in (CONTROL, ALT, SUPER, CONTROL | ALT):
            self.assertFalse(keys.typing(state))

    def test_mac(self):
        self.on("macOS")
        self.assertTrue(keys.shortcut(COMMAND) and keys.shortcut(COMMAND | SHIFT))
        self.assertFalse(keys.shortcut(CONTROL) or keys.shortcut(COMMAND | ALT))
        self.assertTrue(keys.typing(ALT))  # Option+3 is a British keyboard's #
        self.assertFalse(keys.typing(COMMAND) or keys.typing(CONTROL))

    def test_windows(self):
        self.on("Windows")
        self.assertTrue(keys.shortcut(CONTROL))
        self.assertTrue(keys.typing(CONTROL | ALT))  # AltGr
        self.assertFalse(keys.typing(CONTROL) or keys.typing(ALT) or keys.shortcut(CONTROL | ALT))


if __name__ == "__main__":
    unittest.main()
