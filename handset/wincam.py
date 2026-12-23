"""A phone's camera as a webcam on Windows: the camera is a DirectShow filter (win/camera,
handset-camera.dll) registered for this user only, no administrator, and its frames go to it
through shared memory. It's there for every app all along, black while nothing is written.

The shared memory, `Local\\HandsetCamera`, all little-endian (win/camera/src/lib.rs has the same):

    0  u32  magic "HCAM"        4  u32  version (1)
    8  u32  width              12  u32  height
   16  u64  frames written     the newest is in slot (frames & 1)
   24  u64  when it was written (GetTickCount64, ms)
   32  u64  watched: when a filter last streamed (same clock), 0 before any
   40  ..   nothing, up to 64
   64  slot 0, then slot 1: width * height * 2 bytes each, YUY2

The writer fills the slot that isn't the newest, then counts it; a reader takes the newest and
looks at the count again, so a frame is never shown half written.

Nothing here is Windows-only until it's called.
"""

from __future__ import annotations

import mmap
import os
import struct
import subprocess
import sys
import threading

SIZE = (1280, 720)
FRAME = SIZE[0] * SIZE[1] * 2
HEADER = 64
TAG = "Local\\HandsetCamera"
KEY = r"Software\Handset\Camera"  # the camera's name, for the filter
FRESH_MS = 1000  # a filter that hasn't said it's streaming for this long has stopped
DLL = "handset-camera.dll"
DLL32 = "handset-camera-32.dll"  # for 32-bit apps, when it's there


def tick() -> int:
    """Windows' milliseconds since it started, the same clock the filter reads."""
    import ctypes

    now = ctypes.windll.kernel32.GetTickCount64
    now.restype = ctypes.c_uint64
    return now()


class Shared:
    """The memory the camera's frames go through. One per camera: the filter knows one name."""

    def __init__(self, memory):
        self.memory = memory
        self.lock = threading.Lock()  # black from one thread, the phone's picture from another
        # Left by an earlier run and still held open by an app: counted on from there.
        self.frames = struct.unpack_from("Q", memory, 16)[0]

    @classmethod
    def create(cls) -> "Shared":
        memory = mmap.mmap(-1, HEADER + 2 * FRAME, tagname=TAG)
        struct.pack_into("=4sIII", memory, 0, b"HCAM", 1, *SIZE)
        return cls(memory)

    def write(self, frame: bytes):
        """One YUY2 frame of SIZE."""
        if len(frame) != FRAME:
            raise ValueError(f"a frame is {FRAME} bytes, not {len(frame)}")
        with self.lock:
            if self.memory.closed:
                return
            at = HEADER + ((self.frames + 1) & 1) * FRAME
            self.memory[at:at + FRAME] = frame
            self.frames += 1
            # Native formats: each stored at once, not a byte at a time.
            struct.pack_into("Q", self.memory, 24, tick())
            struct.pack_into("Q", self.memory, 16, self.frames)

    def watched(self) -> bool:
        """Whether an app is taking the camera's picture now."""
        if self.memory.closed:
            return False
        said = struct.unpack_from("Q", self.memory, 32)[0]
        return said != 0 and tick() - said < FRESH_MS

    def close(self):
        """No more frames: the camera goes black at once, and stays listed."""
        with self.lock:
            if not self.memory.closed:
                struct.pack_into("Q", self.memory, 24, 0)
                self.memory.close()


def dll_path() -> str | None:
    """The filter: HANDSET_CAMERA, or the one packed with Handset."""
    path = os.environ.get("HANDSET_CAMERA")
    if not path and getattr(sys, "_MEIPASS", None):
        path = os.path.join(sys._MEIPASS, DLL)
    return path if path and os.path.isfile(path) else None


def _servers(dll: str) -> list[tuple[str, str]]:
    """Which regsvr32 registers which: the 64-bit filter, and the 32-bit one for older apps."""
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    found = [(os.path.join(windows, "System32", "regsvr32.exe"), dll)]
    other = os.path.join(os.path.dirname(dll), DLL32)
    if os.path.isfile(other):
        found.append((os.path.join(windows, "SysWOW64", "regsvr32.exe"), other))
    return found


def _regsvr32(program: str, dll: str, *options: str) -> str | None:
    try:
        done = subprocess.run([program, "/s", *options, dll], timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    return f"Windows wouldn't take the camera (regsvr32 said {done.returncode})." if done.returncode else None


def register(name: str) -> str | None:
    """The camera listed for this user as `name`; why not, or None when it is."""
    dll = dll_path()
    if not dll:
        return "Handset's camera filter isn't here."
    import winreg

    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            winreg.SetValueEx(key, "Name", 0, winreg.REG_SZ, name)
    except OSError as error:
        return str(error)
    # The 32-bit one is extra: only the first says whether there's a camera.
    said = [_regsvr32(program, path) for program, path in _servers(dll)]
    return said[0]


def unregister():
    """The camera taken off the list (at uninstall, or when its phone is forgotten)."""
    dll = dll_path()
    if not dll:
        return
    for program, path in _servers(dll):
        _regsvr32(program, path, "/u")
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, KEY)
    except OSError:
        pass
