# Handset on macOS and Windows

The same Handset (Python, GTK 4, libadwaita, GStreamer), packaged with everything it needs inside.
What differs from system to system is in `handset/system/`: `linux.py`, `mac.py` and `windows.py` each
give the same names, and the rest of Handset asks there. `system.HAS` lists the parts a system has;
Handset's windows offer only those.

## What each system has

| | Linux | macOS | Windows |
|---|---|---|---|
| Android phones, by cable and Wi-Fi, several at once | yes | yes | yes |
| Touch, keyboard, clipboard (text, images), screenshots | yes | yes | yes |
| Phone apps in windows of their own, desktop view | yes | yes | yes |
| Phone files window, sound here, phone screen off | yes | yes | yes |
| iPhones, by cable and Wi-Fi | yes | yes | with Apple Devices or iTunes |
| Android phones' notifications, and what they play | yes | yes | yes |
| iPhones' notifications, and what they play (Bluetooth) | yes | no: macOS keeps it for itself | yes |
| One thing playing at a time | yes | Music and Spotify | yes |
| Phone apps among the computer's | yes | in Applications › Phone Apps | in the Start menu |
| A phone as a folder | yes | in the Finder | in the File Explorer |
| Running without a window | yes | in the menu bar | by the clock |
| Quick Share, both ways | yes | yes | yes |
| AirDrop | with Owly | the Mac's own; Handset opens it to send | no: a PC's Wi-Fi can't |
| A phone's sound over Bluetooth | yes | no | yes |
| An Android phone's camera as a webcam | yes | no: Apple's signing is needed | in apps that take DirectShow cameras |
| Phone files in the desktop's search | yes | no | no |

"Yes" is that it's built; what has been seen working is less. On GitHub's machines, with a pretend phone: the
mirror and its window, notifications, media controls, launchers, the tray and the menu bar, the phone's folder,
the webcam (in ffmpeg, Chrome and Edge), and Quick Share's two ends talking on one machine. **Not yet run anywhere:** everything
that needs Bluetooth on Windows (an iPhone's notifications and what it plays, a phone's sound, Quick Share waking
a phone), an iPhone on either system, a person's press on a notification, AirDrop's window on macOS, Zoom, Teams
or OBS with the webcam, and Quick Share with a real phone. On a person's own Mac and PC only test build 1 is known to have
been opened, and it had none of the desktop's half.

How each is done is at the top of its file: `handset/desk.py` (what the desktop's half is asked, and says),
`handset/macdesk.py` and `handset/macapp.py` (macOS, through PyObjC), `win/` (Windows' half, a program in Rust
Handset talks to), `handset/deskparts.py` and `handset/background.py` (Handset's side of both),
`handset/phonedav.py` (a phone as a folder), `handset/launchers.py`, `handset/wincam.py` and `win/camera/` (the
webcam), and `ios/src/network.rs` (looking round the network without Avahi).

adb isn't in the package: Google's terms don't let others hand it out. An adb already on the
computer is used (the PATH's, Android Studio's, Homebrew's); without one Handset offers to get
Google's own, shows Google's terms, and checks what comes against the checksum in Google's list
(`handset/adbtool.py`).

## Building

On macOS, with Homebrew's `gtk4 libadwaita pygobject3 py3cairo librsvg gstreamer adwaita-icon-theme`
and, in a virtual environment that sees them, PyInstaller and `ports/package/mac-needs.txt`; on Windows in
MSYS2's UCRT64 shell, with the packages `.github/workflows/ports.yml` lists. The helpers need Rust (on
Windows, with Microsoft's compiler, and built in Git's own shell):

```sh
sh ports/package/helpers.sh            # handset-ios, and on Windows handset-desk.exe and the camera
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
  source is, beside Handset's own. `ports/package/parts.sh` lists them all, with their versions; the
  workflow keeps its lists in `logs/`.
- Signing, if it's wanted.

## Testing

`.github/workflows/ports.yml` (started by hand) runs the shared tests, Handset's window, and the
finished packages on clean machines. There's no phone there: `ports/probe/phone.py` plays one from a
recording, and `ports/probe/adbd.py` lets Google's own adb talk to it as to any phone.

    python ports/probe/suite.py                              the shared tests
    python ports/probe/probe.py OUT --adb ADB                Handset's window, measured, with pictures
    python ports/probe/packaged.py HANDSET OUT --adb FOLDER  a finished package, from outside
    python ports/probe/firststart.py HANDSET OUT             a Mac's, opened again and again as if for the first time
    python ports/probe/desk.py HELPER OUT                    Windows' half of the desktop, read back
    python ports/probe/macdesk.py                            macOS's
    python ports/probe/folder.py                             a phone as a folder
    python ports/probe/wincam.py                             the webcam, in ffmpeg, Chrome and Edge

What Handset prints on a computer without a terminal is in `handset.log`, in its cache folder
(`~/Library/Caches/Handset`, `%LOCALAPPDATA%\Handset\cache`); `HANDSET_DEBUG=1` has it say more, and
`Handset --check FILE` writes down what the computer has for it.
