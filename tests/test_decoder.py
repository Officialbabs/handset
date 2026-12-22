"""Handset tests for decoding: the picture's colours come out right, whichever layout the
decoder gives (three planes from software, luma and interleaved chroma from GPUs)."""

import os
import struct
import threading
import time
import unittest
from unittest import mock

from handset import decoder as decoding  # first: it says which GTK
from handset.decoder import Decoder, hardware, kept_size  # noqa: E402
from gi.repository import Gdk, GLib, Gst, Gtk  # noqa: E402

# GPU frames reach GTK through its display: there's one only where GTK can start.
DISPLAY = Gtk.init_check()

# GStreamer's colour bars, as H.264, by whichever encoder is here.
BARS = ("videotestsrc num-buffers=60 pattern=smpte ! video/x-raw,width=720,height=480,framerate=30/1 ! "
        "videoconvert ! {} ! h264parse config-interval=-1 ! video/x-h264,stream-format=byte-stream ! "
        "appsink name=out sync=false")
ENCODERS = ("openh264enc", "x264enc", "vtenc_h264")


def bars(decoder):
    """The colour bars, into `decoder` as they're made: the pipeline making them, to stop."""
    encoder = next(name for name in ENCODERS if Gst.ElementFactory.find(name))
    pipeline = Gst.parse_launch(BARS.format(encoder))
    out = pipeline.get_by_name("out")
    pipeline.set_state(Gst.State.PLAYING)

    def feed():
        while sample := out.emit("pull-sample"):
            buffer = sample.get_buffer()
            decoder.push(buffer.extract_dup(0, buffer.get_size()))

    threading.Thread(target=feed, daemon=True).start()
    return pipeline


def decode(formats, gpu_frames=False):
    frames = []
    shown = []

    def show(texture):
        # As the window does: only the newest frame is kept. A GPU frame holds one of the
        # decoder's buffers until GTK lets go of it, so keeping them all would starve it.
        shown[:] = [texture]
        frames.append(None)

    decoder = Decoder("h264", show, formats=formats, gpu_frames=gpu_frames)
    decoder.start()
    encoder = bars(decoder)
    end = time.monotonic() + 15
    while len(frames) < 3 and time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.005)
    decoder.stop()
    encoder.set_state(Gst.State.NULL)
    return shown[-1]


def recorded(name):
    """A phone's screen as scrcpy sends it: its headers in a packet of their own, then a picture
    in each (a recording from ports/probe, which has the headers with the first)."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ports", "probe", name)
    with open(path, "rb") as file:
        first = file.read(struct.unpack(">QI", file.read(12))[1])
        yield from decoding.sps.parted(first)
        while len(head := file.read(12)) == 12:
            yield file.read(struct.unpack(">QI", head)[1])


def until(done, seconds=15):
    end = time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.005)
    return done()


def pixel(texture, x, y):
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.R8G8B8A8)
    downloader.set_color_state(Gdk.ColorState.get_srgb())
    data, stride = downloader.download_bytes()
    i = y * stride + x * 4
    return tuple(data.get_data()[i:i + 3])


class ColoursTest(unittest.TestCase):
    def check_bars(self, texture):
        # White, yellow and blue bars, near enough (compression shifts them a step or two).
        for (x, want) in ((50, (255, 255, 255)), (150, (255, 255, 0)), (670, (0, 0, 255))):
            got = pixel(texture, x, 100)
            self.assertTrue(all(abs(g - w) <= 12 for g, w in zip(got, want)), (x, got, want))

    def test_three_planes(self):
        texture = decode(("I420",))
        self.assertEqual(texture.get_format(), Gdk.MemoryFormat.G8_B8_R8_420)
        self.check_bars(texture)

    def test_interleaved_chroma_as_from_a_gpu(self):
        texture = decode(("NV12",))
        self.assertEqual(texture.get_format(), Gdk.MemoryFormat.G8_B8R8_420)
        self.check_bars(texture)

    @unittest.skipUnless((decoding.decoder("h264") or "").startswith("va") and DISPLAY, "no GPU decoder, or no display, here")
    def test_frames_left_in_the_gpus_memory(self):
        texture = decode(("NV12",), gpu_frames=True)
        self.assertIsInstance(texture, Gdk.DmabufTexture)
        self.check_bars(texture)

    def test_made_twice_the_size_shown(self):
        frames = []
        decoder = Decoder("h264", frames.append, gpu_frames=False)
        decoder.native = (1080, 2400)
        decoder.show_at(270, 600)
        self.assertEqual(decoder.scaled_size(), (540, 1200))
        decoder.show_at(1000, 2222)
        self.assertIsNone(decoder.scaled_size())  # as big as it is: as it is

    def test_the_gpus_frames_made_for_the_window(self):
        # An iPhone 12's padded frames are made so their screen's part is exactly twice the
        # pixels the window shows, for the window to halve.
        decoder = Decoder("h265", lambda t: None, gpu_frames=True, crop=lambda size: (1170, 2532))
        decoder.dmabuf = True
        decoder.native, decoder.native_crop = (1184, 2576), (1170, 2532)
        decoder.show_at(275, 595)
        made = decoder.scaled_size()
        self.assertEqual(decoder.exact, (made, (550, 1190)))
        self.assertEqual((made[0] % 2, made[1] % 2), (0, 0))
        self.assertGreaterEqual(made[0] * 1170 / 1184, 550)  # its screen's part covers what's kept
        self.assertGreaterEqual(made[1] * 2532 / 2576, 1190)
        decoder.show_at(700, 1500)  # more than half the phone's screen: as decoded
        self.assertIsNone(decoder.scaled_size())
        decoder.native, decoder.native_crop = (1080, 2400), None  # a Pixel's, not padded
        decoder.show_at(271, 600)
        self.assertEqual(decoder.scaled_size(), (542, 1200))

    def test_the_screens_part_scales_too(self):
        decoder = Decoder("h265", lambda t: None, gpu_frames=False, crop=lambda size: (1170, 2532))
        decoder.native, decoder.native_crop = (1184, 2576), (1170, 2532)
        decoder.show_at(275, 595)
        width, height = decoder.scaled_size()
        self.assertAlmostEqual(width / 1184, 550 / 1170, places=2)
        self.assertAlmostEqual(height / 2576, 1190 / 2532, places=2)

    def test_the_screens_part_is_even(self):
        # An iPhone 12's frames made 556×1210: its screen's part, 549.4×1189.3, as 549×1189 GTK
        # refused for the GPU (NV12 needs whole pairs of pixels).
        self.assertEqual(kept_size((556, 1210), (1184, 2576), (1170, 2532)), (550, 1190))
        self.assertEqual(kept_size((1184, 2576), (1184, 2576), (1170, 2532)), (1170, 2532))
        width, height = kept_size((375, 813), (1184, 2576), (1170, 2532))
        self.assertEqual((width % 2, height % 2), (0, 0))
        self.assertLessEqual(width, 374)

    def test_scaled_frames_decode_at_that_size(self):
        frames, shown = [], []
        decoder = Decoder("h264", lambda t: shown.append(t), formats=("I420",), gpu_frames=False)
        # Said up front: a short clip can be decoded whole before the size learned from it applies.
        decoder.native = (720, 480)
        decoder.show_at(180, 120)
        decoder.start()
        encoder = bars(decoder)
        end = time.monotonic() + 10
        while not (shown and shown[-1].get_width() == 360) and time.monotonic() < end:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.005)
        decoder.stop()
        encoder.set_state(Gst.State.NULL)
        self.assertEqual((shown[-1].get_width(), shown[-1].get_height()), (360, 240))

    def test_hardware_is_a_yes_or_no(self):
        self.assertIn(hardware("h264"), (True, False))


class SoftwareDrawnTest(unittest.TestCase):
    """Where GTK draws without the graphics card, frames come ready for it to copy."""

    def setUp(self):
        self.addCleanup(setattr, decoding, "_software_drawn", False)

    def drawn_by(self, name):
        decoding.drawn_by(type(name, (), {})())
        return decoding.software_drawn()

    def test_only_cairo_draws_in_software(self):
        self.assertTrue(self.drawn_by("CairoRenderer"))
        for name in ("VulkanRenderer", "NglRenderer", "GLRenderer"):
            self.assertFalse(self.drawn_by(name))

    def test_frames_are_ready_in_the_screens_colours(self):
        self.drawn_by("CairoRenderer")
        texture = decode(("NV12", "I420"), gpu_frames=True)
        self.assertEqual(texture.get_format(), Gdk.MemoryFormat.B8G8R8X8)
        self.assertTrue(texture.get_color_state().equal(Gdk.ColorState.get_srgb()))
        ColoursTest.check_bars(self, texture)

    def test_made_exactly_the_size_shown(self):
        self.drawn_by("CairoRenderer")
        shown = []
        decoder = Decoder("h264", lambda t: shown.append((t.get_width(), t.get_height())), gpu_frames=True)
        decoder.show_at(271, 603)
        decoder.start()
        self.addCleanup(decoder.stop)
        self.assertTrue(decoder.ready)
        self.assertFalse(decoder.dmabuf)
        packets = recorded("phone.scrcpy")

        def came():
            packet = next(packets, None)
            if packet:
                decoder.push(packet)
            return (271, 603) in shown

        self.assertTrue(until(came), shown[-3:])

    def test_never_made_bigger_than_the_phones_own(self):
        decoder = Decoder("h264", lambda t: None)
        decoder.ready, decoder.native = True, (1080, 2400)
        decoder.show_at(540, 1200)
        self.assertEqual(decoder.scaled_size(), (540, 1200))
        decoder.show_at(1200, 2667)
        self.assertIsNone(decoder.scaled_size())

    def test_formats_asked_for_stay_so(self):
        # The webcam's frames go to a camera device, not to GTK.
        self.drawn_by("CairoRenderer")
        decoder = Decoder("h264", lambda t: None, formats=("I420",))
        decoder.start()
        self.addCleanup(decoder.stop)
        self.assertFalse(decoder.ready)


class WholePicturesTest(unittest.TestCase):
    """The system says its decoders wait unless they're told each packet is a whole picture."""

    def pushed(self, name, whole=True, system_wants=True):
        got = []
        with mock.patch.object(decoding.system, "WHOLE_PICTURES", system_wants):
            decoder = Decoder("h264", lambda t: None)
            decoder.whole = whole
            decoder.source = mock.Mock(emit=lambda _signal, buffer: got.append(buffer.extract_dup(0, buffer.get_size())))
            packets = list(recorded(name))[:4]
            for packet in packets:
                decoder.push(packet)
        return packets, got

    def test_the_headers_go_with_the_first_picture(self):
        Gst.init(None)
        packets, got = self.pushed("phone-high.scrcpy")
        self.assertEqual(len(got), len(packets) - 1)
        self.assertTrue(got[0].endswith(packets[1]))
        kinds = [unit[0] & 31 for unit in decoding.sps.units(got[0])]
        self.assertEqual(kinds[:2], [7, 8])
        said = decoding.sps.read(decoding.sps.units(got[0])[0])
        self.assertEqual(said["reorder"], 0)  # the phone's own header didn't say
        self.assertEqual(got[1:], packets[2:])

    def test_as_they_come_otherwise(self):
        Gst.init(None)
        for whole, wants in ((False, True), (True, False)):
            packets, got = self.pushed("phone-high.scrcpy", whole, wants)
            self.assertEqual(got, packets)

    def test_the_picture_comes_out(self):
        shown = []
        with mock.patch.object(decoding.system, "WHOLE_PICTURES", True):
            decoder = Decoder("h264", shown.append, gpu_frames=False)
            decoder.whole = True
            decoder.start()
            self.addCleanup(decoder.stop)
            for packet in list(recorded("phone-high.scrcpy"))[:40]:
                decoder.push(packet)
            self.assertTrue(until(lambda: shown))
        self.assertEqual((shown[-1].get_width(), shown[-1].get_height()), (1080, 2400))


    def test_a_phone_that_does_send_them_out_of_order_loses_none(self):
        self.addCleanup(setattr, decoding, "_out_of_order", False)
        shown, afresh = [], []
        with mock.patch.object(decoding.system, "WHOLE_PICTURES", True), \
                mock.patch.dict(decoding.DECODERS, {"h264": ("avdec_h264",)}):
            decoder = Decoder("h264", shown.append, gpu_frames=False, on_broken=lambda: afresh.append(True))
            decoder.whole = True
            decoder.start()
            self.addCleanup(decoder.stop)
            packets = list(recorded("phone-reorders.scrcpy"))
            for packet in packets[:4]:
                decoder.push(packet)
            self.assertTrue(until(lambda: afresh))  # the phone's asked to start its video again
            self.assertEqual(len(afresh), 1)
            before = decoder.decoded
            for packet in packets:
                decoder.push(packet)
            # All but the few a decoder keeps back in case (there are 24 pictures).
            self.assertTrue(until(lambda: decoder.decoded - before >= 18, 5), decoder.decoded - before)
        self.assertEqual(len(afresh), 1)
        said = decoding.sps.read(decoding.sps.units(packets[0])[0])
        self.assertIsNone(said["reorder"])


class GivingUpTest(unittest.TestCase):
    """A graphics card's decoder that's there but gives nothing makes way for the next."""

    def setUp(self):
        self.addCleanup(decoding._given_up.clear)

    def test_the_next_decoder_takes_over(self):
        # The first gets a stream it can't make a picture of, standing in for a decoder with no
        # working graphics card behind it.
        other = next(name for name in ("openh264dec", "vtdec") if Gst.ElementFactory.find(name))
        with mock.patch.dict(decoding.DECODERS, {"h264": ("avdec_h264", other)}), \
                mock.patch.object(decoding, "GIVES_UP", ("avdec_h264",)), \
                mock.patch.object(decoding, "GIVE_UP_AFTER", 20):
            shown, afresh = [], []
            decoder = Decoder("h264", shown.append, gpu_frames=False, on_broken=lambda: afresh.append(True))
            decoder.start()
            self.addCleanup(decoder.stop)
            self.assertEqual(decoder.name, "avdec_h264")
            packets = list(recorded("phone.scrcpy"))
            for packet in packets[2:30]:  # without their headers, no picture
                decoder.push(packet)
            self.assertTrue(until(lambda: afresh))  # the phone's asked to start its video again
            self.assertEqual(decoder.name, other)
            self.assertEqual(shown, [])
            for packet in packets[:30]:
                decoder.push(packet)
            self.assertTrue(until(lambda: shown))
            self.assertEqual(decoding.decoder("h264"), other)  # and for the next stream too

    def test_the_last_one_is_never_left_out(self):
        decoding._given_up.update(("vtdec_hw", "avdec_h264"))
        with mock.patch.dict(decoding.DECODERS, {"h264": ("avdec_h264",)}):
            self.assertEqual(decoding.decoder("h264"), "avdec_h264")

    def test_one_that_worked_isnt_given_up_on(self):
        decoder = Decoder("h264", lambda t: None)
        decoder.name, decoder.decoded = "d3d11h264dec", 5
        self.assertFalse(decoder._give_up())
        decoder.decoded_before = 5
        self.assertTrue(decoder._give_up())
        decoder.name = "vah264dec"  # these have a way round of their own
        self.assertFalse(decoder._give_up())


if __name__ == "__main__":
    unittest.main()
