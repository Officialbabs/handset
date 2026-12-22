"""A second recording, as many phones' encoders send it: High profile, pictures numbered so that
they could be out of order (none is), and nothing in the SPS saying they aren't.

    python3 record_high.py phone-high.scrcpy [FRAMES]        (needs ffmpeg with libx264)
"""

import os
import struct
import subprocess
import sys

import sps

PACKET_KEY = 1 << 61


def main(path: str, frames: int):
    data = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "smptehdbars=size=1080x2400:rate=60", "-frames:v", str(frames),
         "-vf", "scroll=horizontal=0.005,format=yuv420p", "-c:v", "libx264", "-profile:v", "high", "-preset", "fast",
         "-b:v", "4M", "-g", str(frames), "-x264-params", "bframes=1:b-adapt=1:b-bias=-100:ref=1:scenecut=0:slices=1",
         "-bsf:v", "h264_metadata=aud=insert", "-f", "h264", "-"], check=True, capture_output=True).stdout
    pictures, now = [], []
    for unit in sps.units(data):
        if unit[0] & 31 == 9:
            now = []
            pictures.append(now)
        elif unit[0] & 31 != 6:
            now.append(unit)
    if any(sps.out_of_order(b"\0\0\1" + unit) for picture in pictures for unit in picture):
        sys.exit("the encoder put pictures out of order")
    with open(path, "wb") as file:
        for count, picture in enumerate(pictures):
            packet = b"".join(b"\0\0\0\1" + (sps.saying(u, False) if u[0] & 31 == 7 else u) for u in picture)
            flags = PACKET_KEY if any(u[0] & 31 == 5 for u in picture) else 0
            file.write(struct.pack(">QI", flags | count * 16667, len(packet)) + packet)
    print(len(pictures), "pictures")


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 120)
