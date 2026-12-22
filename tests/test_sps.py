"""What an H.264 stream's header says of its pictures' order, read and said."""

import os
import struct
import unittest

from handset import sps

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def packets(name, count):
    with open(os.path.join(HERE, "ports", "probe", name), "rb") as file:
        return [file.read(struct.unpack(">QI", file.read(12))[1]) for _ in range(count)]


class OrderTest(unittest.TestCase):
    def header(self, data):
        return next(unit for unit in sps.units(data) if unit[0] & 31 == sps.SPS)

    def test_one_that_doesnt_say_does_after(self):
        first = packets("phone-high.scrcpy", 1)[0]
        before, after = sps.read(self.header(first)), sps.read(self.header(sps.in_order(first)))
        self.assertIsNone(before["reorder"])
        self.assertEqual(after["reorder"], 0)
        self.assertGreaterEqual(after["buffered"], after["references"])
        for said in ("profile", "level", "references", "order"):  # and nothing else of it changes
            self.assertEqual(before[said], after[said])
        self.assertEqual(before["bits"][:before["vui at"]], after["bits"][:after["vui at"]])

    def test_one_that_says_still_does(self):
        first = packets("phone.scrcpy", 1)[0]
        self.assertEqual(sps.read(self.header(sps.in_order(first)))["reorder"], 0)

    def test_the_word_taken_out_again(self):
        first = packets("phone.scrcpy", 1)[0]
        self.assertIsNone(sps.read(self.header(sps.rewritten(first, False)))["reorder"])

    def test_pictures_go_as_they_are(self):
        for packet in packets("phone-high.scrcpy", 6)[1:]:
            self.assertIs(sps.in_order(packet), packet)

    def test_one_it_cant_follow_goes_as_it_came(self):
        for data in (b"\0\0\0\1\x67", b"\0\0\0\1\x67\x64\0", b"\0\0\0\1\x67" + b"\0" * 20, b"", b"not video"):
            self.assertEqual(sps.in_order(data), data)

    def test_which_pictures_come_out_of_order(self):
        kinds = [sps.out_of_order(packet) for packet in packets("phone-reorders.scrcpy", 24)]
        self.assertEqual(kinds.count(True), 11)
        self.assertFalse(kinds[0])  # the first is whole in itself
        for name in ("phone.scrcpy", "phone-high.scrcpy"):
            self.assertFalse(any(sps.out_of_order(packet) for packet in packets(name, 120)), name)
        for data in (b"", b"\0\0\1", b"\0\0\1\x41", b"\0\0\1\x41\0", b"not video"):
            self.assertFalse(sps.out_of_order(data), data)

    def test_headers_alone(self):
        first, picture = packets("phone-high.scrcpy", 2)
        self.assertFalse(sps.only_headers(first))
        header, key = sps.parted(first)
        self.assertEqual([unit[0] & 31 for unit in sps.units(header)], [7, 8])
        self.assertEqual(header + key, first)
        self.assertTrue(sps.only_headers(header))
        self.assertFalse(sps.only_headers(picture))
        self.assertFalse(sps.only_headers(header + picture))

    def test_start_codes_stay_escaped(self):
        for nal in (b"\0\0\1\0\0\0\0\3", b"\0" * 9, bytes(range(5)) * 3):
            self.assertEqual(sps.unescaped(sps.escaped(nal)), nal)
            self.assertNotIn(b"\0\0\1", sps.escaped(nal))


if __name__ == "__main__":
    unittest.main()
