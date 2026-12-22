"""Makes the probe's recording: a moving test picture the size of a phone's screen, as H.264,
kept as scrcpy sends it (12-byte headers: flags and time, then size; then the packet).

    python3 record.py phone.scrcpy [FRAMES] [PROFILE]
"""

import struct
import sys

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

PACKET_KEY = 1 << 61


def main(path: str, frames: int, profile: str = "constrained-baseline"):
    Gst.init(None)
    pipeline = Gst.parse_launch(
        f"videotestsrc num-buffers={frames} pattern=smpte100 horizontal-speed=6 ! "
        "video/x-raw,width=1080,height=2400,framerate=60/1 ! timeoverlay font-desc=\"Sans 24\" ! videoconvert ! "
        f"openh264enc bitrate=4000000 gop-size=120 ! video/x-h264,profile={profile} ! h264parse config-interval=-1 ! "
        "video/x-h264,stream-format=byte-stream,alignment=au ! appsink name=sink sync=false")
    pipeline.set_state(Gst.State.PLAYING)
    sink = pipeline.get_by_name("sink")
    count = 0
    with open(path, "wb") as file:
        while (sample := sink.emit("pull-sample")) is not None:
            buffer = sample.get_buffer()
            data = buffer.extract_dup(0, buffer.get_size())
            flags = 0 if buffer.has_flags(Gst.BufferFlags.DELTA_UNIT) else PACKET_KEY
            file.write(struct.pack(">QI", flags | count * 16667, len(data)) + data)
            count += 1
    pipeline.set_state(Gst.State.NULL)
    print(count, "frames")


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 120, *sys.argv[3:4])
