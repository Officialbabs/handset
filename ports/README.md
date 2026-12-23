# Handset on macOS and Windows

The same Handset (Python, GTK 4, libadwaita, GStreamer), packaged with everything it needs inside.
What differs from system to system is in `handset/system/`: `linux.py`, `mac.py` and `windows.py` each
give the same names, and the rest of Handset asks there. `system.HAS` lists the parts a system has;
Handset's windows offer only those.

## What the first version has

| | Linux | macOS and Windows |
|---|---|---|
| Android phones, by cable and Wi-Fi, several at once | yes | yes |
| Touch, keyboard, clipboard (text, images), screenshots | yes | yes |
| Phone apps in windows of their own, desktop view | yes | yes |
| Phone files window, sound here, phone screen off | yes | yes |
| iPhones, notifications, media controls | yes | not yet |
| Phone apps among the computer's, phone files in the file manager | yes | not yet |
| AirDrop and Quick Share, Bluetooth, the camera as a webcam | yes | no |

adb isn't in the package: Google's terms don't let others hand it out. An adb already on the
computer is used (the PATH's, Android Studio's, Homebrew's); without one Handset offers to get
Google's own, shows Google's terms, and checks what comes against the checksum in Google's list
(`handset/adbtool.py`).

## Building

On macOS, with Homebrew's `gtk4 libadwaita pygobject3 py3cairo librsvg gstreamer adwaita-icon-theme`
and PyInstaller in a virtual environment that sees them; on Windows in MSYS2's UCRT64 shell, with the
packages `.github/workflows/ports.yml` lists:

```sh
sh ports/package/package.sh PYTHON     # dist/Handset-VERSION.dmg or dist/Handset-VERSION-Setup.exe
```

The macOS package is for the chip it was built on (the workflow's: Apple's own, not Intel) and opens
on the macOS it was built on (15), or later; the Windows one is for 64-bit Intel and AMD computers.
Neither is signed by a known developer: macOS asks for System Settings › Privacy & Security › Open
Anyway, and Windows for More info › Run anyway.

## Before a release

- A person tries it with a phone, on a Mac and on a Windows PC. Test build 1 opened and showed a phone
  on one of each. Still to try there: touch, a touchpad, the keyboard, copy and paste, sound, the
  phone's files, app windows, Wi-Fi, a dense screen and the graphics card's decoder. Most of those
  the test machines haven't got.
- The packages carry GPL parts (FFmpeg with x264 and x265 among them), so the release says where their
  source is, beside Handset's own.
- Signing, if it's wanted.

## Testing

`.github/workflows/ports.yml` (started by hand) runs the shared tests, Handset's window, and the
finished packages on clean machines. There's no phone there: `ports/probe/phone.py` plays one from a
recording, and `ports/probe/adbd.py` lets Google's own adb talk to it as to any phone.

    python ports/probe/suite.py                              the shared tests
    python ports/probe/probe.py OUT --adb ADB                Handset's window, measured, with pictures
    python ports/probe/packaged.py HANDSET OUT --adb FOLDER  a finished package, from outside

What Handset prints on a computer without a terminal is in `handset.log`, in its cache folder
(`~/Library/Caches/Handset`, `%LOCALAPPDATA%\Handset\cache`); `HANDSET_DEBUG=1` has it say more, and
`Handset --check FILE` writes down what the computer has for it.
